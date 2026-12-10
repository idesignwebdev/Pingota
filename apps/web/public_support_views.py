"""Public support page, enquiry form, and data-blind quick help."""
from __future__ import annotations

import logging

from django.conf import settings
from django.http import JsonResponse
from django.shortcuts import redirect, render
from django.urls import reverse
from django.views.decorators.http import require_GET, require_POST

from apps.assistant.public_services import ask_public, public_available
from apps.helpdesk.forms import EnquiryForm
from core.mailer import notify_email, send_raw
from core.security import enforce_request_limit

log = logging.getLogger(__name__)


def _render_support(request, form=None, status=200):
    return render(
        request,
        "marketing/support.html",
        {
            "form": form or EnquiryForm(),
            "assistant_available": public_available(),
            "assistant_max_chars": int(getattr(settings, "AI_PUBLIC_MAX_MESSAGE_CHARS", 600)),
            "sent": request.GET.get("sent") == "1",
        },
        status=status,
    )


@require_GET
def support_page(request):
    return _render_support(request)


@require_POST
def enquiry_submit(request):
    # A hidden field real people never fill. Bots get the same page as a person.
    if (request.POST.get("website") or "").strip():
        return redirect(f"{reverse('public_support')}?sent=1")

    blocked = enforce_request_limit(
        request,
        "public_enquiry",
        limit=3,
        window=600,
        reason="website enquiries",
    )
    if blocked:
        return blocked

    form = EnquiryForm(request.POST)
    if not form.is_valid():
        return _render_support(request, form=form, status=400)

    enquiry = form.save()
    who = f"{enquiry.name} ({enquiry.company})" if enquiry.company else enquiry.name
    subject = f"Website enquiry from {who}"[:160]
    body = (
        f"Name: {enquiry.name}\n"
        f"Email: {enquiry.email}\n"
        f"Network: {enquiry.company or '-'}\n"
        f"Phone: {enquiry.phone or '-'}\n\n"
        f"{enquiry.message}\n"
    )
    recipient = notify_email()
    if recipient:
        send_raw(subject, body, recipient)
    else:
        log.warning("website enquiry %s saved but OPERATOR_ALERT_EMAIL is empty", enquiry.id)
    log.info("website enquiry received: %s", enquiry.id)
    return redirect(f"{reverse('public_support')}?sent=1")


@require_POST
def public_assistant_send(request):
    blocked = enforce_request_limit(
        request,
        "public_assistant",
        limit=int(getattr(settings, "AI_PUBLIC_PER_MINUTE", 6)),
        window=60,
        json=True,
        reason="public quick help",
    )
    if blocked:
        return blocked

    result = ask_public(request.POST.get("body"))
    return JsonResponse({"ok": result.ok, "reply": result.message, "code": result.code})
