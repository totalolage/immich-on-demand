import importlib
import json
import os
from pathlib import Path, PurePosixPath
import runpy
import sys
import tempfile
import types
import unittest
from unittest import mock
from urllib.parse import unquote, urlsplit
import weakref


class _File:
    def __init__(self, path: str) -> None:
        self.path = PurePosixPath(path)

    @classmethod
    def new_for_path(cls, path: str):
        return cls(path)

    @classmethod
    def new_for_uri(cls, uri: str):
        return cls(unquote(urlsplit(uri).path))

    def equal(self, other) -> bool:
        return self.path == other.path

    def has_prefix(self, prefix) -> bool:
        return prefix.path in self.path.parents


class _FileInfo:
    def __init__(self, path: str, *, directory: bool = False) -> None:
        self.location = _File(path)
        self.directory = directory
        self.emblems: list[str] = []
        self.invalidations = 0

    def weak_ref(self):
        return weakref.ref(self)

    def get_location(self):
        return self.location

    def get_uri(self) -> str:
        return Path(str(self.location.path)).as_uri()

    def is_directory(self) -> bool:
        return self.directory

    def add_emblem(self, emblem: str) -> None:
        self.emblems.append(emblem)

    def invalidate_extension_info(self) -> None:
        self.invalidations += 1

class _MenuItem:
    def __init__(self, **properties) -> None:
        self.properties = properties
        self._callback = None
        self._callback_args = ()

    def connect(self, signal: str, callback, *args) -> None:
        if signal != "activate":
            raise AssertionError(f"unexpected signal: {signal}")
        self._callback = callback
        self._callback_args = args

    def activate(self) -> None:
        if self._callback is None:
            raise AssertionError("menu item has no callback")
        self._callback(self, *self._callback_args)


class _Subprocess:
    calls: list[tuple[list[str], int]] = []
    pending: list["_Subprocess"] = []
    pending_descriptions: list["_Subprocess"] = []
    descriptions: list[tuple[str, list[str]]] = []

    def __init__(self, argv) -> None:
        self.argv = argv
        self.callback = None
        self.callback_args = ()

    @classmethod
    def new(cls, argv, flags):
        cls.calls.append((list(argv), flags))
        return cls(argv)

    def wait_async(self, _cancellable, callback, *args) -> None:
        self.callback = callback
        self.callback_args = args
        self.pending.append(self)

    def wait_finish(self, _result) -> bool:
        return True

    def complete(self) -> None:
        if self.callback is None:
            raise AssertionError("subprocess has no completion callback")
        self.pending.remove(self)
        self.callback(self, object(), *self.callback_args)

    def communicate_utf8_async(self, _input, _cancellable, callback, batch) -> None:
        command, option, profile, action, *uris = self.argv
        if (command, option, action) != ("immich-on-demand-desktop", "--profile", "--describe"):
            raise AssertionError(self.argv)
        self.descriptions.append((profile, uris))
        self.callback = callback
        self.callback_args = (batch,)
        self.pending_descriptions.append(self)

    def communicate_utf8_finish(self, result):
        return True, json.dumps(result), None

    def get_successful(self) -> bool:
        return self.successful

    def finish_description(self, response, *, successful=True) -> None:
        self.pending_descriptions.remove(self)
        self.successful = successful
        self.callback(self, response, *self.callback_args)


class _GObjectBase:
    pass


class _MenuProvider:
    pass


class _InfoProvider:
    pass


class _GLib:
    callbacks: list[tuple[object, tuple[object, ...]]] = []
    timeouts: list[tuple[int, object, tuple[object, ...]]] = []

    @classmethod
    def idle_add(cls, callback, *args) -> int:
        cls.callbacks.append((callback, args))
        return len(cls.callbacks)

    @classmethod
    def timeout_add(cls, milliseconds: int, callback, *args) -> int:
        cls.timeouts.append((milliseconds, callback, args))
        return len(cls.timeouts)


class _OperationResult:
    COMPLETE = 0
    FAILED = 1
    IN_PROGRESS = 2


def _load_extension_module():
    gi = types.ModuleType("gi")
    repository = types.ModuleType("gi.repository")
    gi.require_version = lambda _namespace, _version: None
    repository.Gio = types.SimpleNamespace(
        File=_File,
        Subprocess=_Subprocess,
        SubprocessFlags=types.SimpleNamespace(NONE=0, STDOUT_PIPE=1),
    )
    repository.GObject = types.SimpleNamespace(GObject=_GObjectBase)
    repository.GLib = types.SimpleNamespace(
        idle_add=_GLib.idle_add,
        timeout_add=_GLib.timeout_add,
    )
    repository.Nautilus = types.SimpleNamespace(
        FileInfo=_FileInfo,
        InfoProvider=_InfoProvider,
        MenuItem=_MenuItem,
        MenuProvider=_MenuProvider,
        OperationResult=_OperationResult,
    )
    gi.repository = repository
    sys.modules.pop("immich_on_demand.nautilus_extension", None)
    with mock.patch.dict(sys.modules, {"gi": gi, "gi.repository": repository}):
        return importlib.import_module("immich_on_demand.nautilus_extension")


def _xdg_environment(root: Path) -> dict[str, str]:
    return {
        "XDG_CONFIG_HOME": str(root / "config"),
        "XDG_STATE_HOME": str(root / "state"),
        "XDG_DATA_HOME": str(root / "data"),
        "XDG_CACHE_HOME": str(root / "cache"),
        "XDG_RUNTIME_DIR": str(root / "runtime"),
    }


def _write_config(
    root: Path, mount_path: Path, profile_id: str = "home"
) -> Path:
    application = root / "config" / "immich-on-demand"
    registry = application / "profiles"
    directory = registry / profile_id
    for path in (application, registry, directory):
        path.mkdir(mode=0o700, parents=True, exist_ok=True)
        path.chmod(0o700)
    path = directory / "config.json"
    path.write_text(
        json.dumps(
            {
                "server_url": "https://photos.example.test",
                "mount_path": str(mount_path),
            }
        ),
        encoding="utf-8",
    )
    path.chmod(0o600)
    return path


def _configured_extension(root: Path):
    mount_path = root / "Immich"
    _write_config(root, mount_path)
    with mock.patch.dict(os.environ, _xdg_environment(root), clear=False):
        module = _load_extension_module()
        return module, module.NautilusExtension(), mount_path


def _drain_descriptions(response, *, successful=True) -> None:
    while _GLib.callbacks or _Subprocess.pending_descriptions:
        if _GLib.callbacks:
            callback, args = _GLib.callbacks.pop(0)
            callback(*args)
        if _Subprocess.pending_descriptions:
            _Subprocess.pending_descriptions[0].finish_description(
                response, successful=successful
            )


def _reset_fakes() -> None:
    _Subprocess.calls.clear()
    _Subprocess.pending.clear()
    _GLib.callbacks.clear()
    _GLib.timeouts.clear()
    _Subprocess.pending_descriptions.clear()
    _Subprocess.descriptions.clear()


class NautilusExtensionTests(unittest.TestCase):
    def setUp(self) -> None:
        _reset_fakes()

    def tearDown(self) -> None:
        _reset_fakes()
        sys.modules.pop("immich_on_demand.nautilus_extension", None)

    def test_mount_background_actions_launch_only_when_activated(self) -> None:
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            mount_path = root / "Immich"
            _write_config(root, mount_path)
            with mock.patch.dict(os.environ, _xdg_environment(root), clear=False):
                module = _load_extension_module()
                extension = module.NautilusExtension()

            items = extension.get_background_items(
                _FileInfo(str(mount_path), directory=True)
            )

            self.assertEqual(
                [item.properties["label"] for item in items],
                [
                    "Refresh Immich",
                    "Manage Pending Uploads",
                    "Immich On-Demand Settings",
                ],
            )
            self.assertEqual(_Subprocess.calls, [])

            items[0].activate()
            items[1].activate()
            items[2].activate()
            self.assertEqual(
                _Subprocess.calls,
                [
                    (
                        [
                            "immich-on-demand-desktop",
                            "--profile",
                            "home",
                            "--action",
                            "refresh",
                        ],
                        0,
                    ),
                    (["immich-on-demand-desktop", "--profile", "home", "--view", "uploads"], 0),
                    (["immich-on-demand-desktop", "--profile", "home", "--view", "settings"], 0),
                ],
            )

    def test_batched_description_invalidates_files_then_applies_cached_emblems(self) -> None:
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            module, extension, mount_path = _configured_extension(root)

            files = [
                _FileInfo(str(mount_path / "first.jpg")),
                _FileInfo(str(mount_path / "second.jpg")),
            ]
            response = {
                "items": [
                    {
                        "uri": files[0].get_uri(),
                        "cached": True,
                        "pinned": True,
                        "busy": False,
                        "recoverable": False,
                    },
                    {
                        "uri": files[1].get_uri(),
                        "cached": False,
                        "pinned": False,
                        "busy": True,
                        "recoverable": True,
                    },
                ]
            }

            for file in files:
                self.assertEqual(extension.update_file_info(file), _OperationResult.COMPLETE)

            self.assertEqual(len(_GLib.callbacks), 1)
            callback, args = _GLib.callbacks.pop(0)
            self.assertFalse(callback(*args))
            self.assertEqual(
                _Subprocess.descriptions,
                [("home", [file.get_uri() for file in files])],
            )
            self.assertEqual([file.invalidations for file in files], [0, 0])
            _Subprocess.pending_descriptions[0].finish_description(response)

            for file in files:
                self.assertEqual(file.invalidations, 1)
                extension.update_file_info(file)

            self.assertEqual(
                files[0].emblems,
                [
                    "immich-on-demand-cached",
                    "immich-on-demand-pinned",
                ],
            )
            self.assertEqual(
                files[1].emblems,
                ["immich-on-demand-busy", "immich-on-demand-recoverable"],
            )

    def test_interleaved_profiles_use_separate_batches_caches_and_actions(
        self,
    ) -> None:
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            home_mount = root / "Home"
            work_mount = root / "Work"
            _write_config(root, home_mount, "home")
            _write_config(root, work_mount, "work")
            with mock.patch.dict(os.environ, _xdg_environment(root), clear=False):
                module = _load_extension_module()
                extension = module.NautilusExtension()

            files = [
                _FileInfo(str(home_mount / "first.jpg")),
                _FileInfo(str(work_mount / "second.jpg")),
                _FileInfo(str(home_mount / "third.jpg")),
            ]
            for file in files:
                extension.update_file_info(file)

            response = {
                "items": [
                    {"uri": file.get_uri(), "cached": True, "pinned": False,
                     "busy": False, "recoverable": False}
                    for file in files
                ]
            }
            for indexes in ((0, 2), (1,)):
                callback, args = _GLib.callbacks.pop(0)
                callback(*args)
                _Subprocess.pending_descriptions[0].finish_description(
                    {"items": [response["items"][index] for index in indexes]}
                )
            self.assertEqual(
                _Subprocess.descriptions,
                [
                    ("home", [files[0].get_uri(), files[2].get_uri()]),
                    ("work", [files[1].get_uri()]),
                ],
            )
            self.assertEqual(
                set(extension._cache),
                {
                    ("home", files[0].get_uri()),
                    ("work", files[1].get_uri()),
                    ("home", files[2].get_uri()),
                },
            )
            _Subprocess.calls.clear()

            work_items = extension.get_background_items(
                _FileInfo(str(work_mount), directory=True)
            )
            work_items[0].activate()
            self.assertEqual(
                _Subprocess.calls,
                [
                    (
                        [
                            "immich-on-demand-desktop",
                            "--profile",
                            "work",
                            "--action",
                            "refresh",
                        ],
                        0,
                    )
                ],
            )

    def test_overlapping_active_mounts_make_the_provider_inert(self) -> None:
        for work_mount in ("Home", "Home/Work", "."):
            with self.subTest(work_mount=work_mount), tempfile.TemporaryDirectory() as directory:
                root = Path(directory)
                home = root / "Home"
                _write_config(root, home, "home")
                _write_config(root, root / work_mount, "work")
                with mock.patch.dict(
                    os.environ, _xdg_environment(root), clear=False
                ):
                    module = _load_extension_module()
                    extension = module.NautilusExtension()

                self.assertEqual(extension._mounts, ())
                self.assertEqual(
                    extension.get_background_items(
                        _FileInfo(str(home), directory=True)
                    ),
                    [],
                )

    def test_one_unreadable_active_config_makes_the_provider_inert(self) -> None:
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            _write_config(root, root / "Home", "home")
            unreadable = _write_config(root, root / "Work", "work")
            unreadable.chmod(0o644)
            with mock.patch.dict(os.environ, _xdg_environment(root), clear=False):
                module = _load_extension_module()
                extension = module.NautilusExtension()

            self.assertEqual(extension._mounts, ())

    def test_busy_state_invalidates_again_after_the_cache_ttl(self) -> None:
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            module, extension, mount_path = _configured_extension(root)
            file = _FileInfo(str(mount_path / "pending.jpg"))
            uri = file.get_uri()
            response = {
                "items": [
                    {
                        "uri": uri,
                        "cached": False,
                        "pinned": True,
                        "busy": True,
                        "recoverable": False,
                    }
                ]
            }

            extension.update_file_info(file)
            _drain_descriptions(response)

            self.assertIn(("home", uri), extension._cache)
            self.assertEqual(file.invalidations, 1)
            extension.update_file_info(file)
            self.assertEqual(len(_GLib.timeouts), 1)
            milliseconds, callback, args = _GLib.timeouts.pop(0)
            self.assertEqual(milliseconds, int(module._CACHE_SECONDS * 1000))
            self.assertFalse(callback(*args))
            self.assertNotIn(("home", uri), extension._cache)
            self.assertEqual(file.invalidations, 2)

    def test_discarded_files_do_not_delay_the_next_live_description(self) -> None:
        with tempfile.TemporaryDirectory() as directory:
            _module, extension, mount_path = _configured_extension(Path(directory))
            for number in range(128):
                file = _FileInfo(str(mount_path / f"discarded-{number}.jpg"))
                file_ref = weakref.ref(file)
                extension.update_file_info(file)
                del file
                self.assertIsNone(file_ref())

            live_file = _FileInfo(str(mount_path / "live.jpg"))
            extension.update_file_info(live_file)
            _drain_descriptions({"items": []})
            self.assertEqual(_Subprocess.descriptions, [("home", [live_file.get_uri()])])

            extension.update_file_info(_FileInfo(str(mount_path / "discarded.jpg")))
            _drain_descriptions({"items": []})
            self.assertEqual(len(_Subprocess.descriptions), 1)
            self.assertEqual(extension._inflight, {})
            self.assertEqual(_GLib.callbacks, [])

    def test_evict_completion_discards_an_older_description(self) -> None:
        with tempfile.TemporaryDirectory() as directory:
            _module, extension, mount_path = _configured_extension(Path(directory))
            file = _FileInfo(str(mount_path / "photo.jpg"))
            uri = file.get_uri()
            extension.update_file_info(file)
            callback, args = _GLib.callbacks.pop(0)
            callback(*args)
            evict = extension.get_file_items([file])[1]
            evict.activate()
            _Subprocess.pending[0].complete()
            stale_state = {
                "uri": uri,
                "cached": True,
                "pinned": False,
                "busy": False,
                "recoverable": False,
            }
            _Subprocess.pending_descriptions[0].finish_description({"items": [stale_state]})
            self.assertNotIn(("home", uri), extension._cache)
            self.assertEqual(file.invalidations, 1)

            _drain_descriptions({"items": [{**stale_state, "cached": False}]})
            extension.update_file_info(file)
            self.assertEqual(_Subprocess.descriptions, [("home", [uri]), ("home", [uri])])
            self.assertEqual(file.emblems, [])
            self.assertEqual(file.invalidations, 2)

    def test_action_refreshes_a_replacement_file_object_at_the_same_uri(self) -> None:
        with tempfile.TemporaryDirectory() as directory:
            _module, extension, mount_path = _configured_extension(Path(directory))
            path = mount_path / "photo.jpg"
            original = _FileInfo(str(path))
            extension.get_file_items([original])[1].activate()
            del original

            replacement = _FileInfo(str(path))
            uri = replacement.get_uri()
            extension.update_file_info(replacement)
            callback, args = _GLib.callbacks.pop(0)
            callback(*args)
            _Subprocess.pending[0].complete()

            state = {
                "uri": uri,
                "cached": True,
                "pinned": False,
                "busy": False,
                "recoverable": False,
            }
            _Subprocess.pending_descriptions[0].finish_description({"items": [state]})
            self.assertNotIn(("home", uri), extension._cache)
            _drain_descriptions({"items": [{**state, "cached": False}]})
            self.assertEqual(_Subprocess.descriptions, [("home", [uri]), ("home", [uri])])
            self.assertEqual(replacement.invalidations, 2)
            self.assertFalse(extension._cache[("home", uri)][1]["cached"])

    def test_description_batches_are_capped_at_64_uris(self) -> None:
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            module, extension, mount_path = _configured_extension(root)

            files = [
                _FileInfo(str(mount_path / f"asset-{index}.jpg"))
                for index in range(65)
            ]
            for file in files:
                extension.update_file_info(file)

            _drain_descriptions({"items": []})

            self.assertEqual(
                [len(uris) for _profile, uris in _Subprocess.descriptions],
                [64, 1],
            )
            self.assertFalse(extension._inflight)

    def test_description_batches_stay_below_the_control_byte_budget(self) -> None:
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            module, extension, mount_path = _configured_extension(root)

            files = [
                _FileInfo(str(mount_path / (f"{index}-" + "x" * 1990)))
                for index in range(40)
            ]
            for file in files:
                extension.update_file_info(file)

            _drain_descriptions({"items": []})

            batches = [uris for _profile, uris in _Subprocess.descriptions]
            self.assertGreater(len(batches), 1)
            for uris in batches:
                frame = json.dumps(
                    {
                        "id": (1 << 63) - 1,
                        "method": "describe",
                        "params": {"uris": uris},
                    },
                    ensure_ascii=False,
                    separators=(",", ":"),
                ).encode("utf-8") + b"\n"
                self.assertLess(len(frame), 48 * 1024)
            self.assertFalse(extension._inflight)

    def test_recent_description_is_reused_without_another_control_call(self) -> None:
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            module, extension, mount_path = _configured_extension(root)

            first = _FileInfo(str(mount_path / "cached.jpg"))
            uri = first.get_uri()
            response = {
                "items": [
                    {"uri": uri, "cached": True, "pinned": False,
                     "busy": False, "recoverable": False},
                ]
            }
            with mock.patch.object(module.time, "monotonic", side_effect=[100.0, 101.0]):
                extension.update_file_info(first)
                _drain_descriptions(response)

                repeated = _FileInfo(str(mount_path / "cached.jpg"))
                self.assertEqual(extension.update_file_info(repeated), _OperationResult.COMPLETE)

            self.assertEqual(repeated.emblems, ["immich-on-demand-cached"])
            self.assertEqual(len(_Subprocess.descriptions), 1)
            self.assertEqual(_GLib.callbacks, [])

            with mock.patch.object(module.time, "monotonic", return_value=103.0):
                self.assertEqual(
                    extension.update_file_info(repeated), _OperationResult.COMPLETE
                )
            self.assertEqual(len(_GLib.callbacks), 1)

    def test_describe_failure_does_not_invalidate_or_retry_the_file(self) -> None:
        with tempfile.TemporaryDirectory() as directory:
            module, extension, mount_path = _configured_extension(Path(directory))
            file = _FileInfo(str(mount_path / "failed.jpg"))
            extension.update_file_info(file)

            _drain_descriptions(None, successful=False)

            self.assertEqual(file.invalidations, 0)
            self.assertEqual(extension._inflight, {})
            self.assertEqual(_GLib.callbacks, [])

    def test_describe_start_failure_clears_the_inflight_uris(self) -> None:
        with tempfile.TemporaryDirectory() as directory:
            _module, extension, mount_path = _configured_extension(Path(directory))
            file = _FileInfo(str(mount_path / "photo.jpg"))
            extension.update_file_info(file)

            with mock.patch(
                 __name__ + "._Subprocess.new", side_effect=RuntimeError("helper unavailable")
            ):
                callback, args = _GLib.callbacks.pop(0)
                self.assertFalse(callback(*args))

            self.assertEqual(file.invalidations, 0)
            self.assertEqual(extension._inflight, {})
            self.assertEqual(_GLib.callbacks, [])

    def test_outside_mount_and_oversized_uri_complete_without_control_work(self) -> None:
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            _module, extension, mount_path = _configured_extension(root)
            for path in (root / "outside.jpg", mount_path / ("x" * (48 * 1024))):
                self.assertEqual(
                    extension.update_file_info(_FileInfo(str(path))),
                    _OperationResult.COMPLETE,
                )
            self.assertEqual(_GLib.callbacks, [])

    def test_one_mounted_file_can_be_evicted_without_shell_parsing(self) -> None:
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            mount_path = root / "Immich"
            asset_path = mount_path / "name with spaces.jpg"
            _write_config(root, mount_path)
            with mock.patch.dict(os.environ, _xdg_environment(root), clear=False):
                module = _load_extension_module()
                extension = module.NautilusExtension()

            items = extension.get_file_items([_FileInfo(str(asset_path))])

            self.assertEqual(
                [item.properties["label"] for item in items],
                ["Pin for Offline Use", "Evict Local Copy"],
            )
            self.assertEqual(_Subprocess.calls, [])

            items[0].activate()
            items[1].activate()
            self.assertEqual(
                _Subprocess.calls,
                [
                    (
                        [
                            "immich-on-demand-desktop",
                            "--profile",
                            "home",
                            "--action",
                            "pin",
                            "--uri",
                            asset_path.as_uri(),
                        ],
                        0,
                    ),
                    (
                        [
                            "immich-on-demand-desktop",
                            "--profile",
                            "home",
                            "--action",
                            "evict",
                            "--uri",
                            asset_path.as_uri(),
                        ],
                        0,
                    )
                ],
            )

    def test_recent_pinned_state_replaces_pin_and_evict_with_unpin(self) -> None:
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            module, extension, mount_path = _configured_extension(root)
            asset = _FileInfo(str(mount_path / "pinned.jpg"))
            extension._cache[("home", asset.get_uri())] = (
                module.time.monotonic() + 10,
                {
                    "cached": True,
                    "pinned": True,
                    "busy": False,
                    "recoverable": False,
                },
            )

            items = extension.get_file_items([asset])

            self.assertEqual(
                [item.properties["label"] for item in items],
                ["Unpin"],
            )
            items[0].activate()
            self.assertIn(("home", asset.get_uri()), extension._cache)
            self.assertEqual(asset.invalidations, 0)
            _Subprocess.pending[0].complete()
            self.assertNotIn(("home", asset.get_uri()), extension._cache)
            self.assertEqual(asset.invalidations, 1)
            self.assertEqual(
                _Subprocess.calls,
                [
                    (
                        [
                            "immich-on-demand-desktop",
                            "--profile",
                            "home",
                            "--action",
                            "unpin",
                            "--uri",
                            asset.get_uri(),
                        ],
                        0,
                    )
                ],
            )

    def test_pin_launch_refreshes_from_the_daemon_before_completion(self) -> None:
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            module, extension, mount_path = _configured_extension(root)
            asset = _FileInfo(str(mount_path / "slow-video.mp4"))
            uri = asset.get_uri()
            extension._cache[("home", uri)] = (
                module.time.monotonic() + 10,
                {
                    "cached": False,
                    "pinned": False,
                    "busy": False,
                    "recoverable": False,
                },
            )

            items = extension.get_file_items([asset])
            items[0].activate()

            self.assertIn(("home", uri), extension._cache)
            self.assertEqual(asset.invalidations, 0)
            self.assertEqual(len(_Subprocess.pending), 1)
            self.assertEqual(len(_GLib.timeouts), 1)
            _milliseconds, callback, args = _GLib.timeouts.pop(0)
            self.assertFalse(callback(*args))
            self.assertNotIn(("home", uri), extension._cache)
            self.assertEqual(asset.invalidations, 1)
            self.assertEqual(len(_Subprocess.pending), 1)

    def test_failed_pinned_download_can_be_retried_or_unpinned(self) -> None:
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            module, extension, mount_path = _configured_extension(root)
            asset = _FileInfo(str(mount_path / "retry.jpg"))
            extension._cache[("home", asset.get_uri())] = (
                module.time.monotonic() + 10,
                {
                    "cached": False,
                    "pinned": True,
                    "busy": False,
                    "recoverable": False,
                },
            )

            items = extension.get_file_items([asset])

            self.assertEqual(
                [item.properties["label"] for item in items],
                ["Retry Pinned Download", "Unpin"],
            )
            items[0].activate()
            self.assertEqual(
                _Subprocess.calls[0][0],
                [
                    "immich-on-demand-desktop",
                    "--profile",
                    "home",
                    "--action",
                    "pin",
                    "--uri",
                    asset.get_uri(),
                ],
            )

    def test_scope_uses_path_components_and_is_cached_at_startup(self) -> None:
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            mount_path = root / "Immich"
            _write_config(root, mount_path)
            with mock.patch.dict(os.environ, _xdg_environment(root), clear=False):
                module = _load_extension_module()
                extension = module.NautilusExtension()

            _write_config(root, root / "Changed")
            with mock.patch.object(
                Path, "read_text", side_effect=AssertionError("configuration reread")
            ):
                self.assertEqual(
                    len(
                        extension.get_background_items(
                            _FileInfo(str(mount_path / "folder"), directory=True)
                        )
                    ),
                    3,
                )
                self.assertEqual(
                    extension.get_background_items(
                        _FileInfo(str(root / "Immich-copy"), directory=True)
                    ),
                    [],
                )
                self.assertEqual(
                    extension.get_background_items(
                        _FileInfo(str(root), directory=True)
                    ),
                    [],
                )

            self.assertEqual(_Subprocess.calls, [])

    def test_file_menu_rejects_empty_multiple_mixed_and_directories(self) -> None:
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            mount_path = root / "Immich"
            _write_config(root, mount_path)
            with mock.patch.dict(os.environ, _xdg_environment(root), clear=False):
                module = _load_extension_module()
                extension = module.NautilusExtension()

            mounted = _FileInfo(str(mount_path / "one.jpg"))
            other_mounted = _FileInfo(str(mount_path / "two.jpg"))
            outside = _FileInfo(str(root / "outside.jpg"))
            directory_info = _FileInfo(str(mount_path / "folder"), directory=True)

            for selection in (
                [],
                [mounted, other_mounted],
                [mounted, outside],
                [outside],
                [directory_info],
            ):
                with self.subTest(count=len(selection)):
                    self.assertEqual(extension.get_file_items(selection), [])
            self.assertEqual(_Subprocess.calls, [])

    def test_missing_configuration_makes_the_provider_inert(self) -> None:
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            with mock.patch.dict(os.environ, _xdg_environment(root), clear=False):
                module = _load_extension_module()
                extension = module.NautilusExtension()

            self.assertEqual(
                extension.get_background_items(_FileInfo("/Photos", directory=True)),
                [],
            )
            self.assertEqual(
                extension.get_file_items([_FileInfo("/Photos/photo.jpg")]),
                [],
            )
            self.assertEqual(_Subprocess.calls, [])

    def test_malformed_tilde_mount_makes_the_provider_inert(self) -> None:
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            _write_config(
                root, Path("~immich-on-demand-user-does-not-exist/Immich")
            )
            with mock.patch.dict(os.environ, _xdg_environment(root), clear=False):
                module = _load_extension_module()
                extension = module.NautilusExtension()

            self.assertEqual(
                extension.get_background_items(_FileInfo("/Photos", directory=True)),
                [],
            )

    def test_import_does_not_reach_service_fuse_or_http_modules(self) -> None:
        forbidden = {
            "httpx": None,
            "pyfuse3": None,
            "immich_on_demand.filesystem": None,
            "immich_on_demand.immich": None,
            "immich_on_demand.service": None,
        }
        with mock.patch.dict(sys.modules, forbidden):
            module = _load_extension_module()
        self.assertIsNotNone(module.NautilusExtension)

    def test_packaged_script_exports_the_provider_class(self) -> None:
        module = _load_extension_module()
        script = (
            Path(__file__).parents[1]
            / "packaging"
            / "immich-on-demand-nautilus.py"
        )

        with mock.patch.dict(
            sys.modules, {"immich_on_demand.nautilus_extension": module}
        ):
            namespace = runpy.run_path(script)

        self.assertIs(namespace["NautilusExtension"], module.NautilusExtension)


if __name__ == "__main__":
    unittest.main()
