# Reference status-icon surface

Status: decision-ready research
Date: 2026-08-28
Examined baseline: Arch Linux x86_64, Niri, Waybar, GTK 4, libadwaita, PyGObject, and the Immich On-Demand development tree

## Decision

Keep the existing `Adw.Application` as the one settings process. Start it hidden at graphical login, keep it alive with `GApplication.hold()`, and export one StatusNotifierItem plus one three-action DBusMenu on the application's existing session-bus connection. A normal launch, status-icon activation, notification activation, and Add action all route to that same primary process. Closing a window leaves the process and icon alive; Quit closes only this application. Profile services remain separate systemd processes and are neither children of nor supervised by the settings application.

Use GTK4 Layer Shell for the one compact controller surface on the Reference Niri session. It initializes and anchors the surface before its first map, so opening does not depend on moving an already-visible toplevel through Niri IPC. The Arch package provides the `Gtk4LayerShell-1.0` introspection namespace used through PyGObject. Compositors without the protocol retain an ordinary compact-window fallback. Do not add AppIndicator, a GTK 3 library, or a second controller daemon. Do not use `Gio.DBusConnection.export_menu_model()` for the status menu: GIO documents that export as a private GDBusMenuModel protocol, while Waybar consumes `com.canonical.dbusmenu`. [[GTK4 Layer Shell](https://github.com/wmww/gtk4-layer-shell)] [[Arch package](https://archlinux.org/packages/extra/x86_64/gtk4-layer-shell/)] [[GIO menu export](https://docs.gtk.org/gio/method.DBusConnection.export_menu_model.html)] [[GIO D-Bus connection](https://docs.gtk.org/gio/class.DBusConnection.html)]

The requested rich surface cannot be a native status menu. DBusMenu represents a tree of standard or separator items with scalar properties such as one label, icon, enabled state, toggle state, shortcut, and submenu. It has no portable arbitrary-widget, two-line-label, or state-pill contract. [[DBusMenu interface](https://github.com/Alexays/Waybar/blob/0.15.0/protocol/dbus-menu.xml)] [[property model](https://github.com/gnustep/libs-dbuskit/blob/master/Bundles/DBusMenu/com.canonical.dbusmenu.xml#L996-L1219)] The native menu is therefore exactly **Open**, **Add**, and **Quit**. The Profile rows belong in the GTK 4 settings window.

GTK alone cannot anchor this surface. StatusNotifierItem supplies screen coordinates, but GTK 4 removed window move and position APIs, and a `Gtk.Popover` must be attached to a parent widget in the same application. Waybar's icon is owned by another process. [[SNI activation](https://specifications.freedesktop.org/status-notifier-item/latest-single/)] [[GTK 4 migration](https://docs.gtk.org/gtk4/migrating-3to4.html#adapt-to-gtkwindow-api-changes)] [[GtkPopover](https://docs.gtk.org/gtk4/class.Popover.html)] GTK4 Layer Shell supplies the missing native Wayland contract: initialize before realization, anchor top and right, and apply fixed top/right margins. It explicitly supports GTK popups and does not reserve screen space unless asked. [[API header](https://github.com/wmww/gtk4-layer-shell/blob/main/include/gtk4-layer-shell.h)]

## StatusNotifierItem contract

Export `/StatusNotifierItem` with the `org.kde.StatusNotifierItem` interface used by Waybar 0.15. Set these stable properties:

| Property | Value |
| --- | --- |
| `Category` | `ApplicationStatus` |
| `Id` | `immich-on-demand` |
| `Title` | `Immich On-Demand` |
| `Status` | `Active`, or `NeedsAttention` for the red aggregate state; never `Passive` |
| `IconName` | Neutral or amber application icon name |
| `AttentionIconName` | Red application icon name |
| `ToolTip` | Application name plus the aggregate state in plain text |
| `Menu` | `/StatusNotifierMenu` |
| `ItemIsMenu` | `false` |

Waybar hides Passive items by default, so the no-Profile state must remain Active. [[Waybar tray manual](https://github.com/Alexays/Waybar/blob/0.15.0/man/waybar-tray.5.scd#L13-L20)] Waybar uses the attention icon while status is NeedsAttention and applies corresponding CSS state classes. [[Waybar item implementation](https://github.com/Alexays/Waybar/blob/0.15.0/src/modules/sni/item.cpp#L236-L248)] [[attention icon selection](https://github.com/Alexays/Waybar/blob/0.15.0/src/modules/sni/item.cpp#L421-L451)] Thus the agreed aggregate mapping is:

| Aggregate | SNI status | Icon |
| --- | --- | --- |
| Healthy, all Disabled, or no Profiles | `Active` | neutral |
| Any Offline or Finishing uploads, with no red state | `Active` | amber |
| Any Needs attention or Failed | `NeedsAttention` | red attention icon |

Emit `NewIcon`, `NewAttentionIcon`, `NewToolTip`, and `NewStatus` only when the corresponding property changes. The icon and the Open/Add/Quit menu exist even when zero Profiles are configured.

On left click, Waybar calls `Activate(x, y)` when `ItemIsMenu` is false; present or raise the compact controller. On right click, Waybar creates a GTK 3 menu from a valid `com.canonical.dbusmenu` object, otherwise it calls `ContextMenu(x, y)`. [[Waybar click handling](https://github.com/Alexays/Waybar/blob/0.15.0/src/modules/sni/item.cpp#L557-L605)] Export the canonical menu so Waybar owns menu focus, placement, keyboard navigation, and dismissal. Open presents the controller, Add opens the same process in new-Profile mode, and Quit invokes the application Quit action.

Register by calling `RegisterStatusNotifierItem("/StatusNotifierItem")` on `org.kde.StatusNotifierWatcher` at `/StatusNotifierWatcher`. Waybar binds an object-path registration to the caller's unique bus name, so the application does not need a second well-known name. [[Waybar watcher](https://github.com/Alexays/Waybar/blob/0.15.0/src/modules/sni/watcher.cpp#L78-L104)] Watch the watcher name and register whenever it appears; this covers either startup order and Waybar restarts.

## Process and session contract

The existing fixed application ID, `net.kalny.ImmichOnDemand`, already supplies per-session process uniqueness through GApplication. A second invocation forwards its activation, command line, or application action to the primary instance. `hold()` keeps the primary instance alive after its last window closes. [[GApplication lifecycle](https://docs.gtk.org/gio/class.Application.html#description)]

Install a second desktop entry with `Exec=immich-on-demand-desktop --background` in the system XDG autostart directory. Background startup registers and holds the application without presenting a window. A normal desktop entry launch presents the controller in the already-running process. Niri's default systemd session starts `xdg-desktop-autostart.target`, and Niri explicitly supports an autostart desktop entry. [[Niri integration](https://github.com/niri-wm/niri/blob/v26.04/docs/wiki/Integrating-niri.md#autostart)] [[XDG autostart](https://specifications.freedesktop.org/autostart/latest/#autostart-of-applications-during-startup)] This is smaller than adding another systemd service and gives users the standard `Hidden=true` override. Quit lasts until manual relaunch or the next graphical login.

Use `GApplication.send_notification()` for the agreed blocked-drain notification. It requires the already-matching desktop filename/application ID, supports a stable replaceable notification ID per Profile, and routes actions back to the primary application. Delivery is best-effort, so the red icon and Needs attention row remain the authoritative persistent signal. [[GApplication notification](https://docs.gtk.org/gio/method.Application.send_notification.html)] [[GNotification](https://docs.gtk.org/gio/class.Notification.html)]

## Focus, accessibility, and placement

- `Activate` maps the already-anchored surface with on-demand keyboard focus; the first Tab reaches Add, followed by each Library's power and Settings controls. Niri focuses a newly mapped on-demand layer surface, then clears that focus when another surface is clicked, which gives the controller its initial focus and focus-loss dismissal without changing keyboard mode after mapping. [[Niri layer-shell focus](https://github.com/niri-wm/niri/blob/v26.04/src/handlers/layer_shell.rs#L165-L183)] [[keyboard modes](https://github.com/wmww/gtk4-layer-shell/blob/main/include/gtk4-layer-shell.h)]
- The controller is one GTK 4/libadwaita surface. Status-icon activation hides its chrome; the Libraries overview dismisses on focus loss, while Add and per-Library Settings retain in-progress input across dropdown and native-folder-picker focus changes. Folder pickers have no transient parent because the controller is a layer-shell surface; GTK explicitly permits a null parent. The controller moves from the top to bottom layer for the picker lifetime so the normal picker window stays above it, then returns to top. [[GTK folder picker](https://docs.gtk.org/gtk4/method.FileDialog.select_folder.html)] [[runtime layer changes](https://wmww.github.io/gtk4-layer-shell/gtk4-layer-shell-GTK4-Layer-Shell.html#gtk-layer-set-layer)] Launcher activation retains ordinary decorations. Libraries, Add, and Settings are pages in that same window. GTK supplies Tab traversal, accessible names, roles, theme colors, scaling, and screen-reader integration.
- Escape and the window close control dismiss the controller without releasing the application's resident hold. Quit is the only UI action that terminates the process.
- Repeated activation presents the existing controller window rather than creating another one.
- On a compositor without layer-shell support, the application uses the ordinary compact-window fallback and lets the compositor choose placement.

## Reference package boundary

The Arch repositories on 2026-08-28 provide Niri 26.04-1, Waybar 0.15.0-2, GTK 4.22.4-1, libadwaita 1.9.3-1, PyGObject 3.56.3-1, gtk4-layer-shell 1.3.0-1, and libdbusmenu-glib 18.10.20180917-2. [[Niri package](https://archlinux.org/packages/extra/x86_64/niri/)] [[Waybar package](https://archlinux.org/packages/extra/x86_64/waybar/)] [[GTK package](https://archlinux.org/packages/extra/x86_64/gtk4/)] [[libadwaita package](https://archlinux.org/packages/extra/x86_64/libadwaita/)] [[PyGObject package](https://archlinux.org/packages/extra/x86_64/python-gobject/)] [[GTK4 Layer Shell package](https://archlinux.org/packages/extra/x86_64/gtk4-layer-shell/)] [[DBusMenu package](https://archlinux.org/packages/extra/x86_64/libdbusmenu-glib/)] Waybar directly depends on libdbusmenu-gtk3, but the application does not rely on that transitive installation. [[Waybar dependencies](https://archlinux.org/packages/extra/x86_64/waybar/#dependencies)]

Those are the current repository versions, not a claim about the packages installed on the Reference host. The implementation acceptance run must record `pacman -Q niri waybar gtk4 libadwaita python-gobject gtk4-layer-shell`, prove that the active Waybar configuration contains its `tray` module, and exercise icon registration, stationary first-frame placement, initial focus, all three clicks, color variants, notification delivery, relogin autostart, single-instance forwarding, window dismissal, and Quit. A missing Waybar tray module is a failed Reference precondition, not a reason to add another tray host.
