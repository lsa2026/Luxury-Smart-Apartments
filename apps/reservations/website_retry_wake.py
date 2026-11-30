"""Existing relay courier: one durable READ-only wake per eligible next ordinal."""

import httpx
from django.db import transaction
from django.utils import timezone
from django.views.decorators.debug import sensitive_variables

from . import website_attempts as attempts


def capture(expectation):
    capture_failure_notice(expectation)
    binding = expectation.source_binding
    wakes = binding.setdefault("website_retry_wakes", {})
    history = binding.get(attempts.HISTORY, {})
    basis = history.get("automatic_basis", {})
    total = expectation.attempts_claimed
    if not (
        attempts.active(expectation)
        and expectation.state == "failed"
        and 1 <= total < 3
        and history.get("any_signed_sent") is False
        and history.get("any_delivered_or_read") is False
        and history.get("current_state") == "known_failed"
        and basis.get("state") in {"ready", "waiting"}
        and basis.get("total_attempts") == total
        and basis.get("next_attempt_ordinal") == total + 1
    ):
        for wake in wakes.values():
            if wake["state"] == "pending":
                wake["state"] = "cancelled"
        binding["website_wake_pending"] = False
        return
    from django.utils.dateparse import parse_datetime

    try:
        fence = parse_datetime(basis["retry_not_before"])
    except (KeyError, ValueError, TypeError):
        fence = None
    observed = [
        o["observed_at_epoch"]
        for p in history["physical"].values()
        for o in p["observations"]
        if o["state"] == "failed"
    ]
    if not fence or not timezone.is_aware(fence) or not observed:
        binding["website_wake_pending"] = False
        return
    wake = wakes.setdefault(
        str(total + 1),
        {
            "contract_version": "site01-website-retry-wake-1",
            "next_attempt_ordinal": total + 1,
            "basis_history_sha256": history["history_sha256"],
            "not_before_epoch": max(int(fence.timestamp()), max(observed) + 5),
            "state": "pending",
        },
    )
    binding["website_wake_pending"] = wake["state"] == "pending"


@sensitive_variables()
def forward_due(*, client=None, limit=1):
    from . import message_source_relay as relay
    from .message_receipt_models import WebsiteMessageExpectation
    from .message_relay_models import WebsiteMessageRelay

    if not (attempts.enabled() and relay.enabled()):
        return 0
    notices = forward_failure_notices(client=client, limit=limit)
    if notices:
        return notices
    ids = list(
        WebsiteMessageExpectation.objects.filter(
            source_binding__website_wake_pending=True, relay__scenario__in=["01", "02"]
        )
        .order_by("pk")
        .values_list("pk", flat=True)[:30]
    )
    forwarded = 0
    for pk in ids:
        if forwarded >= min(max(limit, 0), 3):
            break
        pointer = WebsiteMessageExpectation.objects.get(pk=pk)
        with transaction.atomic():
            row = WebsiteMessageRelay.objects.select_for_update().get(pk=pointer.relay_id)
            prior = WebsiteMessageExpectation.objects.select_for_update().get(pk=pk)
            ordinal = prior.attempts_claimed + 1
            wake = prior.source_binding.get("website_retry_wakes", {}).get(str(ordinal))
            if not wake or wake["state"] != "pending":
                continue
            now = int(timezone.now().timestamp())
            if now < wake["not_before_epoch"]:
                continue
            try:
                pair = relay.current_event(row)
                if not pair:
                    raise ValueError("website_wake_source_changed")
                auth = attempts.issue(prior, pair[1], now_epoch=now)
            except (ValueError, TypeError, KeyError):
                wake["state"] = "cancelled"
                prior.source_binding["website_wake_pending"] = False
                prior.save(update_fields=["source_binding"])
                continue
            wake.update(state="forwarding", forwarded_at_epoch=now)
            prior.source_binding["website_wake_pending"] = False
            prior.save(update_fields=["source_binding"])
            envelope = {
                "contract_version": "site01-source-relay-2",
                "relay_ref": str(row.pk),
                "scenario": row.scenario,
                "source_kind": "payment_request" if row.scenario == "01" else "extension_checkout",
                "source_event_id": str(row.event_id),
                "source_event_key": pair[1]["source_event_key"],
                "source_occurred_at": row.source_occurred_at.isoformat(),
                "job_sha256": row.job_sha256,
                "source_message_type": row.message_type,
                "reservation_revision": row.revision,
                "not_before": row.not_before.isoformat(),
                "expires_at": row.expires_at.isoformat(),
            }
            rid = prior.request_id
        state = "unknown"
        try:
            if client is None:
                with httpx.Client(
                    timeout=httpx.Timeout(40, connect=5), follow_redirects=False
                ) as remote:
                    reply = remote.post(
                        relay.RELAY_URL,
                        json=envelope,
                        headers={relay.READ_HEADER: auth["capability"]},
                    )
            else:
                reply = client.post(
                    relay.RELAY_URL, json=envelope, headers={relay.READ_HEADER: auth["capability"]}
                )
            body = reply.json() if reply.status_code in {200, 202} else {}
            if (
                body.get("contract_version") == "site01-source-relay-ack-2"
                and body.get("relay_ref") == str(row.pk)
                and body.get("job_sha256") == row.job_sha256
                and body.get("request_id") == rid
                and body.get("accepted") is True
                and body.get("status") in {"bound", "delivered"}
            ):
                state = "forwarded"
        except Exception:
            pass  # Keep unknown durable. Never log tokens, IDs, bodies or provider errors.
        with transaction.atomic():
            saved = WebsiteMessageExpectation.objects.select_for_update().get(pk=pk)
            current = saved.source_binding["website_retry_wakes"][str(ordinal)]
            if current["state"] == "forwarding":
                current["state"] = state
                saved.save(update_fields=["source_binding"])
        forwarded += 1
    return forwarded


def failure_notice_needed(expectation):
    """A source-only hint. Source20 must independently verify canonical evidence."""
    if not attempts.active(expectation):
        return False
    h = expectation.source_binding.get(attempts.HISTORY, {})
    if h.get("complete_through_ordinal") != expectation.attempts_claimed:
        return False
    if expectation.attempts_claimed == 3 and h.get("current_state") == "known_failed":
        return True
    for physical in h.get("physical", {}).values():
        observations = physical.get("observations", [])
        sent = [o for o in observations if o["state"] == "sent"]
        failed = [o for o in observations if o["state"] == "failed"]
        if any(f["observed_at_epoch"] >= s["observed_at_epoch"] for f in failed for s in sent):
            return True
    return False


def capture_failure_notice(expectation):
    binding = expectation.source_binding
    prior = binding.get("website_failure_followup")
    if not failure_notice_needed(expectation):
        if prior and prior["state"] == "pending":
            prior["state"] = "cancelled"
            binding["website_notice_pending"] = False
        return
    if prior is None:
        prior = binding["website_failure_followup"] = {
            "contract_version": "yc20-website-failure-followup-1",
            "state": "pending",
            "basis_history_sha256": binding[attempts.HISTORY]["history_sha256"],
        }
    # Never rearm an already attempted/unknown notification wake.
    binding["website_notice_pending"] = prior["state"] == "pending"


@sensitive_variables()
def forward_failure_notices(*, client=None, limit=1):
    """POST only the two-field advisory, without a READ cap or carrier call."""
    from . import message_source_relay as relay
    from .message_receipt_models import WebsiteMessageExpectation
    from .message_relay_models import WebsiteMessageRelay

    if not (attempts.enabled() and relay.enabled()):
        return 0
    ids = list(
        WebsiteMessageExpectation.objects.filter(
            source_binding__website_notice_pending=True, relay__scenario__in=["01", "02"]
        )
        .order_by("pk")
        .values_list("pk", flat=True)[:30]
    )
    forwarded = 0
    for pk in ids:
        if forwarded >= min(max(limit, 0), 3):
            break
        pointer = WebsiteMessageExpectation.objects.get(pk=pk)
        with transaction.atomic():
            WebsiteMessageRelay.objects.select_for_update().get(pk=pointer.relay_id)
            saved = WebsiteMessageExpectation.objects.select_for_update().get(pk=pk)
            wake = saved.source_binding.get("website_failure_followup")
            if not wake or wake["state"] != "pending":
                continue
            if not failure_notice_needed(saved):
                wake["state"] = "cancelled"
                saved.source_binding["website_notice_pending"] = False
                saved.save(update_fields=["source_binding"])
                continue
            wake.update(state="forwarding", forwarded_at_epoch=int(timezone.now().timestamp()))
            saved.source_binding["website_notice_pending"] = False
            saved.save(update_fields=["source_binding"])
            body = {
                "contract_version": "yc20-website-failure-followup-1",
                "request_id": saved.request_id,
            }
        state = "wake_unknown"
        try:
            if client is None:
                with httpx.Client(
                    timeout=httpx.Timeout(40, connect=5), follow_redirects=False
                ) as remote:
                    reply = remote.post(relay.RELAY_URL, json=body)
            else:
                reply = client.post(relay.RELAY_URL, json=body)
            if reply.status_code == 202:
                ack = reply.json()
                if (
                    ack
                    == {
                        "contract_version": "yc20-website-failure-followup-ack-1",
                        "request_id": body["request_id"],
                        "accepted": True,
                        "dispatch_allowed": False,
                    }
                    and type(ack.get("accepted")) is bool
                    and type(ack.get("dispatch_allowed")) is bool
                ):
                    state = "wake_accepted"
            elif 400 <= reply.status_code < 500:
                state = "wake_rejected"
        except Exception:
            pass  # Unknown is durable; never fall back to another sender.
        with transaction.atomic():
            saved = WebsiteMessageExpectation.objects.select_for_update().get(pk=pk)
            wake = saved.source_binding["website_failure_followup"]
            if wake["state"] == "forwarding":
                wake["state"] = state
                saved.save(update_fields=["source_binding"])
        forwarded += 1
    return forwarded
