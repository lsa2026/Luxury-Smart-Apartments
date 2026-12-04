from datetime import timedelta
from uuid import uuid4

import pytest
from django.contrib.auth import get_user_model
from django.utils import timezone

from apps.notifications import direct_message_ownership as ownership
from apps.notifications.models import ManualGuestMessage
from apps.reservations.message_receipt_models import WebsiteMessageExpectation
from apps.reservations.message_relay_models import WebsiteMessageRelay

pytestmark = pytest.mark.django_db


@pytest.fixture
def enabled(settings):
    settings.N8N_WEBSITE_MESSAGE_KEY = "a" * 64
    settings.N8N_WEBSITE_MESSAGES_ENABLED = True


def relay():
    now = timezone.now()
    return WebsiteMessageRelay.objects.create(
        scenario="01",
        financial=True,
        event_id=uuid4(),
        stay_id=uuid4(),
        revision="1",
        message_type="payment_link",
        job_sha256=uuid4().hex * 2,
        source_occurred_at=now,
        not_before=now,
        expires_at=now + timedelta(hours=1),
    )


def test_closed_and_existing_rows_do_not_gain_owner(enabled, settings):
    row = relay()
    assert ownership.mark_new_relay(row, "payment_request", created=False) is False
    settings.N8N_WEBSITE_MESSAGES_ENABLED = False
    assert ownership.mark_new_relay(row, "payment_request", created=True) is False
    row.refresh_from_db()
    assert row.direct_transport == {}


def test_new_ownership_is_durable_and_pause_does_not_fallback(enabled, settings):
    row = relay()
    assert ownership.mark_new_relay(row, "payment_request", created=True) is True
    row.refresh_from_db()
    assert ownership.owns(row, "payment_request")
    assert ownership.authorize(row, "payment_request")
    original = dict(row.direct_transport)
    assert ownership.mark_new_relay(row, "payment_request", created=True) is True
    assert row.direct_transport == original
    settings.N8N_WEBSITE_MESSAGES_ENABLED = False
    assert ownership.owns(row, "payment_request")
    assert not ownership.authorize(row, "payment_request")


def test_new_rows_during_applied_cutover_pause_do_not_return_to_old_owner(settings):
    settings.N8N_WEBSITE_MESSAGES_ENABLED = False
    settings.N8N_WEBSITE_MESSAGE_KEY = ""
    settings.N8N_WEBSITE_MESSAGES_CUTOVER_AT = "2020-01-01T00:00:00Z"
    row = relay()
    assert ownership.mark_new_relay(row, "payment_request", created=True) is True
    assert ownership.owns(row) and not ownership.authorize(row, "payment_request")
    old = relay()
    assert ownership.mark_new_relay(old, "payment_request", created=False) is False
    old.refresh_from_db()
    assert old.direct_transport == {}


@pytest.mark.parametrize("state", ["forwarding", "uncertain", "accepted", "satisfied"])
def test_prior_transport_states_not_adopted(enabled, state):
    row = relay()
    row.state = state
    row.save(update_fields=["state"])
    with pytest.raises(ValueError, match="not_adopted"):
        ownership.mark_new_relay(row, "payment_request", created=True)
    row.refresh_from_db()
    assert row.direct_transport == {}


def test_even_pristine_prepared0_stays_old_owner(enabled):
    row = relay()
    WebsiteMessageExpectation.objects.create(
        request_id="synthetic-old",
        relay=row,
        prepare_ref="a" * 64,
        identity={},
        render_policy_ref="synthetic-retained",
        prepared_at_epoch=int(timezone.now().timestamp()),
    )
    with pytest.raises(ValueError, match="not_adopted"):
        ownership.mark_new_relay(row, "payment_request", created=True)
    assert WebsiteMessageExpectation.objects.get(relay=row).attempts_claimed == 0


def test_manual_owner_is_outside_business_snapshot_and_destination(enabled):
    user = get_user_model().objects.create_user(username="synthetic-manager")
    row = ManualGuestMessage.objects.create(
        requested_by=user,
        hostaway_reservation_id=12345678,
        purpose="house_rules",
        language="ar",
        source_snapshot={"recipient_e164": "+12025550123"},
        source_fingerprint="f" * 64,
        authority={"grant_version": 1},
    )
    snapshot = dict(row.source_snapshot)
    assert ownership.mark_new_manual(row, created=True) is True
    row.refresh_from_db()
    assert row.source_snapshot == snapshot and row.source_fingerprint == "f" * 64
    assert ownership.owns(row, "guest_manual")
    with pytest.raises(ValueError, match="not_adopted"):
        ownership.mark_new_manual(row, created=True)
