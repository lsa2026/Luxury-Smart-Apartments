"""After-commit hints; durable source history remains the recovery fallback."""

import logging
import time

from django.conf import settings
from django.db import transaction
from django.db.models import Q
from django.db.models.signals import post_delete, post_save
from django.dispatch import receiver

from apps.reservations.models import HostawayReservationOperation, Reservation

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
        or not (settings.ADS_BOOKING_REGISTER_ENABLED or settings.ADS_SITE_FACTS_ENABLED)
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

    def affected():
        filters = Q(pk=identity) if identity else Q(pk__in=[])
        if intent:
            filters |= Q(booking_intent_id=intent)
        if quote:
            filters |= Q(booking_intent__quote_id=quote)
        return list(
            Reservation.objects.filter(filters)
            .filter(
                Q(hostaway_listing_map_id__in=RIYADH_LISTINGS)
                | Q(property__hostaway_listing_map_id__in=RIYADH_LISTINGS)
            )
            .values_list("pk", flat=True)
        )

    if settings.ADS_SITE_FACTS_ENABLED and not deleted:
        from .site_business_events import mark_site_events

        mark_site_events(affected())

    def after_commit():
        if deleted:
            mark_dirty([identity], deleted=deleted)
            return
        if settings.ADS_BOOKING_REGISTER_ENABLED:
            mark_dirty(affected())

    transaction.on_commit(after_commit, robust=True)


_last_recovery_kick = 0.0


def recover_on_broker_activity(sender=None, **kwargs):
    """A successful ordinary publication can repair an earlier failed wake.

    This is an existing broker lifecycle event, not a timer/source scanner.
    Never inspect task arguments; don't recurse on these recovery/delivery tasks.
    """
    global _last_recovery_kick
    if (
        not settings.ADS_SITE_FACTS_ENABLED
        or sender
        in {
            "apps.reservations.tasks.publish_site_business_facts",
            "apps.reservations.tasks.recover_site_business_facts",
        }
        or time.monotonic() - _last_recovery_kick < 60
    ):
        return
    _last_recovery_kick = time.monotonic()
    from .site_business_events import _wake

    _wake()


def recover_on_worker_ready(**kwargs):
    if settings.ADS_SITE_FACTS_ENABLED:
        from .site_business_events import _wake

        _wake()


from celery.signals import after_task_publish, worker_ready  # noqa: E402

after_task_publish.connect(recover_on_broker_activity, weak=False)
worker_ready.connect(recover_on_worker_ready, weak=False)


@receiver(post_save, sender=HostawayReservationOperation)
def creation_resolved(sender, instance, raw=False, **kwargs):
    """The Reservation save precedes the final CREATE status in the same TX.

    Publish a binding hint only after the genuine operation is resolved. The
    metadata operation's own saves never enter this handler, and an unresolved
    CREATE remains guarded by metadata_operation_locked.
    """
    if (
        raw
        or not settings.ADS_SITE_FACTS_ENABLED
        or instance.operation_type
        not in {
            HostawayReservationOperation.OperationType.CREATE_RESERVATION,
            HostawayReservationOperation.OperationType.RECONCILE_CREATION,
        }
        or instance.status != HostawayReservationOperation.Status.SUCCEEDED
        or not instance.hostaway_reservation_id
    ):
        return
    from .site_business_events import mark_site_events

    identities = list(
        Reservation.objects.filter(
            pk=instance.reservation_id,
            hostaway_reservation_id=instance.hostaway_reservation_id,
        ).values_list("pk", flat=True)
    )
    mark_site_events(identities)
