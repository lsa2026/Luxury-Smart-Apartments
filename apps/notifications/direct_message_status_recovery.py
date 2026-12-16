"""Restore already armed checks when the consumer reconnects, without a timer."""

from celery import bootsteps

QUEUE = "website-message-status-v1"


class DirectMessageStatusRecovery(bootsteps.StartStopStep):
    requires = {"celery.worker.consumer.tasks:Tasks"}

    def start(self, consumer):
        from .direct_message_auth import enabled

        # Only a worker that understands the delayed task consumes this queue.
        consumer.add_task_queue(QUEUE, exchange=QUEUE, routing_key=QUEUE)
        if enabled():
            consumer.app.send_task(
                "apps.reservations.tasks.restore_deferred_direct_message_checks",
                connection=consumer.connection,
                retry=False,
                ignore_result=True,
                queue=QUEUE,
            )
