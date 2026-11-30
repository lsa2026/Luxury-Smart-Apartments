"""One durable wake per S07 physical ordinal, over the existing relay worker.

A wake grants READ only. Root still owns automatic basis/claim/owns/prePOST.
No receipt capability, READ token or guest payload is stored in this journal.
"""

import httpx
from django.conf import settings
from django.utils import timezone
from django.utils.dateparse import parse_datetime
from django.views.decorators.debug import sensitive_variables


def eligible(expectation):
    from .morning07_attempt_http import active

    history = expectation.source_binding.get("s07_attempt_history", {})
    return bool(
        active(expectation)
        and expectation.state == "failed"
        and 1 <= expectation.attempts_claimed < 3
        and history.get("complete_through_ordinal") == expectation.attempts_claimed
        and history.get("current_state") == "known_failed"
        and history.get("any_signed_sent") is False
        and history.get("any_delivered_or_read") is False
    )


def capture(expectation):
    """Called under the authenticated receipt import's source/expectation locks."""
    binding = expectation.source_binding
    wakes = binding.setdefault("s07_retry_wakes", {})
    if not eligible(expectation):
        for wake in wakes.values():
            if wake["state"] == "pending":
                wake["state"] = "cancelled"
        binding["s07_wake_pending"] = False
        return
    ordinal = expectation.attempts_claimed + 1
    key = str(ordinal)
    if key not in wakes:
        history = binding["s07_attempt_history"]
        observed = [
            o["observed_at_epoch"]
            for physical in history["physical"].values()
            for o in physical["observations"]
            if o["state"] == "failed" and type(o.get("observed_at_epoch")) is int
        ]
        if not observed:
            binding["s07_wake_pending"] = False
            return
        wakes[key] = {
            "contract_version": "site01-morning07-retry-wake-1",
            "next_attempt_ordinal": ordinal,
            "basis_history_sha256": history["history_sha256"],
            "not_before_epoch": max(observed) + 5,
            "state": "pending",
        }
    # Repeated callbacks never reopen a forwarded, unknown or cancelled wake.
    binding["s07_wake_pending"] = wakes[key]["state"] == "pending"


@sensitive_variables()
def forward_due(*, client=None, limit=1):
    from . import message_source_relay as relay
    from .message_receipt_models import WebsiteMessageExpectation
    from .morning07_attempt_candidate import issue
    from .website_loyalty_source_v2 import source_lock

    if not (
        relay.enabled()
        and settings.MORNING07_N8N_ENABLED
        and getattr(settings, "MESSAGE_RECEIPTS_ENABLED", False)
        and getattr(settings, "MESSAGE_SOURCE_AUTH_ENABLED", False)
        and getattr(settings, "MESSAGE_SOURCE_V2_ENABLED", False)
    ):
        return 0
    forwarded = 0
    ids = list(
        WebsiteMessageExpectation.objects.filter(
            source_binding__s07_wake_pending=True, relay__scenario="07"
        )
        .order_by("pk")
        .values_list("pk", flat=True)[:30]
    )
    for pk in ids:
        if forwarded >= min(max(limit, 0), 3):
            break
        pointer = WebsiteMessageExpectation.objects.select_related("relay").get(pk=pk)
        with source_lock(is_loyalty=pointer.relay.message_type == "loyalty_invitation"):
            row = relay.WebsiteMessageRelay.objects.select_for_update().get(pk=pointer.relay_id)
            expectation = WebsiteMessageExpectation.objects.select_for_update().get(pk=pk)
            ordinal = expectation.attempts_claimed + 1
            wake = expectation.source_binding.get("s07_retry_wakes", {}).get(str(ordinal))
            if not wake or wake["state"] != "pending":
                continue
            now = int(timezone.now().timestamp())
            if now < wake["not_before_epoch"]:
                continue
            try:
                pair = relay.current_event(row) if eligible(expectation) else None
                if pair is None:
                    raise ValueError("s07_wake_source_changed")
                _, facts = pair
                auth = issue(
                    expectation,
                    facts,
                    family=expectation.identity["source_family"],
                    now_epoch=now,
                    message_expires_at_epoch=int(parse_datetime(facts["expires_at"]).timestamp()),
                )
            except (ValueError, TypeError, KeyError):
                wake["state"] = "cancelled"
                expectation.source_binding["s07_wake_pending"] = False
                expectation.save(update_fields=["source_binding"])
                continue
            # Separate durable fence; accepted relay/history are never reset.
            wake.update(state="forwarding", forwarded_at_epoch=now)
            expectation.source_binding["s07_wake_pending"] = False
            expectation.save(update_fields=["source_binding"])
            envelope = {
                "contract_version": "site01-source-relay-2",
                "relay_ref": str(row.pk),
                "scenario": "07",
                "source_kind": "review"
                if row.message_type.startswith("review_followup_")
                else "payment_link"
                if row.message_type == "payment_link"
                else "payment"
                if row.financial
                else "core",
                "source_event_id": str(row.event_id),
                "source_event_key": facts["source_event_key"],
                "source_occurred_at": row.source_occurred_at.isoformat(),
                "job_sha256": row.job_sha256,
                "source_message_type": row.message_type,
                "reservation_revision": row.revision,
                "not_before": row.not_before.isoformat(),
                "expires_at": row.expires_at.isoformat(),
            }
            rid = expectation.request_id
        state = "unknown"
        try:
            if client is None:
                with httpx.Client(
                    timeout=httpx.Timeout(40, connect=5), follow_redirects=False
                ) as remote:
                    reply = remote.post(
                        relay.V2_RELAY_URLS["07"],
                        json=envelope,
                        headers={relay.READ_HEADER: auth["capability"]},
                    )
            else:
                reply = client.post(
                    relay.V2_RELAY_URLS["07"],
                    json=envelope,
                    headers={relay.READ_HEADER: auth["capability"]},
                )
            body = reply.json() if reply.status_code in {200, 202} else {}
            if (
                isinstance(body, dict)
                and body.get("contract_version") == "site01-source-relay-ack-2"
                and body.get("relay_ref") == str(row.pk)
                and body.get("job_sha256") == row.job_sha256
                and body.get("request_id") == rid
                and body.get("accepted") is True
                and body.get("status") in {"bound", "delivered"}
            ):
                state = "forwarded"
        except Exception:
            pass  # No headers, tokens, provider errors or bodies in diagnostics.
        with source_lock(is_loyalty=row.message_type == "loyalty_invitation"):
            saved = WebsiteMessageExpectation.objects.select_for_update().get(pk=pk)
            prior = saved.source_binding["s07_retry_wakes"][str(ordinal)]
            if prior["state"] == "forwarding":
                prior["state"] = state
                saved.save(update_fields=["source_binding"])
        forwarded += 1
    return forwarded
