# New marked S07 core source — local compatibility

Implements the frozen `CORE-IDENTITY.v2.json` (SHA256
`1bee395a94402fabf5420eaf5c98fe03761cce44297b263f66fb938d6232129b`).
The original facts contract, READ path/header, relay12, initial zero-claim ACK,
proof32 and source expectation field sets remain in use. No new secret or schema.

## Source identity and current data

Only a complete persisted Site event lineage marked `unified-morning-2` is eligible.
`morning07_core_v2.identity` derives the frozen job/semantic keys and real slot
event/revision/clock. `latest_data_event_id`, `latest_data_revision` and
`morning_lifecycle` describe current data separately. The existing relay UUID
event field, decimal revision field and event/kind uniqueness support this split.
No relay column, timestamp retiming or replacement request ID is required.

`render_source_event_id` is a real immutable Site event from the same stay, current
recipient epoch and actual time window. READ uses the latest compatible snapshot
before binding. First ACK takes the reference from the authenticated Root
render-source context and independently reconstructs its values from Site records.
It pins the reference alongside the marker in `expectation.source_binding`.
Subsequent READ keeps that snapshot/content while separately checking the current
phone, booking/window, withdrawal and source validity. A name/email/language change
does not replace the original dispatch identity or preparation.

The Root render-source context must retain this exact reference. Its provenance
remains `private_runtime_rpc_source20` for the nonfinancial `lsa07` family.
No caller body supplies personal values and no plaintext capability is persisted.

## Independent messages and booking invitation

Core confirmation/rules/guide/update eligibility does not assert predecessor
delivery. Each still has its own source/recipient/slot and immutable Root ledger.
Parallel legacy attempts prevent adoption. STOP/current source guards remain.

Booking loyalty uses `lsa07/loyalty_invitation` and the creation event slot once
across phone/date/personal changes. Site READ is read-only: it can report
`loyalty_source_eligible=true`, but domain stays false until the existing private
relay preparation claims the shared Registry under its lock. Source facts expose
`variables={guest_name,loyalty_url}` and `loyalty_identity` only for the current
source-owned permit. URL is the existing public rewards URL with no URL clock
expiry; the Registry's 300-second claim TTL remains independent.

First ACK independently checks this Registry identity and consumes its single
permit in the same transaction as the zero-claim expectation. It neither enrolls
the guest nor grants a reward. An existing old/unknown/accepted Registry row is
preserved and blocks adoption. The marked cohort's paid invitation is suppressed
in financial job projection, old relay production, source authority and the old
paid queue/permit. Payment-success capture and financial verification stay intact;
unmarked S07 and all S08 flows retain their existing behavior.

## Coordinated release remains closed

The follow-up resource wire implements the capture hook behind a default-closed
selection flag and the existing source-owned creation claim. Existing confirmed
or unknown operations cannot gain ownership on reopen. No runtime flag or
production row is changed by this code. Physical receipt history and fresh120s
READ now use the existing receipt and four family authorization HTTP paths.
`RESOURCE-WIRE.v1.json` defines the explicit resource/recipient presentations;
it preserves original resource IDs, unknown history and the single Site review
campaign/three slots. Cancellation uses its real source dispatch event and final
provider cancellation proof; it does not assert a refund.

Tests use actual Django READ/selector/independent ACK and synthetic records, with
Root GET responses mocked. They cover all three languages and retained prepared
content after personal changes. They are not provider/guest E2E or proof of
production deployment. PostgreSQL concurrency and Source20 writer/Source19
runtime interop remain release gates.
