"""Future explicit measurement release; default closed, never creates receipts."""

from copy import deepcopy

from django.conf import settings

from .hostaway_paid_purchase import apply_release_policy
from .models import MarketingEventReceipt
from .paid_feed_models import CONTROL_KEY, PaidPurchaseControl, PaidPurchaseIdentity
from .paid_source_identity import canonical_purchase_fence, freeze_source_identity


def release_current_identity(candidate, *, local=None):
    """Called only after the existing worker freshly validates Site/Hostaway.

    Release requires both the future runtime switch and the existing private
    dated publication policy. It does not open the CSV or contact Google.
    """
    if not settings.ADS_BOOKING_REGISTER_IDENTITY_RELEASE_ENABLED:
        return None
    if not candidate.get("financial_verified") or candidate.get("record_state") != "purchase":
        return None
    control = PaidPurchaseControl.objects.filter(pk=CONTROL_KEY).first()
    if not control:
        return None
    row = deepcopy(candidate)
    if local:
        row["_identity_owner"] = "website"
        if row["order_id"].startswith("ha-"):
            # No card request/capture: retain the ordinary Site sender identity.
            row["order_id"] = MarketingEventReceipt.reference_hmac(local.public_reference)
    apply_release_policy(row, control)
    with canonical_purchase_fence(row["_hostaway_id"]) as key:
        freeze_source_identity(row, control)
        return PaidPurchaseIdentity.objects.filter(pk=key).first()
