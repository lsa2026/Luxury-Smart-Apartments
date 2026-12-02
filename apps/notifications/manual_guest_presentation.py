"""Human labels only; never replace source booking identities or template facts."""

from .invoice_forms import plain


def platform_label(value):
    text = plain(value)
    key = text.casefold()
    if "airbnb" in key:
        return "Airbnb"
    if "booking" in key and key not in {"bookingengine", "booking engine"}:
        return "Booking.com"
    if "gathern" in key or "جاذر" in key:
        return "جاذر إن"
    if key in {"direct", "luxurysmartapartments", "bookingengine", "booking engine"}:
        return "الموقع المباشر"
    if key in {"hostaway", "manual", "hostawaymanual"}:
        return "Hostaway"
    return text or "غير محددة"


def guest_language(value):
    code = plain(value).replace("_", "-").split("-")[0].casefold()
    labels = {"ar": "العربية", "en": "الإنجليزية", "fr": "الفرنسية"}
    return code, labels.get(code, f"{code} (غير متاحة للقوالب)" if code else "غير محددة في الحجز")
