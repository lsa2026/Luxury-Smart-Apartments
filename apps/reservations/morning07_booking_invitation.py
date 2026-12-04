"""One nonfinancial invitation for a new marked Morning07 booking."""

from urllib.parse import urlsplit

from django.conf import settings
from django.core.exceptions import ValidationError
from django.utils import timezone

from apps.loyalty import invitation_registry as registry
from apps.loyalty.invitation_api import ready
from apps.loyalty.models import JoinInvitation

from .morning07_source_update import MARKER


def event_key(stay, slot):
    return f"morning07:{stay.pk}:booking-created-invitation-v2:{slot.pk}"


def matches(row, stay, slot):
    return all(
        (
            row.channel == "ycloud",
            row.origin == "website",
            row.source == "morning07",
            row.reservation_key == f"morning07:{stay.pk}",
            row.event_key == registry.keyed("website:morning07:" + event_key(stay, slot)),
            row.phone == registry.normalize_phone(stay.guest_phone),
            row.email.casefold() == stay.guest_email.casefold(),
            row.language == stay.guest_language,
        )
    )


def enrich(result, stay, slot, prior, *, direct_binding=None):
    from .models import Morning07PaymentDelivery
    from .website_loyalty_source_v2 import binding

    result.update(domain_authorized=False, loyalty_source_eligible=False)
    key = f"morning07:{stay.pk}"
    phone = registry.normalize_phone(stay.guest_phone)
    row = JoinInvitation.objects.filter(reservation_key=key).first()
    if (
        not ready()
        or result["consent"]["revoked"] is True
        or registry.member_exists(phone, stay.guest_email)
        or registry.competing(key, phone, stay.guest_email, exclude_id=row.pk if row else None)
        or registry.legacy_exists(key, phone, stay.guest_email)
        or Morning07PaymentDelivery.objects.filter(
            event__stay=stay, message_type="loyalty_invitation"
        )
        .exclude(state="queued")
        .exists()
        or row
        and not matches(row, stay, slot)
    ):
        return
    result["loyalty_source_eligible"] = True
    if row is None:
        return
    unused = row.state == "claimed" and not row.dispatched_at and row.expires_at > timezone.now()
    own = bool(
        prior
        and row.dispatched_at
        and all(prior.source_binding.get(k) == v for k, v in binding(row, prior).items())
    )
    if direct_binding is not None:
        own = bool(row.dispatched_at and direct_binding.get("invitation_id") == str(row.pk))
    if not unused and not own:
        return
    url = settings.SITE_BASE_URL.rstrip("/") + "/my-bookings/rewards/"
    parsed = urlsplit(url)
    if parsed.scheme != "https" or not parsed.hostname or parsed.username or parsed.password:
        return
    result.update(
        domain_authorized=True,
        source_owner_family="website",
        variables={
            "guest_name": result["trusted_render_variables"]["guest_name"],
            "loyalty_url": url,
        },
        loyalty_identity={
            "invitation_id": str(row.pk),
            "provider_reference": row.provider_reference,
            "generation": row.generation,
            "invitation_claim_expires_at": row.expires_at.isoformat(),
            "loyalty_url_expires_at": None,
        },
    )


def prepare(row):
    from apps.notifications.direct_message_ownership import owns

    from . import morning07_core_v2 as core
    from .message_receipt_models import WebsiteMessageExpectation
    from .models import MorningStay

    if WebsiteMessageExpectation.objects.filter(relay=row).exists():
        return
    stay = MorningStay.objects.select_related("property").get(pk=row.stay_id)
    facts = core.facts(
        stay,
        row.job_sha256,
        direct_binding=row.direct_transport if owns(row, "morning07") else None,
    )
    if not facts or facts.get("loyalty_source_eligible") is not True:
        return
    slot = stay.communication_events.get(pk=row.event_id)
    registry.claim(
        key=f"morning07:{stay.pk}",
        phone=registry.normalize_phone(stay.guest_phone),
        email=stay.guest_email,
        customer_id=None,
        language=stay.guest_language,
        event_id=event_key(stay, slot),
        source="morning07",
        origin="website",
        channel="ycloud",
    )


def validate_direct_permit(invitation, relay, phone):
    from apps.notifications.direct_message_ownership import authorize

    from . import morning07_core_v2 as core
    from .models import MorningStay

    stay = MorningStay.objects.select_for_update().select_related("property").get(pk=relay.stay_id)
    facts = core.facts(stay, relay.job_sha256, direct_binding=relay.direct_transport)
    if (
        not authorize(relay, "morning07")
        or relay.financial
        or relay.message_type != "loyalty_invitation"
        or not facts
        or not facts.get("domain_authorized")
        or facts.get("recipient_e164") != phone
        or facts.get("loyalty_identity", {}).get("invitation_id") != str(invitation.pk)
        or relay.direct_transport.get("invitation_id") != str(invitation.pk)
    ):
        raise ValidationError("direct_invitation_source_unverified")


def consume_direct(relay):
    invitation = JoinInvitation.objects.select_for_update().get(
        pk=relay.direct_transport["invitation_id"]
    )
    return registry.consume(invitation, phone=invitation.phone, direct_source_relay=relay)


def project_direct_receipt(relay, result, provider_id):
    """Project signed direct history onto the same once-per-booking Registry."""
    invitation = (
        JoinInvitation.objects.select_for_update()
        .filter(pk=relay.direct_transport.get("invitation_id"))
        .first()
    )
    if (
        not invitation
        or invitation.reservation_key != f"morning07:{relay.stay_id}"
        or invitation.channel != "ycloud"
        or not invitation.dispatched_at
        or result["total_attempts"] < 1
    ):
        return False
    state = (
        "read"
        if result["read"]
        else "delivered"
        if result["delivered"]
        else "accepted"
        if result["send_success"]
        else "failed"
        if result["state"] in {"known_failed", "exhausted"}
        else "unknown"
    )
    # HTTP acceptance alone stays unknown. Historical signed success is not
    # erased by a later failure; full physical chronology remains on the relay.
    registry.record(
        invitation, state, invitation.provider_id or provider_id if result["send_success"] else ""
    )
    return True


def validate(invitation, expectation, phone):
    from . import morning07_core_v2 as core
    from .message_receipt_models import WebsiteMessageExpectation
    from .website_loyalty_source_v2 import binding

    current = WebsiteMessageExpectation.objects.select_for_update().get(pk=expectation.pk)
    stored = JoinInvitation.objects.select_for_update().get(pk=invitation.pk)
    row = current.relay
    pair = core.facts_for_row(row)
    facts = pair[1] if pair else {}
    stay = pair[0].stay if pair else None
    if stay:
        from copy import copy

        snapshot = stay.communication_events.get(pk=facts["render_source_event_id"])
        stay = copy(stay)
        stay.guest_email = snapshot.payload["guest_email"]
        stay.guest_language = snapshot.payload["guest_language"]
    if (
        current.source_binding != expectation.source_binding
        or current.source_binding
        != {
            "morning_source_version": MARKER,
            "render_source_event_id": facts.get("render_source_event_id"),
        }
        or current.attempts_claimed != 0
        or current.state != "prepared"
        or current.provider_message_id
        or current.wamid
        or row.state != "forwarding"
        or row.financial
        or row.scenario != "07"
        or row.message_type != "loyalty_invitation"
        or facts.get("domain_authorized") is not True
        or current.identity.get("source_family") != "lsa07"
        or not stay
        or not matches(invitation, stay, pair[0])
        or invitation.state != "claimed"
        or invitation.dispatched_at
        or invitation.phone != phone
        or stored.state != "claimed"
        or stored.dispatched_at
        or binding(stored, current) != binding(invitation, current)
        or facts.get("loyalty_identity", {}).get("invitation_id") != str(invitation.pk)
        or any(
            current.identity.get(k) != facts.get(k)
            for k in (
                "reservation_key",
                "reservation_revision",
                "recipient_ref",
                "purpose",
                "source_event_key",
                "source_message_type",
                "job_sha256",
            )
        )
    ):
        raise ValidationError("morning_booking_invitation_not_verified")


def consume(expectation):
    from .website_loyalty_source_v2 import binding

    row = expectation.relay
    invitation = JoinInvitation.objects.select_for_update().get(
        reservation_key=f"morning07:{row.stay_id}"
    )
    if (
        registry.consume(
            invitation,
            phone=invitation.phone,
            website_message_expectation=expectation,
        )
        != "eligible"
    ):
        raise ValidationError("morning_booking_invitation_not_eligible")
    expectation.source_binding = {**expectation.source_binding, **binding(invitation, expectation)}
    expectation.save(update_fields=["source_binding"])


def project_receipt(expectation):
    from .website_loyalty_source_v2 import binding

    saved = expectation.source_binding
    invitation = (
        JoinInvitation.objects.select_for_update().filter(pk=saved.get("invitation_id")).first()
    )
    if (
        not invitation
        or saved.get("morning_source_version") != MARKER
        or expectation.identity.get("source_family") != "lsa07"
        or expectation.relay.scenario != "07"
        or expectation.relay.financial
        or not invitation.dispatched_at
        or not expectation.provider_message_id
        or expectation.attempts_claimed < 1
        or expectation.state not in {"accepted", "sent", "delivered", "read"}
        or any(saved.get(k) != v for k, v in binding(invitation, expectation).items())
        or expectation.state in {"sent", "delivered", "read"}
        and not expectation.receipt_evidence_ref
    ):
        return False
    # Physical identifiers remain in source history. The shared Registry keeps
    # its first provider receipt when a later child proves logical delivery.
    registry.record(
        invitation,
        "accepted" if expectation.state == "sent" else expectation.state,
        invitation.provider_id or expectation.provider_message_id,
    )
    return True
