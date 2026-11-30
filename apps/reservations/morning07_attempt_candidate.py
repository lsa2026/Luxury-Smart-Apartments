"""Unconnected candidate for fresh S07 READ capabilities; never SEND authority.

No endpoint imports this module. A future caller must first authenticate/import
Root physical history and current Site facts. Tokens are request-local only.
"""

import re
from hashlib import sha256
from uuid import UUID

from django.core import signing

SALT = "reservations.morning07.attempt-read.v1"
PAYLOAD_CONTRACT = "site01-morning07-attempt-read-1"
RESPONSE_CONTRACT = "site01-morning07-read-authorization-1"
HEADERS = {
    "lsa07": "X-LSA-Morning07-Token",
    "lsa07_payment": "X-LSA-Morning07-Payment-Token",
    "lsa07_payment_link": "X-LSA-Morning07-Token",
    "lsa07_review": "X-LSA-Morning07-Token",
}
PAYLOAD_FIELDS = {
    "contract_version",
    "scenario",
    "source_family",
    "job_sha256",
    "request_id",
    "expectation_ref",
    "prepare_ref",
    "content_digest",
    "reservation_key",
    "dispatch_revision",
    "recipient_binding_sha256",
    "next_attempt_ordinal",
    "issued_at_epoch",
    "expires_at_epoch",
}


def _hex(value):
    return isinstance(value, str) and re.fullmatch(r"[0-9a-f]{64}", value) is not None


def _scope(expectation, facts, family):
    identity = expectation.identity
    if (
        family not in HEADERS
        or identity.get("scenario") != "07"
        or identity.get("source_family") != family
        or facts.get("scenario") != "07"
        or facts.get("current_source_verified") is not True
        or facts.get("domain_authorized") is not True
        or facts.get("dispatch_allowed") is not False
        or expectation.source_binding.get("morning_source_version") != "unified-morning-2"
        or expectation.state not in {"prepared", "failed"}
        or any(
            facts.get(k) != identity.get(k)
            for k in (
                "reservation_key",
                "reservation_revision",
                "recipient_ref",
                "job_sha256",
                "source_event_key",
                "source_message_type",
                "purpose",
            )
        )
    ):
        raise ValueError("s07_current_bound_read_required")
    key = identity["reservation_key"]
    if not key.startswith("morning07:"):
        raise ValueError("s07_reservation_scope_mismatch")
    UUID(key.removeprefix("morning07:"))
    if not all(
        _hex(x)
        for x in (identity["job_sha256"], identity["content_digest"], expectation.prepare_ref)
    ):
        raise ValueError("s07_binding_hash_required")
    return identity


def issue(expectation, facts, *, family, now_epoch, message_expires_at_epoch):
    """Issue only from an existing source-owned expectation and imported history.

    This helper does not fetch/trust a caller proof or adopt a previous attempt.
    The history gate is intentionally closed until the matching importer exists.
    """
    identity = _scope(expectation, facts, family)
    total = expectation.attempts_claimed
    if type(total) is not int or not 0 <= total < 32767:
        raise ValueError("s07_physical_count_invalid")
    if total == 0:
        if expectation.state != "prepared" or expectation.provider_message_id or expectation.wamid:
            raise ValueError("s07_initial_ack_not_pristine")
    else:
        history = expectation.source_binding.get("s07_attempt_history", {})
        if (
            expectation.state != "failed"
            or history.get("complete_through_ordinal") != total
            or history.get("current_state") != "known_failed"
            or history.get("any_delivered_or_read") is not False
            or history.get("request_id") != expectation.request_id
            or history.get("prepare_ref") != expectation.prepare_ref
            or history.get("content_digest") != identity["content_digest"]
        ):
            raise ValueError("s07_complete_known_failure_history_required")
    if type(now_epoch) is not int or type(message_expires_at_epoch) is not int:
        raise ValueError("s07_explicit_utc_clock_required")
    until = min(now_epoch + 120, message_expires_at_epoch)
    if until <= now_epoch:
        raise ValueError("s07_message_window_expired")
    payload = {
        "contract_version": PAYLOAD_CONTRACT,
        "scenario": "07",
        "source_family": family,
        "job_sha256": identity["job_sha256"],
        "request_id": expectation.request_id,
        "expectation_ref": str(expectation.expectation_ref),
        "prepare_ref": expectation.prepare_ref,
        "content_digest": identity["content_digest"],
        "reservation_key": identity["reservation_key"],
        "dispatch_revision": identity["reservation_revision"],
        "recipient_binding_sha256": sha256(
            (identity["reservation_key"] + ":" + facts["recipient_e164"]).encode()
        ).hexdigest(),
        "next_attempt_ordinal": total + 1,
        "issued_at_epoch": now_epoch,
        "expires_at_epoch": until,
    }
    token = signing.dumps(payload, salt=SALT, compress=False)
    return {
        "contract_version": RESPONSE_CONTRACT,
        **{
            k: payload[k]
            for k in (
                "source_family",
                "job_sha256",
                "request_id",
                "expectation_ref",
                "prepare_ref",
                "content_digest",
                "next_attempt_ordinal",
                "expires_at_epoch",
            )
        },
        "header": HEADERS[family],
        "capability": token,
        "dispatch_allowed": False,
    }


def read(token, *, family, job_sha256, now_epoch):
    """Cryptographic parse only; current domain/claim checks remain mandatory."""
    p = signing.loads(token, salt=SALT, max_age=120)
    if (
        not isinstance(p, dict)
        or set(p) != PAYLOAD_FIELDS
        or p["contract_version"] != PAYLOAD_CONTRACT
        or p["scenario"] != "07"
        or family not in HEADERS
        or p["source_family"] != family
        or p["job_sha256"] != job_sha256
        or not all(
            type(p[k]) is int
            for k in (
                "issued_at_epoch",
                "expires_at_epoch",
                "next_attempt_ordinal",
            )
        )
        or not p["issued_at_epoch"]
        <= now_epoch
        < p["expires_at_epoch"]
        <= p["issued_at_epoch"] + 120
        or not 1 <= p["next_attempt_ordinal"] <= 32767
    ):
        raise ValueError("s07_attempt_read_scope_invalid")
    return p
