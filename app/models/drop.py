"""Drop: capsule a tempo con apertura degli acquisti programmata.

Modello di dominio:

- Un **drop** raggruppa pezzi che *non* stanno nel catalogo permanente
  (`products.drop_id` valorizzato ⇒ pezzo di drop, `NULL` ⇒ catalogo sempre acquistabile).
- Lo **stato non è memorizzato**: si deriva da `opens_at`/`closes_at` e dallo stock. Uno
  stato salvato si disallinea dall'orologio, e un drop "aperto" per una riga di tabella
  vende quando non deve.
- Alla chiusura i pezzi invenduti restano **in archivio, non acquistabili**. Un'azione
  esplicita di amministrazione li promuove al catalogo permanente (azzera `drop_id`).

Vincoli che il backend fa valere, indipendentemente da cosa fa il browser:

1. Prima di `opens_at` nessuna aggiunta al carrello: il countdown è decorazione.
2. Massimo `purchase_limit_per_customer` pezzi per cliente, contati sugli ordini già
   piazzati **più** le righe nel carrello.
3. Gli acquisti in drop richiedono un account: con il checkout da ospite il limite per
   cliente si aggira cambiando email, e su un drop scarso è esattamente ciò che accade.
"""

import uuid
from datetime import datetime

from sqlalchemy import CheckConstraint, Index, String, Text, UniqueConstraint
from sqlmodel import Field, Relationship

from app.models.base import Timestamps, UUIDPrimaryKey, money, tz_datetime


class Drop(UUIDPrimaryKey, Timestamps, table=True):
    __tablename__ = "drops"
    __table_args__ = (
        UniqueConstraint("slug", name="uq_drops_slug"),
        CheckConstraint(
            "closes_at IS NULL OR closes_at > opens_at",
            name="ck_drops_window_ordered",
        ),
        CheckConstraint(
            "purchase_limit_per_customer >= 1",
            name="ck_drops_limit_positive",
        ),
        CheckConstraint("reservation_minutes >= 1", name="ck_drops_reservation_positive"),
        Index("ix_drops_opens_at", "opens_at"),
        Index("ix_drops_published_opens", "is_published", "opens_at"),
    )

    slug: str = Field(sa_type=String(160), nullable=False, index=True)
    name: str = Field(sa_type=String(180), nullable=False)
    tagline: str | None = Field(default=None, sa_type=String(300))
    description: str | None = Field(default=None, sa_type=Text)
    hero_image_url: str | None = Field(default=None, sa_type=String(500))

    #: Istante di apertura degli acquisti. È l'unica verità: il client si allinea a noi.
    opens_at: datetime = tz_datetime(nullable=False, index=True)
    #: Chiusura degli acquisti. `NULL` = aperto finché non è esaurito.
    closes_at: datetime | None = tz_datetime()
    #: Da quando il drop è visibile in vetrina come teaser (prima di `opens_at`).
    teaser_visible_at: datetime | None = tz_datetime()

    #: Pezzi massimi per cliente su tutto il drop (non per variante).
    purchase_limit_per_customer: int = Field(default=5, nullable=False)
    #: Durata della riservazione durante il drop: più corta del catalogo, perché tenere
    #: fermo un pezzo unico per mezz'ora significa negarlo a chi pagherebbe adesso.
    reservation_minutes: int = Field(default=10, nullable=False)

    #: Sala d'attesa: quante persone ammettere al secondo all'apertura. 0 = disattivata.
    queue_admit_per_second: int = Field(default=0, nullable=False)

    is_published: bool = Field(default=False, nullable=False)
    #: Chiusura anticipata manuale (emergenza): prevale su `closes_at`.
    force_closed_at: datetime | None = tz_datetime()

    subscribers: list["DropSubscriber"] = Relationship(
        back_populates="drop",
        sa_relationship_kwargs={"cascade": "all, delete-orphan", "lazy": "selectin"},
    )


class DropSubscriber(UUIDPrimaryKey, Timestamps, table=True):
    """Iscrizione al promemoria «avvisami quando apre».

    Vale anche senza account: raccogliere l'email prima del drop è metà del marketing.
    """

    __tablename__ = "drop_subscribers"
    __table_args__ = (
        UniqueConstraint("drop_id", "email", name="uq_drop_subscribers_email"),
        Index("ix_drop_subscribers_pending", "drop_id", "notified_at"),
    )

    drop_id: uuid.UUID = Field(foreign_key="drops.id", nullable=False, index=True, ondelete="CASCADE")
    email: str = Field(sa_type=String(255), nullable=False, description="Sempre in minuscolo")
    user_id: uuid.UUID | None = Field(default=None, foreign_key="users.id", ondelete="SET NULL")
    notified_at: datetime | None = tz_datetime()

    drop: Drop | None = Relationship(back_populates="subscribers")


class DropAdmission(UUIDPrimaryKey, Timestamps, table=True):
    """Ammissione dalla sala d'attesa.

    All'apertura arrivano migliaia di persone nello stesso secondo: invece di farle
    entrare tutte, si assegna una posizione e si ammette a scaglioni. Il token di
    ammissione è richiesto per aggiungere al carrello un pezzo del drop.

    Il contatore vive in Redis (serve stato condiviso fra i worker); questa tabella è la
    traccia durevole, per capire dopo che cosa è successo e chi è entrato quando.
    """

    __tablename__ = "drop_admissions"
    __table_args__ = (
        UniqueConstraint("drop_id", "user_id", name="uq_drop_admissions_user"),
        Index("ix_drop_admissions_position", "drop_id", "position"),
    )

    drop_id: uuid.UUID = Field(foreign_key="drops.id", nullable=False, index=True, ondelete="CASCADE")
    user_id: uuid.UUID = Field(foreign_key="users.id", nullable=False, ondelete="CASCADE")
    position: int = Field(nullable=False)
    admitted_at: datetime | None = tz_datetime()
    expires_at: datetime | None = tz_datetime()


class DropStockLedger(UUIDPrimaryKey, Timestamps, table=True):
    """Registro append-only dei movimenti di stock durante un drop.

    Serve a dimostrare, dopo, che non si è venduto oltre disponibilità: con migliaia di
    richieste concorrenti «fidati, il lock funziona» non è una risposta accettabile.
    """

    __tablename__ = "drop_stock_ledger"
    __table_args__ = (Index("ix_drop_ledger_drop_created", "drop_id", "created_at"),)

    drop_id: uuid.UUID = Field(foreign_key="drops.id", nullable=False, ondelete="CASCADE")
    variant_id: uuid.UUID = Field(foreign_key="variants.id", nullable=False, ondelete="CASCADE")
    user_id: uuid.UUID | None = Field(default=None)
    #: `reserve` | `release` | `consume` | `reject_out_of_stock` | `reject_limit`
    action: str = Field(sa_type=String(32), nullable=False)
    qty: int = Field(default=0, nullable=False)
    #: Disponibilità **dopo** l'operazione, come restituita dall'UPDATE atomico.
    remaining_after: int = Field(default=0, nullable=False)
    amount_cents: int = money(default=0)
