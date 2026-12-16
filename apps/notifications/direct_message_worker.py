"""Submit direct messages and reconcile uncertain submissions."""

from django.db import transaction
from django.db.models import Case, IntegerField, Q, Value, When
from django.utils import timezone

from . import direct_message_client as carrier
from .direct_message_auth import enabled
from .direct_message_current import current
from .direct_message_receipts import record_relay
from .direct_message_status import arm


def _direct_relays():
    from apps.reservations.message_relay_models import WebsiteMessageRelay

    return WebsiteMessageRelay.objects.filter(direct_transport__owner="n8n_ycloud").exclude(
        message_type="source_update"
    )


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
            arm(row)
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
            WebsiteMessageRelay.objects.filter(pk=row.pk, state="forwarding").update(
                state="uncertain", reason="direct_submit_unverified", updated_at=timezone.now()
            )
        processed += 1
    return processed
