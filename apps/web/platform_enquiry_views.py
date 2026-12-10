"""Platform inbox for enquiries sent from the public marketing site."""
from __future__ import annotations

from django.contrib import messages
from django.db.models import Q
from django.shortcuts import get_object_or_404, redirect, render
from django.utils import timezone
from django.views.decorators.http import require_GET, require_POST

from apps.helpdesk.models import Enquiry
from apps.web.platform_views import platform_required, write_platform_audit


@platform_required
@require_GET
def enquiry_inbox(request):
    status = (request.GET.get("status") or "new").strip().lower()
    if status not in {"new", "handled", "closed", "all"}:
        status = "new"
    q = (request.GET.get("q") or "").strip()
    enquiries = Enquiry.objects.order_by("-created_at")
    if status != "all":
        enquiries = enquiries.filter(status=status)
    if q:
        enquiries = enquiries.filter(
            Q(name__icontains=q)
            | Q(email__icontains=q)
            | Q(company__icontains=q)
            | Q(message__icontains=q)
        )
    counts = {
        "new": Enquiry.objects.filter(status="new").count(),
        "handled": Enquiry.objects.filter(status="handled").count(),
        "closed": Enquiry.objects.filter(status="closed").count(),
    }
    return render(
        request,
        "admin/platform_enquiries.html",
        {
            "platform_nav": "enquiries",
            "status": status,
            "q": q,
            "enquiries": enquiries[:100],
            "counts": counts,
        },
    )


@platform_required
@require_POST
def enquiry_update(request, enquiry_id):
    enquiry = get_object_or_404(Enquiry, pk=enquiry_id)
    status = (request.POST.get("status") or "").strip().lower()
    if status not in {value for value, _ in Enquiry.STATUS}:
        messages.error(request, "Choose a valid enquiry state.")
        return redirect("platform:enquiries")
    enquiry.status = status
    if status in {"handled", "closed"}:
        enquiry.handled_by = request.user
        enquiry.handled_at = timezone.now()
    else:
        enquiry.handled_by = None
        enquiry.handled_at = None
    enquiry.save(update_fields=["status", "handled_by", "handled_at", "updated_at"])
    write_platform_audit(
        request,
        "enquiry.status",
        target=str(enquiry.id),
        detail=f"status={status}",
    )
    messages.success(request, f"Enquiry from {enquiry.name} marked {status}.")
    return redirect("platform:enquiries")
