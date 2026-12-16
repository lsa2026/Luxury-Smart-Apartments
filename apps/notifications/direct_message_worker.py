"""Submit direct messages and reconcile uncertain submissions."""

from datetime import timedelta

from django.db import transaction
from django.db.models import Case, IntegerField, Q, Value, When
from django.utils import timezone

from . import direct_message_client as carrier
from .direct_message_auth import enabled
from .direct_message_current import current
from .direct_message_receipts import record_relay

STATUS_CHECK_DELAYS = (timedelta(minutes=10), timedelta(minutes=30), timedelta(hours=2))


def _direct_relays():
    from apps.reservations.message_relay_models import WebsiteMessageRelay

    return WebsiteMessageRelay.objects.filter(direct_transport__owner="n8n_ycloud").exclude(
        message_type="source_update"
    )


def recover_due_status(*, client=None):
    if not enabled():
        return 0
    from apps.reservations.message_relay_models import WebsiteMessageStatusRecovery

    unresolved = _direct_relays().filter(state__in=["forwarding", "uncertain"])
    with transaction.atomic():
        window, _ = WebsiteMessageStatusRecovery.objects.select_for_update().get_or_create(
            pk=1, defaults={"next_check_at": timezone.now()}
        )
        now = timezone.now()
        if window.next_check_at > now:
            return 0
        row = (
            unresolved.select_for_update(skip_locked=True)
            .filter(status_check_count__lt=len(STATUS_CHECK_DELAYS))
            .filter(
                Q(next_status_check_at__lte=now)
                | Q(next_status_check_at__isnull=True, updated_at__lte=now - STATUS_CHECK_DELAYS[0])
            )
            .order_by("updated_at", "pk")
            .first()
        )
        if row is None:
            return 0
        # Reserve the check before the network so concurrent workers and process
        # restarts respect the same budget. Release the row for incoming receipts.
        row.status_check_count += 1
        row.next_status_check_at = (
            now + STATUS_CHECK_DELAYS[row.status_check_count]
            if row.status_check_count < len(STATUS_CHECK_DELAYS)
            else None
        )
        row.save(update_fields=["status_check_count", "next_status_check_at"])
        window.next_check_at = now + STATUS_CHECK_DELAYS[0]
        window.save(update_fields=["next_check_at"])
    try:
        value = carrier.call(row.direct_transport["source"], row.pk, "status", client=client)
        if str(value.get("business_id")) != str(row.pk):
            raise ValueError("direct_status_business_mismatch")
        record_relay(value)
    except Exception:
        unresolved.filter(pk=row.pk, status_check_count=row.status_check_count).update(
            reason="direct_status_unverified", updated_at=timezone.now()
        )
    return 1


def forward_due(*, client=None, limit=1, relay_id=None):
    if not enabled():
        return 0
    from apps.reservations.message_relay_models import WebsiteMessageRelay

    rows = _direct_relays()
    if relay_id is not None:
        rows = rows.filter(pk=relay_id).filter(
            Q(scenario="07", message_type__in=["payment_link", "payment_success"])
            | Q(
                scenario="01",
                financial=True,
                message_type="payment_link",
                payment_request_delivery__isnull=False,
                direct_transport__source="payment_request",
            )
        )
    processed = 0
    pending = list(
        rows.filter(state="pending", not_before__lte=timezone.now())
        .order_by(
            Case(
                When(
                    scenario="01",
                    financial=True,
                    message_type="payment_link",
                    payment_request_delivery__isnull=False,
                    direct_transport__source="payment_request",
                    reason="",
                    then=Value(0),
                ),
                When(
                    scenario="07",
                    message_type="payment_link",
                    reason__in=["", "direct_source_projection_pending"],
                    then=Value(0),
                ),
                default=Value(1),
                output_field=IntegerField(),
            ),
            "updated_at",
            "not_before",
            "created_at",
        )
        .values_list("pk", flat=True)[:limit]
    )
    for identifier in pending:
        with transaction.atomic():
            row = (
                rows.select_for_update(skip_locked=True)
                .filter(pk=identifier, state="pending")
                .first()
            )
            if row is None:
                continue
            source = row.direct_transport["source"]
            try:
                if source == "morning07" and row.message_type == "loyalty_invitation":
                    from apps.reservations.morning07_booking_invitation import prepare

                    prepare(row)
                snapshot = current(source, str(row.pk))
            except Exception:
                row.reason = "direct_source_unavailable"
                row.save(update_fields=["reason", "updated_at"])
                continue  # A Source failure is not empty/eligible or a provider failure.
            if snapshot["state"] != "ready":
                row.reason = "direct_" + snapshot["state"]
                if snapshot["state"] == "not_needed":
                    row.state = "stale"
                row.save(update_fields=["state", "reason", "updated_at"])
                continue
            if source == "morning07" and row.message_type == "loyalty_invitation":
                from apps.reservations.morning07_booking_invitation import consume_direct

                row.refresh_from_db(fields=["direct_transport"])
                consumed = consume_direct(row)
                same_wait = carrier.source_wait(
                    row.direct_transport.get("source_wait"), source, row.pk, "submit"
                )
                if consumed != "eligible" and not (consumed == "duplicate" and same_wait):
                    continue
            row.state = "forwarding"
            row.next_status_check_at = timezone.now() + STATUS_CHECK_DELAYS[0]
            row.save(update_fields=["state", "next_status_check_at", "updated_at"])
        # Commit the source-side ownership fence before the network. Callbacks
        # may now acquire the same row without a Site->n8n->Site lock cycle.
        try:
            value = carrier.call(source, row.pk, "submit", client=client)
            record_relay(value)
        except carrier.SourceProjectionPending as wait:
            with transaction.atomic():
                pending = rows.select_for_update().filter(pk=row.pk, state="forwarding").first()
                if (
                    pending
                    and not pending.request_id
                    and not pending.direct_transport.get("result")
                ):
                    pending.direct_transport["source_wait"] = wait.evidence
                    pending.state, pending.reason = "pending", "direct_source_projection_pending"
                    pending.save(
                        update_fields=["direct_transport", "state", "reason", "updated_at"]
                    )
        except Exception:
            changed = WebsiteMessageRelay.objects.filter(pk=row.pk, state="forwarding").update(
                state="uncertain", reason="direct_submit_unverified", updated_at=timezone.now()
            )
            if changed and row.payment_request_delivery_id:
                from apps.payments.payment_request_source import alert

                # Preserve the existing once-per-delivery operations email.
                # An uncertain submit never grants a replay or proves payment.
                alert(row.payment_request_delivery_id, "uncertain")
        processed += 1
    return processed
