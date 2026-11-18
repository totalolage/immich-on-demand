import importlib
from pathlib import Path
import queue
import sys
import threading
import types
import unittest
from unittest import mock

from immich_on_demand.profiles import Profile
from immich_on_demand.settings import Settings


ASSET_ID = "12345678-1234-4234-8234-123456789abc"
NEXT_ID = "87654321-4321-4321-8321-cba987654321"


def _profile(profile_id: str) -> Profile:
    root = Path("/profiles") / profile_id
    return Profile(
        profile_id,
        root / "config",
        root / "state",
        root / "data",
        root / "cache",
        root / "runtime",
    )


def _settings(name: str = "home") -> Settings:
    return Settings(
        f"https://{name}.example.test",
        Path(f"/mnt/{name}"),
        cache_max_bytes=123,
        cache_max_age_seconds=456,
        minimum_free_bytes=78,
        refresh_seconds=90,
        remote_delete=True,
    )


class _IdleQueue:
    def __init__(self) -> None:
        self.callbacks: queue.Queue[tuple[object, tuple[object, ...]]] = queue.Queue()
        self.call_threads: list[int] = []

    def idle_add(self, callback, *args):
        self.call_threads.append(threading.get_ident())
        self.callbacks.put((callback, args))
        return self.callbacks.qsize()

    def run_next(self) -> None:
        callback, args = self.callbacks.get(timeout=2)
        callback(*args)


class _RegisterVirtual:
    def __get__(self, _instance, _owner):
        return self

    def __call__(self, application, connection, object_path):
        application.dbus_calls.append(("register", connection, object_path))
        return True


class _UnregisterVirtual:
    def __get__(self, _instance, _owner):
        return self

    def __call__(self, application, connection, object_path):
        application.dbus_calls.append(("unregister", connection, object_path))


class _LifecycleVirtual:
    def __init__(self, name: str) -> None:
        self.name = name

    def __get__(self, _instance, _owner):
        return self

    def __call__(self, application):
        application.lifecycle_calls.append(self.name)


class _GioApplication:
    do_startup = _LifecycleVirtual("gio-startup")
    do_shutdown = _LifecycleVirtual("gio-shutdown")
    do_dbus_register = _RegisterVirtual()
    do_dbus_unregister = _UnregisterVirtual()


class _Application(_GioApplication):
    run_calls: list[list[str]] = []
    do_startup = _LifecycleVirtual("adw-startup")
    do_shutdown = _LifecycleVirtual("adw-shutdown")

    def __init__(self, **properties) -> None:
        self.properties = properties
        self.held = False
        self.actions: list[object] = []
        self.dbus_calls: list[tuple[object, ...]] = []
        self.lifecycle_calls: list[str] = []

    def hold(self) -> None:
        self.held = True

    def add_action(self, action) -> None:
        self.actions.append(action)

    def quit(self) -> None:
        self.properties["quit"] = True

    def activate(self) -> None:
        self.do_activate()

    def run(self, arguments: list[str]) -> int:
        self.run_calls.append(arguments)
        return 17


class _ApplicationWindow:
    def __init__(self, **properties) -> None:
        self.properties = properties
        self.content = None
        self.present_count = 0
        self.closed = False
        self.hide_on_close = False
        self.resizable = True
        self.decorated = True
        self.active = False
        self.focus_history: list[object | None] = []
        self.callbacks = {}

    def set_content(self, content) -> None:
        self.content = content

    def present(self) -> None:
        self.present_count += 1
        self.closed = False

    def close(self) -> None:
        callback = self.callbacks.get("close-request")
        self.closed = callback is None or not callback(self)

    def connect(self, signal: str, callback) -> None:
        self.callbacks[signal] = callback

    def set_hide_on_close(self, value: bool) -> None:
        self.hide_on_close = value

    def set_resizable(self, value: bool) -> None:
        self.resizable = value

    def set_decorated(self, value: bool) -> None:
        self.decorated = value

    def is_active(self) -> bool:
        return self.active

    def set_active(self, value: bool) -> None:
        self.active = value
        callback = self.callbacks.get("notify::is-active")
        if callback is not None:
            callback(self, None)

    def set_focus(self, widget) -> None:
        self.focus_history.append(widget)


class _Container:
    def __init__(self, **properties) -> None:
        self.properties = properties
        self.children: list[object] = []
        self.visible = True

    def append(self, child) -> None:
        self.children.append(child)

    def set_child(self, child) -> None:
        self.children = [child]

    def set_visible(self, value: bool) -> None:
        self.visible = value

class _Stack(_Container):
    def __init__(self, **properties) -> None:
        super().__init__(**properties)
        self.named: dict[str, object] = {}
        self.visible_name = ""

    def add_named(self, child, name: str) -> None:
        self.children.append(child)
        self.named[name] = child
        if not self.visible_name:
            self.visible_name = name

    def remove(self, child) -> None:
        self.children.remove(child)
        for name, candidate in tuple(self.named.items()):
            if candidate is child:
                del self.named[name]

    def set_visible_child_name(self, name: str) -> None:
        self.visible_name = name

    def get_visible_child_name(self) -> str:
        return self.visible_name


class _Grid(_Container):
    def attach(self, child, *_position) -> None:
        self.children.append(child)


class _Entry:
    def __init__(self, **properties) -> None:
        self.properties = properties
        self._text = ""
        self.visible = True
        self.sensitive = True
        self.placeholder_text = None

    def get_text(self) -> str:
        return self._text

    def set_text(self, text: str) -> None:
        self._text = text

    def set_visibility(self, visible: bool) -> None:
        self.visible = visible

    def get_placeholder_text(self):
        return self.placeholder_text

    def set_placeholder_text(self, text) -> None:
        self.placeholder_text = text

    def set_sensitive(self, sensitive: bool) -> None:
        self.sensitive = sensitive

    def set_editable(self, editable: bool) -> None:
        self.properties["editable"] = editable


class _CheckButton:
    def __init__(self, **properties) -> None:
        self.properties = properties
        self._active = False
        self.sensitive = True

    def get_active(self) -> bool:
        return self._active

    def set_active(self, active: bool) -> None:
        self._active = active

    def set_sensitive(self, sensitive: bool) -> None:
        self.sensitive = sensitive


class _Label:
    def __init__(self, **properties) -> None:
        self.properties = properties
        self._text = properties.get("label", "")
        self.css_classes: list[str] = []

    def get_text(self) -> str:
        return self._text

    def set_text(self, text: str) -> None:
        self._text = text

    def set_css_classes(self, classes: list[str]) -> None:
        self.css_classes = classes

    def set_mnemonic_widget(self, widget) -> None:
        self.properties["mnemonic_widget"] = widget

    def set_ellipsize(self, value) -> None:
        self.properties["ellipsize"] = value

    def set_max_width_chars(self, value: int) -> None:
        self.properties["max_width_chars"] = value

    def set_tooltip_text(self, value: str) -> None:
        self.properties["tooltip"] = value

    def set_wrap(self, value: bool) -> None:
        self.properties["wrap"] = value


class _Button:
    def __init__(self, **properties) -> None:
        self.properties = properties
        self._callback = None
        self.sensitive = True
        self.focus_count = 0
        self.css_classes: list[str] = []

    def connect(self, signal: str, callback) -> None:
        if signal != "clicked":
            raise AssertionError(f"unexpected signal: {signal}")
        self._callback = callback

    def click(self) -> None:
        if self._callback is None:
            raise AssertionError("button has no callback")
        self._callback(self)

    def set_sensitive(self, sensitive: bool) -> None:
        self.sensitive = sensitive

    def set_css_classes(self, classes: list[str]) -> None:
        self.css_classes = classes

    def update_property(self, properties, values) -> None:
        self.properties[properties[0]] = values[0]

    def grab_focus(self) -> None:
        self.focus_count += 1


class _SimpleAction:
    def __init__(self, name: str, parameter_type=None) -> None:
        self.name = name
        self.parameter_type = parameter_type
        self.callback = None

    @classmethod
    def new(cls, name: str, parameter_type=None):
        return cls(name, parameter_type)

    def connect(self, signal: str, callback) -> None:
        if signal != "activate":
            raise AssertionError(signal)
        self.callback = callback


class _CssProvider:
    def load_from_string(self, value: str) -> None:
        self.value = value


class _CommandLine:
    def __init__(self, arguments: list[str]) -> None:
        self._arguments = arguments

    def get_arguments(self) -> list[str]:
        return self._arguments


class _FileDialog:
    last = None

    def __init__(self, **properties) -> None:
        self.properties = properties
        self.callback = None
        self.parent = None
        _FileDialog.last = self

    def select_folder(self, parent, _cancellable, callback) -> None:
        self.parent = parent
        self.callback = callback

    def select_folder_finish(self, result):
        return result


class _LayerShell:
    calls: list[tuple[object, ...]] = []
    supported = True
    Edge = types.SimpleNamespace(TOP="top", RIGHT="right")
    Layer = types.SimpleNamespace(TOP="top", BOTTOM="bottom")
    KeyboardMode = types.SimpleNamespace(
        EXCLUSIVE="exclusive", ON_DEMAND="on-demand"
    )

    @classmethod
    def is_supported(cls) -> bool:
        return cls.supported

    @classmethod
    def init_for_window(cls, window) -> None:
        cls.calls.append(("init", window))

    @classmethod
    def set_namespace(cls, window, namespace: str) -> None:
        cls.calls.append(("namespace", window, namespace))

    @classmethod
    def set_layer(cls, window, layer) -> None:
        cls.calls.append(("layer", window, layer))

    @classmethod
    def set_anchor(cls, window, edge, anchored: bool) -> None:
        cls.calls.append(("anchor", window, edge, anchored))

    @classmethod
    def set_margin(cls, window, edge, margin: int) -> None:
        cls.calls.append(("margin", window, edge, margin))

    @classmethod
    def set_keyboard_mode(cls, window, mode) -> None:
        cls.calls.append(("keyboard", window, mode))


def _load_desktop_app():
    idle = _IdleQueue()
    _Application.run_calls.clear()
    _LayerShell.calls.clear()
    _LayerShell.supported = True
    gi = types.ModuleType("gi")
    repository = types.ModuleType("gi.repository")
    gi.require_version = lambda _namespace, _version: None
    repository.Adw = types.SimpleNamespace(
        Application=_Application,
        ApplicationWindow=_ApplicationWindow,
        HeaderBar=_Container,
    )
    repository.Gio = types.SimpleNamespace(
        Application=_GioApplication,
        ApplicationFlags=types.SimpleNamespace(HANDLES_COMMAND_LINE=1),
        SimpleAction=_SimpleAction,
    )
    repository.GLib = types.SimpleNamespace(
        idle_add=idle.idle_add,
        timeout_add=lambda _milliseconds, callback: idle.idle_add(callback),
        timeout_add_seconds=lambda _seconds, _callback: 9,
        source_remove=lambda _source: None,
        VariantType=types.SimpleNamespace(new=lambda value: value),
    )
    repository.Gdk = types.SimpleNamespace(
        Display=types.SimpleNamespace(get_default=lambda: object())
    )
    repository.Gtk = types.SimpleNamespace(
        AccessibleProperty=types.SimpleNamespace(LABEL="accessible-label"),
        Box=_Container,
        Button=_Button,
        CheckButton=_CheckButton,
        Entry=_Entry,
        FileDialog=_FileDialog,
        Grid=_Grid,
        ScrolledWindow=_Container,
        Stack=_Stack,
        Label=_Label,
        Orientation=types.SimpleNamespace(HORIZONTAL=1, VERTICAL=2),
        CssProvider=_CssProvider,
        StyleContext=types.SimpleNamespace(
            add_provider_for_display=lambda *_arguments: None
        ),
        STYLE_PROVIDER_PRIORITY_APPLICATION=600,
        PolicyType=types.SimpleNamespace(NEVER=0),
    )
    repository.Pango = types.SimpleNamespace(
        EllipsizeMode=types.SimpleNamespace(END=3)
    )
    repository.Gtk4LayerShell = _LayerShell
    gi.repository = repository
    sys.modules.pop("immich_on_demand.desktop_app", None)
    with (
        mock.patch("ctypes.CDLL"),
        mock.patch.dict(sys.modules, {"gi": gi, "gi.repository": repository}),
    ):
        module = importlib.import_module("immich_on_demand.desktop_app")
    return module, idle


def _selected_application(module, idle, profile: Profile, settings: Settings):
    with (
        mock.patch.object(module, "profiles", return_value=(profile,)),
        mock.patch.object(module, "load", return_value=settings),
        mock.patch.object(
            module, "profile_api_key_purposes", return_value=frozenset()
        ),
    ):
        application = module.DesktopApplication()
        application._open_settings(profile)
        idle.run_next()
    return application


class DesktopApplicationTests(unittest.TestCase):
    def tearDown(self) -> None:
        sys.modules.pop("immich_on_demand.desktop_app", None)

    def test_no_selection_performs_no_profile_operation(self) -> None:
        module, _idle = _load_desktop_app()
        profile = _profile("home")
        with (
            mock.patch.object(module, "profiles", return_value=(profile,)),
            mock.patch.object(module, "load") as load,
            mock.patch.object(module, "run_action") as run_action,
            mock.patch.object(module, "update_profile") as update_profile,
        ):
            application = module.DesktopApplication()
            application.do_activate()
            application._save_button.click()
            application._uploads_refresh_button.click()
            application._retry_upload_button.click()
            application._cancel_upload_button.click()
            application._restore_button.click()

        self.assertIsNone(application._profile)
        self.assertTrue(
            all(not control.sensitive for control in application._profile_controls)
        )
        self.assertEqual(application._message.get_text(), "Select a Library.")
        load.assert_not_called()
        run_action.assert_not_called()
        update_profile.assert_not_called()
        application.do_shutdown()

    def test_startup_holds_one_hidden_controller_and_installs_actions(self) -> None:
        module, idle = _load_desktop_app()
        with mock.patch.object(module, "profiles", return_value=()):
            application = module.DesktopApplication()
            application.do_startup()
            idle.run_next()

        self.assertTrue(application.held)
        self.assertEqual(
            [action.name for action in application.actions],
            ["open", "add", "quit", "open-uploads"],
        )
        self.assertIsNone(application._controller_window)
        self.assertEqual(application._controller_poll, 9)
        application.do_shutdown()
        self.assertEqual(
            application.lifecycle_calls,
            ["adw-startup", "adw-shutdown"],
        )

    def test_dbus_virtuals_call_the_unbound_gi_base_with_self(self) -> None:
        module, _idle = _load_desktop_app()
        application = module.DesktopApplication()
        connection = object()
        icon = mock.Mock()

        with mock.patch(
            "immich_on_demand.status_icon.StatusIcon", return_value=icon
        ) as status_icon:
            self.assertTrue(application.do_dbus_register(connection, "/application"))
            application.do_dbus_unregister(connection, "/application")

        self.assertEqual(
            application.dbus_calls,
            [
                ("register", connection, "/application"),
                ("unregister", connection, "/application"),
            ],
        )
        status_icon.assert_called_once_with(
            connection,
            application._open_controller,
            application._open_add,
            application.quit,
        )
        icon.close.assert_called_once_with()

    def test_status_controller_uses_niri_on_demand_focus_without_switching(self) -> None:
        module, _idle = _load_desktop_app()
        application = module.DesktopApplication()
        application._open_controller(1900, 16)

        window = application._controller_window
        self.assertEqual(
            module.Gtk4LayerShell.calls[:6],
            [
                ("init", window),
                ("namespace", window, "immich-on-demand-controller"),
                ("layer", window, "top"),
                ("anchor", window, "top", True),
                ("anchor", window, "right", True),
                ("margin", window, "top", 8),
            ],
        )
        self.assertIn(("margin", window, "right", 8), module.Gtk4LayerShell.calls)
        self.assertEqual(
            module.Gtk4LayerShell.calls[-1],
            ("keyboard", window, "on-demand"),
        )
        self.assertEqual(window.present_count, 1)
        self.assertEqual(application._controller_add.focus_count, 0)

        calls = list(module.Gtk4LayerShell.calls)
        window.set_active(True)
        self.assertEqual(module.Gtk4LayerShell.calls, calls)
        self.assertEqual(window.focus_history, [None])
        application.do_shutdown()

    def test_status_controller_is_undecorated_and_closes_on_focus_loss(self) -> None:
        module, idle = _load_desktop_app()
        with mock.patch.object(module, "profiles", return_value=()):
            application = module.DesktopApplication()
            application.do_startup()
            idle.run_next()
            application._open_controller(1900, 16)

        self.assertFalse(application._controller_window.decorated)
        self.assertFalse(application._controller_header.visible)
        labels = []
        pending = [application._controller_window.content]
        while pending:
            widget = pending.pop()
            if isinstance(widget, _Label):
                labels.append(widget.get_text())
            pending.extend(getattr(widget, "children", ()))
        self.assertNotIn("Libraries", labels)
        application._controller_window.set_active(True)
        application._controller_window.set_active(False)
        self.assertTrue(application._controller_window.closed)

        application._open_controller(1900, 16)
        self.assertFalse(application._controller_window.closed)
        self.assertEqual(application._controller_window.present_count, 2)
        self.assertEqual(
            module.Gtk4LayerShell.calls[-1],
            ("keyboard", application._controller_window, "on-demand"),
        )

        application.do_activate()
        self.assertTrue(application._controller_window.decorated)
        self.assertTrue(application._controller_header.visible)
        application.do_shutdown()

    def test_status_icon_can_open_profiles_before_the_settings_window(self) -> None:
        module, idle = _load_desktop_app()
        home = _profile("home")
        view = module.ProfileView(
            home,
            Path("/mnt/home"),
            "https://home.example.test",
            module.ProfileState.MOUNTED,
        )
        with (
            mock.patch.object(module, "profiles", return_value=(home,)),
            mock.patch.object(module, "inspect_profile", return_value=view),
        ):
            application = module.DesktopApplication()
            application.do_startup()
            idle.run_next()
            self.assertIsNone(application._settings_page)
            application._open_controller(1900, 16)

        self.assertEqual(len(application._controller_rows), 1)
        self.assertEqual(application._controller_message.get_text(), "")
        application.do_shutdown()

    def test_controller_renders_path_url_state_and_actions_for_each_profile(self) -> None:
        module, idle = _load_desktop_app()
        home = _profile("home")
        view = module.ProfileView(
            home,
            Path("/mnt/home"),
            "https://home.example.test",
            module.ProfileState.MOUNTED,
        )
        with (
            mock.patch.object(module, "profiles", return_value=(home,)),
            mock.patch.object(module, "inspect_profile", return_value=view),
        ):
            application = module.DesktopApplication()
            application.do_activate()
            application._refresh_controller()
            idle.run_next()

        self.assertEqual(application._controller_window.present_count, 1)
        self.assertTrue(application._controller_window.hide_on_close)
        def descendants(widget):
            yield widget
            for child in getattr(widget, "children", ()):
                yield from descendants(child)

        labels = [
            child
            for row in application._controller_rows
            for child in descendants(row)
            if isinstance(child, _Label)
        ]
        self.assertEqual(
            [label.get_text() for label in labels],
            ["/mnt/home", "https://home.example.test", "Mounted"],
        )
        buttons = [
            child
            for row in application._controller_rows
            for child in descendants(row)
            if isinstance(child, _Button)
        ]
        self.assertEqual(
            [button.properties.get("icon_name") for button in buttons],
            ["system-shutdown-symbolic", "preferences-system-symbolic"],
        )
        self.assertEqual(
            [button.properties["accessible-label"] for button in buttons],
            ["Disable home", "Settings for home"],
        )
        self.assertIn("success", buttons[0].css_classes)
        self.assertEqual(
            application._controller_add.properties["icon_name"],
            "list-add-symbolic",
        )
        self.assertEqual(
            application._controller_window.content.properties["margin_top"], 12
        )
        self.assertEqual(application._controller_add.focus_count, 0)
        original_row = application._controller_rows[0]
        with (
            mock.patch.object(module, "profiles", return_value=(home,)),
            mock.patch.object(module, "inspect_profile", return_value=view),
        ):
            application._refresh_controller()
            idle.run_next()
        self.assertIs(application._controller_rows[0], original_row)

        failed = module.ProfileView(
            home,
            Path("/mnt/home"),
            "https://home.example.test",
            module.ProfileState.FAILED,
        )
        application._render_controller((failed,))
        buttons = [
            child
            for row in application._controller_rows
            for child in descendants(row)
            if isinstance(child, _Button)
        ]
        self.assertEqual(
            [button.properties.get("icon_name") for button in buttons],
            ["view-refresh-symbolic", "preferences-system-symbolic"],
        )
        self.assertEqual(
            [button.properties["accessible-label"] for button in buttons],
            ["Retry home", "Settings for home"],
        )
        self.assertIn("circular", buttons[0].css_classes)
        application.do_shutdown()

    def test_loaded_controller_tabs_add_before_each_rows_actions(self) -> None:
        module, _idle = _load_desktop_app()
        home = _profile("home")
        work = _profile("work")
        application = module.DesktopApplication()
        application._controller_loaded = True
        application._controller_views = tuple(
            module.ProfileView(
                profile,
                Path(f"/mnt/{profile.id}"),
                f"https://{profile.id}.example.test",
                module.ProfileState.MOUNTED,
            )
            for profile in (home, work)
        )

        application._open_controller(1900, 16)

        self.assertEqual(application._controller_add.focus_count, 0)
        overview = application._controller_stack.named["libraries"]
        self.assertIs(overview.children[0].children[-1], application._controller_add)
        self.assertEqual(
            [
                button.properties["accessible-label"]
                for row in application._controller_rows
                for button in row.children[-1].children
            ],
            [
                "Disable home",
                "Settings for home",
                "Disable work",
                "Settings for work",
            ],
        )
        application.do_shutdown()

    def test_controller_settings_uses_the_existing_window_and_back_navigation(self) -> None:
        module, _idle = _load_desktop_app()
        home = _profile("home")
        with (
            mock.patch.object(module, "profiles", return_value=(home,)),
            mock.patch.object(module.DesktopApplication, "_select_profile") as select,
        ):
            application = module.DesktopApplication()
            application._open_settings(home)

        self.assertEqual(application._controller_window.present_count, 1)
        self.assertEqual(application._controller_stack.visible_name, "settings")
        self.assertIs(
            application._settings_page.children[0].children[0],
            application._settings_back,
        )
        self.assertIs(
            application._settings_page.children[0].children[-1],
            application._save_button,
        )
        self.assertIs(
            application._settings_page.children[0].children[-2],
            application._save_message,
        )
        self.assertIn("suggested-action", application._save_button.css_classes)
        self.assertEqual(application._settings_page.children[0].properties["spacing"], 8)
        select.assert_called_once_with(home)
        application._settings_back.click()
        self.assertEqual(application._controller_stack.visible_name, "libraries")
        application.do_shutdown()

    def test_settings_gear_opens_one_library_without_a_selector_and_masks_stored_keys(self) -> None:
        module, idle = _load_desktop_app()
        home = _profile("home")
        settings = _settings()

        def descendants(widget):
            yield widget
            for child in getattr(widget, "children", ()):
                yield from descendants(child)

        with (
            mock.patch.object(module, "profiles", return_value=(home,)),
            mock.patch.object(module, "load", return_value=settings),
            mock.patch.object(
                module,
                "profile_api_key_purposes",
                return_value=frozenset({"read-only"}),
            ) as key_purposes,
        ):
            application = module.DesktopApplication()
            application._open_settings(home)
            idle.run_next()

        self.assertIs(application._profile, home)
        self.assertNotIn(
            "Profile",
            [
                widget.get_text()
                for widget in descendants(application._settings_page)
                if isinstance(widget, _Label)
            ],
        )
        self.assertEqual(
            application._entries["read_only_key"].get_placeholder_text(),
            "••••••••",
        )
        self.assertEqual(
            application._entries["mutation_key"].get_placeholder_text(),
            "Not configured",
        )
        self.assertEqual(application._entries["read_only_key"].get_text(), "")
        self.assertEqual(application._entries["mutation_key"].get_text(), "")
        key_purposes.assert_called_once_with(settings, profile_id="home")
        application.do_shutdown()

    def test_disabled_and_transitioning_profiles_color_the_power_control(self) -> None:
        module, _idle = _load_desktop_app()
        home = _profile("home")
        application = module.DesktopApplication()
        application._build_controller()

        for state, color, sensitive, label in (
            (module.ProfileState.DISABLED, "error", True, "Enable home"),
            (
                module.ProfileState.ENABLING,
                "dim-label",
                False,
                "Power unavailable for home",
            ),
            (module.ProfileState.DISABLING, "dim-label", False, "Power unavailable for home"),
        ):
            with self.subTest(state=state):
                application._render_controller(
                    (
                        module.ProfileView(
                            home,
                            Path("/mnt/home"),
                            "https://home.example.test",
                            state,
                        ),
                    )
                )
                power = application._controller_rows[0].children[-1].children[0]
                self.assertIn(color, power.css_classes)
                self.assertEqual(power.sensitive, sensitive)
                self.assertEqual(power.properties["accessible-label"], label)
        application.do_shutdown()

    def test_controller_poll_coalesces_while_one_refresh_is_pending(self) -> None:
        module, _idle = _load_desktop_app()
        application = module.DesktopApplication()
        callbacks = []

        def submit(_operation, callback):
            callbacks.append(callback)
            return True

        with mock.patch.object(application._worker, "submit", side_effect=submit) as worker:
            application._refresh_controller()
            application._refresh_controller()
            worker.assert_called_once()
        self.assertTrue(application._controller_refresh_pending)
        callbacks[0](True, ())
        self.assertFalse(application._controller_refresh_pending)
        application.do_shutdown()

    def test_transient_profile_reconciliation_is_retried_on_the_next_poll(self) -> None:
        module, idle = _load_desktop_app()
        home = _profile("home")
        view = module.ProfileView(
            home,
            Path("/mnt/home"),
            "https://home.example.test",
            module.ProfileState.MOUNTED,
        )
        with (
            mock.patch.object(module, "profiles", return_value=(home,)),
            mock.patch.object(
                module,
                "reconcile_profile",
                side_effect=(RuntimeError("systemd busy"), None),
            ) as reconcile,
            mock.patch.object(module, "inspect_profile", return_value=view),
        ):
            application = module.DesktopApplication()
            application._refresh_controller()
            idle.run_next()
            application._refresh_controller()
            idle.run_next()
        self.assertEqual(reconcile.call_count, 2)
        application.do_shutdown()

    def test_one_failed_profile_keeps_healthy_rows(self) -> None:
        module, idle = _load_desktop_app()
        broken = _profile("broken")
        home = _profile("home")
        healthy = module.ProfileView(
            home,
            Path("/mnt/home"),
            "https://home.example.test",
            module.ProfileState.MOUNTED,
        )
        with (
            mock.patch.object(module, "profiles", return_value=(broken, home)),
            mock.patch.object(
                module,
                "inspect_profile",
                side_effect=(RuntimeError("invalid config"), healthy),
            ),
        ):
            application = module.DesktopApplication()
            application.do_activate()
            application._refresh_controller()
            idle.run_next()

        self.assertEqual(
            [view.state for view in application._controller_views],
            [module.ProfileState.FAILED, module.ProfileState.MOUNTED],
        )
        self.assertEqual(len(application._controller_rows), 2)
        failed_buttons = [
            child
            for child in application._controller_rows[0].children[-1].children
            if isinstance(child, _Button)
        ]
        self.assertEqual(
            [button.properties.get("icon_name") for button in failed_buttons],
            ["preferences-system-symbolic"],
        )
        application.do_shutdown()

    def test_add_uses_native_folder_picker_and_defaults_to_enabled(self) -> None:
        module, _idle = _load_desktop_app()
        application = module.DesktopApplication()
        application._open_controller(1900, 16)
        application._controller_window.set_active(True)

        application._begin_add()
        self.assertTrue(application._add_enabled.get_active())
        self.assertEqual(application._controller_stack.visible_name, "add")
        grid = application._add_page.children[1]
        labelled = {
            child.properties.get("mnemonic_widget")
            for child in grid.children
            if isinstance(child, _Label)
        }
        self.assertTrue(
            all(entry in labelled for entry in application._add_entries.values())
        )
        application._choose_add_mount(None)
        assert _FileDialog.last is not None
        self.assertIsNone(_FileDialog.last.parent)
        application._controller_window.set_active(False)
        self.assertFalse(application._controller_window.closed)
        selected = types.SimpleNamespace(get_path=lambda: "/mnt/new-library")
        _FileDialog.last.callback(_FileDialog.last, selected)
        self.assertFalse(application._controller_window.closed)

        self.assertEqual(
            application._add_entries["mount_path"].get_text(),
            "/mnt/new-library",
        )
        application._add_entries["read_key"].set_text("secret")
        application._close_add()
        self.assertIsNone(application._add_page)
        self.assertEqual(application._controller_stack.visible_name, "libraries")
        self.assertEqual(application._add_entries, {})
        application.do_shutdown()

    def test_settings_uses_native_folder_picker_without_dismissing_panel(self) -> None:
        module, idle = _load_desktop_app()
        home = _profile("home")
        application = _selected_application(module, idle, home, _settings())
        application._present_controller(True)
        application._controller_stack.set_visible_child_name("settings")
        application._controller_window.set_active(True)

        self.assertFalse(application._entries["mount_path"].properties["editable"])
        application._settings_mount_choose.click()
        assert _FileDialog.last is not None
        self.assertIsNone(_FileDialog.last.parent)
        self.assertEqual(
            module.Gtk4LayerShell.calls[-1],
            ("layer", application._controller_window, "bottom"),
        )
        application._controller_window.set_active(False)
        self.assertFalse(application._controller_window.closed)
        selected = types.SimpleNamespace(get_path=lambda: "/mnt/changed")
        _FileDialog.last.callback(_FileDialog.last, selected)

        self.assertEqual(application._entries["mount_path"].get_text(), "/mnt/changed")
        self.assertEqual(
            module.Gtk4LayerShell.calls[-1],
            ("layer", application._controller_window, "top"),
        )
        self.assertFalse(application._controller_window.closed)
        application.do_shutdown()

    def test_settings_selector_focus_does_not_dismiss_panel(self) -> None:
        module, _idle = _load_desktop_app()
        home = _profile("home")
        with mock.patch.object(module, "profiles", return_value=(home,)):
            application = module.DesktopApplication()
            application._open_settings(home)
        application._controller_close_on_blur = True
        application._controller_window.set_active(True)

        application._controller_window.set_active(False)

        self.assertEqual(application._controller_stack.visible_name, "settings")
        self.assertFalse(application._controller_window.closed)
        application.do_shutdown()

    def test_add_cannot_close_or_submit_twice_while_creation_is_pending(self) -> None:
        module, _idle = _load_desktop_app()
        application = module.DesktopApplication()
        application.do_activate()
        application._begin_add()
        application._add_entries["profile_id"].set_text("home")
        application._add_entries["server_url"].set_text(
            "https://photos.example.test"
        )
        application._add_entries["mount_path"].set_text("/mnt/photos")
        application._add_entries["read_key"].set_text("secret")

        with mock.patch.object(
            application._worker, "submit", return_value=True
        ) as submit:
            application._create_add_profile(None)
            application._create_add_profile(None)

        submit.assert_called_once()
        self.assertTrue(application._add_pending)
        self.assertFalse(application._add_button.sensitive)
        application._close_add()
        self.assertIsNotNone(application._add_page)
        self.assertEqual(application._controller_stack.visible_name, "add")

        application._finish_add_profile(False, None)
        self.assertFalse(application._add_pending)
        self.assertTrue(application._add_button.sensitive)
        application._close_add()
        self.assertIsNone(application._add_page)
        application.do_shutdown()

    def test_remove_requires_exact_profile_id_and_shows_path_and_url(self) -> None:
        module, idle = _load_desktop_app()
        home = _profile("home")
        view = module.ProfileView(
            home,
            Path("/mnt/home"),
            "https://home.example.test",
            module.ProfileState.DISABLED,
        )
        with (
            mock.patch.object(module, "profiles", return_value=(home,)),
            mock.patch.object(module, "inspect_profile", return_value=view),
            mock.patch.object(module, "remove_profile") as remove,
        ):
            application = module.DesktopApplication()
            application.do_activate()
            application._refresh_controller()
            idle.run_next()
            application._confirm_remove(home)
            self.assertIs(
                application._remove_entry,
                next(
                    child.properties["mnemonic_widget"]
                    for child in application._remove_window.content.children
                    if isinstance(child, _Label)
                    and "mnemonic_widget" in child.properties
                ),
            )
            path, server = application._remove_window.content.children[2:4]
            self.assertEqual(path.properties["max_width_chars"], 44)
            self.assertEqual(server.properties["max_width_chars"], 44)
            application._remove_entry.set_text("wrong")
            application._remove_button.click()
            remove.assert_not_called()
            self.assertEqual(
                application._remove_message.get_text(),
                "Type home exactly to remove this Library.",
            )
            application._remove_entry.set_text("home")
            application._remove_button.click()
            idle.run_next()

        remove.assert_called_once_with(home)
        application.do_shutdown()

    def test_selection_loads_exact_config_off_thread_and_enables_controls(self) -> None:
        module, idle = _load_desktop_app()
        profile = _profile("home")
        expected = _settings()
        calls: list[tuple[Path, int]] = []

        def load_profile(path: Path) -> Settings:
            calls.append((path, threading.get_ident()))
            return expected

        with (
            mock.patch.object(module, "profiles", return_value=(profile,)),
            mock.patch.object(module, "load", side_effect=load_profile),
            mock.patch.object(
                module, "profile_api_key_purposes", return_value=frozenset()
            ),
        ):
            application = module.DesktopApplication()
            application._open_settings(profile)
            self.assertEqual(application._message.get_text(), "Loading Library home.")
            idle.run_next()

        self.assertEqual(calls[0][0], profile.config / "config.json")
        self.assertNotEqual(calls[0][1], threading.get_ident())
        self.assertEqual(
            application._entries["server_url"].get_text(), expected.server_url
        )
        self.assertEqual(application._entries["mount_path"].get_text(), "/mnt/home")
        self.assertTrue(application._remote_delete.get_active())
        self.assertTrue(
            all(control.sensitive for control in application._profile_controls)
        )
        self.assertEqual(application._message.get_text(), "Library home loaded.")
        application.do_shutdown()

    def test_profile_change_discards_stale_load_completion(self) -> None:
        module, idle = _load_desktop_app()
        home = _profile("home")
        work = _profile("work")

        def load_profile(path: Path) -> Settings:
            return _settings(path.parent.parent.name)

        with (
            mock.patch.object(module, "profiles", return_value=(home, work)),
            mock.patch.object(module, "load", side_effect=load_profile),
            mock.patch.object(
                module, "profile_api_key_purposes", return_value=frozenset()
            ),
        ):
            application = module.DesktopApplication()
            application._open_settings(home)
            application._open_settings(work)
            idle.run_next()
            self.assertEqual(application._entries["server_url"].get_text(), "")
            self.assertEqual(application._message.get_text(), "Loading Library work.")
            idle.run_next()

        self.assertEqual(application._profile, work)
        self.assertEqual(
            application._entries["server_url"].get_text(),
            "https://work.example.test",
        )
        application.do_shutdown()

    def test_save_delegates_the_selected_profile_and_clears_keys(self) -> None:
        module, idle = _load_desktop_app()
        profile = _profile("home")
        application = _selected_application(module, idle, profile, _settings())
        events: list[tuple[object, ...]] = []
        worker_threads: list[int] = []

        def update(
            selected: Profile,
            settings: Settings,
            read_key: str,
            mutation_key: str,
        ) -> None:
            worker_threads.append(threading.get_ident())
            events.append((selected, settings, read_key, mutation_key))

        application._entries["server_url"].set_text("https://new.example.test")
        application._entries["mount_path"].set_text("/mnt/new")
        application._entries["read_only_key"].set_text("read-secret")
        application._entries["mutation_key"].set_text("mutation-secret")
        with mock.patch.object(module, "update_profile", side_effect=update):
            application._save_button.click()
            self.assertEqual(application._entries["read_only_key"].get_text(), "")
            self.assertEqual(application._entries["mutation_key"].get_text(), "")
            idle.run_next()

        self.assertEqual(len(events), 1)
        selected, written, read_key, mutation_key = events[0]
        self.assertEqual(selected, profile)
        self.assertEqual(written.mount_path, Path("/mnt/new"))
        self.assertEqual(read_key, "read-secret")
        self.assertEqual(mutation_key, "mutation-secret")
        self.assertTrue(
            all(thread != threading.get_ident() for thread in worker_threads)
        )
        self.assertEqual(application._save_message.get_text(), "Settings saved.")
        self.assertIn("success", application._save_message.css_classes)
        self.assertEqual(
            application._entries["read_only_key"].get_placeholder_text(),
            "••••••••",
        )
        self.assertEqual(
            application._entries["mutation_key"].get_placeholder_text(),
            "••••••••",
        )
        self.assertEqual(application._controller_stack.visible_name, "libraries")
        application.do_shutdown()

    def test_settings_failure_is_shown_beside_save_without_details(self) -> None:
        module, idle = _load_desktop_app()
        profile = _profile("home")
        application = _selected_application(module, idle, profile, _settings())
        def fail_update(*_args, **_kwargs) -> None:
            raise RuntimeError("api-key and private path")

        application._entries["read_only_key"].set_text("replacement")
        with mock.patch.object(module, "update_profile", side_effect=fail_update):
            application._save_button.click()
            idle.run_next()

        self.assertEqual(
            application._save_message.get_text(), "Could not save settings."
        )
        self.assertIn("error", application._save_message.css_classes)
        self.assertNotIn("api-key", application._save_message.get_text())
        self.assertEqual(application._controller_stack.visible_name, "settings")
        application.do_shutdown()

    def test_stale_action_completion_cannot_change_new_profile(self) -> None:
        module, idle = _load_desktop_app()
        home = _profile("home")
        work = _profile("work")
        started = threading.Event()
        release = threading.Event()
        calls: list[tuple[Profile, str, object]] = []

        def load_profile(path: Path) -> Settings:
            return _settings(path.parent.parent.name)

        async def restore(profile: Profile, action: str, target=None):
            calls.append((profile, action, target))
            started.set()
            if not release.wait(timeout=2):
                raise RuntimeError("test timed out")
            return {"restored": True, "scheduled": True}

        with (
            mock.patch.object(module, "profiles", return_value=(home, work)),
            mock.patch.object(module, "load", side_effect=load_profile),
            mock.patch.object(
                module, "profile_api_key_purposes", return_value=frozenset()
            ),
            mock.patch.object(module, "run_action", side_effect=restore),
        ):
            application = module.DesktopApplication()
            application._open_settings(home)
            idle.run_next()
            application._restore_entry.set_text(ASSET_ID)
            application._restore_button.click()
            self.assertTrue(started.wait(timeout=2))
            application._open_settings(work)
            release.set()
            idle.run_next()
            self.assertEqual(application._message.get_text(), "Loading Library work.")
            idle.run_next()

        self.assertEqual(calls, [(home, "restore", ASSET_ID)])
        self.assertEqual(application._profile, work)
        self.assertEqual(application._message.get_text(), "Library work loaded.")
        application.do_shutdown()

    def test_pending_upload_pagination_captures_one_profile(self) -> None:
        module, _idle = _load_desktop_app()
        profile = _profile("home")
        calls: list[tuple[Profile, str, object]] = []
        pages = iter(
            (
                {
                    "items": [
                        {
                            "id": ASSET_ID,
                            "name": "First image.jpg",
                            "state": "blocked",
                            "size": None,
                            "error": "interrupted-write",
                            "revision": 2,
                        }
                    ],
                    "next": NEXT_ID,
                },
                {"items": [], "next": None},
            )
        )

        async def action(selected: Profile, name: str, target=None):
            calls.append((selected, name, target))
            return next(pages)

        with mock.patch.object(module, "run_action", side_effect=action):
            result = module.trio.run(module._fetch_uploads, profile)

        self.assertEqual(
            calls,
            [(profile, "uploads", None), (profile, "uploads", NEXT_ID)],
        )
        self.assertIn(f"id={ASSET_ID}", result)

    def test_retry_cancel_and_restore_keep_the_selected_profile(self) -> None:
        module, idle = _load_desktop_app()
        profile = _profile("home")
        application = _selected_application(module, idle, profile, _settings())
        calls: list[tuple[object, ...]] = []
        responses = iter(
            (
                {"id": ASSET_ID, "scheduled": True},
                {"items": [], "next": None},
                {"id": ASSET_ID, "cancelled": True},
                {"items": [], "next": None},
                {"restored": True, "scheduled": True},
            )
        )

        async def action(*arguments):
            calls.append(arguments)
            return next(responses)

        with mock.patch.object(module, "run_action", side_effect=action):
            application._upload_id_entry.set_text(ASSET_ID)
            application._retry_upload_button.click()
            idle.run_next()
            idle.run_next()

            application._upload_id_entry.set_text(ASSET_ID)
            application._upload_revision_entry.set_text("7")
            application._upload_name_entry.set_text("Exact name.jpg")
            application._cancel_upload_button.click()
            idle.run_next()
            idle.run_next()

            application._restore_entry.set_text(ASSET_ID.upper())
            application._restore_button.click()
            idle.run_next()

        self.assertEqual(
            calls,
            [
                (profile, "retry-upload", ASSET_ID),
                (profile, "uploads", None),
                (profile, "cancel-upload", ASSET_ID, 7, "Exact name.jpg"),
                (profile, "uploads", None),
                (profile, "restore", ASSET_ID),
            ],
        )
        self.assertEqual(application._message.get_text(), "Restore requested.")
        application.do_shutdown()

    def test_result_relay_argv_includes_profile_and_fixed_result(self) -> None:
        module, _idle = _load_desktop_app()
        profile = _profile("home")
        with mock.patch.object(module.subprocess, "Popen") as popen:
            module._relay_result(profile, "refresh-ok")

        popen.assert_called_once_with(
            [
                "immich-on-demand-desktop",
                "--profile",
                "home",
                "--result",
                "refresh-ok",
            ],
            stdin=module.subprocess.DEVNULL,
            stdout=module.subprocess.DEVNULL,
            stderr=module.subprocess.DEVNULL,
            start_new_session=True,
        )
        with self.assertRaises(ValueError):
            module._relay_result(profile, "not-a-result")

    def test_action_command_captures_profile_for_control_and_relay(self) -> None:
        module, _idle = _load_desktop_app()
        profile = _profile("home")
        response = {
            "online": True,
            "total": 7,
            "visible": 6,
            "missing_size": 1,
            "trashed": 0,
            "hidden": 0,
            "offline": 0,
            "pending_uploads": 2,
            "upload_quarantined": 1,
            "mutation_enabled": False,
            "lifecycle": "enabled",
            "mounted": True,
            "upload_attention": 0,
        }
        calls: list[tuple[Profile, str, object]] = []
        relayed: list[tuple[Profile, str]] = []

        async def action(selected: Profile, name: str, target=None):
            calls.append((selected, name, target))
            return response

        with (
            mock.patch.object(module, "run_action", side_effect=action),
            mock.patch.object(
                module,
                "_relay_result",
                side_effect=lambda selected, name: relayed.append((selected, name)),
            ),
        ):
            result = module.trio.run(
                module._run_action_command, profile, "status", None
            )

        self.assertEqual(result, 0)
        self.assertEqual(calls, [(profile, "status", None)])
        self.assertEqual(relayed, [(profile, "status-online")])

    def test_pin_polling_keeps_the_selected_profile(self) -> None:
        module, _idle = _load_desktop_app()
        profile = _profile("home")
        uri = "file:///mnt/home/photo.jpg"
        responses = iter(
            (
                {"pinned": True, "cached": False, "busy": True, "scheduled": True},
                {
                    "items": [
                        {
                            "uri": uri,
                            "cached": True,
                            "pinned": True,
                            "busy": False,
                            "recoverable": False,
                        }
                    ]
                },
            )
        )
        calls: list[tuple[Profile, str, object]] = []
        relayed: list[tuple[Profile, str]] = []

        async def action(selected: Profile, name: str, target=None):
            calls.append((selected, name, target))
            return next(responses)

        with (
            mock.patch.object(module, "run_action", side_effect=action),
            mock.patch.object(
                module,
                "_relay_result",
                side_effect=lambda selected, name: relayed.append((selected, name)),
            ),
        ):
            result = module.trio.run(
                module._run_action_command, profile, "pin", uri
            )

        self.assertEqual(result, 0)
        self.assertEqual(
            calls,
            [(profile, "pin", uri), (profile, "describe", [uri])],
        )
        self.assertEqual(relayed, [(profile, "pin-cached")])

    def test_command_line_selects_profile_before_showing_result(self) -> None:
        module, idle = _load_desktop_app()
        home = _profile("home")
        with (
            mock.patch.object(module, "profiles", return_value=(home,)),
            mock.patch.object(module, "select_profile", return_value=home) as select,
            mock.patch.object(module, "load", return_value=_settings()),
        ):
            application = module.DesktopApplication()
            result = application.do_command_line(
                _CommandLine(
                    ["desktop", "--profile", "home", "--result", "refresh-ok"]
                )
            )
            self.assertEqual(application._message.get_text(), "Refresh requested.")
            idle.run_next()

        self.assertEqual(result, 0)
        select.assert_called_once_with("home")
        self.assertEqual(application._profile, home)
        self.assertEqual(application._message.get_text(), "Refresh requested.")
        application.do_shutdown()

    def test_nautilus_menu_opens_the_profile_settings_and_loads_uploads_on_request(self) -> None:
        module, _idle = _load_desktop_app()
        home = _profile("home")
        with (
            mock.patch.object(module, "profiles", return_value=(home,)),
            mock.patch.object(module, "select_profile", return_value=home),
            mock.patch.object(module, "load", return_value=_settings()),
        ):
            application = module.DesktopApplication()
            with mock.patch.object(application, "_submit_upload_refresh") as refresh:
                for view in ("settings", "uploads"):
                    self.assertEqual(
                        application.do_command_line(
                            _CommandLine(["desktop", "--profile", "home", "--view", view])
                        ),
                        0,
                    )
                    self.assertEqual(
                        application._controller_stack.get_visible_child_name(), "settings"
                    )
                refresh.assert_called_once_with(home, application._profile_generation)
            application.do_shutdown()

    def test_describe_command_returns_json_without_opening_gtk(self) -> None:
        module, _idle = _load_desktop_app()
        home = _profile("home")
        uri = "file:///fixture/photo.jpg"
        response = {"items": []}
        with (
            mock.patch.object(module, "select_profile", return_value=home),
            mock.patch.object(module, "run_action", mock.AsyncMock(return_value=response)) as action,
            mock.patch.object(module, "DesktopApplication") as application,
            mock.patch("builtins.print") as output,
        ):
            self.assertEqual(module.main(["--profile", "home", "--describe", uri]), 0)
        action.assert_awaited_once_with(home, "describe", [uri])
        application.assert_not_called()
        output.assert_called_once_with(module.json.dumps(response))

    def test_background_command_keeps_application_hidden(self) -> None:
        module, _idle = _load_desktop_app()
        application = module.DesktopApplication()

        self.assertEqual(
            application.do_command_line(_CommandLine(["desktop", "--background"])),
            0,
        )
        self.assertIsNone(application._controller_window)
        application.do_shutdown()

    def test_stale_relay_does_not_switch_the_visible_profile(self) -> None:
        module, idle = _load_desktop_app()
        home = _profile("home")
        work = _profile("work")

        def load_profile(path: Path) -> Settings:
            return _settings(path.parent.parent.name)

        with (
            mock.patch.object(module, "profiles", return_value=(home, work)),
            mock.patch.object(module, "select_profile", return_value=home),
            mock.patch.object(module, "load", side_effect=load_profile) as load,
            mock.patch.object(
                module, "profile_api_key_purposes", return_value=frozenset()
            ),
        ):
            application = module.DesktopApplication()
            application._open_settings(work)
            idle.run_next()
            self.assertEqual(application._message.get_text(), "Library work loaded.")

            result = application.do_command_line(
                _CommandLine(
                    ["desktop", "--profile", "home", "--result", "refresh-ok"]
                )
            )

        self.assertEqual(result, 0)
        self.assertEqual(application._profile, work)
        self.assertEqual(application._message.get_text(), "Library work loaded.")
        self.assertEqual(load.call_count, 1)
        application.do_shutdown()

    def test_command_line_rejects_missing_or_unlisted_profile(self) -> None:
        module, _idle = _load_desktop_app()
        home = _profile("home")
        work = _profile("work")
        with (
            mock.patch.object(module, "profiles", return_value=(home,)),
            mock.patch.object(module, "select_profile", return_value=work),
        ):
            application = module.DesktopApplication()
            self.assertEqual(
                application.do_command_line(
                    _CommandLine(
                        ["desktop", "--profile", "work", "--result", "refresh-ok"]
                    )
                ),
                2,
            )
            self.assertEqual(
                application._message.get_text(), "Library is not available."
            )
            self.assertEqual(
                application.do_command_line(
                    _CommandLine(["desktop", "--result", "refresh-ok"])
                ),
                2,
            )

        self.assertEqual(application._message.get_text(), "Invalid desktop action.")
        application.do_shutdown()

    def test_worker_bounds_pending_operations(self) -> None:
        module, idle = _load_desktop_app()
        started = threading.Event()
        release = threading.Event()
        completed: list[tuple[bool, object]] = []

        def blocked() -> str:
            started.set()
            if not release.wait(timeout=2):
                raise RuntimeError("test timed out")
            return "first"

        worker = module._Worker()
        self.assertTrue(
            worker.submit(blocked, lambda *result: completed.append(result))
        )
        self.assertTrue(started.wait(timeout=2))
        self.assertTrue(
            worker.submit(lambda: "second", lambda *result: completed.append(result))
        )
        self.assertFalse(
            worker.submit(lambda: "third", lambda *result: completed.append(result))
        )
        release.set()
        idle.run_next()
        idle.run_next()
        self.assertEqual(completed, [(True, "first"), (True, "second")])
        worker.close()

    def test_main_action_selects_profile_before_running_action(self) -> None:
        module, _idle = _load_desktop_app()
        profile = _profile("home")
        events: list[str] = []

        def select(profile_id: str) -> Profile:
            self.assertEqual(profile_id, "home")
            events.append("select")
            return profile

        def run(*arguments) -> int:
            events.append("run")
            self.assertEqual(
                arguments,
                (module._run_action_command, profile, "refresh", None),
            )
            return 7

        with (
            mock.patch.object(module, "select_profile", side_effect=select),
            mock.patch.object(module.trio, "run", side_effect=run),
        ):
            result = module.main(["--profile", "home", "--action", "refresh"])

        self.assertEqual(result, 7)
        self.assertEqual(events, ["select", "run"])
        self.assertEqual(_Application.run_calls, [])
        self.assertEqual(module.main(["--action", "refresh"]), 2)

    def test_main_keeps_one_application_without_an_action(self) -> None:
        module, _idle = _load_desktop_app()

        self.assertEqual(module.main([]), 17)
        self.assertEqual(_Application.run_calls, [["immich-on-demand-desktop"]])


if __name__ == "__main__":
    unittest.main()
