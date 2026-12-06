# Contact translation and reply drafting

`CONTACT_AI_PROVIDER=gemini` assigns new contact draft work to the existing Site
Celery worker. It calls `generativelanguage.googleapis.com` directly. There is no
n8n workflow, credential or transport in this path. The existing Redis/beat pair
recovers queued work if broker publication is interrupted. Recovery never repeats
a completed generation or silently restarts a failed generation.

The default remains `sma` until Google setup is verified. Existing rows keep their
provider, body and lease. The legacy claim/complete API handles only `sma` rows;
the Site task handles only `gemini` rows. An explicit translation retry may assign
a failed row to the currently selected provider under a row lock.

Configuration:

- `CONTACT_AI_PROVIDER`: `gemini` on web, worker and the existing beat process at activation.
- `CONTACT_GEMINI_MODEL`: `gemini-3.5-flash-lite` on the worker.
- `CONTACT_GEMINI_API_KEY`: dedicated restricted Google authorization on the worker;
  never place it in frontend code, broker payloads, logs or the repository. Beat
  needs no model credential. Project31 owns Google billing/project/key setup.

Before activation, verify that the dedicated Google project has the intended paid
data treatment, enabled API, model access, quota and authorization restrictions.
Use synthetic translation/reply inputs to measure API time independently of queue
time and verify Arabic output, original reply language and factual accuracy. Run
the schema migration before any new code consumes the added fields. Deploy the
compatible code with the provider unchanged, then activate only after web, worker
and beat run the same tested code and the Google test passes.

New requests publish only their draft UUID after commit. Atomic processing and
completion recheck provider, lease, source hash and manager authorization. Pending
work is not failed merely because its creation time is old. Processing work that
does not finish within three minutes becomes an explicit worker-timeout failure;
the manager may request a retry. Model failures are not automatically billed again.

Translations send the original subject/message only. Reply drafting adds manager
notes and bounded active/public Site FAQ and property facts, excluding contact
identity fields, reservation rows, prices and private access information. The model
has no tools. Results are editable drafts; only the existing explicit manager email
submission sends a message. Polling never reloads the form or overwrites typed text.

Safe diagnostics: `started_at`, `completed_at`, provider and allowlisted error code.
Do not log prompts, outputs, credentials or provider error bodies. Preserve existing
SMA-ready results; do not replay old replies or email deliveries when switching providers.
