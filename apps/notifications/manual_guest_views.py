"""Manager-selected manual messages, isolated from automated delivery ledgers."""

from django.conf import settings
from django.contrib import messages
from django.core import signing
from django.core.exceptions import ValidationError
from django.core.paginator import Paginator
from django.http import Http404, HttpResponse
from django.shortcuts import get_object_or_404, redirect, render
from django.views.decorators.cache import never_cache
from django.views.decorators.http import require_http_methods

from apps.accounts.access import operations_access_required
from apps.integrations.hostaway.client import HostawayClient
from apps.integrations.hostaway.exceptions import HostawayError
from apps.notifications import manual_guest_source as source
from apps.notifications.manual_current_stays import current_stays
from apps.notifications.manual_guest_forms import MessageComposeForm, MessageSearchForm
from apps.notifications.manual_guest_presentation import manager_names, platform_label
from apps.notifications.manual_guest_search import cursor_token, read_cursor, search
from apps.notifications.models import ManualGuestMessage
from apps.notifications.services.audit import record_audit


def _context(request, title, **kwargs):
    from django.contrib import admin

    return {**admin.site.each_context(request), "title": title, **kwargs}


def _error(request, exc):
    text = (
        " ".join(exc.messages)
        if isinstance(exc, ValidationError)
        else "تعذّر قراءة المصدر حاليًا؛ لم تُرسل رسالة. أعد المحاولة لاحقًا."
    )
    messages.error(request, text)


@operations_access_required
@never_cache
@require_http_methods(["GET", "POST"])
def message_list(request):
    form = MessageSearchForm(request.POST if request.method == "POST" else None)
    current, current_error = None, False
    try:
        with HostawayClient(max_get_attempts=1, timeout=4) as client:
            current = current_stays(client)
    except (ValidationError, HostawayError):
        current_error = True
    candidates, continuation = None, None
    if request.method == "POST":
        try:
            if request.POST.get("continuation"):
                data = read_cursor(request.user, request.POST["continuation"])
                form = MessageSearchForm(
                    initial={
                        "query": data["query"],
                        "guest_phone": data["phone"],
                    }
                )
            elif form.is_valid():
                data = form.cleaned_data
                if data.get("hostaway_id"):
                    return redirect(
                        "notifications:guest_message_compose", hostaway_id=data["hostaway_id"]
                    )
            else:
                data = None
            if data is not None:
                query, phone = (
                    data.get("query", "").strip(),
                    data.get("phone", data.get("guest_phone", "")),
                )
                with HostawayClient() as client:
                    candidates, cursor = search(
                        client, query=query, phone=phone, after_id=data.get("cursor")
                    )
                if cursor:
                    continuation = cursor_token(request.user, query, phone, cursor)
        except (ValidationError, HostawayError, signing.BadSignature):
            messages.error(request, "تعذّر البحث أو انتهت صلاحيته؛ أعد البحث دون إرسال أي رسالة.")
    recent = Paginator(
        ManualGuestMessage.objects.select_related("requested_by").exclude(
            status__in={"draft", "previewing"}
        ),
        50,
    ).get_page(request.GET.get("page"))
    names = manager_names(row.requested_by for row in recent)
    for row in recent:
        row.status_label = source.STATES.get(row.status, "قيد المراجعة")
        row.purpose_label = source.PURPOSES.get(row.purpose, row.purpose)
        row.manager_label = names.get(row.requested_by_id, "مدير الموقع")
        row.language_label = dict(source.LANGUAGES).get(row.language, row.language)
    return render(
        request,
        "admin/notifications/guest_messages/list.html",
        _context(
            request,
            "رسائل الضيوف — إرسال يدوي",
            form=form,
            candidates=candidates,
            continuation=continuation,
            recent=recent,
            current=current,
            current_error=current_error,
        ),
    )


@operations_access_required
@never_cache
@require_http_methods(["GET", "POST"])
def message_compose(request, hostaway_id):
    try:
        with HostawayClient() as client:
            booking = source.booking_snapshot(
                hostaway_id, client=client, details=True, require_phone=False
            )
    except (ValidationError, HostawayError) as exc:
        _error(request, exc)
        return redirect("notifications:guest_messages")
    form = MessageComposeForm(
        request.POST if request.method == "POST" else None,
        initial={
            "hostaway_id": hostaway_id,
            "language": booking["language"],
            "purpose": "house_rules",
            "recipient_email": booking["guest_email"],
        },
    )
    if request.method == "POST" and form.is_valid():
        try:
            if form.cleaned_data["hostaway_id"] != hostaway_id:
                raise ValidationError("تغيّر اختيار الحجز؛ أعد فتحه.")
            with HostawayClient() as client:
                row = source.create(
                    request,
                    hostaway_id,
                    form.cleaned_data["language"],
                    form.cleaned_data["purpose"],
                    client=client,
                    note=form.cleaned_data["notice"],
                    destination=form.cleaned_data["destination"],
                )
            from .manual_guest_transport import prepare

            prepare(row.pk)
            record_audit(
                request=request,
                action="guest_message.prepared",
                object_type="manual_guest_message",
                object_reference=str(row.pk),
                summary="تجهيز رسالة ضيف يدوية",
                metadata={"status": "prepared"},
            )
            return redirect("notifications:guest_message_detail", request_id=row.pk)
        except (ValidationError, HostawayError) as exc:
            _error(request, exc)
    return render(
        request,
        "admin/notifications/guest_messages/compose.html",
        _context(
            request,
            "تجهيز رسالة للضيف",
            booking=booking,
            form=form,
            email_available=settings.EMAIL_DELIVERY_ENABLED is True,
        ),
    )


@operations_access_required
@never_cache
@require_http_methods(["GET", "POST"])
def message_detail(request, request_id):
    row = get_object_or_404(
        ManualGuestMessage.objects.select_related("requested_by"), pk=request_id
    )
    if request.method == "POST":
        try:
            if request.POST.get("action") == "send":
                if request.POST.get("confirm") != "yes" or row.requested_by_id != request.user.pk:
                    raise ValidationError("يلزم تأكيد المدير الذي جهّز هذه المعاينة.")
                from .manual_guest_transport import confirm

                confirm(row.pk, request)
                record_audit(
                    request=request,
                    action="guest_message.confirmed",
                    object_type="manual_guest_message",
                    object_reference=str(row.pk),
                    summary="اعتماد إرسال رسالة ضيف يدوية",
                    metadata={"status": "pending"},
                )
                messages.success(request, "ثُبّت طلب الإرسال اليدوي؛ راقب النتيجة في السجل أدناه.")
            elif request.POST.get("action") == "refresh":
                from .manual_guest_transport import refresh

                refresh(row.pk)
            else:
                raise ValidationError("الإجراء غير معروف.")
        except (ValidationError, HostawayError) as exc:
            _error(request, exc)
        return redirect("notifications:guest_message_detail", request_id=row.pk)
    email_preview = None
    if source.delivery_channel(row) == "email" and row.preview:
        from .manual_guest_email import build_message

        email_preview = build_message(row).alternatives[0][0]
    return render(
        request,
        "admin/notifications/guest_messages/detail.html",
        _context(
            request,
            "معاينة الرسالة وسجل الإرسال",
            row=row,
            manager_label=manager_names([row.requested_by]).get(row.requested_by_id, "مدير الموقع"),
            purpose_label=source.PURPOSES.get(row.purpose),
            status_label=source.STATES.get(row.status, "قيد المراجعة"),
            channel=source.delivery_channel(row),
            destination=row.source_snapshot.get("manual_destination", {}),
            platform_label=platform_label(row.source_snapshot["values"]["booking_platform"]),
            language_label=dict(source.LANGUAGES).get(row.language, row.language),
            email_accepted=source.delivery_channel(row) == "email" and row.status == "accepted",
            email_preview=email_preview,
            can_send=source.enabled()
            and row.status == "ready"
            and row.requested_by_id == request.user.pk,
        ),
    )


@operations_access_required
@never_cache
@require_http_methods(["GET"])
def message_media(request, request_id):
    row = get_object_or_404(ManualGuestMessage, pk=request_id)
    from .manual_guest_transport import media_bytes

    media = row.preview.get("media")
    try:
        raw = media_bytes(media)
    except ValidationError as exc:
        raise Http404 from exc
    response = HttpResponse(raw, content_type=media["media_type"])
    response["Content-Disposition"] = f'inline; filename="{media["filename"]}"'
    response["X-Content-Type-Options"] = "nosniff"
    response["Referrer-Policy"] = "no-referrer"
    return response
