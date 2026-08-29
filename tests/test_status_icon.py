from pathlib import Path
import unittest
from unittest.mock import patch

from immich_on_demand.controller import ProfileState, ProfileView
from immich_on_demand.profiles import Profile
from immich_on_demand.status_icon import StatusIcon, _aggregate, _menu_layout


def view(state: ProfileState) -> ProfileView:
    root = Path("/profiles/home")
    profile = Profile("home", root, root, root, root, root)
    return ProfileView(
        profile,
        Path("/mnt/home"),
        "https://photos.example.test",
        state,
    )


class StatusIconTest(unittest.TestCase):
    def test_exports_item_and_menu_and_registers_with_the_watcher(self) -> None:
        class Connection:
            def __init__(self) -> None:
                self.paths: list[str] = []
                self.calls: list[tuple[object, ...]] = []
                self.unregistered: list[int] = []

            def register_object(self, path, *_arguments):
                self.paths.append(path)
                return len(self.paths)

            def unregister_object(self, registration):
                self.unregistered.append(registration)

            def call(self, *arguments):
                self.calls.append(arguments)

            def emit_signal(self, *_arguments):
                pass

        connection = Connection()
        with (
            patch(
                "immich_on_demand.status_icon.Gio.bus_watch_name_on_connection",
                return_value=7,
            ) as watch,
            patch("immich_on_demand.status_icon.Gio.bus_unwatch_name") as unwatch,
        ):
            icon = StatusIcon(connection, lambda: None, lambda: None, lambda: None)  # type: ignore[arg-type]
            icon._watcher_appeared()
            icon.close()

        self.assertEqual(connection.paths, ["/StatusNotifierItem", "/StatusNotifierMenu"])
        self.assertEqual(connection.calls[0][3], "RegisterStatusNotifierItem")
        watch.assert_called_once()
        unwatch.assert_called_once_with(7)
        self.assertEqual(connection.unregistered, [1, 2])

    def test_aggregate_uses_red_then_amber_then_neutral_precedence(self) -> None:
        self.assertEqual(_aggregate(()), ("Active", "immich-on-demand", "Ready"))
        self.assertEqual(
            _aggregate((view(ProfileState.MOUNTED), view(ProfileState.OFFLINE))),
            (
                "Active",
                "immich-on-demand-offline",
                "Offline or finishing uploads",
            ),
        )
        self.assertEqual(
            _aggregate(
                (view(ProfileState.OFFLINE), view(ProfileState.NEEDS_ATTENTION))
            ),
            ("NeedsAttention", "immich-on-demand", "Needs attention"),
        )

    def test_menu_layout_is_exactly_open_add_quit(self) -> None:
        revision, root = _menu_layout().unpack()
        self.assertEqual(revision, 1)
        self.assertEqual(root[0], 0)
        self.assertEqual(
            [child[1]["label"] for child in root[2]],
            ["Open", "Add", "Quit"],
        )

    def test_activation_passes_the_status_icon_coordinates(self) -> None:
        opened: list[tuple[int | None, int | None]] = []

        class Connection:
            def register_object(self, *_arguments):
                return 1

            def unregister_object(self, _registration):
                pass

        class Parameters:
            def unpack(self):
                return 1880, 18

        class Invocation:
            def return_value(self, _value):
                pass

        with patch(
            "immich_on_demand.status_icon.Gio.bus_watch_name_on_connection",
            return_value=0,
        ):
            icon = StatusIcon(
                Connection(),
                lambda x, y: opened.append((x, y)),
                lambda: None,
                lambda: None,
            )  # type: ignore[arg-type]
            icon._item_method(
                None,
                None,
                None,
                None,
                "Activate",
                Parameters(),
                Invocation(),
            )
            icon._actions[1]()

        self.assertEqual(opened, [(1880, 18), (None, None)])


if __name__ == "__main__":
    unittest.main()
