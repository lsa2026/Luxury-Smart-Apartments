"""Operations-only selector across Hostaway channels and extension review."""

from datetime import date, timedelta
from decimal import Decimal
from types import SimpleNamespace
from urllib.parse import urlencode

from django import forms
from django.contrib import messages
from django.core import signing
from django.shortcuts import get_object_or_404, redirect, render
from django.utils import timezone, translation

from apps.accounts.access import operations_access_required
from apps.integrations.hostaway.client import HostawayClient
from apps.notifications.services.audit import record_audit
from apps.payments.morning_validation import MorningBillingFields, validate_value

from .booking_forms import BillingAddressForm
from .extension_contact_source import (
    contact_values,
    field_provenance,
    merge_contact_fields,
    root_contact_source,
)
from .extension_recovery import approve_reprice, can_reprice, reprice
from .manual_bookings import (
    create_manual_booking_in_hostaway,
    finalize_manual_booking_draft,
    recheck_manual_booking_draft,
)
from .models import StayExtension
from .morning_billing import address_context
from .operations_forms import ManualBookingFinalizeForm
from .services.availability import (
    AVAILABLE,
    CALENDAR_INCOMPLETE,
    HOSTAWAY_TEMPORARILY_UNAVAILABLE,
    INVENTORY_CONFLICT,
    MESSAGES,
    UNAVAILABLE_DATES,
)
from .stay_extension_communications import context
from .stay_extensions import (
    ExtensionAvailabilityError,
    UnsupportedStaySource,
    digest,
    eligible_source,
    guest_initial,
    read_source,
    refresh_chain,
    start_extension,
    unsupported_source_reason,
)

TICKET_SALT = "reservations.extension-source.v1"
CURSOR_SALT = "reservations.extension-selector.v1"


def _availability_message(reason_code):
    if reason_code == UNAVAILABLE_DATES:
        return (
            "الشقة غير متاحة للتمديد في التواريخ المطلوبة. "
            "راجع التقويم واختر تاريخ خروج أقرب إذا كانت هناك ليالٍ متاحة."
        )
    if reason_code in {CALENDAR_INCOMPLETE, HOSTAWAY_TEMPORARILY_UNAVAILABLE, INVENTORY_CONFLICT}:
        return "تعذر التحقق من توفر الشقة للفترة المطلوبة. أعد فحص التوفر بعد قليل."
    if reason_code != AVAILABLE and reason_code in MESSAGES:
        return MESSAGES[reason_code][0]
    return "تعذر التحقق من التوفر والسعر للفترة المطلوبة. أعد الفحص بعد قليل."


class ExtensionPriceForm(forms.Form):
    reviewed_quote_id = forms.UUIDField(widget=forms.HiddenInput)
    previous_total = forms.DecimalField(max_digits=14, decimal_places=4, widget=forms.HiddenInput)
    final_total_price = forms.DecimalField(
        label="السعر النهائي للتمديد",
        max_digits=12,
        decimal_places=2,
        min_value=Decimal("0.01"),
        widget=forms.NumberInput(attrs={"step": "0.01", "min": "0.01", "inputmode": "decimal"}),
    )

    def __init__(self, *args, draft, **kwargs):
        super().__init__(*args, **kwargs)
        self.initial.update(
            reviewed_quote_id=draft.quote_id,
            previous_total=draft.final_total_price,
            final_total_price=draft.final_total_price.quantize(Decimal("0.01")),
        )
        self.fields["final_total_price"].help_text = (
            f"الإجمالي لكل ليالي التمديد بعملة {draft.currency}. "
            "يمكنك اعتماد سعر أقل أو أعلى من سعر النظام؛ يُستخدم للحجز ورابط الدفع."
        )


class ExtensionGuestForm(ManualBookingFinalizeForm):
    extension_contact_revision = forms.IntegerField(min_value=1, widget=forms.HiddenInput)
    final_total_price = forms.DecimalField(
        label="إجمالي السعر النهائي للتمديد",
        max_digits=14,
        decimal_places=2,
        min_value=Decimal("0.01"),
        widget=forms.NumberInput(attrs={"step": "0.01", "min": "0.01"}),
    )

    def __init__(self, *args, **kwargs):
        super().__init__(*args, **kwargs)
        self.initial["extension_contact_revision"] = (
            getattr(self.draft, "extension_contact_provenance", {}) or {}
        ).get("revision")
        approved = MorningBillingFields(customer=True)
        for name in ("guest_first_name", "guest_last_name", "guest_email"):
            self.fields[name] = approved.fields[name]
        for name, field in BillingAddressForm().fields.items():
            field.widget.attrs["data-extension-optional-billing"] = ""
            self.fields[name] = forms.CharField(
                label=field.label,
                widget=field.widget,
                required=False,
                strip=False,
                help_text=(
                    "اكتب المنطقة بأحرف إنجليزية دون مسافات. مثال Riyadh."
                    if name == "billing_state"
                    else field.help_text
                ),
            )

    def clean(self):
        cleaned = super().clean()
        for name in ("guest_first_name", "guest_last_name", "guest_email"):
            if name in cleaned:
                try:
                    cleaned[name] = validate_value(name, cleaned[name])
                except forms.ValidationError as exc:
                    self.add_error(name, exc)
        billing = BillingAddressForm(cleaned)
        cleaned["billing_address"] = dict(billing.cleaned_data) if billing.is_valid() else {}
        return cleaned


class ExtensionDatesForm(ExtensionGuestForm):
    check_out = forms.DateField(
        label="تاريخ الخروج الجديد", widget=forms.DateInput(attrs={"type": "date"})
    )
    guests = forms.IntegerField(label="عدد الضيوف", min_value=1, max_value=20)
    source_ticket = forms.CharField(widget=forms.HiddenInput)

    def __init__(self, *args, raw=None, **kwargs):
        raw = raw or {}
        values = contact_values(raw)
        draft = SimpleNamespace(
            billing_address={
                key: value for key, value in values.items() if key.startswith("billing_")
            },
            final_total_price=Decimal("0"),
            currency=str(raw.get("currency") or "SAR"),
            **guest_initial(raw),
        )
        super().__init__(*args, draft=draft, **kwargs)
        self.fields.pop("final_total_price")
        self.fields.pop("extension_contact_revision")


def _source_ticket(request, snapshot, *, contact_raw, displayed_values):
    return signing.dumps(
        {
            "user": str(request.user.pk),
            "id": snapshot["id"],
            "fingerprint": digest(snapshot),
            "contact_root_id": contact_raw["id"],
            "contact_fields": field_provenance(
                displayed_values, user_id=request.user.pk, root_id=contact_raw["id"]
            ),
        },
        salt=TICKET_SALT,
    )


@operations_access_required
@translation.override("ar")
def source_list(request):
    rows, selected, error, next_url = [], None, "", ""
    query = request.GET.get("q", "").strip()[:100]
    channel = request.GET.get("channel", "").strip()[:80]
    listing = request.GET.get("listing", "").strip()[:20]
    dates_form = None
    try:
        if request.method == "POST":
            dates_form = ExtensionDatesForm(request.POST)
            if dates_form.is_valid():
                ticket = signing.loads(
                    dates_form.cleaned_data["source_ticket"], salt=TICKET_SALT, max_age=900
                )
                if ticket["user"] != str(request.user.pk):
                    raise ValueError("source_ticket_invalid")
                raw = read_source(int(ticket["id"]))
                snapshot, property_obj = eligible_source(raw)
                if digest(snapshot) != ticket["fingerprint"]:
                    raise ValueError("source_changed")
                contact_raw = root_contact_source(raw)
                if ticket.get("contact_root_id") != contact_raw["id"]:
                    raise ValueError("contact_root_changed")
                guest_data = merge_contact_fields(
                    dates_form.cleaned_data,
                    contact_raw,
                    baseline=ticket.get("contact_fields"),
                    user_id=request.user.pk,
                    root_id=contact_raw["id"],
                )
                posted_values = {
                    **dates_form.cleaned_data,
                    **dates_form.cleaned_data["billing_address"],
                }
                posted_hashes = field_provenance(
                    posted_values, user_id=request.user.pk, root_id=contact_raw["id"]
                )
                explicit_fields = {
                    key
                    for key, value in posted_hashes.items()
                    if value != ticket["contact_fields"][key]
                }
                # Validate the merged current fields as strictly as owner input.
                check = ExtensionDatesForm(
                    {**request.POST.dict(), **guest_data, **guest_data["billing_address"]}
                )
                if not check.is_valid():
                    raise ValueError("current_contact_requires_review")
                selected = {
                    "snapshot": snapshot,
                    "property": property_obj,
                    "guest": guest_initial(raw),
                }
                if (
                    property_obj.person_capacity
                    and dates_form.cleaned_data["guests"] > property_obj.person_capacity
                ):
                    raise ValueError("capacity_exceeded")
                extension = start_extension(
                    raw=raw,
                    check_out=dates_form.cleaned_data["check_out"],
                    guests=dates_form.cleaned_data["guests"],
                    actor=request.user,
                    guest_data=check.cleaned_data,
                    contact_source=contact_raw,
                    explicit_contact_fields=explicit_fields,
                )
                record_audit(
                    request=request,
                    action="stay_extension.draft_created",
                    object_type="StayExtension",
                    object_reference=str(extension.pk),
                    summary="فحص التوفر وتجهيز تمديد مستقل؛ لم يُنشأ حجز خارجي.",
                )
                return redirect("notifications:stay_extension_detail", extension_id=extension.pk)
            error = "راجع تاريخ الخروج وعدد الضيوف ثم أعد فحص التوفر."
        selected_id = request.GET.get("source", "")
        if selected_id:
            if not selected_id.isascii() or not selected_id.isdigit() or len(selected_id) > 18:
                raise ValueError("source_invalid")
            raw = read_source(int(selected_id))
            snapshot, property_obj = eligible_source(raw)
            selected = {"snapshot": snapshot, "property": property_obj, "guest": guest_initial(raw)}
            if dates_form is None:
                contact_raw = root_contact_source(raw)
                dates_form = ExtensionDatesForm(
                    raw=contact_raw,
                    initial={
                        "guests": min(snapshot["guests"], 20),
                        "check_out": date.fromisoformat(snapshot["departure_date"])
                        + timedelta(days=1),
                    },
                )
                dates_form.initial["source_ticket"] = _source_ticket(
                    request,
                    snapshot,
                    contact_raw=contact_raw,
                    displayed_values=dates_form.initial,
                )
            dates_form.fields["check_out"].widget.attrs["min"] = (
                date.fromisoformat(snapshot["departure_date"]) + timedelta(days=1)
            ).isoformat()
        else:
            binding = digest(
                {
                    "q": query,
                    "channel": channel,
                    "listing": listing,
                    "day": timezone.localdate().isoformat(),
                    "user": str(request.user.pk),
                }
            )
            after_id, seen = None, []
            if request.GET.get("cursor"):
                cursor = signing.loads(request.GET["cursor"], salt=CURSOR_SALT, max_age=3600)
                if cursor["binding"] != binding:
                    raise ValueError("cursor_changed")
                after_id, seen = cursor["after"], cursor["seen"]
            with HostawayClient() as client:
                if query.isascii() and query.isdigit() and not after_id:
                    raw_rows = [client.get_reservation_invoice_data(int(query))["result"]]
                    exact = True
                else:
                    raw_rows = client.guest_stay_page(
                        timezone.localdate() - timedelta(days=1),
                        timezone.localdate() + timedelta(days=1),
                        after_id=after_id,
                    )
                    exact = False
            ids = [raw.get("id") for raw in raw_rows]
            if any(type(value) is not int or value <= 0 for value in ids) or len(ids) != len(
                set(ids)
            ):
                raise ValueError("source_page_invalid")
            if raw_rows and not exact:
                if ids[-1] in seen or ids[-1] == after_id:
                    raise ValueError("cursor_did_not_advance")
                cursor = signing.dumps(
                    {"after": ids[-1], "seen": seen + [ids[-1]], "binding": binding},
                    salt=CURSOR_SALT,
                    compress=True,
                )
                next_url = "?" + urlencode(
                    {"q": query, "channel": channel, "listing": listing, "cursor": cursor}
                )
            for raw in raw_rows:
                try:
                    snapshot, property_obj = eligible_source(raw, for_display=True)
                except ValueError:
                    continue
                guest = guest_initial(raw)
                name = f"{guest['guest_first_name']} {guest['guest_last_name']}".strip()
                if query and not exact and query.casefold() not in name.casefold():
                    continue
                channel_aliases = {
                    "بوكنق": "booking",
                    "بوكينج": "booking",
                    "إير بي إن بي": "airbnb",
                    "اير بي ان بي": "airbnb",
                    "موقعنا": "direct",
                }
                channel_match = channel_aliases.get(channel.casefold(), channel.casefold())
                if channel_match and channel_match not in snapshot["channel_name"].casefold():
                    continue
                if listing and listing != str(snapshot["listing_map_id"]):
                    continue
                rows.append(
                    {
                        "snapshot": snapshot,
                        "property": property_obj,
                        "name": name,
                        "blocked_reason": unsupported_source_reason(raw),
                    }
                )
    except UnsupportedStaySource as exc:
        error = str(exc)
        next_url = ""
    except ExtensionAvailabilityError as exc:
        error = _availability_message(str(exc))
        next_url = ""
    except ValueError as exc:
        error = {
            "previous_extension_not_active": (
                "تعذر اعتماد التمديد السابق داخل سلسلة الحجز. "
                "يلزم مراجعة ربطه وإثبات سداده؛ لم يُنشأ تمديد جديد أو رابط دفع."
            ),
        }.get(str(exc), "تعذر إكمال القراءة أو تغير الحجز. أعد البحث؛ لم يُنشأ حجز أو دفع أو رسالة.")
        next_url = ""
    except Exception:
        # No raw provider data, contact, or signed ticket enters logs/errors.
        error = "تعذر إكمال القراءة أو تغير الحجز. أعد البحث؛ لم يُنشأ حجز أو دفع أو رسالة."
        next_url = ""
    return render(
        request,
        "admin/reservations/stay_extension_sources.html",
        {
            "title": "تمديد الحجز",
            "rows": rows,
            "selected": selected,
            "form": dates_form,
            "error": error,
            "next_url": next_url,
            "query": query,
            "channel": channel,
            "listing": listing,
            **address_context(request),
        },
    )


@operations_access_required
@translation.override("ar")
def detail(request, extension_id):
    extension = get_object_or_404(
        StayExtension.objects.select_related(
            "draft__quote", "chain__property", "reservation__booking_intent"
        ),
        pk=extension_id,
    )
    draft = extension.draft
    form = ExtensionGuestForm(draft=draft)
    price_form = ExtensionPriceForm(draft=draft)
    if request.method == "POST":
        action = request.POST.get("action")
        if action == "recheck":
            result = (
                reprice(extension.pk, actor=request.user)
                if extension.reservation_id
                else recheck_manual_booking_draft(draft_id=draft.pk, actor=request.user)
            )
            if result.code == "rechecked":
                messages.success(
                    request, "حُدّث التوفر والسعر. راجع بيانات الضيف والسعر النهائي مجددًا."
                )
                return redirect("notifications:stay_extension_detail", extension_id=extension.pk)
            if result.code == "unavailable":
                reason_code = (
                    result.availability_reason_code
                    if extension.reservation_id
                    else result.availability.reason_code
                )
                messages.error(request, _availability_message(reason_code))
            else:
                messages.error(request, "تعذر تحديث التوفر والسعر. لم يُنشأ حجز جديد.")
        elif action == "create":
            if request.POST.get("confirm_independent_booking") != "yes":
                messages.error(request, "أكد مراجعة الحجز المستقل قبل إنشائه.")
            else:
                price_form = ExtensionPriceForm(request.POST, draft=draft)
                if not price_form.is_valid():
                    messages.error(request, "راجع السعر النهائي وأعد تأكيد العرض الحالي.")
                    return redirect(
                        "notifications:stay_extension_detail", extension_id=extension.pk
                    )
                reviewed_quote_id = price_form.cleaned_data["reviewed_quote_id"]
                if not approve_reprice(extension.pk, **price_form.cleaned_data):
                    messages.error(
                        request,
                        "تغير السعر أو حالة العملية، أو انتهت صلاحية العرض. "
                        "راجع الصفحة والسعر الحالي قبل الاستكمال.",
                    )
                    return redirect(
                        "notifications:stay_extension_detail", extension_id=extension.pk
                    )
                record_audit(
                    request=request,
                    action="stay_extension.price_approved",
                    object_type="StayExtension",
                    object_reference=str(extension.pk),
                    summary=(
                        f"اعتماد سعر التمديد: {price_form.cleaned_data['previous_total']} "
                        f"← {price_form.cleaned_data['final_total_price']} {draft.currency}"
                    ),
                )
                result = create_manual_booking_in_hostaway(
                    draft_id=draft.pk,
                    reviewed_quote_id=reviewed_quote_id,
                    reviewed_total_price=price_form.cleaned_data["final_total_price"],
                )
                if result.code in {"created", "already_created"} and result.reservation:
                    from apps.payments.payment_link_tasks import queue_delivery
                    from apps.payments.payment_links import issue_request

                    try:
                        payment_request = issue_request(result.reservation.pk)
                        delivery = queue_delivery(
                            payment_request.pk
                        )  # Stable initial send, never implicit resend.
                        messages.success(
                            request,
                            "حجز التمديد محفوظ وبانتظار الدفع. حالة طلب الإرسال: "
                            + {
                                "queued": "بانتظار الإرسال",
                                "sending": "جارٍ الإرسال",
                                "sent": "قبله مزود الرسائل؛ لم يُثبت وصول الجوال",
                                "failed": "تحتاج مراجعة",
                                "unknown": "غير مؤكدة وتحتاج مراجعة",
                            }.get(delivery.status, "تحتاج مراجعة"),
                        )
                    except Exception:
                        messages.warning(
                            request,
                            "حجز التمديد محفوظ، لكن تجهيز رابط السداد يحتاج مراجعة. "
                            "لم يُنشأ حجز مكرر.",
                        )
                    record_audit(
                        request=request,
                        action="stay_extension.created",
                        object_type="StayExtension",
                        object_reference=str(extension.pk),
                        summary="حجز مباشر مستقل؛ الأصل ودفعاته محفوظة دون تعديل.",
                    )
                    return redirect("notifications:booking_list")
                if result.code == "availability_lost":
                    error = _availability_message(result.availability_reason_code)
                elif result.code == "quote_expired":
                    error = (
                        "انتهت صلاحية السعر. حدّث التوفر والسعر وراجع السعر الجديد قبل الاستكمال؛ "
                        "لم يُفتح رابط سداد."
                    )
                else:
                    error = (
                        "لم يتأكد إنشاء التمديد. راجع التوفر وملكية الأتمتة وسجل العملية؛ "
                        "لا تعاود إنشاء حجز بديل عند غموض النتيجة."
                    )
                messages.error(request, error)
        elif action == "save" and extension.reservation_id is None:
            form = ExtensionGuestForm(request.POST, draft=draft)
            if form.is_valid():
                result = finalize_manual_booking_draft(
                    draft_id=draft.pk,
                    guest_data=form.cleaned_data,
                    final_total_price=form.cleaned_data["final_total_price"],
                )
                if result.code == "ready_for_payment":
                    refresh_chain(extension.chain_id)
                    return redirect(
                        "notifications:stay_extension_detail", extension_id=extension.pk
                    )
                form.add_error(
                    None,
                    "تغيرت بيانات المراجعة. أعد فتح الصفحة وراجع بيانات الضيف قبل اعتمادها."
                    if result.code == "extension_contact_requires_review"
                    else "انتهت صلاحية السعر أو تعذر اعتماده. أعد فحص التوفر أولًا.",
                )
        else:
            messages.error(request, "لا يمكن تنفيذ هذا الإجراء في الحالة الحالية.")
    extension.refresh_from_db()
    draft.refresh_from_db()
    return render(
        request,
        "admin/reservations/stay_extension_detail.html",
        {
            "title": "مراجعة تمديد الحجز",
            "extension": extension,
            "draft": draft,
            "form": form,
            "price_form": price_form,
            "chain": context(extension),
            "can_reprice": can_reprice(extension),
            "quote_expired": draft.quote.is_expired,
            **address_context(request),
        },
    )
