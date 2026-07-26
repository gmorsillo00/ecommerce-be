"""Invio email trasazionali via SMTP (mailpit in sviluppo).

Regola non negoziabile: **questo modulo non solleva mai**. Un server SMTP giù non
deve far fallire un ordine già pagato; l'errore si logga e si ritorna `False`.

Nessun dato sensibile nel corpo: mai token, mai password, mai dati di carta.
"""

from __future__ import annotations

import logging
import re
import smtplib
from email.message import EmailMessage
from email.utils import formataddr
from html import escape
from typing import Any

from app.core.config import settings
from app.core.money import format_eur
from app.models import Order

logger = logging.getLogger("app.mailer")

SMTP_TIMEOUT_SECONDS = 10


# --- trasporto ------------------------------------------------------------------------------


def send(*, to: str, subject: str, html: str, text: str | None = None) -> bool:
    """Invia una email. Ritorna `True` solo se il server SMTP l'ha accettata.

    Non solleva mai: ogni errore (DNS, connessione, autenticazione, destinatario
    rifiutato) viene loggato e tradotto in `False`.
    """
    if not settings.EMAIL_ENABLED:
        logger.info("Invio email disabilitato (EMAIL_ENABLED=false): «%s» non inviata", subject)
        return False
    if not to or "@" not in to:
        logger.warning("Destinatario non valido, email «%s» non inviata", subject)
        return False

    message = EmailMessage()
    message["From"] = formataddr((settings.STORE_NAME, settings.SMTP_FROM))
    message["To"] = to
    message["Subject"] = subject
    message["Reply-To"] = settings.SUPPORT_EMAIL
    message.set_content(text or _html_to_text(html))
    message.add_alternative(html, subtype="html")

    try:
        with smtplib.SMTP(settings.SMTP_HOST, settings.SMTP_PORT, timeout=SMTP_TIMEOUT_SECONDS) as smtp:
            if settings.SMTP_USER and settings.SMTP_PASSWORD:
                # mailpit non richiede né TLS né credenziali; un SMTP reale sì.
                try:
                    smtp.starttls()
                except smtplib.SMTPException:
                    logger.warning("STARTTLS non disponibile su %s", settings.SMTP_HOST)
                smtp.login(settings.SMTP_USER, settings.SMTP_PASSWORD)
            smtp.send_message(message)
    except (OSError, smtplib.SMTPException) as exc:
        # Solo il tipo di errore nel log: niente contenuto, niente indirizzo completo.
        logger.warning("Invio email fallito (%s): %s", type(exc).__name__, exc)
        return False
    except Exception as exc:  # noqa: BLE001 — l'invio email non deve propagare nulla
        logger.exception("Errore inatteso nell'invio email", exc_info=exc)
        return False

    logger.info("Email inviata: «%s»", subject)
    return True


def _html_to_text(html: str) -> str:
    """Fallback testuale grezzo per i client che non renderizzano HTML."""
    text = re.sub(r"<br\s*/?>|</p>|</tr>|</h[1-3]>", "\n", html, flags=re.IGNORECASE)
    text = re.sub(r"</td>", " ", text, flags=re.IGNORECASE)
    text = re.sub(r"<[^>]+>", "", text)
    lines = [line.strip() for line in text.splitlines()]
    return "\n".join(line for line in lines if line)


# --- template -------------------------------------------------------------------------------

_STYLE_BODY = (
    "margin:0;padding:24px;background:#f6f6f4;"
    "font-family:-apple-system,BlinkMacSystemFont,'Segoe UI',Roboto,Helvetica,Arial,sans-serif;"
    "color:#1f2933;line-height:1.5;"
)
_STYLE_CARD = "max-width:600px;margin:0 auto;background:#ffffff;border-radius:12px;padding:32px;"
_STYLE_TH = "text-align:left;padding:8px 0;border-bottom:2px solid #e4e7eb;font-size:13px;color:#616e7c;"
_STYLE_TD = "padding:10px 0;border-bottom:1px solid #f0f2f4;vertical-align:top;"
_STYLE_TOTAL = "padding:6px 0;text-align:right;"
_STYLE_MUTED = "color:#616e7c;font-size:13px;"


def _layout(title: str, body: str) -> str:
    return (
        f'<div style="{_STYLE_BODY}">'
        f'<div style="{_STYLE_CARD}">'
        f'<p style="margin:0 0 4px;font-size:13px;letter-spacing:.08em;text-transform:uppercase;'
        f'color:#616e7c;">{escape(settings.STORE_NAME)}</p>'
        f'<h1 style="margin:0 0 20px;font-size:22px;">{escape(title)}</h1>'
        f"{body}"
        f'<p style="{_STYLE_MUTED}margin:28px 0 0;">Per qualsiasi domanda scrivi a '
        f'<a href="mailto:{escape(settings.SUPPORT_EMAIL)}">{escape(settings.SUPPORT_EMAIL)}</a>.</p>'
        f"</div></div>"
    )


def _address_block(snapshot: dict[str, Any] | None) -> str:
    if not snapshot:
        return "<p>—</p>"

    def field(key: str) -> str:
        value = snapshot.get(key)
        return escape(str(value)) if value else ""

    name = " ".join(part for part in (field("first_name"), field("last_name")) if part)
    lines = [
        name,
        field("company"),
        field("line1"),
        field("line2"),
        " ".join(part for part in (field("postal_code"), field("city"), field("province")) if part),
        field("country_code"),
        field("phone"),
    ]
    return "<p style='margin:0;'>" + "<br>".join(line for line in lines if line) + "</p>"


def _items_table(order: Order) -> str:
    rows = []
    for item in order.items:
        variant = f"<br><span style=\"{_STYLE_MUTED}\">{escape(item.variant_name)}</span>" if item.variant_name else ""
        rows.append(
            f'<tr><td style="{_STYLE_TD}">{escape(item.product_name)}{variant}'
            f'<br><span style="{_STYLE_MUTED}">SKU {escape(item.sku)}</span></td>'
            f'<td style="{_STYLE_TD}text-align:center;">{item.qty}</td>'
            f'<td style="{_STYLE_TD}text-align:right;white-space:nowrap;">'
            f"{escape(format_eur(item.line_total_cents))}</td></tr>"
        )
    return (
        '<table role="presentation" style="width:100%;border-collapse:collapse;margin:20px 0;">'
        f'<thead><tr><th style="{_STYLE_TH}">Articolo</th>'
        f'<th style="{_STYLE_TH}text-align:center;">Qtà</th>'
        f'<th style="{_STYLE_TH}text-align:right;">Totale</th></tr></thead>'
        f"<tbody>{''.join(rows)}</tbody></table>"
    )


def _totals_table(order: Order) -> str:
    rows = [("Subtotale", order.subtotal_cents)]
    if order.discount_cents:
        rows.append(("Sconto", -order.discount_cents))
    rows.append(("Spedizione", order.shipping_cents))
    body = "".join(
        f'<tr><td style="{_STYLE_TOTAL}{_STYLE_MUTED}">{escape(label)}</td>'
        f'<td style="{_STYLE_TOTAL}white-space:nowrap;">{escape(format_eur(cents))}</td></tr>'
        for label, cents in rows
    )
    body += (
        f'<tr><td style="{_STYLE_TOTAL}font-weight:600;">Totale</td>'
        f'<td style="{_STYLE_TOTAL}font-weight:600;font-size:18px;white-space:nowrap;">'
        f"{escape(format_eur(order.total_cents))}</td></tr>"
        f'<tr><td colspan="2" style="{_STYLE_TOTAL}{_STYLE_MUTED}">di cui IVA '
        f"{escape(format_eur(order.tax_cents))}</td></tr>"
    )
    return (
        '<table role="presentation" style="width:100%;border-collapse:collapse;">'
        f"<tbody>{body}</tbody></table>"
    )


def build_order_confirmation(order: Order) -> tuple[str, str]:
    """`(subject, html)` della conferma d'ordine."""
    customer = str(order.shipping_address.get("first_name") or "").strip() if order.shipping_address else ""
    greeting = f"Ciao {escape(customer)}," if customer else "Ciao,"
    body = (
        f"<p>{greeting}</p>"
        f"<p>grazie per il tuo acquisto. Abbiamo registrato l'ordine "
        f"<strong>{escape(order.number)}</strong> e ti avviseremo appena parte la spedizione.</p>"
        f"{_items_table(order)}"
        f"{_totals_table(order)}"
        f'<h2 style="font-size:15px;margin:28px 0 8px;">Indirizzo di spedizione</h2>'
        f"{_address_block(order.shipping_address)}"
    )
    if order.customer_note:
        body += (
            f'<h2 style="font-size:15px;margin:24px 0 8px;">La tua nota</h2>'
            f'<p style="{_STYLE_MUTED}margin:0;">{escape(order.customer_note)}</p>'
        )
    return f"Ordine {order.number} confermato", _layout("Ordine confermato", body)


def build_shipping_notice(order: Order) -> tuple[str, str]:
    """`(subject, html)` dell'avviso di spedizione."""
    tracking = ""
    if order.tracking_number:
        carrier = f"{escape(order.carrier)} — " if order.carrier else ""
        tracking = (
            f'<p style="margin:16px 0;padding:14px 16px;background:#f6f6f4;border-radius:8px;">'
            f"Codice di tracciamento: {carrier}"
            f"<strong>{escape(order.tracking_number)}</strong></p>"
        )
    body = (
        f"<p>Buone notizie: il tuo ordine <strong>{escape(order.number)}</strong> "
        f"è partito dal nostro magazzino.</p>"
        f"{tracking}"
        f"{_items_table(order)}"
        f'<h2 style="font-size:15px;margin:28px 0 8px;">Consegna prevista a</h2>'
        f"{_address_block(order.shipping_address)}"
    )
    return f"Ordine {order.number} spedito", _layout("Il tuo ordine è in viaggio", body)


# --- API pubblica ---------------------------------------------------------------------------


def send_order_confirmation(order: Order) -> None:
    """Conferma d'ordine. Non solleva: un errore email non annulla un ordine valido."""
    try:
        subject, html = build_order_confirmation(order)
    except Exception as exc:  # noqa: BLE001 — template difettoso non deve rompere il checkout
        logger.exception("Template conferma ordine non generato", exc_info=exc)
        return
    send(to=order.email, subject=subject, html=html)


def send_shipping_notice(order: Order) -> None:
    """Avviso di spedizione. Non solleva."""
    try:
        subject, html = build_shipping_notice(order)
    except Exception as exc:  # noqa: BLE001
        logger.exception("Template avviso spedizione non generato", exc_info=exc)
        return
    send(to=order.email, subject=subject, html=html)
