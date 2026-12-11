"""Export everything one ISP owns, in a form that can be re-read years later.

The backup is deliberately a flat JSON document rather than a database dump:
it has to survive a change of database engine, a schema change and a support
person opening it in a text editor. Credentials are never included -- a backup
that sits in someone's Drive must not carry router passwords or Daraja keys.

Field lists are filtered against the live model, so a renamed column can never
turn a scheduled backup into a crash.
"""
from __future__ import annotations

import json

from django.core.serializers.json import DjangoJSONEncoder
from django.utils import timezone

#: Collections and the columns worth keeping. Anything absent from this map is
#: intentionally excluded, which is how encrypted secrets stay out.
SCHEMA = {
    "routers": (
        "tenants.Router",
        [
            "name",
            "host",
            "port",
            "api_user",
            "hotspot_profile",
            "hotspot_interface",
            "status",
            "enabled",
            "is_suspended",
            "maintenance_notice",
            "routeros_version",
            "board_name",
            "installed_at",
            "last_seen_at",
            "last_status",
            "site_name",
            "latitude",
            "longitude",
            "created_at",
        ],
    ),
    "packages": (
        "network.Package",
        [
            "name",
            "service_type",
            "kind",
            "price",
            "duration_minutes",
            "data_cap_mb",
            "download_kbps",
            "upload_kbps",
            "device_limit",
            "fup_action",
            "fup_download_kbps",
            "fup_upload_kbps",
            "fup_profile",
            "is_active",
            "sort_order",
        ],
    ),
    "customers": (
        "network.Customer",
        ["mac_address", "pppoe_username", "phone", "note", "first_seen", "last_seen"],
    ),
    "grants": (
        "network.AccessGrant",
        [
            "customer",
            "package",
            "router",
            "service_type",
            "hotspot_username",
            "pppoe_username",
            "support_code",
            "device_count",
            "state",
            "started_at",
            "expires_at",
            "data_used_mb",
            "fup_state",
            "revoked_reason",
            "created_at",
        ],
    ),
    "payments": (
        "billing.Payment",
        [
            "package",
            "customer",
            "grant",
            "provider",
            "settlement_rail",
            "reference",
            "provider_reference",
            "mpesa_receipt",
            "amount",
            "currency",
            "status",
            "phone",
            "created_at",
            "paid_at",
        ],
    ),
    "vouchers": (
        "network.Voucher",
        [
            "code",
            "package",
            "batch",
            "state",
            "expires_on",
            "redeemed_by",
            "redeemed_at",
            "grant",
            "created_at",
        ],
    ),
    "conversations": (
        "network.Conversation",
        [
            "router",
            "customer",
            "mac_address",
            "ip_address",
            "phone",
            "status",
            "unread_agent",
            "offline_fallback",
            "created_at",
            "updated_at",
            "closed_at",
        ],
    ),
    "quick_replies": ("network.QuickReply", ["title", "body"]),
}

#: Time series and chat bodies get a cap so one busy network cannot produce a
#: 400 MB download. Audit rows are the exception: they are the point of a backup.
ROW_LIMITS = {"events": 5000, "messages": 5000}


def _model(label: str):
    from django.apps import apps

    return apps.get_model(label)


class BackupJSONEncoder(DjangoJSONEncoder):
    """Django's encoder plus MongoDB's ObjectId.

    Django's own User table takes an ObjectId key on MongoDB
    (config/apps.py), so every foreign key to a user -- an audit actor, a
    voucher's redeemer -- reaches this encoder as an ObjectId, which Django's
    encoder cannot represent.
    """

    def default(self, obj):
        if obj.__class__.__name__ == "ObjectId":
            return str(obj)
        return super().default(obj)


def dump_isp_backup(payload: dict) -> str:
    """Serialize a backup document. Every writer must go through this."""
    return json.dumps(payload, cls=BackupJSONEncoder, indent=2, ensure_ascii=False)


def _rows(queryset, fields: list[str], limit: int | None = None) -> list[dict]:
    """Project only the columns this model actually has today."""
    available = {field.name for field in queryset.model._meta.get_fields()}
    keep = [field for field in fields if field in available]
    if limit:
        queryset = queryset[:limit]
    return list(queryset.values(*keep))


def build_isp_backup(isp) -> dict:
    """Return a JSON-ready document for one ISP. Never includes credentials."""
    from apps.network.models import Conversation, Message

    data: dict = {
        "meta": {
            "generated_at": timezone.now().isoformat(),
            "isp": {"name": isp.name, "slug": isp.slug, "currency": isp.currency},
            "format": 1,
            "note": "Router API passwords, tunnel keys and payment gateway secrets are excluded.",
        }
    }
    counts: dict[str, int] = {}

    for key, (label, fields) in SCHEMA.items():
        model = _model(label)
        rows = _rows(model.objects.filter(isp=isp), fields)
        data[key] = rows
        counts[key] = len(rows)

    messages = _rows(
        Message.objects.filter(conversation__isp=isp).select_related("conversation"),
        ["conversation", "sender_type", "body", "created_at"],
        limit=ROW_LIMITS["messages"],
    )
    data["messages"] = messages
    counts["messages"] = len(messages)

    events = _rows(
        isp.events.all().order_by("-created_at"),
        ["grant", "router", "event", "level", "detail", "created_at"],
        limit=ROW_LIMITS["events"],
    )
    data["events"] = events
    counts["events"] = len(events)

    from apps.tenants.models import AuditLog

    audit = _rows(
        AuditLog.objects.filter(isp=isp).order_by("-created_at"),
        ["actor", "router", "action", "target", "detail", "created_at"],
    )
    data["audit_log"] = audit
    counts["audit_log"] = len(audit)

    data["meta"]["counts"] = counts
    return data


def backup_filename(isp) -> str:
    stamp = timezone.localtime(timezone.now()).strftime("%Y%m%d-%H%M")
    return f"pingota-{isp.slug}-{stamp}.json"
