"""Autenticazione, sessioni, RBAC, GDPR (API_CONTRACT § 3 e § 7).

Le proprietà di sicurezza verificate qui non sono «nice to have»:

- **nessun oracolo di enumerazione**: email inesistente e password errata danno lo stesso
  codice e lo stesso messaggio;
- **rotazione del refresh**: ogni refresh vale una volta sola; ripresentarne uno già
  consumato è trattato come furto e fa cadere l'intera famiglia di sessioni;
- **autorizzazione a livello di risorsa**: l'ordine di un altro cliente risponde 404, non
  403 (un 403 confermerebbe che quel numero esiste);
- **GDPR**: la cancellazione anonimizza il profilo e **conserva** gli ordini (obbligo
  fiscale), revocando ogni sessione.
"""

from __future__ import annotations

import uuid

from fastapi.testclient import TestClient
from sqlmodel import Session, col, select

from app.models import Order, User, UserSession
from app.services import auth as auth_service
from tests import factories as f
from tests.conftest import V1, error_code

AUTH = f"{V1}/auth"
PROFILE = f"{V1}/profile"
PASSWORD = f.PASSWORD


def register(client: TestClient, email: str = "nuovo@alba.test", password: str = PASSWORD):
    return client.post(
        f"{AUTH}/register",
        json={"email": email, "password": password, "full_name": "Nuovo Cliente"},
    )


def login(client: TestClient, email: str, password: str = PASSWORD):
    return client.post(f"{AUTH}/login", json={"email": email, "password": password})


def live_sessions(session: Session, user: User) -> list[UserSession]:
    session.expire_all()
    return list(
        session.exec(
            select(UserSession).where(
                UserSession.user_id == user.id, col(UserSession.revoked_at).is_(None)
            )
        ).all()
    )


# --- registrazione ------------------------------------------------------------------------------


def test_register_returns_201_with_tokens_and_public_user(client: TestClient) -> None:
    response = register(client, "mario@alba.test")
    assert response.status_code == 201
    body = response.json()

    assert body["token_type"] == "bearer"
    assert body["expires_in"] == 900
    assert body["access_token"]
    assert body["refresh_token"]
    assert body["user"]["email"] == "mario@alba.test"
    assert body["user"]["full_name"] == "Nuovo Cliente"
    assert body["user"]["role"] == "customer"
    assert body["user"]["created_at"].endswith("Z")
    assert "password" not in body["user"]
    assert "password_hash" not in body["user"]


def test_register_sets_httponly_cookies(client: TestClient) -> None:
    response = register(client, "cookie@alba.test")
    cookies = response.headers.get_list("set-cookie")
    assert any("access_token=" in c and "HttpOnly" in c for c in cookies)
    assert any("refresh_token=" in c and "HttpOnly" in c for c in cookies)
    assert any("refresh_token=" in c and "Path=/api/v1/auth" in c for c in cookies)


def test_register_normalises_the_email_to_lowercase(client: TestClient) -> None:
    response = register(client, "  MARIO@ALBA.TEST  ")
    assert response.status_code == 201
    assert response.json()["user"]["email"] == "mario@alba.test"


def test_register_with_an_existing_email_is_a_conflict(client: TestClient, session: Session) -> None:
    f.make_user(session, email="preso@alba.test")
    response = register(client, "preso@alba.test")
    assert response.status_code == 409
    assert error_code(response) == "EMAIL_ALREADY_USED"


def test_register_is_case_insensitive_about_duplicates(
    client: TestClient, session: Session
) -> None:
    f.make_user(session, email="preso@alba.test")
    assert register(client, "PRESO@alba.test").status_code == 409


def test_register_rejects_a_password_without_digits(client: TestClient) -> None:
    response = register(client, "debole@alba.test", "soltantolettere")
    assert response.status_code == 422
    assert error_code(response) == "VALIDATION_ERROR"


def test_register_rejects_a_password_that_is_too_short(client: TestClient) -> None:
    response = register(client, "corta@alba.test", "Ab1")
    assert response.status_code == 422


def test_register_rejects_an_invalid_email(client: TestClient) -> None:
    response = register(client, "non-una-email")
    assert response.status_code == 422


def test_the_registered_password_is_stored_hashed(client: TestClient, session: Session) -> None:
    register(client, "hash@alba.test")
    user = session.exec(select(User).where(User.email == "hash@alba.test")).one()
    assert user.password_hash != PASSWORD
    assert user.password_hash.startswith("$2b$")


# --- login -------------------------------------------------------------------------------------


def test_login_returns_tokens(client: TestClient, session: Session) -> None:
    user = f.make_user(session, email="mario@alba.test")
    response = login(client, "mario@alba.test")
    assert response.status_code == 200
    assert response.json()["user"]["id"] == str(user.id)


def test_login_updates_last_login_at(client: TestClient, session: Session) -> None:
    user = f.make_user(session, email="mario@alba.test")
    assert user.last_login_at is None
    login(client, "mario@alba.test")
    session.expire_all()
    session.refresh(user)
    assert user.last_login_at is not None


def test_wrong_password_and_unknown_email_are_indistinguishable(
    client: TestClient, session: Session
) -> None:
    """Nessun oracolo di enumerazione: stesso codice, stesso messaggio, stesso status."""
    f.make_user(session, email="esiste@alba.test")

    wrong_password = login(client, "esiste@alba.test", "PasswordSbagliata1")
    unknown_email = login(client, "non-esiste@alba.test", PASSWORD)

    assert wrong_password.status_code == unknown_email.status_code == 401
    assert wrong_password.json() == unknown_email.json()
    assert error_code(wrong_password) == "INVALID_CREDENTIALS"


def test_login_of_a_deactivated_account_is_rejected(client: TestClient, session: Session) -> None:
    f.make_user(session, email="spento@alba.test", is_active=False)
    response = login(client, "spento@alba.test")
    assert response.status_code == 401
    assert error_code(response) == "INVALID_CREDENTIALS"


def test_login_is_case_insensitive_on_the_email(client: TestClient, session: Session) -> None:
    f.make_user(session, email="mario@alba.test")
    assert login(client, "MARIO@ALBA.TEST").status_code == 200


# --- /auth/me ------------------------------------------------------------------------------------


def test_me_returns_the_current_user(client: TestClient, session: Session, auth_headers) -> None:
    user = f.make_user(session, email="io@alba.test")
    response = client.get(f"{AUTH}/me", headers=auth_headers(user))
    assert response.status_code == 200
    assert response.json()["email"] == "io@alba.test"
    assert set(response.json()) == {"id", "email", "full_name", "role", "created_at"}


def test_me_without_a_token_is_unauthenticated(client: TestClient) -> None:
    response = client.get(f"{AUTH}/me")
    assert response.status_code == 401
    assert error_code(response) == "UNAUTHENTICATED"


def test_me_with_a_tampered_token_is_unauthenticated(client: TestClient, session: Session) -> None:
    user = f.make_user(session)
    good = login(client, user.email).json()["access_token"]
    tampered = good[:-3] + ("aaa" if not good.endswith("aaa") else "bbb")
    response = client.get(f"{AUTH}/me", headers={"Authorization": f"Bearer {tampered}"})
    assert response.status_code == 401


def test_me_works_with_the_cookie_transport(client: TestClient, session: Session) -> None:
    """Il web SSR usa il cookie HttpOnly, non l'header: entrambi devono funzionare."""
    user = f.make_user(session, email="cookie@alba.test")
    login(client, user.email)  # il TestClient conserva i cookie
    response = client.get(f"{AUTH}/me")
    assert response.status_code == 200
    assert response.json()["email"] == "cookie@alba.test"


def test_token_of_an_anonymised_user_stops_working(
    client: TestClient, session: Session, auth_headers
) -> None:
    user = f.make_user(session)
    headers = auth_headers(user)
    assert client.get(f"{AUTH}/me", headers=headers).status_code == 200

    auth_service.anonymize_user(session, user)
    assert client.get(f"{AUTH}/me", headers=headers).status_code == 401


# --- refresh con rotazione -------------------------------------------------------------------------


def test_refresh_rotates_the_token(client: TestClient, session: Session) -> None:
    user = f.make_user(session)
    first = login(client, user.email).json()

    response = client.post(f"{AUTH}/refresh", json={"refresh_token": first["refresh_token"]})
    assert response.status_code == 200
    second = response.json()

    assert second["refresh_token"] != first["refresh_token"]
    assert second["user"]["id"] == str(user.id)
    assert len(live_sessions(session, user)) == 1  # il vecchio è consumato


def test_consumed_refresh_is_linked_to_its_replacement(
    client: TestClient, session: Session
) -> None:
    user = f.make_user(session)
    first = login(client, user.email).json()["refresh_token"]
    client.post(f"{AUTH}/refresh", json={"refresh_token": first})

    session.expire_all()
    rows = list(session.exec(select(UserSession).where(UserSession.user_id == user.id)).all())
    assert len(rows) == 2
    old = next(r for r in rows if r.revoked_at is not None)
    assert old.replaced_by_id is not None
    assert {r.family_id for r in rows} == {old.family_id}  # stessa famiglia


def test_reusing_a_consumed_refresh_revokes_the_whole_family(
    client: TestClient, session: Session
) -> None:
    """Furto del token: non sapendo chi sia il legittimo proprietario, si chiude tutto."""
    user = f.make_user(session)
    stolen = login(client, user.email).json()["refresh_token"]
    fresh = client.post(f"{AUTH}/refresh", json={"refresh_token": stolen}).json()["refresh_token"]

    replay = client.post(f"{AUTH}/refresh", json={"refresh_token": stolen})
    assert replay.status_code == 401
    assert error_code(replay) == "UNAUTHENTICATED"

    # Anche il token «buono» della stessa famiglia è caduto: serve un nuovo login.
    assert client.post(f"{AUTH}/refresh", json={"refresh_token": fresh}).status_code == 401
    assert live_sessions(session, user) == []


def test_refresh_with_an_unknown_token_is_unauthenticated(client: TestClient) -> None:
    response = client.post(f"{AUTH}/refresh", json={"refresh_token": "mai-emesso"})
    assert response.status_code == 401


def test_refresh_without_any_token_is_unauthenticated(client: TestClient) -> None:
    assert client.post(f"{AUTH}/refresh", json={}).status_code == 401


def test_refresh_reads_the_cookie_when_the_body_is_empty(
    client: TestClient, session: Session
) -> None:
    user = f.make_user(session)
    login(client, user.email)
    response = client.post(f"{AUTH}/refresh", json={})
    assert response.status_code == 200


def test_refresh_of_an_expired_session_is_unauthenticated(
    client: TestClient, session: Session
) -> None:
    from datetime import timedelta

    from app.models import utcnow

    user = f.make_user(session)
    token = login(client, user.email).json()["refresh_token"]
    row = session.exec(select(UserSession).where(UserSession.user_id == user.id)).one()
    row.expires_at = utcnow() - timedelta(seconds=1)
    session.add(row)
    session.commit()

    assert client.post(f"{AUTH}/refresh", json={"refresh_token": token}).status_code == 401


# --- logout ----------------------------------------------------------------------------------------


def test_logout_revokes_only_the_current_session(client: TestClient, session: Session) -> None:
    user = f.make_user(session)
    first = login(client, user.email).json()["refresh_token"]
    second = login(client, user.email).json()["refresh_token"]

    response = client.post(f"{AUTH}/logout", json={"refresh_token": first})
    assert response.status_code == 204

    assert client.post(f"{AUTH}/refresh", json={"refresh_token": first}).status_code == 401
    assert client.post(f"{AUTH}/refresh", json={"refresh_token": second}).status_code == 200


def test_logout_with_an_unknown_token_is_still_204(client: TestClient) -> None:
    """Un logout non deve confermare la validità di un token a chi lo prova."""
    assert client.post(f"{AUTH}/logout", json={"refresh_token": "spazzatura"}).status_code == 204


def test_logout_all_revokes_every_session(
    client: TestClient, session: Session, auth_headers
) -> None:
    user = f.make_user(session)
    first = login(client, user.email).json()["refresh_token"]
    second = login(client, user.email).json()["refresh_token"]

    response = client.post(f"{AUTH}/logout-all", headers=auth_headers(user))
    assert response.status_code == 204

    assert client.post(f"{AUTH}/refresh", json={"refresh_token": first}).status_code == 401
    assert client.post(f"{AUTH}/refresh", json={"refresh_token": second}).status_code == 401
    assert live_sessions(session, user) == []


def test_logout_all_requires_authentication(client: TestClient) -> None:
    assert client.post(f"{AUTH}/logout-all").status_code == 401


# --- RBAC ------------------------------------------------------------------------------------------


ADMIN_ENDPOINTS = [
    f"{V1}/admin/stats/overview",
    f"{V1}/admin/stats/revenue-series",
    f"{V1}/admin/stats/top-products",
    f"{V1}/admin/stats/order-status",
    f"{V1}/admin/stats/customers",
    f"{V1}/admin/orders",
    f"{V1}/admin/products",
    f"{V1}/admin/customers",
    f"{V1}/admin/inventory/low-stock",
]


def test_anonymous_cannot_reach_admin_endpoints(client: TestClient) -> None:
    for path in ADMIN_ENDPOINTS:
        response = client.get(path)
        assert response.status_code == 401, path
        assert error_code(response) == "UNAUTHENTICATED", path


def test_customer_cannot_reach_admin_endpoints(
    client: TestClient, session: Session, auth_headers
) -> None:
    user = f.make_user(session)
    headers = auth_headers(user)
    for path in ADMIN_ENDPOINTS:
        response = client.get(path, headers=headers)
        assert response.status_code == 403, path
        assert error_code(response) == "FORBIDDEN", path


def test_admin_can_reach_admin_endpoints(
    client: TestClient, session: Session, auth_headers
) -> None:
    admin = f.make_admin(session)
    headers = auth_headers(admin)
    for path in ADMIN_ENDPOINTS:
        assert client.get(path, headers=headers).status_code == 200, path


def test_admin_can_read_any_order_while_a_customer_cannot(
    client: TestClient, session: Session, auth_headers
) -> None:
    owner = f.make_user(session)
    intruder = f.make_user(session)
    admin = f.make_admin(session)
    product = f.make_product(session, price_cents=1_000, stock=5)
    order = f.make_order(session, variant=f.first_variant(product), user=owner)

    assert client.get(f"{V1}/orders/{order.number}", headers=auth_headers(owner)).status_code == 200
    assert client.get(f"{V1}/orders/{order.number}", headers=auth_headers(intruder)).status_code == 404
    assert (
        client.get(f"{V1}/admin/orders/{order.number}", headers=auth_headers(admin)).status_code
        == 200
    )


# --- profilo ---------------------------------------------------------------------------------------


def test_profile_returns_aggregates(client: TestClient, session: Session, auth_headers) -> None:
    user = f.make_user(session)
    product = f.make_product(session, price_cents=1_000, stock=50)
    variant = f.first_variant(product)
    f.make_order(session, variant=variant, qty=2, user=user, status=f.OrderStatus.PAID)
    f.make_order(session, variant=variant, qty=1, user=user, status=f.OrderStatus.DELIVERED)

    response = client.get(PROFILE, headers=auth_headers(user))
    assert response.status_code == 200
    body = response.json()
    assert body["orders_count"] == 2
    assert body["total_spent_cents"] == 2_000 + 1_000
    assert "default_shipping_address_id" in body


def test_patch_profile_updates_the_name(client: TestClient, session: Session, auth_headers) -> None:
    user = f.make_user(session)
    response = client.patch(PROFILE, headers=auth_headers(user), json={"full_name": "Nuovo Nome"})
    assert response.status_code == 200
    assert response.json()["full_name"] == "Nuovo Nome"


def test_patch_profile_with_a_taken_email_is_a_conflict(
    client: TestClient, session: Session, auth_headers
) -> None:
    f.make_user(session, email="occupata@alba.test")
    user = f.make_user(session)
    response = client.patch(
        PROFILE, headers=auth_headers(user), json={"email": "occupata@alba.test"}
    )
    assert response.status_code == 409
    assert error_code(response) == "EMAIL_ALREADY_USED"


def test_change_password_replaces_the_credentials(
    client: TestClient, session: Session, auth_headers
) -> None:
    user = f.make_user(session, email="cambio@alba.test")
    response = client.post(
        f"{PROFILE}/change-password",
        headers=auth_headers(user),
        json={"current_password": PASSWORD, "new_password": "NuovaPassword9"},
    )
    assert response.status_code == 204

    assert login(client, "cambio@alba.test", PASSWORD).status_code == 401
    assert login(client, "cambio@alba.test", "NuovaPassword9").status_code == 200


def test_change_password_with_the_wrong_current_password_is_401(
    client: TestClient, session: Session, auth_headers
) -> None:
    user = f.make_user(session)
    response = client.post(
        f"{PROFILE}/change-password",
        headers=auth_headers(user),
        json={"current_password": "Sbagliata1", "new_password": "NuovaPassword9"},
    )
    assert response.status_code == 401
    assert error_code(response) == "INVALID_CREDENTIALS"


def test_addresses_can_be_created_listed_and_deleted(
    client: TestClient, session: Session, auth_headers
) -> None:
    user = f.make_user(session)
    headers = auth_headers(user)
    payload = {
        "first_name": "Mario",
        "last_name": "Rossi",
        "line1": "Via Roma 1",
        "city": "Milano",
        "province": "MI",
        "postal_code": "20121",
        "country_code": "IT",
        "is_default_shipping": True,
    }

    created = client.post(f"{PROFILE}/addresses", headers=headers, json=payload)
    assert created.status_code == 201
    address_id = created.json()["id"]
    assert created.json()["is_default_shipping"] is True

    listed = client.get(f"{PROFILE}/addresses", headers=headers)
    assert [a["id"] for a in listed.json()["items"]] == [address_id]

    assert client.delete(f"{PROFILE}/addresses/{address_id}", headers=headers).status_code == 204
    assert client.get(f"{PROFILE}/addresses", headers=headers).json()["items"] == []


def test_another_users_address_cannot_be_deleted(
    client: TestClient, session: Session, auth_headers
) -> None:
    owner = f.make_user(session)
    intruder = f.make_user(session)
    address = f.make_address(session, owner)
    response = client.delete(f"{PROFILE}/addresses/{address.id}", headers=auth_headers(intruder))
    assert response.status_code == 404


def test_profile_endpoints_require_authentication(client: TestClient) -> None:
    assert client.get(PROFILE).status_code == 401
    assert client.get(f"{PROFILE}/addresses").status_code == 401


# --- GDPR --------------------------------------------------------------------------------------------


def test_account_deletion_requires_the_password(
    client: TestClient, session: Session, auth_headers
) -> None:
    user = f.make_user(session)
    response = client.request(
        "DELETE", PROFILE, headers=auth_headers(user), json={"password": "Sbagliata1"}
    )
    assert response.status_code == 401
    assert error_code(response) == "INVALID_CREDENTIALS"

    session.expire_all()
    session.refresh(user)
    assert user.anonymized_at is None


def test_account_deletion_anonymises_the_profile_and_keeps_the_orders(
    client: TestClient, session: Session, auth_headers
) -> None:
    """Gli ordini sono documenti contabili: si conservano, il profilo no."""
    user = f.make_user(session, email="cancellami@alba.test", full_name="Mario Rossi")
    f.make_address(session, user, line1="Via Segreta 9")
    product = f.make_product(session, price_cents=1_000, stock=5)
    order = f.make_order(session, variant=f.first_variant(product), user=user)
    login(client, "cancellami@alba.test")  # una sessione viva da revocare

    response = client.request(
        "DELETE", PROFILE, headers=auth_headers(user), json={"password": PASSWORD}
    )
    assert response.status_code == 204

    session.expire_all()
    session.refresh(user)
    assert user.anonymized_at is not None
    assert user.is_active is False
    assert user.email.endswith("@rimosso.invalid")
    assert user.full_name == "Utente rimosso"
    assert user.phone is None

    address = session.exec(select(f.Address).where(f.Address.user_id == user.id)).one()
    assert address.line1 == "—"
    assert address.city == "—"
    assert address.postal_code == "00000"

    kept = session.exec(select(Order).where(Order.number == order.number)).one()
    assert kept.email == "cancellami@alba.test"  # l'email congelata sull'ordine resta
    assert kept.total_cents == order.total_cents
    assert live_sessions(session, user) == []


def test_deleted_account_cannot_log_in_again(
    client: TestClient, session: Session, auth_headers
) -> None:
    user = f.make_user(session, email="addio@alba.test")
    client.request("DELETE", PROFILE, headers=auth_headers(user), json={"password": PASSWORD})
    assert login(client, "addio@alba.test").status_code == 401


def test_anonymised_email_is_unique_per_user(client: TestClient, session: Session) -> None:
    """Due cancellazioni non devono collidere sul vincolo unico dell'email."""
    first = f.make_user(session)
    second = f.make_user(session)
    auth_service.anonymize_user(session, first)
    auth_service.anonymize_user(session, second)

    session.expire_all()
    session.refresh(first)
    session.refresh(second)
    assert first.email != second.email


# --- rate limit --------------------------------------------------------------------------------------


def test_login_rate_limit_eventually_kicks_in(client: TestClient, session: Session) -> None:
    """Il limite esiste ed è applicato per identità: qui lo si stringe a 2 tentativi."""
    f.make_user(session, email="bruteforce@alba.test")
    limiter = auth_service.login_limiter
    original = limiter.limit
    limiter.limit = 2
    limiter.reset()
    try:
        assert login(client, "bruteforce@alba.test", "Sbagliata1").status_code == 401
        assert login(client, "bruteforce@alba.test", "Sbagliata1").status_code == 401
        blocked = login(client, "bruteforce@alba.test", PASSWORD)
        assert blocked.status_code == 429
        assert error_code(blocked) == "RATE_LIMITED"
        assert blocked.json()["error"]["details"]["retry_after_seconds"] >= 1
    finally:
        limiter.limit = original
        limiter.reset()


def test_unknown_user_id_in_a_valid_token_is_unauthenticated(client: TestClient) -> None:
    from app.core.security import create_access_token

    token, _ = create_access_token(subject=uuid.uuid4(), role="customer")
    response = client.get(f"{AUTH}/me", headers={"Authorization": f"Bearer {token}"})
    assert response.status_code == 401
