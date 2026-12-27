"""Cached, privacy-safe context shared by public templates."""

import json
from copy import copy
from datetime import datetime
from urllib.parse import quote, unquote

from django.conf import settings
from django.core.cache import cache
from django.db import DatabaseError
from django.http import HttpRequest
from django.urls import translate_url
from django.utils import timezone, translation
from django.utils.translation import gettext as _

from apps.payments.currency import selected_currency
from apps.properties.cities import supported_city_labels
from apps.reservations.prepurchase import page_kind

from .branding import BRAND_NAME
from .middleware import PUBLIC_LOCALIZED_VIEW_NAMES
from .models import SiteSetting
from .public_contacts import RESERVATIONS_EMAIL, public_contact_email

GOOGLE_EXCLUDED_PREFIXES = (
    "/admin/",
    "/health/",
    "/integrations/",
)


def _consent_from_cookie(request: HttpRequest) -> dict[str, object] | None:
    raw_value = request.COOKIES.get("lsa_cookie_consent", "")
    if not raw_value:
        return None
    try:
        value = json.loads(unquote(raw_value))
    except (json.JSONDecodeError, TypeError, ValueError):
        return None
    if (
        not isinstance(value, dict)
        or value.get("version") != settings.COOKIE_CONSENT_VERSION
        or not isinstance(value.get("analytics"), bool)
        or not isinstance(value.get("marketing"), bool)
    ):
        return None
    click_choice_version = value.get("whatsappClickConsentVersion")
    explicit_click_choice = type(click_choice_version) is int and click_choice_version == 1
    return {
        "version": value["version"],
        "analytics": value["analytics"],
        "marketing": value["marketing"],
        "whatsapp_click_choice_present": explicit_click_choice,
        "whatsapp_click_storage": value.get("ad_storage") is True and explicit_click_choice,
        "whatsapp_click_user_data": value.get("ad_user_data") is True and explicit_click_choice,
        "whatsapp_click_choice_at": value.get("whatsappClickConsentAt")
        if explicit_click_choice
        else None,
    }


def _whatsapp_digits(raw: str) -> str:
    """Normalise a dialled number to the digits-only form wa.me expects."""
    digits = "".join(character for character in raw if character.isdigit())
    if not digits:
        return ""
    country_code = settings.WHATSAPP_DEFAULT_COUNTRY_CODE
    if digits.startswith("00"):
        digits = digits[2:]
    elif digits.startswith("0"):
        digits = f"{country_code}{digits.lstrip('0')}"
    elif not digits.startswith(country_code) and len(digits) <= 9:
        digits = f"{country_code}{digits}"
    return digits


def _whatsapp_contact(site_setting: SiteSetting | None) -> dict[str, str]:
    """Floating WhatsApp button target, admin-managed with a settings fallback."""
    raw_number = ""
    configured_url = ""
    if site_setting is not None:
        raw_number = site_setting.whatsapp_display_number or site_setting.contact_phone or ""
        configured_url = site_setting.whatsapp_url or ""
    digits = _whatsapp_digits(raw_number or settings.WHATSAPP_CONTACT_NUMBER)
    if not configured_url and not digits:
        return {"url": "", "display": ""}
    greeting = _("Hello, I would like to ask about a stay with Luxury Smart Apartments.")
    url = configured_url or f"https://wa.me/{digits}?text={quote(greeting)}"
    return {"url": url, "display": f"+{digits}" if digits else ""}


def site_context(request: HttpRequest) -> dict[str, object]:
    if getattr(request, "_local_public_context", False):
        site_setting = None
    else:
        site_setting = cache.get("site:settings")
        if site_setting is None:
            try:
                site_setting = SiteSetting.objects.first()
            except DatabaseError:
                site_setting = None
            cache.set("site:settings", site_setting or False, timeout=300)
        if site_setting is False:
            site_setting = None
    if site_setting is not None:
        # A cached pre-release row must not republish the owner's private address.
        site_setting = copy(site_setting)
        site_setting.contact_email = public_contact_email(site_setting.contact_email)
    canonical_path = request.path
    canonical_suffix = ""
    page_value = request.GET.get("page", "")
    resolver_match = getattr(request, "resolver_match", None)
    view_name = resolver_match.view_name if resolver_match is not None else ""
    if view_name == "properties:list" and page_value.isdigit() and int(page_value) > 1:
        canonical_suffix = f"?page={int(page_value)}"
    language_urls = {
        code: (
            f"{settings.SITE_CANONICAL_URL}{translate_url(canonical_path, code)}{canonical_suffix}"
        )
        for code, _name in settings.LANGUAGES
    }
    if view_name not in PUBLIC_LOCALIZED_VIEW_NAMES:
        language_urls = {
            code: f"{settings.SITE_CANONICAL_URL}{canonical_path}{canonical_suffix}"
            for code, _name in settings.LANGUAGES
        }
    default_language = settings.LANGUAGE_CODE.split("-")[0]
    site_name = BRAND_NAME
    language = (translation.get_language() or settings.LANGUAGE_CODE).split("-")[0]
    footer_cities = supported_city_labels(language)
    public_marketing_page = not request.path.startswith(GOOGLE_EXCLUDED_PREFIXES) and not getattr(
        request, "_disable_google_integrations", False
    )
    integrations_enabled = settings.GOOGLE_INTEGRATIONS_ENABLED and public_marketing_page
    consent = _consent_from_cookie(request)
    social_links = [
        {"name": name, "url": getattr(site_setting, field), "icon": f"includes/social/{icon}.svg"}
        for field, name, icon in (
            ("instagram_url", "Instagram", "instagram"),
            ("facebook_url", "Facebook", "facebook"),
            ("tiktok_url", "TikTok", "tiktok"),
            ("x_url", "X", "twitter-x"),
            ("youtube_url", "YouTube", "youtube"),
            ("linkedin_url", "LinkedIn", "linkedin"),
            ("snapchat_url", "Snapchat", "snapchat"),
        )
        if site_setting is not None and getattr(site_setting, field)
    ]
    same_as = [link["url"] for link in social_links]
    organization_data: dict[str, object] = {
        "@context": "https://schema.org",
        "@type": "Organization",
        "name": site_name,
        "url": settings.SITE_CANONICAL_URL,
    }
    if same_as:
        organization_data["sameAs"] = same_as
    if site_setting is not None and (site_setting.contact_email or site_setting.contact_phone):
        organization_data["contactPoint"] = [
            {
                "@type": "ContactPoint",
                "contactType": "customer support",
                **({"email": site_setting.contact_email} if site_setting.contact_email else {}),
                **({"telephone": site_setting.contact_phone} if site_setting.contact_phone else {}),
            },
            {
                "@type": "ContactPoint",
                "contactType": "reservations",
                "email": RESERVATIONS_EMAIL,
            },
        ]
    pending_event = (
        request.session.pop("analytics_event", None) if hasattr(request, "session") else None
    )
    from .assisted_attribution import PUBLIC_NAMES
    from .assisted_attribution import consent as attribution_consent
    from .assisted_attribution import context as attribution_context
    from .attribution_views import transition_url
    from .whatsapp_ad_click import CLICK_FIELDS
    from .whatsapp_ad_click import capture_enabled as whatsapp_click_capture_enabled

    whatsapp = _whatsapp_contact(site_setting)
    whatsapp_original = whatsapp["url"]
    match = getattr(request, "resolver_match", None)
    attribution_public = bool(match and match.view_name in PUBLIC_NAMES)
    navigation_url = request.get_full_path()
    if any(key.casefold() in CLICK_FIELDS for key in request.GET):
        query = request.GET.copy()
        for key in request.GET:
            if key.casefold() in CLICK_FIELDS:
                del query[key]
        navigation_url = navigation_url.split("?", 1)[0]
        if query:
            navigation_url += "?" + query.urlencode()
    if (
        whatsapp_original
        and attribution_consent(request)
        and (attribution_public or attribution_context(request))
    ):
        whatsapp["url"] = transition_url(language)
    return {
        "attribution_context_active": bool(
            getattr(request, "session", {}).get("advertising_context_aa1")
        ),
        "attribution_public_page": attribution_public,
        "whatsapp_click_capture_enabled": attribution_public and whatsapp_click_capture_enabled(),
        "whatsapp_click_consent_available": settings.ADS_WHATSAPP_CLICK_CONSENT_ENABLED
        or bool(consent and consent["whatsapp_click_choice_present"]),
        "attribution_page_kind": "contact"
        if match and match.view_name == "core:contact"
        else page_kind(request),
        "attribution_property_slug": match.kwargs.get("slug", "") if attribution_public else "",
        "attribution_whatsapp_original": whatsapp_original,
        "site_setting": site_setting,
        "prepurchase_page_kind": page_kind(request),
        "reservations_email": RESERVATIONS_EMAIL,
        "social_links": social_links,
        "footer_cities": footer_cities,
        "current_year": datetime.now(tz=timezone.get_current_timezone()).year,
        "canonical_url": (f"{settings.SITE_CANONICAL_URL}{canonical_path}{canonical_suffix}"),
        "site_base_url": settings.SITE_CANONICAL_URL,
        "hreflang_ar_url": language_urls["ar"],
        "hreflang_en_url": language_urls["en"],
        "hreflang_fr_url": language_urls["fr"],
        "hreflang_x_default_url": language_urls[default_language],
        "current_language_code": language,
        "csp_nonce": getattr(request, "csp_nonce", ""),
        "organization_data": organization_data,
        "google_config": {
            "google_integrations_enabled": integrations_enabled,
            "gtm_enabled": integrations_enabled and settings.GOOGLE_TAG_MANAGER_ENABLED,
            "gtm_gateway_enabled": (
                integrations_enabled
                and settings.GOOGLE_TAG_MANAGER_ENABLED
                and settings.GOOGLE_TAG_GATEWAY_ENABLED
                and view_name in PUBLIC_LOCALIZED_VIEW_NAMES
            ),
            "gtm_container_id": (
                settings.GOOGLE_TAG_MANAGER_CONTAINER_ID
                if integrations_enabled and settings.GOOGLE_TAG_MANAGER_ENABLED
                else ""
            ),
            "ga4_enabled": integrations_enabled and settings.GOOGLE_ANALYTICS_ENABLED,
            "ga4_measurement_id": (
                settings.GOOGLE_ANALYTICS_MEASUREMENT_ID
                if integrations_enabled and settings.GOOGLE_ANALYTICS_ENABLED
                else ""
            ),
            "google_ads_enabled": integrations_enabled and settings.GOOGLE_ADS_ENABLED,
            "consent_mode_enabled": settings.GOOGLE_CONSENT_MODE_ENABLED,
            "consent_defaults": {
                "analytics_storage": settings.GOOGLE_CONSENT_DEFAULT_ANALYTICS_STORAGE,
                "ad_storage": settings.GOOGLE_CONSENT_DEFAULT_AD_STORAGE,
                "ad_user_data": settings.GOOGLE_CONSENT_DEFAULT_AD_USER_DATA,
                "ad_personalization": (settings.GOOGLE_CONSENT_DEFAULT_AD_PERSONALIZATION),
            },
            "debug_enabled": settings.ANALYTICS_EVENT_DEBUG_ENABLED,
            "ga4_debug_mode": settings.GOOGLE_ANALYTICS_DEBUG_MODE,
            "consent": consent,
        },
        "meta_measurement_page_allowed": (
            integrations_enabled
            and settings.GOOGLE_TAG_MANAGER_ENABLED
            and getattr(request, "resolver_match", None) is not None
            and request.resolver_match.view_name in PUBLIC_LOCALIZED_VIEW_NAMES
        ),
        "cookie_consent_enabled": settings.COOKIE_CONSENT_ENABLED and public_marketing_page,
        "cookie_consent_version": settings.COOKIE_CONSENT_VERSION,
        "cookie_consent_max_age": settings.COOKIE_CONSENT_MAX_AGE_DAYS * 86400,
        "cookie_consent_secure": not settings.DEBUG,
        "site_verification_token": (
            settings.GOOGLE_SITE_VERIFICATION
            if integrations_enabled and settings.GOOGLE_SEARCH_CONSOLE_ENABLED
            else ""
        ),
        "pending_analytics_event": (pending_event if isinstance(pending_event, str) else ""),
        "payment_sandbox_enabled": settings.PAYMENT_SANDBOX_ENABLED,
        "refund_working_days": settings.BOOKING_REFUND_WORKING_DAYS,
        "display_currency": selected_currency(request),
        "display_currency_options": (
            {"code": "SAR", "symbol": "ر.س" if language == "ar" else "SR"},
            {"code": "MAD", "symbol": "د.م." if language == "ar" else "DH"},
            {"code": "USD", "symbol": "$"},
            {"code": "EUR", "symbol": "€"},
        ),
        "currency_return_url": navigation_url,
        "whatsapp_contact": whatsapp,
    }
