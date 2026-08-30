from pathlib import Path
import subprocess
import tempfile
import unittest
from unittest.mock import AsyncMock, patch

from immich_on_demand.controller import (
    ProfileState,
    create_profile,
    disable_profile,
    enable_profile,
    inspect_profile,
    reconcile_profile,
    remove_profile,
    retry_profile,
    update_profile,
)
from immich_on_demand.profiles import Profile, ProfileError, ProfileLifecycle
from immich_on_demand.settings import Settings


def profile(root: Path, profile_id: str = "home") -> Profile:
    return Profile(
        profile_id,
        root / "config",
        root / "state",
        root / "data",
        root / "cache",
        root / "runtime",
    )


def settings(root: Path) -> Settings:
    return Settings("https://photos.example.test", root / "Immich")


def systemctl(*states: tuple[str, str], returncode: int = 0):
    values = iter(states)

    def run(arguments, **_kwargs):
        if "show" in arguments:
            active, enabled = next(values)
            return subprocess.CompletedProcess(
                arguments,
                returncode,
                f"ActiveState={active}\nUnitFileState={enabled}\n",
                "",
            )
        return subprocess.CompletedProcess(arguments, returncode, "", "")

    return run


class ControllerTest(unittest.TestCase):
    def test_enabled_profile_stops_saves_and_restarts_in_order(self) -> None:
        selected = profile(Path("/profiles/home"))
        configured = settings(Path("/profiles/home"))
        events: list[object] = []

        class Managed:
            def __enter__(self):
                events.append(("manage", selected, configured.mount_path))

            def __exit__(self, *_args):
                events.append("unlock")

        def run(arguments, **_kwargs):
            events.append(tuple(arguments))
            return subprocess.CompletedProcess(arguments, 0)

        with (
            patch(
                "immich_on_demand.controller.read_profile_lifecycle",
                return_value=ProfileLifecycle.ENABLED,
            ),
            patch(
                "immich_on_demand.controller.manage_profile",
                return_value=Managed(),
            ),
            patch("immich_on_demand.controller.load", return_value=configured),
            patch(
                "immich_on_demand.controller.save",
                side_effect=lambda value, path: events.append(("save", value, path)),
            ),
            patch(
                "immich_on_demand.controller.store_api_key",
                side_effect=lambda _value, purpose, secret, **_kwargs: events.append(
                    ("key", purpose, secret)
                ),
            ),
            patch("immich_on_demand.controller.subprocess.run", side_effect=run),
        ):
            update_profile(selected, configured, "read-key", "mutation-key")

        self.assertEqual(
            events,
            [
                (
                    "systemctl",
                    "--user",
                    "stop",
                    "immich-on-demand@home.service",
                ),
                ("manage", selected, configured.mount_path),
                ("save", configured, selected.config / "config.json"),
                ("key", "read-only", "read-key"),
                ("key", "mutation", "mutation-key"),
                "unlock",
                (
                    "systemctl",
                    "--user",
                    "start",
                    "immich-on-demand@home.service",
                ),
            ],
        )

    def test_settings_failure_still_restarts_an_enabled_profile(self) -> None:
        selected = profile(Path("/profiles/home"))
        configured = settings(Path("/profiles/home"))
        commands: list[list[str]] = []

        def run(arguments, **_kwargs):
            commands.append(arguments)
            return subprocess.CompletedProcess(arguments, 0)

        with (
            patch(
                "immich_on_demand.controller.read_profile_lifecycle",
                return_value=ProfileLifecycle.ENABLED,
            ),
            patch("immich_on_demand.controller.manage_profile"),
            patch("immich_on_demand.controller.load", return_value=configured),
            patch(
                "immich_on_demand.controller.save",
                side_effect=RuntimeError("save failed"),
            ),
            patch("immich_on_demand.controller.subprocess.run", side_effect=run),
            self.assertRaisesRegex(RuntimeError, "save failed"),
        ):
            update_profile(selected, configured, "", "")

        self.assertEqual(
            [command[2] for command in commands],
            ["stop", "start"],
        )

    def test_server_change_requires_replacement_for_each_stored_key(self) -> None:
        selected = profile(Path("/profiles/home"))
        previous = settings(Path("/profiles/home"))
        changed = Settings("https://new.example.test", previous.mount_path)

        with (
            patch(
                "immich_on_demand.controller.read_profile_lifecycle",
                return_value=ProfileLifecycle.DISABLED,
            ),
            patch("immich_on_demand.controller.manage_profile"),
            patch("immich_on_demand.controller.load", return_value=previous),
            patch(
                "immich_on_demand.controller.profile_api_key_purposes",
                return_value=frozenset({"read-only", "mutation"}),
            ),
            patch("immich_on_demand.controller.save") as save,
            patch("immich_on_demand.controller.store_api_key") as store,
        ):
            with self.assertRaisesRegex(ValueError, "read-only API key"):
                update_profile(selected, changed, "", "")
            with self.assertRaisesRegex(ValueError, "mutation API key"):
                update_profile(selected, changed, "new-read", "")

        save.assert_not_called()
        store.assert_not_called()

    def test_create_uses_empty_selected_folder_config_first_and_optional_enable(self) -> None:
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            mount = root / "Photos"
            mount.mkdir()
            selected = profile(root)
            configured = Settings("https://photos.example.test", mount)
            events: list[object] = []

            class Managed:
                def __enter__(self):
                    events.append(("manage", selected, mount))

                def __exit__(self, *_args):
                    events.append("unlock")

            with (
                patch("immich_on_demand.controller.select_profile", return_value=selected),
                patch("immich_on_demand.controller.manage_profile", return_value=Managed()),
                patch(
                    "immich_on_demand.controller.save",
                    side_effect=lambda value, path: events.append(("save", value, path)),
                ),
                patch(
                    "immich_on_demand.controller.store_api_key",
                    side_effect=lambda value, purpose, secret, **kwargs: events.append(
                        ("key", purpose, secret, kwargs["profile_id"])
                    ),
                ),
                patch(
                    "immich_on_demand.controller.write_profile_lifecycle",
                    side_effect=lambda value, lifecycle: events.append(
                        ("lifecycle", lifecycle)
                    ),
                ),
                patch(
                    "immich_on_demand.controller.enable_profile",
                    side_effect=lambda value: events.append(("enable", value)),
                ),
            ):
                result = create_profile(
                    "home",
                    configured,
                    "read-key",
                    "mutation-key",
                    enabled=True,
                )

            self.assertEqual(result, selected)
            self.assertEqual(
                events,
                [
                    ("manage", selected, mount),
                    ("save", configured, selected.config / "config.json"),
                    ("lifecycle", ProfileLifecycle.DISABLED),
                    ("key", "read-only", "read-key", "home"),
                    ("key", "mutation", "mutation-key", "home"),
                    "unlock",
                    ("enable", selected),
                ],
            )

            (mount / "not-empty").touch()
            with self.assertRaisesRegex(ValueError, "empty"):
                create_profile("work", configured, "read-key", "", enabled=False)

    def test_create_never_overwrites_an_existing_profile(self) -> None:
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            mount = root / "Photos"
            mount.mkdir()
            selected = profile(root)
            selected.config.mkdir(parents=True)
            config = selected.config / "config.json"
            config.write_bytes(b"existing")
            save_profile = patch("immich_on_demand.controller.save")
            store_key = patch("immich_on_demand.controller.store_api_key")

            class Managed:
                def __enter__(self):
                    return selected

                def __exit__(self, *_args):
                    return None

            with (
                patch("immich_on_demand.controller.select_profile", return_value=selected),
                patch("immich_on_demand.controller.manage_profile", return_value=Managed()),
                save_profile as save,
                store_key as store,
                self.assertRaisesRegex(ProfileError, "already exists"),
            ):
                create_profile(
                    "home",
                    Settings("https://photos.example.test", mount),
                    "read-key",
                    "mutation-key",
                    enabled=False,
                )
            self.assertEqual(config.read_bytes(), b"existing")
            save.assert_not_called()
            store.assert_not_called()

    def test_profile_state_uses_lifecycle_unit_and_bounded_control_status(self) -> None:
        root = Path("/profiles/home")
        selected = profile(root)
        mounted = {
            "lifecycle": "enabled",
            "mounted": True,
            "online": True,
            "pending_uploads": 0,
            "upload_quarantined": 0,
            "upload_attention": 0,
        }
        with (
            patch("immich_on_demand.controller.load", return_value=settings(root)),
            patch(
                "immich_on_demand.controller.read_profile_lifecycle",
                return_value=ProfileLifecycle.ENABLED,
            ),
            patch(
                "immich_on_demand.controller.subprocess.run",
                side_effect=systemctl(("active", "enabled")),
            ),
            patch(
                "immich_on_demand.controller.run_action",
                AsyncMock(return_value=mounted),
            ) as action,
        ):
            view = inspect_profile(selected)

        self.assertEqual(view.profile, selected)
        self.assertEqual(view.path, root / "Immich")
        self.assertEqual(view.server_origin, "https://photos.example.test")
        self.assertEqual(view.state, ProfileState.MOUNTED)
        action.assert_awaited_once_with(selected, "status")

    def test_draining_attention_and_disabled_need_no_guessing(self) -> None:
        root = Path("/profiles/home")
        selected = profile(root)
        with (
            patch("immich_on_demand.controller.load", return_value=settings(root)),
            patch(
                "immich_on_demand.controller.read_profile_lifecycle",
                return_value=ProfileLifecycle.DRAINING,
            ),
            patch(
                "immich_on_demand.controller.subprocess.run",
                side_effect=systemctl(("active", "disabled")),
            ),
            patch(
                "immich_on_demand.controller.run_action",
                AsyncMock(
                    return_value={
                        "lifecycle": "draining",
                        "mounted": False,
                        "online": True,
                        "pending_uploads": 1,
                        "upload_quarantined": 0,
                        "upload_attention": 1,
                    }
                ),
            ),
        ):
            self.assertEqual(inspect_profile(selected).state, ProfileState.NEEDS_ATTENTION)

        with (
            patch("immich_on_demand.controller.load", return_value=settings(root)),
            patch(
                "immich_on_demand.controller.read_profile_lifecycle",
                return_value=ProfileLifecycle.DISABLED,
            ),
            patch(
                "immich_on_demand.controller.subprocess.run",
                side_effect=systemctl(("inactive", "disabled")),
            ),
            patch("immich_on_demand.controller.run_action") as action,
        ):
            self.assertEqual(inspect_profile(selected).state, ProfileState.DISABLED)
            action.assert_not_called()

    def test_startup_grace_and_mounted_drain_are_not_reported_as_failed(self) -> None:
        root = Path("/profiles/home")
        selected = profile(root)
        with (
            patch("immich_on_demand.controller.load", return_value=settings(root)),
            patch(
                "immich_on_demand.controller.read_profile_lifecycle",
                return_value=ProfileLifecycle.ENABLED,
            ),
            patch(
                "immich_on_demand.controller.subprocess.run",
                side_effect=systemctl(
                    ("active", "enabled"), ("active", "enabled")
                ),
            ),
            patch("immich_on_demand.controller.run_action", side_effect=RuntimeError),
            patch(
                "immich_on_demand.controller.time.monotonic",
                side_effect=(1.0, 1.0, 602.0, 602.0),
            ),
        ):
            self.assertEqual(inspect_profile(selected).state, ProfileState.ENABLING)
            self.assertEqual(inspect_profile(selected).state, ProfileState.FAILED)

        draining = {
            "lifecycle": "draining",
            "mounted": True,
            "online": True,
            "pending_uploads": 1,
            "upload_quarantined": 0,
            "upload_attention": 0,
        }
        with (
            patch("immich_on_demand.controller.load", return_value=settings(root)),
            patch(
                "immich_on_demand.controller.read_profile_lifecycle",
                return_value=ProfileLifecycle.DRAINING,
            ),
            patch(
                "immich_on_demand.controller.subprocess.run",
                side_effect=systemctl(("active", "disabled")),
            ),
            patch(
                "immich_on_demand.controller.run_action",
                AsyncMock(return_value=draining),
            ),
        ):
            self.assertEqual(inspect_profile(selected).state, ProfileState.DISABLING)

    def test_systemd_auto_restart_is_failed_not_enabling(self) -> None:
        root = Path("/profiles/home")
        selected = profile(root)

        def run(arguments, **_kwargs):
            return subprocess.CompletedProcess(
                arguments,
                0,
                "ActiveState=activating\nSubState=auto-restart\nUnitFileState=enabled\n",
                "",
            )

        with (
            patch("immich_on_demand.controller.load", return_value=settings(root)),
            patch(
                "immich_on_demand.controller.read_profile_lifecycle",
                return_value=ProfileLifecycle.ENABLED,
            ),
            patch("immich_on_demand.controller.subprocess.run", side_effect=run),
            patch("immich_on_demand.controller.run_action") as action,
        ):
            self.assertEqual(inspect_profile(selected).state, ProfileState.FAILED)

        action.assert_not_called()

    def test_enable_and_disable_use_safe_durable_order(self) -> None:
        selected = profile(Path("/profiles/home"))
        events: list[object] = []

        def write(_profile: Profile, lifecycle: ProfileLifecycle) -> None:
            events.append(("write", lifecycle))

        async def action(_profile: Profile, name: str):
            events.append(("control", name))
            return {"lifecycle": "draining"}

        def run(arguments, **_kwargs):
            events.append(tuple(arguments))
            return subprocess.CompletedProcess(arguments, 0)

        with (
            patch("immich_on_demand.controller.write_profile_lifecycle", side_effect=write),
            patch("immich_on_demand.controller.run_action", side_effect=action),
            patch("immich_on_demand.controller.subprocess.run", side_effect=run),
        ):
            enable_profile(selected)
            disable_profile(selected)

        self.assertEqual(
            events,
            [
                ("write", ProfileLifecycle.ENABLED),
                (
                    "systemctl",
                    "--user",
                    "enable",
                    "--now",
                    "immich-on-demand@home.service",
                ),
                ("control", "disable"),
                (
                    "systemctl",
                    "--user",
                    "disable",
                    "immich-on-demand@home.service",
                ),
            ],
        )

    def test_retry_restarts_only_a_non_disabled_profile(self) -> None:
        selected = profile(Path("/profiles/home"))
        with (
            patch(
                "immich_on_demand.controller.read_profile_lifecycle",
                return_value=ProfileLifecycle.ENABLED,
            ),
            patch(
                "immich_on_demand.controller.subprocess.run",
                side_effect=systemctl(("inactive", "disabled")),
            ) as run,
        ):
            retry_profile(selected)
        self.assertEqual(
            run.call_args_list[-1].args[0],
            [
                "systemctl",
                "--user",
                "restart",
                "immich-on-demand@home.service",
            ],
        )
        self.assertEqual(
            run.call_args_list[-2].args[0],
            [
                "systemctl",
                "--user",
                "enable",
                "--now",
                "immich-on-demand@home.service",
            ],
        )

        with patch(
            "immich_on_demand.controller.read_profile_lifecycle",
            return_value=ProfileLifecycle.DISABLED,
        ):
            with self.assertRaisesRegex(ProfileError, "cannot be retried"):
                retry_profile(selected)

    def test_disable_accepts_a_lost_reply_only_after_durable_transition(self) -> None:
        selected = profile(Path("/profiles/home"))

        with (
            patch(
                "immich_on_demand.controller.run_action",
                AsyncMock(side_effect=RuntimeError("socket closed")),
            ),
            patch(
                "immich_on_demand.controller.read_profile_lifecycle",
                return_value=ProfileLifecycle.DRAINING,
            ),
            patch(
                "immich_on_demand.controller.subprocess.run",
                side_effect=systemctl(),
            ) as run,
        ):
            disable_profile(selected)

        self.assertEqual(
            run.call_args.args[0],
            [
                "systemctl",
                "--user",
                "disable",
                "immich-on-demand@home.service",
            ],
        )

        with (
            patch(
                "immich_on_demand.controller.run_action",
                AsyncMock(side_effect=RuntimeError("socket closed after drain")),
            ),
            patch(
                "immich_on_demand.controller.read_profile_lifecycle",
                return_value=ProfileLifecycle.DISABLED,
            ),
            patch(
                "immich_on_demand.controller.subprocess.run",
                side_effect=systemctl(),
            ),
        ):
            disable_profile(selected)

        with (
            patch(
                "immich_on_demand.controller.run_action",
                AsyncMock(side_effect=RuntimeError("socket unavailable")),
            ),
            patch(
                "immich_on_demand.controller.read_profile_lifecycle",
                return_value=ProfileLifecycle.ENABLED,
            ),
        ):
            with self.assertRaisesRegex(RuntimeError, "socket unavailable"):
                disable_profile(selected)

    def test_remove_rechecks_disabled_inactive_units_then_purges(self) -> None:
        selected = profile(Path("/profiles/default"), "default")
        calls: list[object] = []

        def run(arguments, **_kwargs):
            calls.append(tuple(arguments))
            if "show" in arguments:
                return subprocess.CompletedProcess(
                    arguments,
                    0,
                    "ActiveState=inactive\nUnitFileState=disabled\n",
                    "",
                )
            return subprocess.CompletedProcess(arguments, 0, "", "")

        with (
            patch(
                "immich_on_demand.controller.read_profile_lifecycle",
                return_value=ProfileLifecycle.DISABLED,
            ),
            patch("immich_on_demand.controller.subprocess.run", side_effect=run),
            patch(
                "immich_on_demand.controller.purge_profile",
                side_effect=lambda value, *, before_commit: (
                    before_commit(),
                    calls.append(("purge", value)),
                ),
            ),
        ):
            remove_profile(selected)

        self.assertEqual(calls[-1], ("purge", selected))
        self.assertEqual(
            sum(call[:3] == ("systemctl", "--user", "show") for call in calls),
            4,
        )

    def test_linked_or_unknown_unit_state_is_never_safe_to_remove(self) -> None:
        selected = profile(Path("/profiles/home"))
        for returncode, unit_file in ((0, "linked"), (1, "disabled")):
            with (
                self.subTest(returncode=returncode, unit_file=unit_file),
                patch(
                    "immich_on_demand.controller.read_profile_lifecycle",
                    return_value=ProfileLifecycle.DISABLED,
                ),
                patch(
                    "immich_on_demand.controller.subprocess.run",
                    side_effect=systemctl(
                        ("inactive", unit_file), returncode=returncode
                    ),
                ),
                patch("immich_on_demand.controller.purge_profile") as purge,
                self.assertRaisesRegex(ProfileError, "disabled and stopped"),
            ):
                remove_profile(selected)
            purge.assert_not_called()

    def test_reconcile_resumes_a_disabled_inactive_drain_without_enabling_it(self) -> None:
        selected = profile(Path("/profiles/home"))
        calls: list[tuple[str, ...]] = []

        def run(arguments, **_kwargs):
            calls.append(tuple(arguments))
            if "show" in arguments:
                return subprocess.CompletedProcess(
                    arguments,
                    0,
                    "ActiveState=inactive\nUnitFileState=disabled\n",
                    "",
                )
            return subprocess.CompletedProcess(arguments, 0, "", "")

        with (
            patch(
                "immich_on_demand.controller.read_profile_lifecycle",
                return_value=ProfileLifecycle.DRAINING,
            ),
            patch("immich_on_demand.controller.subprocess.run", side_effect=run),
        ):
            reconcile_profile(selected)

        self.assertEqual(
            calls[-1],
            (
                "systemctl",
                "--user",
                "start",
                "immich-on-demand@home.service",
            ),
        )


if __name__ == "__main__":
    unittest.main()
