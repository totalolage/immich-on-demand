from __future__ import annotations

from collections.abc import Callable

from gi.repository import Gio, GLib

from .controller import ProfileState, ProfileView


_ITEM_PATH = "/StatusNotifierItem"
_MENU_PATH = "/StatusNotifierMenu"
_WATCHER = "org.kde.StatusNotifierWatcher"
_WATCHER_PATH = "/StatusNotifierWatcher"

_ITEM_XML = """
<node><interface name="org.kde.StatusNotifierItem">
  <method name="ContextMenu"><arg type="i" direction="in"/><arg type="i" direction="in"/></method>
  <method name="Activate"><arg type="i" direction="in"/><arg type="i" direction="in"/></method>
  <method name="SecondaryActivate"><arg type="i" direction="in"/><arg type="i" direction="in"/></method>
  <method name="Scroll"><arg type="i" direction="in"/><arg type="s" direction="in"/></method>
  <property name="Category" type="s" access="read"/>
  <property name="Id" type="s" access="read"/>
  <property name="Title" type="s" access="read"/>
  <property name="Status" type="s" access="read"/>
  <property name="IconName" type="s" access="read"/>
  <property name="AttentionIconName" type="s" access="read"/>
  <property name="ToolTip" type="(sa(iiay)ss)" access="read"/>
  <property name="Menu" type="o" access="read"/>
  <property name="ItemIsMenu" type="b" access="read"/>
  <signal name="NewStatus"><arg type="s"/></signal>
  <signal name="NewIcon"/>
  <signal name="NewAttentionIcon"/>
  <signal name="NewToolTip"/>
</interface></node>
"""

_MENU_XML = """
<node><interface name="com.canonical.dbusmenu">
  <method name="GetLayout">
    <arg type="i" direction="in"/><arg type="i" direction="in"/><arg type="as" direction="in"/>
    <arg name="revision" type="u" direction="out"/><arg name="layout" type="(ia{sv}av)" direction="out"/>
  </method>
  <method name="GetGroupProperties">
    <arg type="ai" direction="in"/><arg type="as" direction="in"/><arg type="a(ia{sv})" direction="out"/>
  </method>
  <method name="GetProperty">
    <arg type="i" direction="in"/><arg type="s" direction="in"/><arg type="v" direction="out"/>
  </method>
  <method name="Event">
    <arg type="i" direction="in"/><arg type="s" direction="in"/><arg type="v" direction="in"/><arg type="u" direction="in"/>
  </method>
  <method name="EventGroup"><arg type="a(isvu)" direction="in"/><arg type="ai" direction="out"/></method>
  <method name="AboutToShow"><arg type="i" direction="in"/><arg type="b" direction="out"/></method>
  <method name="AboutToShowGroup"><arg type="ai" direction="in"/><arg type="ai" direction="out"/><arg type="ai" direction="out"/></method>
  <property name="Version" type="u" access="read"/>
  <property name="TextDirection" type="s" access="read"/>
  <property name="Status" type="s" access="read"/>
  <property name="IconThemePath" type="as" access="read"/>
  <signal name="LayoutUpdated"><arg type="u"/><arg type="i"/></signal>
</interface></node>
"""

_MENU_ITEMS = {1: "Open", 2: "Add", 3: "Quit"}


def _aggregate(views: tuple[ProfileView, ...]) -> tuple[str, str, str]:
    states = {view.state for view in views}
    if states & {ProfileState.NEEDS_ATTENTION, ProfileState.FAILED}:
        return "NeedsAttention", "immich-on-demand", "Needs attention"
    if states & {ProfileState.OFFLINE, ProfileState.FINISHING}:
        return "Active", "immich-on-demand-offline", "Offline or finishing uploads"
    return "Active", "immich-on-demand", "Ready"


def _item_properties(item_id: int) -> dict[str, GLib.Variant]:
    label = _MENU_ITEMS.get(item_id)
    if label is None:
        return {}
    return {
        "label": GLib.Variant("s", label),
        "enabled": GLib.Variant("b", True),
        "visible": GLib.Variant("b", True),
    }


def _menu_layout() -> GLib.Variant:
    children = [
        GLib.Variant("(ia{sv}av)", (item_id, _item_properties(item_id), []))
        for item_id in _MENU_ITEMS
    ]
    return GLib.Variant("(u(ia{sv}av))", (1, (0, {}, children)))


class StatusIcon:
    def __init__(
        self,
        connection: Gio.DBusConnection,
        open_controller: Callable[[int | None, int | None], None],
        add_profile: Callable[[], None],
        quit_controller: Callable[[], None],
    ) -> None:
        self._connection = connection
        self._open = open_controller
        self._actions = {
            1: lambda: open_controller(None, None),
            2: add_profile,
            3: quit_controller,
        }
        self._status, self._icon, self._summary = _aggregate(())
        item = Gio.DBusNodeInfo.new_for_xml(_ITEM_XML).interfaces[0]
        menu = Gio.DBusNodeInfo.new_for_xml(_MENU_XML).interfaces[0]
        self._registrations = (
            connection.register_object(
                _ITEM_PATH, item, self._item_method, self._item_property, None
            ),
            connection.register_object(
                _MENU_PATH, menu, self._menu_method, self._menu_property, None
            ),
        )
        self._watch = Gio.bus_watch_name_on_connection(
            connection,
            _WATCHER,
            Gio.BusNameWatcherFlags.NONE,
            self._watcher_appeared,
            None,
        )

    def close(self) -> None:
        if self._watch:
            Gio.bus_unwatch_name(self._watch)
            self._watch = 0
        for registration in self._registrations:
            self._connection.unregister_object(registration)
        self._registrations = ()

    def update(self, views: tuple[ProfileView, ...]) -> None:
        status, icon, summary = _aggregate(views)
        if status != self._status:
            self._status = status
            self._emit("NewStatus", GLib.Variant("(s)", (status,)))
        if icon != self._icon:
            self._icon = icon
            self._emit("NewIcon", None)
        if summary != self._summary:
            self._summary = summary
            self._emit("NewToolTip", None)

    def _emit(self, name: str, parameters: GLib.Variant | None) -> None:
        self._connection.emit_signal(
            None,
            _ITEM_PATH,
            "org.kde.StatusNotifierItem",
            name,
            parameters,
        )

    def _watcher_appeared(self, *_arguments) -> None:
        self._connection.call(
            _WATCHER,
            _WATCHER_PATH,
            _WATCHER,
            "RegisterStatusNotifierItem",
            GLib.Variant("(s)", (_ITEM_PATH,)),
            None,
            Gio.DBusCallFlags.NONE,
            -1,
            None,
            None,
            None,
        )

    def _item_method(
        self,
        _connection,
        _sender,
        _path,
        _interface,
        method: str,
        _parameters,
        invocation,
    ) -> None:
        if method in {"Activate", "SecondaryActivate", "ContextMenu"}:
            self._open(*_parameters.unpack())
        invocation.return_value(None)

    def _item_property(
        self, _connection, _sender, _path, _interface, name: str
    ) -> GLib.Variant:
        values = {
            "Category": GLib.Variant("s", "ApplicationStatus"),
            "Id": GLib.Variant("s", "immich-on-demand"),
            "Title": GLib.Variant("s", "Immich On-Demand"),
            "Status": GLib.Variant("s", self._status),
            "IconName": GLib.Variant("s", self._icon),
            "AttentionIconName": GLib.Variant("s", "immich-on-demand-attention"),
            "ToolTip": GLib.Variant(
                "(sa(iiay)ss)",
                ("", [], "Immich On-Demand", self._summary),
            ),
            "Menu": GLib.Variant("o", _MENU_PATH),
            "ItemIsMenu": GLib.Variant("b", False),
        }
        return values[name]

    def _menu_method(
        self,
        _connection,
        _sender,
        _path,
        _interface,
        method: str,
        parameters,
        invocation,
    ) -> None:
        values = parameters.unpack()
        if method == "GetLayout":
            invocation.return_value(_menu_layout())
            return
        if method == "GetGroupProperties":
            ids, _names = values
            items = [
                (item_id, _item_properties(item_id))
                for item_id in ids
                if item_id in _MENU_ITEMS
            ]
            invocation.return_value(GLib.Variant("(a(ia{sv}))", (items,)))
            return
        if method == "GetProperty":
            item_id, name = values
            value = _item_properties(item_id).get(name, GLib.Variant("s", ""))
            invocation.return_value(GLib.Variant("(v)", (value,)))
            return
        if method == "Event":
            item_id, event, _data, _time = values
            if event == "clicked" and item_id in self._actions:
                self._actions[item_id]()
            invocation.return_value(None)
            return
        if method == "EventGroup":
            for item_id, event, _data, _time in values[0]:
                if event == "clicked" and item_id in self._actions:
                    self._actions[item_id]()
            invocation.return_value(GLib.Variant("(ai)", ([],)))
            return
        if method == "AboutToShow":
            invocation.return_value(GLib.Variant("(b)", (False,)))
            return
        if method == "AboutToShowGroup":
            invocation.return_value(GLib.Variant("(aiai)", ([], [])))
            return
        invocation.return_dbus_error(
            "org.freedesktop.DBus.Error.UnknownMethod", "Unknown menu method"
        )

    def _menu_property(
        self, _connection, _sender, _path, _interface, name: str
    ) -> GLib.Variant:
        return {
            "Version": GLib.Variant("u", 3),
            "TextDirection": GLib.Variant("s", "ltr"),
            "Status": GLib.Variant("s", "normal"),
            "IconThemePath": GLib.Variant("as", []),
        }[name]
