"""Platform controls for the quick-help assistant: global and per-tenant."""
from __future__ import annotations

from datetime import datetime, time

from django.conf import settings
from django.contrib import messages
from django.db.models import Count, Sum
from django.shortcuts import get_object_or_404, redirect, render
from django.utils import timezone
from django.views.decorators.http import require_GET, require_POST

from django.db.models import Q

from apps.assistant import client as ai_client
from apps.assistant.models import AIFeedback, AIMessage, AIConversation, AIPolicy, AISetting, AIToolCall
from apps.assistant.services import global_ai_enabled, set_global_ai
from apps.tenants.models import Isp, PlatformAuditLog
from apps.web.platform_views import owner_required, paginate, platform_required, write_platform_audit


def _today():
    return timezone.make_aware(datetime.combine(timezone.localdate(), time.min))


def _ai_config() -> dict:
    url = ""
    protocol = ai_client.protocol_name()
    if (getattr(settings, "AI_API_URL", "") or "").strip():
        try:
            url = ai_client.endpoint(protocol)
        except Exception:  # noqa: BLE001 - configuration display must not break the page
            url = ""
    return {
        "protocol": protocol,
        "url": url,
        "model": getattr(settings, "AI_MODEL", ""),
        "key_set": bool((getattr(settings, "AI_API_KEY", "") or "").strip()),
        "embeddings": bool(getattr(settings, "AI_EMBEDDINGS_ENABLED", False)),
    }


@platform_required
@require_GET
def ai_overview(request):
    start = _today()
    policies = {policy.isp_id: policy for policy in AIPolicy.objects.all()}
    usage = {
        row["conversation__isp_id"]: int(row["total"] or 0)
        for row in AIMessage.objects.filter(role="assistant", created_at__gte=start)
        .values("conversation__isp_id")
        .annotate(total=Sum("tokens"))
    }
    tool_counts = {
        row["isp_id"]: row["count"]
        for row in AIToolCall.objects.filter(created_at__gte=start)
        .values("isp_id")
        .annotate(count=Count("id"))
    }
    rows = []
    for isp in Isp.objects.order_by("name")[:200]:
        policy = policies.get(isp.id)
        rows.append(
            {
                "isp": isp,
                "policy": policy,
                "enabled": True if policy is None else policy.enabled,
                "budget": policy.daily_token_budget if policy else None,
                "retention": policy.retention_days if policy else None,
                "tokens": usage.get(isp.id, 0),
                "tool_calls": tool_counts.get(isp.id, 0),
            }
        )
    return render(
        request,
        "admin/platform_ai.html",
        {
            "platform_nav": "ai",
            "global_enabled": global_ai_enabled(),
            "ai_config": _ai_config(),
            "rows": rows,
            "total_tokens": sum(usage.values()),
            "audit": PlatformAuditLog.objects.filter(action__startswith="ai.")[:20],
            "history": PlatformAuditLog.objects.filter(action__startswith="ai.").order_by("-created_at")[:50],
            "ai_setting": AISetting.objects.first(),
            "recent_feedback": AIFeedback.objects.select_related("message__conversation__isp").order_by("-created_at")[:10],
            "recent_tool_calls": AIToolCall.objects.select_related("isp").order_by("-created_at")[:10],
        },
    )


@owner_required
@require_POST
def ai_global_toggle(request):
    enabled = request.POST.get("enabled") == "on"
    set_global_ai(enabled)
    write_platform_audit(
        request, "ai.global", target="assistant", detail=f"enabled={enabled}"
    )
    messages.success(request, "Quick help is on for every tenant." if enabled else "Quick help is off for every tenant.")
    return redirect("platform:ai")


@owner_required
@require_POST
def ai_tenant_toggle(request, isp_id):
    isp = get_object_or_404(Isp, pk=isp_id)
    enabled = request.POST.get("enabled") == "on"
    policy, _ = AIPolicy.objects.get_or_create(isp=isp)
    policy.enabled = enabled
    policy.save(update_fields=["enabled", "updated_at"])
    write_platform_audit(
        request, "ai.tenant", target=isp.slug, detail=f"enabled={enabled}"
    )
    messages.success(request, f"Quick help {'enabled' if enabled else 'disabled'} for {isp.name}.")
    return redirect("platform:ai")


@owner_required
@require_POST
def ai_policy_save(request, isp_id):
    isp = get_object_or_404(Isp, pk=isp_id)
    try:
        budget = int(request.POST.get("daily_token_budget") or 60000)
        retention = int(request.POST.get("retention_days") or 30)
    except (TypeError, ValueError):
        messages.error(request, "Enter whole numbers for the budget and retention.")
        return redirect("platform:ai")
    if not (1000 <= budget <= 10_000_000):
        messages.error(request, "The daily budget must be between 1,000 and 10,000,000 tokens.")
        return redirect("platform:ai")
    if not (1 <= retention <= 365):
        messages.error(request, "Retention must be between 1 and 365 days.")
        return redirect("platform:ai")
    policy, _ = AIPolicy.objects.get_or_create(isp=isp)
    policy.daily_token_budget = budget
    policy.retention_days = retention
    policy.save(update_fields=["daily_token_budget", "retention_days", "updated_at"])
    write_platform_audit(
        request,
        "ai.policy",
        target=isp.slug,
        detail=f"budget={budget}; retention={retention}d",
    )
    messages.success(request, f"Quick help limits saved for {isp.name}.")
    return redirect("platform:ai")


@platform_required
@require_GET
def ai_conversations(request):
    q = (request.GET.get("q") or "").strip()
    isp_slug = (request.GET.get("tenant") or "").strip()
    conversations = AIConversation.objects.select_related("isp", "user").order_by("-updated_at")
    if isp_slug:
        conversations = conversations.filter(isp__slug=isp_slug)
    if q:
        conversations = conversations.filter(
            Q(title__icontains=q) | Q(isp__name__icontains=q) | Q(user__username__icontains=q)
        )
    page_obj, querystring = paginate(request, conversations, per_page=25)
    return render(
        request,
        "admin/platform_ai_conversations.html",
        {
            "platform_nav": "ai",
            "conversations": page_obj,
            "page_obj": page_obj,
            "querystring": querystring,
            "q": q,
            "tenant_slug": isp_slug,
            "tenants": Isp.objects.order_by("name"),
        },
    )


@platform_required
@require_GET
def ai_conversation_detail(request, conversation_id):
    conversation = get_object_or_404(
        AIConversation.objects.select_related("isp", "user"), pk=conversation_id
    )
    return render(
        request,
        "admin/platform_ai_conversation.html",
        {
            "platform_nav": "ai",
            "conversation": conversation,
            "messages": conversation.messages.order_by("created_at"),
            "tool_calls": conversation.tool_calls.order_by("created_at"),
        },
    )


@platform_required
@require_GET
def ai_feedback(request):
    rating = (request.GET.get("rating") or "").strip()
    feedback = AIFeedback.objects.select_related("message__conversation__isp").order_by("-created_at")
    if rating in {"up", "down"}:
        feedback = feedback.filter(rating=rating)
    page_obj, querystring = paginate(request, feedback, per_page=25)
    return render(
        request,
        "admin/platform_ai_feedback.html",
        {
            "platform_nav": "ai",
            "feedback": page_obj,
            "page_obj": page_obj,
            "querystring": querystring,
            "rating": rating,
            "up_count": AIFeedback.objects.filter(rating="up").count(),
            "down_count": AIFeedback.objects.filter(rating="down").count(),
        },
    )
