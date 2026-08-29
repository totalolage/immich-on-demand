# Prove the Reference status-icon surface

Type: research
Status: resolved
Blocked by:

## Question

Which exact Reference-system contracts can one GTK/libadwaita settings process use to register one session-wide status icon, receive activation, present a compact anchored controller when native menus cannot render rich rows, and start once per graphical session without starting or supervising Profile services?

## Evidence required

- Pin the Niri, Waybar/status-host, StatusNotifierItem, D-Bus menu, GTK/libadwaita, and session-start behavior to primary sources and installed Reference versions.
- Prove the maximum native menu presentation before choosing the anchored-window fallback.
- Prefer the platform and existing dependencies; justify any new runtime dependency.
- State focus, placement, single-instance, accessibility, and no-Profile behavior precisely enough to prototype.

## Answer

Use the existing single-instance `Adw.Application`, held resident and started hidden by XDG autostart. Export one `org.kde.StatusNotifierItem` and a three-action `com.canonical.dbusmenu` directly through Gio. Left activation presents the one compact controller surface, pre-anchored at the top right by GTK4 Layer Shell on the Reference Niri session; unsupported compositors retain ordinary placement. Keep Libraries, Add, and Settings in that same surface. Keep SNI status Active even with no Profiles, use Active plus an amber icon for Offline/draining, and NeedsAttention plus the red attention icon for failures. See [Reference status-icon surface](../../../docs/research/reference-status-icon-surface.md).
