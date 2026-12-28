# Operations managers and Google account selection

The operations owner remains the configured `OPERATIONS_OWNER_EMAIL`, with the existing active staff/superuser checks. Only that owner can add or revoke manager access at `/admin/operations/users/`.

## Manager access

- Grants accept explicitly confirmed `@gmail.com` addresses, normalized to lowercase.
- A grant does not create an account or send an invitation. The manager signs in normally with the approved Google identity.
- Manager authorization requires a verified Google identity and an authenticated server-side session proof. Email-code, password, and other-provider logins cannot establish that proof.
- Standard managers can operate bookings, manual bookings, cancellation/refund requests, and guest invoices. The owner can grant an individual manager full operations access from the same user management page. This adds the unified creation and channel booking pages, operational reports and alerts, the customer overview, the contact inbox, and the loyalty ledger and tree.
- Full operations access does not grant user administration, system tools, Django model administration, contact deletion, or exceptional owner-only loyalty/account actions.
- Manager accounts are not promoted to Django staff or superuser.
- Revocation is checked against the database on every subsequent request. It does not retroactively cancel an already executing request or delete accounts, bookings, invoices, or audit evidence.
- A scope change or reactivation invalidates the old session proof. Revoking access also clears full operations access. The manager must sign in with Google again after a change.
- Grant and revoke actions require owner authorization and CSRF-protected confirmation and are recorded in the audit log.

## Account chooser

The administration sign-in link sends `prompt=select_account` to Google. Guest sign-in behavior is unchanged. An existing authenticated owner session may still redirect directly from the login URL; the chooser applies when using the Google sign-in button, not on every page visit. Google may reuse a valid Google session without requesting the password again.

## Deployment and verification

Migration `accounts.0004_operationsmanager` is additive. No existing owner, guest account, booking, or payment is modified by the migration. Synthetic tests cover owner-only grants, Google proof, revocation, stale sessions, CSRF, route restrictions, and the scoped OAuth chooser; PostgreSQL CI also runs these tests. Offline previews have no real bookings or external API calls.

Rollback must retain the grants table and audit records. Reverting to owner-only application code denies all managers while preserving data. Never delete production account or reservation tables to undo this feature.
