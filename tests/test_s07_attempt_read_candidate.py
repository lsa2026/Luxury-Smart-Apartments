"""Unconnected source capability proposal; no token artifacts or network."""

from copy import deepcopy
from types import SimpleNamespace
from uuid import UUID

import pytest
from django.core import signing

from apps.reservations import morning07_attempt_candidate as source


def bound():
    identity = {
        "scenario": "07",
        "source_family": "lsa07",
        "job_sha256": "a" * 64,
        "content_digest": "b" * 64,
        "reservation_key": "morning07:00000000-0000-4000-8000-000000000007",
        "reservation_revision": "1",
        "recipient_ref": "site01:synthetic-only",
        "source_event_key": "website:07:core:00000000-0000-4000-8000-000000000071",
        "source_message_type": "status_new",
        "purpose": "booking_confirmation",
    }
    item = SimpleNamespace(
        identity=identity,
        state="prepared",
        attempts_claimed=0,
        request_id="n8n20-" + "c" * 64,
        prepare_ref="d" * 64,
        expectation_ref=UUID("00000000-0000-4000-8000-000000000072"),
        provider_message_id="",
        wamid="",
        source_binding={"morning_source_version": "unified-morning-2"},
    )
    facts = {
        **identity,
        "recipient_e164": "+16502530000",
        "current_source_verified": True,
        "domain_authorized": True,
        "dispatch_allowed": False,
    }
    return item, facts


def issue(item, facts, **kwargs):
    return source.issue(
        item,
        facts,
        family=kwargs.pop("family", "lsa07"),
        now_epoch=1000,
        message_expires_at_epoch=kwargs.pop("until", 5000),
        **kwargs,
    )


def history(item, count):
    item.attempts_claimed, item.state = count, "failed"
    item.source_binding["s07_attempt_history"] = {
        "complete_through_ordinal": count,
        "current_state": "known_failed",
        "any_delivered_or_read": False,
        "request_id": item.request_id,
        "prepare_ref": item.prepare_ref,
        "content_digest": item.identity["content_digest"],
    }


def test_fresh_read_exact_shape_and_no_state_or_cap_persistence(settings):
    item, facts = bound()
    before = deepcopy(vars(item))
    result = issue(item, facts)
    assert set(result) == {
        "contract_version",
        "source_family",
        "job_sha256",
        "request_id",
        "expectation_ref",
        "prepare_ref",
        "content_digest",
        "next_attempt_ordinal",
        "expires_at_epoch",
        "header",
        "capability",
        "dispatch_allowed",
    }
    assert result["next_attempt_ordinal"] == 1 and result["expires_at_epoch"] == 1120
    assert result["dispatch_allowed"] is False and vars(item) == before
    p = source.read(result["capability"], family="lsa07", job_sha256="a" * 64, now_epoch=1000)
    assert set(p) == source.PAYLOAD_FIELDS and len(p) == 14
    assert p["dispatch_revision"] == "1"
    assert "recipient_e164" not in p and "capability" not in item.source_binding


@pytest.mark.parametrize("family", list(source.HEADERS))
def test_all_four_existing_s07_families_keep_fixed_header(settings, family):
    item, facts = bound()
    item.identity["source_family"] = facts["source_family"] = family
    result = issue(item, facts, family=family)
    assert result["header"] == source.HEADERS[family]


def test_after_failure_actual_total_is_never_turned_into_zero(settings):
    item, facts = bound()
    history(item, 2)
    result = issue(item, facts)
    assert result["next_attempt_ordinal"] == 3
    assert item.attempts_claimed == 2
    history(item, 3)
    # READ ordinal4 conveys no automatic or manager SEND authorization.
    assert issue(item, facts)["next_attempt_ordinal"] == 4
    assert issue(item, facts)["dispatch_allowed"] is False


@pytest.mark.parametrize("state", ["accepted", "sent", "uncertain", "delivered", "read"])
def test_unknown_or_success_never_receives_a_retry_cap(settings, state):
    item, facts = bound()
    history(item, 1)
    item.state = state
    with pytest.raises(ValueError):
        issue(item, facts)


def test_incomplete_or_conflicting_history_never_grants_read(settings):
    item, facts = bound()
    history(item, 2)
    item.source_binding["s07_attempt_history"]["complete_through_ordinal"] = 1
    with pytest.raises(ValueError, match="complete_known_failure"):
        issue(item, facts)
    history(item, 2)
    item.source_binding["s07_attempt_history"]["any_delivered_or_read"] = True
    with pytest.raises(ValueError, match="complete_known_failure"):
        issue(item, facts)


@pytest.mark.parametrize(
    "field,value",
    [
        ("scenario", "08"),
        ("domain_authorized", False),
        ("current_source_verified", False),
        ("reservation_revision", "2"),
        ("recipient_ref", "another-recipient"),
        ("job_sha256", "e" * 64),
    ],
)
def test_current_domain_and_bound_identity_cannot_be_replaced(settings, field, value):
    item, facts = bound()
    facts[field] = value
    with pytest.raises(ValueError):
        issue(item, facts)


def test_old_unmarked_expectation_is_not_adopted(settings):
    item, facts = bound()
    item.source_binding.clear()
    with pytest.raises(ValueError):
        issue(item, facts)


def test_ttl_and_original_message_expiry_are_both_enforced(settings):
    item, facts = bound()
    result = issue(item, facts, until=1010)
    assert result["expires_at_epoch"] == 1010
    with pytest.raises(ValueError):
        source.read(result["capability"], family="lsa07", job_sha256="a" * 64, now_epoch=1010)
    with pytest.raises(ValueError):
        issue(item, facts, until=999)
    with pytest.raises(ValueError):
        source.read(
            result["capability"], family="lsa07_payment", job_sha256="a" * 64, now_epoch=1001
        )
    with pytest.raises(signing.BadSignature):
        source.read(
            result["capability"] + "tampered", family="lsa07", job_sha256="a" * 64, now_epoch=1001
        )
