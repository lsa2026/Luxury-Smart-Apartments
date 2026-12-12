"""Shared parsing for every phone-number value entered into the platform."""

import re
import unicodedata

import phonenumbers


def clean_phone_input(value: str) -> str:
    """Remove phone presentation characters, never letters or another number's prefix."""
    if not isinstance(value, str) or len(value) > 256:
        raise InvalidPhoneNumber
    value = unicodedata.normalize("NFKC", value)
    return "".join(
        str(unicodedata.decimal(char)) if char.isdecimal() else char
        for char in value
        if not (
            char.isspace()
            or unicodedata.category(char) in {"Cf", "Pd"}
            or char in "().\N{MINUS SIGN}"
        )
    )


def normalize_booking_phone(value: str, *, default_region: str = "SA") -> str:
    """Booking input: explicit international prefixes win; otherwise selected/SA region."""
    value = clean_phone_input(value)
    region = default_region or "SA"
    try:
        return normalize_phone_number(value, default_region=region)
    except InvalidPhoneNumber:
        digits = value
        # Short national numbers can accidentally parse as another country's
        # calling code (for example a US 646... number as +64...). They need
        # an explicit prefix or the correct selected region, never a guess.
        if digits and digits[0].isdigit() and len(re.sub(r"\D", "", digits)) > 10:
            return normalize_phone_number("+" + digits, default_region=region)
        raise


def normalize_comparison_phone(value: str) -> str:
    """Compare complete E.164 numbers, never suffixes or country-stripped digits."""
    value = clean_phone_input(value)
    if len(value) > 80 or not re.fullmatch(r"[+0-9\s().-]+", value):
        raise InvalidPhoneNumber
    compact = re.sub(r"[\s().-]", "", value)
    if compact.startswith("00"):
        compact = "+" + compact[2:]
    if compact.startswith("+"):
        return normalize_phone_number(compact)
    if not compact.startswith("0") and len(compact) > 10:
        try:
            return normalize_phone_number("+" + compact)
        except InvalidPhoneNumber:
            pass
    # The existing Saudi national convention is supported; another country's
    # ambiguous national number never inherits a guessed foreign calling code.
    return normalize_phone_number(compact, default_region="SA")


class InvalidPhoneNumber(ValueError):
    """Raised when a value cannot be parsed as a dialable phone number."""


def normalize_phone_number(value: str, *, default_region: str | None = None) -> str:
    """Return a valid number in E.164 format.

    Existing callers remain international-only. Checkout may opt into national
    input using the guest's explicitly selected phone region, never a billing
    country, property location or IP address. Country-specific trunk prefixes
    (including significant Italian zeros) are handled by libphonenumber.
    """
    if default_region is not None and default_region not in phonenumbers.SUPPORTED_REGIONS:
        raise InvalidPhoneNumber
    digits = clean_phone_input(value)
    if default_region is not None and re.search(r"[^0-9+\s().-]", digits):
        raise InvalidPhoneNumber
    compact = re.sub(r"[^0-9+]", "", digits)
    if default_region is not None and compact.startswith("00"):
        compact = "+" + compact[2:]
    if not re.fullmatch(r"\+?[0-9]+", compact):
        raise InvalidPhoneNumber
    if default_region is None and not compact.startswith("+"):
        raise InvalidPhoneNumber

    try:
        parsed = phonenumbers.parse(compact, default_region)
    except phonenumbers.NumberParseException:
        raise InvalidPhoneNumber from None
    if phonenumbers.is_valid_number(parsed):
        return phonenumbers.format_number(parsed, phonenumbers.PhoneNumberFormat.E164)

    raise InvalidPhoneNumber
