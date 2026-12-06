"""Dedicated EXECUTE-only Postgres writer; no shared platform credentials."""

import hashlib
import re
import ssl
import tempfile
from contextlib import contextmanager
from datetime import datetime
from pathlib import Path

import psycopg
from django.conf import settings
from psycopg.types.json import Jsonb

from .booking_register_payload import canonical_json

HOST = "aws-1-ap-south-1.pooler.supabase.com"
USER = "ads_booking_register_ingest.rsqgwepnowpnpealrzbn"
ACK_KEYS = frozenset(
    {
        "version",
        "status",
        "batch_id",
        "idempotency_key",
        "source_digest",
        "processed_count",
        "checkpoint_at",
        "replayed",
        "canonical_mappings",
    }
)


class RegisterTransportError(Exception):
    pass


class RegisterRejectedError(RegisterTransportError):
    """The atomic RPC explicitly rejected; this is not an unknown COMMIT."""

    def __init__(self, code):
        super().__init__("register_batch_rejected")
        self.rejection_code = code


@contextmanager
def _ca_bundle():
    path = None
    try:
        with tempfile.NamedTemporaryFile(
            mode="w", suffix=".pem", delete=False, encoding="ascii"
        ) as target:
            path = Path(target.name)
            target.write(
                "".join(
                    ssl.DER_cert_to_PEM_cert(c)
                    for c in ssl.create_default_context().get_ca_certs(binary_form=True)
                )
            )
            target.write(
                (Path(__file__).parent / "register_assets" / "supabase-root-ca.crt").read_text(
                    encoding="ascii"
                )
            )
        yield str(path)
    finally:
        if path:
            path.unlink(missing_ok=True)


def validate_ack(ack, payload):
    if (
        not isinstance(ack, dict)
        or set(ack) != ACK_KEYS
        or type(ack["version"]) is not int
        or ack["version"] != 1
        or ack["status"] != "committed"
        or any(ack[key] != payload[key] for key in ("batch_id", "idempotency_key", "source_digest"))
        or type(ack["processed_count"]) is not int
        or ack["processed_count"] != len(payload["records"])
        or type(ack["replayed"]) is not bool
        or not isinstance(ack["canonical_mappings"], list)
        or len(ack["canonical_mappings"]) != len(payload["records"])
    ):
        raise RegisterTransportError("register_ack_mismatch")
    try:
        received = datetime.fromisoformat(ack["checkpoint_at"].replace("Z", "+00:00"))
        expected = datetime.fromisoformat(payload["checkpoint_at"].replace("Z", "+00:00"))
        if received.tzinfo is None or received != expected:
            raise ValueError
    except (AttributeError, TypeError, ValueError):
        raise RegisterTransportError("register_ack_mismatch") from None
    for mapping, record in zip(ack["canonical_mappings"], payload["records"], strict=True):
        if (
            not isinstance(mapping, dict)
            or set(mapping) != {"proposed_source_record_id", "canonical_source_record_id"}
            or mapping["proposed_source_record_id"] != record["booking"]["source_record_id"]
            or not re.fullmatch(r"[0-9a-f]{64}", str(mapping["canonical_source_record_id"]))
        ):
            raise RegisterTransportError("register_ack_mismatch")


def send_batch(payload, *, connector=None):
    if settings.ADS_BOOKING_REGISTER_CREDENTIAL:
        from .booking_register_credential import open_credential

        try:
            password = open_credential(settings.ADS_BOOKING_REGISTER_CREDENTIAL)
        except ValueError:
            raise RegisterTransportError("register_credential_unavailable") from None
    else:
        password = settings.ADS_BOOKING_REGISTER_PASSWORD
    if not password:
        raise RegisterTransportError("register_writer_unconfigured")
    unsigned = {key: value for key, value in payload.items() if key != "source_digest"}
    if hashlib.sha256(canonical_json(unsigned).encode()).hexdigest() != payload["source_digest"]:
        raise RegisterTransportError("register_outbox_digest_mismatch")
    try:
        with _ca_bundle() as ca:
            with (connector or psycopg.connect)(
                host=HOST,
                port=5432,
                dbname="postgres",
                user=USER,
                password=password,
                sslmode="verify-full",
                sslrootcert=ca,
                connect_timeout=8,
                application_name="site01-booking-register",
                options="-c statement_timeout=30000 -c lock_timeout=5000",
            ) as connection:
                ack = connection.execute(
                    "SELECT ads_customer_data.ingest_google_ads_booking_batch_v1(%s)",
                    (Jsonb(payload),),
                ).fetchone()[0]
                validate_ack(ack, payload)
            # The context manager has now successfully COMMITTED, not just
            # returned the function's in-transaction 'committed' status.
            return ack
    except RegisterTransportError:
        raise
    except Exception as exc:
        primary = getattr(getattr(exc, "diag", None), "message_primary", "") or ""
        if (
            isinstance(exc, psycopg.Error)
            and exc.sqlstate == "22023"
            and re.fullmatch(r"INGEST_[A-Z_]+", primary)
        ):
            raise RegisterRejectedError(primary) from None
        # Password/connection details, data and provider error bodies stay private.
        raise RegisterTransportError("register_writer_unavailable") from None
