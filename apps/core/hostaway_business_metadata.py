"""Read-only verification helpers for approved historical case001.

No transport entrypoint or Hostaway mutation remains in the application.
"""

import hashlib
import json

FIELD_NAME = "lsa_ads_business_facts_v1"


def canonical(value):
    return json.dumps(value, sort_keys=True, ensure_ascii=False, separators=(",", ":"), default=str)


def digest(value):
    return hashlib.sha256(canonical(value).encode()).hexdigest()


def non_owned_hash(document, field_id):
    values = {
        k: v
        for k, v in document["result"].items()
        if k
        not in {
            "updatedOn",
            "latestActivityOn",
            "modifiedOn",
            "customFieldValues",
        }
    }
    values["customFieldValues"] = sorted(
        [
            item
            for item in document["result"].get("customFieldValues", [])
            if str(item.get("customFieldId")) != str(field_id)
        ],
        key=lambda item: str(item.get("customFieldId")),
    )
    return digest(values)


def _field_ready(client, field_id):
    payload = client._get_json("/reservations/customFields", params=[])
    fields = payload.get("result") if isinstance(payload, dict) else None
    if not isinstance(fields, list):
        raise ValueError("business_metadata_definition_unverified")
    matches = [f for f in fields if str(f.get("id")) == str(field_id)]
    if len(matches) != 1 or not (
        matches[0].get("name") == FIELD_NAME
        and matches[0].get("objectType") == "reservation"
        and matches[0].get("type") == "textarea"
        and matches[0].get("isPublic") in (False, 0)
    ):
        raise ValueError("business_metadata_definition_unverified")
