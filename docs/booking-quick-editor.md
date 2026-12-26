# Booking quick editor

The operations booking list opens the editor on the guest name. When the list
is sorted by creation date, the previous and next links use the same private,
short-lived result set as the list pagination. With the default list order, the
first arrow click loads that result set in newest-first order using the applied
search and filters. The list's chosen order stays in place.

Contact changes use the existing Hostaway contact update and verification
path. Classification changes are compared with the values displayed at open,
with a second source read before writing and a readback before reporting
success. A save with no classification changes leaves the note untouched.

The reporting labels for an intended classification correction are:

| Classification | Exact line |
| --- | --- |
| Guest type | `GUEST01:NEW`, `GUEST01:RETURNING` or `GUEST01:KNOWN` |
| Stay type | `LSA01:STAY:MORNING`, `LSA01:STAY:DAY` or `LSA01:STAY:OVERNIGHT` |
| Extension classification | `LSA01:EXTENSION:<original Hostaway ID>` or `LSA01:EXTENSION:NONE` |

The `LSA01` lines are explicit reporting classifications. The original
`EXT01`, `DU08` and `MorningStay` markers are operational links. They keep
their position and values, as do `ADS01` and other note text. A classification
change does not create a real extension or change the stay.

`HOSTAWAY_QUICK_CLASSIFICATION_WRITE_ENABLED` defaults to false. Hostaway
emits a reservation update even for changes to a note. Before enabling writes,
verify that the downstream booking preparation flow will not deliver guest
messages solely because of this update. Keep this check separate from the
existing contact correction path. Do not test with a live guest booking.
