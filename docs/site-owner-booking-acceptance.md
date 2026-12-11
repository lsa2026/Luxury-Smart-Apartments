# Website booking measurement authority

`ADS_SITE_OWNER_ACCEPTANCE_ENABLED` defaults to false. Enable only after the
existing Supabase receiver accepts signed `site01-hostaway-business-facts-3`.
The existing event transport, ACK7, identity pin and Ed25519 key are unchanged.
Never rebuild or re-sign an older pending envelope during a retry.

The owner policy `ADS03-OWNER-SITE-BOOKING-ACCEPTANCE-20261211` qualifies retained
native website bookings created from 2026-01-01 in Asia/Riyadh in the five Riyadh
listings. The native Reservation creation timestamp with its original linked
BookingIntent is the source creation time. Registry insertion time is not source
creation. Approved changes to stay dates, price or guest count do not erase the
original website provenance. Unknown source creation stays null.

The additive `owner_attestation` is separate from the unchanged actual
`financial` evidence. Missing/partial receipt/capture evidence and an otherwise
unrelated pending or failed payment attempt do not prove an unpaid balance.
No payment, receipt, refund-zero amount or financial verification is fabricated.
Actual cancellation, refund obligations/reversals, test, measurement denial,
identity, currency and value conflicts remain restrictions. An independent
extension uses its own reservation total, never the parent's total; automation
ownership ACK or an old draft amount is not a new payment prerequisite.

`payment_record` preserves an available original actual Site receipt or successful
capture timestamp even when it is incomplete collection evidence. Its evidence
digest is the actual financial snapshot digest. A modification-only collection
does not invent an original purchase time. Supabase can independently use a real
Hostaway recorded-paid time. Existing canonical order/time takes precedence over
all newer inputs. Previously exported identities and times must remain unchanged.

If no actual or canonical payment time is available, the owner-selected proxy is
the source check-in date at 00:00:00+03:00, precision `date`, timezone Asia/Riyadh.
It is a documented date boundary, not a claimed exact arrival/payment time.
Future proxy dates stay private and cannot be exported before due. Destination
import windows still apply; no sync-time substitution or historical retiming.
Null Hostaway identity remains private awaiting-link and cannot invent an ID.

Rollout: receiver compatibility and shared contract review, Source closed deploy,
then coordinated flag enable and bounded fresh event publication. Review actual
source cohort and old exported identity/time parity before destination scope
cutover. Roll back Source profile generation by disabling only this flag, retain
frozen pending events and receiver compatibility, and never restart the retired
Ads collector. No new worker, schedule, secret, Hostaway write or Google sender.
