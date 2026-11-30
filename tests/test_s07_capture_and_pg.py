from concurrent.futures import ThreadPoolExecutor
from datetime import timedelta
from threading import Barrier

import pytest
from django.db import IntegrityError, close_old_connections, connection, transaction
from django.utils import timezone

from apps.reservations import morning07_core_v2 as core
from apps.reservations import morning_hostaway as host
from apps.reservations.message_relay_models import WebsiteMessageRelay
from tests import test_morning_hostaway as old
from tests import test_morning_hostaway_first as first
from tests import test_s07_core_v2 as core_tests

isolated, flags = first.isolated, first.flags
marked, linked = core_tests.marked, core_tests.linked
pytestmark = pytest.mark.django_db


def create(settings, enabled):
    settings.MORNING07_N8N_ENABLED = True
    settings.MORNING07_UNIFIED_SOURCE_ENABLED = enabled
    settings.MESSAGE_SOURCE_AUTH_ENABLED = True
    settings.MESSAGE_SOURCE_RELAY_ENABLED = True
    settings.MESSAGE_SOURCE_V2_ENABLED = True
    settings.WEBSITE_GUEST_MESSAGE_TRANSPORT = "ycloud_central"
    settings.HYPERPAY_ENVIRONMENT = "production"
    settings.MESSAGE_SOURCE_CUTOVER_AT = (timezone.now() - timedelta(hours=1)).isoformat()
    stay, remote, _ = first.unpaid()
    host.record_in_hostaway(request=old.request_for(stay), stay_id=stay.pk, client=remote)
    stay.refresh_from_db()
    return stay, remote


@pytest.mark.parametrize("enabled", [False, True])
def test_selection_is_latched_before_new_creation_and_default_closed(
    isolated, flags, settings, enabled
):
    stay, remote = create(settings, enabled)
    assert core.owns(stay) is enabled
    assert (
        host.booking_state(stay).get("communications_source_version") == "unified-morning-2"
    ) is enabled
    assert remote.create_reservation_with_price_details.call_count == 1
    if enabled:
        assert WebsiteMessageRelay.objects.count() == 6  # core4 + original link + checkout.
        assert not WebsiteMessageRelay.objects.filter(recipient_epoch_id__isnull=True).exists()
        first_event = stay.latest_communication_event()
        settings.MORNING07_UNIFIED_SOURCE_ENABLED = False
        stay.guest_name = "Synthetic Later Name"
        stay.save()
        stay.refresh_from_db()
        assert core.owns(stay) and stay.latest_communication_event().pk != first_event.pk
        assert WebsiteMessageRelay.objects.filter(message_type="source_update").count() == 1
        assert (
            not WebsiteMessageRelay.objects.filter(recipient_epoch_id__isnull=True)
            .exclude(message_type="source_update")
            .exists()
        )


def test_existing_confirmed_operation_is_not_adopted_when_selection_turns_on(
    isolated, flags, settings
):
    stay, remote = create(settings, False)
    settings.MORNING07_UNIFIED_SOURCE_ENABLED = True
    host.record_in_hostaway(request=old.request_for(stay), stay_id=stay.pk, client=remote)
    assert not core.owns(stay)
    assert "communications_source_version" not in host.booking_state(stay)
    assert remote.create_reservation_with_price_details.call_count == 1


@pytest.mark.django_db(transaction=True)
def test_postgres_same_resource_epoch_cannot_race_into_two_presentations(marked):
    if connection.vendor != "postgresql":
        pytest.skip("Requires actual isolated PostgreSQL partial unique indexes")
    _, _, rows = marked
    original = rows["house_rules"]
    values = {
        k: getattr(original, k)
        for k in (
            "scenario",
            "financial",
            "event_id",
            "stay_id",
            "revision",
            "message_type",
            "job_sha256",
            "source_occurred_at",
            "not_before",
            "expires_at",
        )
    }
    values["recipient_epoch_id"] = original.recipient_epoch_id
    original.delete()
    barrier = Barrier(2)

    def insert():
        close_old_connections()
        try:
            barrier.wait(timeout=10)
            with transaction.atomic():
                WebsiteMessageRelay.objects.create(**values)
            return "created"
        except IntegrityError:
            return "duplicate"
        finally:
            close_old_connections()

    with ThreadPoolExecutor(max_workers=2) as pool:
        results = list(pool.map(lambda _: insert(), range(2)))
    assert sorted(results) == ["created", "duplicate"]
