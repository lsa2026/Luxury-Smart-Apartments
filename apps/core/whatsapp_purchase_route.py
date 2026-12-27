"""Route 2 operations on the existing Site business event outbox."""

from django.conf import settings
from django.views.decorators.debug import sensitive_variables

from . import whatsapp_purchase_writer as writer
from .whatsapp_admin_purchase import admin_purchase
from .whatsapp_purchase_ownership import confirm_ownership, prepare_before_payment

CONTEXT = "whatsapp_purchase"


def after_facts_ack(operation, context, payload):
    route = context.get(CONTEXT)
    if route and route.get("legacy"):
        return False
    if route is None and (
        settings.ADS_WHATSAPP_CLICK_EXPORT_ENABLED
        and writer.configured()
        and payload["hostaway_id"]
        and payload["financial"]["state"] == "unknown"
    ):
        operation.ads_context = context
        order = prepare_before_payment(operation, starts_at=writer.starts_at())
        if order:
            route = {"order": order.claim_payload(), "claimed": False, "target": 0, "applied": 0}
            context[CONTEXT] = route
    if route and (
        route["target"]
        or payload["denied"]
        or payload["financial"]["state"] in {"verified", "refunded"}
    ):
        route["target"] = payload["revision"]
    return needs_outbox_work(context)


def needs_outbox_work(context):
    route = context.get(CONTEXT)
    return bool(route and (not route["claimed"] or route["target"] > route["applied"]))


def command(context):
    route = context.get(CONTEXT)
    if route is None:
        return None
    if not route["claimed"]:
        return "claim", route["order"]
    if route["target"] <= route["applied"] or context["acked_hint"] < context["hint_generation"]:
        return None
    revision = max(route.get("allocated", 0), route["target"] - 1) + 1
    route["allocated"] = revision
    return "attachment", revision


@sensitive_variables()
def transmit(kind, data, operation_id, lease):
    # Import here so the Site facts and route helpers share the single existing
    # claim without duplicating worker scheduling.
    from apps.reservations.models import HostawayReservationOperation

    operation = (
        HostawayReservationOperation.objects.filter(pk=operation_id)
        .select_related("reservation__property", "reservation__booking_intent__quote")
        .first()
    )
    if operation is None or operation.ads_context.get("lease") != lease:
        return "unavailable"
    if not writer.configured():
        return "unavailable"
    if kind == "claim":
        return writer.send(kind, data)
    route = operation.ads_context[CONTEXT]
    evidence = None
    withhold = dict(route["order"], state="blocked", revision=data)
    if settings.ADS_WHATSAPP_CLICK_EXPORT_ENABLED:
        try:
            evidence = admin_purchase(operation.reservation, starts_at=writer.starts_at())
        except ValueError:
            pass
    if evidence is None:
        return writer.send(kind, withhold)
    if (
        evidence.order_id != route["order"]["order_id"]
        or evidence.site_alias != route["order"]["site_alias"]
        or evidence.hostaway_alias != route["order"]["hostaway_alias"]
    ):
        return writer.send(kind, withhold)
    return writer.send(kind, evidence.receiver_payload(revision=data))


def save_ack(operation, context, kind, result):
    route = context[CONTEXT]
    if result in {"accepted", "replay"}:
        if kind == "claim":
            if not confirm_ownership(operation, route["order"]):
                return "whatsapp_purchase_ownership_conflict"
            route["claimed"] = True
        else:
            route["applied"] = route["target"]
        return ""
    if kind == "attachment" and result == "suppressed":
        route["applied"] = route["target"]
        return ""
    if kind == "claim" and result == "already_exposed":
        # The receiver explicitly found prior exposure before any route claim.
        # Do not assign a new sender to a purchase already in the old source.
        context[CONTEXT] = {"claimed": True, "target": 0, "applied": 0, "legacy": True}
        return ""
    return "whatsapp_purchase_" + result
