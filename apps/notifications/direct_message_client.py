"""Site -> existing Z3 interface. No Root or alternative sender fallback."""

import copy
import json

import httpx
from django.conf import settings
from django.views.decorators.debug import sensitive_variables

from .direct_message_api import unique
from .direct_message_auth import configured

ENDPOINT = "https://lsa25.app.n8n.cloud/webhook/site01-source-relay-v1"
PREVIEW = "yc20-direct-preview-1"
SOURCE_WAIT = "yc20-direct-source-wait-1"


class SourceProjectionPending(ValueError):
    """One authenticated initial07 execution stopped before any preparation."""

    def __init__(self, evidence):
        super().__init__("source_projection_pending")
        self.evidence = evidence


def source_wait(value, source, business_id, operation):
    return (
        operation == "submit"
        and source == "morning07"
        and isinstance(value, dict)
        and value
        == {
            "contract_version": SOURCE_WAIT,
            "source": "morning07",
            "business_id": str(business_id),
            "reason": "source_projection_pending",
            "claim_attempted": False,
            "provider_post_attempted": False,
        }
        and value["claim_attempted"] is False
        and value["provider_post_attempted"] is False
    )


@sensitive_variables()
def call(source, business_id, operation, *, client=None):
    if not configured():
        raise ValueError("direct_message_unconfigured")
    if source not in {"payment_request", "extension_checkout", "morning07", "guest_manual"} or (
        operation not in {"preview", "submit", "status", "manager_retry"}
    ):
        raise ValueError("direct_operation_invalid")
    expected = 202 if operation in {"submit", "manager_retry"} else 200
    body = {
        "contract_version": "site01-direct-n8n-1",
        "operation": operation,
        "source": source,
        "business_id": str(business_id),
    }
    headers = {"Authorization": "Bearer " + settings.N8N_WEBSITE_MESSAGE_KEY}
    limit = 10_000_000 if operation == "preview" else 1_000_000

    def request(remote):
        with remote.stream("POST", ENDPOINT, json=body, headers=headers) as response:
            raw = bytearray()
            for chunk in response.iter_bytes():
                raw.extend(chunk)
                if len(raw) > limit:
                    raise ValueError("direct_response_too_large")
        value = json.loads(raw, object_pairs_hook=unique)
        if response.status_code == 409 and source_wait(value, source, business_id, operation):
            raise SourceProjectionPending(value)
        if response.status_code != expected:
            raise ValueError("direct_transport_unavailable")
        return value

    if client is not None:
        return request(client)
    with httpx.Client(timeout=httpx.Timeout(35, connect=3), follow_redirects=False) as remote:
        return request(remote)


def preview_payload(value):
    if not isinstance(value, dict) or set(value) != {"preview", "attachment"}:
        raise ValueError("direct_preview_envelope_invalid")
    preview = copy.deepcopy(value["preview"])
    if not isinstance(preview, dict) or preview.get("contract_version") != PREVIEW:
        raise ValueError("direct_preview_version_invalid")
    media, attachment = preview.get("media"), value["attachment"]
    if media is None:
        if attachment is not None:
            raise ValueError("direct_preview_unexpected_attachment")
        return preview
    if (
        not isinstance(media, dict)
        or not isinstance(attachment, dict)
        or set(attachment) != {"media_type", "filename", "sha256", "data_base64"}
        or any(media.get(k) != attachment[k] for k in ("media_type", "filename", "sha256"))
        or ("content_base64" in media and media["content_base64"] != attachment["data_base64"])
    ):
        raise ValueError("direct_preview_attachment_mismatch")
    media["content_base64"] = attachment["data_base64"]
    return preview
