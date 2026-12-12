"""Provider casing and stale chain reconciliation with real financial proofs."""

from concurrent.futures import ThreadPoolExecutor
from dataclasses import replace
from datetime import timedelta
from unittest.mock import patch

import pytest
from django.db import close_old_connections, connection, transaction
from django.utils import timezone

from apps.reservations.models import StayExtension, StayExtensionChain, StayExtensionEvent
from apps.reservations.stay_extensions import chain_context, payment_verified, start_extension
from tests import test_stay_extensions as previous
from tests.test_manual_booking_operations_phase61 import FakeAvailabilityService

setup_extension = previous.setup_extension
pytestmark = pytest.mark.django_db


def paid_member(case, monkeypatch, *, label, receipt=True):
    _, provider, _ = previous.create_child(case, monkeypatch)
    # Collection is committed before its chain projection (the actual defect).
    with patch.object(previous, "refresh_chain"):
        previous.pay(case, with_receipt=receipt)
    reservation = case.extension.reservation
    type(reservation).objects.filter(pk=reservation.pk).update(payment_status=label)
    reservation.refresh_from_db()
    case.extension.refresh_from_db()
    assert case.extension.state == "created_unpaid"
    return provider


@pytest.mark.parametrize("label", ["paid", "Paid", "PAID", " Paid "])
@pytest.mark.parametrize("receipt", [True, False])
def test_paid_label_still_requires_matching_financial_proof(
    setup_extension, monkeypatch, label, receipt
):
    case = setup_extension
    paid_member(case, monkeypatch, label=label, receipt=receipt)
    assert payment_verified(case.extension.reservation) is receipt


@pytest.mark.django_db(transaction=True)
@pytest.mark.parametrize(
    "blocker,parallel",
    [
        (None, False),
        (None, True),
        ("missing_receipt", False),
        ("review", False),
        ("cancelled", False),
    ],
)
def test_second_extension_reconciles_only_verified_member_and_reuses_same_draft(
    setup_extension, monkeypatch, blocker, parallel
):
    if parallel and connection.vendor != "postgresql":
        pytest.skip("Requires real PostgreSQL row locks")
    case = setup_extension
    provider = paid_member(case, monkeypatch, label="Paid", receipt=blocker != "missing_receipt")
    if blocker == "review":
        StayExtensionChain.objects.filter(pk=case.extension.chain_id).update(review_required=True)
    elif blocker == "cancelled":
        StayExtension.objects.filter(pk=case.extension.pk).update(state="cancelled")
    raw = {**case.raw, **provider.posts[0], "id": 92001, "status": "new", "channelName": "Direct"}
    at = timezone.now() + timedelta(days=1)
    monkeypatch.setattr("django.utils.timezone.now", lambda: at)
    available = replace(
        case.available,
        quote=replace(
            case.available.quote,
            check_in=case.available.quote.check_out,
            check_out=case.available.quote.check_out + timedelta(days=1),
            nights=1,
        ),
    )
    kwargs = dict(
        raw=raw,
        check_out=available.quote.check_out,
        guests=2,
        actor=case.actor,
        availability_service=FakeAvailabilityService(available),
    )
    before_events = StayExtensionEvent.objects.count()
    if blocker:
        with pytest.raises(ValueError, match="previous_extension_not_active"):
            start_extension(**kwargs)
        assert StayExtension.objects.count() == 1
        assert StayExtensionEvent.objects.count() == before_events
        return
    # A failed downstream quote/start must not commit a partial reconciliation.
    with transaction.atomic():
        start_extension(**kwargs)
        transaction.set_rollback(True)
    case.extension.refresh_from_db()
    assert case.extension.state == "created_unpaid"
    if parallel:

        def create():
            close_old_connections()
            try:
                return start_extension(**kwargs).pk
            finally:
                close_old_connections()

        with ThreadPoolExecutor(max_workers=2) as pool:
            ids = list(pool.map(lambda _: create(), range(2)))
        assert ids[0] == ids[1]
        second = StayExtension.objects.get(pk=ids[0])
    else:
        second = start_extension(**kwargs)
    assert start_extension(**kwargs).pk == second.pk
    assert StayExtension.objects.count() == 2
    assert second.state == "draft" and second.reservation_id is None
    case.extension.refresh_from_db()
    assert case.extension.state == "active"
    state = chain_context(StayExtensionChain.objects.get(pk=second.chain_id))
    assert state["terminal_hostaway_reservation_id"] == 92001
    assert len(provider.posts) == 1  # No new Hostaway booking or payment.
