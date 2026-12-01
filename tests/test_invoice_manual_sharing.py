"""Private PDF sharing and retained explicit email; no guest or provider sends."""

from unittest.mock import patch

import pytest

from apps.notifications.models import GuestInvoiceDelivery
from apps.notifications.services.invoices import issue_invoice
from tests import test_guest_invoices as base

actor, property_obj, payload, draft = base.actor, base.property_obj, base.payload, base.draft
pytestmark = pytest.mark.django_db


def test_issued_pdf_is_manual_private_file_with_email_and_no_ycloud_form(
    client, actor, draft, settings
):
    settings.ADMIN_INVOICE_YCLOUD_ENABLED = False
    settings.SAMA_INVOICE_YCLOUD_ENABLED = False
    invoice = issue_invoice(draft.pk, base.reviewed(draft))
    client.force_login(actor)
    page = client.get(base.url("detail", invoice))
    html = page.content.decode()
    assert "data-invoice-share" in html and "data-share-pdf hidden" in html
    assert "تجهيز PDF للمشاركة" in html and "تنزيل PDF" in html
    assert "إرسال الفاتورة عبر البريد" in html
    assert "إرسال الفاتورة عبر واتساب" not in html
    pdf = client.get(base.url("pdf", invoice) + "?download=1")
    assert pdf.status_code == 200 and bytes(pdf.content) == bytes(invoice.pdf_content)
    assert "private" in pdf["Cache-Control"] and "no-store" in pdf["Cache-Control"]
    assert not GuestInvoiceDelivery.objects.exists()
    client.logout()
    assert client.get(base.url("pdf", invoice)).status_code == 302


def test_draft_has_preview_but_no_share_control(client, actor, draft, settings):
    settings.ADMIN_INVOICE_YCLOUD_ENABLED = False
    client.force_login(actor)
    html = client.get(base.url("detail", draft)).content.decode()
    assert "data-invoice-share" not in html
    assert not GuestInvoiceDelivery.objects.exists()


def test_disabled_ycloud_cannot_be_reached_by_posting_the_hidden_form(
    client, actor, draft, settings
):
    settings.ADMIN_INVOICE_YCLOUD_ENABLED = False
    invoice = issue_invoice(draft.pk, base.reviewed(draft))
    client.force_login(actor)
    with patch("apps.notifications.services.invoices.dispatch_invoice_delivery") as dispatch:
        result = client.post(
            base.url("send", invoice),
            {"channel": "whatsapp", "recipient": "+12025550100", "confirm_recipient": True},
        )
    assert result.status_code == 200
    assert not GuestInvoiceDelivery.objects.exists()
    dispatch.assert_not_called()


def test_email_still_queues_only_after_manager_confirmation(
    client, actor, draft, settings, django_capture_on_commit_callbacks
):
    settings.ADMIN_INVOICE_YCLOUD_ENABLED = False
    settings.EMAIL_DELIVERY_ENABLED = True
    invoice = issue_invoice(draft.pk, base.reviewed(draft))
    client.force_login(actor)
    with patch("apps.notifications.services.invoices.dispatch_invoice_delivery") as dispatch:
        with django_capture_on_commit_callbacks(execute=True):
            for _ in range(2):
                result = client.post(
                    base.url("send", invoice),
                    {
                        "channel": "email",
                        "recipient": "synthetic@example.invalid",
                        "confirm_recipient": True,
                    },
                )
    assert result.status_code == 302
    assert GuestInvoiceDelivery.objects.count() == 1
    dispatch.assert_called_once()


def test_invoice_health_reads_both_nonsecret_transport_flags(client, settings):
    settings.ADMIN_INVOICE_YCLOUD_ENABLED = False
    settings.SAMA_INVOICE_YCLOUD_ENABLED = False
    result = client.get("/health/live/")
    assert result["X-LSA-Admin-Invoice-YCloud"] == result["X-LSA-Sama-Invoice-YCloud"] == "false"
    settings.SAMA_INVOICE_YCLOUD_ENABLED = True
    assert client.get("/health/live/")["X-LSA-Sama-Invoice-YCloud"] == "true"
