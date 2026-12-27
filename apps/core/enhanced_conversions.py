"""Optional Ads-only purchase identity, outside the public analytics payload."""

import hashlib
import json
from datetime import datetime
from urllib.parse import unquote

from django.conf import settings
from django.core.exceptions import ValidationError
from django.core.validators import validate_email
from django.http import HttpRequest

USER_PROVIDED_DATA_CONSENT_VERSION = 2


def _has_current_choice_time(value: object) -> bool:
    if not isinstance(value, str) or len(value) != 24 or not value.endswith("Z"):
        return False
    try:
        stamp = datetime.fromisoformat(value)
    except ValueError:
        return False
    return stamp.isoformat(timespec="milliseconds") == value[:-1] + "+00:00"


def _has_independent_choice(choice: dict) -> bool:
    version = choice.get("userProvidedDataVersion")
    if type(version) is not int or choice.get("userProvidedData") is not True:
        return False
    if version == USER_PROVIDED_DATA_CONSENT_VERSION:
        return _has_current_choice_time(choice.get("userProvidedDataAt"))
    # The prior UI separately disclosed Google email matching before recording this choice.
    return version == 1 and _has_current_choice_time(choice.get("timestamp"))


def consented_purchase_email_hash(request: HttpRequest, email: str) -> str:
    """Fail closed; callers must additionally require a verified purchase.

    The current request's independent opt-in is required, not merely an Ads
    cookie or a past booking. No identity is persisted in tracking receipts.
    """
    if not (
        settings.GOOGLE_INTEGRATIONS_ENABLED
        and settings.GOOGLE_TAG_MANAGER_ENABLED
        and settings.GOOGLE_ADS_ENABLED
        and settings.COOKIE_CONSENT_ENABLED
    ):
        return ""
    try:
        choice = json.loads(unquote(request.COOKIES.get("lsa_cookie_consent", "")))
    except (ValueError, TypeError):
        return ""
    if not isinstance(choice, dict) or not (
        type(choice.get("version")) is int
        and choice.get("version") == settings.COOKIE_CONSENT_VERSION
        and choice.get("analytics") is True
        and choice.get("marketing") is True
        and _has_independent_choice(choice)
    ):
        return ""
    normalized = str(email or "").strip().lower()
    try:
        validate_email(normalized)
    except ValidationError:
        return ""
    local, domain = normalized.rsplit("@", 1)
    if domain in {"gmail.com", "googlemail.com"}:
        normalized = f"{local.replace('.', '')}@{domain}"
    return hashlib.sha256(normalized.encode("utf-8")).hexdigest()
