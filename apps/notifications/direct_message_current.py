"""Current Site business facts for Z3; no Root fetch, proof, capability or ACK.

Source13 is a business snapshot, never standalone SEND authority.
"""

import copy
import hashlib
from uuid import UUID

from django.db import transaction
from django.utils import timezone
from django.utils.dateparse import parse_datetime

from . import direct_message_ownership as owner
from .direct_message_codec import sha

VERSION = "yc20-direct-source-1"
SOURCES = {
    "payment_request": ("01", "lsa01_payment_request"),
    "extension_checkout": ("02", "lsa_ext_checkout"),
    "morning07": ("07", "lsa07"),
    "guest_manual": ("manual", "guest_manual"),
}


def packet(
    source,
    business_id,
    *,
    state="not_found",
    reason="source_not_found",
    facts=None,
    context=None,
    source_ref=None,
    revision=None,
):
    scenario, family = SOURCES[source]
    facts = copy.deepcopy(facts or {})
    facts.pop("receipt_expectation", None)
    context = copy.deepcopy(context or {})
    if facts and source == "morning07":
        kind = facts.get("source_message_type", "")
        family = (
            "lsa07_review"
            if kind.startswith("review_followup_")
            else "lsa07_payment_link"
            if kind == "payment_link"
            else "lsa07_payment"
            if kind == "payment_success"
            else "lsa07"
        )
    if facts and source != "guest_manual":
        facts["source_family"] = family
        context["source_family"] = family
    locator = {"scenario": scenario, "family": family, "source_ref": source_ref or business_id}
    now = timezone.now()
    return {
        "contract_version": VERSION,
        "source_locator": locator,
        "state": state,
        "reason": reason,
        "source_revision": revision,
        "source_evidence_ref": "site01-direct-current-1:"
        + sha(
            {
                "business_id": business_id,
                "source": source,
                "revision": revision,
                "identity": {
                    key: facts.get(key)
                    for key in (
                        "job_sha256",
                        "source_event_key",
                        "reservation_key",
                        "reservation_revision",
                        "recipient_ref",
                        "semantic_key",
                        "not_before",
                        "expires_at",
                        "financial_identity",
                        "source_binding_sha256",
                        "recipient_epoch",
                    )
                },
                "manual_fingerprint": facts.get("packet", {}).get("source_fingerprint"),
                "context": context,
            }
        ),
        "recipient_e164": facts.get("recipient_e164"),
        "not_before": facts.get("not_before"),
        "expires_at": facts.get("expires_at"),
        "facts": facts,
        "context": context,
        "manager_admission": None,
        "checked_at": now.isoformat(),
    }


def current(source, business_id):
    business_id = str(UUID(str(business_id)))
    if source not in SOURCES:
        raise ValueError("direct_source_unknown")
    if source == "guest_manual":
        return manual(business_id)
    from apps.reservations.message_relay_models import WebsiteMessageRelay

    with transaction.atomic():
        row = WebsiteMessageRelay.objects.select_for_update().filter(pk=business_id).first()
        if not row:
            return packet(source, business_id)
        if not owner.authorize(row, source):
            return packet(
                source,
                business_id,
                state="blocked",
                reason="direct_owner_or_pause",
                source_ref=row.job_sha256,
                revision=row.revision,
            )
        from apps.reservations.message_receipt_models import WebsiteMessageExpectation

        if WebsiteMessageExpectation.objects.filter(relay=row).exists():
            raise ValueError("direct_legacy_binding_present")
        if source == "payment_request":
            from apps.payments.payment_request_source import facts_for_row

            _, facts = facts_for_row(row, direct=True)
            # This payment-request slot has one immutable recipient binding.
            # facts_for_row rechecks the financial fingerprint and pinned
            # recipient hash; a contact change invalidates this slot instead
            # of advancing its recipient in place. Delivery sequence/retries
            # therefore do not create another recipient generation.
            facts["recipient_generation"] = 1
            context = facts.get("template_context", {})
        elif source == "extension_checkout":
            from apps.reservations.extension_checkout_source_v2 import facts_for_row

            _, facts = facts_for_row(row, direct=True)
            context = {
                k: facts[k]
                for k in (
                    "source_family",
                    "scenario",
                    "job_sha256",
                    "reservation_key",
                    "reservation_revision",
                    "recipient_ref",
                    "source_event_key",
                    "source_message_type",
                    "purpose",
                    "language",
                    "not_before",
                    "expires_at",
                )
            }
            context.update(
                values=facts["variables"],
                preflight_status="ready",
                source_context_ref="site01-direct-extension-checkout-1:" + row.job_sha256,
                recipient_binding_sha256=hashlib.sha256(
                    (facts["reservation_key"] + ":" + facts["recipient_e164"]).encode()
                ).hexdigest(),
            )
        else:
            from apps.reservations.morning07_direct_current import facts_for_row

            facts, context = facts_for_row(row)
        facts["source_relay_ref"] = str(row.pk)
        # This asserts only the absence of a LEGACY binding on this new,
        # source-owned relay. n8n's own physical ledger remains the sole authority
        # for current accepted/unknown/sent attempts, including lost callbacks.
        facts["legacy_state"] = "not_attempted"
        facts["legacy_not_attempted"] = True
        now = timezone.now()
        due = parse_datetime(facts["not_before"])
        end = parse_datetime(facts["expires_at"])
        if end is None or end <= now:
            state, reason = "not_needed", "message_expired"
        elif due and due > now:
            state, reason = "not_due", "not_due"
        elif facts.get("domain_authorized") is not True:
            state, reason = "blocked", "current_business_unverified"
        else:
            state, reason = "ready", "current_business_verified"
        return packet(
            source,
            business_id,
            state=state,
            reason=reason,
            facts=facts,
            context=context,
            source_ref=row.job_sha256,
            revision=row.revision,
        )


def manual(business_id):
    from apps.notifications import manual_guest_source as source
    from apps.notifications.models import ManualGuestMessage

    # Hostaway/current action validation may use existing source HTTP; never
    # keep a Site transaction open while invoking the transport or a callback.
    row = ManualGuestMessage.objects.select_related("requested_by").filter(pk=business_id).first()
    if not row:
        return packet("guest_manual", business_id)
    if not owner.authorize(row, "guest_manual"):
        return packet("guest_manual", business_id, state="blocked", reason="direct_owner_or_pause")
    document = source.document(row, direct=True)
    basis = document["packet"]
    reviewed = copy.deepcopy(row.preview) if row.confirmed_at else None
    if reviewed and isinstance(reviewed.get("media"), dict):
        # The reviewed descriptor participates in preview_ref. Private bytes
        # remain in the Site preview; the transport ledger stores no file data.
        reviewed["media"].pop("content_base64", None)
    facts = {
        "contract_version": "site01-direct-manual-facts-1",
        "packet": basis,
        "authorization": document["authorization"],
        "action_state": document["action_state"],
        "reviewed_preview": reviewed,
        "delivery_channel": source.delivery_channel(row),
        "recipient_email": document.get("recipient_email"),
        "recipient_e164": document["recipient_e164"],
        "not_before": basis["not_before"],
        "expires_at": basis["expires_at"],
    }
    context = {k: basis[k] for k in ("language", "purpose", "template_ref", "values")}
    return packet(
        "guest_manual",
        business_id,
        state="ready",
        reason="current_manual_action",
        facts=facts,
        context=context,
        source_ref=business_id,
        revision=basis["source_fingerprint"],
    )
