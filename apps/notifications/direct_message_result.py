"""Frozen result15/history14 importer; no network or SEND decision."""

import copy
import re

from .direct_message_codec import HEX
from .direct_message_codec import text as _text
from .direct_message_codec import timestamp as _time

VERSION = "yc20-direct-result-1"
KEYS = {
    "contract_version",
    "request_id",
    "attempt_ref",
    "state",
    "reason",
    "total_attempts",
    "next_action_at",
    "send_success",
    "delivered",
    "read",
    "provider_code",
    "evidence_ref",
    "business_id",
    "content_sha256",
    "history",
}
PHYSICAL = {
    "ordinal",
    "attempt_ref",
    "external_id",
    "state",
    "created_at",
    "post_started_at",
    "http_status",
    "provider_id",
    "wamid",
    "provider_code",
    "failure_kind",
    "known_prepost_failure",
    "evidence_ref",
    "observations",
}
OBSERVATION = {"event_key", "status", "observed_at_epoch", "provider_code"}
STATES = {
    "queued",
    "sending",
    "accepted",
    "sent",
    "delivered",
    "read",
    "known_failed",
    "unknown",
    "blocked",
    "exhausted",
}


def _code(value):
    return value is None or (
        isinstance(value, str) and re.fullmatch(r"[A-Za-z0-9_.:-]{1,64}", value)
    )


def observations(history):
    return [o for physical in history for o in physical["observations"]]


def validate(value, business_id, *, historical=False):
    if (
        not isinstance(value, dict)
        or set(value) != KEYS
        or value["contract_version"] != VERSION
        or value["business_id"] != str(business_id)
        or not _text(value["request_id"])
        or value["state"] not in STATES
        or not _text(value["reason"])
        or (value["attempt_ref"] is not None and not _text(value["attempt_ref"]))
        or (value["evidence_ref"] is not None and not _text(value["evidence_ref"]))
        or not isinstance(value["content_sha256"], str)
        or not HEX.fullmatch(value["content_sha256"])
        or type(value["total_attempts"]) is not int
        or value["total_attempts"] < 0
        or not isinstance(value["history"], list)
        or len(value["history"]) != value["total_attempts"]
        or any(type(value[k]) is not bool for k in ("send_success", "delivered", "read"))
        or not _code(value["provider_code"])
    ):
        raise ValueError("direct_result_invalid")
    if value["next_action_at"] is not None:
        _time(value["next_action_at"])
    seen_attempts, seen_events = set(), set()
    previous_ordinal = 0
    for ordinal, physical in enumerate(value["history"], 1):
        if (
            not isinstance(physical, dict)
            or set(physical) != PHYSICAL
            or type(physical["ordinal"]) is not int
            or (
                physical["ordinal"] <= previous_ordinal
                if historical
                else physical["ordinal"] != ordinal
            )
            or not _text(physical["attempt_ref"])
            or not _text(physical["external_id"])
            or physical["attempt_ref"] in seen_attempts
            or physical["state"] not in {"held", "sending", "accepted", "rejected", "uncertain"}
            or type(physical["known_prepost_failure"]) is not bool
            or physical["failure_kind"]
            not in {None, "provider_rejected", "provider_reported_failed", "known_prepost_failure"}
            or not _code(physical["provider_code"])
            or not isinstance(physical["observations"], list)
            or any(
                v is not None and not _text(v)
                for v in (physical["provider_id"], physical["wamid"], physical["evidence_ref"])
            )
        ):
            raise ValueError("direct_physical_invalid")
        previous_ordinal = physical["ordinal"]
        if physical["http_status"] is not None and (
            type(physical["http_status"]) is not int or not 100 <= physical["http_status"] <= 599
        ):
            raise ValueError("direct_http_status_invalid")
        _time(physical["created_at"])
        if physical["post_started_at"] is not None:
            _time(physical["post_started_at"])
        if physical["known_prepost_failure"] and (
            physical["failure_kind"] != "known_prepost_failure"
            or physical["post_started_at"] is not None
            or not physical["evidence_ref"]
        ):
            raise ValueError("direct_prepost_evidence_invalid")
        seen_attempts.add(physical["attempt_ref"])
        for event in physical["observations"]:
            if (
                not isinstance(event, dict)
                or set(event) != OBSERVATION
                or not isinstance(event["event_key"], str)
                or not HEX.fullmatch(event["event_key"])
                or event["event_key"] in seen_events
                or event["status"] not in {"sent", "delivered", "read", "failed"}
                or type(event["observed_at_epoch"]) is not int
                or event["observed_at_epoch"] < 0
                or not _code(event["provider_code"])
            ):
                raise ValueError("direct_observation_invalid")
            seen_events.add(event["event_key"])
    statuses = {o["status"] for o in observations(value["history"])}
    if (
        value["send_success"] != bool(statuses & {"sent", "delivered", "read"})
        or value["delivered"] != bool(statuses & {"delivered", "read"})
        or value["read"] != ("read" in statuses)
    ):
        raise ValueError("direct_success_evidence_mismatch")
    if (
        value["state"] == "sent"
        and not value["send_success"]
        or value["state"] == "delivered"
        and not value["delivered"]
        or value["state"] == "read"
        and not value["read"]
    ):
        raise ValueError("direct_success_evidence_mismatch")
    return copy.deepcopy(value)


def merge(previous, incoming, business_id, *, historical=False):
    result = validate(incoming, business_id, historical=historical)
    if not previous:
        return result
    previous = validate(previous, business_id, historical=historical)
    if any(previous[k] != result[k] for k in ("request_id", "business_id", "content_sha256")):
        raise ValueError("direct_binding_changed")
    physical = {p["ordinal"]: copy.deepcopy(p) for p in previous["history"]}
    for row in result["history"]:
        old = physical.get(row["ordinal"])
        if not old:
            physical[row["ordinal"]] = row
            continue
        for key in (
            "attempt_ref",
            "external_id",
            "created_at",
            "provider_id",
            "wamid",
            "post_started_at",
            "http_status",
        ):
            if old[key] is not None and row[key] is not None and old[key] != row[key]:
                raise ValueError("direct_physical_binding_changed")
            if row[key] is None:
                row[key] = old[key]
        events = {o["event_key"]: o for o in old["observations"]}
        for event in row["observations"]:
            if event["event_key"] in events and events[event["event_key"]] != event:
                raise ValueError("direct_observation_changed")
            events[event["event_key"]] = event
        row["observations"] = sorted(
            events.values(), key=lambda o: (o["observed_at_epoch"], o["event_key"])
        )
        physical[row["ordinal"]] = row
    if previous["total_attempts"] > result["total_attempts"]:
        result = previous
    result["history"] = [physical[key] for key in sorted(physical)]
    result["total_attempts"] = len(result["history"])
    obs = observations(result["history"])
    statuses = {o["status"] for o in obs}
    result.update(
        send_success=bool(statuses & {"sent", "delivered", "read"}),
        delivered=bool(statuses & {"delivered", "read"}),
        read="read" in statuses,
    )
    if result["read"]:
        result["state"] = "read"
    elif result["delivered"]:
        result["state"] = "delivered"
    elif obs:
        latest = max(obs, key=lambda o: (o["observed_at_epoch"], o["status"] == "failed"))
        latest_ordinal = max(p["ordinal"] for p in result["history"] if latest in p["observations"])
        if latest_ordinal == result["history"][-1]["ordinal"]:
            result["state"] = (
                "sent"
                if latest["status"] == "sent"
                else ("exhausted" if result["state"] == "exhausted" else "known_failed")
            )
    return validate(result, business_id, historical=historical)
