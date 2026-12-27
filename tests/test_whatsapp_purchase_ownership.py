import hashlib
import json
from datetime import timedelta
from unittest.mock import MagicMock, Mock

import httpx
import psycopg
import pytest
from django.utils import timezone

from apps.core import assisted_attribution
from apps.core import site_business_events as events
from apps.core import whatsapp_purchase_writer as writer
from apps.core.models import MarketingEventReceipt
from apps.core.paid_feed_models import PaidPurchaseIdentity
from apps.payments.payment_links import issue_request
from apps.payments.purchase_receipts import receipt_for
from apps.reservations.manual_bookings import _manual_intent_idempotency_key
from tests.test_assisted_attribution import visitor
from tests.test_payment_link_revisions import collect
from tests.test_reservation_payment_links import isolated_settings, manual_stay  # noqa: F401
from tests.test_site_business_events import ReceiverClient, ack_for, enabled, op_for
from tests.test_site_paid_purchase import owner, source_settings  # noqa: F401
from tests.test_whatsapp_ad_click import choice, enable  # noqa: F401

pytestmark = [pytest.mark.django_db, pytest.mark.usefixtures("isolated_settings")]
SYNTHETIC_CLICK = "Route2Ownership-Synthetic-20261227"


@pytest.fixture
def route_settings(settings, monkeypatch):
    settings.ADS_WHATSAPP_PURCHASE_EXPORT_FROM = (timezone.now() - timedelta(minutes=2)).isoformat()
    settings.ADS_WHATSAPP_PURCHASE_WRITER_PASSWORD = "local-test-only"
    monkeypatch.setattr(events, "_wake", Mock(return_value=True))


def unpaid_admin(settings):
    visitor_request = choice(visitor())
    assisted_attribution.capture(visitor_request, {"gclid": SYNTHETIC_CLICK})
    ref = assisted_attribution.handoff(visitor_request)
    local = manual_stay()
    local.is_test = False
    local.hostaway_listing_map_id = 315814
    local.save(update_fields=["is_test", "hostaway_listing_map_id"])
    intent = local.booking_intent
    draft = intent.quote.manual_booking_draft
    draft.created_by = owner()
    draft.save(update_fields=["created_by"])
    intent.idempotency_key = _manual_intent_idempotency_key(draft)
    intent.save(update_fields=["idempotency_key"])
    assisted_attribution.bind_admin(intent.quote, code=ref)
    enabled(settings)
    return local, visitor_request, op_for(local)


def test_lost_claim_ack_never_blocks_payment_or_exposes_the_old_paid_route(
    settings, route_settings, monkeypatch
):
    local, session, op = unpaid_admin(settings)
    remote_unpaid, remote_claims, approved_projections = [], [], []

    def receiver(request):
        envelope = json.loads(request.content)
        remote_unpaid.append(envelope["payload"]["financial"]["state"])
        return httpx.Response(200, json=ack_for(envelope))

    def send(kind, payload):
        if kind == "claim":
            remote_claims.append(dict(payload))
            return "unavailable" if len(remote_claims) == 1 else "replay"
        approved_projections.append(payload)
        return "accepted"

    monkeypatch.setattr(writer, "send", send)
    with ReceiverClient(transport=httpx.MockTransport(receiver)) as client:
        assert events.deliver_site_event(op.pk, client=client)["status"] == "pending"
        assert remote_unpaid == ["unknown"]
        assert not PaidPurchaseIdentity.objects.exists()

        link = issue_request(local.pk)
        assert link.status == "open"
        link.status = "paid"
        link.save(update_fields=["status"])
        attempt = collect(local, str(link.amount_sar), request=link)
        assert receipt_for(attempt) is None

        first_claim = events.deliver_site_event(op.pk, client=client)
        assert first_claim["code"] == "whatsapp_purchase_unavailable"
        assert remote_unpaid == ["unknown"]
        assert not PaidPurchaseIdentity.objects.exists()
        assert receipt_for(attempt) is None

        assert events.deliver_site_event(op.pk, client=client)["status"] == "pending"
        assert len(remote_claims) == 2 and remote_claims[0] == remote_claims[1]
        identity = PaidPurchaseIdentity.objects.get()
        assert identity.order_id == remote_claims[0]["order_id"] and identity.owner == "feed"

        assert events.deliver_site_event(op.pk, client=client)["status"] == "pending"
        assert remote_unpaid == ["unknown", "verified"]
        assert events.deliver_site_event(op.pk, client=client)["status"] == "succeeded"
        assert len(approved_projections) == 1
        projection = approved_projections[0]
        assert projection["click_id"] == SYNTHETIC_CLICK
        assert projection["paid_at"] == attempt.verified_at.isoformat()
        assert projection["order_id"] == identity.order_id
        assert receipt_for(attempt) is None
        assert not MarketingEventReceipt.objects.exists()
        op.refresh_from_db()
        assert SYNTHETIC_CLICK not in json.dumps(op.ads_context)
        assert events.deliver_site_event(op.pk, client=client)["status"] == "succeeded"
        assert len(approved_projections) == 1

        assisted_attribution.withdraw(session)
        assert events.deliver_site_event(op.pk, client=client)["status"] == "pending"
        assert events.deliver_site_event(op.pk, client=client)["status"] == "succeeded"
        assert approved_projections[-1]["state"] == "blocked"
        assert "click_id" not in approved_projections[-1]
        assert receipt_for(attempt) is None


def test_explicit_prior_exposure_preserves_original_owner(settings, route_settings, monkeypatch):
    local, _, op = unpaid_admin(settings)

    def receiver(request):
        return httpx.Response(200, json=ack_for(json.loads(request.content)))

    send = Mock(return_value="already_exposed")
    monkeypatch.setattr(writer, "send", send)
    with ReceiverClient(transport=httpx.MockTransport(receiver)) as client:
        assert events.deliver_site_event(op.pk, client=client)["status"] == "pending"
        assert events.deliver_site_event(op.pk, client=client)["status"] == "succeeded"
        link = issue_request(local.pk)
        link.status = "paid"
        link.save(update_fields=["status"])
        attempt = collect(local, str(link.amount_sar), request=link)
        assert events.deliver_site_event(op.pk, client=client)["status"] == "succeeded"

    assert receipt_for(attempt).status == "prepared"
    assert send.call_count == 1
    assert not PaidPurchaseIdentity.objects.exists()


def test_dedicated_writer_does_not_ack_an_ambiguous_commit(settings, route_settings):
    scope = {
        "site_alias": "a" * 64,
        "hostaway_alias": "b" * 64,
        "order_id": "c" * 40,
    }
    connection = MagicMock()
    active = connection.__enter__.return_value
    ordered = (scope["site_alias"], scope["hostaway_alias"], scope["order_id"])
    expected = hashlib.sha256("\n".join((writer.CLAIM_DOMAIN, *ordered)).encode()).hexdigest()
    ack = {"v": 1, "op": "claim", "state": "accepted", "request_digest": expected}
    active.execute.return_value.fetchone.return_value = (ack,)
    connection.__exit__.side_effect = psycopg.OperationalError("synthetic commit timeout")
    connect = Mock(return_value=connection)
    assert writer.send("claim", scope, connector=connect) == "unavailable"
    assert connect.call_args.kwargs["sslmode"] == "verify-full"
    assert connect.call_args.kwargs["user"] == writer.USER
    active.execute.assert_called_once_with(writer.CLAIM_SQL, ordered)
    connection.__exit__.side_effect = None
    assert writer.send("claim", scope, connector=connect) == "accepted"
    ack["request_digest"] = "0" * 64
    assert writer.send("claim", scope, connector=connect) == "unavailable"
