"""Frozen32-field proofs, synthetic identities; no runtime or database import."""

import hashlib
import json
from copy import deepcopy
from pathlib import Path
from types import SimpleNamespace

import pytest

from apps.reservations import message_receipts as receipts
from apps.reservations import morning07_attempt_candidate as read_authority
from apps.reservations import morning07_history_candidate as history


def binding():
    identity = {
        "request_id": "n8n20-" + "a" * 64,
        "binding_ref": "synthetic-binding",
        "source_family": "lsa07",
        "job_sha256": "b" * 64,
        "source_event_key": "website:07:core:00000000-0000-4000-8000-000000000071",
        "scenario": "07",
        "reservation_key": "morning07:00000000-0000-4000-8000-000000000007",
        "reservation_revision": "1",
        "recipient_ref": "site01:synthetic",
        "purpose": "booking_confirmation",
        "source_message_type": "status_new",
        "content_digest": "c" * 64,
        "business_sender": "synthetic-sender",
        "waba_id": "synthetic-account",
        "phone_id": "synthetic-phone",
        "language": "en",
    }
    assert set(identity) == set(receipts.IDENTITY_FIELDS)
    return SimpleNamespace(
        identity=identity,
        request_id=identity["request_id"],
        prepare_ref="d" * 64,
        prepared_at_epoch=1000,
        attempts_claimed=0,
        source_binding={"morning_source_version": "unified-morning-2"},
    )


def proof(item, ordinal, *, total=2, state="failed", epoch=1002, original=False):
    ref = (
        f"backend19:morning-original:1:{item.request_id}"
        if original
        else f"backend19:morning-physical:{ordinal}:{ordinal:064x}"
    )
    p = {
        **item.identity,
        "contract_version": "yc19-receipt-proof-1",
        "source": "backend19",
        "provider_message_id": f"synthetic-pid-{ordinal}",
        "wamid": f"synthetic-wamid-{ordinal}",
        "transport": "ycloud",
        "state": state,
        "delivered": state in {"delivered", "read"},
        "receipt_evidence_ref": ref + f":signed-{state}-{epoch}",
        "observed_at_epoch": epoch,
        "proof_stage": "attempt_claimed",
        "attempts_claimed": total,
        "provider_attempted": True,
        "prepare_ref": item.prepare_ref,
        "prepared_at_epoch": item.prepared_at_epoch,
        "attempt_count_basis": "durable_claim_not_observed_post_count",
        "dispatch_allowed": False,
    }
    assert len(p) == 32 and set(p) == receipts.PROOF_FIELDS
    return p


def frame(item, proofs, *, total=2, after=0, cursor=None):
    return {
        "after_ordinal": after,
        "packet": {
            "contract_version": "yc19-morning-receipt-history-1",
            "request_id": item.request_id,
            "attempts_claimed": total,
            "manager_basis": "known_failed",
            "automatic_basis": {
                "contract_version": "yc19-morning-attempt-basis-1",
                "request_id": item.request_id,
                "state": "ready",
                "basis": "known_failed",
                "total_attempts": total,
                "next_attempt_ordinal": total + 1,
                "retry_not_before": 1007,
                "dispatch_allowed": False,
            },
            "proofs": proofs,
            "next_after_ordinal": cursor,
            "dispatch_allowed": False,
        },
    }


def test_both_physical_ids_are_retained_without_reset_and_reimport_is_idempotent():
    item = binding()
    before = deepcopy(item.source_binding)
    frames = [frame(item, [proof(item, 1), proof(item, 2)])]
    result = history.merge(item, frames, now_epoch=1010)
    assert item.source_binding == before
    h = result["s07_attempt_history"]
    assert h["complete_through_ordinal"] == 2 and h["current_state"] == "known_failed"
    assert (
        h["physical"]["1"]["observations"][0]["provider_message_id"]
        != h["physical"]["2"]["observations"][0]["provider_message_id"]
    )
    item.source_binding, item.attempts_claimed = result, 2
    assert history.merge(item, frames, now_epoch=1010) == result


def test_sent_then_failed_retains_both_events_even_with_equal_epoch():
    item = binding()
    frames = [frame(item, [proof(item, 1, state="sent"), proof(item, 1), proof(item, 2)])]
    h = history.merge(item, frames, now_epoch=1010)["s07_attempt_history"]
    assert h["any_signed_sent"] is True and h["current_state"] == "known_failed"
    assert [x["state"] for x in h["physical"]["1"]["observations"]] == ["sent", "failed"]


def test_late_delivery_of_first_physical_wins_over_second_failure_and_is_never_erased():
    item = binding()
    initial = [frame(item, [proof(item, 1), proof(item, 2)])]
    item.source_binding = history.merge(item, initial, now_epoch=1010)
    item.attempts_claimed = 2
    late = [frame(item, [proof(item, 1), proof(item, 1, state="read", epoch=1005), proof(item, 2)])]
    item.source_binding = history.merge(item, late, now_epoch=1010)
    assert item.source_binding["s07_attempt_history"]["current_state"] == "read"
    assert (
        history.merge(item, initial, now_epoch=1010)["s07_attempt_history"]["current_state"]
        == "read"
    )


def test_complete_pagination_and_original_attempt_namespace():
    item = binding()
    pages = [
        frame(item, [proof(item, 1, original=True)], cursor=1),
        frame(item, [proof(item, 2)], after=1),
    ]
    assert (
        history.merge(item, pages, now_epoch=1010)["s07_attempt_history"][
            "complete_through_ordinal"
        ]
        == 2
    )
    with pytest.raises(history.Incomplete):
        history.merge(item, pages[:1], now_epoch=1010)
    with pytest.raises(ValueError):
        history.merge(item, pages[1:], now_epoch=1010)


@pytest.mark.parametrize(
    "field,value",
    [
        ("request_id", "n8n20-wrong"),
        ("binding_ref", "other-binding"),
        ("prepare_ref", "e" * 64),
        ("content_digest", "f" * 64),
        ("phone_id", "another-account"),
        ("source_family", "lsa08"),
        ("attempts_claimed", 1),
    ],
)
def test_no_cross_binding_account_content_or_claim_projection(field, value):
    item = binding()
    p = proof(item, 2)
    p[field] = value
    with pytest.raises(ValueError):
        history.merge(item, [frame(item, [proof(item, 1), p])], now_epoch=1010)


def test_same_physical_cannot_switch_provider_id():
    item = binding()
    item.source_binding = history.merge(
        item, [frame(item, [proof(item, 1), proof(item, 2)])], now_epoch=1010
    )
    p = proof(item, 2)
    p["provider_message_id"] = "different-pid"
    with pytest.raises(ValueError, match="provider_conflict"):
        history.merge(item, [frame(item, [proof(item, 1), p])], now_epoch=1010)


def test_no_late_ordinal_cursor_or_unknown_outcome_can_authorize_an_attempt():
    item = binding()
    with pytest.raises(history.Incomplete):
        history.merge(item, [frame(item, [proof(item, 2)])], now_epoch=1010)
    p = proof(item, 2, state="uncertain")
    p.update(provider_message_id=None, wamid=None, provider_attempted=None, observed_at_epoch=None)
    result = history.merge(item, [frame(item, [proof(item, 1), p])], now_epoch=1010)
    assert result["s07_attempt_history"]["current_state"] == "unknown"


def test_history_counter_cannot_decrease_or_silently_change_during_pagination():
    item = binding()
    item.attempts_claimed = 3
    with pytest.raises(history.Incomplete):
        history.merge(item, [frame(item, [proof(item, 1), proof(item, 2)])], now_epoch=1010)
    item.attempts_claimed = 0
    pages = [
        frame(item, [proof(item, 1)], cursor=1),
        frame(item, [proof(item, 2, total=3)], total=3, after=1),
    ]
    with pytest.raises(history.Incomplete):
        history.merge(item, pages, now_epoch=1010)


def test_actual_root_generated_fixture_retains_late_read_and_blocks_a_new_cap(settings):
    path = Path(__file__).parent / "fixtures/s07/receipt-history.synthetic.json"
    # The peer file was captured on Windows. Git normalizes CRLF on Linux;
    # pin the canonical LF bytes, without changing any JSON field/value.
    blob = path.read_bytes().replace(b"\r\n", b"\n")
    assert (
        hashlib.sha256(blob).hexdigest()
        == "5ee4bd3f09cb669e9ac1bf63d635e5656cd3abc80db54c965732fb5af5e3b198"
    )
    packet = json.loads(blob)
    p = packet["proofs"][0]
    item = SimpleNamespace(
        identity={k: p[k] for k in receipts.IDENTITY_FIELDS},
        request_id=p["request_id"],
        prepare_ref=p["prepare_ref"],
        prepared_at_epoch=p["prepared_at_epoch"],
        attempts_claimed=0,
        state="prepared",
        expectation_ref="00000000-0000-4000-8000-000000000072",
        source_binding={"morning_source_version": "unified-morning-2"},
        provider_message_id="",
        wamid="",
    )
    now = max(x["observed_at_epoch"] or 0 for x in packet["proofs"]) + 1
    item.source_binding = history.merge(
        item, [{"after_ordinal": 0, "packet": packet}], now_epoch=now
    )
    h = item.source_binding["s07_attempt_history"]
    assert h["complete_through_ordinal"] == packet["attempts_claimed"] == 2
    assert h["current_state"] == "read" and h["any_delivered_or_read"] is True
    assert len(h["physical"]) == 2
    assert len(h["physical"]["1"]["observations"]) == 2
    item.state, item.attempts_claimed = "read", 2
    facts = {
        **item.identity,
        "recipient_e164": "+16502530000",
        "current_source_verified": True,
        "domain_authorized": True,
        "dispatch_allowed": False,
    }
    with pytest.raises(ValueError):
        read_authority.issue(
            item,
            facts,
            family=item.identity["source_family"],
            now_epoch=now,
            message_expires_at_epoch=now + 500,
        )
