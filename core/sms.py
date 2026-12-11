"""Minimal fail-safe SMS delivery helper for offline chat replies and voucher resends."""
from __future__ import annotations

import logging
import os

import httpx

log = logging.getLogger(__name__)


def send_sms(phone: str, message: str, *, isp=None) -> tuple[bool, str]:
    """Send an SMS via Africa's Talking or a configured webhook; never raises."""
    clean_phone = (phone or "").strip()
    if not clean_phone:
        return False, "No phone number provided."
    text = (message or "").strip()[:480]
    if not text:
        return False, "Message is empty."

    # A provider set by the platform admin in the platform portal wins over
    # the environment gateway, for notices as well as wallet sends.
    try:
        from apps.addons.providers import platform_provider

        configured = platform_provider()
    except Exception as exc:  # noqa: BLE001 - the gateway must never raise
        log.warning("Platform SMS provider lookup failed: %s", exc)
        configured = None
    if configured is not None:
        try:
            result = configured.send(clean_phone, text)
        except Exception as exc:  # noqa: BLE001
            log.warning("Platform SMS provider error: %s", exc)
            return False, "SMS could not be sent. Try again."
        if result.ok:
            return True, result.message or "SMS sent."
        return False, (result.error or result.message or "SMS could not be sent.")[:300]

    at_username = os.environ.get("AT_USERNAME", "").strip()
    at_api_key = os.environ.get("AT_API_KEY", "").strip()
    at_sender = os.environ.get("AT_SENDER_ID", "").strip()
    zt_userid = os.environ.get("ZETTATEL_USERID", "").strip()
    zt_password = os.environ.get("ZETTATEL_PASSWORD", "").strip()
    zt_apikey = os.environ.get("ZETTATEL_API_KEY", "").strip()
    zt_sender = os.environ.get("ZETTATEL_SENDER_ID", "ZETTATEL").strip()
    webhook_url = os.environ.get("SMS_WEBHOOK_URL", "").strip()

    if zt_userid and (zt_password or zt_apikey):
        try:
            payload = {
                "userid": zt_userid,
                "sendMethod": "quick",
                "mobile": clean_phone,
                "msg": text,
                "senderid": zt_sender,
                "msgType": "text",
                "duplicatecheck": "true",
                "output": "json",
            }
            if zt_apikey:
                payload["apikey"] = zt_apikey
            else:
                payload["password"] = zt_password
            with httpx.Client(timeout=8.0) as client:
                resp = client.post("https://portal.zettatel.com/SMSApi/send", data=payload)
            if resp.status_code < 400:
                try:
                    body = resp.json() if resp.content else {}
                except ValueError:
                    body = None
                if not isinstance(body, dict):
                    return False, "Zettatel sent an unreadable response."
                if body.get("invalidMobile"):
                    return False, "Zettatel rejected the phone number as invalid."
                status = str(body.get("status") or "").lower()
                code = str(body.get("statusCode") or "")
                if (status and status not in {"success", "ok"}) or (code and code != "200"):
                    return False, str(body.get("reason") or "Zettatel rejected the message.")[:300]
                return True, f"SMS sent via Zettatel to {clean_phone}"
            log.warning("Zettatel SMS failed: HTTP %s %s", resp.status_code, resp.text[:200])
            return False, f"Zettatel returned HTTP {resp.status_code}"
        except Exception as exc:  # noqa: BLE001
            log.warning("Zettatel SMS error: %s", exc)
            return False, str(exc)[:160]

    if at_username and at_api_key:
        try:
            at_number = clean_phone if clean_phone.startswith("+") else f"+{clean_phone}"
            at_url = (
                "https://api.sandbox.africastalking.com/version1/messaging"
                if at_username.strip().lower() == "sandbox"
                else "https://api.africastalking.com/version1/messaging"
            )
            payload = {"username": at_username, "to": at_number, "message": text}
            if at_sender:
                payload["from"] = at_sender
            with httpx.Client(timeout=8.0) as client:
                resp = client.post(
                    at_url,
                    data=payload,
                    headers={"apiKey": at_api_key, "Accept": "application/json"},
                )
            if resp.status_code < 400:
                try:
                    body = resp.json() if resp.content else {}
                except ValueError:
                    body = None
                recipients = ((body or {}).get("SMSMessageData") or {}).get("Recipients") or [] if isinstance(body, dict) else []
                first = recipients[0] if recipients and isinstance(recipients[0], dict) else {}
                code = str(first.get("statusCode") or "")
                first_status = str(first.get("status") or "").lower()
                accepted = code in {"100", "101", "102"} or (
                    not code and first_status in {"success", "sent", "queued", "processed"}
                )
                if not accepted:
                    return False, "Africa's Talking rejected the message."
                return True, f"SMS sent to {clean_phone}"
            log.warning("Africa's Talking SMS failed: HTTP %s %s", resp.status_code, resp.text[:200])
            return False, f"SMS gateway returned HTTP {resp.status_code}"
        except Exception as exc:  # noqa: BLE001
            log.warning("SMS delivery error: %s", exc)
            return False, str(exc)[:160]

    if webhook_url:
        try:
            with httpx.Client(timeout=8.0) as client:
                resp = client.post(
                    webhook_url,
                    json={"to": clean_phone, "message": text, "isp": getattr(isp, "slug", "")},
                )
            if resp.status_code < 400:
                return True, f"SMS queued via webhook for {clean_phone}"
            return False, f"SMS webhook returned HTTP {resp.status_code}"
        except Exception as exc:  # noqa: BLE001
            log.warning("SMS webhook error: %s", exc)
            return False, str(exc)[:160]

    log.info("SMS (no gateway configured) to %s: %s", clean_phone, text)
    return True, f"SMS logged for {clean_phone} (configure AT_USERNAME/AT_API_KEY or SMS_WEBHOOK_URL for live delivery)"
