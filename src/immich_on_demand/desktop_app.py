from __future__ import annotations

from concurrent.futures import Future, ThreadPoolExecutor
from ctypes import CDLL
import json
from pathlib import Path
import subprocess
import sys
import threading
from uuid import UUID

# gtk4-layer-shell must be loaded before GTK imports libwayland-client.
CDLL("libgtk4-layer-shell.so.0")

import gi
import trio

from .controller import (
    ProfileState,
    ProfileView,
    create_profile,
    disable_profile,
    enable_profile,
    inspect_profile,
    reconcile_profile,
    remove_profile,
    retry_profile,
    update_profile,
)
from .desktop import run_action
from .profiles import Profile, profiles, select_profile
from .settings import Settings, load, profile_api_key_purposes

gi.require_version("Adw", "1")
gi.require_version("Gio", "2.0")
gi.require_version("Gtk", "4.0")
gi.require_version("Gtk4LayerShell", "1.0")
gi.require_version("Pango", "1.0")

from gi.repository import Adw, Gdk, Gio, GLib, Gtk, Gtk4LayerShell, Pango


_APPLICATION_ID = "net.kalny.ImmichOnDemand"
_PROGRAM_NAME = "immich-on-demand-desktop"
_CONTROLLER_TITLE = "Libraries"
_CONTROLLER_WIDTH = 520
_CONTROLLER_EDGE_GAP = 8
_PIN_POLL_SECONDS = 0.5
_ACTION_WAIT_SECONDS = 300
_STORED_KEY_MASK = "••••••••"
_UPLOAD_STATES = frozenset(
    {"writing", "pending", "attempting", "committed", "blocked", "cancelled"}
)
_UPLOAD_ERRORS = frozenset(
    {
        "interrupted-write",
        "local-write-failed",
        "upload-unavailable",
        "upload-rejected",
        "ambiguous-response",
        "candidate-mismatch",
        "profile-mismatch",
        "payload-invalid",
        "local-state-failed",
    }
)
_RESULT_MESSAGES = {
    "status-online": "Service is online.",
    "status-offline": "Service is offline; cached files remain available.",
    "status-error": "Could not query service.",
    "refresh-ok": "Refresh requested.",
    "refresh-error": "Could not request refresh.",
    "evict-ok": "Eviction requested.",
    "evict-error": "Could not request eviction.",
    "pin-error": "Could not request Pin.",
    "pin-cached": "Pinned and cached.",
    "pin-retry": "Pin saved; download needs retry.",
    "pin-cancelled": "Pin was removed by another client.",
    "pin-unknown": "Pin saved; could not confirm download.",
    "pin-timeout": "Pin saved; download is still running.",
    "unpin-ok": "Pin removed.",
    "unpin-cached": "Pin removed; cached copy retained.",
    "unpin-error": "Could not remove Pin.",
}
_CONTROLLER_CSS = """
.profile-row { padding: 10px 12px; }
.pill {
  border-radius: 999px;
  padding: 3px 9px;
  background-color: alpha(currentColor, 0.12);
}
"""


def _css(widget, *classes: str) -> None:
    if hasattr(widget, "set_css_classes"):
        widget.set_css_classes(list(classes))


def _icon_button(icon_name: str, label: str):
    button = Gtk.Button(icon_name=icon_name, tooltip_text=label)
    button.update_property([Gtk.AccessibleProperty.LABEL], [label])
    return button


def _parse_action(arguments: list[str]) -> tuple[str | None, str | None]:
    if not arguments:
        return None, None
    if arguments in (["--action", "status"], ["--action", "refresh"]):
        return arguments[1], None
    if len(arguments) == 4 and arguments[0] == "--action" and arguments[2] == "--uri":
        if arguments[1] in {
            "evict",
            "pin",
            "unpin",
        }:
            return arguments[1], arguments[3]
    raise ValueError("invalid desktop action")


def _relay_result(profile: Profile, name: str) -> None:
    if name not in _RESULT_MESSAGES:
        raise ValueError("invalid desktop result")
    try:
        subprocess.Popen(
            [_PROGRAM_NAME, "--profile", profile.id, "--result", name],
            stdin=subprocess.DEVNULL,
            stdout=subprocess.DEVNULL,
            stderr=subprocess.DEVNULL,
            start_new_session=True,
        )
    except OSError:
        pass


def _described_pin(response: object, uri: str) -> dict[str, object] | None:
    if not isinstance(response, dict) or set(response) != {"items"}:
        return None
    items = response["items"]
    expected = {"uri", "cached", "pinned", "busy", "recoverable"}
    if not isinstance(items, list) or len(items) != 1:
        return None
    item = items[0]
    if (
        not isinstance(item, dict)
        or set(item) != expected
        or item.get("uri") != uri
        or any(type(item.get(name)) is not bool for name in expected - {"uri"})
    ):
        return None
    return item


def _canonical_uuid(value: object) -> bool:
    if not isinstance(value, str):
        return False
    try:
        return str(UUID(value)) == value
    except ValueError:
        return False


def _upload_page(response: object) -> tuple[list[dict[str, object]], str | None]:
    expected = {"id", "name", "state", "size", "error", "revision"}
    if (
        not isinstance(response, dict)
        or set(response) != {"items", "next"}
        or not isinstance(response["items"], list)
        or len(response["items"]) > 32
    ):
        raise ValueError("invalid Pending uploads response")
    items = response["items"]
    for item in items:
        if (
            not isinstance(item, dict)
            or set(item) != expected
            or not _canonical_uuid(item["id"])
            or not isinstance(item["name"], str)
            or item["state"] not in _UPLOAD_STATES
            or not (
                item["size"] is None
                or (type(item["size"]) is int and item["size"] >= 0)
            )
            or not (item["error"] is None or item["error"] in _UPLOAD_ERRORS)
            or type(item["revision"]) is not int
            or item["revision"] < 0
        ):
            raise ValueError("invalid Pending uploads response")
    next_id = response.get("next")
    if next_id is not None and not _canonical_uuid(next_id):
        raise ValueError("invalid Pending uploads response")
    return items, next_id


async def _fetch_uploads(profile: Profile) -> str:
    after: str | None = None
    seen: set[str] = set()
    lines: list[str] = []
    while True:
        items, next_id = _upload_page(
            await run_action(profile, "uploads", after)
        )
        lines.extend(
            " ".join(
                (
                    f"id={item['id']}",
                    f"name={json.dumps(item['name'], ensure_ascii=False)}",
                    f"state={item['state']}",
                    f"size={json.dumps(item['size'])}",
                    f"error={json.dumps(item['error'], ensure_ascii=False)}",
                    f"revision={item['revision']}",
                )
            )
            for item in items
        )
        if next_id is None:
            return "\n".join(lines)
        if next_id in seen:
            raise ValueError("invalid Pending uploads response")
        seen.add(next_id)
        after = next_id


async def _run_action_command(
    profile: Profile, action: str, uri: str | None
) -> int:
    try:
        result = await run_action(profile, action, uri)
    except Exception:
        _relay_result(profile, f"{action}-error")
        return 1

    if action == "status":
        expected = {
            "total",
            "visible",
            "missing_size",
            "trashed",
            "hidden",
            "offline",
            "pending_uploads",
            "upload_quarantined",
            "online",
            "mutation_enabled",
            "lifecycle",
            "mounted",
            "upload_attention",
        }
        booleans = {"online", "mutation_enabled", "mounted"}
        strings = {"lifecycle"}
        valid = (
            isinstance(result, dict)
            and set(result) == expected
            and all(type(result[name]) is bool for name in booleans)
            and result["lifecycle"] in {"enabled", "draining", "disabled"}
            and all(
                type(result[name]) is int
                for name in expected - booleans - strings
            )
        )
        _relay_result(
            profile,
            f"status-{'online' if result['online'] else 'offline'}"
            if valid
            else "status-error"
        )
        return 0 if valid else 1
    if action == "refresh":
        valid = result == {"scheduled": True}
        _relay_result(profile, "refresh-ok" if valid else "refresh-error")
        return 0 if valid else 1
    if action == "evict":
        valid = (
            isinstance(result, dict)
            and set(result) == {"evicted"}
            and type(result["evicted"]) is bool
        )
        _relay_result(profile, "evict-ok" if valid else "evict-error")
        return 0 if valid else 1
    if (
        action not in {"pin", "unpin"}
        or not isinstance(result, dict)
        or set(result) != {"pinned", "cached", "busy", "scheduled"}
        or any(type(result.get(name)) is not bool for name in result)
        or uri is None
    ):
        _relay_result(profile, f"{action}-error")
        return 1
    if action == "unpin" and result["pinned"] is not False:
        _relay_result(profile, "unpin-error")
        return 1
    if action == "unpin":
        _relay_result(
            profile, "unpin-cached" if result["cached"] else "unpin-ok"
        )
        return 0
    if action == "pin" and result["pinned"] is not True:
        _relay_result(profile, "pin-error")
        return 1
    if action == "pin" and result["cached"] is True and result["busy"] is False:
        _relay_result(profile, "pin-cached")
        return 0
    with trio.move_on_after(_ACTION_WAIT_SECONDS) as wait:
        while True:
            response = None
            try:
                response = await run_action(profile, "describe", [uri])
                state = _described_pin(response, uri)
            except Exception:
                state = None
            if state is None:
                _relay_result(profile, "pin-unknown")
                return 1
            if state["busy"] is True:
                await trio.sleep(_PIN_POLL_SECONDS)
                continue
            if state["pinned"] is False:
                _relay_result(profile, "pin-cancelled")
                return 0
            if state["cached"] is True:
                _relay_result(profile, "pin-cached")
                return 0
            _relay_result(profile, "pin-retry")
            return 1
    assert wait.cancelled_caught
    _relay_result(profile, "pin-timeout")
    return 124


class _Worker:
    def __init__(self) -> None:
        self._executor = ThreadPoolExecutor(
            max_workers=1,
            thread_name_prefix="immich-on-demand-desktop",
        )
        self._lock = threading.Lock()
        self._pending = 0
        self._closed = False

    def submit(self, operation, callback) -> bool:
        with self._lock:
            if self._closed or self._pending >= 2:
                return False
            self._pending += 1
            future = self._executor.submit(operation)
        future.add_done_callback(
            lambda completed: self._complete(completed, callback)
        )
        return True

    def _complete(self, future: Future, callback) -> None:
        try:
            result = future.result()
            success = True
        except Exception:
            result = None
            success = False
        with self._lock:
            self._pending -= 1
            if self._closed:
                return
        GLib.idle_add(callback, success, result)

    def close(self) -> None:
        with self._lock:
            self._closed = True
        self._executor.shutdown(wait=False, cancel_futures=True)


class DesktopApplication(Adw.Application):
    def __init__(self) -> None:
        super().__init__(
            application_id=_APPLICATION_ID,
            flags=Gio.ApplicationFlags.HANDLES_COMMAND_LINE,
        )
        self._worker = _Worker()
        self._controller_window = None
        self._controller_list = None
        self._controller_message = None
        self._controller_rows: list[object] = []
        self._controller_views: tuple[ProfileView, ...] = ()
        self._controller_loaded = False
        self._controller_refresh_pending = False
        self._controller_clear_focus = False
        self._controller_add = None
        self._controller_poll = 0
        self._controller_layer_shell = False
        self._controller_header = None
        self._controller_stack = None
        self._controller_close_on_blur = False
        self._controller_was_active = False
        self._notified_attention: set[str] = set()
        self._reconciled: set[str] = set()
        self._status_icon = None
        self._add_page = None
        self._add_entries: dict[str, object] = {}
        self._add_pending = False
        self._add_button = None
        self._add_cancel = None
        self._add_enabled = None
        self._add_remote_delete = None
        self._add_message = None
        self._settings_page = None
        self._settings_back = None
        self._settings_mount_choose = None
        self._remove_window = None
        self._remove_entry = None
        self._remove_message = None
        self._remove_button = None
        self._profile: Profile | None = None
        self._profiles: tuple[Profile, ...] = ()
        self._profile_generation = 0
        self._profile_controls: list[object] = []
        self._entries: dict[str, object] = {}
        self._remote_delete = None
        self._restore_entry = None
        self._restore_button = None
        self._uploads_label = None
        self._uploads_refresh_button = None
        self._upload_id_entry = None
        self._upload_name_entry = None
        self._upload_revision_entry = None
        self._retry_upload_button = None
        self._cancel_upload_button = None
        self._message = None
        self._save_button = None
        self._save_message = None

    def do_startup(self) -> None:
        Adw.Application.do_startup(self)
        provider = Gtk.CssProvider()
        provider.load_from_string(_CONTROLLER_CSS)
        Gtk.StyleContext.add_provider_for_display(
            Gdk.Display.get_default(),
            provider,
            Gtk.STYLE_PROVIDER_PRIORITY_APPLICATION,
        )
        self.hold()
        for name, callback in (
            ("open", lambda *_args: self.do_activate()),
            ("add", lambda *_args: self._open_add()),
            ("quit", lambda *_args: self.quit()),
        ):
            action = Gio.SimpleAction.new(name, None)
            action.connect("activate", callback)
            self.add_action(action)
        profile_action = Gio.SimpleAction.new(
            "open-uploads", GLib.VariantType.new("s")
        )
        profile_action.connect("activate", self._open_profile_action)
        self.add_action(profile_action)
        self._refresh_controller()
        self._controller_poll = GLib.timeout_add_seconds(
            2, self._refresh_controller
        )

    def do_dbus_register(self, connection, object_path) -> bool:
        if not Gio.Application.do_dbus_register(self, connection, object_path):
            return False
        from .status_icon import StatusIcon

        self._status_icon = StatusIcon(
            connection,
            self._open_controller,
            self._open_add,
            self.quit,
        )
        return True

    def do_dbus_unregister(self, connection, object_path) -> None:
        if self._status_icon is not None:
            self._status_icon.close()
            self._status_icon = None
        Gio.Application.do_dbus_unregister(self, connection, object_path)

    def do_activate(self) -> None:
        if self._settings_page is None:
            self._build_window()
            self._message.set_text("Select a Library.")
        self._controller_stack.set_visible_child_name("libraries")
        self._present_controller(False)

    def _present_controller(self, from_status_icon: bool) -> None:
        if self._controller_window is None:
            self._build_controller()
        self._controller_close_on_blur = from_status_icon
        self._controller_was_active = self._controller_window.is_active()
        self._controller_clear_focus = from_status_icon
        self._controller_window.set_decorated(not from_status_icon)
        self._controller_header.set_visible(not from_status_icon)
        if self._controller_layer_shell:
            Gtk4LayerShell.set_keyboard_mode(
                self._controller_window,
                Gtk4LayerShell.KeyboardMode.ON_DEMAND,
            )
        self._controller_window.present()
        if self._controller_window.is_active():
            self._controller_active_changed(self._controller_window, None)

    def _open_controller(self, x: int | None, y: int | None) -> None:
        self._present_controller(x is not None and y is not None)

    def do_command_line(self, command_line) -> int:
        arguments = list(command_line.get_arguments())[1:]
        if arguments == ["--background"]:
            return 0
        if arguments == ["--add"]:
            self.activate()
            self._begin_add()
            return 0
        profile = None
        result = None
        view = None
        try:
            if arguments:
                if len(arguments) < 2 or arguments[0] != "--profile":
                    raise ValueError
                profile = select_profile(arguments[1])
                remaining = arguments[2:]
                if remaining:
                    if len(remaining) != 2:
                        raise ValueError
                    option, value = remaining
                    if option == "--result" and value in _RESULT_MESSAGES:
                        result = value
                    elif option == "--view" and value in {"settings", "uploads"}:
                        view = value
                    else:
                        raise ValueError
        except (RuntimeError, ValueError):
            self.activate()
            self._message.set_text("Invalid desktop action.")
            return 2
        self.activate()
        if profile is not None:
            if view is not None:
                opened = (
                    self._open_uploads(profile)
                    if view == "uploads"
                    else self._open_settings(profile)
                )
                return 0 if opened else 2
            if (
                result is not None
                and self._profile is not None
                and self._profile != profile
            ):
                return 0
            if not self._choose_profile(profile):
                self._message.set_text("Library is not available.")
                return 2
        if result is not None:
            self._message.set_text(_RESULT_MESSAGES[result])
        return 0

    def _open_add(self) -> None:
        self.do_activate()
        self._begin_add()

    def _open_profile_action(self, _action, parameter) -> None:
        self.do_activate()
        profile_id = parameter.get_string()
        try:
            profile = select_profile(profile_id)
        except (RuntimeError, ValueError):
            self._controller_message.set_text("Library is not available.")
            return
        self._open_uploads(profile)

    def do_shutdown(self) -> None:
        if self._controller_poll and hasattr(GLib, "source_remove"):
            GLib.source_remove(self._controller_poll)
        if self._status_icon is not None:
            self._status_icon.close()
        self._worker.close()
        Adw.Application.do_shutdown(self)

    def _build_controller(self) -> None:
        self._controller_window = Adw.ApplicationWindow(
            application=self,
            title=_CONTROLLER_TITLE,
            default_width=_CONTROLLER_WIDTH,
        )
        self._controller_window.set_hide_on_close(True)
        self._controller_window.set_resizable(False)
        self._controller_window.connect(
            "notify::is-active", self._controller_active_changed
        )
        self._controller_layer_shell = Gtk4LayerShell.is_supported()
        if self._controller_layer_shell:
            Gtk4LayerShell.init_for_window(self._controller_window)
            Gtk4LayerShell.set_namespace(
                self._controller_window, "immich-on-demand-controller"
            )
            Gtk4LayerShell.set_layer(
                self._controller_window, Gtk4LayerShell.Layer.TOP
            )
            Gtk4LayerShell.set_anchor(
                self._controller_window, Gtk4LayerShell.Edge.TOP, True
            )
            Gtk4LayerShell.set_anchor(
                self._controller_window, Gtk4LayerShell.Edge.RIGHT, True
            )
            Gtk4LayerShell.set_margin(
                self._controller_window,
                Gtk4LayerShell.Edge.TOP,
                _CONTROLLER_EDGE_GAP,
            )
            Gtk4LayerShell.set_margin(
                self._controller_window,
                Gtk4LayerShell.Edge.RIGHT,
                _CONTROLLER_EDGE_GAP,
            )
        content = Gtk.Box(
            orientation=Gtk.Orientation.VERTICAL,
            spacing=12,
            margin_top=12,
            margin_bottom=16,
            margin_start=16,
            margin_end=16,
        )
        _css(content, "controller")
        self._controller_header = Adw.HeaderBar()
        content.append(self._controller_header)
        self._controller_stack = Gtk.Stack()
        overview = Gtk.Box(orientation=Gtk.Orientation.VERTICAL, spacing=12)
        toolbar = Gtk.Box(orientation=Gtk.Orientation.HORIZONTAL)
        toolbar.append(Gtk.Box(hexpand=True))
        add = _icon_button("list-add-symbolic", "Add Library")
        _css(add, "flat", "circular")
        add.connect("clicked", self._begin_add)
        toolbar.append(add)
        overview.append(toolbar)
        self._controller_list = Gtk.Box(
            orientation=Gtk.Orientation.VERTICAL,
            spacing=8,
        )
        profile_scroll = Gtk.ScrolledWindow(
            vexpand=True,
            hscrollbar_policy=Gtk.PolicyType.NEVER,
            max_content_height=480,
            propagate_natural_height=True,
        )
        profile_scroll.set_child(self._controller_list)
        overview.append(profile_scroll)
        self._controller_message = Gtk.Label(label="Loading Libraries…", xalign=0)
        _css(self._controller_message, "dim-label")
        overview.append(self._controller_message)
        self._controller_stack.add_named(overview, "libraries")
        content.append(self._controller_stack)
        self._controller_add = add
        self._controller_window.set_content(content)
        if self._controller_loaded:
            self._render_controller(self._controller_views)

    def _controller_active_changed(self, window, _property) -> None:
        if window.is_active():
            self._controller_was_active = True
            if self._controller_clear_focus:
                self._controller_clear_focus = False
                window.set_focus(None)
        elif (
            self._controller_close_on_blur
            and self._controller_was_active
            and not self._add_pending
            and self._controller_stack.get_visible_child_name() == "libraries"
        ):
            window.close()

    @staticmethod
    def _clear_box(box) -> None:
        if hasattr(box, "get_first_child"):
            child = box.get_first_child()
            while child is not None:
                following = child.get_next_sibling()
                box.remove(child)
                child = following
        elif hasattr(box, "children"):
            box.children.clear()

    def _refresh_controller(self) -> bool:
        if self._controller_refresh_pending:
            return True

        def inspect() -> tuple[ProfileView, ...]:
            available = profiles()
            for profile in available:
                if profile.id in self._reconciled:
                    continue
                try:
                    reconcile_profile(profile)
                except Exception:
                    continue
                self._reconciled.add(profile.id)
            result: list[ProfileView] = []
            for profile in available:
                try:
                    result.append(inspect_profile(profile))
                except Exception:
                    result.append(
                        ProfileView(
                            profile,
                            Path(f"Library {profile.id} (mount unavailable)"),
                            "Immich URL unavailable",
                            ProfileState.FAILED,
                            retryable=False,
                        )
                    )
            return tuple(result)

        self._controller_refresh_pending = True
        if not self._worker.submit(inspect, self._finish_controller_refresh):
            self._controller_refresh_pending = False
            return True
        return True

    def _finish_controller_refresh(
        self, success: bool, result: object
    ) -> bool:
        self._controller_refresh_pending = False
        if not success or not isinstance(result, tuple) or not all(
            isinstance(view, ProfileView) for view in result
        ):
            if self._controller_message is not None:
                self._controller_message.set_text("Could not load Libraries.")
            return False
        changed = not self._controller_loaded or result != self._controller_views
        self._controller_loaded = True
        self._controller_views = result
        self._update_attention_notifications(result)
        if self._status_icon is not None:
            self._status_icon.update(result)
        if self._controller_list is not None and changed:
            self._render_controller(result)
        return False

    def _render_controller(self, result: tuple[ProfileView, ...]) -> None:
        available = tuple(view.profile for view in result)
        if available != self._profiles:
            self._profiles = available
        self._clear_box(self._controller_list)
        self._controller_rows.clear()
        for view in result:
            row = self._profile_row(view)
            self._controller_rows.append(row)
            self._controller_list.append(row)
        self._controller_message.set_text(
            "No Libraries yet." if not result else ""
        )

    def _profile_row(self, view: ProfileView):
        row = Gtk.Box(orientation=Gtk.Orientation.HORIZONTAL, spacing=12)
        _css(row, "card", "profile-row")
        details = Gtk.Box(
            orientation=Gtk.Orientation.VERTICAL, spacing=2, hexpand=True
        )
        path = Gtk.Label(label=str(view.path), xalign=0)
        _css(path, "heading")
        path.set_ellipsize(Pango.EllipsizeMode.END)
        path.set_max_width_chars(44)
        path.set_tooltip_text(str(view.path))
        details.append(path)
        server = Gtk.Label(label=view.server_origin, xalign=0)
        _css(server, "dim-label", "caption")
        server.set_ellipsize(Pango.EllipsizeMode.END)
        server.set_max_width_chars(44)
        server.set_tooltip_text(view.server_origin)
        details.append(server)
        row.append(details)
        state = Gtk.Label(label=view.state.value)
        semantic = {
            ProfileState.MOUNTED: "success",
            ProfileState.OFFLINE: "warning",
            ProfileState.FINISHING: "warning",
            ProfileState.NEEDS_ATTENTION: "error",
            ProfileState.FAILED: "error",
            ProfileState.ENABLING: "accent",
            ProfileState.DISABLING: "accent",
            ProfileState.DISABLED: "dim-label",
        }[view.state]
        _css(
            state,
            "pill",
            semantic,
            f"state-{view.state.name.lower().replace('_', '-')}",
        )
        row.append(state)
        action = Gtk.Box(orientation=Gtk.Orientation.HORIZONTAL, spacing=6)
        if view.state is not ProfileState.FAILED:
            power_label = f"Power unavailable for {view.profile.id}"
            power_color = "dim-label"
            if view.state is ProfileState.DISABLED:
                power_label = f"Enable {view.profile.id}"
                power_color = "error"
            elif view.state in {ProfileState.MOUNTED, ProfileState.OFFLINE}:
                power_label = f"Disable {view.profile.id}"
                power_color = "success"
            power = _icon_button("system-shutdown-symbolic", power_label)
            _css(power, "flat", "circular", power_color)
            if view.state is ProfileState.DISABLED:
                power.connect(
                    "clicked", lambda _button, selected=view.profile: self._enable(selected)
                )
            elif view.state in {
                ProfileState.MOUNTED,
                ProfileState.OFFLINE,
            }:
                power.connect(
                    "clicked", lambda _button, selected=view.profile: self._disable(selected)
                )
            else:
                power.set_sensitive(False)
            action.append(power)
        if view.state is ProfileState.FAILED and view.retryable:
            retry = _icon_button(
                "view-refresh-symbolic", f"Retry {view.profile.id}"
            )
            _css(retry, "flat", "circular")
            retry.connect(
                "clicked",
                lambda _button, selected=view.profile: self._profile_operation(
                    selected, retry_profile, f"Retrying {selected.id}…"
                ),
            )
            action.append(retry)
        if view.state is ProfileState.DISABLED:
            remove = Gtk.Button(label="Remove")
            _css(remove, "destructive-action")
            remove.connect(
                "clicked", lambda _button, selected=view.profile: self._confirm_remove(selected)
            )
            action.append(remove)
        if view.pending_uploads or view.state in {
            ProfileState.FINISHING,
            ProfileState.NEEDS_ATTENTION,
        }:
            uploads = Gtk.Button(label="Uploads")
            uploads.connect(
                "clicked",
                lambda _button, selected=view.profile: self._open_uploads(selected),
            )
            action.append(uploads)
        settings_button = _icon_button(
            "preferences-system-symbolic", f"Settings for {view.profile.id}"
        )
        _css(settings_button, "flat", "circular")
        settings_button.connect(
            "clicked", lambda _button, selected=view.profile: self._open_settings(selected)
        )
        action.append(settings_button)
        row.append(action)
        return row

    def _profile_operation(self, profile: Profile, operation, pending: str) -> None:
        self._controller_message.set_text(pending)
        if not self._worker.submit(
            lambda: operation(profile), self._finish_profile_operation
        ):
            self._controller_message.set_text("Controller is busy.")

    def _finish_profile_operation(self, success: bool, _result: object) -> bool:
        self._controller_message.set_text(
            "" if success else "The Library action failed."
        )
        self._refresh_controller()
        return False

    def _enable(self, profile: Profile) -> None:
        self._profile_operation(profile, enable_profile, f"Enabling {profile.id}…")

    def _disable(self, profile: Profile) -> None:
        self._profile_operation(
            profile, disable_profile, f"Disabling {profile.id}…"
        )

    def _open_settings(self, profile: Profile) -> bool:
        if self._settings_page is None:
            self._build_window()
        if not self._choose_profile(profile):
            if self._controller_message is not None:
                self._controller_message.set_text("Library is not available.")
            return False
        self._controller_stack.set_visible_child_name("settings")
        self._present_controller(self._controller_close_on_blur)
        return True

    def _close_settings(self, _button=None) -> None:
        self._controller_stack.set_visible_child_name("libraries")

    def _open_uploads(self, profile: Profile) -> bool:
        if not self._open_settings(profile):
            return False
        self._submit_upload_refresh(profile, self._profile_generation)
        return True

    def _begin_add(self, _button=None) -> None:
        if self._add_page is not None:
            self._controller_stack.set_visible_child_name("add")
            return
        content = Gtk.Box(orientation=Gtk.Orientation.VERTICAL, spacing=12)
        heading = Gtk.Label(label="Connect an Immich Library", xalign=0)
        _css(heading, "title-1")
        content.append(heading)
        grid = Gtk.Grid(column_spacing=12, row_spacing=10)
        content.append(grid)
        fields = (
            ("profile_id", "Library ID", True),
            ("server_url", "Immich URL", True),
            ("mount_path", "Library folder", True),
            ("read_key", "Read-only API key", False),
            ("mutation_key", "Mutation API key", False),
        )
        for row, (name, label, visible) in enumerate(fields):
            field_label = Gtk.Label(label=label, xalign=0)
            grid.attach(field_label, 0, row, 1, 1)
            entry = Gtk.Entry(hexpand=True)
            field_label.set_mnemonic_widget(entry)
            entry.set_visibility(visible)
            if name == "mount_path" and hasattr(entry, "set_editable"):
                entry.set_editable(False)
            grid.attach(entry, 1, row, 1, 1)
            self._add_entries[name] = entry
        choose = Gtk.Button(label="Choose…")
        choose.connect("clicked", self._choose_add_mount)
        grid.attach(choose, 2, 2, 1, 1)
        self._add_remote_delete = Gtk.CheckButton(
            label="Allow delete and replacement"
        )
        content.append(self._add_remote_delete)
        self._add_enabled = Gtk.CheckButton(label="Enable after adding")
        self._add_enabled.set_active(True)
        content.append(self._add_enabled)
        self._add_message = Gtk.Label(label="", xalign=0)
        _css(self._add_message, "dim-label")
        content.append(self._add_message)
        actions = Gtk.Box(orientation=Gtk.Orientation.HORIZONTAL, spacing=8)
        cancel = Gtk.Button(label="Cancel")
        cancel.connect("clicked", lambda _button: self._close_add())
        actions.append(cancel)
        create = Gtk.Button(label="Add Library")
        _css(create, "suggested-action")
        create.connect("clicked", self._create_add_profile)
        actions.append(create)
        self._add_cancel = cancel
        self._add_button = create
        content.append(actions)
        self._add_page = content
        self._controller_stack.add_named(content, "add")
        self._controller_stack.set_visible_child_name("add")

    def _close_add(self) -> None:
        if not self._add_closed():
            self._controller_stack.set_visible_child_name("libraries")

    def _add_closed(self, *_arguments) -> bool:
        if self._add_pending:
            return True
        for name in ("read_key", "mutation_key"):
            entry = self._add_entries.get(name)
            if entry is not None:
                entry.set_text("")
        if self._add_page is not None:
            self._controller_stack.remove(self._add_page)
        self._add_page = None
        self._add_entries = {}
        self._add_enabled = None
        self._add_remote_delete = None
        self._add_message = None
        self._add_button = None
        self._add_cancel = None
        return False

    def _choose_add_mount(self, _button) -> None:
        self._choose_mount(
            self._add_entries["mount_path"],
            self._add_message,
            "Choose an empty Library folder",
        )

    def _choose_mount(self, entry, message, title: str) -> None:
        dialog = Gtk.FileDialog(title=title)
        parent = self._controller_window
        if self._controller_layer_shell:
            Gtk4LayerShell.set_layer(
                self._controller_window, Gtk4LayerShell.Layer.BOTTOM
            )
            parent = None
        try:
            dialog.select_folder(
                parent,
                None,
                lambda selected, result: self._finish_mount(
                    selected, result, entry, message
                ),
            )
        except Exception:
            if self._controller_layer_shell:
                Gtk4LayerShell.set_layer(
                    self._controller_window, Gtk4LayerShell.Layer.TOP
                )
            raise

    def _finish_mount(self, dialog, result, entry, message) -> None:
        try:
            selected = dialog.select_folder_finish(result)
            path = selected.get_path()
            if not path:
                raise ValueError
            entry.set_text(path)
            message.set_text("")
        except Exception:
            message.set_text("No Library folder was selected.")
        finally:
            if self._controller_layer_shell:
                Gtk4LayerShell.set_layer(
                    self._controller_window, Gtk4LayerShell.Layer.TOP
                )

    def _create_add_profile(self, _button) -> None:
        if self._add_pending:
            return
        try:
            settings = Settings(
                self._add_entries["server_url"].get_text().strip(),
                Path(self._add_entries["mount_path"].get_text()).resolve(),
                remote_delete=self._add_remote_delete.get_active(),
            )
            profile_id = self._add_entries["profile_id"].get_text().strip()
            read_key = self._add_entries["read_key"].get_text()
            mutation_key = self._add_entries["mutation_key"].get_text()
            enabled = self._add_enabled.get_active()
        except (OSError, TypeError, ValueError):
            self._add_message.set_text("Check the Library ID, URL, and folder.")
            return
        if not self._worker.submit(
            lambda: create_profile(
                profile_id,
                settings,
                read_key,
                mutation_key,
                enabled=enabled,
            ),
            self._finish_add_profile,
        ):
            self._add_message.set_text("Controller is busy.")
            return
        self._add_pending = True
        self._add_button.set_sensitive(False)
        self._add_cancel.set_sensitive(False)
        self._add_entries["read_key"].set_text("")
        self._add_entries["mutation_key"].set_text("")
        self._add_message.set_text("Adding Library…")

    def _finish_add_profile(self, success: bool, result: object) -> bool:
        self._add_pending = False
        if not success or not isinstance(result, Profile):
            if self._add_message is not None:
                self._add_message.set_text("Could not add the Library.")
                self._add_button.set_sensitive(True)
                self._add_cancel.set_sensitive(True)
            return False
        self._close_add()
        self._refresh_controller()
        return False

    def _confirm_remove(self, profile: Profile) -> None:
        view = next(
            (candidate for candidate in self._controller_views if candidate.profile == profile),
            None,
        )
        if view is None or view.state is not ProfileState.DISABLED:
            self._controller_message.set_text(
                "The Library must be Disabled before removal."
            )
            return
        if self._remove_window is not None:
            self._remove_window.close()
        self._remove_window = Adw.ApplicationWindow(
            application=self,
            title="Remove Library",
            default_width=480,
        )
        self._remove_window.connect("close-request", self._remove_closed)
        if hasattr(self._remove_window, "set_transient_for"):
            self._remove_window.set_transient_for(self._controller_window)
            self._remove_window.set_modal(True)
        content = Gtk.Box(orientation=Gtk.Orientation.VERTICAL, spacing=12)
        content.append(Adw.HeaderBar())
        heading = Gtk.Label(label="Remove this Library?", xalign=0)
        _css(heading, "title-1")
        content.append(heading)
        path = Gtk.Label(label=str(view.path), xalign=0)
        path.set_ellipsize(Pango.EllipsizeMode.END)
        path.set_max_width_chars(44)
        path.set_tooltip_text(str(view.path))
        content.append(path)
        server = Gtk.Label(label=view.server_origin, xalign=0)
        _css(server, "dim-label")
        server.set_ellipsize(Pango.EllipsizeMode.END)
        server.set_max_width_chars(44)
        server.set_tooltip_text(view.server_origin)
        content.append(server)
        warning = Gtk.Label(
            label=(
                "This removes local settings, credentials, catalog, uploads, and "
                "cached files. Immich is not changed."
            ),
            xalign=0,
        )
        warning.set_wrap(True)
        content.append(warning)
        confirm_label = Gtk.Label(label=f"Type {profile.id} to confirm", xalign=0)
        content.append(confirm_label)
        self._remove_entry = Gtk.Entry(hexpand=True)
        confirm_label.set_mnemonic_widget(self._remove_entry)
        content.append(self._remove_entry)
        self._remove_message = Gtk.Label(label="", xalign=0)
        _css(self._remove_message, "error")
        content.append(self._remove_message)
        actions = Gtk.Box(orientation=Gtk.Orientation.HORIZONTAL, spacing=8)
        cancel = Gtk.Button(label="Cancel")
        cancel.connect("clicked", lambda _button: self._close_remove())
        actions.append(cancel)
        self._remove_button = Gtk.Button(label="Remove permanently")
        _css(self._remove_button, "destructive-action")
        self._remove_button.connect(
            "clicked", lambda _button: self._remove_confirmed(profile)
        )
        actions.append(self._remove_button)
        content.append(actions)
        self._remove_window.set_content(content)
        self._remove_window.present()

    def _remove_confirmed(self, profile: Profile) -> None:
        if self._remove_entry.get_text() != profile.id:
            self._remove_message.set_text(
                f"Type {profile.id} exactly to remove this Library."
            )
            return
        self._close_remove()
        self._profile_operation(profile, remove_profile, f"Removing {profile.id}…")

    def _close_remove(self) -> None:
        window = self._remove_window
        self._remove_closed()
        if window is not None:
            window.close()

    def _remove_closed(self, *_arguments) -> bool:
        if self._remove_entry is not None:
            self._remove_entry.set_text("")
        self._remove_window = None
        self._remove_entry = None
        self._remove_message = None
        self._remove_button = None
        return False

    def _update_attention_notifications(
        self, views: tuple[ProfileView, ...]
    ) -> None:
        attention = {
            view.profile.id
            for view in views
            if view.state is ProfileState.NEEDS_ATTENTION
        }
        if not hasattr(Gio, "Notification"):
            self._notified_attention = attention
            return
        for profile_id in attention - self._notified_attention:
            notification = Gio.Notification.new("Upload needs attention")
            notification.set_body(
                f"Library {profile_id} has a Pending upload that cannot continue."
            )
            notification.set_default_action_and_target(
                "app.open-uploads", GLib.Variant("s", profile_id)
            )
            self.send_notification(f"upload-attention-{profile_id}", notification)
        for profile_id in self._notified_attention - attention:
            self.withdraw_notification(f"upload-attention-{profile_id}")
        self._notified_attention = attention

    def _build_window(self) -> None:
        if self._controller_window is None:
            self._build_controller()
        content = Gtk.Box(orientation=Gtk.Orientation.VERTICAL, spacing=12)
        toolbar = Gtk.Box(orientation=Gtk.Orientation.HORIZONTAL, spacing=8)
        self._settings_back = _icon_button(
            "go-previous-symbolic", "Back to Libraries"
        )
        _css(self._settings_back, "flat", "circular")
        self._settings_back.connect("clicked", self._close_settings)
        toolbar.append(self._settings_back)
        toolbar.append(Gtk.Box(hexpand=True))
        self._save_message = Gtk.Label(label="", xalign=1)
        _css(self._save_message, "caption")
        toolbar.append(self._save_message)
        self._save_button = Gtk.Button(label="Save Settings")
        _css(self._save_button, "suggested-action")
        self._save_button.connect("clicked", self._save_settings)
        self._profile_controls.append(self._save_button)
        toolbar.append(self._save_button)
        content.append(toolbar)
        grid = Gtk.Grid(
            column_spacing=12,
            row_spacing=8,
            margin_top=12,
            margin_bottom=12,
            margin_start=12,
            margin_end=12,
        )
        scroll = Gtk.ScrolledWindow(
            vexpand=True,
            hscrollbar_policy=Gtk.PolicyType.NEVER,
            max_content_height=600,
            propagate_natural_height=True,
        )
        scroll.set_child(grid)
        content.append(scroll)

        try:
            self._profiles = profiles()
        except Exception:
            self._profiles = ()

        fields = (
            ("server_url", "Server URL", True),
            ("mount_path", "Mount path", True),
            ("cache_max_bytes", "Cache limit (bytes)", True),
            ("cache_max_age_seconds", "Cache maximum age (seconds)", True),
            ("minimum_free_bytes", "Minimum free space (bytes)", True),
            ("refresh_seconds", "Refresh interval (seconds)", True),
            ("read_only_key", "Read-only API key", False),
            ("mutation_key", "Mutation API key", False),
        )
        for row, (name, label, visible) in enumerate(fields):
            grid.attach(Gtk.Label(label=label, xalign=0), 0, row, 1, 1)
            entry = Gtk.Entry(hexpand=True)
            entry.set_visibility(visible)
            if name == "mount_path" and hasattr(entry, "set_editable"):
                entry.set_editable(False)
            grid.attach(entry, 1, row, 1, 1)
            self._entries[name] = entry
            self._profile_controls.append(entry)
            if name == "mount_path":
                self._settings_mount_choose = Gtk.Button(label="Choose…")
                self._settings_mount_choose.connect(
                    "clicked", self._choose_settings_mount
                )
                grid.attach(self._settings_mount_choose, 2, row, 1, 1)
                self._profile_controls.append(self._settings_mount_choose)

        self._remote_delete = Gtk.CheckButton(label="Allow delete and replacement")
        self._profile_controls.append(self._remote_delete)
        grid.attach(self._remote_delete, 1, len(fields) + 1, 1, 1)
        grid.attach(
            Gtk.Label(label="Restore asset UUID", xalign=0),
            0,
            len(fields) + 2,
            1,
            1,
        )
        restore_controls = Gtk.Box(orientation=Gtk.Orientation.HORIZONTAL, spacing=8)
        self._restore_entry = Gtk.Entry(hexpand=True)
        restore_controls.append(self._restore_entry)
        self._restore_button = Gtk.Button(label="Restore Asset")
        self._restore_button.connect("clicked", self._restore_asset)
        self._profile_controls.extend((self._restore_entry, self._restore_button))
        restore_controls.append(self._restore_button)
        grid.attach(restore_controls, 1, len(fields) + 2, 1, 1)
        grid.attach(
            Gtk.Label(label="Pending uploads", xalign=0),
            0,
            len(fields) + 3,
            1,
            1,
        )
        self._uploads_refresh_button = Gtk.Button(label="Refresh")
        self._uploads_refresh_button.connect("clicked", self._refresh_uploads)
        self._profile_controls.append(self._uploads_refresh_button)
        grid.attach(self._uploads_refresh_button, 1, len(fields) + 3, 1, 1)
        self._uploads_label = Gtk.Label(
            label="Pending uploads not loaded.", xalign=0, selectable=True
        )
        grid.attach(self._uploads_label, 0, len(fields) + 4, 2, 1)
        grid.attach(
            Gtk.Label(label="Pending upload UUID", xalign=0),
            0,
            len(fields) + 5,
            1,
            1,
        )
        self._upload_id_entry = Gtk.Entry(hexpand=True)
        self._profile_controls.append(self._upload_id_entry)
        grid.attach(self._upload_id_entry, 1, len(fields) + 5, 1, 1)
        grid.attach(
            Gtk.Label(label="Current revision", xalign=0),
            0,
            len(fields) + 6,
            1,
            1,
        )
        self._upload_revision_entry = Gtk.Entry(hexpand=True)
        self._profile_controls.append(self._upload_revision_entry)
        grid.attach(self._upload_revision_entry, 1, len(fields) + 6, 1, 1)
        grid.attach(
            Gtk.Label(label="Exact name for Cancel", xalign=0),
            0,
            len(fields) + 7,
            1,
            1,
        )
        self._upload_name_entry = Gtk.Entry(hexpand=True)
        self._profile_controls.append(self._upload_name_entry)
        grid.attach(self._upload_name_entry, 1, len(fields) + 7, 1, 1)
        upload_controls = Gtk.Box(orientation=Gtk.Orientation.HORIZONTAL, spacing=8)
        self._retry_upload_button = Gtk.Button(label="Retry Upload")
        self._retry_upload_button.connect("clicked", self._retry_upload)
        upload_controls.append(self._retry_upload_button)
        self._cancel_upload_button = Gtk.Button(label="Cancel Upload")
        self._cancel_upload_button.connect("clicked", self._cancel_upload)
        self._profile_controls.extend(
            (self._retry_upload_button, self._cancel_upload_button)
        )
        upload_controls.append(self._cancel_upload_button)
        grid.attach(upload_controls, 1, len(fields) + 8, 1, 1)
        self._message = Gtk.Label(label="", xalign=0)
        grid.attach(self._message, 0, len(fields) + 9, 2, 1)
        self._settings_page = content
        self._controller_stack.add_named(content, "settings")
        self._set_profile_controls_sensitive(False)

    def _choose_settings_mount(self, _button) -> None:
        self._choose_mount(
            self._entries["mount_path"],
            self._message,
            "Choose a Library folder",
        )

    def _set_profile_controls_sensitive(self, sensitive: bool) -> None:
        for control in self._profile_controls:
            control.set_sensitive(sensitive)

    def _clear_profile_form(self) -> None:
        for entry in self._entries.values():
            entry.set_text("")
        for name in ("read_only_key", "mutation_key"):
            self._entries[name].set_placeholder_text(None)
        self._remote_delete.set_active(False)
        self._uploads_label.set_text("Pending uploads not loaded.")
        self._clear_pending_upload_fields()

    def _choose_profile(self, profile: Profile) -> bool:
        if profile not in self._profiles:
            return False
        self._select_profile(profile)
        return True

    def _select_profile(self, profile: Profile) -> None:
        self._profile_generation += 1
        generation = self._profile_generation
        self._profile = profile
        self._save_feedback("")
        self._clear_profile_form()
        self._set_profile_controls_sensitive(False)
        self._message.set_text(f"Loading Library {profile.id}.")

        def load_profile() -> tuple[Settings, frozenset[str] | None]:
            settings = load(profile.config / "config.json")
            try:
                purposes = profile_api_key_purposes(
                    settings, profile_id=profile.id
                )
            except RuntimeError:
                purposes = None
            return settings, purposes

        if not self._worker.submit(
            load_profile,
            lambda success, result: self._finish_load(
                profile, generation, success, result
            ),
        ):
            self._message.set_text("Desktop worker is busy.")

    def _capture_profile(self) -> tuple[Profile, int] | None:
        if self._profile is None:
            self._message.set_text("Select a Library.")
            return None
        return self._profile, self._profile_generation

    def _is_current(self, profile: Profile, generation: int) -> bool:
        return self._profile == profile and self._profile_generation == generation

    def _finish_load(
        self,
        profile: Profile,
        generation: int,
        success: bool,
        result,
    ) -> bool:
        if self._profile != profile or self._profile_generation != generation:
            return False
        if (
            not success
            or not isinstance(result, tuple)
            or len(result) != 2
            or not isinstance(result[0], Settings)
            or (result[1] is not None and not isinstance(result[1], frozenset))
        ):
            if self._message.get_text() == f"Loading Library {profile.id}.":
                self._message.set_text(f"Could not load Library {profile.id}.")
            return False
        settings, purposes = result
        values = {
            "server_url": settings.server_url,
            "mount_path": str(settings.mount_path),
            "cache_max_bytes": str(settings.cache_max_bytes),
            "cache_max_age_seconds": str(settings.cache_max_age_seconds),
            "minimum_free_bytes": str(settings.minimum_free_bytes),
            "refresh_seconds": str(settings.refresh_seconds),
        }
        for name, value in values.items():
            self._entries[name].set_text(value)
        self._remote_delete.set_active(settings.remote_delete)
        for name, purpose in (
            ("read_only_key", "read-only"),
            ("mutation_key", "mutation"),
        ):
            placeholder = (
                "Status unavailable"
                if purposes is None
                else _STORED_KEY_MASK
                if purpose in purposes
                else "Not configured"
            )
            self._entries[name].set_placeholder_text(placeholder)
        self._set_profile_controls_sensitive(True)
        if self._message.get_text() == f"Loading Library {profile.id}.":
            self._message.set_text(f"Library {profile.id} loaded.")
        return False

    def _settings_from_form(self) -> Settings:
        return Settings(
            self._entries["server_url"].get_text().strip(),
            Path(self._entries["mount_path"].get_text().strip()),
            cache_max_bytes=int(self._entries["cache_max_bytes"].get_text()),
            cache_max_age_seconds=int(
                self._entries["cache_max_age_seconds"].get_text()
            ),
            minimum_free_bytes=int(
                self._entries["minimum_free_bytes"].get_text()
            ),
            refresh_seconds=int(self._entries["refresh_seconds"].get_text()),
            remote_delete=self._remote_delete.get_active(),
        )

    def _save_settings(self, _button) -> None:
        captured = self._capture_profile()
        if captured is None:
            self._save_feedback("Select a Library.", "error")
            return
        profile, generation = captured
        try:
            settings = self._settings_from_form()
        except (TypeError, ValueError):
            self._save_feedback("Settings are invalid.", "error")
            return
        read_only_key = self._entries["read_only_key"].get_text()
        mutation_key = self._entries["mutation_key"].get_text()
        replacements = frozenset(
            purpose
            for purpose, key in (
                ("read-only", read_only_key),
                ("mutation", mutation_key),
            )
            if key
        )

        def persist() -> Settings:
            update_profile(profile, settings, read_only_key, mutation_key)
            return settings

        if not self._worker.submit(
            persist,
            lambda success, result: self._finish_save(
                profile, generation, replacements, success, result
            ),
        ):
            self._save_feedback("Desktop worker is busy.", "error")
            return
        self._entries["read_only_key"].set_text("")
        self._entries["mutation_key"].set_text("")
        self._save_feedback("Saving…", "dim-label")

    def _save_feedback(self, message: str, style: str | None = None) -> None:
        if self._save_message is None:
            return
        self._save_message.set_text(message)
        _css(self._save_message, "caption", *((style,) if style else ()))

    def _finish_save(
        self,
        profile: Profile,
        generation: int,
        replacements: frozenset[str],
        success: bool,
        _result,
    ) -> bool:
        if not self._is_current(profile, generation):
            return False
        self._save_feedback(
            "Settings saved." if success else "Could not save settings.",
            "success" if success else "error",
        )
        if success:
            for name, purpose in (
                ("read_only_key", "read-only"),
                ("mutation_key", "mutation"),
            ):
                if purpose in replacements:
                    self._entries[name].set_placeholder_text(_STORED_KEY_MASK)
            self._close_settings()
            self._refresh_controller()
        return False

    def _refresh_uploads(self, _button=None) -> None:
        captured = self._capture_profile()
        if captured is None:
            return
        self._submit_upload_refresh(*captured)

    def _submit_upload_refresh(
        self, profile: Profile, generation: int
    ) -> None:
        if not self._is_current(profile, generation):
            return
        if not self._worker.submit(
            lambda: trio.run(_fetch_uploads, profile),
            lambda success, result: self._finish_upload_refresh(
                profile, generation, success, result
            ),
        ):
            self._uploads_label.set_text("Desktop worker is busy.")
            return
        self._uploads_label.set_text("Loading Pending uploads.")

    def _finish_upload_refresh(
        self,
        profile: Profile,
        generation: int,
        success: bool,
        result,
    ) -> bool:
        if not self._is_current(profile, generation):
            return False
        self._uploads_label.set_text(
            (result or "No Pending uploads.")
            if success and isinstance(result, str)
            else "Could not load Pending uploads."
        )
        return False

    def _pending_upload_id(self) -> str:
        upload_id = self._upload_id_entry.get_text()
        if not _canonical_uuid(upload_id):
            raise ValueError
        return upload_id

    def _clear_pending_upload_fields(self) -> None:
        self._upload_id_entry.set_text("")
        self._upload_name_entry.set_text("")
        self._upload_revision_entry.set_text("")

    def _retry_upload(self, _button) -> None:
        captured = self._capture_profile()
        if captured is None:
            return
        profile, generation = captured
        try:
            upload_id = self._pending_upload_id()
        except ValueError:
            self._message.set_text("Pending upload UUID is invalid.")
            return

        if not self._worker.submit(
            lambda: trio.run(run_action, profile, "retry-upload", upload_id),
            lambda success, result: self._finish_retry_upload(
                profile, generation, success, result, upload_id
            ),
        ):
            self._message.set_text("Desktop worker is busy.")
            return
        self._message.set_text("Requesting upload retry.")

    def _finish_retry_upload(
        self,
        profile: Profile,
        generation: int,
        success: bool,
        result,
        upload_id: str,
    ) -> bool:
        if not self._is_current(profile, generation):
            return False
        accepted = (
            success
            and isinstance(result, dict)
            and set(result) == {"id", "scheduled"}
            and result["id"] == upload_id
            and result["scheduled"] is True
        )
        if not accepted:
            self._message.set_text("Could not request upload retry.")
            return False
        self._clear_pending_upload_fields()
        self._message.set_text("Upload retry requested.")
        self._submit_upload_refresh(profile, generation)
        return False

    def _cancel_upload(self, _button) -> None:
        captured = self._capture_profile()
        if captured is None:
            return
        profile, generation = captured
        try:
            upload_id = self._pending_upload_id()
        except ValueError:
            self._message.set_text("Pending upload UUID is invalid.")
            return
        revision_text = self._upload_revision_entry.get_text().strip()
        try:
            revision = int(revision_text)
        except ValueError:
            revision = -1
        if revision < 0:
            self._message.set_text("Pending upload revision is invalid.")
            return
        confirm_name = self._upload_name_entry.get_text()
        if not confirm_name.strip():
            self._message.set_text("Pending upload confirmation name is required.")
            return

        if not self._worker.submit(
            lambda: trio.run(
                run_action,
                profile,
                "cancel-upload",
                upload_id,
                revision,
                confirm_name,
            ),
            lambda success, result: self._finish_cancel_upload(
                profile, generation, success, result, upload_id
            ),
        ):
            self._message.set_text("Desktop worker is busy.")
            return
        self._message.set_text("Requesting Pending upload cancellation.")

    def _finish_cancel_upload(
        self,
        profile: Profile,
        generation: int,
        success: bool,
        result,
        upload_id: str,
    ) -> bool:
        if not self._is_current(profile, generation):
            return False
        accepted = (
            success
            and isinstance(result, dict)
            and set(result) == {"id", "cancelled"}
            and result["id"] == upload_id
            and result["cancelled"] is True
        )
        if not accepted:
            self._message.set_text("Could not cancel Pending upload.")
            return False
        self._clear_pending_upload_fields()
        self._message.set_text("Pending upload cancelled.")
        self._submit_upload_refresh(profile, generation)
        return False

    def _restore_asset(self, _button) -> None:
        captured = self._capture_profile()
        if captured is None:
            return
        profile, generation = captured
        try:
            asset_id = str(UUID(self._restore_entry.get_text().strip()))
        except ValueError:
            self._message.set_text("Restore asset UUID is invalid.")
            return

        def restore():
            return trio.run(run_action, profile, "restore", asset_id)

        if not self._worker.submit(
            restore,
            lambda success, result: self._finish_restore(
                profile, generation, success, result
            ),
        ):
            self._message.set_text("Desktop worker is busy.")
            return
        self._restore_entry.set_text("")
        self._message.set_text("Requesting restore.")

    def _finish_restore(
        self,
        profile: Profile,
        generation: int,
        success: bool,
        result,
    ) -> bool:
        if not self._is_current(profile, generation):
            return False
        confirmed = (
            success
            and isinstance(result, dict)
            and set(result) == {"restored", "scheduled"}
            and result["restored"] is True
            and result["scheduled"] is True
        )
        self._message.set_text(
            "Restore requested." if confirmed else "Could not restore asset."
        )
        return False


def main(argv: list[str] | None = None) -> int:
    arguments = sys.argv[1:] if argv is None else argv
    if (
        len(arguments) >= 3
        and arguments[0] == "--profile"
        and arguments[2] == "--describe"
    ):
        try:
            profile = select_profile(arguments[1])
            response = trio.run(run_action, profile, "describe", arguments[3:])
        except (OSError, RuntimeError, ValueError):
            return 1
        print(json.dumps(response))
        return 0
    if (
        len(arguments) >= 3
        and arguments[0] == "--profile"
        and arguments[2] == "--action"
    ):
        try:
            profile = select_profile(arguments[1])
            action, uri = _parse_action(arguments[2:])
        except (RuntimeError, ValueError):
            return 2
        assert action is not None
        return trio.run(_run_action_command, profile, action, uri)
    if "--action" in arguments:
        return 2
    return DesktopApplication().run([_PROGRAM_NAME, *arguments])
