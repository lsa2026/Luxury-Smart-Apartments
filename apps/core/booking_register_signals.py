"""After-commit hints; durable source history remains the recovery fallback."""

import logging

from django.conf import settings
from django.db import transaction
from django.db.models import Q
from django.db.models.signals import post_delete, post_save
from django.dispatch import receiver

from apps.reservations.models import Reservation

from .paid_feed_models import CONTROL_KEY, PaidPurchaseControl
from .site_paid_purchase import RIYADH_LISTINGS

logger = logging.getLogger(__name__)
SOURCES = frozenset(
    {
        "reservations.reservation",
        "reservations.bookingintent",
        "reservations.bookingmodificationrequest",
        "payments.paymentattempt",
        "payments.reservationpaymentrequest",
        "payments.offlinepaymentreceipt",
        "reservations.refundobligation",
        "payments.refundobligation",
        "core.bookingattribution",
    }
)


def mark_dirty(identities, *, deleted=None):
    if not settings.ADS_BOOKING_REGISTER_ENABLED:
        return
    try:
        with transaction.atomic():
            PaidPurchaseControl.objects.get_or_create(pk=CONTROL_KEY)
            control = PaidPurchaseControl.objects.select_for_update().get(pk=CONTROL_KEY)
            state = dict(control.register_state)
            sequence = state.get("sequence", 0) + 1
            dirty = state.setdefault("dirty", {})
            for identity in identities:
                dirty[str(identity)] = sequence
            if deleted:
                state.setdefault("deleted", {}).update(deleted)
            state["sequence"] = sequence
            control.register_state = state
            control.save(update_fields=["register_state"])
        from .tasks import sync_paid_purchase_source

        sync_paid_purchase_source.delay()
    except Exception:
        # Source row already committed. Periodic cursor scans recover missed
        # broker hints without turning a register outage into booking failure.
        logger.warning("booking_register_hint_deferred")


@receiver(post_save)
@receiver(post_delete)
def changed(sender, instance, signal, raw=False, **kwargs):
    if (
        raw
        or not (
            settings.ADS_BOOKING_REGISTER_ENABLED or settings.HOSTAWAY_BUSINESS_METADATA_ENABLED
        )
        or sender._meta.label_lower not in SOURCES
    ):
        return
    label = sender._meta.label_lower
    identity = (
        instance.pk
        if label == "reservations.reservation"
        else getattr(instance, "reservation_id", None)
    )
    intent = (
        instance.pk
        if label == "reservations.bookingintent"
        else getattr(instance, "booking_intent_id", None)
    )
    quote = instance.quote_id if label == "core.bookingattribution" else None
    deleted = None
    if signal is post_delete and label == "reservations.reservation":
        listing = instance.hostaway_listing_map_id or (
            instance.property.hostaway_listing_map_id if instance.property_id else None
        )
        if listing not in RIYADH_LISTINGS:
            return
        deleted = {
            str(identity): {
                "listing": listing,
                "hostaway": instance.hostaway_reservation_id,
                "is_test": instance.is_test,
                "is_extension": hasattr(instance, "stay_extension"),
            }
        }

    def after_commit():
        if deleted:
            mark_dirty([identity], deleted=deleted)
            return
        filters = Q(pk=identity) if identity else Q(pk__in=[])
        if intent:
            filters |= Q(booking_intent_id=intent)
        if quote:
            filters |= Q(booking_intent__quote_id=quote)
        identities = list(
            Reservation.objects.filter(filters)
            .filter(
                Q(hostaway_listing_map_id__in=RIYADH_LISTINGS)
                | Q(property__hostaway_listing_map_id__in=RIYADH_LISTINGS)
            )
            .values_list("pk", flat=True)
        )
        if identities:
            mark_dirty(identities)
            if settings.HOSTAWAY_BUSINESS_METADATA_ENABLED:
                from .hostaway_business_metadata import queue_business_metadata

                queue_business_metadata(identities)

    transaction.on_commit(after_commit, robust=True)
