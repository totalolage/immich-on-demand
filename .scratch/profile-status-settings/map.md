# Profile status settings application

## Destination

Implement one session-wide settings application that remains present when no Profile is Enabled, owns one status icon, shows every configured Profile by mount path and Immich URL, and safely controls Add, Enable, Disable, settings, and permanent Profile removal without owning any filesystem service process.

## Notes

- One application process owns the status icon and every settings window. Closing a window does not stop Profile services; Quit closes only this controller.
- Clicking the StatusNotifierItem icon opens a compact, theme-adaptive normal application window. GTK4 on Wayland cannot promise that the compositor will anchor it to the icon. Each Profile row shows its mount path as primary text, its Immich URL as dim secondary text, and a semantic state pill.
- The target states are Disabled, Enabling, Mounted, Offline, Finishing uploads, Needs attention, Disabling, and Failed. The icon is neutral when healthy, amber for Offline or Finishing uploads, and red for Needs attention or Failed.
- Add opens the existing settings experience in new-Profile mode. A native folder picker selects or creates the exact empty Library root directory, and an Enable checkbox is checked by default.
- Enable and Disable persist across graphical sessions. The controller asks systemd to manage the existing per-Profile service; it never mounts FUSE itself.
- Disable durably changes the Profile lifecycle from enabled to draining, immediately removes the mount and rejects new writes, disables future startup without stopping the current unit, then permits that Profile service to finish Pending uploads without the controller. It exits only after the queue and quarantine are empty. A blocked drain raises a replayable desktop notification and becomes Needs attention.
- Remove is available only after the Profile is Disabled and its Upload queue is empty. It shows the path and URL, requires the exact Profile ID, performs no Immich request, and removes only application-owned traces. Logs, backups, and Nautilus-owned star records are excluded.
- One existing `Adw.Application` exports the icon and its Open, Add, and Quit native menu through Gio, starts through XDG autostart, and adds no runtime dependency.

## Decisions so far

- [Prove the Reference status-icon surface](issues/01-prove-reference-status-icon-surface.md) resolved the platform surface and compact-window constraint.
- [Design background Upload draining](issues/02-design-background-upload-draining.md) resolved the durable enabled-to-draining-to-disabled lifecycle.
- [Inventory permanent Profile removal](issues/03-inventory-permanent-profile-removal.md) resolved the exact local-only purge boundary.
- [Define the controller state machine](issues/04-define-controller-state-machine.md) resolved the state and action mapping.
- [Prototype the compact controller](issues/05-prototype-compact-controller.md), [specify Add and removal](issues/06-specify-add-and-removal-flows.md), and [synthesize the implementation](issues/07-synthesize-implementation-handoff.md) are implemented; Reference visual and lifecycle acceptance remains pending.

## Decision frontier

1. [Prove the Reference status-icon surface](issues/01-prove-reference-status-icon-surface.md)
2. [Design background Upload draining](issues/02-design-background-upload-draining.md)
3. [Inventory permanent Profile removal](issues/03-inventory-permanent-profile-removal.md)
4. [Define the controller state machine](issues/04-define-controller-state-machine.md)
5. [Prototype the compact controller](issues/05-prototype-compact-controller.md)
6. [Specify Add and permanent removal flows](issues/06-specify-add-and-removal-flows.md)
7. [Synthesize the implementation handoff](issues/07-synthesize-implementation-handoff.md)

## Out of scope

- A second supervisor, registry database, or process per Upload.
- Remote Immich mutation during Disable or Profile removal.
- Hard-coded light or dark colors.
- Deleting system logs, user backups, or Nautilus-owned star records.
- Support claims beyond the Reference system.
