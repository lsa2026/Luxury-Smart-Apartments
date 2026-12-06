# Private Site paid-purchase source

This supplements the existing Google Purchase action using the existing Site
database, Celery worker, and HTTPS service. It never charges/refunds a payment,
creates a marketing receipt, sends a conversion, or opens PostgreSQL externally.
Supabase staging designs were superseded by this Site-database implementation.

The initial cohort is an original Site-owned Riyadh booking with a production
HyperPay full capture (`verified_at`) or a full owner-recorded offline receipt
(`received_at`), matching a current active Hostaway booking. Hostaway's naive
`chargeDate`/scheduled dates are not used as payment timestamps. Tests, ambiguous
multiple/partial payments, revisions, extensions, refunds and unproved origins
are withheld. Actual guest contacts are normalized privately for matching;
no raw contacts, names, public booking references or charge objects are stored
in the new source tables or exposed by the CSV.

The card order key follows the current website sender exactly: an existing
original receipt takes precedence for payment links; otherwise the current
capture HMAC is derived without creating a receipt. Ordinary checkout keeps its
reservation HMAC. A proven offline-only original uses the separate stable
`ha-` HMAC namespace. Conflicting existing identities remain withheld. Changing
a source revision never creates another order ID for the same financial event.

`purchase` is a **private source candidate**, not evidence of Google acceptance.
Unknown ad-user-data consent stays unknown (an empty CSV signal), never granted
from the owner's transfer authorization, marketing-email consent or a browser
cookie. The final Google consent/default mapping is project03's release review.
Explicit attribution withdrawal is denied/withheld. Gmail/Googlemail dots and
plus suffixes are removed before SHA256; other domains retain them. OTA relay
addresses and phones without a valid explicit E.164 country code are not hashed.

The daily source job is opt-in (`ADS_PAID_SOURCE_SYNC_ENABLED=false` by default),
dispatched at05:15 Asia/Riyadh by the existing credential-free beat. It reads at
most100 Site-linked reservations, with bounded Hostaway GETs, and commits the
complete batch/candidates/checkpoint atomically. A durable lease excludes a
second worker; no row locks are held during HTTP. Errors/truncation do not advance
the last successful checkpoint. A successful day is not processed twice. The
existing worker's concurrency2 is preserved; no resources or queues are changed.

Current cancellation/refund or value/identity changes preserve the original key
as `retraction_pending`/`restatement_pending`. These states are not reopened by a
later read and never enter the purchase CSV. No automatic Google adjustment path
has been verified: **removing a CSV row does not retract a Google conversion**.
Project03 must resolve the adjustment procedure before activating the feed.

## Closed HTTPS channel

`/integrations/google-ads/paid-purchases.csv` on the existing443 service supports
GET/HEAD, independent Basic auth, and exactly seven allowlisted columns:
Order_ID, Conversion_Time, Value, Currency, Email, Phone, Ad_User_Data.
It never accepts a booking selector or a caller-provided row.

The route returns404 before database access until
`ADS_PAID_SOURCE_EXPORT_ENABLED=true` and a valid
`ADS_PAID_SOURCE_PASSWORD_SHA256` are configured. Username is
`google-paid-source`; the independent random password must be32+ characters and
is not provisioned by this change. Only its SHA256 belongs in Site ENV; Google
receives the password at the explicitly reviewed access step. Do not reuse any
Google, SMA, n8n, database or payment credential.

The private `PaidPurchaseControl` must separately have `export_enabled=true` and
an explicit `activation_start_at`; older financial events are not replayed.
An errored/stale (>24h) or missing complete source returns503. Only current
qualifying candidates enter the CSV; adjustment/withheld states are excluded.
All responses are private/no-store and noindex. No reader role, external DB
allowlist, secret, Google connection or source/export flag is changed here.

Local verification covers identities, partial/offline payments, contacts,
withholding, Basic auth, minimal CSV, cutoff/freshness and the unchanged sender.
Native PostgreSQL tests cover simultaneous workers, rollback after real inserts,
and cancellation/pending-state retention. Provider responses are synthetic;
there is no live payment, guest message or Google upload in these tests.
