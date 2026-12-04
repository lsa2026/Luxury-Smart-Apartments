"""S07 business reader for a direct-owned relay; no Root transport state."""

from django.utils import timezone

from . import morning07_core_v2 as core
from . import morning07_resources_v2 as resources
from . import website_financial_source_v2 as financial
from .message_source_authorization import scoped_facts
from .models import MorningStay


def facts_for_row(row):
    stay = MorningStay.objects.select_for_update().select_related("property").get(pk=row.stay_id)
    if not core.owns(stay):
        raise ValueError("old_morning_source_not_adopted")
    binding = row.direct_transport
    if row.message_type in core.SLOTS:
        facts = core.facts(stay, row.job_sha256, direct_binding=binding)
        event = stay.communication_events.get(pk=row.event_id)
        if facts:
            facts["variables"] = (
                facts.get("variables")
                if row.message_type == "loyalty_invitation"
                else core.variables(event, facts)
            )
    elif row.message_type == "payment_link":
        facts = financial.payment_link_source(row.event_id, "07", direct_binding=binding)
    elif row.financial and row.message_type == "payment_success":
        facts = financial.payment_confirmation_source(row.event_id, "07", direct_binding=binding)
    elif row.message_type == "reminder_checkout":
        facts = resources.checkout_facts(stay.pk, row.job_sha256, direct_binding=binding)
    elif row.message_type.startswith("review_followup_"):
        from .morning07_review_v2 import facts_for_row as review_facts

        _, facts = review_facts(row, direct_binding=binding)
    elif row.message_type == "source_update":
        from .morning07_source_update import read_facts

        event = stay.latest_communication_event()
        facts = read_facts(stay, event, row.job_sha256)
    else:
        raise ValueError("morning_message_kind_unknown")
    if (
        not facts
        or facts.get("available") is False
        or any(
            (
                facts.get("job_sha256") != row.job_sha256,
                facts.get("source_message_type") != row.message_type,
                facts.get("reservation_revision") != row.revision,
                facts.get("not_before") != row.not_before.isoformat(),
                facts.get("expires_at") != row.expires_at.isoformat(),
                facts.get("source_occurred_at") != row.source_occurred_at.isoformat(),
            )
        )
    ):
        raise ValueError("morning_source_identity_changed")
    pin = facts.get("render_source_event_id")
    if pin and not binding.get("render_source_event_id"):
        binding["render_source_event_id"] = pin
        binding["render_at_epoch"] = int(timezone.now().timestamp())
        row.save(update_fields=["direct_transport", "updated_at"])
    if row.message_type == "loyalty_invitation" and facts.get("loyalty_identity"):
        invitation_id = facts["loyalty_identity"]["invitation_id"]
        if binding.get("invitation_id") not in {None, invitation_id}:
            raise ValueError("morning_invitation_changed")
        binding["invitation_id"] = invitation_id
        row.save(update_fields=["direct_transport", "updated_at"])
    context = facts.get("template_context")
    if not context:
        keys = (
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
        context = {key: facts[key] for key in keys}
        context.update(
            source_family="lsa07",
            values=facts.get("variables") or {},
            preflight_status="ready",
            source_context_ref="site01-direct-morning-1:" + row.job_sha256,
            render_source_event_id=facts.get("render_source_event_id"),
            recipient_binding_sha256=core.source.sha(
                facts["reservation_key"] + ":" + facts["recipient_e164"]
            ),
        )
    return scoped_facts(facts), context
