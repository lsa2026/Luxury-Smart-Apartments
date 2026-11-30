import json
import logging
from types import SimpleNamespace

import pytest
from django.test import RequestFactory, override_settings

from apps.notifications.health import live
from scheduler_runtime.morning07_source_health import FIELD, enabled
from scheduler_runtime.source_purpose_health import log_snapshot, snapshot


@pytest.mark.parametrize("value,header", [(True, "true"), (False, "false"), ("secret", "unknown")])
def test_health_header_reads_one_resolved_flag_and_keeps_existing_body(value, header):
    with override_settings(MORNING07_UNIFIED_SOURCE_ENABLED=value):
        response = live(RequestFactory().get("/health/live/"))
        from django.conf import settings

        assert json.loads(response.content) == {
            "status": "ok",
            "website_source_purposes": snapshot(settings=settings),
        }
    assert response["X-LSA-Morning07-Unified-Source"] == header
    assert b"secret" not in response.content


def test_scheduler_reads_only_the_selection_key_without_django_or_env_dump():
    class Environment:
        def get(self, key, default):
            assert key == FIELD
            return "false"

    assert enabled(environment=Environment()) is False
    assert enabled(environment={}) is False
    assert enabled(environment={FIELD: "secret"}) is None


@pytest.mark.parametrize("role", ["worker", "beat"])
def test_existing_startup_hook_logs_one_flag_separately_from_ten_field_wire(caplog, role):
    with caplog.at_level(logging.INFO):
        log_snapshot(role, settings=SimpleNamespace(MORNING07_UNIFIED_SOURCE_ENABLED=False))
    lines = [
        r.getMessage()
        for r in caplog.records
        if r.getMessage().startswith("LSA_S07_SOURCE_HEALTH ")
    ]
    assert len(lines) == 1
    assert json.loads(lines[0].split(" ", 1)[1]) == {"role": role, "enabled": False}
