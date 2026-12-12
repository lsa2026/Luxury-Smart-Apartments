"""Site-triggered payment notice, independent of automated guest messages."""

import logging

from django.db import transaction

from apps.notifications.direct_message_ownership import owns


def wake_after_commit(row):
    if (
        row.scenario != "07"
        or row.message_type not in {"payment_link", "payment_success"}
        or not owns(row, "morning07")
    ):
        return

    def queue():
        from .tasks import send_morning_payment_link_now

        try:
            send_morning_payment_link_now.delay(str(row.pk))
        except Exception:
            # The existing durable relay/tick remains the fallback. Never
            # undo a confirmed booking because a broker is unavailable.
            logging.getLogger(__name__).warning("Morning payment notice could not be queued")

    transaction.on_commit(queue)


def deliver(relay_id, *, client=None):
    from apps.notifications.direct_message_worker import forward_due

    from .message_relay_models import WebsiteMessageRelay
    from .morning07_source_update import forward_direct_due

    row = WebsiteMessageRelay.objects.filter(
        pk=relay_id,
        scenario="07",
        message_type__in=["payment_link", "payment_success"],
        direct_transport__owner="n8n_ycloud",
    ).first()
    if row is None or not owns(row, "morning07"):
        return 0
    if row.state == "pending":
        # Data-only registration can precede the notice. No other guest
        # message is sent or required, and only this stay is read.
        forward_direct_due(client=client, stay_id=row.stay_id)
    # Uses the original commit-before-network fence. Duplicate tasks and
    # ambiguous responses can read status only, never replay a provider POST.
    return forward_due(client=client, relay_id=row.pk)
