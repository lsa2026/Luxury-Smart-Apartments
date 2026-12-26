from datetime import UTC, datetime, timedelta
from unittest.mock import Mock, patch

import httpx
import pytest
from django.utils import timezone

from apps.notifications import direct_message_status as status
from apps.notifications import direct_message_worker as worker
from apps.notifications.direct_message_ownership import mark_new_relay
from apps.reservations import message_source_relay, tasks
from apps.reservations.message_relay_models import WebsiteMessageRelay
from tests.test_direct_message_ownership import relay
from tests.test_direct_message_result import snapshot

pytestmark = pytest.mark.django_db


@pytest.fixture
def bounded(settings, monkeypatch):
    settings.N8N_WEBSITE_MESSAGE_KEY = "a" * 64
    settings.N8N_WEBSITE_MESSAGES_ENABLED = True
    settings.DIRECT_MESSAGE_BOUNDED_RELAY_ENABLED = True
    now = datetime(2026, 12, 26, 12, 0, tzinfo=UTC)
    clock = Mock(return_value=now)
    monkeypatch.setattr(timezone, "now", clock)
    return clock


def queued(source, kind, *, due_ago=0, expired=False, financial=False):
    now = timezone.now()
    row = relay()
    row.scenario = {"payment_request": "01", "extension_checkout": "02", "morning07": "07"}[source]
    row.financial = financial
    row.message_type = kind
    row.not_before = now - timedelta(minutes=due_ago)
    row.expires_at = now + timedelta(seconds=-1 if expired else 3600)
    row.save(update_fields=["scenario", "financial", "message_type", "not_before", "expires_at"])
    assert mark_new_relay(row, source, created=True)
    return row


def result(source, business_id, operation, **kwargs):
    assert operation == "submit"
    return snapshot(business_id=str(business_id))


def test_four_expired_reminders_then_one_payment_in_same_cycle(bounded, caplog):
    reminders = [
        queued("extension_checkout", "reminder_checkout", due_ago=10, expired=True)
        for _ in range(4)
    ]
    receipt = queued("morning07", "payment_success", financial=True)
    other = queued("morning07", "payment_link", financial=True)
    # A fixed age difference avoids relying on UUID tie ordering in this test.
    WebsiteMessageRelay.objects.filter(pk=receipt.pk).update(
        not_before=timezone.now() - timedelta(minutes=1)
    )
    with (
        caplog.at_level("INFO", logger=worker.logger.name),
        patch.object(worker, "current", return_value={"state": "ready"}) as current,
        patch.object(worker.carrier, "call", side_effect=result) as carrier,
    ):
        assert worker.forward_due(limit=20) == 1
    current.assert_called_once_with("morning07", str(receipt.pk))
    carrier.assert_called_once_with("morning07", receipt.pk, "submit", client=None)
    assert (
        WebsiteMessageRelay.objects.filter(
            pk__in=[row.pk for row in reminders], state="stale", reason="source_changed_or_expired"
        ).count()
        == 4
    )
    other.refresh_from_db()
    assert other.state == "pending"
    assert "'expired': 4" in caplog.text
    assert all(str(row.pk) not in caplog.text for row in [*reminders, receipt, other])


def test_transient_source_wait_survives_reentry_and_does_not_delay_next_candidate(bounded):
    bad = queued("extension_checkout", "reminder_checkout", due_ago=2)
    good = queued("morning07", "status_new", due_ago=1)

    def current(source, business_id):
        if business_id == str(bad.pk):
            raise ValueError("synthetic source exception")
        return {"state": "ready"}

    with (
        patch.object(worker, "current", side_effect=current) as inspect,
        patch.object(worker.carrier, "call", side_effect=result) as carrier,
    ):
        assert worker.forward_due() == 1
        assert worker.forward_due() == 0
        for delay in (2, 4, 8, 8):
            bad.refresh_from_db()
            assert bad.not_before < timezone.now()
            bounded.return_value = bad.next_forward_at
            assert worker.forward_due() == 0
            bad.refresh_from_db()
            assert bad.next_forward_at == timezone.now() + timedelta(minutes=delay)
    assert inspect.call_count == 6
    carrier.assert_called_once_with("morning07", good.pk, "submit", client=None)
    assert bad.state == "pending"
    assert bad.forward_deferrals == 4


@pytest.mark.parametrize("ordinary", [False, True])
def test_reserved_cycle_and_payment_priority(bounded, ordinary):
    if ordinary:
        bounded.return_value += timedelta(minutes=3)
    routine = queued("morning07", "checkin_guide", due_ago=15)
    urgent = queued("morning07", "payment_success", due_ago=1, financial=True)
    with (
        patch.object(worker, "current", return_value={"state": "ready"}),
        patch.object(worker.carrier, "call", side_effect=result) as carrier,
    ):
        assert worker.forward_due() == 1
    carrier.assert_called_once_with(
        "morning07", (routine if ordinary else urgent).pk, "submit", client=None
    )


def test_projection_proof_allows_backoff_only_before_authorization(bounded):
    row = queued("morning07", "payment_success", financial=True)
    evidence = {
        "contract_version": worker.carrier.SOURCE_WAIT,
        "source": "morning07",
        "business_id": str(row.pk),
        "reason": "source_projection_pending",
        "claim_attempted": False,
        "provider_post_attempted": False,
    }
    response = Mock(
        side_effect=[
            httpx.Response(409, json=evidence),
            httpx.Response(202, json=snapshot(business_id=str(row.pk))),
        ]
    )
    with (
        httpx.Client(transport=httpx.MockTransport(response)) as client,
        patch.object(worker, "current", return_value={"state": "ready"}),
    ):
        assert worker.forward_due(relay_id=row.pk, client=client) == 1
        row.refresh_from_db()
        assert row.state == "pending"
        assert row.direct_transport["source_wait"] == evidence
        assert status.TOKEN not in row.direct_transport and row.next_status_check_at is None
        assert worker.forward_due(relay_id=row.pk, client=client) == 0
        bounded.return_value = row.next_forward_at
        assert worker.forward_due(relay_id=row.pk, client=client) == 1
    row.refresh_from_db()
    assert row.state == "accepted" and row.direct_transport["result"]["total_attempts"] == 1
    assert "source_wait" not in row.direct_transport
    assert response.call_count == 2


@pytest.mark.parametrize("evidence", ["expiry_during_check", "budget_before", "budget_after_arm"])
def test_deadline_or_expiry_does_not_start_network(bounded, evidence):
    row = queued("morning07", "house_rules")
    real_arm = worker.arm

    def current(*args):
        if evidence == "expiry_during_check":
            bounded.return_value = row.expires_at
        return {"state": "ready"}

    elapsed = 0

    def arm(item):
        nonlocal elapsed
        real_arm(item)
        if evidence == "budget_after_arm":
            elapsed = 20

    with (
        patch.object(worker, "monotonic", side_effect=lambda: elapsed),
        patch.object(worker, "current", side_effect=current),
        patch.object(worker, "arm", side_effect=arm) as mark,
        patch.object(worker.carrier, "call") as carrier,
    ):
        assert worker.forward_due(deadline=25 if evidence == "budget_before" else 50) == 0
    carrier.assert_not_called()
    row.refresh_from_db()
    assert row.state == ("stale" if evidence == "expiry_during_check" else "pending")
    assert row.next_status_check_at is None
    assert mark.call_count == (1 if evidence == "budget_after_arm" else 0)


def test_touched_or_unknown_rows_do_not_enter_expiry_cleanup(bounded):
    cases = [
        queued("extension_checkout", "reminder_checkout", expired=True),
        queued("morning07", "payment_success", expired=True, financial=True),
    ]
    WebsiteMessageRelay.objects.filter(pk=cases[0].pk).update(state="uncertain")
    WebsiteMessageRelay.objects.filter(pk=cases[1].pk).update(
        next_status_check_at=timezone.now() + timedelta(minutes=1)
    )
    with (
        patch.object(worker, "current") as inspect,
        patch.object(worker.carrier, "call") as carrier,
    ):
        assert worker.forward_due() == 0
    inspect.assert_not_called()
    carrier.assert_not_called()
    states = WebsiteMessageRelay.objects.filter(pk__in=[row.pk for row in cases]).values_list(
        "state", flat=True
    )
    assert set(states) == {"pending", "uncertain"}


@pytest.mark.parametrize(
    ("source", "kind", "financial"),
    [
        ("payment_request", "payment_link", True),
        ("payment_request", "payment_success", True),
        ("extension_checkout", "reminder_checkout", False),
        ("morning07", "payment_link", True),
        ("morning07", "payment_success", True),
        ("morning07", "status_new", False),
        ("morning07", "house_rules", False),
        ("morning07", "checkin_guide", False),
        ("morning07", "reminder_checkout", False),
        ("morning07", "review_followup_1", False),
        ("morning07", "loyalty_invitation", False),
    ],
)
def test_existing_message_types_use_the_same_dispatch_fence(bounded, source, kind, financial):
    row = queued(source, kind, financial=financial)
    with (
        patch.object(worker, "_local_snapshot", return_value={"state": "ready"}),
        patch.object(worker, "_consume_invitation", return_value=True),
        patch.object(worker.carrier, "call", side_effect=result) as carrier,
    ):
        assert worker.forward_due() == 1
        assert worker.forward_due() == 0
    row.refresh_from_db()
    assert row.state == "accepted"
    carrier.assert_called_once_with(source, row.pk, "submit", client=None)


def test_periodic_deadline_includes_work_before_direct_forwarding(bounded):
    with (
        patch.object(tasks, "monotonic", return_value=100),
        patch("apps.reservations.telegram_stay_transport.recover_due"),
        patch.object(tasks.recover_telegram_website_handoffs, "delay"),
        patch.object(message_source_relay, "forward_due", return_value={"accepted": 0}) as relay,
    ):
        assert tasks.forward_due_message_sources.run() == {"accepted": 0}
    relay.assert_called_once_with(deadline=150)


def test_projection_and_old_routes_keep_their_ownership(bounded):
    projection = queued("morning07", "source_update")
    old = relay()
    with (
        patch.object(worker, "current") as inspect,
        patch.object(worker.carrier, "call") as carrier,
    ):
        assert worker.forward_due() == 0
    inspect.assert_not_called()
    carrier.assert_not_called()
    for row in (projection, old):
        row.refresh_from_db()
        assert row.state == "pending"


@pytest.mark.parametrize(
    ("direct_first", "expected"), [(False, ["projection", "direct"]), (True, ["direct"])]
)
def test_projection_and_dispatch_alternate_first_access_to_the_shared_budget(
    bounded, direct_first, expected
):
    if direct_first:
        bounded.return_value += timedelta(minutes=1)
    elapsed = 0
    calls = []

    def projection(**kwargs):
        calls.append("projection")
        return 1

    def direct(**kwargs):
        nonlocal elapsed
        assert kwargs["deadline"] == 50
        calls.append("direct")
        elapsed = 7  # The existing projection timeout no longer fits.
        return 1

    with (
        patch.object(message_source_relay, "monotonic", side_effect=lambda: elapsed),
        patch(
            "apps.reservations.morning07_source_update.forward_direct_due", side_effect=projection
        ),
        patch.object(worker, "forward_due", side_effect=direct),
        patch("apps.notifications.direct_message_auth.legacy_retired", return_value=True),
    ):
        result = message_source_relay.forward_due(deadline=50)

    assert calls == expected
    assert result["direct_processed"] == 1
    assert ("direct_projections" in result) is not direct_first


def test_candidate_count_stays_bounded_when_both_sets_are_full(bounded):
    for _ in range(12):
        queued("extension_checkout", "reminder_checkout", due_ago=10, expired=True)
        queued("morning07", "house_rules", due_ago=1)
    with (
        patch.object(worker, "current", return_value={"state": "blocked"}) as inspect,
        patch.object(worker.carrier, "call") as carrier,
    ):
        assert worker.forward_due(limit=20) == 0
    assert inspect.call_count == worker.EXAMINE_LIMIT - worker.EXPIRY_LIMIT
    assert WebsiteMessageRelay.objects.filter(state="stale").count() == worker.EXPIRY_LIMIT
    carrier.assert_not_called()
