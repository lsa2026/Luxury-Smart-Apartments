"""Human labels only; never replace source booking identities or template facts."""

from .invoice_forms import plain


def manager_names(users):
    """Display names only; this never changes accounts, grants or receipt ownership."""
    from apps.accounts.access import normalize_email
    from apps.accounts.models import OperationsManager

    users = list(users)
    emails = {normalize_email(user.email) for user in users if user}
    grants = dict(
        OperationsManager.objects.filter(email__in=emails).values_list("email", "display_name")
    )
    owner_labels = {
        "saeed@luxurysmartapartments.com": "سعيد",
        "3luool@gmail.com": "علي",
    }
    result = {}
    for user in users:
        if not user:
            continue
        email = normalize_email(user.email)
        candidates = (owner_labels.get(email), grants.get(email), user.get_full_name())
        result[user.pk] = next(
            (name.strip() for name in candidates if name and name.strip() and "@" not in name),
            "مدير الموقع",
        )
    return result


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
