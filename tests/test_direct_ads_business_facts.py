"""Synthetic wire/signature only. No live key, reservation or provider write."""

from copy import deepcopy

import pytest
from cryptography.hazmat.primitives import serialization

from apps.core.direct_ads_business_facts import VERSION, sign_facts, signing_key, verify_facts


def example():
    return {
        "contract_version": VERSION,
        "hostaway_id": "99980001",
        "site_alias": "a" * 64,
        "order_id": "b" * 40,
        "revision": 1,
        "listing_map_id": 315814,
        "is_test": False,
        "denied": False,
        "extension": {"kind": "none", "parent_hostaway_id": None},
        "financial": {
            "state": "verified",
            "booking_total": "1000.00",
            "paid_total": "1000.00",
            "refunded_total": "0",
            "currency": "SAR",
            "paid_at": "2026-12-01T10:00:00Z",
            "basis": "site_offline_received",
            "authority_ref": "synthetic-only",
            "evidence_ref": "c" * 64,
        },
        "observed_at": "2026-12-01T10:01:00Z",
    }


def public(key):
    return key.public_key().public_bytes(serialization.Encoding.Raw, serialization.PublicFormat.Raw)


def test_public_only_edge_verifies_signed_minimal_unchanged_money_and_time():
    key = signing_key("synthetic-root-not-production")
    value = example()
    envelope = sign_facts(value, key)
    assert verify_facts(envelope, public(key)) == value
    assert len(str(envelope)) < 2000


@pytest.mark.parametrize("state", ["unresolved", "refunded"])
def test_known_problem_keeps_its_distinct_state_and_cannot_be_relabelled_absent(state):
    key = signing_key("synthetic-only")
    facts = example()
    facts["financial"]["state"] = state
    assert verify_facts(sign_facts(facts, key), public(key))["financial"]["state"] == state
    facts["financial"]["state"] = "unknown"
    with pytest.raises(ValueError, match="unknown_contains_payment_evidence"):
        sign_facts(facts, key)


@pytest.mark.parametrize("change", ["verified", "paid_total", "refunded_total", "paid_at", "basis"])
def test_null_ha_profile_cannot_claim_payment(change):
    from apps.core.direct_ads_business_facts import UNBOUND_VERSION

    facts = example()
    facts.update(contract_version=UNBOUND_VERSION, hostaway_id=None)
    f = facts["financial"]
    f.update(state="unknown", paid_total=None, refunded_total=None, paid_at=None, basis="unknown")
    if change == "verified":
        f["state"] = "verified"
    else:
        f[change] = example()["financial"][change]
    with pytest.raises(ValueError, match="unbound_cannot_be_payment"):
        sign_facts(facts, signing_key("synthetic"))


@pytest.mark.parametrize("change", ["amount", "time", "identity", "denial"])
def test_modified_or_moved_fact_is_rejected_without_any_financial_side_effect(change):
    key = signing_key("synthetic-root-not-production")
    envelope = sign_facts(example(), key)
    if change == "amount":
        envelope["payload"]["financial"]["paid_total"] = "2000"
    elif change == "time":
        envelope["payload"]["financial"]["paid_at"] = "2026-12-01T10:00:01Z"
    elif change == "identity":
        envelope["payload"]["hostaway_id"] = "99980002"
    else:
        envelope["payload"]["denied"] = True
    with pytest.raises(ValueError, match="unverified"):
        verify_facts(envelope, public(key))


def test_untrusted_key_and_raw_guest_field_are_never_accepted():
    key = signing_key("synthetic-root-not-production")
    envelope = sign_facts(example(), key)
    with pytest.raises(ValueError, match="untrusted_key"):
        verify_facts(envelope, public(signing_key("another-synthetic-root")))
    value = example()
    value["guest_email"] = "never-send@example.invalid"
    with pytest.raises(ValueError, match="fields"):
        sign_facts(value, key)


@pytest.mark.parametrize(
    "field,value",
    [
        ("paid_at", None),
        ("paid_at", "2026-12-01T10:00:00"),
        ("paid_total", None),
        ("refunded_total", None),
        ("evidence_ref", None),
    ],
)
def test_signed_does_not_mean_paid_without_actual_proof_fields(field, value):
    key = signing_key("synthetic-root-not-production")
    facts = deepcopy(example())
    facts["financial"][field] = value
    with pytest.raises(ValueError):
        sign_facts(facts, key)
