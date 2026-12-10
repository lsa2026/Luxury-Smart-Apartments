"""Committed callback visibility and repricing/create races on native PostgreSQL."""

from concurrent.futures import ThreadPoolExecutor
from decimal import Decimal
from threading import Event

import pytest
from django.db import close_old_connections, connection

from apps.reservations.extension_recovery import approve_reprice
from apps.reservations.manual_bookings import create_manual_booking_in_hostaway
from apps.reservations.models import StayExtension
from apps.reservations.services.hostaway_booking import HostawayBookingService
from tests import test_stay_extensions as extension_cases
from tests.test_extension_recovery import blocked, fresh, refresh

setup_extension = extension_cases.setup_extension
pytestmark = pytest.mark.django_db(transaction=True)


@pytest.fixture(autouse=True)
def native_only():
    if connection.vendor != "postgresql":
        pytest.skip("Production row locks require PostgreSQL")


def test_create_paused_before_ownership_cannot_send_old_quote(setup_extension, monkeypatch):
    case = setup_extension
    extension, provider, _ = blocked(case, monkeypatch, expire=False)
    entered, release = Event(), Event()

    class PausedAvailability:
        def check(self, request, **kwargs):
            entered.set()
            assert release.wait(15)
            return case.available

    service = HostawayBookingService(client=provider, availability_service=PausedAvailability())

    def old_create():
        close_old_connections()
        try:
            return create_manual_booking_in_hostaway(
                draft_id=extension.draft_id, booking_service=service
            ).code
        finally:
            close_old_connections()

    with ThreadPoolExecutor(max_workers=1) as pool:
        old = pool.submit(old_create)
        assert entered.wait(15)
        try:
            assert refresh(case).code == "rechecked"
        finally:
            release.set()
        assert old.result(timeout=15) == "extension_ownership_requires_review"
    current = fresh(case)
    assert current.draft.status == "quoted" and not current.ownership_acknowledged
    assert not provider.posts
    assert (
        current.reservation.hostaway_operations.get(
            operation_type="create_reservation"
        ).attempt_count
        == 0
    )


def test_two_confirmed_creates_have_one_physical_provider_attempt(setup_extension, monkeypatch):
    case = setup_extension
    extension, provider, _ = blocked(case, monkeypatch)
    assert refresh(case).code == "rechecked"
    extension = fresh(case)
    quote_id = extension.draft.quote_id
    assert approve_reprice(extension.pk, reviewed_quote_id=quote_id)

    def ack(extension_id, **kwargs):
        StayExtension.objects.filter(pk=extension_id).update(ownership_acknowledged=True)
        return True

    monkeypatch.setattr(
        "apps.reservations.stay_extension_communications.acknowledge_ownership", ack
    )

    def create():
        close_old_connections()
        try:
            service = HostawayBookingService(
                client=provider, availability_service=case.availability
            )
            return create_manual_booking_in_hostaway(
                draft_id=extension.draft_id, booking_service=service, reviewed_quote_id=quote_id
            ).code
        finally:
            close_old_connections()

    with ThreadPoolExecutor(max_workers=2) as pool:
        results = list(pool.map(lambda _: create(), range(2)))
    assert "created" in results
    assert len(provider.posts) == 1
    assert (
        fresh(case)
        .reservation.hostaway_operations.get(operation_type="create_reservation")
        .attempt_count
        == 1
    )


@pytest.mark.parametrize("change_kind", ["quote", "manager_price"])
def test_late_ack_cannot_accept_quote_or_price_replaced_during_network_callback(
    setup_extension, monkeypatch, change_kind
):
    from apps.reservations.stay_extension_communications import acknowledge_ownership

    case = setup_extension
    extension, provider, _ = blocked(case, monkeypatch, expire=False)

    class Response:
        def __init__(self, body):
            self.body = body

        def raise_for_status(self):
            pass

        def json(self):
            return self.body

    class Receiver:
        def get(self, *_):
            return Response({"contract_version": 1, "build_ready": True, "receive_enabled": True})

        def post(self, _, *, json):
            # A second database session can commit repricing while the remote
            # ownership request is pending; no transaction spans the callback.
            def second_session():
                close_old_connections()
                try:
                    if change_kind == "quote":
                        return refresh(case).code
                    current = fresh(case)
                    assert approve_reprice(
                        current.pk,
                        reviewed_quote_id=current.draft.quote_id,
                        previous_total=current.draft.final_total_price,
                        final_total_price=Decimal("123.45"),
                    )
                    return "price_approved"
                finally:
                    close_old_connections()

            with ThreadPoolExecutor(max_workers=1) as pool:
                assert pool.submit(second_session).result(timeout=15) == (
                    "rechecked" if change_kind == "quote" else "price_approved"
                )
            return Response(
                {
                    "contract_version": 1,
                    "code": "extension_ownership_persisted",
                    "extension_id": json["extension_id"],
                    "revision": json["revision"],
                }
            )

    assert not acknowledge_ownership(extension.pk, transport=Receiver())
    current = fresh(case)
    assert current.draft.status == ("quoted" if change_kind == "quote" else "ready_for_payment")
    assert not current.ownership_acknowledged
    assert not provider.posts
