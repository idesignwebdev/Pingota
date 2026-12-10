"""Per-ISP own email providers: SMTP validation, sending, failure handling.

An ISP may send its customer-facing mail through its own SMTP server or a
Brevo API key instead of the platform host. Secrets always come from the
encrypted ``EmailProviderConfig`` row, are never logged, and are scrubbed
from every error string before it is stored or shown.

SMTP hosts are SSRF-checked: private, loopback, link-local and reserved
addresses are refused, and only ordinary mail ports are allowed.
"""
from __future__ import annotations

import ipaddress
import logging
import socket
from email.utils import formataddr, getaddresses

import httpx
from django.conf import settings
from django.core.mail import EmailMultiAlternatives, get_connection
from django.core.validators import validate_email
from django.core.exceptions import ValidationError

log = logging.getLogger(__name__)

BREVO_URL = "https://api.brevo.com/v3/smtp/email"
ALLOWED_PORTS = {25, 465, 587, 2525}
BLOCKED_HOSTNAMES = {"localhost", "metadata.google.internal"}


# --- validation ---------------------------------------------------------------

def _is_blocked_ip(value: str) -> bool:
    try:
        address = ipaddress.ip_address(value)
    except ValueError:
        return False
    return bool(
        address.is_private
        or address.is_loopback
        or address.is_link_local
        or address.is_reserved
        or address.is_multicast
        or address.is_unspecified
    )


def smtp_host_error(host: str, port) -> str | None:
    """Plain-language refusal reason, or None when the host/port may be used."""
    clean = (host or "").strip()
    if not clean:
        return "Enter the SMTP host, for example smtp.yourprovider.com."
    if "://" in clean or "/" in clean or "@" in clean or any(ch.isspace() for ch in clean):
        return "Enter only the SMTP host name, without a scheme or path."
    if clean.lower() in BLOCKED_HOSTNAMES or clean.lower().endswith(".local"):
        return "That SMTP host points inside a network. Use your provider's public mail host."
    try:
        port_int = int(port)
    except (TypeError, ValueError):
        return "Enter the SMTP port, for example 587."
    if port_int not in ALLOWED_PORTS:
        return "Use port 25, 465, 587 or 2525 for SMTP."
    # IP literals are judged directly; names are judged by what they resolve
    # to when resolution answers. An unresolvable name is left to the test
    # send, which is exactly what proves the host.
    try:
        ipaddress.ip_address(clean)
        literal = True
    except ValueError:
        literal = False
    if literal:
        if _is_blocked_ip(clean):
            return "That SMTP host is a private or internal address. Use your provider's public mail host."
        return None
    try:
        infos = socket.getaddrinfo(clean, port_int, proto=socket.IPPROTO_TCP)
    except (socket.gaierror, UnicodeError, OSError):
        return None
    for info in infos:
        sockaddr = info[4]
        if sockaddr and _is_blocked_ip(str(sockaddr[0])):
            return "That SMTP host resolves to a private or internal address. Use your provider's public mail host."
    return None


def from_email_error(value: str) -> str | None:
    clean = (value or "").strip()
    if not clean:
        return "Enter the from address your provider verified, for example mail@yourdomain.co.ke."
    # Accept a bare address or "Name <address>".
    parsed = getaddresses([clean])
    address = parsed[0][1] if parsed else ""
    if not address or address != clean and "@" not in clean:
        pass
    try:
        validate_email(address or clean)
    except ValidationError:
        return "Enter a valid from email address."
    return None


def bare_from_email(value: str) -> str:
    parsed = getaddresses([(value or "").strip()])
    return (parsed[0][1] if parsed and parsed[0][1] else (value or "").strip()).strip()


def validate_config(config) -> str | None:
    """First plain-language problem with this config, or None when it is usable."""
    if from_email_error(config.from_email):
        return from_email_error(config.from_email)
    if config.provider == "brevo":
        if not config.get_api_key():
            return "Paste the Brevo API key."
        return None
    err = smtp_host_error(config.smtp_host, config.smtp_port)
    if err:
        return err
    if config.tls_mode not in {value for value, _ in config.TLS_MODES}:
        return "Choose how the connection is encrypted: STARTTLS, SSL/TLS, or none."
    return None


# --- secret hygiene -------------------------------------------------------------

def scrub(text: str, config) -> str:
    """Remove every stored secret (and long token-like runs) from an error."""
    cleaned = str(text or "")
    secrets = []
    try:
        secrets = [config.get_password(), config.get_api_key()]
    except Exception:  # noqa: BLE001
        secrets = []
    for secret in secrets:
        if secret:
            cleaned = cleaned.replace(secret, "••••")
    # The platform SMTP password must never leak through a shared message either.
    platform_password = getattr(settings, "EMAIL_HOST_PASSWORD", "")
    if platform_password:
        cleaned = cleaned.replace(platform_password, "••••")
    return cleaned[:300]


def snapshot(config) -> dict:
    """Plain-data copy of a usable config, safe to hand to a delivery thread."""
    return {
        "id": str(config.pk),
        "provider": config.provider,
        "smtp_host": config.smtp_host,
        "smtp_port": int(config.smtp_port or 587),
        "tls_mode": config.tls_mode,
        "username": config.username,
        "password": config.get_password(),
        "api_key": config.get_api_key(),
        "from_email": bare_from_email(config.from_email),
        "from_name": config.isp.name,
        "fallback_to_platform": bool(config.fallback_to_platform),
    }


# --- sending --------------------------------------------------------------------

def _sender(config: dict) -> str:
    address = config.get("from_email") or ""
    name = (config.get("from_name") or "").strip()
    return formataddr((name, address)) if name and "@" in address else address


def send_via_snapshot(config: dict, subject: str, text: str, html: str | None, recipients: list[str]) -> tuple[bool, str]:
    """Send through the ISP provider in the snapshot. Returns (ok, error)."""
    if config.get("provider") == "brevo":
        return _send_brevo(config, subject, text, html, recipients)
    return _send_smtp(config, subject, text, html, recipients)


def _send_smtp(config: dict, subject: str, text: str, html: str | None, recipients: list[str]) -> tuple[bool, str]:
    err_host = smtp_host_error(config.get("smtp_host", ""), config.get("smtp_port"))
    if err_host:
        return False, err_host
    tls_mode = config.get("tls_mode") or "starttls"
    connection = get_connection(
        host=config.get("smtp_host") or "",
        port=int(config.get("smtp_port") or 587),
        username=config.get("username") or "",
        password=config.get("password") or "",
        use_tls=tls_mode == "starttls",
        use_ssl=tls_mode == "ssl",
        timeout=int(getattr(settings, "EMAIL_TIMEOUT", 10)),
        fail_silently=False,
    )
    message = EmailMultiAlternatives(
        subject=subject,
        body=text,
        from_email=_sender(config),
        to=recipients,
        connection=connection,
    )
    if html:
        message.attach_alternative(html, "text/html")
    try:
        sent = message.send()
    except Exception as exc:  # noqa: BLE001 - sanitised by the caller-facing wrapper below
        return False, _clean_error(exc, config)
    if sent:
        return True, ""
    return False, "The mail server did not accept the message."


def _send_brevo(config: dict, subject: str, text: str, html: str | None, recipients: list[str]) -> tuple[bool, str]:
    api_key = config.get("api_key") or ""
    if not api_key:
        return False, "The Brevo API key is missing."
    payload = {
        "sender": {"name": config.get("from_name") or "Pingota", "email": config.get("from_email") or ""},
        "to": [{"email": address} for address in recipients],
        "subject": subject,
        "textContent": text,
    }
    if html:
        payload["htmlContent"] = html
    try:
        with httpx.Client(timeout=int(getattr(settings, "EMAIL_TIMEOUT", 10))) as client:
            resp = client.post(
                BREVO_URL,
                json=payload,
                headers={"api-key": api_key, "Accept": "application/json", "Content-Type": "application/json"},
            )
    except Exception as exc:  # noqa: BLE001
        return False, _clean_error(exc, config)
    if resp.status_code >= 400:
        return False, f"Brevo returned HTTP {resp.status_code}."
    return True, ""


def _clean_error(exc: Exception, config: dict) -> str:
    text = str(exc)
    for secret in (config.get("password"), config.get("api_key")):
        if secret:
            text = text.replace(secret, "••••")
    platform_password = getattr(settings, "EMAIL_HOST_PASSWORD", "")
    if platform_password:
        text = text.replace(platform_password, "••••")
    return text[:300] or "The mail server could not be reached."


# --- health bookkeeping -----------------------------------------------------------

def mark_success(config_id) -> None:
    try:
        from apps.tenants.models import EmailProviderConfig
        from django.utils import timezone

        EmailProviderConfig.objects.filter(pk=config_id).update(
            healthy=True,
            last_success_at=timezone.now(),
            last_error="",
            unhealthy_alerted_at=None,
        )
    except Exception as exc:  # noqa: BLE001
        log.warning("email provider health update failed: %s", exc)


def mark_unhealthy(config_id, error: str) -> None:
    """Mark the provider unhealthy and alert its operator once per episode."""
    try:
        from apps.tenants.models import EmailProviderConfig
        from django.utils import timezone

        config = EmailProviderConfig.objects.filter(pk=config_id).first()
        if config is None:
            return
        already_alerted = config.unhealthy_alerted_at is not None and not config.healthy
        EmailProviderConfig.objects.filter(pk=config_id).update(
            healthy=False,
            last_error=scrub(error, config),
            last_error_at=timezone.now(),
            unhealthy_alerted_at=timezone.now() if not already_alerted else config.unhealthy_alerted_at,
        )
        if already_alerted:
            return
        from core import mailer

        isp = config.isp
        for address in mailer.alert_recipients(isp):
            mailer.send_raw(
                f"Your email provider is not sending for {isp.name}",
                (
                    f"Pingota could not send mail through your email provider. "
                    f"The last error was: {scrub(error, config)}\n\n"
                    "Mail is being held, not sent from the platform address. "
                    "Fix the provider settings in Settings > Notifications, then send a test email."
                ),
                address,
                isp=isp,
                force_platform=True,
                classification="critical",
                _budget_warning=True,
            )
    except Exception as exc:  # noqa: BLE001
        log.warning("email provider failure handling failed: %s", exc)
