"""Disposable local worker peer; never accepts production settings/database."""

import os
import sys

if __name__ == "__main__":
    if os.environ.get("LSA_LOCAL_SITE_EVENT_PEER") != "1":
        raise SystemExit("Local test peer only")
    sys.path.insert(0, os.getcwd())
    os.environ["DJANGO_SETTINGS_MODULE"] = "config.settings.test"
    import django

    django.setup()
    from django.conf import settings
    from django.db import connection

    if connection.vendor != "postgresql" or not connection.settings_dict["NAME"].startswith(
        "test_"
    ):
        raise SystemExit("Disposable test database required")
    import httpx

    from apps.core import site_business_events as events
    from apps.core.site_event_recovery import SiteEventRecovery
    from config.celery import app

    settings.ADS_SITE_FACTS_ENABLED = True
    settings.ADS_SITE_FACTS_URL = events.ENDPOINT
    settings.CELERY_TASK_ALWAYS_EAGER = False
    queue = os.environ["SITE_TEST_QUEUE"]
    app.conf.update(
        task_always_eager=False,
        task_default_queue=queue,
        result_backend="cache+memory://",
        worker_enable_remote_control=False,
        worker_send_task_events=False,
        task_send_sent_event=False,
        worker_hijack_root_logger=False,
        broker_connection_retry=True,
        broker_connection_retry_on_startup=True,
        broker_connection_max_retries=None,
        broker_transport_options={
            "socket_connect_timeout": 1,
            "socket_timeout": 1,
            "polling_interval": 0.2,
        },
    )
    if os.environ.get("SITE_TEST_DISABLE_RECOVERY_STEP") == "1":
        app.steps["consumer"].discard(SiteEventRecovery)

    class LoopbackTransport(httpx.BaseTransport):
        def __init__(self):
            self.actual = httpx.HTTPTransport()

        def handle_request(self, request):
            assert str(request.url) == events.ENDPOINT
            url = request.url.copy_with(
                scheme="http", host="127.0.0.1", port=int(os.environ["SITE_TEST_RECEIVER_PORT"])
            )
            return self.actual.handle_request(
                httpx.Request(request.method, url, headers=request.headers, content=request.content)
            )

    actual_delivery = events.deliver_site_event
    receiver = httpx.Client(transport=LoopbackTransport(), timeout=5)
    events.deliver_site_event = lambda op: actual_delivery(op, client=receiver)
    app.worker_main(
        [
            "worker",
            "--pool=solo",
            "--concurrency=1",
            "--without-gossip",
            "--without-mingle",
            "--without-heartbeat",
            "--loglevel=INFO",
            "-Q",
            queue,
            "--hostname=site-event-local-peer@localhost",
        ]
    )
