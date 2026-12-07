"""Durable Source SQL -> signed HTTPS event, synthetic receiver only."""

import json
from copy import deepcopy
from unittest.mock import patch

import httpx
import pytest
from django.db import transaction

from apps.core import site_business_events as events
from apps.core.assisted_attribution import SESSION_KEY, withdraw
from apps.core.attribution_models import BookingAttribution
from apps.core.models import MarketingEventReceipt
from apps.core.paid_feed_models import PaidPurchaseControl
from tests.test_reservation_payment_links import isolated_settings  # noqa: F401
from tests.test_site_paid_purchase import source_settings, stay  # noqa: F401

pytestmark = [pytest.mark.django_db, pytest.mark.usefixtures("isolated_settings")]

_request = httpx.Client.request


class ReceiverClient(httpx.Client):
    # The shared domain fixture rejects every base Client request. This explicit
    # injectable client can use only an in-memory transport, never real network.
    request = _request

    def __init__(self, *, transport):
        assert isinstance(transport, httpx.MockTransport)
        super().__init__(transport=transport)


def enabled(settings):
    settings.ADS_SITE_FACTS_ENABLED = True
    settings.ADS_SITE_FACTS_URL = events.ENDPOINT
    settings.ADS_BOOKING_REGISTER_ENABLED = False


def op_for(local):
    events.mark_site_events([local.pk])
    return local.hostaway_operations.get(operation_type="business_metadata")


def ack_for(envelope, status="accepted"):
    p = envelope["payload"]
    return {
        "version": 1,
        "status": status,
        "site_alias": p["site_alias"],
        "hostaway_id": p["hostaway_id"],
        "revision": p["revision"],
        "stored_revision": p["revision"],
        "digest": events.digest(p),
    }


def test_closed_is_zero_query_or_http(settings, django_assert_num_queries):
    with django_assert_num_queries(0):
        assert events.deliver_site_event("unknown") == {"status": "disabled"}
        enabled(settings)
        settings.ADS_SITE_FACTS_URL = "https://unexpected.invalid/"
        assert events.deliver_site_event("unknown") == {"status": "not_ready"}


@pytest.mark.parametrize("result", ["timeout_after_commit", "unavailable", "mismatched_ack"])
def test_retries_keep_exact_envelope_revision_observed_time_and_digest(settings, result):
    local, _, _ = stay(offline=True)
    enabled(settings)
    op = op_for(local)
    bodies = []

    def receiver(request):
        assert request.url == events.ENDPOINT and request.method == "POST"
        bodies.append(request.content)
        env = json.loads(request.content)
        if len(bodies) == 1:
            if result == "timeout_after_commit":
                raise httpx.ReadTimeout("synthetic lost ACK")
            if result == "unavailable":
                return httpx.Response(503, json={"error": "unavailable"})
            return httpx.Response(200, json={**ack_for(env), "digest": "f" * 64})
        return httpx.Response(200, json=ack_for(env, "duplicate"))

    with ReceiverClient(transport=httpx.MockTransport(receiver)) as client:
        assert events.deliver_site_event(op.pk, client=client)["status"] == "pending"
        assert events.deliver_site_event(op.pk, client=client)["status"] == "succeeded"
        assert events.deliver_site_event(op.pk, client=client)["status"] == "succeeded"
    assert len(bodies) == 2 and bodies[0] == bodies[1]
    assert json.loads(bodies[0])["payload"]["revision"] == 2  # case001 rev1 is not reset.
    assert not MarketingEventReceipt.objects.exists()


@pytest.mark.parametrize(
    "change", ["revision", "site_alias", "hostaway_id", "version", "extra", "stored_revision"]
)
def test_wrong_ack_is_not_delivery(settings, change):
    local, _, _ = stay()
    enabled(settings)
    op = op_for(local)

    def receiver(request):
        ack = ack_for(json.loads(request.content))
        ack[change] = "wrong" if change in {"site_alias", "hostaway_id", "extra"} else True
        return httpx.Response(200, json=ack)

    with ReceiverClient(transport=httpx.MockTransport(receiver)) as client:
        assert events.deliver_site_event(op.pk, client=client)["status"] == "pending"
    op.refresh_from_db()
    assert op.ads_context["pending_event"] and not op.ads_context.get("acked_hint")


def test_new_refund_or_denial_hint_cannot_overwrite_unknown_inflight_or_be_lost(settings):
    local, _, _ = stay(offline=True)
    enabled(settings)
    op = op_for(local)
    bodies = []

    def receiver(request):
        envelope = json.loads(request.content)
        bodies.append(deepcopy(envelope))
        if len(bodies) == 1:
            local.is_test = True
            local.save(update_fields=["is_test"])
            raise httpx.ReadTimeout("synthetic")
        return httpx.Response(200, json=ack_for(envelope))

    with ReceiverClient(transport=httpx.MockTransport(receiver)) as client:
        assert events.deliver_site_event(op.pk, client=client)["status"] == "pending"
        assert events.deliver_site_event(op.pk, client=client)["status"] == "pending"
        assert events.deliver_site_event(op.pk, client=client)["status"] == "succeeded"
    assert bodies[0] == bodies[1]
    assert bodies[2]["payload"]["revision"] == 3 and bodies[2]["payload"]["is_test"]
    assert bodies[2]["payload"]["order_id"] == bodies[0]["payload"]["order_id"]


def test_domain_rollback_removes_hint_and_no_task_is_published(
    settings, django_capture_on_commit_callbacks
):
    local, _, _ = stay()
    enabled(settings)
    with patch("apps.core.site_business_events._wake") as wake:
        with django_capture_on_commit_callbacks(execute=True):
            with pytest.raises(RuntimeError), transaction.atomic():
                local.is_test = True
                local.save(update_fields=["is_test"])
                raise RuntimeError("synthetic domain rollback")
    assert not wake.called and not local.hostaway_operations.exists()


def test_bulk_withdrawal_creates_durable_event_when_old_ads_collector_is_off(settings):
    from types import SimpleNamespace

    local, _, _ = stay()
    BookingAttribution.objects.create(
        quote=local.booking_intent.quote,
        journey_hash="e" * 64,
        linkage="none",
        closure_method="website",
    )
    enabled(settings)
    request = SimpleNamespace(session={SESSION_KEY: {"journey_hash": "e" * 64}})
    withdraw(request)
    op = local.hostaway_operations.get(operation_type="business_metadata")
    assert op.ads_context["hint_generation"] >= 1
    assert BookingAttribution.objects.get(quote=local.booking_intent.quote).revoked_at
    assert not PaidPurchaseControl.objects.exists()


def test_lost_broker_publish_keeps_operation_and_next_broker_activity_can_recover(
    settings, django_capture_on_commit_callbacks
):
    from apps.core import booking_register_signals as signals

    local, _, _ = stay()
    enabled(settings)
    with patch("apps.core.site_business_events._wake", return_value=False):
        with django_capture_on_commit_callbacks(execute=True):
            local.is_test = True
            local.save(update_fields=["is_test"])
    assert local.hostaway_operations.get(operation_type="business_metadata").status == "prepared"
    signals._last_recovery_kick = 0
    with patch("apps.core.site_business_events._wake") as wake:
        signals.recover_on_broker_activity(sender="existing.ordinary.task")
        signals.recover_on_broker_activity(
            sender="apps.reservations.tasks.recover_site_business_facts"
        )
    wake.assert_called_once_with()


def test_superseded_ack_is_held_instead_of_discarding_current_correction(settings):
    local, _, _ = stay()
    enabled(settings)
    op = op_for(local)

    def receiver(request):
        ack = ack_for(json.loads(request.content), "superseded")
        ack["stored_revision"] += 1
        return httpx.Response(200, json=ack)

    with ReceiverClient(transport=httpx.MockTransport(receiver)) as client:
        assert events.deliver_site_event(op.pk, client=client)["status"] == "blocked"
    op.refresh_from_db()
    assert op.ads_context["pending_event"] and not op.ads_context.get("acked_hint")


def test_no_hostaway_mutation_remains_in_source_event_sender():
    import inspect

    from apps.core import hostaway_business_metadata

    assert "_put_json" not in inspect.getsource(events)
    assert "_put_json" not in inspect.getsource(hostaway_business_metadata)


def test_stranded_publish_recovers_without_subsequent_business_change(
    settings, django_capture_on_commit_callbacks
):
    from apps.core import booking_register_signals as signals

    local, _, _ = stay(offline=True)
    enabled(settings)
    with patch("apps.core.site_business_events._wake", return_value=False):
        with django_capture_on_commit_callbacks(execute=True):
            local.is_test = False
            local.save(update_fields=["is_test"])
    local.refresh_from_db()
    saved_at = local.updated_at
    op = local.hostaway_operations.get(operation_type="business_metadata")
    deliveries = []

    def receiver(request):
        return httpx.Response(200, json=ack_for(json.loads(request.content)))

    with ReceiverClient(transport=httpx.MockTransport(receiver)) as client:

        def wake(identity=None):
            if identity:
                deliveries.append(events.deliver_site_event(identity, client=client))
            else:
                events.recover_site_events()
            return True

        signals._last_recovery_kick = 0
        with patch("apps.core.site_business_events._wake", side_effect=wake):
            signals.recover_on_broker_activity(sender="existing.nonfinancial.task")
    assert deliveries == [{"status": "succeeded", "code": ""}]
    op.refresh_from_db()
    local.refresh_from_db()
    assert op.ads_context["acked_hint"] == op.ads_context["hint_generation"]
    assert local.updated_at == saved_at
    assert not MarketingEventReceipt.objects.exists()


def test_transient_database_failure_keeps_retrying_existing_task_without_a_new_schedule():
    from apps.reservations.tasks import publish_site_business_facts

    assert publish_site_business_facts.max_retries is None
    assert publish_site_business_facts.acks_late
    assert publish_site_business_facts.reject_on_worker_lost


def test_recovery_does_not_claim_cursor_progress_when_its_publication_fails(settings):
    local, _, _ = stay(offline=True)
    enabled(settings)
    op = op_for(local)
    with patch.object(events, "_wake", return_value=False):
        with pytest.raises(ConnectionError, match="recovery_publication_pending"):
            events.recover_site_events()
    op.refresh_from_db()
    assert op.status == "prepared" and op.attempt_count == 0
    assert not op.ads_context.get("acked_hint")


@pytest.mark.parametrize("lost_response", [False, True])
def test_real_create_completion_wakes_bound_event_after_preha_ack_without_later_save(
    settings, lost_response
):
    from unittest.mock import Mock

    from apps.integrations.hostaway.exceptions import HostawayTimeoutError
    from apps.reservations.services.hostaway_booking import (
        HostawayBookingService,
        prepare_local_reservation,
    )
    from tests.test_hostaway_booking_phase5 import (
        AvailabilityStub,
        complete_availability,
        create_result,
        make_intent,
        successful_payment,
    )

    enabled(settings)
    settings.ADS_HOSTAWAY_IDENTITY_ENABLED = True
    settings.HOSTAWAY_LIVE_BOOKING_ENABLED = True
    settings.HOSTAWAY_DIRECT_CHANNEL_ID = 2000
    with patch.object(events, "_wake"):
        intent = make_intent(listing_map_id=315814)
        local = prepare_local_reservation(intent)
        payment = successful_payment(intent)
        payment.provider = "hyperpay"
        payment.provider_payment_id = "synthetic-completed-create"
        from django.utils import timezone

        payment.verified_at = timezone.now()
        payment.save()
    op = local.hostaway_operations.get(operation_type="business_metadata")
    received = []

    def receiver(request):
        env = json.loads(request.content)
        received.append(env)
        return httpx.Response(200, json=ack_for(env))

    provider = Mock()
    provider.create_reservation_with_price_details.side_effect = (
        HostawayTimeoutError("synthetic lost CREATE response")
        if lost_response
        else [create_result(local)]
    )
    service = HostawayBookingService(
        client=provider,
        availability_service=AvailabilityStub(complete_availability(intent)),
    )
    with ReceiverClient(transport=httpx.MockTransport(receiver)) as client:
        assert events.deliver_site_event(op.pk, client=client)["status"] == "succeeded"
        assert received[0]["payload"]["hostaway_id"] is None
        before = received[0]["payload"]
        with patch.object(events, "_wake"):
            outcome = service.create_hostaway_reservation(local)
        # No Reservation/Payment save or fabricated operation transition follows.
        op.refresh_from_db()
        if lost_response:
            assert outcome.code == "hostaway_create_uncertain"
            assert op.ads_context["acked_hint"] == op.ads_context["hint_generation"]
            assert events.deliver_site_event(op.pk, client=client)["status"] == "succeeded"
            assert len(received) == 1  # Unknown CREATE was never adopted/replayed.
        else:
            assert outcome.code == "confirmed"
            assert op.ads_context["hint_generation"] > op.ads_context["acked_hint"]
            assert events.deliver_site_event(op.pk, client=client)["status"] == "succeeded"
            bound = received[1]["payload"]
            assert bound["hostaway_id"] == str(outcome.reservation.hostaway_reservation_id)
            assert bound["revision"] > before["revision"]
            assert bound["site_alias"] == before["site_alias"]
            assert bound["order_id"] == before["order_id"]
            assert bound["financial"]["state"] == "verified"
        assert provider.create_reservation_with_price_details.call_count == 1
    assert not MarketingEventReceipt.objects.exists()
