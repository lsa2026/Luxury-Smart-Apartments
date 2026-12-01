"""Actual invoice models/views with mock transport only; no external document send."""

import json
from datetime import timedelta
from unittest.mock import Mock

import httpx
import pytest
from django.contrib.auth import get_user_model
from django.core.exceptions import ValidationError
from django.test import RequestFactory, override_settings
from django.utils import timezone

from apps.accounts.access import MANAGER_SESSION_KEY
from apps.accounts.models import OperationsManager
from apps.notifications import invoice_admin_source as admin
from apps.notifications.models import GuestInvoiceDelivery, SamaInvoiceDispatch
from apps.notifications.services.invoice_delivery import deliver_invoice
from apps.notifications.services.invoices import issue_invoice, queue_invoice_delivery
from tests import test_guest_invoices as invoices
from tests import test_sama_invoice_source as sma
from tests.test_sama_invoices import ENABLED, post

actor, property_obj, payload, draft = (
    invoices.actor,
    invoices.property_obj,
    invoices.payload,
    invoices.draft,
)
dispatch = sma.dispatch
pytestmark = pytest.mark.django_db


@pytest.fixture(autouse=True)
def ready(settings, monkeypatch):
    settings.ADMIN_INVOICE_YCLOUD_ENABLED = True
    monkeypatch.setattr("apps.notifications.services.invoices.dispatch_invoice_delivery", Mock())
    with override_settings(**ENABLED.options):
        yield


def authority(actor, session=None):
    request = RequestFactory().post("/synthetic-invoice-action/")
    request.user, request.session = actor, session or {}
    return admin.action_authority(request)


@pytest.fixture
def row(draft, actor):
    invoice = issue_invoice(draft.pk, invoices.reviewed(draft))
    delivery = queue_invoice_delivery(
        invoice=invoice,
        channel="whatsapp",
        recipient="+12025550100",
        actor=actor,
        authority=authority(actor),
    )
    return SamaInvoiceDispatch.objects.get(delivery=delivery)


def forwarding(row):
    row.admin_action = {**row.admin_action, "admission_state": "forwarding"}
    row.save(update_fields=["admin_action"])
    return admin.read_capability(row)


def boot(row, capability):
    return post("document", {"request_id": str(row.request_id), "source_capability": capability})


def test_new_admin_source_is_actual_pdf_and_role_bound_without_sma_actor(row):
    capability = forwarding(row)
    response = boot(row, capability)
    assert response.status_code == 200
    data = response.json()
    assert len(data) == 19 and len(data["admin_authorization"]) == 9
    assert data["recipient_e164"] == row.delivery.recipient
    assert data["admin_authorization"]["actor_role"] == "owner"
    assert data["pdf_sha256"] == row.pdf_sha256
    assert row.delivery.requested_by.username == "invoice-owner"
    assert response["Cache-Control"] == "no-store, private, max-age=0"
    assert boot(row, capability[:-1] + ("a" if capability[-1] != "a" else "b")).status_code == 409
    assert boot(row, "invalid").status_code == 409
    assert (
        post(
            "document",
            {
                "request_id": str(row.request_id),
                "source_capability": capability,
            },
            HTTP_AUTHORIZATION="Bearer " + "cd" * 32,
        ).status_code
        == 401
    )


def test_source_current_authorization_is_small_and_admin_independent_of_sma(row, settings):
    token = forwarding(row)
    settings.SAMA_BOOKING_ENABLED = False
    settings.SAMA_INVOICES_ENABLED = False
    settings.SAMA_INVOICE_YCLOUD_ENABLED = False
    assert boot(row, token).status_code == 200
    response = post(
        "document",
        {
            "phone": row.delivery.recipient,
            "request_id": str(row.request_id),
            "delivery_id": str(row.delivery_id),
            "read_mode": "authorize",
        },
    )
    assert response.status_code == 200
    value = response.json()
    assert value["code"] == "invoice_authorization" and "pdf_base64" not in value
    assert len(value) == 18
    settings.ADMIN_INVOICE_YCLOUD_ENABLED = False
    assert boot(row, token).status_code == 503


def test_revoked_actor_or_expired_capability_cannot_read_document(row, monkeypatch):
    token = forwarding(row)
    row.delivery.requested_by.is_active = False
    row.delivery.requested_by.save(update_fields=["is_active"])
    assert boot(row, token).status_code == 409
    row.delivery.requested_by.is_active = True
    row.delivery.requested_by.save(update_fields=["is_active"])
    monkeypatch.setattr(timezone, "now", lambda: row.expires_at + timedelta(seconds=1))
    assert boot(row, token).status_code == 409


def test_delegated_action_rechecks_current_grant(draft, actor):
    delegate = get_user_model().objects.create_user(
        username="invoice-delegate", email="d@example.invalid"
    )
    grant = OperationsManager.objects.create(email=delegate.email, created_by=actor)
    proof = {
        "user_id": delegate.pk,
        "email": delegate.email,
        "grant_id": grant.pk,
        "version": grant.access_version,
    }
    invoice = issue_invoice(draft.pk, invoices.reviewed(draft))
    delivery = queue_invoice_delivery(
        invoice=invoice,
        channel="whatsapp",
        recipient="+12025550100",
        actor=delegate,
        authority=authority(delegate, {MANAGER_SESSION_KEY: proof}),
    )
    row = SamaInvoiceDispatch.objects.get(delivery=delivery)
    token = forwarding(row)
    assert boot(row, token).json()["admin_authorization"]["actor_role"] == "delegated"
    grant.access_version += 1
    grant.save(update_fields=["access_version"])
    assert boot(row, token).status_code == 409


def test_admin_delivery_posts_once_and_never_trusts_acceptance_boolean_as_receipt(row, monkeypatch):
    calls = []
    original = httpx.Client

    def handler(request):
        assert request.url == admin.source.ORIGIN + "/v1/sama/invoices/admin-dispatch/"
        value = json.loads(request.content)
        assert set(value) == {"contract_version", "request_id", "source_capability"}
        assert boot(row, value["source_capability"]).status_code == 200
        calls.append(value["request_id"])
        return httpx.Response(
            202,
            json={
                "contract_version": admin.INGRESS,
                "request_id": str(row.request_id),
                "delivery_id": str(row.delivery_id),
                "state": "sent",
                "attempts_claimed": 1,
                "send_success": True,
                "dispatch_allowed": False,
            },
        )

    monkeypatch.setattr(
        admin.httpx,
        "Client",
        lambda **kwargs: original(
            transport=httpx.MockTransport(handler),
            **kwargs,
        ),
    )
    assert deliver_invoice(row.delivery_id) == "queued"
    assert deliver_invoice(row.delivery_id) == "queued"
    assert len(calls) == 1
    row.refresh_from_db()
    row.delivery.refresh_from_db()
    assert row.admin_action["admission_state"] == "bound"
    assert row.delivery.attempt_count == 0 and row.delivery.accepted_at is None


def test_timeout_is_preserved_without_repost_or_new_identity(row, monkeypatch):
    original = httpx.Client
    calls = []

    def handler(request):
        calls.append(1)
        raise httpx.ReadTimeout("synthetic only", request=request)

    monkeypatch.setattr(
        admin.httpx,
        "Client",
        lambda **kwargs: original(
            transport=httpx.MockTransport(handler),
            **kwargs,
        ),
    )
    assert deliver_invoice(row.delivery_id) == "review"
    assert deliver_invoice(row.delivery_id) == "review"
    assert calls == [1] and SamaInvoiceDispatch.objects.count() == 1
    row.refresh_from_db()
    assert row.admin_action["admission_state"] == "uncertain"


def test_historical_legacy_row_is_not_adopted_or_sent(draft, actor):
    invoice = issue_invoice(draft.pk, invoices.reviewed(draft))
    old = GuestInvoiceDelivery.objects.create(
        invoice=invoice,
        channel="whatsapp",
        recipient="+12025550100",
        requested_by=actor,
    )
    selected = queue_invoice_delivery(
        invoice=invoice,
        channel="whatsapp",
        recipient=old.recipient,
        actor=actor,
        authority=authority(actor),
    )
    assert selected.pk == old.pk and not SamaInvoiceDispatch.objects.exists()
    assert deliver_invoice(old.pk) == "review"


def test_failed_sma_row_is_not_reset_by_admin_retry(dispatch, actor):
    admin.source.import_receipt(
        dispatch,
        sma.receipt(dispatch, state="rejected", outcome="rejected", failure_observed=True),
    )
    dispatch.delivery.refresh_from_db()
    with pytest.raises(ValidationError) as error:
        queue_invoice_delivery(
            invoice=dispatch.delivery.invoice,
            channel="whatsapp",
            recipient=dispatch.delivery.recipient,
            actor=actor,
            authority=authority(actor),
        )
    assert error.value.code == "invoice_retry_requires_review"
    dispatch.delivery.refresh_from_db()
    assert dispatch.delivery.status == "failed" and dispatch.delivery.attempt_count == 1


def test_admin_binding_and_action_cannot_be_replaced(row):
    row.admin_action = {**row.admin_action, "actor_ref": "a" * 64}
    with pytest.raises(ValidationError):
        row.save(update_fields=["admin_action"])


def test_invoice_health_exposes_only_activation_boolean(client, settings):
    response = client.get("/health/live/")
    assert response.status_code == 200
    assert response["X-LSA-Admin-Invoice-YCloud"] == "true"
    settings.ADMIN_INVOICE_YCLOUD_ENABLED = False
    assert client.get("/health/live/")["X-LSA-Admin-Invoice-YCloud"] == "false"
