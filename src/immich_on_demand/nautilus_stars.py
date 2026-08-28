from __future__ import annotations

from dataclasses import dataclass
import os
from pathlib import Path
import stat
import subprocess
import time
from urllib.parse import unquote, urlsplit

import gi

gi.require_version("Gio", "2.0")
from gi.repository import Gio


_QUERY = """
SELECT ?file {
    ?file a nautilus:File ;
          nautilus:starred true .
    FILTER (STRSTARTS(STR(?file), ~prefix))
}
ORDER BY ?file
LIMIT 100001
"""
_MAX_STARS = 100_000
_QUERY_INTERVAL_SECONDS = 30.0


class NautilusStarsError(RuntimeError):
    pass


@dataclass(frozen=True, slots=True)
class StarChange:
    path: Path
    starred: bool


class NautilusStars:
    def __init__(
        self,
        mount_path: Path,
        *,
        data_home: Path | None = None,
        command: Path = Path("/usr/bin/tinysparql"),
    ) -> None:
        self._mount = mount_path
        self._store = (
            data_home
            if data_home is not None
            else Path(os.environ.get("XDG_DATA_HOME", Path.home() / ".local/share"))
        ) / "nautilus" / "tags"
        self._command = command
        self._uris: dict[Path, set[str]] | None = None
        self._signature: tuple[tuple[str, int, int], ...] | None = None
        self._queried_at = 0.0

    @property
    def initialized(self) -> bool:
        return self._uris is not None

    def observe(self, *, force: bool = False) -> tuple[StarChange, ...]:
        if not self._store.exists():
            self._uris = None
            self._signature = None
            return ()
        signature = self._store_signature()
        now = time.monotonic()
        if (
            not force
            and self._uris is not None
            and signature == self._signature
            and now - self._queried_at < _QUERY_INTERVAL_SECONDS
        ):
            return ()
        observed = self._snapshot()
        previous = set(self._uris) if self._uris is not None else set(observed)
        current = set(observed)
        self._uris = observed
        self._signature = signature
        self._queried_at = now
        return tuple(
            [StarChange(path, True) for path in sorted(current - previous)]
            + [StarChange(path, False) for path in sorted(previous - current)]
        )

    def replace(self, expected: set[Path]) -> bool:
        if not self._store.exists():
            self._uris = None
            self._signature = None
            return False
        expected = {self._mounted_path(path) for path in expected}
        observed = self._snapshot()
        deletes = {
            uri
            for path, uris in observed.items()
            if path not in expected
            for uri in uris
        }
        inserts = {
            self._file_uri(path)
            for path in expected
            if path not in observed
        }
        if deletes or inserts:
            self._update(deletes, inserts)
            observed = self._snapshot()
        if set(observed) != expected:
            raise NautilusStarsError("Nautilus stars did not match the catalog")
        self._uris = observed
        self._signature = self._store_signature()
        self._queried_at = time.monotonic()
        return True

    def _mounted_path(self, path: Path) -> Path:
        if not isinstance(path, Path) or not path.is_absolute():
            raise ValueError("Nautilus star path must be an absolute mounted path")
        try:
            relative = path.relative_to(self._mount)
        except ValueError:
            raise ValueError("Nautilus star path is outside the mount") from None
        if not relative.parts or any(part in {"", ".", ".."} for part in relative.parts):
            raise ValueError("Nautilus star path must identify a mounted file")
        return path

    def _store_signature(self) -> tuple[tuple[str, int, int], ...]:
        try:
            info = os.lstat(self._store)
        except OSError as error:
            raise NautilusStarsError("could not inspect Nautilus star storage") from error
        if not stat.S_ISDIR(info.st_mode) or info.st_uid != os.getuid():
            raise NautilusStarsError("Nautilus star storage is unsafe")
        values: list[tuple[str, int, int]] = []
        try:
            for root, directories, files in os.walk(self._store, followlinks=False):
                for name in [*directories, *files]:
                    path = Path(root, name)
                    child = path.stat(follow_symlinks=False)
                    values.append(
                        (
                            str(path.relative_to(self._store)),
                            child.st_mtime_ns,
                            child.st_size,
                        )
                    )
        except OSError as error:
            raise NautilusStarsError("could not inspect Nautilus star storage") from error
        return tuple(sorted(values))

    def _snapshot(self) -> dict[Path, set[str]]:
        prefix = self._file_uri(self._mount).rstrip("/") + "/"
        try:
            result = subprocess.run(
                [
                    self._command,
                    "query",
                    "--database",
                    self._store,
                    "--arg",
                    f"prefix:s:{prefix}",
                    _QUERY,
                ],
                check=True,
                capture_output=True,
                text=True,
                timeout=15,
                env={**os.environ, "LC_ALL": "C"},
            )
        except (OSError, subprocess.SubprocessError) as error:
            raise NautilusStarsError("could not read Nautilus stars") from error
        observed: dict[Path, set[str]] = {}
        for line in result.stdout.splitlines():
            uri = line.strip()
            if not uri.startswith("file:"):
                continue
            path = self._path_from_uri(uri)
            if path is None:
                raise NautilusStarsError("Nautilus returned an invalid star URI")
            try:
                path = self._mounted_path(path)
            except ValueError:
                raise NautilusStarsError("Nautilus returned a star outside the mount") from None
            observed.setdefault(path, set()).add(self._safe_uri(uri))
            if len(observed) > _MAX_STARS:
                raise NautilusStarsError("Nautilus star inventory is too large")
        return observed

    def _update(self, deletes: set[str], inserts: set[str]) -> None:
        delete_values = " ".join(
            f"<{self._safe_uri(uri)}> a nautilus:File ; nautilus:starred true ."
            for uri in sorted(deletes)
        )
        insert_values = " ".join(
            f"<{self._safe_uri(uri)}> a nautilus:File ; nautilus:starred true ."
            for uri in sorted(inserts)
        )
        request = "; ".join(
            clause
            for clause, values in (
                (f"DELETE DATA {{ {delete_values} }}", deletes),
                (f"INSERT DATA {{ {insert_values} }}", inserts),
            )
            if values
        )
        try:
            subprocess.run(
                [
                    self._command,
                    "query",
                    "--database",
                    self._store,
                    "--update",
                    request,
                ],
                check=True,
                capture_output=True,
                text=True,
                timeout=15,
                env={**os.environ, "LC_ALL": "C"},
            )
        except (OSError, subprocess.SubprocessError) as error:
            raise NautilusStarsError("could not update Nautilus stars") from error

    @staticmethod
    def _safe_uri(uri: str) -> str:
        if (
            not isinstance(uri, str)
            or not uri.startswith("file:")
            or any(character in uri for character in '<>{}"\\\n\r')
        ):
            raise NautilusStarsError("Nautilus star URI is unsafe")
        return uri

    @classmethod
    def _file_uri(cls, path: Path) -> str:
        return cls._safe_uri(Gio.File.new_for_path(str(path)).get_uri())

    @staticmethod
    def _path_from_uri(uri: str) -> Path | None:
        parts = urlsplit(uri)
        if parts.scheme != "file" or parts.netloc or parts.query or parts.fragment:
            return None
        try:
            return Path(unquote(parts.path, errors="strict"))
        except UnicodeDecodeError:
            return None
