"""Optional Celery entry point for the SMS outbox.

The application deliberately runs without a broker today, so this module only
exists when Celery is installed. The database row remains the source of truth:
if the broker or worker is missing, the scheduler drains the same row.
"""
from __future__ import annotations

try:  # pragma: no cover - depends on an optional deployment dependency
    from celery import shared_task
except ImportError:  # pragma: no cover
    shared_task = None


def _deliver(log_id: str) -> str:
    from apps.addons.services import process_sms_log

    return process_sms_log(log_id)


if shared_task is not None:  # pragma: no cover - optional Celery deployment
    deliver_sms_task = shared_task(
        autoretry_for=(Exception,),
        retry_backoff=True,
        retry_kwargs={"max_retries": 2},
        name="addons.deliver_sms",
    )(_deliver)
else:
    deliver_sms_task = None
