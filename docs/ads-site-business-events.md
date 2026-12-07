# Site business evidence for the direct Hostaway receiver

Status: review candidate. No deployment or activation is implied by this document.

The owner accepted either verified Site payment/management receipt or verified
Hostaway recorded-paid evidence. Missing complete Site evidence is `unknown`,
not a payment claim. A current unresolved/refunded attempt, refund obligation,
invalid capture, cancellation, test or withdrawal cannot be cleared by fallback.
A verified modification-only capture does not establish the original purchase
time; the receiver must verify the original Hostaway paid ledger independently.

## Identity and evidence

The existing HostawayReservationOperation stores one immutable identity pin per
Site reservation, plus mutable delivery/revision state in ads_context. First
Hostaway creation can append its opaque ADS01 marker to the existing host note.
Existing prepared/attempted creation requests and historical identities are not
rewritten. No general Hostaway custom-field PUT writer remains: the approved
historic case changed provider status from new to modified, and is not repeated.

Site events use the fixed HTTPS endpoint:
https://rsqgwepnowpnpealrzbn.supabase.co/functions/v1/ads-hostaway-receiver/site-facts

The body contains only payload, key_id and signature_b64. Ed25519 covers the
actual payload version plus a newline and compact sorted UTF-8 JSON. The private
key remains in Site; the receiver has the pinned public key. No credentials,
guest contact data, invoice document or full provider payload is transmitted.

Bound v1 has a genuine decimal Hostaway ID. Pre-link v2 has null Hostaway ID,
the same Site alias/order, and no payment assertion. It remains private awaiting
link. Binding produces a higher v1 revision with the same identity; it cannot
create a second Purchase. The payload, amount/time rules and ACK7 contract are
validated locally. Existing twenty imported order IDs, original times and values
must be checked against the receiver's protected cohort before activation.

## Durability and recovery

Business saves persist a hint in the existing operation within the business
transaction. A narrowly scoped operation-save hook records the bound hint only
after a matching genuine CREATE/reconciliation operation becomes succeeded; the
earlier Reservation save while CREATE is in progress cannot be the final trigger.
Unknown CREATE and metadata-operation saves never enter that hook.
Rollback removes that hint; after commit, a bounded broker publish
wakes the existing worker. The full signed envelope/revision/digest/observation
time is persisted before HTTP and is reused exactly after timeout or lost ACK.
Newer business changes wait behind the pending envelope and then use a higher
revision. A single operation lease prevents parallel delivery ownership.

Only authenticated, matching ACK7 HTTP200 advances the acknowledged hint.
Accepted/duplicate means durable inbox acceptance, not financial qualification
or Google acceptance. Superseded/conflicting/invalid requests remain held for
review. Network/503/429/invalid-ACK outcomes retain the same pending envelope.

A Consumer bootstep publishes a one-shot pending-operation recovery task on each
actual Celery broker connection/reconnection. It uses the new live connection;
publication failure enters the consumer's existing connection retry path. This
works with no subsequent business save or unrelated task. Worker-ready and
ordinary-publication signals are supplemental only. Recovery reads operation
IDs, not Hostaway/financial history. There is no new beat scanner, service or
production worker. Test-only workers and Redis belong to isolated validation.
If a domain identity/projection cannot be persisted, it is logged as review
required; broker recovery cannot repair a missing/invalid domain identity.

## Reviewed activation and rollback

Both ADS_SITE_FACTS_ENABLED and ADS_HOSTAWAY_IDENTITY_ENABLED default false;
ADS_SITE_FACTS_URL defaults empty. Before enabling: freeze Source and receiver
heads, pass native PostgreSQL/real-HTTP peer and CI, verify protected twenty-row
parity, and obtain the 03/42 release/fence review. Production is unchanged until
that review and the coordinated single-producer handoff.

Deploy compatible code with the new flags closed. Configure only the fixed URL;
verify all three existing services use the intended head. The existing worker
build schema gate waits for migration0049 before starting the replacement; beat
remains dispatch-only. In the agreed window,
pause the Ads-only collector and resolve its exact durable outbox, acquire the
receiver producer fence, then enable business publication and the new-create pin
under that fence. Explicitly seed the reviewed cohort only as agreed; do not
scan or rewrite all historical operations. Validate inbox ACKs/revisions and
canonical identity counts before the receiver becomes the business producer.

Rollback disables the new publication flag and pauses the receiver business
producer. Preserve pending envelopes, revisions, canonical IDs, old collector
outbox/cursors/aliases and all financial evidence. Re-enable the old collector
only under the coordinated opposite producer fence; never run two business
writers or reset an uncertain request. Do not alter SMA, n8n, Google schedule,
conversion action, budgets, existing imports or the closed legacy CSV route.
