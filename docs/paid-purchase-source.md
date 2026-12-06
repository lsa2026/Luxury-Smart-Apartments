# Private booking register and Purchase source

The existing Site worker reads the five Riyadh properties and writes the minimal
booking register to `ads_customer_data.google_ads_booking_purchases` in the
existing Supabase project. No names, raw contacts, booking references, charge
objects, payment operations, guest sends or Google uploads are produced.
Supabase is the register; Site retains only its existing purchase identity fence,
and a technical cursor/dirty queue/durable pending batch in PaidPurchaseControl.

## Coverage and delivery

`ADS_BOOKING_REGISTER_ENABLED` is closed by default. When enabled, the existing
`site-paid-purchase-source` beat entry dispatches its existing Celery task every
60 seconds. After-commit booking/payment/consent changes mark the same durable
queue and enqueue that task. Broker/write failure never rolls back a booking or
payment. The existing worker/queues/concurrency remain unchanged.

All scoped Site reservations, including those without Hostaway or a verified
payment yet, are stored privately as record-only/withheld. Local history resumes
by creation time and UUID, without a global 100/500-row cutoff. Direct/admin
Hostaway history resumes per property using afterId, with full charge pagination
per reservation. Each remote count/identity/scope must be consistent; changed
counts restart the unfinished property and incomplete reads cannot advance it.
Completed/checked-out stays are not cancellations. Hourly reconciliation uses
the same cursor/task; each run is bounded to 480 seconds and five batches of
at most20 records. Cursors continue on the next task rather than truncate data.

Each exact pending envelope is saved before network delivery. The dedicated
EXECUTE-only RPC, TLS verify-full, digest and ordered canonical mappings are
verified. Source advances only after successful connection COMMIT. An unknown
COMMIT retries the identical batch/idempotency key/digest. New dirty versions
arriving during delivery survive acknowledgment. Supabase resolves Site/Hostaway
aliases atomically and keeps the first canonical record identity; conflicting
aliases stop for review. No second mutable booking archive is populated in Site.

## Payment and contacts

Verified production Site captures use verified_at; an owner-recorded receipt
uses its recorded received_at. Hostaway paid charges use their original
chargeDate under Hostaway's UTC convention and the owner's explicit decision:
this is paid-registration time, not bank-settlement time. Distinct paid charge
parents can be summed for one booking; nested transactions are not counted twice.
The completion timestamp is the latest contributing paid-registration time.
Refunds, pending/conflicting payments, invalid values/currency and real amount
mismatches remain withheld. A difference between charge sum and booking total
alone is saved as unknown/booking_value_mismatch, not an assertion of guest debt.
An explicit payment-state source can establish partially_paid/unpaid.

Known OTA, test provenance and actual cancellations remain excluded from
Purchase eligibility. Under ADS03-OWNER-ALL-SITE-BOOKINGS-20261206, a genuine
independent Site StayExtension can qualify using only its own paid added-night
price: child identity/dates/price must match the authoritative extension draft
and start at the parent's departure. The parent price is never added again.
Direct-admin/Hostaway-only marked extensions retain their previous exclusion.
Unresolved old direct-booking lineage alone
is not a gate, per the owner; qualifying records are not called proven new guests.
A malformed financial DTO on a known in-scope identity is recorded with null
values and a reason. Identity, scope or pagination failures invalidate that read.

Contacts fall back independently from empty/invalid Site intent fields to the
same identity-verified Hostaway document. Valid international +/00/calling-code
forms are normalized; national numbers require a documented source region.
No country is guessed from property, language or IP. Gmail/Googlemail dots and
plus suffixes are normalized before SHA256. Raw contacts are never exported.
The owner's measurement decision ADS03-OWNER-MEASUREMENT-CONSENT-20261206 supplies
ad_user_data authority. Individual denial/withdrawal wins; ad_personalisation
remains separately unknown. These signals do not activate Google access.

## Credentials and identity release

The restricted role ads_booking_register_ingest may execute only the one batch
function, with no table access or membership. Its independent credential is
sealed locally in memory to the deployed worker's public X25519 key and stored
as ADS_BOOKING_REGISTER_CREDENTIAL on the worker only. AES-GCM authenticates its
scope. The receiver derives its key with a separate domain from the existing
Django secret; rotating that secret requires resealing. No plaintext credential,
SMA/n8n secret, new service, DB network opening or Google-reader role is used.
The public CA is shipped; TLS hostname/certificate verification is mandatory.

Storing history does not reserve an unpublished Purchase order. Existing original
MarketingEventReceipt.object_reference_hash and PaidPurchaseIdentity take
precedence. Explicit release requires ADS_BOOKING_REGISTER_IDENTITY_RELEASE_ENABLED
AND the existing dated publication
policy, uses freeze_source_identity under the same canonical purchase fence,
and updates the same Supabase record from NULL to the canonical order. Site
uses its existing sender's HMAC (including payment-link capture identity), while
Hostaway-only uses its stable ha- identity. A later Site alias cannot rekey a
feed-owned Purchase or enable a second sender. No receipt is created here.

Cancellation/refund/loss of proof retains identity as retraction_pending; changed
value becomes restatement_pending in Supabase. These are review states, not proof
of a Google correction. Removing a CSV row does not retract a Google conversion.
For Site bookings, full current Hostaway paid charges can verify the current
value when an old intent/capture still describes the earlier price. An actual
unresolved/refunded Site attempt, cancellation/test, conflicting original
transaction, invalid currency/value or incomplete paid time remains withheld.
Use original Site verified payment time when available, otherwise actual
Hostaway chargeDate; never scheduledDate or collector time. The RPC preserves
the existing order's original paid_at/time authority on value updates.
A same-booking modification no longer creates a second browser Purchase receipt:
the same canonical Order_ID carries its true cumulative received value. Historical
receipts and the already imported identifiers are immutable. Verified Site value
restatements may be read through the existing Supabase view only under the
03/42 contract, with pending obligations retained; Google outcome is separate.

## Preserved closed legacy HTTPS source

ADS_PAID_SOURCE_SYNC_ENABLED and ADS_PAID_SOURCE_EXPORT_ENABLED remain false.
The old private Site snapshot path is not populated by register synchronization.
`/integrations/google-ads/paid-purchases.csv` stays404 without its independent
explicit enable/password configuration. Its eight allowlisted columns are
Order_ID, Conversion_Time, Value, Currency, Email, Phone, Ad_User_Data,
Ad_Personalisation. The separately authorized Google connection now reads the
Supabase eight-column view (ISO UTC seconds) on its existing daily schedule;
Site does not trigger Google runs. A private candidate is not Google acceptance,
matching, attribution or evidence that the value adjustment was applied.

Disable ADS_BOOKING_REGISTER_ENABLED to pause ingestion; pending batches/cursors
remain for exact recovery. Never reset them or delete identities as rollback.
Tests use synthetic data, native PostgreSQL, and restricted RPC transactions
that explicitly ROLLBACK; only subsequent authorized population proves durable
production registration. No payment, message or Google test is part of release.

## Explicitly rejected batch repair

A verified production Site capture already checks current attempts, refund
obligations and the complete Hostaway charges collection. It therefore supplies
zero refunded amount even when the separate paid-charge mirror is absent.
Eligibility also requires complete payment metadata; incomplete records remain
withheld rather than poisoning a batch.

An atomic RPC22023/INGEST constraint rejection is distinct from unknown COMMIT.
After a source correction, the operator-only rebuild_rejected_outbox helper
requires ingestion paused, no current lease and the exact pending batch/digest.
It probes that original batch again. Only the explicit atomic constraint
rejection archives its ID/digest/reason/authority and permits a fresh source
build; no history or dirty cursor advances. Success or unknown COMMIT retains
the exact original outbox. There is no automatic reset, new booking identity,
financial write or Google operation. Validate the affected fresh production
batch against the real RPC in an explicit ROLLBACK before resuming ingestion.

Hostaway live pagination qualification: afterId with explicit sortOrder=updatedOn
returns HTTP403 for this account even though the same filter authenticates.
Default ordering with the returned nextAfterId (equal to the last row ID) was
verified with two actual disjoint20-row pages and the same filtered total153.
The reader therefore omits sortOrder. A local pagination-version transition
restarts remote property history only; the completed Site cursor and immutable
aliases remain, existing rows upsert, and any durable RPC outbox replays first.
No credentials, permissions, financial facts or transport scope are changed.
