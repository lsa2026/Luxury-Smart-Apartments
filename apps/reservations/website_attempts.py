"""Closed compatibility for existing payment/terminal-checkout physical attempts.

Only current new source journals can opt in. READ never grants SEND. Immutable
payment binding is retained separately from append-only evidence in the same JSON.
"""

import json
import re
from hashlib import sha256
from math import ceil

from django.conf import settings
from django.core import signing
from django.db import transaction
from django.utils import timezone
from django.utils.dateparse import parse_datetime
from django.views.decorators.debug import sensitive_variables

from .morning07_history_candidate import Incomplete as Incomplete
from .morning07_history_candidate import merge

VERSION = "unified-website-2"
MARKER = "shared_website_source_version"
HISTORY = "website_attempt_history"
PRIVATE_KEYS = {
    "n8n_historical",
    MARKER,
    HISTORY,
    "website_retry_wakes",
    "website_wake_pending",
    "website_failure_followup",
    "website_notice_pending",
}
SALT = "reservations.website.attempt-read.v1"
PAYLOAD_CONTRACT = "site01-website-attempt-read-1"
RESPONSE_CONTRACT = "site01-website-read-authorization-1"
SCOPES = {
    "lsa01_payment_request": ("01", "X-LSA-Payment-Request-Token"),
    "lsa_ext_checkout": ("02", "X-LSA-Extension-Token"),
}


def enabled():
    return bool(getattr(settings, "MESSAGE_SHARED_WEBSITE_ATTEMPTS_ENABLED", False))


def active(expectation):
    return bool(
        expectation
        and expectation.identity.get("source_family") in SCOPES
        and expectation.identity.get("scenario") == SCOPES[expectation.identity["source_family"]][0]
        and expectation.source_binding.get(MARKER) == VERSION
    )


def selected(row, *, initial=False):
    """A closed future-only selector; an adopted row never falls back on pause."""
    from .message_receipt_models import WebsiteMessageExpectation

    prior = WebsiteMessageExpectation.objects.filter(relay=row).first()
    if prior and not initial:
        return active(prior)
    try:
        cutover = parse_datetime(
            getattr(settings, "MESSAGE_SHARED_WEBSITE_ATTEMPTS_CUTOVER_AT", "")
        )
    except (TypeError, ValueError):
        return False
    return bool(
        enabled()
        and cutover
        and timezone.is_aware(cutover)
        and row.scenario in {"01", "02"}
        and cutover <= row.source_occurred_at <= row.created_at <= timezone.now()
        and row.state in {"pending", "forwarding"}
        and not row.request_id
    )


def mark_facts(row, facts):
    if selected(row):
        facts[MARKER] = VERSION
        # This original Site resource binds exactly one immutable recipient;
        # changing a booking contact never invents a new resource/generation.
        facts["recipient_generation"] = 1
        facts["source_evidence_ref"] = (
            "site01-website-attempt-source-1:"
            + sha256(
                json.dumps(
                    [
                        facts["scenario"],
                        facts["job_sha256"],
                        facts["source_event_key"],
                        facts["reservation_key"],
                        facts["reservation_revision"],
                        facts["recipient_ref"],
                        facts["semantic_key"],
                        1,
                        facts.get("source_binding_sha256") or facts.get("chain_fingerprint"),
                    ],
                    ensure_ascii=False,
                    separators=(",", ":"),
                ).encode()
            ).hexdigest()
        )
    return facts


def immutable_binding(expectation):
    if not active(expectation):
        return expectation.source_binding
    return {k: v for k, v in expectation.source_binding.items() if k not in PRIVATE_KEYS}


def attach(expectation, facts):
    if facts.get(MARKER) == VERSION and selected(expectation.relay, initial=True):
        if expectation.attempts_claimed or expectation.provider_message_id or expectation.wamid:
            raise ValueError("website_initial_ack_not_pristine")
        expectation.source_binding[MARKER] = VERSION
        expectation.save(update_fields=["source_binding"])


def bound_profile(row):
    from .message_receipt_models import WebsiteMessageExpectation

    prior = WebsiteMessageExpectation.objects.filter(relay=row).first()
    return prior if active(prior) else None


def bound_current(row):
    """Identity/current finance are verified by callers; this only selects scope."""
    prior = bound_profile(row)
    return bool(
        enabled()
        and prior
        and (prior.request_id == row.request_id or not row.request_id and row.state == "forwarding")
    )


def _identity(expectation, facts, family):
    identity = expectation.identity
    if (
        not active(expectation)
        or family != identity["source_family"]
        or facts.get(MARKER) != VERSION
        or facts.get("scenario") != identity["scenario"]
        or facts.get("recipient_generation") != 1
        or facts.get("source_owner_family") != "website"
        or facts.get("current_source_verified") is not True
        or facts.get("domain_authorized") is not True
        or facts.get("dispatch_allowed") is not False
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
                "language",
            )
        )
        or family == "lsa01_payment_request"
        and (
            facts.get("financial_conditions_verified") is not True
            or facts.get("source_binding_sha256") != expectation.relay.source_binding_sha256
        )
    ):
        raise ValueError("website_current_bound_read_required")
    if any(
        not re.fullmatch(r"[0-9a-f]{64}", value or "")
        for value in (identity["job_sha256"], identity["content_digest"], expectation.prepare_ref)
    ):
        raise ValueError("website_binding_hash_required")
    return identity


def canonical_failure(expectation):
    """Authenticated Root basis, distinct from a signed provider observation."""
    if not active(expectation):
        return False
    total = expectation.attempts_claimed
    h = expectation.source_binding.get(HISTORY, {})
    b = h.get("automatic_basis", {})
    return bool(
        1 <= total <= 3
        and h.get("complete_through_ordinal") == total
        and h.get("any_signed_sent") is False
        and h.get("any_delivered_or_read") is False
        and b.get("contract_version") == "yc19-website-attempt-basis-1"
        and b.get("request_id") == expectation.request_id
        and b.get("total_attempts") == total
        and b.get("state") in {"ready", "waiting", "exhausted"}
        and b.get("dispatch_allowed") is False
        and (
            b.get("basis") in {"known_failure", "known_prepost_failure"}
            or b.get("basis") == "known_failed"
            and h.get("current_state") == "known_failed"
        )
    )


def retry_not_before(expectation):
    if not canonical_failure(expectation) or expectation.attempts_claimed >= 3:
        return None
    h = expectation.source_binding[HISTORY]
    b = h["automatic_basis"]
    if (
        b["state"] not in {"ready", "waiting"}
        or b.get("next_attempt_ordinal") != expectation.attempts_claimed + 1
    ):
        return None
    try:
        fence = parse_datetime(b["retry_not_before"])
    except (TypeError, ValueError, KeyError):
        return None
    failures = [
        o["observed_at_epoch"]
        for row in h["physical"].values()
        for o in row["observations"]
        if o["state"] == "failed"
    ]
    # Root owns the five-second clock for known HTTP/prePOST failure without
    # a provider event. Do not invent a signed observation for that outcome.
    lower = max(failures) + 5 if failures else expectation.prepared_at_epoch + 5
    return (
        ceil(fence.timestamp())
        if fence and timezone.is_aware(fence) and int(fence.timestamp()) >= lower
        else None
    )


def automatic_ready(expectation, now_epoch):
    if not active(expectation) or not 0 <= expectation.attempts_claimed < 3:
        return False
    total = expectation.attempts_claimed
    history = expectation.source_binding.get(HISTORY, {})
    basis = history.get("automatic_basis", {})
    if (
        history.get("complete_through_ordinal") != total
        or history.get("any_signed_sent") is not False
        or history.get("any_delivered_or_read") is not False
        or basis.get("state") not in {"ready", "waiting"}
        or basis.get("total_attempts") != total
        or basis.get("next_attempt_ordinal") != total + 1
        or basis.get("dispatch_allowed") is not False
    ):
        return False
    if total == 0:
        return expectation.state == "prepared" and history.get("current_state") == "prepared"
    fence = retry_not_before(expectation)
    return fence is not None and fence <= now_epoch


def issue(expectation, facts, *, now_epoch):
    from .morning07_attempt_candidate import PAYLOAD_FIELDS

    family = expectation.identity["source_family"]
    identity = _identity(expectation, facts, family)
    if not enabled() or not automatic_ready(expectation, now_epoch):
        raise ValueError("website_canonical_automatic_basis_required")
    end = parse_datetime(facts["expires_at"])
    due = parse_datetime(facts["not_before"])
    if not due or not end or not int(due.timestamp()) <= now_epoch < int(end.timestamp()):
        raise ValueError("website_message_window_expired")
    p = {
        "contract_version": PAYLOAD_CONTRACT,
        "scenario": identity["scenario"],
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
        "next_attempt_ordinal": expectation.attempts_claimed + 1,
        "issued_at_epoch": now_epoch,
        "expires_at_epoch": min(now_epoch + 120, int(end.timestamp())),
    }
    assert set(p) == PAYLOAD_FIELDS
    return {
        "contract_version": RESPONSE_CONTRACT,
        **{
            k: p[k]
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
        "header": SCOPES[family][1],
        "capability": signing.dumps(p, salt=SALT, compress=False),
        "dispatch_allowed": False,
    }


def import_frames(expectation, frames):
    if not active(expectation):
        raise ValueError("website_physical_scope_required")
    binding = merge(expectation, frames, now_epoch=int(timezone.now().timestamp()), website=True)
    history = binding[HISTORY]
    state = history["current_state"]
    observations = [o for row in history["physical"].values() for o in row["observations"]]
    candidates = [
        o for o in observations if o["state"] == ("failed" if state == "known_failed" else state)
    ] or observations
    selected = max(
        enumerate(candidates),
        key=lambda pair: (pair[1]["observed_at_epoch"] or -1, pair[0]),
        default=(-1, {}),
    )[1]
    expectation.source_binding = binding
    expectation.attempts_claimed = history["complete_through_ordinal"]
    expectation.state = {"known_failed": "failed", "unknown": "uncertain"}.get(state, state)
    expectation.provider_message_id = selected.get("provider_message_id") or ""
    expectation.wamid = selected.get("wamid") or ""
    expectation.receipt_evidence_ref = selected.get("receipt_evidence_ref") or ""
    expectation.observed_at_epoch = selected.get("observed_at_epoch")
    from .website_retry_wake import capture

    capture(expectation)
    expectation.save(
        update_fields=[
            "source_binding",
            "attempts_claimed",
            "state",
            "provider_message_id",
            "wamid",
            "receipt_evidence_ref",
            "observed_at_epoch",
        ]
    )
    from apps.payments.payment_request_source import project_receipt

    if expectation.attempts_claimed:
        project_receipt(expectation)
    return expectation.state


@sensitive_variables()
def refresh(request_id, capability, *, frames=None):
    from .message_receipt_models import WebsiteMessageExpectation
    from .message_relay_models import WebsiteMessageRelay
    from .message_source_relay import current_event
    from .morning07_attempt_http import scan

    if frames is None:
        frames = scan(request_id, capability)
    with transaction.atomic():
        pointer = WebsiteMessageExpectation.objects.get(pk=request_id)
        row = WebsiteMessageRelay.objects.select_for_update().get(pk=pointer.relay_id)
        prior = WebsiteMessageExpectation.objects.select_for_update().get(pk=request_id)
        import_frames(prior, frames)
        pair = current_event(row)
        if not pair:
            return None
        try:
            return issue(prior, pair[1], now_epoch=int(timezone.now().timestamp()))
        except (KeyError, ValueError):
            return None


@sensitive_variables()
def read_source(capability, *, family, locator):
    from .message_receipt_models import WebsiteMessageExpectation
    from .message_source_relay import current_event
    from .morning07_attempt_candidate import PAYLOAD_FIELDS

    try:
        p = signing.loads(capability, salt=SALT, max_age=120)
    except signing.BadSignature:
        return None
    now = int(timezone.now().timestamp())
    if (
        not isinstance(p, dict)
        or set(p) != PAYLOAD_FIELDS
        or family not in SCOPES
        or p["contract_version"] != PAYLOAD_CONTRACT
        or p["scenario"] != SCOPES[family][0]
        or p["source_family"] != family
        or p["job_sha256"] != locator
        or any(
            type(p[k]) is not int
            for k in ("issued_at_epoch", "expires_at_epoch", "next_attempt_ordinal")
        )
        or not 1 <= p["next_attempt_ordinal"] <= 3
        or not p["issued_at_epoch"] <= now < p["expires_at_epoch"] <= p["issued_at_epoch"] + 120
        or not enabled()
    ):
        raise ValueError("website_attempt_read_scope_invalid")
    with transaction.atomic():
        prior = WebsiteMessageExpectation.objects.select_related("relay").get(
            pk=p["request_id"], expectation_ref=p["expectation_ref"]
        )
        history = prior.source_binding.get(HISTORY, {})
        rows = (
            history.get("physical", {})
            .get(str(p["next_attempt_ordinal"]), {})
            .get("observations", [])
        )
        last = rows[-1] if rows else {}
        owned_read = (
            prior.attempts_claimed == p["next_attempt_ordinal"]
            and prior.state == "uncertain"
            and last.get("state") == "sending"
            and not last.get("provider_message_id")
            and not last.get("wamid")
            and history.get("any_signed_sent") is False
            and history.get("any_delivered_or_read") is False
        )
        if (
            not active(prior)
            or prior.identity["source_family"] != family
            or prior.prepare_ref != p["prepare_ref"]
            or prior.identity["content_digest"] != p["content_digest"]
            or prior.attempts_claimed + 1 != p["next_attempt_ordinal"]
            and not owned_read
        ):
            raise ValueError("website_read_binding_mismatch")
        pair = current_event(prior.relay)
        if not pair:
            raise ValueError("website_current_source_changed")
        facts = pair[1]
        _identity(prior, facts, family)
        if any(
            (
                facts["reservation_key"] != p["reservation_key"],
                facts["reservation_revision"] != p["dispatch_revision"],
                sha256(
                    (facts["reservation_key"] + ":" + facts["recipient_e164"]).encode()
                ).hexdigest()
                != p["recipient_binding_sha256"],
            )
        ):
            raise ValueError("website_current_recipient_changed")
        if not owned_read and not automatic_ready(prior, now):
            raise ValueError("website_current_automatic_basis_blocked")
        return {**facts, "attempt_read_scope": p}
