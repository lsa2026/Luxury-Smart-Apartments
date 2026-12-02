"""Display policy exercises real Site snapshot/template builders, never live providers."""

from io import BytesIO
from types import SimpleNamespace

import pytest
from django.core.exceptions import ValidationError
from pypdf import PdfReader

from apps.notifications import manual_guest_source as source
from apps.notifications.invoice_forms import InvoiceReviewForm
from apps.notifications.services.invoices import issue_invoice
from apps.reservations.references import booking_number, hostaway_number
from tests import test_guest_invoices as invoices
from tests import test_manual_guest_messages as manual

owner, booking, provider = manual.owner, manual.booking, manual.provider
manual_settings = manual.manual_settings
actor, property_obj, payload, draft = (
    invoices.actor,
    invoices.property_obj,
    invoices.payload,
    invoices.draft,
)
pytestmark = pytest.mark.django_db


@pytest.mark.parametrize("language", ["ar", "en", "fr"])
@pytest.mark.parametrize("channel", ["Booking.com", "Airbnb", "Direct"])
def test_message_body_uses_verified_hostaway_id_not_long_channel_reference(
    owner, booking, provider, language, channel
):
    raw = booking["result"]
    long_ref = "fkhfn6g43pEEXzoz1l8VwsEU"
    raw.update(channelName=channel, channelReservationId=long_ref, confirmationCode=long_ref)
    row = source.create(
        SimpleNamespace(user=owner), raw["id"], language, "house_rules", client=provider
    )
    body = manual.preview(row)["body"]
    assert str(raw["id"]) in body and long_ref not in body
    assert row.source_snapshot["values"]["booking_reference"] == str(raw["id"])
    assert source.packet(row)["booking_ref"] == "hostaway:" + str(raw["id"])
    source.verify_current(row, client=provider)


@pytest.mark.parametrize("bad", [True, 0, -1, "fkhfn6g43pEEXzoz1l8VwsEU", "１２３", None])
def test_display_number_cannot_turn_arbitrary_reference_into_hostaway_id(bad):
    assert hostaway_number(bad) == ""


def test_pending_intent_has_no_invented_booking_number():
    from apps.reservations.models import BookingIntent

    pending = BookingIntent(public_reference="DO-NOT-SHOW-LONG-ID")
    assert booking_number(pending) == ""


def test_invoice_hostaway_reference_is_server_owned_and_issued_pdf_stays_frozen(draft):
    data = invoices.reviewed(draft)
    form = InvoiceReviewForm(
        {**data, "platform_reference": "ATTACKER-LONG-ID"},
        initial={"platform_reference": str(draft.hostaway_reservation_id)},
    )
    assert form.is_valid(), form.errors
    assert form.cleaned_data["platform_reference"] == str(draft.hostaway_reservation_id)
    with pytest.raises(ValidationError):
        issue_invoice(draft.pk, {**data, "platform_reference": "WRONG"})
    invoice = issue_invoice(draft.pk, form.cleaned_data)
    frozen = bytes(invoice.pdf_content)
    text = PdfReader(BytesIO(frozen)).pages[0].extract_text()
    assert str(invoice.hostaway_reservation_id) in text
    assert "ATTACKER-LONG-ID" not in text
    assert bytes(issue_invoice(invoice.pk, {"platform_reference": "WRONG"}).pdf_content) == frozen


def test_admin_object_labels_hide_internal_reference_and_unsaved_draft_has_no_number():
    from apps.reservations.models import BookingIntent, ManualBookingDraft, Reservation

    assert (
        str(Reservation(public_reference="LONG-INTERNAL", hostaway_reservation_id=88001234))
        == "88001234"
    )
    assert str(BookingIntent(public_reference="LONG-INTERNAL")) == "—"
    assert str(ManualBookingDraft(public_reference="LONG-INTERNAL")) == "—"
