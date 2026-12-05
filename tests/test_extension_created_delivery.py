"""Pending creation survives later revisions; fake providers, no live sends."""

from datetime import timedelta

import pytest
from django.urls import reverse
from django.utils import timezone

from apps.reservations.models import StayExtensionEvent
from apps.reservations.stay_extension_communications import deliver_events
from apps.reservations.stay_extensions import refresh_chain
from tests import test_extension_created_basis as basis
from tests import test_stay_extensions as original

setup_extension = original.setup_extension
pytestmark = pytest.mark.django_db


class ContextReceiver(original.FakeTransport):
    def __init__(self, case, **kwargs):
        super().__init__(case, **kwargs)
        self.contexts = []

    def post(self, url, *, json):
        response = self.case.client.get(
            reverse("reservations:stay_extension_context", args=[self.case.extension.pk]),
            HTTP_X_LSA_EXTENSION_TOKEN=json["event_token"],
        )
        assert response.status_code == 200
        self.contexts.append(response.json())
        return super().post(url, json=json)


def later_revision(case, transition):
    if transition == "paid":
        original.pay(case)
    else:
        draft = case.extension.draft
        draft.guest_first_name = "Updated"
        draft.save(update_fields=["guest_first_name"])
        refresh_chain(case.extension.chain_id)
    case.extension.refresh_from_db()


@pytest.mark.parametrize("transition", ["paid", "personal"])
def test_first_created_event_keeps_its_identity_and_current_child_context(
    setup_extension, monkeypatch, transition
):
    case = setup_extension
    event, child, _ = basis.setup(case, monkeypatch)
    identity = (event.pk, event.revision, event.created_at)
    later_revision(case, transition)
    assert event.revision < case.extension.chain.revision
    receiver = ContextReceiver(case)
    assert deliver_events(case.extension.pk, transport=receiver)["accepted"] >= 1
    creation = [p for p in receiver.contexts if p["source_event_id"] == str(event.pk)]
    assert len(creation) == 1
    data = creation[0]
    source = data["created_booking_update_basis"]
    assert source["creation_event_id"] == str(event.pk)
    assert source["creation_event_revision"] == str(event.revision)
    assert source["child_reservation_key"] == str(child["id"])
    assert data["revision"] > data["source_event_revision"]
    assert data["booking_verified"] and data["communication_ready"]
    assert data["payment_verified"] is (transition == "paid")
    event.refresh_from_db()
    assert (event.pk, event.revision, event.created_at) == identity
    assert event.state == "accepted" and event.attempts == 1
    assert deliver_events(case.extension.pk, transport=receiver) == {"accepted": 0}
    assert len([p for p in receiver.posts if p["event_id"] == str(event.pk)]) == 1


def test_pending_ack_reuses_same_creation_without_replacing_it(setup_extension, monkeypatch):
    case = setup_extension
    event, _, _ = basis.setup(case, monkeypatch)
    later_revision(case, "paid")
    receiver = ContextReceiver(case)
    receiver.delivery_pending = True
    deliver_events(case.extension.pk, transport=receiver)
    event.refresh_from_db()
    assert event.state == "pending" and event.acknowledged_at is not None
    receiver.delivery_pending = False
    deliver_events(case.extension.pk, transport=receiver)
    event.refresh_from_db()
    assert event.state == "accepted" and event.attempts == 2
    posts = [p for p in receiver.posts if p["event_id"] == str(event.pk)]
    assert len(posts) == 2 and {p["revision"] for p in posts} == {event.revision}
    assert case.extension.events.filter(kind=event.kind).count() == 1


@pytest.mark.parametrize("state", ["accepted", "superseded", "review"])
def test_closed_historical_creation_is_never_reopened(setup_extension, monkeypatch, state):
    case = setup_extension
    event, _, _ = basis.setup(case, monkeypatch)
    event.state, event.attempts = state, 1
    event.save(update_fields=["state", "attempts"])
    later_revision(case, "paid")
    receiver = original.FakeTransport(case)
    deliver_events(case.extension.pk, transport=receiver)
    event.refresh_from_db()
    assert event.state == state and event.attempts == 1
    assert all(p["event_id"] != str(event.pk) for p in receiver.posts)


@pytest.mark.parametrize("mismatch", ["cancelled", "test", "dates", "ownership"])
def test_invalid_current_child_does_not_preserve_stale_creation(
    setup_extension, monkeypatch, mismatch
):
    case = setup_extension
    event, _, _ = basis.setup(case, monkeypatch)
    later_revision(case, "paid")
    reservation = case.extension.reservation
    if mismatch == "cancelled":
        case.extension.state = "cancelled"
        case.extension.save(update_fields=["state"])
    elif mismatch == "test":
        reservation.is_test = True
        reservation.save(update_fields=["is_test"])
    elif mismatch == "dates":
        reservation.check_out += timedelta(days=1)
        reservation.save(update_fields=["check_out"])
    else:
        case.extension.ownership_acknowledged = False
        case.extension.save(update_fields=["ownership_acknowledged"])
    receiver = original.FakeTransport(case)
    deliver_events(case.extension.pk, transport=receiver)
    event.refresh_from_db()
    assert event.state == "superseded" and event.attempts == 0
    assert all(p["event_id"] != str(event.pk) for p in receiver.posts)


@pytest.mark.parametrize("guard", ["lease", "limit"])
def test_creation_keeps_existing_lease_and_attempt_limit(setup_extension, monkeypatch, guard):
    case = setup_extension
    event, _, _ = basis.setup(case, monkeypatch)
    later_revision(case, "paid")
    if guard == "lease":
        event.lease_until = timezone.now() + timedelta(seconds=45)
        event.save(update_fields=["lease_until"])
    else:
        event.attempts = 10
        event.save(update_fields=["attempts"])
    receiver = original.FakeTransport(case)
    deliver_events(case.extension.pk, transport=receiver)
    event.refresh_from_db()
    assert event.state == ("pending" if guard == "lease" else "review")
    assert all(p["event_id"] != str(event.pk) for p in receiver.posts)


def test_later_duplicate_created_kind_is_not_another_creation_exception(
    setup_extension, monkeypatch
):
    case = setup_extension
    event, _, _ = basis.setup(case, monkeypatch)
    later_revision(case, "personal")
    duplicate = StayExtensionEvent.objects.get(
        extension=case.extension, revision=event.revision + 1
    )
    duplicate.kind = event.kind
    duplicate.save(update_fields=["kind"])
    later_revision(case, "paid")
    receiver = original.FakeTransport(case)
    deliver_events(case.extension.pk, transport=receiver)
    duplicate.refresh_from_db()
    assert duplicate.state == "superseded" and duplicate.attempts == 0
    assert all(p["event_id"] != str(duplicate.pk) for p in receiver.posts)


def test_wrong_ack_cannot_accept_preserved_creation(setup_extension, monkeypatch):
    case = setup_extension
    event, _, _ = basis.setup(case, monkeypatch)
    later_revision(case, "paid")
    receiver = ContextReceiver(case, wrong=True)
    deliver_events(case.extension.pk, transport=receiver)
    event.refresh_from_db()
    assert event.state == "pending" and event.acknowledged_at is None
    receiver.wrong = False
    deliver_events(case.extension.pk, transport=receiver)
    event.refresh_from_db()
    assert event.state == "accepted" and event.attempts == 2
