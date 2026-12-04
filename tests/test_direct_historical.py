import copy
import json
from types import SimpleNamespace
from unittest.mock import patch

import pytest
from django.core.exceptions import ValidationError
from django.test import Client
from django.utils import timezone

from apps.notifications import direct_message_historical as history
from apps.notifications import direct_message_ownership as ownership
from apps.notifications import manual_guest_source as manual_source
from apps.notifications import manual_guest_transport as manual_transport
from apps.reservations.message_receipt_models import WebsiteMessageExpectation
from tests import test_manual_guest_messages as manual_tests
from tests import test_payment_request_source as payment_tests
from tests.test_direct_message_result import observed, physical, snapshot
from tests.test_reservation_payment_links import isolated_settings  # noqa: F401

pytestmark = pytest.mark.django_db
fresh = payment_tests.fresh
manual_settings = manual_tests.manual_settings
owner = manual_tests.owner
booking = manual_tests.booking
provider = manual_tests.provider
KEY = "a" * 64
SOURCE = "/integrations/payments/requests/source-authorization/"
RECORD = "/integrations/website-messages/receipt/"


@pytest.fixture
def bound(fresh, settings):
    settings.N8N_WEBSITE_MESSAGES_ENABLED = False
    settings.N8N_WEBSITE_MESSAGE_KEY = KEY
    settings.N8N_WEBSITE_MESSAGES_CUTOVER_AT = ""
    row = payment_tests.journal(fresh[1])
    prior = WebsiteMessageExpectation.objects.create(
        relay=row,
        request_id="n8n20-" + "e" * 64,
        prepare_ref="b" * 64,
        identity={
            "request_id": "n8n20-" + "e" * 64,
            "job_sha256": row.job_sha256,
            "scenario": "01",
            "binding_ref": "c" * 64,
            "content_digest": "a" * 64,
        },
        source_binding={"retained_original": "unchanged"},
        prepared_at_epoch=int(timezone.now().timestamp()) - 60,
        render_policy_ref="synthetic-policy",
    )
    settings.N8N_WEBSITE_MESSAGES_CUTOVER_AT = "2020-01-01T00:00:00Z"
    return row, prior


def post(url, value, key=KEY):
    return Client().post(
        url,
        data=json.dumps(value),
        content_type="application/json",
        secure=True,
        HTTP_AUTHORIZATION="Bearer " + key,
    )


def packet(identity, *, source="payment_request", status="sent", epoch=1796342400):
    result = observed(snapshot(request_id=identity["request_id"], business_id=None), status, epoch)
    return {
        "contract_version": history.RESULT,
        "source": source,
        "identity": identity,
        "result": result,
    }


def test_actual_historical_identity_is_local_readonly_and_available_while_paused(bound):
    row, prior = bound
    value = post(
        SOURCE,
        {
            "contract_version": "site01-direct-source-1",
            "source": "payment_request",
            "business_id": str(row.pk),
            "read_mode": "historical_identity",
        },
    )
    assert value.status_code == 200, value.content
    assert value.json() == history.identity("payment_request", str(row.pk))
    assert len(value.json()["identity"]) == 7
    row.refresh_from_db()
    prior.refresh_from_db()
    assert row.direct_transport == {} and prior.attempts_claimed == 0
    assert prior.source_binding == {"retained_original": "unchanged"}


def test_old_uncorrelated_unknown_and_direct_owner_are_not_adopted(bound, settings):
    row, prior = bound
    with pytest.raises(ValueError):
        history.identity("morning07", row.pk)
    WebsiteMessageExpectation.objects.filter(pk=prior.pk).delete()
    body = {
        "contract_version": "site01-direct-source-1",
        "source": "payment_request",
        "business_id": str(row.pk),
        "read_mode": "historical_identity",
    }
    assert post(SOURCE, body).status_code == 404
    settings.N8N_WEBSITE_MESSAGES_ENABLED = True
    from apps.reservations.message_relay_models import WebsiteMessageRelay

    WebsiteMessageRelay.objects.filter(pk=row.pk).update(
        direct_transport=ownership.initial(row.pk, "payment_request")
    )
    assert post(SOURCE, body).status_code == 404


def test_historical_callback_appends_read_without_owner_wake_or_financial_change(bound):
    row, prior = bound
    value = packet(history.website_identity(prior))
    with patch("apps.payments.payment_request_source.project_receipt", side_effect=AssertionError):
        assert post(RECORD, value).status_code == 200
        later = copy.deepcopy(value)
        later["result"] = observed(later["result"], "read", 1796342405, "d")
        assert post(RECORD, later).status_code == 200
        assert post(RECORD, value).status_code == 200
    prior.refresh_from_db()
    row.refresh_from_db()
    assert prior.state == "read" and prior.attempts_claimed == 1
    assert len(prior.source_binding[history.STORE]["history"][0]["observations"]) == 2
    assert prior.source_binding["retained_original"] == "unchanged"
    assert row.direct_transport == {} and row.request_id == "" and row.state == "pending"
    request = row.payment_request_delivery.request
    request.refresh_from_db()
    assert request.status == "open"


@pytest.mark.parametrize("change", ["binding_ref", "prepare_ref", "content_sha256", "job_sha256"])
def test_historical_callback_rejects_changed_correlation(bound, change):
    row, prior = bound
    value = packet(history.website_identity(prior))
    value["identity"][change] = "f" * 64
    assert post(RECORD, value).status_code == 409
    prior.refresh_from_db()
    assert prior.attempts_claimed == 0 and history.STORE not in prior.source_binding


def test_historical_ordinal_gaps_stay_original_and_unknown_stays_unknown(bound):
    row, prior = bound
    value = packet(history.website_identity(prior), status="failed")
    value["result"]["history"].append(physical(3, state="uncertain", provider_id=None))
    value["result"].update(total_attempts=2, state="unknown", attempt_ref="attempt-3")
    assert post(RECORD, value).status_code == 200
    prior.refresh_from_db()
    saved = prior.source_binding[history.STORE]
    assert saved["state"] == "unknown" and prior.state == "uncertain"
    assert [p["ordinal"] for p in saved["history"]] == [1, 3]
    assert saved["total_attempts"] == 2


def test_historical_import_cannot_change_owner_or_erase_bound_provider(bound):
    row, prior = bound
    value = packet(history.website_identity(prior))
    prior.provider_message_id = "different-retained-provider"
    prior.save(update_fields=["provider_message_id"])
    assert post(RECORD, value).status_code == 409
    prior.refresh_from_db()
    assert history.STORE not in prior.source_binding
    prior.provider_message_id = ""
    prior.save(update_fields=["provider_message_id"])
    from apps.reservations.message_relay_models import WebsiteMessageRelay

    WebsiteMessageRelay.objects.filter(pk=row.pk).update(
        direct_transport=ownership.initial(row.pk, "payment_request")
    )
    assert post(RECORD, value).status_code == 409


def test_historical_read_keeps_current_delivery_after_older_failure(bound):
    row, prior = bound
    value = packet(history.website_identity(prior), status="read")
    assert post(RECORD, value).status_code == 200
    failed = packet(history.website_identity(prior), status="failed", epoch=1796342410)
    failed["result"]["history"][0]["observations"][0]["event_key"] = "c" * 64
    assert post(RECORD, failed).status_code == 200
    prior.refresh_from_db()
    assert prior.state == "read"
    assert prior.source_binding[history.STORE]["read"] is True


def test_retired_automatic_status_uses_n8n_without_root(bound):
    from apps.reservations import message_receipts

    row, prior = bound
    value = packet(history.website_identity(prior), status="read")
    with (
        patch("apps.notifications.direct_message_client.call", return_value=value) as outbound,
        patch.object(message_receipts, "fetch", side_effect=AssertionError("Root")),
    ):
        assert message_receipts.reconcile(row.pk, prior.pk, "ignored-old-token") == "read"
    outbound.assert_called_once_with("payment_request", row.pk, "status")


def test_retired_manual_status_uses_original_action_and_never_dispatches(owner, provider, settings):
    settings.N8N_WEBSITE_MESSAGES_ENABLED = False
    settings.N8N_WEBSITE_MESSAGE_KEY = KEY
    with patch("apps.notifications.manual_guest_source.HostawayClient", return_value=provider):
        row = manual_source.create(
            SimpleNamespace(user=owner), 88001234, "ar", "house_rules", client=provider
        )
    row.preview = {"content_digest": "a" * 64, "preview_ref": "b" * 64}
    row.confirmed_at = timezone.now()
    row.status = "unknown"
    row.save(update_fields=["preview", "confirmed_at", "status", "updated_at"])
    settings.N8N_WEBSITE_MESSAGES_CUTOVER_AT = "2020-01-01T00:00:00Z"
    row.status = "pending"
    row.save(update_fields=["status", "updated_at"])
    with patch.object(manual_source, "verify_current", side_effect=AssertionError("new claim")):
        assert manual_transport.deliver(row.pk) == "pending"
    identity = history.manual_identity(row)
    unknown = {
        "contract_version": history.RESULT,
        "source": "guest_manual",
        "identity": identity,
        "result": snapshot(
            request_id=identity["request_id"],
            business_id=None,
            state="unknown",
            history=[physical(state="uncertain", provider_id=None)],
        ),
    }
    assert post("/reservations/sama/admin-guest-message-record/", unknown).status_code == 200
    row.refresh_from_db()
    assert row.status == "unknown" and not ownership.has_binding(row)
    value = packet(identity, source="guest_manual", status="read")
    with patch("apps.notifications.direct_message_client.call", return_value=value) as outbound:
        checked = manual_transport.refresh(row.pk)
    assert checked.status == "read" and not ownership.has_binding(checked)
    assert history.STORE in checked.receipt
    outbound.assert_called_once_with("guest_manual", row.pk, "status")
    with pytest.raises(ValidationError, match="retired"):
        manual_transport.call(checked, "dispatch")
    with pytest.raises(ValidationError, match="retired"):
        manual_source.authorization(checked, current=False)
    assert post("/reservations/sama/admin-guest-message-record/", value).status_code == 200
    assert post(RECORD, value).status_code == 409


def test_historical_key_is_dedicated_and_no_producer_enable_needed(bound):
    row, prior = bound
    value = packet(history.website_identity(prior))
    assert post(RECORD, value, key="SAMA").status_code == 401
    assert post(RECORD, value).status_code == 200


def test_retired_payment_legacy_authorization_is_closed_before_transport_read(bound):
    row, _ = bound
    value = post(SOURCE, {"job_sha256": row.job_sha256})
    assert value.status_code == 409 and value.json()["code"] == "legacy_transport_retired"
