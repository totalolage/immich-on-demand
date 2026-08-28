from __future__ import annotations

import os
from pathlib import Path
import re
import subprocess
import tempfile
import unittest
from unittest.mock import patch
from urllib.parse import quote

from immich_on_demand.nautilus_stars import NautilusStars, StarChange


class NautilusStarsTest(unittest.TestCase):
    def test_observes_one_uri_toggle_and_reconciles_every_alias(self) -> None:
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            mount = root / "Immich"
            store = root / "data" / "nautilus" / "tags"
            album = mount / "Albums" / "Karlštejn" / "photo.jpg"
            all_view = mount / "All" / "photo.jpg"
            for path in (album, all_view):
                path.parent.mkdir(parents=True, exist_ok=True)
                path.touch()
            store.mkdir(parents=True)

            def uri(path: Path) -> str:
                return "file://" + quote(str(path), safe="/@:")

            database = {uri(album)}
            updates: list[list[str]] = []

            def run(arguments, **kwargs):
                self.assertNotIn("shell", kwargs)
                self.assertTrue(kwargs["check"])
                self.assertTrue(kwargs["capture_output"])
                if "--update" not in arguments:
                    output = "Results:\n" + "".join(
                        f"  {value}\n" for value in sorted(database)
                    )
                    return subprocess.CompletedProcess(arguments, 0, output, "")

                request = arguments[-1]
                updates.append(arguments)
                for operation, update in (
                    ("DELETE DATA", database.discard),
                    ("INSERT DATA", database.add),
                ):
                    match = re.search(rf"{operation} \{{(.*?)\}}", request)
                    if match is not None:
                        for value in re.findall(r"<([^>]+)>", match.group(1)):
                            update(value)
                return subprocess.CompletedProcess(arguments, 0, "Done\n", "")

            stars = NautilusStars(
                mount,
                data_home=root / "data",
                command=Path("/usr/bin/tinysparql"),
            )
            with patch(
                "immich_on_demand.nautilus_stars.subprocess.run", side_effect=run
            ):
                self.assertTrue(stars.replace({album, all_view}))
                self.assertEqual(database, {uri(album), uri(all_view)})
                self.assertEqual(len(updates), 1)
                self.assertNotIn("DELETE DATA", updates[0][-1])
                self.assertIn("INSERT DATA", updates[0][-1])
                self.assertEqual(updates[0][:4], [
                    Path("/usr/bin/tinysparql"),
                    "query",
                    "--database",
                    store,
                ])
                database.remove(uri(album))
                os.utime(store, None)
                self.assertEqual(stars.observe(force=True), (StarChange(album, False),))

                self.assertTrue(stars.replace(set()))
                self.assertEqual(database, set())
                self.assertIn("DELETE DATA", updates[1][-1])
                self.assertNotIn("INSERT DATA", updates[1][-1])

    def test_absent_private_store_is_inert(self) -> None:
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            stars = NautilusStars(root / "Immich", data_home=root / "data")
            with patch("immich_on_demand.nautilus_stars.subprocess.run") as run:
                self.assertFalse(stars.replace(set()))
                self.assertEqual(stars.observe(), ())
            run.assert_not_called()


if __name__ == "__main__":
    unittest.main()
