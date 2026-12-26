# Direct message relay, phase one

This change starts from c0290925. It is isolated behind
`DIRECT_MESSAGE_BOUNDED_RELAY_ENABLED`, which defaults to false. The periodic
task, target-specific wakes, transport endpoints, producer identities, and
receipt handling remain in their existing services.

## Selection and limits

- Examine up to eight rows per direct cycle, with up to four reserved for
  expiry. Start at most one transport submission per direct cycle, including
  a submission that returns an authenticated pre-claim wait. An immediate
  wake still addresses its original relay only.
- A current, direct-owned, due row is claimed under a non-blocking row lock.
  An expired pending row with no delivery evidence is marked stale without
  running source preparation. Rows with a legacy expectation, evidence of
  delivery, or an active status check are kept out of expiry cleanup. The
  deferred status token fences pre-connection cleanup of an already-armed
  claim.
- The eligible payment link and confirmation types get priority. One minute
  in each four-minute UTC period favors other eligible messages. Inside each
  class, the original due time and a stable ID determine the order. This is a
  scheduling preference, not a service-level guarantee during outages.
- Local unavailability or a verified wait before any provider attempt
  delays the same row by 1, 2, 4, then 8 minutes, capped at its expiry. The
  durable backoff fields are separate from business due times and the
  existing one-time check for a submission of unknown outcome. No migration
  touches historic state or enqueues work.
- The periodic task starts a 50-second admission deadline before its
  existing Telegram and projection work. The direct relay reserves 40
  seconds for the existing transport allowance and result recording.
  The order of the direct and data-only projection turns alternates with the
  clock. A projection is admitted when its existing allowance fits. Targeted
  morning delivery continues to use data projection first. Current source and
  ownership checks still govern admission at the transport.
- HTTP timeouts remain unchanged. The admission reserve is conservative
  scheduling, and Celery retains its 55/60-second soft and hard limits on
  the periodic task. When a worker dies after a claim, the existing
  status-confirmation and alert path applies. A lost response is never a reason
  for the scanner to issue another submit.
- The cycle log contains counts for closure, unavailable, not ready, locks,
  projection waits, uncertain and submitted outcomes, elapsed time, and
  queue wait for a started submission. It omits individual message IDs,
  recipient data, credentials, provider payloads and exception text.

## Suggested release sequence, subject to separate authorization

1. Run the focused regression suite on PostgreSQL with local mocks and verify
   migration expansion, reversal and reapplication on a disposable database.
   Review the due-query plan with representative synthetic queue size.
2. Apply the additive migration and release the same code to the existing
   services with the flag false. Verify release health, current schedules,
   ongoing receipt processing and the default candidate behavior.
3. Enable the flag on the existing worker only and observe naturally
   arriving work. Watch successful submissions, counts of expired and
   deferred candidates, queue age, budget exits, unknown submissions and the
   normal Hostaway/Telegram/07 processing. Do not generate production bookings
   or test sends. Compare with the preceding traffic baseline before treating
   the release as stable.
4. If live evidence warrants rollback, turn the flag off. Keep the additive
   fields in place and preserve original identities, terminal closures and
   submitted or uncertain states. Do not clear backoff or reset a submission
   just to replay it. If reverting code later, roll back application code
   before considering any schema reversal.

Phase one is the shared direct relay only. It does not change payment
processing, the existing targeted wake rules, supplier retries, or other
Celery schedules. Phase two is outside this branch.

## Isolated verification

The focused native PostgreSQL suite passed 286 tests. It includes the
four-expired-row regression, real concurrent database locks, carrier
callbacks before the initial response, lost responses and status
reconciliation, the bounded scan and class rotation, and the existing
payment, morning/day-use, Telegram and scheduler regression tests. The
additive migration was applied, reversed and reapplied in a disposable
PostgreSQL database while the original row identity and uncertain outcome
were unchanged.
