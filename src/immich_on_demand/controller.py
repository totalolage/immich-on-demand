from __future__ import annotations

from dataclasses import dataclass
from enum import StrEnum
from pathlib import Path
import os
import stat
import subprocess
import time

import trio

from .desktop import run_action
from .profiles import (
    Profile,
    ProfileError,
    ProfileLifecycle,
    manage_profile,
    purge_profile,
    read_profile_lifecycle,
    select_profile,
    write_profile_lifecycle,
)
from .settings import (
    Settings,
    load,
    profile_api_key_purposes,
    save,
    store_api_key,
)


class ProfileState(StrEnum):
    DISABLED = "Disabled"
    ENABLING = "Enabling"
    MOUNTED = "Mounted"
    OFFLINE = "Offline"
    FINISHING = "Finishing uploads"
    NEEDS_ATTENTION = "Needs attention"
    DISABLING = "Disabling"
    FAILED = "Failed"


@dataclass(frozen=True, slots=True)
class ProfileView:
    profile: Profile
    path: Path
    server_origin: str
    state: ProfileState
    pending_uploads: int = 0
    upload_attention: int = 0
    retryable: bool = True


_STATUS_GRACE_SECONDS = 600.0
_status_missing_since: dict[Profile, float] = {}


def _units(profile: Profile) -> tuple[str, ...]:
    units = (f"immich-on-demand@{profile.id}.service",)
    return units + (("immich-on-demand.service",) if profile.id == "default" else ())


def _systemctl(*arguments: str) -> subprocess.CompletedProcess[str]:
    return subprocess.run(
        ["systemctl", "--user", *arguments],
        check=False,
        capture_output=True,
        text=True,
    )


def _unit_states(profile: Profile) -> tuple[tuple[str, str], ...]:
    states: list[tuple[str, str]] = []
    for unit in _units(profile):
        completed = _systemctl(
            "show",
            unit,
            "--property=ActiveState",
            "--property=SubState",
            "--property=UnitFileState",
        )
        if completed.returncode != 0:
            states.append(("unknown", "unknown"))
            continue
        values = dict(
            line.split("=", 1)
            for line in completed.stdout.splitlines()
            if "=" in line
        )
        active = values.get("ActiveState", "failed")
        if active == "activating" and values.get("SubState") == "auto-restart":
            active = "failed"
        states.append((active, values.get("UnitFileState", "disabled")))
    return tuple(states)


def _active_state(states: tuple[tuple[str, str], ...]) -> str:
    for value in ("active", "activating", "deactivating", "failed"):
        if any(active == value for active, _enabled in states):
            return value
    return "inactive"


def _status(profile: Profile) -> dict[str, object] | None:
    try:
        result = trio.run(run_action, profile, "status")
    except Exception:
        return None
    required = {
        "lifecycle": str,
        "mounted": bool,
        "online": bool,
        "pending_uploads": int,
        "upload_quarantined": int,
        "upload_attention": int,
    }
    if not isinstance(result, dict) or any(
        key not in result or type(result[key]) is not kind
        for key, kind in required.items()
    ):
        return None
    if any(result[key] < 0 for key in ("pending_uploads", "upload_quarantined", "upload_attention")):
        return None
    return result


def inspect_profile(profile: Profile) -> ProfileView:
    settings = load(profile.config / "config.json")
    lifecycle = read_profile_lifecycle(profile)
    units = _unit_states(profile)
    active = _active_state(units)
    state = ProfileState.FAILED
    status: dict[str, object] | None = None
    if lifecycle is ProfileLifecycle.DISABLED:
        _status_missing_since.pop(profile, None)
        state = (
            ProfileState.DISABLED
            if active in {"inactive", "failed"}
            and all(unit_file == "disabled" for _active, unit_file in units)
            else ProfileState.FAILED
        )
    elif active == "activating":
        _status_missing_since.pop(profile, None)
        state = (
            ProfileState.ENABLING
            if lifecycle is ProfileLifecycle.ENABLED
            else ProfileState.FINISHING
        )
    elif active == "deactivating":
        _status_missing_since.pop(profile, None)
        state = ProfileState.DISABLING
    elif active == "active":
        status = _status(profile)
        if status is None:
            started = _status_missing_since.setdefault(profile, time.monotonic())
            if time.monotonic() - started < _STATUS_GRACE_SECONDS:
                state = (
                    ProfileState.ENABLING
                    if lifecycle is ProfileLifecycle.ENABLED
                    else ProfileState.DISABLING
                )
        elif status["lifecycle"] != lifecycle.value:
            _status_missing_since.pop(profile, None)
            state = ProfileState.FAILED
        elif lifecycle is ProfileLifecycle.DRAINING:
            _status_missing_since.pop(profile, None)
            if status["mounted"]:
                state = ProfileState.DISABLING
            elif status["upload_attention"] or status["upload_quarantined"]:
                state = ProfileState.NEEDS_ATTENTION
            elif not status["online"]:
                state = ProfileState.OFFLINE
            else:
                state = ProfileState.FINISHING
        elif not status["mounted"]:
            _status_missing_since.pop(profile, None)
            state = ProfileState.ENABLING
        elif not status["online"]:
            _status_missing_since.pop(profile, None)
            state = ProfileState.OFFLINE
        else:
            _status_missing_since.pop(profile, None)
            state = ProfileState.MOUNTED
    else:
        _status_missing_since.pop(profile, None)
    return ProfileView(
        profile,
        settings.mount_path,
        settings.server_origin,
        state,
        int(status["pending_uploads"]) if status is not None else 0,
        int(status["upload_attention"]) if status is not None else 0,
        lifecycle is not ProfileLifecycle.DISABLED,
    )


def create_profile(
    profile_id: str,
    settings: Settings,
    read_key: str,
    mutation_key: str,
    *,
    enabled: bool,
) -> Profile:
    if not read_key:
        raise ValueError("a read-only API key is required")
    try:
        metadata = settings.mount_path.stat(follow_symlinks=False)
        if (
            stat.S_ISLNK(metadata.st_mode)
            or not stat.S_ISDIR(metadata.st_mode)
            or metadata.st_uid != os.getuid()
        ):
            raise ValueError("Library folder is unsafe")
        with os.scandir(settings.mount_path) as entries:
            if next(entries, None) is not None:
                raise ValueError("Library folder must be empty")
    except OSError as error:
        raise ValueError("Library folder is unavailable") from error
    profile = select_profile(profile_id)
    with manage_profile(profile, settings.mount_path):
        if os.path.lexists(profile.config / "config.json"):
            raise ProfileError(f"Profile {profile.id} already exists")
        save(settings, profile.config / "config.json")
        write_profile_lifecycle(profile, ProfileLifecycle.DISABLED)
        store_api_key(settings, "read-only", read_key, profile_id=profile.id)
        if mutation_key:
            store_api_key(settings, "mutation", mutation_key, profile_id=profile.id)
    if enabled:
        enable_profile(profile)
    return profile


def update_profile(
    profile: Profile,
    settings: Settings,
    read_key: str,
    mutation_key: str,
) -> None:
    lifecycle = read_profile_lifecycle(profile)
    if lifecycle is ProfileLifecycle.DRAINING:
        raise ProfileError("Profile is finishing uploads")
    restart = lifecycle is ProfileLifecycle.ENABLED
    if restart:
        completed = _systemctl("stop", *_units(profile))
        if completed.returncode != 0:
            _systemctl("start", _units(profile)[0])
            raise RuntimeError("could not stop Profile service")
    try:
        with manage_profile(profile, settings.mount_path):
            previous = load(profile.config / "config.json")
            if previous.server_origin != settings.server_origin:
                purposes = profile_api_key_purposes(
                    previous, profile_id=profile.id
                )
                if not read_key:
                    raise ValueError(
                        "a read-only API key is required when changing servers"
                    )
                if "mutation" in purposes and not mutation_key:
                    raise ValueError(
                        "a mutation API key is required when changing servers"
                    )
            save(settings, profile.config / "config.json")
            if read_key:
                store_api_key(
                    settings, "read-only", read_key, profile_id=profile.id
                )
            if mutation_key:
                store_api_key(
                    settings, "mutation", mutation_key, profile_id=profile.id
                )
    finally:
        if restart and _systemctl("start", _units(profile)[0]).returncode != 0:
            raise RuntimeError("could not restart Profile service")


def enable_profile(profile: Profile) -> None:
    write_profile_lifecycle(profile, ProfileLifecycle.ENABLED)
    completed = _systemctl("enable", "--now", _units(profile)[0])
    if completed.returncode != 0:
        raise RuntimeError("could not enable Profile service")


def retry_profile(profile: Profile) -> None:
    if read_profile_lifecycle(profile) is ProfileLifecycle.DISABLED:
        raise ProfileError("Disabled Profile cannot be retried")
    _status_missing_since.pop(profile, None)
    reconcile_profile(profile)
    completed = _systemctl("restart", _units(profile)[0])
    if completed.returncode != 0:
        raise RuntimeError("could not restart Profile service")


def reconcile_profile(profile: Profile) -> None:
    lifecycle = read_profile_lifecycle(profile)
    states = _unit_states(profile)
    if any("unknown" in state for state in states):
        raise RuntimeError("could not inspect Profile service state")
    active = _active_state(states)
    enabled = any(unit_file != "disabled" for _active, unit_file in states)
    if lifecycle is ProfileLifecycle.ENABLED:
        if not enabled or active not in {"active", "activating"}:
            completed = _systemctl("enable", "--now", _units(profile)[0])
            if completed.returncode != 0:
                raise RuntimeError("could not reconcile enabled Profile")
        return
    if lifecycle is ProfileLifecycle.DRAINING:
        if enabled and _systemctl("disable", *_units(profile)).returncode != 0:
            raise RuntimeError("could not keep draining Profile disabled")
        if active not in {"active", "activating"}:
            completed = _systemctl("start", _units(profile)[0])
            if completed.returncode != 0:
                raise RuntimeError("could not resume Upload drain")
        return
    if enabled or active not in {"inactive", "failed"}:
        completed = _systemctl("disable", "--now", *_units(profile))
        if completed.returncode != 0:
            raise RuntimeError("could not reconcile disabled Profile")


def disable_profile(profile: Profile) -> None:
    try:
        result = trio.run(run_action, profile, "disable")
    except Exception:
        if read_profile_lifecycle(profile) not in {
            ProfileLifecycle.DRAINING,
            ProfileLifecycle.DISABLED,
        }:
            raise
        result = {"lifecycle": "draining"}
    if result != {"lifecycle": "draining"}:
        raise RuntimeError("Profile service did not begin draining")
    completed = _systemctl("disable", *_units(profile))
    if completed.returncode != 0:
        raise RuntimeError("could not disable Profile service")


def remove_profile(profile: Profile) -> None:
    if read_profile_lifecycle(profile) is not ProfileLifecycle.DISABLED:
        raise ProfileError("Profile must be Disabled before removal")
    states = _unit_states(profile)
    if any(
        active not in {"inactive", "failed"} or enabled != "disabled"
        for active, enabled in states
    ):
        raise ProfileError("Profile service must be disabled and stopped")
    for unit, (active, _enabled) in zip(_units(profile), states, strict=True):
        if active != "failed":
            continue
        if _systemctl("is-failed", "--quiet", unit).returncode != 0:
            continue
        if _systemctl("reset-failed", unit).returncode != 0:
            raise RuntimeError("could not clear Profile service state")
    def recheck() -> None:
        if any(
            active not in {"inactive", "failed"} or enabled != "disabled"
            for active, enabled in _unit_states(profile)
        ):
            raise ProfileError("Profile service must remain disabled and stopped")

    purge_profile(profile, before_commit=recheck)
