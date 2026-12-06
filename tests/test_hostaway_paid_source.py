from unittest.mock import Mock, patch

import pytest

from apps.core.hostaway_paid_source import SourceIncomplete, read_paid_staging


def response(rows, count=None):
    return {"status": "success", "result": rows, "count": len(rows) if count is None else count}


def reservation(identity, **extra):
    return {
        "id": identity,
        "listingMapId": 315814,
        "paymentStatus": "Paid",
        "status": "new",
        **extra,
    }


def correlation(**extra):
    return {
        "correlation_state": "matched_existing",
        "is_test": False,
        "payment_evidence": [],
        **extra,
    }


def test_complete_pagination_reads_paid_only_and_never_exports():
    rows = [reservation(i, paymentStatus="Unpaid") for i in range(1, 101)]
    client = Mock()
    client._get_json.side_effect = [
        response(rows, 101),
        response([reservation(101)], 101),
        response([]),
    ]
    with patch(
        "apps.core.hostaway_paid_source.read_hostaway_purchase", return_value=correlation()
    ) as cross:
        result = read_paid_staging(client, 315814)
    assert result["complete"] and result["reservation_rows"] == 101
    assert result["reservation_pages"] == 2 and result["charge_pages"] == 1
    assert not result["export_rows"] and not result["dispatch_allowed"]
    cross.assert_called_once_with(101)
    assert ("offset", 100) in client._get_json.call_args_list[1].kwargs["params"]
    assert {call[0] for call in client.method_calls} == {"_get_json"}


@pytest.mark.parametrize("bad", [511786, 325731, True, "1;DROP", None])
def test_excluded_listing_never_reaches_provider(bad):
    client = Mock()
    with pytest.raises(SourceIncomplete):
        read_paid_staging(client, bad)
    client._get_json.assert_not_called()


@pytest.mark.parametrize(
    "value", [None, {}, response([reservation(1, listingMapId=325731)]), response([], 2)]
)
def test_incomplete_or_wrong_scope_has_no_partial_batch(value):
    client = Mock()
    client._get_json.return_value = value
    with pytest.raises(SourceIncomplete):
        read_paid_staging(client, 315814)


def test_repeated_page_is_rejected_instead_of_advancing_checkpoint():
    client = Mock()
    client._get_json.return_value = response([reservation(i) for i in range(1, 101)], 200)
    with pytest.raises(SourceIncomplete, match="pagination_identity_overlap"):
        read_paid_staging(client, 315814)


def test_extension_partial_refund_and_multiple_identity_remain_held():
    client = Mock()
    client._get_json.side_effect = [
        response([reservation(1)]),
        response(
            [{"id": 99, "reservationId": 1, "status": "refunded", "scheduledDate": "2026-12-01"}]
        ),
    ]
    cross = correlation(
        correlation_state="multiple_transactions",
        is_extension=True,
        payment_evidence=[{"payment_revision": True}],
    )
    with patch("apps.core.hostaway_paid_source.read_hostaway_purchase", return_value=cross):
        result = read_paid_staging(client, 315814)
    candidate = result["private_candidates"][0]
    assert candidate["state"] == "held"
    assert {
        "extension_not_new_booking",
        "payment_revision_or_partial",
        "refund_observed",
        "multiple_transactions_require_review",
    } <= set(candidate["reasons"])
    assert candidate["conversion_time"] is None and result["export_rows"] == []
    assert candidate["record_state"] == "withheld"
    assert len(candidate["source_record_id"]) == 64


def test_charge_for_another_reservation_is_rejected():
    client = Mock()
    client._get_json.side_effect = [
        response([reservation(1)]),
        response([{"id": 99, "reservationId": 2}]),
    ]
    with pytest.raises(SourceIncomplete, match="scope_mismatch"):
        read_paid_staging(client, 315814)
