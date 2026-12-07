"""Actual Celery Redis transport/TCP loss/reconnect, native Source DB and HTTP.

CI uses an isolated real Redis service. Windows fallback is fakeredis TCP,
explicitly an emulated Redis server; consumer/reconnect and HTTP are not mocked.
"""

import json
import os
import select
import socket
import subprocess
import sys
import threading
import time
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from urllib.parse import quote, urlsplit
from uuid import uuid4

import pytest
from cryptography.hazmat.primitives import serialization
from django.db import connection
from fakeredis import TcpFakeServer

from apps.core import site_business_events as events
from apps.core.direct_ads_business_facts import signing_key, verify_facts
from tests.test_reservation_payment_links import isolated_settings  # noqa: F401
from tests.test_site_paid_purchase import source_settings, stay  # noqa: F401

pytestmark = [pytest.mark.django_db(transaction=True), pytest.mark.usefixtures("isolated_settings")]


class Proxy:
    def __init__(self, upstream):
        self.upstream, self.port = upstream, 0
        self.sockets = []

    def start(self):
        self.stop_event = threading.Event()
        self.server = socket.socket()
        self.server.setsockopt(socket.SOL_SOCKET, socket.SO_REUSEADDR, 1)
        self.server.bind(("127.0.0.1", self.port))
        self.port = self.server.getsockname()[1]
        self.server.listen()
        self.server.settimeout(0.2)

        def accept():
            while not self.stop_event.is_set():
                try:
                    client, _ = self.server.accept()
                    remote = socket.create_connection(self.upstream, timeout=2)
                    self.sockets.extend([client, remote])
                    threading.Thread(target=self.copy, args=(client, remote), daemon=True).start()
                except (TimeoutError, OSError):
                    continue

        self.thread = threading.Thread(target=accept, daemon=True)
        self.thread.start()

    def copy(self, a, b):
        try:
            while not self.stop_event.is_set():
                for source in select.select([a, b], [], [], 0.2)[0]:
                    data = source.recv(65536)
                    if not data:
                        return
                    (b if source is a else a).sendall(data)
        except (OSError, ValueError):
            pass
        finally:
            a.close()
            b.close()

    def stop(self):
        self.stop_event.set()
        self.server.close()
        for s in self.sockets:
            try:
                s.shutdown(socket.SHUT_RDWR)
            except OSError:
                pass
            s.close()
        self.sockets = []
        self.thread.join(2)


def until(predicate, seconds=25):
    end = time.monotonic() + seconds
    while time.monotonic() < end:
        if predicate():
            return
        time.sleep(0.1)
    raise AssertionError("Local peer deadline exceeded")


@pytest.mark.parametrize("recovery_step", [True, False])
def test_broker_reconnect_alone_recovers_stranded_outbox(
    settings,
    monkeypatch,
    tmp_path,
    recovery_step,
):
    if connection.vendor != "postgresql":
        pytest.skip("Native PostgreSQL and separate worker connection required")
    local, _, _ = stay(offline=True)
    database = connection.settings_dict
    assert database["NAME"].startswith("test_")
    public = (
        signing_key(settings.SECRET_KEY)
        .public_key()
        .public_bytes(serialization.Encoding.Raw, serialization.PublicFormat.Raw)
    )
    received = []

    class Receiver(BaseHTTPRequestHandler):
        def do_POST(self):
            envelope = json.loads(self.rfile.read(int(self.headers["Content-Length"])))
            p = verify_facts(envelope, public)
            received.append(envelope)
            ack = {
                "version": 1,
                "status": "accepted",
                "site_alias": p["site_alias"],
                "hostaway_id": p["hostaway_id"],
                "revision": p["revision"],
                "stored_revision": p["revision"],
                "digest": events.digest(p),
            }
            self.send_response(200)
            self.send_header("Content-Type", "application/json")
            self.end_headers()
            self.wfile.write(json.dumps(ack).encode())

        def log_message(self, *args):
            pass

    http = ThreadingHTTPServer(("127.0.0.1", 0), Receiver)
    threading.Thread(target=http.serve_forever, daemon=True).start()
    configured = os.environ.get("LSA_TEST_REDIS_URL", "")
    fake = None
    if configured:
        upstream = urlsplit(configured)
        assert upstream.hostname in {"127.0.0.1", "localhost"} and upstream.path == "/13"
        backend = (upstream.hostname, upstream.port)
    else:
        fake = TcpFakeServer(("127.0.0.1", 0), server_version=(7, 4))
        fake.daemon_threads = True
        threading.Thread(target=fake.serve_forever, daemon=True).start()
        backend = fake.server_address
    proxy = Proxy(backend)
    proxy.start()
    broker = f"redis://127.0.0.1:{proxy.port}/13"
    queue = f"site-event-test-{uuid4().hex}"
    env = os.environ.copy()
    for name in ("CELERY_BROKER_URL", "CELERY_BROKER_READ_URL", "CELERY_BROKER_WRITE_URL"):
        env[name] = broker
        monkeypatch.setenv(name, broker)
    env.update(
        LSA_LOCAL_SITE_EVENT_PEER="1",
        SITE_TEST_QUEUE=queue,
        SITE_TEST_RECEIVER_PORT=str(http.server_port),
        PYTHONIOENCODING="utf-8",
        SITE_TEST_DISABLE_RECOVERY_STEP="0" if recovery_step else "1",
        LSA_LOYALTY_REPLACEMENT_REQUEST="",
    )
    user = quote(str(database["USER"]))
    password = quote(str(database["PASSWORD"] or ""))
    env["DATABASE_URL"] = (
        f"postgresql://{user}:{password}@{database['HOST']}:{database['PORT']}/{database['NAME']}"
    )
    root = Path(__file__).resolve().parents[1]
    logfile = tmp_path / "worker.log"
    log = logfile.open("w", encoding="utf-8")
    process = subprocess.Popen(
        [sys.executable, str(root / "tests/site_event_worker_peer.py")],
        cwd=root,
        env=env,
        stdout=log,
        stderr=subprocess.STDOUT,
        creationflags=subprocess.CREATE_NO_WINDOW if os.name == "nt" else 0,
    )

    def logs():
        return logfile.read_text(encoding="utf-8", errors="replace")

    try:
        # Drain startup-only recovery messages before disconnect. They cannot
        # accidentally become a later trigger for the event created below.
        until(
            lambda: sum(
                "recover_site_business_facts" in line and "succeeded" in line
                for line in logs().splitlines()
            )
            >= (2 if recovery_step else 1)
        )
        proxy.stop()
        until(lambda: "Connection to broker lost" in logs())
        settings.ADS_SITE_FACTS_ENABLED = True
        settings.ADS_SITE_FACTS_URL = events.ENDPOINT
        events.mark_site_events([local.pk])  # real producer TCP failure
        op = local.hostaway_operations.get(operation_type="business_metadata")
        assert op.status == "prepared" and op.attempt_count == 0 and not received
        unchanged_at = local.updated_at
        prior_connects = logs().count("Connected to redis://")
        proxy.start()
        # From here: no business save, explicit task publication, worker-ready
        # invocation, recovery call or manual event is permitted by the test.
        until(lambda: logs().count("Connected to redis://") > prior_connects)

        def completed():
            op.refresh_from_db()
            return op.status == "succeeded"

        if recovery_step:
            until(completed, 35)
            assert len(received) == 1
            assert logs().count("site_facts_consumer_recovery_queued") >= 2
        else:
            time.sleep(4)
            assert not completed() and not received  # negative control
        local.refresh_from_db()
        assert local.updated_at == unchanged_at
    except Exception as exc:
        # Logs are synthetic local-only. Include tail to diagnose test harness.
        raise AssertionError(logs()[-5000:]) from exc
    finally:
        process.terminate()
        try:
            process.wait(timeout=8)
        except subprocess.TimeoutExpired:
            process.kill()
            process.wait(timeout=5)
        log.close()
        proxy.stop()
        http.shutdown()
        http.server_close()
        if fake:
            fake.shutdown()
            fake.server_close()
