"""Scoped, committed PostgreSQL writes for Route 2 ownership and purchase evidence."""

import hashlib
from datetime import timedelta

import psycopg
from django.conf import settings
from django.utils.dateparse import parse_datetime
from django.views.decorators.debug import sensitive_variables
from psycopg.types.json import Jsonb

from .booking_register_transport import HOST, _ca_bundle

USER = "lsa42_admin_click_ingest.rsqgwepnowpnpealrzbn"
CLAIM_DOMAIN = "lsa42.route2.claim.v1"
CLAIM_SQL = """
WITH packet AS (
    SELECT %s::text AS site_alias,%s::text AS hostaway_alias,%s::text AS order_id
)
SELECT pg_catalog.jsonb_build_object(
    'v', 1, 'op', 'claim',
    'state', lsa42_click.claim_admin_order(site_alias,hostaway_alias,order_id),
    'request_digest', pg_catalog.encode(pg_catalog.sha256(pg_catalog.convert_to(
        pg_catalog.concat_ws(chr(10), 'lsa42.route2.claim.v1',site_alias,hostaway_alias,order_id),
        'UTF8')), 'hex')
)
FROM packet
"""
RESULTS = {"accepted", "replay", "no_match", "rejected", "suppressed", "already_exposed"}


def starts_at():
    try:
        stamp = parse_datetime(settings.ADS_WHATSAPP_PURCHASE_EXPORT_FROM)
    except ValueError:
        return None
    if stamp and stamp.utcoffset() == timedelta(0):
        return stamp
    return None


def configured():
    return bool(settings.ADS_WHATSAPP_PURCHASE_WRITER_PASSWORD and starts_at())


def _claim_result(row, scope):
    expected = hashlib.sha256("\n".join((CLAIM_DOMAIN, *scope)).encode()).hexdigest()
    result = row[0] if row and len(row) == 1 else None
    if not (
        isinstance(result, dict)
        and set(result) == {"v", "op", "state", "request_digest"}
        and type(result["v"]) is int
        and result["v"] == 1
        and result["op"] == "claim"
        and result["request_digest"] == expected
        and isinstance(result["state"], str)
        and result["state"] in RESULTS
    ):
        return "unavailable"
    return result["state"]


@sensitive_variables()
def send(kind, payload, *, connector=None):
    password = settings.ADS_WHATSAPP_PURCHASE_WRITER_PASSWORD
    if not password:
        return "unavailable"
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
                connect_timeout=4,
                application_name="site01-whatsapp-purchase",
                options="-c statement_timeout=5000 -c lock_timeout=2000",
            ) as connection:
                if kind == "claim":
                    scope = (payload["site_alias"], payload["hostaway_alias"], payload["order_id"])
                    row = connection.execute(CLAIM_SQL, scope).fetchone()
                elif kind == "attachment":
                    row = connection.execute(
                        "SELECT lsa42_click.receive_admin(%s)", (Jsonb(payload),)
                    ).fetchone()
                else:
                    raise ValueError("invalid_route2_writer_operation")
            # A connection-level COMMIT timeout is ambiguous. Only after
            # leaving the context may the source act on the receiver result.
            if kind == "claim":
                return _claim_result(row, scope)
            if row and len(row) == 1 and isinstance(row[0], str) and row[0] in RESULTS:
                return row[0]
    except (OSError, psycopg.Error):
        return "unavailable"
    return "unavailable"
