"""One clock policy for the whole deployment.

Storage and comparisons are UTC (``USE_TZ=True``: every aware datetime is
stored as a UTC instant and compared as an instant). Humans -- panel,
portal, SMS, tickets, CSV labels, and the assistant -- always see
``settings.TIME_ZONE`` (Africa/Nairobi, EAT) with the zone named.

The trap this module exists to remove: formatting a stored UTC datetime
with ``strftime`` / ``isoformat`` prints UTC wall-clock time, so the same
event reads 17:06 in the panel (template ``|date`` converts) and 14:06 in
a chat label, an SMS, or an AI tool result. Every human-facing format goes
through here; machine JSON stays an explicit UTC ISO instant.
"""
from __future__ import annotations

from datetime import date, datetime, time, timedelta, timezone

from django.conf import settings
from django.utils import timezone as dj_timezone
from django.utils.dateparse import parse_datetime

UTC = timezone.utc
DEFAULT_ZONE = "Africa/Nairobi"


def display_tz():
    """The zone humans see: ``settings.TIME_ZONE``, falling back to UTC."""
    try:
        from zoneinfo import ZoneInfo, ZoneInfoNotFoundError

        return ZoneInfo(getattr(settings, "TIME_ZONE", DEFAULT_ZONE) or DEFAULT_ZONE)
    except Exception:  # noqa: BLE001 - a bad zone name must not break every page
        return UTC


def display_zone_name() -> str:
    return getattr(settings, "TIME_ZONE", DEFAULT_ZONE) or DEFAULT_ZONE


def now_utc() -> datetime:
    return dj_timezone.now()


def local_now() -> datetime:
    """Current instant in the display zone."""
    return dj_timezone.now().astimezone(display_tz())


def today_local() -> date:
    return local_now().date()


def ensure_aware(dt: datetime | None, *, assume_naive_as_utc: bool = True) -> datetime | None:
    """Attach a zone to a naive datetime; aware values pass through.

    Naive values reaching this helper are legacy/DB-origin (stored UTC), so
    UTC is the safe assumption. User-entered wall times must go through
    :func:`parse_display_datetime` instead, which assumes the display zone.
    """
    if dt is None:
        return None
    if dj_timezone.is_naive(dt):
        return dt.replace(tzinfo=UTC if assume_naive_as_utc else display_tz())
    return dt


def to_display(dt: datetime | None) -> datetime | None:
    dt = ensure_aware(dt)
    return dt.astimezone(display_tz()) if dt else None


def to_utc(dt: datetime | None) -> datetime | None:
    dt = ensure_aware(dt)
    return dt.astimezone(UTC) if dt else None


def start_of_day(day: date | None = None, *, tz=None) -> datetime:
    """Aware midnight at the start of ``day`` (default: today, display zone)."""
    zone = tz or display_tz()
    if day is None:
        day = local_now().date()
    elif isinstance(day, datetime):
        day = day.astimezone(zone).date()
    return datetime.combine(day, time.min, tzinfo=zone)


def end_of_day(day: date | None = None, *, tz=None) -> datetime:
    return start_of_day(day, tz=tz) + timedelta(days=1) - timedelta(microseconds=1)


def parse_display_datetime(raw):
    """Parse user/legacy text; a naive value is wall time in the display zone."""
    if raw is None:
        return None
    if isinstance(raw, datetime):
        parsed = raw
    else:
        parsed = parse_datetime(str(raw).replace(" ", "T", 1)) if str(raw).strip() else None
    if parsed is None:
        return None
    if dj_timezone.is_naive(parsed):
        return parsed.replace(tzinfo=display_tz())
    return parsed


def format_display(dt: datetime | None, fmt: str = "%d %b %Y, %H:%M") -> str:
    """Human time in the display zone, labelled, e.g. '10 Dec 2026, 17:06 EAT'."""
    local = to_display(dt)
    if local is None:
        return ""
    label = local.strftime("%Z") or display_zone_name()
    return f"{local.strftime(fmt)} {label}"


def format_time(dt: datetime | None) -> str:
    local = to_display(dt)
    return local.strftime("%H:%M") if local else ""


def format_date(dt, fmt: str = "%d %b %Y") -> str:
    local = to_display(dt) if isinstance(dt, datetime) else dt
    return local.strftime(fmt) if local else ""


def iso_utc(dt: datetime | None) -> str:
    """Machine JSON instant: UTC with an explicit offset. Empty for None."""
    utc = to_utc(dt)
    return utc.isoformat() if utc else ""


def iso_display(dt: datetime | None) -> str:
    """ISO instant already converted to the display zone ('...+03:00').

    For text a human or the assistant reads directly, so its wall-clock
    digits are the panel's digits and no mental conversion is needed.
    """
    local = to_display(dt)
    return local.isoformat() if local else ""


def display_label() -> str:
    """'Africa/Nairobi (EAT, UTC+03:00)' for prompts and footnotes."""
    now = local_now()
    offset = now.strftime("%z")
    offset = f"{offset[:3]}:{offset[3:]}" if len(offset) == 5 else offset
    return f"{display_zone_name()} ({now.strftime('%Z')}, UTC{offset})"


def minutes_ago(dt: datetime | None) -> int | None:
    aware = ensure_aware(dt)
    if aware is None:
        return None
    return max(0, int((dj_timezone.now() - aware).total_seconds() // 60))


def daraja_timestamp() -> str:
    """Daraja STK timestamp: Safaricom validates against Kenyan (EAT) time.

    Generating it in UTC puts it three hours behind Daraja's clock and the
    password derived from it can be rejected as stale.
    """
    return local_now().strftime("%Y%m%d%H%M%S")
