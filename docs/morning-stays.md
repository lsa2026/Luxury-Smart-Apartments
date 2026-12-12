# Independent morning stays

Current private creation follows the manager-confirmed Hostaway-first flow in
`morning-hostaway.md`: full guest/address data, explicit confirmation, immediate
Hostaway recording and a version 2 Morning07 handoff before payment. The original
independent allocation/payment flow below remains applicable to historical stays;
it is not the current create-screen behavior. Public overnight checkout is unchanged.

For a new direct-owned Hostaway-first booking, the Site queues its exact payment
link immediately after the creation transaction commits. This uses the existing
worker and authenticated n8n/YCloud carrier and its atomic delivery ledger; it
does not wait for confirmation, house rules, access instructions or loyalty
messages. Only the booking's data-only registration may precede the payment
notice. A duplicate task or lost response can recover status, never blindly
resend. If the broker is unavailable, the same durable relay remains for the
existing recovery tick; no second sender or periodic job is introduced.

Capacity and occupied counters are not additive: an individual booked apartment
can report `countAvailableUnits=1` and `countReservedUnits=1`. Actual multi-unit
counters, explicit blocks, full reservation coverage and the exact linked
booking checks remain mandatory when the payment link is read or used.

Only booking management exposes **إنشاء حجز صباحي**. An authorized
operations user selects the apartment, one local calendar date, arrival after
00:00, departure strictly before 12:00, full guest name, international phone,
email, occupancy, and the approved all-inclusive **SAR** amount. Riyadh and
Marrakech use the apartment's configured timezone. No nightly date is invented.

`MorningStay` is a separate internal allocation, not a `Reservation`,
`BookingIntent`, or Hostaway booking. Creation only reads Hostaway. It requires
the previous-night calendar, complete paginated reservation coverage, no
overlapping guest/owner/pending stay, no unexplained blocking, and a verified
apartment mapping. The owner's immediate-turnover policy is used; the calendar
does not independently certify cleaning or unrecorded maintenance. Ambiguous
multi-unit inventory is held for human review. An afternoon arrival is allowed
when at least three hours remain after morning departure for turnover.

Morning occupancy follows scheduled reservation dates: any active stay arriving
before the morning date and departing that date blocks the morning, regardless
of a performed checkout flag or an earlier checkout-hour field. A stay departing
later also blocks it. Nightly `isAvailable`, minimum-stay and arrival restrictions
do not decide morning occupancy. Explicit blocks/maintenance, incomplete reads,
unknown reservation identities and actual multi-unit stock still prevent it.
Zero/one inventory counters alone do not identify a multi-unit listing. The
private picker exposes apartment names and exclusion reasons without guest data.

Requests are idempotent by UUID. A property row lock serializes internal morning
allocations, ordinary initial checkout claims, and ordinary Hostaway creation
claims. Ordinary availability checks include morning allocations. A five-minute
unpaid allocation expires no later than arrival. Pending, unknown, review, and
paid allocations never become available merely because that lease expires.
Provider-side channels and external/manual changes do not participate in the
local database lock: fresh remote reads reduce this race but cannot lock external
Hostaway inventory without creating a Hostaway booking.

The operator copies a signed, revocable-by-cancellation payment URL. Creation
and preview GETs send no guest message and create no provider checkout. The
guest supplies real billing details and explicitly accepts the current terms
and house rules (including smoking rules). The service rechecks availability,
serializes a durable payment claim, and uses the existing HyperPay payload,
MADA/Visa/Mastercard/eligible Apple Pay widget, and server-side result validation.
The separate `MorningPaymentAttempt` ledger cannot enter the ordinary booking,
Hostaway financial receipt, refund, loyalty, invoice, or guest-message workflows.
Those integrations are not silently claimed for an independent morning stay.

The existing payment-recovery task also reconciles bounded morning attempts via
provider GET; no new schedule is introduced. Unknown checkout creation blocks
another charge and requires review. Verified money remains recorded even when
it arrives after the selected admission time; the stay then needs administrative
confirmation. Cancelling an unpaid request cannot override a pending/unknown
payment. No automatic refund or Hostaway write is performed.

Validation uses synthetic data and fake provider clients in
`tests/test_morning_stays.py`, including PostgreSQL concurrency in the existing
quality workflow. No live booking, payment, guest send, or production test record
is required to validate the release.


## Guest communication integration rollback (2026-10-23)

The shared n8n 01/02 MorningStay integration has been removed at the owner's request.
There is no website event capture, outbox delivery worker, event-reading endpoint,
or morning communication edit/cancel UI. Existing booking/payment and scheduled-departure
availability behavior is preserved. The additive migration 0025 and inert ORM fields/outbox
model remain solely to preserve database compatibility and any historical records.
They do not generate or send events. The Render morning integration switch is disabled
and its webhook URL is cleared. The previous Supabase shared delivery functions are restored
and the five morning RPCs are removed. A standalone morning workflow is a separate next task.
