"""Per-business-row ownership; never adopts a historical row by age/PID-null."""

from django.db import transaction
from django.utils import timezone

from .direct_message_auth import enabled, new_rows_are_direct

VERSION = "site01-direct-ownership-1"
OWNER = "n8n_ycloud"


def initial(business_id, source):
    if source not in {"payment_request", "extension_checkout", "morning07", "guest_manual"}:
        raise ValueError("direct_source_unknown")
    return {
        "contract_version": VERSION,
        "owner": OWNER,
        "business_id": str(business_id),
        "source": source,
        "owned_at": timezone.now().isoformat(),
        "record": None,
    }


def envelope(row):
    # Manual receipt is outside the business snapshot/fingerprint and preview.
    if hasattr(row, "direct_transport"):
        return row.direct_transport
    return row.receipt.get("direct_transport", {})


def owns(row, source=None):
    value = envelope(row)
    return (
        isinstance(value, dict)
        and value.get("contract_version") == VERSION
        and value.get("owner") == OWNER
        and value.get("business_id") == str(row.pk)
        and (source is None or value.get("source") == source)
    )


def has_binding(row):
    """Corrupt or unfamiliar direct metadata must never fall back to Root."""
    if hasattr(row, "direct_transport"):
        return row.direct_transport != {}
    return "direct_transport" in row.receipt


def authorize(row, source):
    # Pausing prevents new SEND permission but never transfers back to Root.
    return enabled() and owns(row, source)


@transaction.atomic
def mark_new_relay(row, source, *, created):
    """Producer must pass the actual INSERT/get_or_create created result.

    Existing rows require a separate audited transfer, which this entry point
    deliberately does not implement. Caller retains its original domain locks.
    """
    if created is not True or not new_rows_are_direct():
        return False
    from apps.reservations.message_receipt_models import WebsiteMessageExpectation
    from apps.reservations.message_relay_models import WebsiteMessageRelay

    locked = WebsiteMessageRelay.objects.select_for_update().get(pk=row.pk)
    if owns(locked, source):
        row.direct_transport = locked.direct_transport
        return True
    if (
        locked.direct_transport
        or locked.state != "pending"
        or locked.request_id
        or WebsiteMessageExpectation.objects.filter(relay=locked).exists()
    ):
        raise ValueError("existing_transport_not_adopted")
    locked.direct_transport = initial(locked.pk, source)
    locked.save(update_fields=["direct_transport", "updated_at"])
    row.direct_transport = locked.direct_transport
    return True


def mark_new_manual(row, *, created):
    """Called in the administrative action creation transaction, never a scan."""
    if created is not True or not new_rows_are_direct():
        return False
    if row.status != "draft" or row.preview or row.confirmed_at or row.receipt:
        raise ValueError("existing_manual_action_not_adopted")
    row.receipt = {"direct_transport": initial(row.pk, "guest_manual")}
    row.save(update_fields=["receipt", "updated_at"])
    return True
