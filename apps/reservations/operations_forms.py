"""Owner-only forms for a manual booking draft."""

from __future__ import annotations

from decimal import Decimal

from django import forms
from django.utils import timezone, translation
from django.utils.html import strip_tags

from apps.core.attribution_forms import AttributionInputForm
from apps.core.booking_guest_kind import admin_guest_kind_field
from apps.core.phone_numbers import InvalidPhoneNumber, normalize_booking_phone
from apps.properties.models import Property

from .booking_forms import BillingAddressForm, GuestDetailsForm
from .models import ManualBookingDraft


def _clean_text(value: str) -> str:
    without_markup = strip_tags(value)
    return "".join(character for character in without_markup if character.isprintable()).strip()


class ManualBookingAvailabilityForm(forms.Form):
    property = forms.ModelChoiceField(
        label="الوحدة",
        queryset=Property.objects.none(),
        empty_label="اختر الوحدة",
    )
    check_in = forms.DateField(
        label="تاريخ الوصول",
        widget=forms.DateInput(attrs={"type": "date"}),
    )
    check_out = forms.DateField(
        label="تاريخ المغادرة",
        widget=forms.DateInput(attrs={"type": "date"}),
    )

    def __init__(self, *args: object, **kwargs: object) -> None:
        super().__init__(*args, **kwargs)
        self.fields["property"].queryset = Property.objects.filter(
            is_visible=True,
            hostaway_is_active=True,
        ).order_by("city_ar", "name_ar", "name_en")
        self.fields["property"].widget.attrs.update(
            {
                "class": "lsa-manual-booking__property-select",
                "data-calendar-property-select": "",
            }
        )
        for field_name in ("check_in", "check_out"):
            self.fields[field_name].widget.attrs.update(
                {
                    "class": "lsa-manual-booking__date-input",
                    "min": timezone.localdate().isoformat(),
                }
            )

    def clean(self) -> dict[str, object]:
        cleaned = super().clean()
        check_in = cleaned.get("check_in")
        check_out = cleaned.get("check_out")
        if check_in and check_in < timezone.localdate():
            self.add_error("check_in", "لا يمكن أن يكون الوصول في تاريخ مضى.")
        if check_in and check_out and check_out <= check_in:
            self.add_error("check_out", "يجب أن يكون تاريخ المغادرة بعد تاريخ الوصول.")
        property_obj = cleaned.get("property")
        if (
            property_obj
            and property_obj.person_capacity
            and cleaned.get("guests", 1) > property_obj.person_capacity
        ):
            self.add_error("guests", "عدد الضيوف يتجاوز سعة الشقة.")
        return cleaned

    guests = forms.IntegerField(
        label="عدد الضيوف", min_value=1, max_value=20, initial=1, required=False
    )

    def clean_guests(self) -> int:
        return self.cleaned_data.get("guests") or 1


class ManualBookingFinalizeForm(AttributionInputForm):
    guest_first_name = forms.CharField(label="الاسم الأول", max_length=100)
    guest_last_name = forms.CharField(label="اسم العائلة", max_length=100)
    guest_email = forms.EmailField(
        label="البريد الإلكتروني",
        max_length=254,
        widget=forms.EmailInput(
            attrs={
                "class": "lsa-manual-booking__email-input",
                "dir": "ltr",
                "inputmode": "email",
                "autocomplete": "email",
            }
        ),
    )
    guest_phone = forms.CharField(
        label="رقم الجوال",
        max_length=32,
        widget=forms.TextInput(attrs={"dir": "ltr", "inputmode": "tel", "placeholder": "+966…"}),
    )
    guest_phone_country = forms.ChoiceField(required=False, initial="SA")
    guest_language = forms.ChoiceField(
        label="لغة الضيف",
        choices=ManualBookingDraft._meta.get_field("guest_language").choices,
        initial="ar",
        required=False,
        widget=forms.Select(attrs={"class": "lsa-manual-booking__language-select"}),
        help_text="تُرسل إلى Hostaway لتحديد لغة التواصل مع الضيف، ولا تغيّر لغة صفحة الإدارة.",
    )
    final_total_price = forms.DecimalField(
        label="السعر النهائي",
        max_digits=14,
        decimal_places=2,
        min_value=Decimal("0"),
        widget=forms.NumberInput(
            attrs={
                "class": "lsa-manual-booking__price-input",
                "step": "0.01",
                "min": "0",
                "inputmode": "decimal",
            }
        ),
    )

    def __init__(
        self,
        *args: object,
        draft: ManualBookingDraft,
        require_address: bool = False,
        require_guest_kind: bool = False,
        **kwargs: object,
    ) -> None:
        self.draft = draft
        self.require_address = require_address
        super().__init__(*args, **kwargs)
        shared = GuestDetailsForm()
        self.fields["guest_phone"] = shared.fields["guest_phone"]
        self.fields["guest_phone_country"] = shared.fields["guest_phone_country"]
        self.fields["guest_phone"].label = "رقم الجوال"
        self.fields["guest_phone_country"].label = "دولة رقم الجوال"
        if require_guest_kind:
            self.fields["admin_guest_kind"] = admin_guest_kind_field()
            self.initial["admin_guest_kind"] = draft.admin_guest_kind
        self.initial.setdefault("guest_phone_country", "SA")
        if self.require_address:
            with translation.override("ar"):
                self.fields.update(BillingAddressForm().fields)
        self.initial.update(draft.billing_address or {})
        self.initial.setdefault("billing_country", "SA")
        self.fields["final_total_price"].help_text = f"بالعملة الأصلية للحجز: {draft.currency}."
        if not self.is_bound:
            self.initial.update(
                {
                    "final_total_price": draft.final_total_price.quantize(Decimal("0.01")),
                    "guest_first_name": draft.guest_first_name,
                    "guest_last_name": draft.guest_last_name,
                    "guest_email": draft.guest_email,
                    "guest_phone": draft.guest_phone,
                    "guest_language": draft.guest_language or "ar",
                }
            )

    def clean_guest_first_name(self) -> str:
        value = _clean_text(self.cleaned_data["guest_first_name"])
        if not value:
            raise forms.ValidationError("اسم الضيف مطلوب.")
        return value

    def clean(self):
        cleaned = super().clean()
        if not self.require_address:
            return cleaned
        billing = BillingAddressForm(cleaned)
        if billing.is_valid():
            cleaned["billing_address"] = dict(billing.cleaned_data)
        else:
            for name, errors in billing.errors.items():
                if name not in self.errors:
                    self.add_error(name, errors)
        return cleaned

    def clean_guest_last_name(self) -> str:
        value = _clean_text(self.cleaned_data["guest_last_name"])
        if not value:
            raise forms.ValidationError("اسم العائلة مطلوب.")
        return value

    def clean_guest_email(self) -> str:
        return self.cleaned_data["guest_email"].strip().casefold()

    def clean_guest_language(self) -> str:
        # Keep already-open forms compatible during deployment.
        return self.cleaned_data["guest_language"] or "ar"

    def clean_guest_phone(self) -> str:
        try:
            return normalize_booking_phone(
                _clean_text(self.cleaned_data["guest_phone"]),
                default_region=self.data.get("guest_phone_country") or "SA",
            )
        except InvalidPhoneNumber as exc:
            raise forms.ValidationError(
                "تحقق من رقم الجوال والدولة المختارة؛ السعودية هي الافتراضية عند غياب المفتاح."
            ) from exc


class ManualBookingCancelForm(forms.Form):
    """Require an explicit acknowledgement before cancelling a local draft."""

    confirm_cancellation = forms.BooleanField(
        label="أؤكد إلغاء هذه المسودة فقط",
        error_messages={"required": "أكد إلغاء المسودة قبل المتابعة."},
    )


class ManualBookingDeleteForm(forms.Form):
    """Require acknowledgement before permanently deleting an uncharged draft."""

    confirm_deletion = forms.BooleanField(
        label="أفهم أن المسودة ستُحذف نهائيًا من قائمة المسودات",
        error_messages={"required": "أكد الحذف النهائي قبل المتابعة."},
    )


class CancellationDecisionForm(forms.Form):
    """A deliberate local decision; it never sends a Hostaway request."""

    decision_note = forms.CharField(
        label="ملاحظة القرار",
        max_length=500,
        required=False,
        widget=forms.Textarea(attrs={"rows": 3}),
    )

    def clean_decision_note(self) -> str:
        return _clean_text(self.cleaned_data["decision_note"])


class CancellationRejectionForm(CancellationDecisionForm):
    """A rejection must remain explainable to the guest and future operators."""

    def clean_decision_note(self) -> str:
        value = super().clean_decision_note()
        if len(value) < 10:
            raise forms.ValidationError("اكتب سبب الرفض بوضوح (10 أحرف على الأقل).")
        return value


class OwnerFinalPriceForm(forms.Form):
    """The owner chooses the final amount after the live quote is shown."""

    final_total_price = forms.DecimalField(
        label="السعر النهائي المعتمد",
        max_digits=14,
        decimal_places=2,
        min_value=Decimal("0"),
        widget=forms.NumberInput(attrs={"step": "0.01", "min": "0", "inputmode": "decimal"}),
    )

    def __init__(self, *args: object, **kwargs: object) -> None:
        super().__init__(*args, **kwargs)
        if not self.is_bound and self.initial.get("final_total_price") is not None:
            # Stored Hostaway quotes have four places; the approval input has
            # two. Never render a default that the same form will reject.
            self.initial["final_total_price"] = Decimal(
                str(self.initial["final_total_price"])
            ).quantize(Decimal("0.01"))


class CancellationExecutionForm(forms.Form):
    """Amount-only decision for the owner; the red action button is the confirmation."""

    approved_refund_amount = forms.DecimalField(
        label="مبلغ الاسترداد المعتمد",
        max_digits=14,
        decimal_places=4,
        min_value=Decimal("0"),
        widget=forms.NumberInput(attrs={"step": "0.01", "min": "0"}),
    )

    def __init__(self, *args: object, maximum_amount: Decimal, **kwargs: object) -> None:
        self.maximum_amount = maximum_amount
        super().__init__(*args, **kwargs)
        if not self.is_bound:
            self.initial["approved_refund_amount"] = maximum_amount

    def clean(self) -> dict[str, object]:
        cleaned = super().clean()
        amount = cleaned.get("approved_refund_amount")
        if amount is not None and amount > self.maximum_amount:
            self.add_error(
                "approved_refund_amount",
                "لا يمكن أن يتجاوز الاسترداد مبلغ الحجز المدفوع.",
            )
        return cleaned


class OwnerModificationExecutionForm(CancellationExecutionForm):
    """Owner confirmation for an external date change and any price decrease."""

    confirm_external_cancellation = None
    confirm_external_modification = forms.BooleanField(
        label="أؤكد تنفيذ التعديل في Hostaway ثم تنفيذ الاسترداد المعتمد إن وُجد",
        error_messages={"required": "أكد تنفيذ التعديل الخارجي قبل المتابعة."},
    )


class RefundDecisionForm(forms.Form):
    """Records an owner-approved full or partial refund without moving money."""

    approved_amount = forms.DecimalField(
        label="مبلغ الاسترداد المعتمد",
        max_digits=14,
        decimal_places=4,
        min_value=Decimal("0"),
        widget=forms.NumberInput(attrs={"step": "0.01", "min": "0"}),
    )
    decision_note = forms.CharField(
        label="سبب القرار",
        max_length=500,
        required=False,
        widget=forms.Textarea(attrs={"rows": 3}),
    )

    def __init__(self, *args: object, current_amount: Decimal, **kwargs: object) -> None:
        self.current_amount = current_amount
        super().__init__(*args, **kwargs)
        if not self.is_bound:
            self.initial["approved_amount"] = current_amount

    def clean_decision_note(self) -> str:
        return _clean_text(self.cleaned_data["decision_note"])

    def clean(self) -> dict[str, object]:
        cleaned = super().clean()
        amount = cleaned.get("approved_amount")
        note = cleaned.get("decision_note")
        if (
            amount is not None
            and amount != self.current_amount
            and (not isinstance(note, str) or len(note) < 10)
        ):
            self.add_error(
                "decision_note",
                "اشرح بوضوح سبب تغيير مبلغ الاسترداد (10 أحرف على الأقل).",
            )
        return cleaned


class RefundSettlementForm(forms.Form):
    """Records a completed external transfer; it does not call a payment provider."""

    transfer_reference = forms.CharField(label="مرجع التحويل", max_length=100)
    settlement_note = forms.CharField(
        label="ملاحظة التحويل",
        max_length=500,
        required=False,
        widget=forms.Textarea(attrs={"rows": 3}),
    )
    confirm_settlement = forms.BooleanField(
        label="أؤكد أن المبلغ حُوِّل فعليًا إلى الضيف",
        error_messages={"required": "أكد تنفيذ التحويل الفعلي قبل تسجيله."},
    )

    def clean_transfer_reference(self) -> str:
        value = _clean_text(self.cleaned_data["transfer_reference"])
        if len(value) < 2:
            raise forms.ValidationError("أدخل مرجع التحويل أو الرقم البنكي الصحيح.")
        return value

    def clean_settlement_note(self) -> str:
        return _clean_text(self.cleaned_data["settlement_note"])


class RefundGatewaySubmitForm(forms.Form):
    """A separate confirmation makes a live refund an intentional owner action."""

    confirm_gateway_refund = forms.BooleanField(
        label="أؤكد إعادة هذا المبلغ إلى بطاقة الضيف عبر HyperPay",
        error_messages={"required": "أكد تنفيذ الاسترداد عبر بوابة الدفع قبل المتابعة."},
    )


class OfflinePaymentReceiptForm(forms.Form):
    amount = forms.DecimalField(
        label="المبلغ المستلم كاملًا بعملة الحجز",
        max_digits=14,
        decimal_places=4,
        min_value=Decimal("0.0001"),
    )
    currency = forms.CharField(widget=forms.HiddenInput(), max_length=3)
    snapshot_digest = forms.CharField(widget=forms.HiddenInput(), max_length=64)
    method = forms.ChoiceField(
        label="طريقة الاستلام",
        choices=[("bank_transfer", "حوالة بنكية"), ("cash", "نقدًا"), ("external_link", "رابط دفع")],
    )
    reference = forms.CharField(
        label="مرجع الدفع أو الإيصال — اختياري",
        max_length=100,
        required=False,
        help_text="يمكن تركه فارغًا؛ يُنشأ رقم توثيق داخلي لا يمثل مرجعًا بنكيًا أو تأكيد بوابة.",
    )
    received_at = forms.DateTimeField(
        label="وقت الاستلام الفعلي",
        widget=forms.DateTimeInput(attrs={"type": "datetime-local"}, format="%Y-%m-%dT%H:%M"),
    )
    note = forms.CharField(
        label="ملاحظة محاسبية دون بيانات بطاقة أو حساب بنكي",
        max_length=500,
        required=False,
        widget=forms.Textarea(attrs={"rows": 2}),
    )
    lodging_only = forms.BooleanField(
        label="السعر للإقامة فقط دون رسوم أخرى، لأغراض احتساب الولاء", required=False
    )
    confirmed = forms.BooleanField(
        label="أؤكد استلام المبلغ فعليًا، وأنه ليس تحصيلًا مكررًا أو مبلغًا تحت التحصيل لدى منصة أخرى",
        error_messages={"required": "يلزم تأكيد استلام المبلغ فعليًا قبل تحويل الحجز إلى مدفوع."},
    )

    def clean_reference(self):
        return _clean_text(self.cleaned_data["reference"])

    def clean_note(self):
        return _clean_text(self.cleaned_data["note"])
