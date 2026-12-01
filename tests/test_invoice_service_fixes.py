"""Synthetic invoices and provider reads only; no guest booking or real send."""

from copy import deepcopy
from unittest.mock import patch

import pytest
from django.urls import reverse

from apps.integrations.hostaway.exceptions import HostawayTimeoutError
from apps.notifications.models import GuestInvoiceDelivery
from apps.notifications.services import sama_invoice_source
from apps.notifications.services.invoices import snapshot_token
from tests import test_guest_invoices as base
from tests import test_sama_invoice_source as sma

actor, property_obj, payload, draft = base.actor, base.property_obj, base.payload, base.draft
dispatch = sma.dispatch
pytestmark = pytest.mark.django_db


@pytest.mark.parametrize(
    "field,value",
    [("totalPrice", "1900.00"), ("currency", "USD"), ("departureDate", "2026-12-18")],
)
def test_changed_source_requires_second_review_without_losing_typed_contact(
    draft,
    payload,
    client,
    actor,
    field,
    value,
):
    client.force_login(actor)
    reviewed = {**base.reviewed(draft), "guest_name": "اسم راجعه المدير"}
    current = deepcopy(payload)
    current["result"][field] = value
    path = reverse("notifications:invoice_issue", args=[draft.pk])
    with patch("apps.notifications.invoice_views.HostawayClient") as source:
        api = source.return_value.__enter__.return_value
        api.get_reservation_invoice_data.return_value = current
        first = client.post(path, reviewed)
        assert first.status_code == 200
        draft.refresh_from_db()
        assert draft.issued_at is None and not draft.pdf_content
        assert first.context["form"]["guest_name"].value() == reviewed["guest_name"]
        assert first.context["form"]["snapshot_token"].value() == snapshot_token(draft)
        assert not GuestInvoiceDelivery.objects.exists()
        second = client.post(path, {**reviewed, "snapshot_token": snapshot_token(draft)})
        assert second.status_code == 302
        assert api.get_reservation_invoice_data.call_count == 2
        api.update_reservation.assert_not_called()
        api.cancel_reservation.assert_not_called()
    draft.refresh_from_db()
    assert draft.issued_at and draft.pdf_content
    assert draft.snapshot["guest_name"] == reviewed["guest_name"]


def test_current_source_is_checked_and_duplicate_issue_retains_same_document(
    draft,
    payload,
    actor,
    client,
):
    client.force_login(actor)
    path = reverse("notifications:invoice_issue", args=[draft.pk])
    with patch("apps.notifications.invoice_views.HostawayClient") as source:
        source.return_value.__enter__.return_value.get_reservation_invoice_data.return_value = (
            payload
        )
        assert client.post(path, base.reviewed(draft)).status_code == 302
        source.return_value.__enter__.return_value.get_reservation_invoice_data.assert_called_once_with(
            draft.hostaway_reservation_id
        )
    draft.refresh_from_db()
    original = (draft.number, bytes(draft.pdf_content), draft.snapshot)
    with patch("apps.notifications.invoice_views.HostawayClient") as source:
        assert client.post(path, base.reviewed(draft)).status_code == 302
        source.assert_not_called()
    draft.refresh_from_db()
    assert (draft.number, bytes(draft.pdf_content), draft.snapshot) == original


def test_source_timeout_cannot_issue_or_queue(draft, actor, client):
    client.force_login(actor)
    with patch("apps.notifications.invoice_views.HostawayClient") as source:
        source.return_value.__enter__.return_value.get_reservation_invoice_data.side_effect = (
            HostawayTimeoutError("synthetic private response")
        )
        reply = client.post(
            reverse("notifications:invoice_issue", args=[draft.pk]), base.reviewed(draft)
        )
    assert reply.status_code == 200
    assert "تعذر التحقق" in reply.content.decode()
    assert "synthetic private response" not in reply.content.decode()
    draft.refresh_from_db()
    assert draft.issued_at is None and not GuestInvoiceDelivery.objects.exists()


@pytest.mark.parametrize("state,label", [("delivered", "تم التسليم"), ("read", "تمت القراءة")])
def test_admin_shows_verified_receipt_without_changing_legacy_api_status(
    dispatch,
    client,
    actor,
    state,
    label,
):
    sama_invoice_source.import_receipt(dispatch, sma.receipt(dispatch, state=state))
    dispatch.delivery.refresh_from_db()
    assert dispatch.delivery.status == "accepted"
    client.force_login(actor)
    response = client.get(
        reverse("notifications:invoice_detail", args=[dispatch.delivery.invoice_id])
    )
    assert response.status_code == 200 and label in response.content.decode()
    assert dispatch.delivery.delivery_state == state
