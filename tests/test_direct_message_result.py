from copy import deepcopy

import pytest

from apps.notifications import direct_message_result as result


def physical(ordinal=1, **changes):
    return {
        "ordinal": ordinal,
        "attempt_ref": f"attempt-{ordinal}",
        "external_id": f"direct-{ordinal}",
        "state": "accepted",
        "created_at": "2026-12-04T00:00:00Z",
        "post_started_at": "2026-12-04T00:00:01Z",
        "http_status": 200,
        "provider_id": f"provider-{ordinal}",
        "wamid": None,
        "provider_code": None,
        "failure_kind": None,
        "known_prepost_failure": False,
        "evidence_ref": f"n8n20:direct-physical:{ordinal}:attempt-{ordinal}",
        "observations": [],
    } | changes


def snapshot(**changes):
    return {
        "contract_version": result.VERSION,
        "request_id": "same-logical-request",
        "attempt_ref": "attempt-1",
        "state": "accepted",
        "reason": "provider_accepted",
        "total_attempts": 1,
        "next_action_at": None,
        "send_success": False,
        "delivered": False,
        "read": False,
        "provider_code": None,
        "evidence_ref": "n8n20:direct:logical",
        "business_id": "synthetic-business",
        "content_sha256": "a" * 64,
        "history": [physical()],
    } | changes


def observed(value, status, epoch, key="b"):
    value = deepcopy(value)
    value["history"][-1]["observations"].append(
        {
            "event_key": key * 64,
            "status": status,
            "observed_at_epoch": epoch,
            "provider_code": "131049" if status == "failed" else None,
        }
    )
    statuses = {o["status"] for p in value["history"] for o in p["observations"]}
    value.update(
        send_success=bool(statuses & {"sent", "delivered", "read"}),
        delivered=bool(statuses & {"delivered", "read"}),
        read="read" in statuses,
    )
    value["state"] = "known_failed" if status == "failed" else status
    return value


def test_http_acceptance_is_not_success_and_no_mutation():
    value = snapshot()
    checked = result.validate(value, "synthetic-business")
    assert checked["send_success"] is False and checked["state"] == "accepted"
    checked["state"] = "blocked"
    assert value["state"] == "accepted"
    with pytest.raises(ValueError, match="evidence"):
        result.validate(snapshot(send_success=True), "synthetic-business")
    with pytest.raises(ValueError, match="evidence"):
        result.validate(snapshot(state="sent"), "synthetic-business")


@pytest.mark.parametrize(
    "changes",
    [
        {"total_attempts": True},
        {"total_attempts": 2},
        {"business_id": "other"},
        {"history": [physical(2)]},
        {"content_sha256": "not-sha"},
    ],
)
def test_incomplete_or_wrong_identity_never_becomes_retry_permission(changes):
    with pytest.raises(ValueError):
        result.validate(snapshot(**changes), "synthetic-business")


def test_sent_then_same_second_failed_preserves_historic_success():
    sent = observed(snapshot(), "sent", 10)
    failed = observed(sent, "failed", 10, "c")
    merged = result.merge(sent, failed, "synthetic-business")
    assert merged["state"] == "known_failed" and merged["send_success"] is True
    assert len(merged["history"][0]["observations"]) == 2
    assert result.merge(merged, sent, "synthetic-business")["state"] == "known_failed"


def test_read_out_of_order_dominates_and_old_response_does_not_erase_it():
    read = observed(snapshot(), "read", 10)
    failure = observed(snapshot(), "failed", 20, "c")
    merged = result.merge(read, failure, "synthetic-business")
    assert merged["state"] == "read" and merged["send_success"] is True
    merged = result.merge(merged, snapshot(), "synthetic-business")
    assert merged["state"] == "read" and len(merged["history"][0]["observations"]) == 2


def test_stale_snapshot_keeps_later_attempt_and_receipt_on_older_attempt():
    previous = snapshot(
        total_attempts=2, history=[physical(), physical(2)], attempt_ref="attempt-2"
    )
    old_late_read = observed(snapshot(), "read", 30)
    merged = result.merge(previous, old_late_read, "synthetic-business")
    assert merged["total_attempts"] == 2 and merged["state"] == "read"
    assert merged["history"][1]["attempt_ref"] == "attempt-2"


@pytest.mark.parametrize(
    "key,changed", [("content_sha256", "b" * 64), ("request_id", "different-request")]
)
def test_logical_binding_not_replaced(key, changed):
    with pytest.raises(ValueError, match="binding_changed"):
        result.merge(snapshot(), snapshot(**{key: changed}), "synthetic-business")


def test_physical_or_observation_evidence_cannot_be_replaced():
    first = observed(snapshot(), "sent", 10)
    changed = observed(snapshot(), "sent", 11)
    with pytest.raises(ValueError, match="observation_changed"):
        result.merge(first, changed, "synthetic-business")
    with pytest.raises(ValueError, match="physical_binding_changed"):
        result.merge(
            snapshot(), snapshot(history=[physical(provider_id="another")]), "synthetic-business"
        )


def test_known_prepost_requires_positive_evidence_not_missing_pid():
    value = snapshot(
        history=[physical(post_started_at=None, provider_id=None, known_prepost_failure=True)]
    )
    with pytest.raises(ValueError, match="prepost"):
        result.validate(value, "synthetic-business")
