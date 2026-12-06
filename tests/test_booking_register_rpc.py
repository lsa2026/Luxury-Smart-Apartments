"""Opt-in Source payload -> restricted RPC/TLS, always ROLLBACK, synthetic only."""

import hashlib
import importlib.util
import json
import os
from pathlib import Path

import psycopg
import pytest

from apps.core.booking_register_credential import receiver_public_key, seal_credential
from apps.core.booking_register_payload import build_record, canonical_json, make_batch
from apps.core.booking_register_transport import RegisterRejectedError, send_batch, validate_ack
from tests.test_hostaway_paid_source import charge, raw
from tests.test_reservation_payment_links import isolated_settings  # noqa: F401
from tests.test_site_paid_purchase import source_settings  # noqa: F401
from tests.test_stay_extensions import setup_extension  # noqa: F401

pytestmark = [
    pytest.mark.django_db,
    pytest.mark.usefixtures("isolated_settings"),
    pytest.mark.skipif(
        os.environ.get("RUN_BOOKING_REGISTER_RPC_ROLLBACK") != "1",
        reason="Explicit authenticated synthetic RPC rollback only",
    ),
]


@pytest.mark.parametrize(
    "case",
    [
        "record_only",
        "invalid_financial",
        "timestamp_format",
        "site_pending",
        "site_capture",
        "rejected_capture",
        "site_extension",
        "site_value_update",
        "site_offline_receipt",
    ],
)
def test_actual_restricted_rpc_accepts_source_payload_and_replay_then_rolls_back(
    settings, case, request, monkeypatch
):
    source = raw()
    if case == "invalid_financial":
        source["result"]["totalPrice"] = "invalid"
    record = build_record(document=source, charges=[charge()], revision="e" * 40)
    if case == "site_pending":
        from tests.test_booking_register_sync import local_only

        record = build_record(local=local_only(), revision="e" * 40)
    if case in {"site_capture", "rejected_capture"}:
        from apps.core.models import MarketingEventReceipt
        from tests.test_site_paid_purchase import document, stay

        local, _, attempt = stay()
        MarketingEventReceipt.objects.create(
            event_name="purchase",
            object_type="Reservation",
            object_reference_hash=MarketingEventReceipt.reference_hmac(
                f"payment-link-capture:{attempt.pk}"
            ),
        )
        record = build_record(local=local, document=document(local), charges=[], revision="e" * 40)
        assert record["booking"]["eligibility_status"] == "eligible"
        assert record["booking"]["refunded_total"] == "0"
        if case == "rejected_capture":
            record["booking"]["refunded_total"] = None
    seed = None
    if case in {"site_extension", "site_value_update", "site_offline_receipt"}:
        from decimal import Decimal

        from tests.test_hostaway_paid_source import release_control
        from tests.test_site_paid_purchase import document, stay
        from tests.test_website_paid_purchase import charges_for, extension_stay

        if case == "site_extension":
            local = extension_stay(request.getfixturevalue("setup_extension"), monkeypatch)
        else:
            local, _, _ = stay(offline=case == "site_offline_receipt")
        settings.ADS_BOOKING_REGISTER_IDENTITY_RELEASE_ENABLED = True
        release_control()
        record = build_record(
            local=local,
            document=document(local),
            charges=[] if case == "site_offline_receipt" else charges_for(local),
            revision="e" * 40,
        )
        if case == "site_value_update":
            seed = make_batch([record], "e" * 40)
            local.total_price += Decimal(100)
            local.save()
            record = build_record(
                local=local, document=document(local), charges=charges_for(local), revision="e" * 40
            )
            assert record["booking"]["order_id"] == seed["records"][0]["booking"]["order_id"]
            assert record["booking"]["paid_at"] == seed["records"][0]["booking"]["paid_at"]
        assert record["booking"]["eligibility_status"] == "eligible"
    payload = make_batch([record], "e" * 40)
    if case == "timestamp_format":
        payload["checkpoint_at"] = "2026-12-06T10:00:00.123450Z"
        payload["source_digest"] = hashlib.sha256(
            canonical_json(
                {key: value for key, value in payload.items() if key != "source_digest"}
            ).encode()
        ).hexdigest()
    helper_path = Path(os.environ["BOOKING_REGISTER_PROTECTED_HELPER"])
    spec = importlib.util.spec_from_file_location("register42_protected", helper_path)
    helper = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(helper)
    private = json.loads(helper.read_protected(helper.SECRET))
    settings.ADS_BOOKING_REGISTER_CREDENTIAL = seal_credential(
        receiver_public_key(), {key: private[key] for key in ("reference", "role", "password")}
    )
    del private
    observed = {"replay": False, "rolled_back": False}

    class RollbackConnection:
        def __init__(self, **kwargs):
            self.connection = psycopg.connect(**kwargs)

        def __enter__(self):
            return self

        def execute(self, statement, params):
            if seed:
                from psycopg.types.json import Jsonb

                validate_ack(self.connection.execute(statement, [Jsonb(seed)]).fetchone()[0], seed)
            self.statement, self.params = statement, params
            return self.connection.execute(statement, params)

        def __exit__(self, kind, value, traceback):
            try:
                if kind is None:
                    duplicate = self.connection.execute(self.statement, self.params).fetchone()[0]
                    validate_ack(duplicate, payload)
                    observed["replay"] = duplicate["replayed"]
                self.connection.rollback()
                observed["rolled_back"] = True
            finally:
                self.connection.close()

    if case == "rejected_capture":
        with pytest.raises(RegisterRejectedError) as rejected:
            send_batch(payload, connector=RollbackConnection)
        assert rejected.value.rejection_code == "INGEST_CONSTRAINT_OR_TYPE_REJECTED"
        assert observed["rolled_back"]
        return
    result = send_batch(payload, connector=RollbackConnection)
    assert result["status"] == "committed" and not result["replayed"]
    assert observed == {"replay": True, "rolled_back": True}
