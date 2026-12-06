"""Candidate only: no live API, financial mutation, secret or activation."""

from copy import deepcopy

import pytest
from django.utils.crypto import salted_hmac

from apps.core.direct_ads_identity_contract import (
    DOMAIN,
    VERSION,
    append_marker,
    derived_hostaway_alias_key,
    hostaway_alias,
    parse_marker,
    preserve_pin,
)


def pin():
    return {
        "contract_version": VERSION,
        "site_alias": "a" * 64,
        "order_id": "b" * 40,
        "is_test": False,
        "denied": False,
    }


@pytest.mark.parametrize("identity", [1, "99980001", "00099980001", 72746098])
def test_single_domain_subkey_reproduces_current_canonical_alias_without_root_on_receiver(identity):
    root = "synthetic-root-ليس-سرا-حقيقيا"
    key = derived_hostaway_alias_key(root)
    assert (
        hostaway_alias(identity, key)
        == salted_hmac(
            DOMAIN,
            str(int(identity)),
            secret=root,
            algorithm="sha256",
        ).hexdigest()
    )
    assert (
        hostaway_alias(identity, key)
        != salted_hmac(
            "marketing-financial-event.v1",
            str(int(identity)),
            secret=root,
        ).hexdigest()
    )


@pytest.mark.parametrize("identity", [True, 0, -1, "1.0", "١٢٣", "+123", "abc"])
def test_invalid_or_lossy_hostaway_identity_is_not_correlated(identity):
    with pytest.raises(ValueError, match="invalid_locator"):
        hostaway_alias(identity, b"x" * 32)


def test_marker_retains_extension_marker_and_notes_byte_for_byte_and_is_idempotent():
    note = "EXT01:11111111-1111-4111-8111-111111111111\nExisting approved note"
    result = append_marker(note, pin())
    assert result.startswith(note + "\nADS01:")
    assert parse_marker(result) == pin()
    assert append_marker(result, pin()) == result
    assert len(result) < 250


def test_marker_conflicts_duplicates_and_bad_suffix_are_not_accepted():
    note = append_marker("", pin())
    other = pin()
    other["order_id"] = "c" * 40
    for value in (note + "\n" + note, note + ":extra", "ADS01:unknown"):
        with pytest.raises(ValueError, match="invalid_marker"):
            parse_marker(value)
    with pytest.raises(ValueError, match="marker_conflict"):
        append_marker(note, other)


def test_pin_never_changes_after_first_prepared_post_or_root_rotation():
    first = pin()
    assert preserve_pin(first, deepcopy(first)) == first
    changed = pin()
    changed["site_alias"] = "c" * 64
    with pytest.raises(ValueError, match="immutable"):
        preserve_pin(first, changed)


@pytest.mark.parametrize(
    "key,value", [("is_test", 1), ("denied", 0), ("order_id", "ha-" + "a" * 64)]
)
def test_marker_cannot_supply_financial_values_authority_or_untyped_flags(key, value):
    changed = pin()
    changed[key] = value
    with pytest.raises(ValueError, match="invalid_pin"):
        append_marker("", changed)
    changed = pin()
    changed["paid"] = True
    with pytest.raises(ValueError, match="invalid_pin"):
        append_marker("", changed)


def test_legacy_without_marker_does_not_get_adopted_or_rekeyed():
    assert parse_marker("EXT01:old-extension\nLegacy note") is None


@pytest.mark.django_db
def test_existing_retirement_switches_remove_only_ads_dispatch_and_do_not_touch_history(
    settings,
    django_assert_num_queries,
):
    from apps.core.booking_register_signals import mark_dirty
    from apps.core.tasks import sync_paid_purchase_source
    from scheduler_runtime.schedule import build_beat_schedule

    settings.ADS_BOOKING_REGISTER_ENABLED = False
    settings.ADS_PAID_SOURCE_SYNC_ENABLED = False
    with django_assert_num_queries(0):
        assert sync_paid_purchase_source.run() == {"status": "disabled"}
        assert mark_dirty(["synthetic-only-no-write"]) is None
    before = {
        "ADS_BOOKING_REGISTER_ENABLED": True,
        "CONTACT_AI_PROVIDER": "gemini",
        "MESSAGE_SOURCE_RELAY_ENABLED": True,
        "HOSTAWAY_AUTO_SYNC_ENABLED": False,
        "HOSTAWAY_PRICE_CALENDAR_SYNC_ENABLED": False,
        "HOSTAWAY_WEBSITE_RESERVATION_SYNC_ENABLED": False,
        "HOSTAWAY_WEBHOOK_PROCESSING_ENABLED": False,
        "TRUSTINDEX_REVIEW_SYNC_ENABLED": False,
        "CELERY_SYNC_DISPATCH_ENABLED": False,
        "EMAIL_TASK_SCHEDULE_ENABLED": False,
        "BOOKING_EXPIRATION_INTERVAL_MINUTES": 5,
    }
    after = {**before, "ADS_BOOKING_REGISTER_ENABLED": False}
    original, retired = build_beat_schedule(before), build_beat_schedule(after)
    assert set(original) - set(retired) == {"site-paid-purchase-source"}
    assert {k: v for k, v in original.items() if k != "site-paid-purchase-source"} == retired
