"""Physical-history validator for the frozen Root S07 receipt wire.

Frames come from the fixed authenticated Root receipt GET, never an HTTP caller.
The consumer commits returned append-only source_binding under source locks.
This pure module does not fetch data, write rows or authorize a provider attempt.
"""

import json
import re
from copy import deepcopy
from hashlib import sha256

from .message_receipts import verified_identity
from .morning07_attempt_candidate import HEADERS

KEYS = {
    "contract_version",
    "request_id",
    "attempts_claimed",
    "manager_basis",
    "automatic_basis",
    "proofs",
    "next_after_ordinal",
    "dispatch_allowed",
}


class Incomplete(ValueError):
    pass


def complete_known_failure(expectation):
    if (
        expectation is None
        or expectation.state != "failed"
        or expectation.attempts_claimed < 1
        or expectation.source_binding.get("morning_source_version") != "unified-morning-2"
    ):
        return False
    history = expectation.source_binding.get("s07_attempt_history", {})
    return bool(
        history.get("request_id") == expectation.request_id
        and history.get("prepare_ref") == expectation.prepare_ref
        and history.get("content_digest") == expectation.identity["content_digest"]
        and history.get("complete_through_ordinal") == expectation.attempts_claimed
        and history.get("current_state") == "known_failed"
        and history.get("any_delivered_or_read") is False
    )


def _physical(ref, rid, *, namespace="morning"):
    child = re.fullmatch(
        rf"backend19:{namespace}-physical:([1-9][0-9]*):([0-9a-f]{{64}})(?::(.+))?", ref
    )
    if child:
        return int(child[1]), child[2], bool(child[3])
    original = f"backend19:{namespace}-original:1:" + rid
    if ref == original or ref.startswith(original + ":"):
        return 1, "original:" + rid, ref != original
    raise ValueError("s07_physical_namespace_mismatch")


def merge(expectation, frames, *, now_epoch, website=False):
    """Retain all signed observations and actual claim totals before projection.

    Every scan restarts at0 and visits every physical ordinal; a prior cursor
    cannot conceal a late D/R observation on an earlier physical attempt.
    """
    identity = expectation.identity
    namespace, history_key, maximum = "morning", "s07_attempt_history", 32767
    if website:
        from .website_attempts import active

        if not active(expectation):
            raise ValueError("website_history_scope_required")
        namespace, history_key, maximum = "website", "website_attempt_history", 3
    elif identity.get("scenario") != "07" or identity.get("source_family") not in HEADERS:
        raise ValueError("s07_history_scope_required")
    binding = deepcopy(expectation.source_binding)
    if not website and binding.get("morning_source_version") != "unified-morning-2":
        raise ValueError("s07_no_historical_adoption")
    history = deepcopy(binding.get(history_key, {}))
    entries = history.setdefault("physical", {})
    seen, after, total = set(), 0, None
    for index, frame in enumerate(frames):
        p = frame["packet"]
        if (
            frame["after_ordinal"] != after
            or set(p) != KEYS
            or p["contract_version"] != f"yc19-{namespace}-receipt-history-1"
            or p["request_id"] != expectation.request_id
            or p["dispatch_allowed"] is not False
            or type(p["attempts_claimed"]) is not int
            or not 0 <= p["attempts_claimed"] <= maximum
            or not isinstance(p["proofs"], list)
            or len(p["proofs"]) > 40
        ):
            raise ValueError("s07_history_frame_mismatch")
        count = p["attempts_claimed"]
        if (
            count < expectation.attempts_claimed
            or count < history.get("complete_through_ordinal", 0)
            or (total is not None and count != total)
        ):
            raise Incomplete("receipt_scan_incomplete")
        total = count
        basis = p["automatic_basis"]
        if (
            not isinstance(p["manager_basis"], str)
            or not 1 <= len(p["manager_basis"]) <= 64
            or not isinstance(basis, dict)
            or set(basis)
            != {
                "contract_version",
                "request_id",
                "state",
                "basis",
                "total_attempts",
                "next_attempt_ordinal",
                "retry_not_before",
                "dispatch_allowed",
            }
            or basis["contract_version"] != f"yc19-{namespace}-attempt-basis-1"
            or basis["request_id"] != expectation.request_id
            or type(basis["total_attempts"]) is not int
            or basis["total_attempts"] != total
            or basis["dispatch_allowed"] is not False
        ):
            raise ValueError("s07_canonical_root_basis_required")
        page = set()
        for proof in p["proofs"]:
            if (
                verified_identity(proof, identity, expectation.request_id) != identity
                or proof.get("prepare_ref") != expectation.prepare_ref
                or proof.get("prepared_at_epoch") != expectation.prepared_at_epoch
                or proof.get("attempts_claimed") != total
                or proof.get("proof_stage") != "attempt_claimed"
            ):
                raise ValueError("s07_physical_binding_mismatch")
            ordinal, physical, signed = _physical(
                proof["receipt_evidence_ref"], expectation.request_id, namespace=namespace
            )
            if not after < ordinal <= total:
                raise ValueError("s07_physical_ordinal_mismatch")
            page.add(ordinal)
            row = entries.setdefault(str(ordinal), {"reference": physical, "observations": []})
            if row["reference"] != physical:
                raise ValueError("s07_physical_identity_conflict")
            state, observed = proof["state"], proof["observed_at_epoch"]
            pid, wamid = proof["provider_message_id"], proof["wamid"]
            if any(
                v is not None and (not isinstance(v, str) or len(v) > 512) for v in (pid, wamid)
            ):
                raise ValueError("s07_provider_identifier_invalid")
            for old in row["observations"]:
                if any(
                    old[k] and proof[k] and proof[k] != old[k]
                    for k in ("provider_message_id", "wamid")
                ):
                    raise ValueError("s07_same_physical_provider_conflict")
            success = state in {"sent", "delivered", "read"}
            known = success or state == "failed"
            if known and (
                type(observed) is not int
                or not expectation.prepared_at_epoch <= observed <= now_epoch + 30
                or (pid and (not signed or proof["provider_attempted"] is not True))
                or (success and (not signed or not pid or not wamid))
            ):
                raise ValueError("s07_signed_observation_required")
            if type(proof["delivered"]) is not bool or (proof["delivered"] is True) != (
                state in {"delivered", "read"}
            ):
                raise ValueError("s07_delivery_observation_mismatch")
            observation = {
                k: proof[k]
                for k in (
                    "state",
                    "observed_at_epoch",
                    "receipt_evidence_ref",
                    "provider_message_id",
                    "wamid",
                    "provider_attempted",
                    "delivered",
                )
            }
            if observation not in row["observations"]:
                row["observations"].append(observation)
        if len(page) > 10:
            raise ValueError("s07_history_page_limit")
        seen.update(page)
        cursor = p["next_after_ordinal"]
        if cursor is None:
            if index != len(frames) - 1:
                raise ValueError("s07_frames_after_end")
            after = total
        elif (
            type(cursor) is not int or not after < cursor < total or cursor != max(page, default=-1)
        ):
            raise Incomplete("receipt_scan_incomplete")
        else:
            after = cursor
    if total is None or after != total or seen != set(range(1, total + 1)):
        raise Incomplete("receipt_scan_incomplete")
    all_observations = [o for row in entries.values() for o in row["observations"]]
    any_dr = any(o["state"] in {"delivered", "read"} for o in all_observations)
    latest = [
        max(
            enumerate(row["observations"]),
            key=lambda pair: (pair[1]["observed_at_epoch"] or -1, pair[0]),
        )[1]
        for row in entries.values()
    ]
    logical = (
        "read"
        if any(o["state"] == "read" for o in all_observations)
        else "delivered"
        if any_dr
        else "sent"
        if any(o["state"] == "sent" for o in latest)
        else "known_failed"
        if latest and all(o["state"] == "failed" for o in latest)
        else "prepared"
        if total == 0
        else "unknown"
    )
    history.update(
        request_id=expectation.request_id,
        prepare_ref=expectation.prepare_ref,
        content_digest=identity["content_digest"],
        complete_through_ordinal=total,
        current_state=logical,
        any_delivered_or_read=any_dr,
        any_signed_sent=any(o["state"] == "sent" for o in all_observations),
    )
    if website:
        history["automatic_basis"] = deepcopy(basis)
    history["history_sha256"] = sha256(
        json.dumps(entries, sort_keys=True, separators=(",", ":")).encode()
    ).hexdigest()
    binding[history_key] = history
    return binding
