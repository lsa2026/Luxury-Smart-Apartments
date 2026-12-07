"""Wake durable events on actual consumer connection/reconnection, without a timer."""

import logging

from celery import bootsteps
from django.conf import settings

logger = logging.getLogger(__name__)


class SiteEventRecovery(bootsteps.StartStopStep):
    # Consumer (not Worker) blueprint is restarted after broker connection loss.
    requires = {"celery.worker.consumer.tasks:Tasks"}

    def start(self, consumer):
        if not settings.ADS_SITE_FACTS_ENABLED:
            return
        try:
            # Publish through the connection whose successful establishment is
            # this event. No business event or other task is required to wake us.
            consumer.app.send_task(
                "apps.reservations.tasks.recover_site_business_facts",
                connection=consumer.connection,
                retry=False,
                ignore_result=True,
            )
            logger.info("site_facts_consumer_recovery_queued")
        except Exception:
            logger.warning("site_facts_reconnect_wakeup_failed")
            # Surface failure to the consumer connection/retry machinery; never
            # claim recovery while silently leaving a stranded event behind.
            raise
