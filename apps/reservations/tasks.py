from time import monotonic

from celery import shared_task
from celery.exceptions import SoftTimeLimitExceeded
from django.db import DatabaseError
from kombu.exceptions import OperationalError as BrokerOperationalError


@shared_task(
    bind=True,
    ignore_result=True,
    max_retries=None,
    soft_time_limit=35,
    time_limit=40,
    acks_late=True,
    reject_on_worker_lost=True,
    autoretry_for=(DatabaseError, SoftTimeLimitExceeded),
    retry_backoff=True,
    retry_backoff_max=3600,
)
def publish_site_business_facts(self, operation_id):
    from apps.core.site_business_events import deliver_site_event

    result = deliver_site_event(operation_id)
    if result["status"] in {"pending", "busy"}:
        delay = min(3600, 30 * 2 ** min(self.request.retries, 7)) if result.get("code") else 1
        raise self.retry(countdown=delay)
    return result


@shared_task(
    ignore_result=True,
    soft_time_limit=55,
    time_limit=60,
    acks_late=True,
    reject_on_worker_lost=True,
    max_retries=None,
    autoretry_for=(DatabaseError, ConnectionError, BrokerOperationalError, SoftTimeLimitExceeded),
    retry_backoff=True,
    retry_backoff_max=3600,
)
def recover_site_business_facts(after=None):
    from apps.core.site_business_events import recover_site_events

    result = recover_site_events(after=after)
    if result.get("after"):
        recover_site_business_facts.delay(result["after"])
    return result


@shared_task(
    bind=True,
    ignore_result=True,
    max_retries=12,
    soft_time_limit=30,
    time_limit=35,
    acks_late=True,
    reject_on_worker_lost=True,
)
def deliver_telegram_stay_notice(self, notice_id):
    from django.utils import timezone

    from .telegram_stay_models import TelegramStayNotice
    from .telegram_stay_transport import deliver, enabled

    result = deliver(notice_id)
    row = TelegramStayNotice.objects.get(pk=notice_id)
    if enabled() and row.state == "pending" and row.attempts < 10:
        when = max(row.next_attempt_at, row.lease_until or row.next_attempt_at)
        delay = max(1, int((when - timezone.now()).total_seconds()) + 1)
        raise self.retry(countdown=delay)
    return result


@shared_task(ignore_result=True, soft_time_limit=55, time_limit=60)
def forward_due_message_sources():
    from django.conf import settings

    from apps.notifications.direct_message_worker import CYCLE_SECONDS

    from .message_source_relay import forward_due
    from .telegram_stay_transport import recover_due

    deadline = (
        monotonic() + CYCLE_SECONDS if settings.DIRECT_MESSAGE_BOUNDED_RELAY_ENABLED else None
    )
    recover_due()
    recover_telegram_website_handoffs.delay()
    return forward_due(deadline=deadline) if deadline is not None else forward_due()


@shared_task(ignore_result=True, soft_time_limit=45, time_limit=50)
def recover_direct_message_status():
    # A job published by the previous beat before cutover is harmless.
    return 0


@shared_task(
    bind=True,
    ignore_result=True,
    max_retries=None,
    soft_time_limit=45,
    time_limit=50,
    acks_late=True,
    reject_on_worker_lost=True,
    autoretry_for=(DatabaseError,),
    retry_backoff=True,
    retry_backoff_max=60,
)
def check_direct_message_once(self, relay_id, token):
    from apps.notifications.direct_message_status import check_once

    delay = check_once(relay_id, token)
    if delay:
        raise self.retry(countdown=delay)


@shared_task(
    ignore_result=True,
    autoretry_for=(DatabaseError, BrokerOperationalError),
    retry_backoff=True,
)
def restore_deferred_direct_message_checks():
    from apps.notifications.direct_message_status import requeue_armed_checks

    return requeue_armed_checks()


@shared_task(
    ignore_result=True,
    soft_time_limit=100,
    time_limit=110,
    acks_late=True,
    reject_on_worker_lost=True,
)
def send_morning_payment_link_now(relay_id):
    from .morning_immediate_payment import deliver

    return deliver(relay_id)


@shared_task(ignore_result=True, soft_time_limit=45, time_limit=50)
def recover_telegram_website_handoffs():
    from .telegram_website_workgroup import recover

    recover()


@shared_task(ignore_result=True, soft_time_limit=45, time_limit=50)
def deliver_telegram_booking_event(row_id):
    from .telegram_booking_events import dispatch

    return dispatch(row_id)


@shared_task(bind=True, ignore_result=True, max_retries=5, soft_time_limit=35, time_limit=40)
def refresh_guest_classification_history(self, generation, cursor):
    from .services.guest_classification_history import provider_state, refresh_page

    try:
        result = refresh_page(generation, cursor)
    except Exception:
        # Cache/transport errors must not log connection URLs or guest data.
        return {"status": "unavailable", "code": "cache_unavailable"}
    if result == "busy":
        raise self.retry(countdown=2)
    if result == "unavailable":
        return {
            "status": "unavailable",
            "code": provider_state().get("failure_code", "source_unavailable"),
        }
    return result


@shared_task(bind=True, ignore_result=True, max_retries=10)
def deliver_morning07_payment(self, event_id):
    from django.conf import settings

    from .models import Morning07PaymentEvent
    from .morning07_payments import deliver_event, enabled

    if not enabled() or not settings.MORNING07_PAYMENT_WEBHOOK_URL:
        return {"accepted": False}
    result = deliver_event(event_id)
    if result.get("code") == "telegram_owned_stay":
        return result
    if Morning07PaymentEvent.objects.filter(pk=event_id, state="pending").exists():
        raise self.retry(countdown=30)
    return result


@shared_task(bind=True, ignore_result=True, max_retries=5)
def deliver_morning07_events(self, stay_id):
    from django.conf import settings

    from .models import MorningCommunicationEvent
    from .morning07_communications import deliver_pending_events
    from .telegram_stay_models import TelegramStayChannel

    if TelegramStayChannel.objects.filter(scenario="07", stay_id=stay_id).exists():
        return {"accepted": 0}

    if not settings.MORNING07_N8N_ENABLED:
        return {"accepted": 0}
    result = deliver_pending_events(stay_id=stay_id)
    if MorningCommunicationEvent.objects.filter(stay_id=stay_id, state="pending").exists():
        raise self.retry(countdown=min(300, 30 * (self.request.retries + 1)))
    return result


@shared_task(ignore_result=True)
def deliver_morning_payment_link(delivery_id):
    from .morning_payment_messages import send_link

    return send_link(delivery_id)


@shared_task(bind=True, ignore_result=True, max_retries=10)
def complete_morning_payment_link(self, delivery_id, revision):
    from .models import MorningPaymentLinkDelivery
    from .morning_auto_payment import complete

    result = complete(delivery_id, revision)
    if result == "core_pending":
        if self.request.retries >= self.max_retries:
            MorningPaymentLinkDelivery.objects.filter(pk=delivery_id, state="waiting_core").update(
                state="expired", last_error="core_delivery_not_verified"
            )
            return "expired"
        raise self.retry(countdown=30)
    return result


@shared_task(bind=True, ignore_result=True, max_retries=10)
def invite_paid_morning(self, stay_id):
    """Bounded completion after payment; never replay the booking event or guest journey."""
    import json

    from django.conf import settings
    from django.utils import timezone

    from .models import MorningStay
    from .morning07_communications import verified_booking, verified_payment
    from .morning_loyalty import invite_paid_booking

    stay = MorningStay.objects.select_related("property").get(pk=stay_id)
    if (
        not settings.MORNING07_N8N_ENABLED
        or stay.environment != "production"
        or stay.status != "paid"
        or stay.ends_at <= timezone.now()
        or not verified_booking(stay)
        or not verified_payment(stay)
        or not stay.communication_revision
    ):
        return {"code": "not_eligible"}
    result = json.loads(invite_paid_booking(stay, stay.communication_revision).content)
    if result.get("code") in {"core_pending", "eligibility_unverified"}:
        raise self.retry(countdown=30)
    return result


@shared_task(bind=True, ignore_result=True, max_retries=10)
def deliver_day_use08_payment(self, event_id):
    from django.conf import settings

    from .day_use08_payments import deliver_event, enabled
    from .models import DayUse08PaymentEvent

    if not enabled() or not settings.DAY_USE08_PAYMENT_WEBHOOK_URL:
        return {"accepted": False}
    result = deliver_event(event_id)
    if result.get("code") == "telegram_owned_stay":
        return result
    if DayUse08PaymentEvent.objects.filter(pk=event_id, state="pending").exists():
        raise self.retry(countdown=30)
    return result


@shared_task(bind=True, ignore_result=True, max_retries=5)
def deliver_day_use08_events(self, stay_id):
    from django.conf import settings

    from .day_use08_communications import deliver_pending_events
    from .models import DayUseCommunicationEvent
    from .telegram_stay_models import TelegramStayChannel

    if TelegramStayChannel.objects.filter(scenario="08", stay_id=stay_id).exists():
        return {"accepted": 0}

    if not settings.DAY_USE08_ENABLED:
        return {"accepted": 0}
    result = deliver_pending_events(stay_id=stay_id)
    if DayUseCommunicationEvent.objects.filter(stay_id=stay_id, state="pending").exists():
        raise self.retry(countdown=min(300, 30 * (self.request.retries + 1)))
    return result


@shared_task(ignore_result=True)
def deliver_day_use_payment_link(delivery_id):
    from .day_use_payment_messages import send_link

    return send_link(delivery_id)


@shared_task(bind=True, ignore_result=True, max_retries=10)
def complete_day_use_payment_link(self, delivery_id, revision):
    from .day_use_auto_payment import complete
    from .models import DayUsePaymentLinkDelivery

    result = complete(delivery_id, revision)
    if result == "core_pending":
        if self.request.retries >= self.max_retries:
            DayUsePaymentLinkDelivery.objects.filter(pk=delivery_id, state="waiting_core").update(
                state="expired", last_error="core_delivery_not_verified"
            )
            return "expired"
        raise self.retry(countdown=30)
    return result


@shared_task(bind=True, ignore_result=True, max_retries=8)
def sync_day_use_ownership(self, stay_id):
    from .day_use_ownership import sync

    if not sync(stay_id):
        raise self.retry(countdown=min(300, 30 * (self.request.retries + 1)))
    return True


@shared_task(bind=True, ignore_result=True, max_retries=8)
def deliver_stay_extension_events(self, extension_id):
    from .models import StayExtensionEvent
    from .stay_extension_communications import deliver_events

    result = deliver_events(extension_id)
    if StayExtensionEvent.objects.filter(extension_id=extension_id, state="pending").exists():
        raise self.retry(countdown=min(300, 30 * (self.request.retries + 1)))
    return result
