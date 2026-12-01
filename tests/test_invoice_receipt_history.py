"""Signed invoice chronology, including out-of-order callbacks, on real models."""

# ruff: noqa: F811

from datetime import timedelta

import pytest
from django.core.exceptions import ValidationError

from apps.notifications.services import sama_invoice_source as source
from tests.test_guest_invoices import payload, property_obj  # noqa: F401
from tests.test_sama_invoice_source import dispatch, receipt  # noqa: F401

pytestmark = pytest.mark.django_db


def proof(row, times, **changes):
    selected = (
        "read"
        if times["read"] is not None
        else "delivered"
        if times["delivered"] is not None
        else "rejected"
        if times["failed"] is not None
        and (times["sent"] is None or times["failed"] >= times["sent"])
        else "sent"
        if times["sent"] is not None
        else "accepted"
    )
    return receipt(
        row,
        state=selected,
        outcome="rejected" if selected == "rejected" else "accepted",
        failure_observed=times["failed"] is not None,
        send_success=any(times[s] is not None for s in ("sent", "delivered", "read")),
        status_timestamps=times,
        failure_evidence_ref="sma19-invoice:synthetic-failure"
        if times["failed"] is not None
        else None,
        receipt_evidence_ref="sma19-invoice:synthetic-current-" + selected,
        **changes,
    )


@pytest.mark.parametrize("reverse", [False, True])
def test_newer_signed_sent_survives_historical_failure(dispatch, monkeypatch, reverse):
    row = dispatch
    at = int(row.not_before.timestamp())
    monkeypatch.setattr(source.timezone, "now", lambda: row.not_before + timedelta(seconds=10))
    earlier = proof(row, {"sent": None, "failed": at + 2, "delivered": None, "read": None})
    newer = proof(row, {"sent": at + 4, "failed": at + 2, "delivered": None, "read": None})
    for item in [newer, earlier] if reverse else [earlier, newer]:
        source.import_receipt(row, item)
    row.refresh_from_db()
    assert row.provider_state == "sent" and row.failure_observed
    assert row.failure_evidence_ref == "sma19-invoice:synthetic-failure"
    assert row.receipt_evidence_ref == "sma19-invoice:synthetic-current-sent"
    assert row.receipt_history["send_success"] is True
    assert row.delivery.status == "accepted" and row.delivery.attempt_count == 1


def test_later_failure_keeps_send_history_and_read_wins(dispatch, monkeypatch):
    row = dispatch
    at = int(row.not_before.timestamp())
    monkeypatch.setattr(source.timezone, "now", lambda: row.not_before + timedelta(seconds=10))
    times = {"sent": at + 2, "failed": at + 4, "delivered": None, "read": None}
    source.import_receipt(row, proof(row, times))
    assert row.provider_state == "rejected" and row.receipt_history["send_success"]
    source.import_receipt(row, proof(row, {**times, "read": at + 5}))
    assert row.provider_state == "read" and row.failure_observed
    source.import_receipt(row, proof(row, times))
    row.refresh_from_db()
    assert row.provider_state == "read"


@pytest.mark.parametrize(
    "change",
    [
        {"send_success": True},
        {
            "send_success": True,
            "status_timestamps": {"sent": None, "delivered": None, "read": None, "failed": None},
            "failure_evidence_ref": None,
        },
        {
            "send_success": False,
            "status_timestamps": {"sent": True, "delivered": None, "read": None, "failed": None},
            "failure_evidence_ref": None,
        },
    ],
)
def test_incomplete_or_invented_signed_group_is_rejected(dispatch, change):
    with pytest.raises(ValidationError):
        source.import_receipt(dispatch, receipt(dispatch, **change))
    dispatch.refresh_from_db()
    assert dispatch.receipt_history == {} and dispatch.delivery.attempt_count == 0
