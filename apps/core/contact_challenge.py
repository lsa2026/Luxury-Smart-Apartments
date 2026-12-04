"""Contact-only bot verification before persistence or notification dispatch."""

import httpx
from django.conf import settings
from django.core.cache import cache
from django.utils import translation
from django.utils.crypto import salted_hmac
from django.views.decorators.debug import sensitive_variables

VERIFY_URL = "https://challenges.cloudflare.com/turnstile/v0/siteverify"
ACTION = "contact"
COPY = {
    "ar": {
        "invalid": "يرجى إكمال التحقق الأمني ثم إرسال الرسالة مجددًا.",
        "unavailable": "تعذّر التحقق الأمني الآن. لم تُحفظ الرسالة؛ يرجى المحاولة لاحقًا.",
        "noscript": "يرجى تفعيل JavaScript لإكمال التحقق الأمني وإرسال الرسالة.",
    },
    "en": {
        "invalid": "Please complete the security check and submit your message again.",
        "unavailable": (
            "Security verification is unavailable. Your message was not saved; please try later."
        ),
        "noscript": (
            "Please enable JavaScript to complete the security check and send your message."
        ),
    },
    "fr": {
        "invalid": "Veuillez effectuer la vérification de sécurité puis renvoyer votre message.",
        "unavailable": (
            "La vérification est indisponible. "
            "Votre message n’a pas été enregistré ; réessayez plus tard."
        ),
        "noscript": "Activez JavaScript pour effectuer la vérification et envoyer votre message.",
    },
}


def message(code):
    language = (translation.get_language() or "en").split("-")[0]
    return COPY.get(language, COPY["en"])[code]


def configured():
    site_key = settings.CONTACT_TURNSTILE_SITE_KEY
    secret = settings.CONTACT_TURNSTILE_SECRET_KEY
    # The documented always-pass testing keys must never enable this public gate.
    return bool(
        site_key
        and secret
        and not site_key.startswith(("1x000", "2x000", "3x000"))
        and not secret.startswith(("1x000", "2x000", "3x000"))
        and settings.CONTACT_TURNSTILE_ALLOWED_HOSTNAMES
    )


def widget_context():
    enabled = settings.CONTACT_TURNSTILE_ENABLED
    available = configured() if enabled else False
    return {
        "enabled": enabled,
        "available": available,
        "site_key": settings.CONTACT_TURNSTILE_SITE_KEY if available else "",
        "error": message("unavailable") if enabled and not available else "",
        "noscript": message("noscript"),
    }


@sensitive_variables()
def verify(token):
    if not settings.CONTACT_TURNSTILE_ENABLED:
        return None
    if not configured():
        return "unavailable"
    if not isinstance(token, str) or not token.strip() or len(token) > 2048:
        return "invalid"
    try:
        response = httpx.post(
            VERIFY_URL,
            data={"secret": settings.CONTACT_TURNSTILE_SECRET_KEY, "response": token},
            timeout=httpx.Timeout(5, connect=2),
            follow_redirects=False,
        )
        if response.status_code != 200 or len(response.content) > 16384:
            return "unavailable"
        result = response.json()
    except (httpx.HTTPError, ValueError, UnicodeError):
        return "unavailable"
    if (
        not isinstance(result, dict)
        or result.get("success") is not True
        or result.get("action") != ACTION
        or result.get("hostname") not in settings.CONTACT_TURNSTILE_ALLOWED_HOSTNAMES
    ):
        return "invalid"
    # Siteverify repeat detection can converge after concurrent responses.
    # Shared-cache add admits only one local submission for the verified token.
    key = (
        "contact-turnstile-used:"
        + salted_hmac("contact-turnstile", token, algorithm="sha256").hexdigest()
    )
    try:
        first = cache.add(key, True, timeout=600)
    except Exception:
        return "unavailable"  # No cache health may grant unverified acceptance.
    return None if first else "invalid"
