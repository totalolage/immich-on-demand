from __future__ import annotations

from collections import OrderedDict
from collections.abc import Callable
import gi
import json
from pathlib import Path
import time

from .profiles import Profile, profiles
from .settings import load

gi.require_version("Gio", "2.0")
gi.require_version("Nautilus", "4.1")

from gi.repository import Gio, GLib, GObject, Nautilus


_DESKTOP_CLIENT = "immich-on-demand-desktop"
_MAX_BATCH_URIS = 64
_MAX_BATCH_BYTES = 48 * 1024
_CACHE_SECONDS = 2.0
_MAX_CACHE_ITEMS = 256
_EMBLEMS = (
    ("cached", "immich-on-demand-cached"),
    ("pinned", "immich-on-demand-pinned"),
    ("busy", "immich-on-demand-busy"),
    ("recoverable", "immich-on-demand-recoverable"),
)


_FileRef = Callable[[], Nautilus.FileInfo | None]


def _load_mounts() -> tuple[tuple[Profile, object], ...]:
    try:
        configured: list[tuple[Profile, Path, object]] = []
        for profile in profiles():
            mount_path = load(profile.config / "config.json").mount_path.resolve(
                strict=False
            )
            for _other_profile, other_path, _other_mount in configured:
                if (
                    mount_path == other_path
                    or mount_path in other_path.parents
                    or other_path in mount_path.parents
                ):
                    return ()
            configured.append(
                (profile, mount_path, Gio.File.new_for_path(str(mount_path)))
            )
        return tuple((profile, mount) for profile, _path, mount in configured)
    except Exception:
        return ()


def _describe_request_size(uris: list[str]) -> int:
    return len(
        json.dumps(
            {
                "id": (1 << 63) - 1,
                "method": "describe",
                "params": {"uris": uris},
            },
            ensure_ascii=False,
            separators=(",", ":"),
        ).encode("utf-8")
    ) + 1


class NautilusExtension(
    GObject.GObject,
    Nautilus.MenuProvider,
    Nautilus.InfoProvider,
):
    def __init__(self) -> None:
        super().__init__()
        self._mounts = _load_mounts()
        self._pending: dict[tuple[Profile, str], _FileRef] = {}
        self._inflight: dict[tuple[Profile, str], _FileRef | None] = {}
        self._idle_source = None
        self._cache: OrderedDict[
            tuple[str, str], tuple[float, dict[str, bool]]
        ] = OrderedDict()
        self._busy_refreshes: set[tuple[str, str]] = set()

    def _profile(self, candidate) -> Profile | None:
        for profile, mount in self._mounts:
            if candidate.equal(mount) or candidate.has_prefix(mount):
                return profile
        return None

    def _launch(self, profile: Profile, *arguments: str, invalidate=None) -> None:
        try:
            process = Gio.Subprocess.new(
                [_DESKTOP_CLIENT, "--profile", profile.id, *arguments],
                Gio.SubprocessFlags.NONE,
            )
        except Exception:
            return
        if invalidate is not None:
            uri, file_ref = invalidate
            try:
                process.wait_async(
                    None, self._action_finished, (profile, uri, file_ref)
                )
            except Exception:
                self._invalidate(profile, uri, file_ref)

    def _action_finished(self, process, result, invalidate) -> None:
        profile, uri, file_ref = invalidate
        try:
            process.wait_finish(result)
        except Exception:
            pass
        self._invalidate(profile, uri, file_ref)

    def _invalidate(self, profile: Profile, uri: str, file_ref: _FileRef) -> None:
        self._cache.pop((profile.id, uri), None)
        key = (profile, uri)
        current_ref = self._pending.get(key) or self._inflight.get(key)
        file = current_ref() if current_ref is not None else None
        if file is None:
            file = file_ref()
            current_ref = file_ref
        if key in self._inflight:
            self._inflight[key] = None
            if file is not None:
                self._pending[key] = current_ref
        if file is not None:
            file.invalidate_extension_info()

    def _schedule_refresh(self, profile: Profile, uri: str, file_ref: _FileRef) -> None:
        key = (profile.id, uri)
        if key in self._busy_refreshes:
            return
        self._busy_refreshes.add(key)
        try:
            GLib.timeout_add(
                int(_CACHE_SECONDS * 1000),
                self._refresh_state,
                profile,
                uri,
                file_ref,
            )
        except Exception:
            self._busy_refreshes.discard(key)

    def _refresh_state(self, profile: Profile, uri: str, file_ref: _FileRef) -> bool:
        self._busy_refreshes.discard((profile.id, uri))
        self._invalidate(profile, uri, file_ref)
        return False

    def _activate_refresh(self, _item, profile: Profile) -> None:
        self._launch(profile, "--action", "refresh")

    def _activate_settings(self, _item, profile: Profile) -> None:
        self._launch(profile, "--view", "settings")

    def _activate_uploads(self, _item, profile: Profile) -> None:
        self._launch(profile, "--view", "uploads")

    def _activate_evict(
        self, _item, profile: Profile, uri: str, file_ref: _FileRef
    ) -> None:
        self._launch(
            profile,
            "--action",
            "evict",
            "--uri",
            uri,
            invalidate=(uri, file_ref),
        )

    def _activate_pin(
        self, _item, profile: Profile, action: str, uri: str, file_ref: _FileRef
    ) -> None:
        self._launch(
            profile,
            "--action",
            action,
            "--uri",
            uri,
            invalidate=(uri, file_ref),
        )
        if action == "pin":
            self._schedule_refresh(profile, uri, file_ref)

    @staticmethod
    def _menu_item(name: str, label: str, callback, profile: Profile):
        item = Nautilus.MenuItem(name=f"ImmichOnDemand::{name}", label=label)
        item.connect("activate", callback, profile)
        return item

    def get_background_items(self, current_folder) -> list:
        profile = self._profile(current_folder.get_location())
        if profile is None:
            return []
        return [
            self._menu_item(
                "refresh", "Refresh Immich", self._activate_refresh, profile
            ),
            self._menu_item(
                "uploads",
                "Manage Pending Uploads",
                self._activate_uploads,
                profile,
            ),
            self._menu_item(
                "settings",
                "Immich On-Demand Settings",
                self._activate_settings,
                profile,
            ),
        ]

    def get_file_items(self, files) -> list:
        if len(files) != 1:
            return []
        file = files[0]
        profile = self._profile(file.get_location())
        if file.is_directory() or profile is None:
            return []
        uri = file.get_uri()
        state = self._cached_state(profile, uri)
        file_ref = file.weak_ref()
        pinned = state is not None and state["pinned"]
        action = "unpin" if pinned else "pin"
        pin = Nautilus.MenuItem(
            name="ImmichOnDemand::pin",
            label="Unpin" if action == "unpin" else "Pin for Offline Use",
        )
        pin.connect("activate", self._activate_pin, profile, action, uri, file_ref)
        if pinned and state is not None and not state["cached"] and not state["busy"]:
            retry = Nautilus.MenuItem(
                name="ImmichOnDemand::retry-pin",
                label="Retry Pinned Download",
            )
            retry.connect(
                "activate", self._activate_pin, profile, "pin", uri, file_ref
            )
            return [retry, pin]
        if pinned:
            return [pin]
        evict = Nautilus.MenuItem(
            name="ImmichOnDemand::evict",
            label="Evict Local Copy",
        )
        evict.connect("activate", self._activate_evict, profile, uri, file_ref)
        return [pin, evict]

    def _cached_state(
        self, profile: Profile, uri: str
    ) -> dict[str, bool] | None:
        key = (profile.id, uri)
        cached = self._cache.get(key)
        if cached is None:
            return None
        expires, state = cached
        if expires <= time.monotonic():
            del self._cache[key]
            return None
        self._cache.move_to_end(key)
        return state

    def update_file_info(self, file):
        profile = self._profile(file.get_location())
        if profile is None:
            return Nautilus.OperationResult.COMPLETE
        uri = file.get_uri()
        if not isinstance(uri, str):
            return Nautilus.OperationResult.COMPLETE
        state = self._cached_state(profile, uri)
        if state is not None:
            self._apply_state(file, state)
            if state["busy"]:
                self._schedule_refresh(profile, uri, file.weak_ref())
        elif _describe_request_size([uri]) < _MAX_BATCH_BYTES:
            # nautilus-python 4.2 does not set the async operation handle.
            # Finish this call and invalidate live files after the query returns.
            key = (profile, uri)
            if self._inflight.get(key) is not None:
                self._inflight[key] = file.weak_ref()
            else:
                self._pending[key] = file.weak_ref()
                if self._idle_source is None and not self._inflight:
                    self._idle_source = GLib.idle_add(self._start_batch)
        return Nautilus.OperationResult.COMPLETE

    def _start_batch(self) -> bool:
        self._idle_source = None
        profile: Profile | None = None
        abandoned: list[tuple[Profile, str]] = []
        uris: list[str] = []
        for (pending_profile, uri), file_ref in self._pending.items():
            if file_ref() is None:
                abandoned.append((pending_profile, uri))
                continue
            if profile is None:
                profile = pending_profile
            if pending_profile != profile:
                continue
            candidate = [*uris, uri]
            if (
                len(candidate) > _MAX_BATCH_URIS
                or _describe_request_size(candidate) >= _MAX_BATCH_BYTES
            ):
                break
            uris = candidate
        for key in abandoned:
            del self._pending[key]
        if profile is None:
            return False
        for uri in uris:
            key = (profile, uri)
            self._inflight[key] = self._pending.pop(key)
        try:
            process = Gio.Subprocess.new(
                [_DESKTOP_CLIENT, "--profile", profile.id, "--describe", *uris],
                Gio.SubprocessFlags.STDOUT_PIPE,
            )
            process.communicate_utf8_async(
                None, None, self._description_finished, (profile, uris)
            )
        except Exception:
            return self._finish_batch(profile, uris, None)
        return False

    def _description_finished(self, process, result, batch) -> None:
        profile, uris = batch
        response = None
        try:
            success, output, _stderr = process.communicate_utf8_finish(result)
            if success and process.get_successful():
                response = json.loads(output)
        except Exception:
            pass
        self._finish_batch(profile, uris, response)

    @staticmethod
    def _states(response: object, uris: list[str]) -> dict[str, dict[str, bool]]:
        if not isinstance(response, dict) or set(response) != {"items"}:
            return {}
        items = response["items"]
        if not isinstance(items, list):
            return {}
        expected = {"uri", *(name for name, _emblem in _EMBLEMS)}
        allowed = set(uris)
        result: dict[str, dict[str, bool]] = {}
        for item in items:
            if (
                not isinstance(item, dict)
                or set(item) != expected
                or not isinstance(item["uri"], str)
                or item["uri"] not in allowed
                or item["uri"] in result
                or any(type(item[name]) is not bool for name, _emblem in _EMBLEMS)
            ):
                return {}
            result[item["uri"]] = {
                name: item[name] for name, _emblem in _EMBLEMS
            }
        return result

    @staticmethod
    def _apply_state(file, state: dict[str, bool]) -> None:
        for name, emblem in _EMBLEMS:
            if state[name]:
                file.add_emblem(emblem)

    def _finish_batch(
        self, profile: Profile, uris: list[str], response: object
    ) -> bool:
        states = self._states(response, uris)
        expires = time.monotonic() + _CACHE_SECONDS
        inflight = self._inflight
        self._inflight = {}
        for uri, state in states.items():
            file_ref = inflight[profile, uri]
            if file_ref is None:
                continue
            file = file_ref()
            if file is None:
                continue
            key = (profile.id, uri)
            self._cache[key] = (expires, state)
            self._cache.move_to_end(key)
            file.invalidate_extension_info()
        while len(self._cache) > _MAX_CACHE_ITEMS:
            self._cache.popitem(last=False)
        if self._pending and self._idle_source is None:
            self._idle_source = GLib.idle_add(self._start_batch)
        return False
