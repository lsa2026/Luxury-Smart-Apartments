"""Synthetic asymmetric credential sealing; no production credential read."""

import pytest

from apps.core.booking_register_credential import (
    REFERENCE,
    open_credential,
    receiver_public_key,
    seal_credential,
)


def credential():
    return {"reference": REFERENCE, "role": "ads_booking_register_ingest", "password": "a" * 64}


def test_credential_is_sealed_to_worker_key_with_fresh_randomness(settings, capsys):
    settings.SECRET_KEY = "synthetic-server-key-1"
    public = receiver_public_key()
    first = seal_credential(public, credential())
    second = seal_credential(public, credential())
    assert first != second and "a" * 64 not in first
    assert open_credential(first) == "a" * 64
    assert open_credential(second) == "a" * 64
    settings.SECRET_KEY = "synthetic-other-server-key"
    with pytest.raises(ValueError, match="^register_credential_unavailable$"):
        open_credential(first)
    assert not capsys.readouterr().out


@pytest.mark.parametrize(
    "field,value", [("role", "postgres"), ("reference", "other"), ("password", "short")]
)
def test_wrong_scope_is_not_sealed(field, value):
    data = credential()
    data[field] = value
    with pytest.raises(ValueError, match="^register_credential_invalid$"):
        seal_credential(receiver_public_key(), data)


@pytest.mark.parametrize("value", ["", "invalid" * 50, "e30=" * 100])
def test_malformed_ciphertext_is_generic_and_secret_free(value):
    with pytest.raises(ValueError, match="^register_credential_unavailable$"):
        open_credential(value)
