"""Owner-only, local contact workspace with explicitly submitted email replies."""

import uuid
from email.utils import parseaddr
from urllib.parse import urlencode

from django import forms
from django.conf import settings
from django.contrib import messages
from django.core import signing
from django.core.exceptions import ValidationError
from django.core.paginator import Paginator
from django.db import DatabaseError, transaction
from django.db.models import Max, Q
from django.http import Http404, HttpResponseNotAllowed
from django.shortcuts import get_object_or_404, redirect, render
from django.urls import reverse
from django.utils.html import strip_tags

from apps.accounts.access import full_operations_access_required, require_operations_owner
from apps.notifications.models import EmailDelivery
from apps.notifications.services.audit import record_audit
from apps.notifications.services.email import queue_email, recipient_hmac

from .contact_bulk import handle_bulk, selection_token
from .contact_jobs import enqueue, new_provider, state_message
from .contact_translation import source_hash, translation_response, translations_for
from .models import ContactAIDraft, ContactMessage, ContactReply

STATUS_LABELS = {
    "new": "جديدة",
    "read": "مقروء",
    "in_progress": "قيد المتابعة",
    "closed": "مغلقة",
    "spam": "غير مرغوبة",
}
DELIVERY_LABELS = {
    "queued": "بانتظار الإرسال",
    "sending": "جارٍ الإرسال",
    "sent": "تم الإرسال",
    "failed": "تعذر الإرسال",
    "cancelled": "أُلغي الإرسال",
    "skipped": "تم تجاوز الإرسال",
    "disabled": "الإرسال غير مفعّل",
}
SALT = "contact-owner-reply.v1"


class ReplyForm(forms.Form):
    body = forms.CharField(
        label="نص الرد",
        max_length=5000,
        widget=forms.Textarea(attrs={"rows": 7, "dir": "auto", "placeholder": "اكتب ردك هنا…"}),
        error_messages={"required": "اكتب نص الرد أولًا.", "max_length": "الحد الأقصى ٥٠٠٠ حرف."},
    )
    language = forms.ChoiceField(
        label="لغة تنسيق البريد",
        choices=(("ar", "العربية"), ("en", "English"), ("fr", "Français")),
        widget=forms.HiddenInput,
    )
    request_token = forms.CharField(widget=forms.HiddenInput)


def _params(request):
    params = {}
    query = request.GET.get("q", "").strip()[:120]
    status = request.GET.get("status", "")
    if query:
        params["q"] = query
    if status in STATUS_LABELS:
        params["status"] = status
    page = request.GET.get("page", "")
    if page.isdecimal() and len(page) < 6:
        params["page"] = page
    return params


def _suffix(params):
    return "?" + urlencode(params) if params else ""


def _queryset(params):
    rows = ContactMessage.objects.all()
    if params.get("status"):
        rows = rows.filter(status=params["status"])
    if params.get("q"):
        query = params["q"]
        rows = rows.filter(
            Q(name__icontains=query)
            | Q(email__icontains=query)
            | Q(subject__icontains=query)
            | Q(message__icontains=query)
        )
    return rows.order_by("-created_at", "-pk")


def _detail_url(contact, params, model_admin):
    view = "admin:core_contactmessage_change" if model_admin else "notifications:contact_detail"
    return reverse(view, args=[contact.pk]) + _suffix(params)


def _context(request, model_admin, params):
    view = (
        "admin:core_contactmessage_changelist" if model_admin else "notifications:contact_inbox"
    )
    inbox_url = reverse(view)
    return {
        **(model_admin.admin_site.each_context(request) if model_admin else {}),
        "title": "رسائل التواصل",
        "inbox_url": inbox_url + _suffix(params),
        "inbox_clear_url": inbox_url,
        "status_choices": list(STATUS_LABELS.items()),
        "selected_status": params.get("status", ""),
        "query": params.get("q", ""),
    }


def inbox(request, model_admin):
    require_operations_owner(request.user)
    return _inbox(request, model_admin)


@full_operations_access_required
def operations_inbox(request):
    return _inbox(request, None)


def _inbox(request, model_admin):
    if request.method not in {"GET", "POST"}:
        return HttpResponseNotAllowed(["GET", "POST"])
    params = _params(request)
    rows_query = _queryset(params)
    if request.method == "POST":
        return handle_bulk(
            request, model_admin, params, rows_query, _context(request, model_admin, params)
        )
    maximum_pk = rows_query.aggregate(value=Max("pk"))["value"] or 0
    page = Paginator(rows_query.filter(pk__lte=maximum_pk), 25).get_page(params.get("page"))
    translations = translations_for(page.object_list, request.user)
    if request.GET.get("translation_status") == "1":
        return translation_response(translations)
    rows = [
        {
            "item": item,
            "status_label": STATUS_LABELS.get(item.status, "غير محددة"),
            "url": _detail_url(item, params, model_admin),
            "translation": translations[item.pk],
        }
        for item in page.object_list
    ]
    context = _context(request, model_admin, params)
    context.update(
        {
            "rows": rows,
            "page_obj": page,
            "selection_token": selection_token(request.user, params, maximum_pk),
            "can_bulk_delete": bool(model_admin and model_admin.has_delete_permission(request)),
            "new_count": ContactMessage.objects.filter(status=ContactMessage.Status.NEW).count(),
            "previous_page_url": (
                _suffix({**params, "page": page.previous_page_number()})
                if page.has_previous()
                else ""
            ),
            "next_page_url": (
                _suffix({**params, "page": page.next_page_number()}) if page.has_next() else ""
            ),
        }
    )
    return render(request, "admin/core/contact_inbox.html", context)


def _token(contact, user):
    return signing.dumps(
        {
            "contact": contact.pk,
            "user": user.pk,
            "recipient": recipient_hmac(contact.email),
            "id": str(uuid.uuid4()),
        },
        salt=SALT,
    )


def _read_token(token, contact, user):
    try:
        data = signing.loads(token, salt=SALT, max_age=86400)
        if (
            data["contact"] != contact.pk
            or data["user"] != user.pk
            or data["recipient"] != recipient_hmac(contact.email)
        ):
            raise ValueError
        return uuid.UUID(data["id"])
    except (signing.BadSignature, KeyError, ValueError, TypeError) as exc:
        raise ValidationError("انتهت صلاحية نموذج الرد أو تغيّرت بياناته. أعد فتح الرسالة.") from exc


def _queue_reply(request, contact, values):
    with transaction.atomic():
        contact = ContactMessage.objects.select_for_update().get(pk=contact.pk)
        reply_id = _read_token(values["request_token"], contact, request.user)
        existing = ContactReply.objects.filter(pk=reply_id).first()
        if existing:
            if (
                existing.contact_id != contact.pk
                or existing.created_by_id != request.user.pk
                or existing.body != values["body"]
                or existing.language != values["language"]
            ):
                raise ValidationError("هذا النموذج استُخدم لرد آخر. أعد فتح الرسالة لكتابة رد جديد.")
            return existing, False
        if not settings.EMAIL_DELIVERY_ENABLED:
            raise ValidationError("إرسال البريد غير مفعّل حاليًا. لم يُرسل الرد.")
        reply = ContactReply.objects.create(
            pk=reply_id,
            contact=contact,
            recipient_email=contact.email,
            body=values["body"],
            language=values["language"],
            created_by=request.user,
        )
        delivery = queue_email(
            message_type="contact_reply",
            recipient=reply.recipient_email,
            recipient_source="contact_reply",
            recipient_reference=str(reply.pk),
            language=reply.language,
            idempotency_key=f"contact-reply:{reply.pk}",
        )
        prefix = {"ar": "رد على", "en": "Re", "fr": "Re"}[reply.language]
        subject = strip_tags(contact.subject).replace("\r", " ").replace("\n", " ").strip()
        delivery.subject = f"{prefix}: {subject}"[:250]
        delivery.save(update_fields=["subject", "updated_at"])
        reply.delivery = delivery
        reply.save(update_fields=["delivery"])
        if contact.status in {ContactMessage.Status.NEW, ContactMessage.Status.READ}:
            contact.status = ContactMessage.Status.IN_PROGRESS
            contact.save(update_fields=["status", "updated_at"])
        record_audit(
            request=request,
            action="contact.reply_queued",
            object_type="ContactReply",
            object_reference=str(reply.pk),
            summary="The operator requested a contact email reply.",
            metadata={"status": delivery.status},
        )
        return reply, True


def detail(request, model_admin, object_id):
    require_operations_owner(request.user)
    return _detail(request, model_admin, object_id)


@full_operations_access_required
def operations_detail(request, object_id):
    return _detail(request, None, object_id)


def _detail(request, model_admin, object_id):
    if request.method not in {"GET", "POST"}:
        return HttpResponseNotAllowed(["GET", "POST"])
    try:
        contact = get_object_or_404(ContactMessage, pk=object_id)
    except (TypeError, ValueError) as exc:
        raise Http404 from exc
    translation = translations_for([contact], request.user)[contact.pk]
    draft = contact.ai_drafts.filter(purpose="reply", source_hash=source_hash(contact)).first()
    if request.method == "GET" and request.GET.get("translation_status") == "1":
        return translation_response({contact.pk: translation}, draft)
    if request.method == "GET":
        changed = ContactMessage.objects.filter(pk=contact.pk, status="new").update(status="read")
        if changed:
            contact.status = "read"
    if draft:
        draft.state_message = state_message(draft)
    params = _params(request)
    form = ReplyForm(
        initial={
            "language": (
                draft.detected_language
                if draft and draft.detected_language in {"ar", "en", "fr"}
                else "en"
                if draft and draft.detected_language
                else contact.language
            ),
            "request_token": _token(contact, request.user),
            "body": draft.body if draft and draft.status == "ready" else "",
        }
    )
    preview = ""
    if request.method == "POST":
        action = request.POST.get("action", "status" if "_save" in request.POST else "")
        if action == "draft":
            try:
                identity = _read_token(request.POST.get("request_token", ""), contact, request.user)
                draft_job, created = ContactAIDraft.objects.get_or_create(
                    pk=identity,
                    defaults={
                        "contact": contact,
                        "requested_by": request.user,
                        "language": "auto",
                        "purpose": "reply",
                        "provider": new_provider(),
                        "instructions": request.POST.get("instructions", "").strip()[:1000],
                        "source_hash": source_hash(contact),
                    },
                )
                if created:
                    enqueue(draft_job)
                messages.success(request, "طُلبت مسودة للمراجعة؛ لم يُرسل أي بريد.")
                return redirect(_detail_url(contact, params, model_admin) + "#reply-form")
            except ValidationError as exc:
                form.add_error(None, exc)
        elif action == "translate":
            try:
                _read_token(request.POST.get("request_token", ""), contact, request.user)
                with transaction.atomic():
                    retry = (
                        ContactAIDraft.objects.select_for_update()
                        .filter(pk=translation.pk, status="failed", purpose="translation")
                        .first()
                    )
                    if retry:
                        retry.status = "pending"
                        retry.lease = retry.started_at = retry.completed_at = None
                        retry.requested_by = request.user
                        retry.provider = new_provider()
                        retry.error_code = ""
                        retry.save(
                            update_fields=[
                                "status",
                                "lease",
                                "started_at",
                                "completed_at",
                                "requested_by",
                                "provider",
                                "error_code",
                            ]
                        )
                        enqueue(retry)
                return redirect(_detail_url(contact, params, model_admin))
            except ValidationError as exc:
                form.add_error(None, exc)
        elif action == "status":
            status = request.POST.get("status", "")
            if status in STATUS_LABELS:
                contact.status = status
                contact.save(update_fields=["status", "updated_at"])
                record_audit(
                    request=request,
                    action="contact.status_changed",
                    object_type="ContactMessage",
                    object_reference=str(contact.pk),
                    summary="The operator updated contact follow-up status.",
                    metadata={"status": status},
                )
                messages.success(request, "تم تحديث حالة الرسالة.")
                return redirect(_detail_url(contact, params, model_admin))
            messages.error(request, "اختر حالة صحيحة للرسالة.")
        elif action in {"preview", "send"}:
            form = ReplyForm(request.POST)
            if form.is_valid():
                try:
                    _read_token(form.cleaned_data["request_token"], contact, request.user)
                    if action == "preview":
                        preview = form.cleaned_data["body"]
                    else:
                        _, created = _queue_reply(request, contact, form.cleaned_data)
                        messages.success(
                            request,
                            "أُدرج الرد للإرسال بالبريد."
                            if created
                            else "الرد مسجّل مسبقًا؛ لم يُكرر الإرسال.",
                        )
                        return redirect(
                            _detail_url(contact, params, model_admin) + "#reply-history"
                        )
                except ValidationError as exc:
                    form.add_error(None, exc)
                except DatabaseError:
                    form.add_error(None, "تعذر تسجيل الرد الآن. لم يُنشأ إرسال جديد؛ حاول لاحقًا.")
        else:
            return HttpResponseNotAllowed(["GET"])
    rows = _queryset(params)
    older = rows.filter(
        Q(created_at__lt=contact.created_at) | Q(created_at=contact.created_at, pk__lt=contact.pk)
    ).first()
    newer = (
        rows.filter(
            Q(created_at__gt=contact.created_at)
            | Q(created_at=contact.created_at, pk__gt=contact.pk)
        )
        .order_by("created_at", "pk")
        .first()
    )
    replies = [
        {
            "item": reply,
            "status_label": DELIVERY_LABELS.get(reply.delivery.status, "الحالة غير متاحة")
            if reply.delivery
            else "سجل الإرسال غير متاح",
        }
        for reply in contact.replies.select_related("delivery").all()
    ]
    alert = EmailDelivery.objects.filter(
        idempotency_key=f"contact-admin-alert:{contact.pk}"
    ).first()
    context = _context(request, model_admin, params)
    context.update(
        {
            "ai_draft": draft,
            "translation": translation,
            "contact": contact,
            "contact_status_label": STATUS_LABELS.get(contact.status, "غير محددة"),
            "reply_form": form,
            "preview_body": preview,
            "replies": replies,
            "previous_message_url": _detail_url(newer, params, model_admin) if newer else "",
            "next_message_url": _detail_url(older, params, model_admin) if older else "",
            "email_enabled": settings.EMAIL_DELIVERY_ENABLED,
            "business_sender": parseaddr(settings.DEFAULT_FROM_EMAIL)[1],
            "business_alert_recipient": settings.OPERATIONS_EMAIL,
            "business_reply_to": settings.EMAIL_REPLY_TO
            or parseaddr(settings.DEFAULT_FROM_EMAIL)[1],
            "alert_status": DELIVERY_LABELS.get(alert.status, "")
            if alert
            else "لا يوجد سجل تنبيه لهذه الرسالة",
        }
    )
    return render(request, "admin/core/contact_detail.html", context)
