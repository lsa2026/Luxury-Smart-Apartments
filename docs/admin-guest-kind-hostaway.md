# Guest type on reservations created by a manager

The manager chooses a guest type when entering the guest details for a new
overnight, morning, or day-use booking. The site saves the selection and adds one
line to the Hostaway reservation `hostNote` field.

| Choice shown in administration | Exact line in `hostNote` |
| --- | --- |
| ضيف عائد | `GUEST01:RETURNING` |
| ضيف معروف | `GUEST01:KNOWN` |
| ضيف جديد | `GUEST01:NEW` |

For reporting, split `hostNote` into lines and match a complete line. A missing
marker means the manager's classification is unavailable. Treat the classification
separately from booking channel and campaign attribution. It does not apply to
extensions, self-service reservations, or automated bookings. Existing Hostaway
markers and notes keep their original format.
