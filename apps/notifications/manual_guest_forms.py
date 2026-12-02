from django import forms

from apps.core.phone_numbers import InvalidPhoneNumber

from . import manual_guest_source as source
from .invoice_forms import InvoiceLookupForm
from .invoice_phone import normalize_invoice_phone


class MessageSearchForm(InvoiceLookupForm):
    query = forms.CharField(
        label="اسم الضيف أو مرجع الحجز",
        required=False,
        max_length=160,
        widget=forms.TextInput(attrs={"autocomplete": "off"}),
    )

    def clean(self):
        if self.cleaned_data.get("query", "").strip():
            if self.cleaned_data.get("hostaway_id") or self.cleaned_data.get("guest_phone"):
                raise forms.ValidationError("استخدم وسيلة بحث واحدة في المرة.")
            return self.cleaned_data
        return super().clean()


class MessageComposeForm(forms.Form):
    def __init__(self, data=None, *args, **kwargs):
        if data is not None:
            data = data.copy()
            if data.get("channel") == "whatsapp":
                data["recipient_email"] = ""
            elif data.get("channel") == "email":
                data["recipient_phone"] = ""
                data["recipient_phone_country"] = ""
        super().__init__(data, *args, **kwargs)

    hostaway_id = forms.IntegerField(min_value=1, widget=forms.HiddenInput)
    purpose = forms.ChoiceField(label="نوع الرسالة", choices=tuple(source.PURPOSES.items()))
    language = forms.ChoiceField(label="لغة الرسالة", choices=source.LANGUAGES)
    channel = forms.ChoiceField(
        label="طريقة الإرسال",
        choices=(("whatsapp", "WhatsApp عبر YCloud"), ("email", "البريد الإلكتروني")),
        initial="whatsapp",
    )
    recipient_phone_country = forms.ChoiceField(
        label="بلد الجوال البديل",
        choices=InvoiceLookupForm.base_fields["guest_phone_country"].choices,
        initial="SA",
        required=False,
    )
    recipient_phone = forms.CharField(
        label="جوال بديل (اختياري)",
        max_length=96,
        required=False,
        help_text="اتركه فارغًا لاستخدام جوال الحجز. يُستخدم لهذه الرسالة فقط ولا يغيّر بيانات الضيف.",
        widget=forms.TextInput(attrs={"dir": "ltr", "inputmode": "tel", "autocomplete": "off"}),
    )
    recipient_email = forms.EmailField(
        label="البريد المستلم",
        max_length=254,
        required=False,
        help_text=(
            "عند اختيار البريد: يمكنك تغيير العنوان لهذه الرسالة فقط، بما فيه بريد أحد أقارب الضيف."
        ),
        widget=forms.EmailInput(attrs={"dir": "ltr", "autocomplete": "off"}),
    )
    notice = forms.CharField(
        label="ملاحظة داخلية (اختيارية)",
        required=False,
        max_length=300,
        help_text="للمدير فقط؛ لا تدخل في نص القالب المرسل.",
    )

    def clean(self):
        data = super().clean()
        channel = data.get("channel")
        phone, email = None, None
        if channel == "whatsapp" and data.get("recipient_phone"):
            try:
                phone = normalize_invoice_phone(
                    data["recipient_phone"], country=data.get("recipient_phone_country") or "SA"
                )
            except InvalidPhoneNumber:
                self.add_error("recipient_phone", "راجع الرقم البديل ومفتاح الدولة.")
        if channel == "email":
            email = data.get("recipient_email", "").strip().casefold()
            if not email:
                self.add_error("recipient_email", "أدخل بريد المستلم لإرسال هذه الرسالة.")
        data["destination"] = {"version": 1, "channel": channel, "phone": phone, "email": email}
        return data
