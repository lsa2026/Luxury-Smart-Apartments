"""Seal the dedicated DB credential to this Site worker; never emit plaintext."""

import base64
import hashlib
import hmac
import json
import os
import re

from cryptography.hazmat.primitives import hashes
from cryptography.hazmat.primitives.asymmetric.x25519 import X25519PrivateKey, X25519PublicKey
from cryptography.hazmat.primitives.ciphers.aead import AESGCM
from cryptography.hazmat.primitives.kdf.hkdf import HKDF
from django.conf import settings

DOMAIN = b"site01-booking-register-credential-v1:rsqgwepnowpnpealrzbn:ads_booking_register_ingest"
REFERENCE = "SUPABASE42-BOOKING-INGEST-20261206-004"


def _private_key():
    seed = hmac.new(settings.SECRET_KEY.encode(), DOMAIN, hashlib.sha256).digest()
    return X25519PrivateKey.from_private_bytes(seed)


def receiver_public_key():
    # This public value is safe for setup diagnostics; no secret/key export.
    return base64.b64encode(_private_key().public_key().public_bytes_raw()).decode("ascii")


def _key(shared):
    return HKDF(algorithm=hashes.SHA256(), length=32, salt=None, info=DOMAIN).derive(shared)


def seal_credential(public_key, credential):
    """Setup helper, invoked locally with the DPAPI value held only in memory."""
    _validate(credential)
    peer = X25519PublicKey.from_public_bytes(base64.b64decode(public_key, validate=True))
    ephemeral, nonce = X25519PrivateKey.generate(), os.urandom(12)
    ciphertext = AESGCM(_key(ephemeral.exchange(peer))).encrypt(
        nonce, json.dumps(credential, sort_keys=True, separators=(",", ":")).encode(), DOMAIN
    )
    envelope = {
        "v": 1,
        "receiver": public_key,
        "sender": base64.b64encode(ephemeral.public_key().public_bytes_raw()).decode(),
        "nonce": base64.b64encode(nonce).decode(),
        "ciphertext": base64.b64encode(ciphertext).decode(),
    }
    return base64.urlsafe_b64encode(
        json.dumps(envelope, sort_keys=True, separators=(",", ":")).encode()
    ).decode()


def _validate(credential):
    if (
        not isinstance(credential, dict)
        or set(credential) != {"reference", "role", "password"}
        or credential["reference"] != REFERENCE
        or credential["role"] != "ads_booking_register_ingest"
        or not isinstance(credential["password"], str)
        or not re.fullmatch(r"[0-9a-f]{64}", credential["password"])
    ):
        raise ValueError("register_credential_invalid")


def open_credential(token):
    try:
        if not isinstance(token, str) or not 100 <= len(token) <= 4096:
            raise ValueError
        envelope = json.loads(base64.b64decode(token, altchars=b"-_", validate=True))
        if (
            not isinstance(envelope, dict)
            or set(envelope) != {"v", "receiver", "sender", "nonce", "ciphertext"}
            or type(envelope["v"]) is not int
            or envelope["v"] != 1
            or not hmac.compare_digest(envelope["receiver"], receiver_public_key())
        ):
            raise ValueError
        sender = X25519PublicKey.from_public_bytes(
            base64.b64decode(envelope["sender"], validate=True)
        )
        plaintext = AESGCM(_key(_private_key().exchange(sender))).decrypt(
            base64.b64decode(envelope["nonce"], validate=True),
            base64.b64decode(envelope["ciphertext"], validate=True),
            DOMAIN,
        )
        credential = json.loads(plaintext)
        _validate(credential)
        return credential["password"]
    except Exception:
        raise ValueError("register_credential_unavailable") from None
