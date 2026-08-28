# Specify Add and permanent removal flows

Type: grilling
Status: implemented
Blocked by: 02, 03, 04, 05

## Question

What exact screens, validations, progress, cancellation, notifications, destructive confirmation, and failure recovery complete Add with a native Library-root folder picker and default-checked Enable option, and permanent removal with a Disabled, empty-queue precondition?

## Answer

Add uses a native folder picker for an exact empty owned Library root, validates the Profile and URL through existing types, saves config before secrets, and defaults Enable on. Remove appears only for Disabled, displays path and URL, requires the exact Profile ID, rechecks stopped and disabled units plus an empty non-quarantined queue, and performs the config-last local purge in [Permanent Profile removal](../../../docs/research/permanent-profile-removal.md). Failures leave the dialog or Profile available for correction and retry.
