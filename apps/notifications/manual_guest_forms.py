from django import forms

from . import manual_guest_source as source
from .invoice_forms import InvoiceLookupForm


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
    hostaway_id = forms.IntegerField(min_value=1, widget=forms.HiddenInput)
    purpose = forms.ChoiceField(label="نوع الرسالة", choices=tuple(source.PURPOSES.items()))
    language = forms.ChoiceField(label="لغة الرسالة", choices=source.LANGUAGES)
    notice = forms.CharField(
        label="ملاحظة داخلية (اختيارية)",
        required=False,
        max_length=300,
        help_text="للمدير فقط؛ لا تدخل في نص القالب المرسل.",
    )
