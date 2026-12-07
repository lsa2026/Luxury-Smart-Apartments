# Existing-booking payment link and delivery

The Site owns the reservation, approved amount, currency, payment request and
recipient binding. Project 09 reviews payment-provider compatibility. Project 20
owns WhatsApp transport and independently verified provider receipts.

The administration chooses one action:

- Create the unpaid booking and queue its Site payment link for the guest.
- Create the unpaid booking and explicitly request a link from accounting.
- Create the unpaid booking without preparing a link or contacting accounting;
  collection remains available from the booking page later.

For the direct `payment_request` source, `recipient_generation=1` describes the
single original recipient binding of that payment-request slot. The source first
revalidates its financial fingerprint and pinned recipient hash. Changing contact
details invalidates that binding; it does not increment the generation in place.
Delivery sequence and transport attempts are separate from recipient generation.
The outer Source13 contract, business UUID, semantic key, amount, link and message
content remain unchanged by this compatibility field.

`queued`/`prepared` means a durable request exists. Transport acceptance does not
prove provider sending or guest delivery. `sent`, `delivered` and `read` require
their corresponding verified evidence. None of those states proves payment.
Only the existing verified financial path records collection.

Recovery retains the original business UUID and payment request. It must check
the transport ledger first; an unknown or attempted send cannot be reset or
replaced with another UUID. No fallback to accounting or another sender occurs
without the corresponding explicit administration action.
