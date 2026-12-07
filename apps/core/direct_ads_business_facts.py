"""Minimal signed business evidence; no API or financial mutation."""

import base64
import hashlib
import json
import re
from datetime import datetime
from decimal import Decimal

from cryptography.exceptions import InvalidSignature
from cryptography.hazmat.primitives import serialization
from cryptography.hazmat.primitives.asymmetric.ed25519 import Ed25519PrivateKey, Ed25519PublicKey

VERSION = "site01-hostaway-business-facts-1"
UNBOUND_VERSION = "site01-hostaway-business-facts-2"
KEYS = frozenset(
    {
        "contract_version",
        "hostaway_id",
        "site_alias",
        "order_id",
        "revision",
        "listing_map_id",
        "is_test",
        "denied",
        "extension",
        "financial",
        "observed_at",
    }
)
FINANCIAL = frozenset(
    {
        "state",
        "booking_total",
        "paid_total",
        "refunded_total",
        "currency",
        "paid_at",
        "basis",
        "authority_ref",
        "evidence_ref",
    }
)


def _identity(value):
    return type(value) is str and bool(re.fullmatch(r"[1-9][0-9]{0,18}", value))


def _amount(value):
    return value is None or (
        type(value) is str and bool(re.fullmatch(r"[0-9]{1,14}(?:\.[0-9]{1,4})?", value))
    )


def _stamp(value):
    if not isinstance(value, str):
        raise ValueError("ads_facts_timestamp")
    stamp = datetime.fromisoformat(value.replace("Z", "+00:00"))
    if not stamp.tzinfo or stamp.utcoffset() is None:
        raise ValueError("ads_facts_timestamp")
    return stamp


def validate_facts(value):
    if not isinstance(value, dict) or set(value) != KEYS:
        raise ValueError("ads_facts_fields")
    if (
        value["contract_version"] not in {VERSION, UNBOUND_VERSION}
        or (value["contract_version"] == VERSION and not _identity(value["hostaway_id"]))
        or (value["contract_version"] == UNBOUND_VERSION and value["hostaway_id"] is not None)
        or type(value["site_alias"]) is not str
        or not re.fullmatch(r"[0-9a-f]{64}", value["site_alias"])
        or type(value["order_id"]) is not str
        or not re.fullmatch(r"[0-9a-f]{40}", value["order_id"])
        or type(value["revision"]) is not int
        or value["revision"] < 1
        or type(value["listing_map_id"]) is not int
        or value["listing_map_id"] not in {315814, 315815, 315816, 325961, 343666}
        or type(value["is_test"]) is not bool
        or type(value["denied"]) is not bool
    ):
        raise ValueError("ads_facts_identity")
    observed = _stamp(value["observed_at"])
    ext = value["extension"]
    if (
        not isinstance(ext, dict)
        or set(ext) != {"kind", "parent_hostaway_id"}
        or ext["kind"] not in {"none", "independent_child", "same_booking_change"}
        or (
            ext["kind"] == "independent_child"
            and (
                not _identity(ext["parent_hostaway_id"])
                or ext["parent_hostaway_id"] == value["hostaway_id"]
            )
        )
        or (ext["kind"] != "independent_child" and ext["parent_hostaway_id"] is not None)
    ):
        raise ValueError("ads_facts_extension")
    f = value["financial"]
    if (
        not isinstance(f, dict)
        or set(f) != FINANCIAL
        or f["state"] not in {"unknown", "verified", "unresolved", "refunded"}
        or any(not _amount(f[key]) for key in ("booking_total", "paid_total", "refunded_total"))
        or (f["currency"] is not None and not re.fullmatch(r"[A-Z]{3}", f["currency"]))
        or f["basis"]
        not in {
            "unknown",
            "site_verified",
            "site_offline_received",
            "hostaway_paid_registration_utc",
        }
        or (
            f["authority_ref"] is not None
            and not re.fullmatch(r"[A-Za-z0-9._:/-]{1,180}", f["authority_ref"])
        )
        or (f["evidence_ref"] is not None and not re.fullmatch(r"[0-9a-f]{64}", f["evidence_ref"]))
    ):
        raise ValueError("ads_facts_financial")
    paid_at = _stamp(f["paid_at"]) if f["paid_at"] is not None else None
    if paid_at and paid_at > observed:
        raise ValueError("ads_facts_future_paid_time")
    if value["contract_version"] == UNBOUND_VERSION and (
        f["state"] == "verified"
        or any(f[k] is not None for k in ("paid_total", "refunded_total", "paid_at"))
        or f["basis"] != "unknown"
    ):
        raise ValueError("ads_facts_unbound_cannot_be_payment")
    if f["state"] == "unknown" and (
        any(f[k] is not None for k in ("paid_total", "refunded_total", "paid_at"))
        or f["basis"] != "unknown"
    ):
        raise ValueError("ads_facts_unknown_contains_payment_evidence")
    if f["state"] == "verified" and not (
        f["booking_total"]
        and Decimal(f["booking_total"]) > 0
        and f["paid_total"]
        and Decimal(f["paid_total"]) >= Decimal(f["booking_total"])
        and f["refunded_total"] is not None
        and Decimal(f["refunded_total"]) == 0
        and f["currency"]
        and paid_at
        and f["authority_ref"]
        and f["evidence_ref"]
        and f["basis"] != "unknown"
    ):
        raise ValueError("ads_facts_verified_without_proof")
    return value


def canonical_facts(value):
    validate_facts(value)
    return json.dumps(value, ensure_ascii=False, sort_keys=True, separators=(",", ":")).encode()


def sign_facts(value, private_key):
    payload = canonical_facts(value)
    public = private_key.public_key().public_bytes(
        serialization.Encoding.Raw,
        serialization.PublicFormat.Raw,
    )
    return {
        "payload": json.loads(payload),
        "key_id": hashlib.sha256(public).hexdigest()[:16],
        "signature_b64": base64.b64encode(
            private_key.sign(value["contract_version"].encode() + b"\n" + payload)
        ).decode(),
    }


def verify_facts(envelope, trusted_public_key):
    if not isinstance(envelope, dict) or set(envelope) != {"payload", "key_id", "signature_b64"}:
        raise ValueError("ads_facts_envelope")
    expected = hashlib.sha256(trusted_public_key).hexdigest()[:16]
    if envelope["key_id"] != expected:
        raise ValueError("ads_facts_untrusted_key")
    try:
        Ed25519PublicKey.from_public_bytes(trusted_public_key).verify(
            base64.b64decode(envelope["signature_b64"], validate=True),
            envelope["payload"]["contract_version"].encode()
            + b"\n"
            + canonical_facts(envelope["payload"]),
        )
    except (InvalidSignature, TypeError, ValueError) as exc:
        raise ValueError("ads_facts_unverified") from exc
    return envelope["payload"]


def signing_key(site_secret):
    """Site-only domain separation; Edge gets the public32 bytes only."""
    if not isinstance(site_secret, str) or not site_secret:
        raise ValueError("ads_facts_signing_secret")
    return Ed25519PrivateKey.from_private_bytes(
        hashlib.sha256(
            b"ads03-hostaway-business-facts-ed25519.v1\0" + site_secret.encode(),
        ).digest()
    )
