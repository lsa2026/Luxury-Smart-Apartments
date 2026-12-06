"""Unwired candidate: portable Ads identity, never a financial authority or sender."""

import hashlib
import hmac
import re

DOMAIN = b"ads-hostaway-private-source.v1"
VERSION = "site01-hostaway-purchase-identity-1"
PIN_KEYS = frozenset({"contract_version", "site_alias", "order_id", "is_test", "denied"})
MARKER = re.compile(r"ADS01:v1:([0-9a-f]{64}):([0-9a-f]{40}):T([01]):D([01])")


def derived_hostaway_alias_key(site_secret):
    """Same single-domain SHA256 subkey as Django salted_hmac; not its root key.

    Call only in the authorized encrypted handoff. Never log/return as telemetry.
    No marketing-financial-event or other domain subkey is exported.
    """
    if not isinstance(site_secret, str | bytes) or not site_secret:
        raise ValueError("ads_identity_secret_missing")
    raw = site_secret.encode() if isinstance(site_secret, str) else site_secret
    return hashlib.sha256(DOMAIN + raw).digest()


def hostaway_alias(identity, derived_key):
    if (
        type(identity) not in {int, str}
        or not str(identity).isascii()
        or not str(identity).isdecimal()
        or int(identity) <= 0
        or not isinstance(derived_key, bytes)
        or len(derived_key) != 32
    ):
        raise ValueError("ads_identity_invalid_locator")
    return hmac.new(derived_key, str(int(identity)).encode(), hashlib.sha256).hexdigest()


def validate_pin(pin):
    if (
        not isinstance(pin, dict)
        or set(pin) != PIN_KEYS
        or pin.get("contract_version") != VERSION
        or not isinstance(pin.get("site_alias"), str)
        or not re.fullmatch(r"[0-9a-f]{64}", pin["site_alias"])
        or not isinstance(pin.get("order_id"), str)
        or not re.fullmatch(r"[0-9a-f]{40}", pin["order_id"])
        or type(pin.get("is_test")) is not bool
        or type(pin.get("denied")) is not bool
    ):
        raise ValueError("ads_identity_invalid_pin")
    return dict(pin)


def append_marker(host_note, pin):
    pin = validate_pin(pin)
    if not isinstance(host_note, str):
        raise ValueError("ads_identity_invalid_note")
    existing = parse_marker(host_note)
    if existing:
        if existing != pin:
            raise ValueError("ads_identity_marker_conflict")
        return host_note
    marker = (
        f"ADS01:v1:{pin['site_alias']}:{pin['order_id']}:"
        f"T{int(pin['is_test'])}:D{int(pin['denied'])}"
    )
    return host_note + ("\n" if host_note else "") + marker


def parse_marker(host_note):
    if not isinstance(host_note, str):
        raise ValueError("ads_identity_invalid_note")
    lines = [line for line in host_note.splitlines() if line.startswith("ADS01:")]
    if not lines:
        return None
    if len(lines) != 1 or not (match := MARKER.fullmatch(lines[0])):
        raise ValueError("ads_identity_invalid_marker")
    site_alias, order_id, is_test, denied = match.groups()
    return validate_pin(
        {
            "contract_version": VERSION,
            "site_alias": site_alias,
            "order_id": order_id,
            "is_test": is_test == "1",
            "denied": denied == "1",
        }
    )


def preserve_pin(prior, proposed):
    """Plan uses one write-once JSON field; never regenerate on retry/rotation."""
    proposed = validate_pin(proposed)
    if prior:
        if validate_pin(prior) != proposed:
            raise ValueError("ads_identity_pin_immutable")
        return dict(prior)
    return proposed
