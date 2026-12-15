from __future__ import annotations

import base64
import csv
import tempfile
import unittest
from pathlib import Path

from tests import _bootstrap  # noqa: F401

from nonebot_plugin_harness_acp.core.sticker_library import StickerLibrary
from nonebot_plugin_harness_acp.mcp.tools.sticker_library import (
    search_sticker_library_impl,
)


PNG = base64.b64decode(
    "iVBORw0KGgoAAAANSUhEUgAAAAEAAAABCAQAAAC1HAwCAAAAC0lEQVR42mNk"
    "+A8AAQUBAScY42YAAAAASUVORK5CYII="
)


class StickerToolTests(unittest.TestCase):
    def setUp(self) -> None:
        self._tmp = tempfile.TemporaryDirectory()
        self.root = Path(self._tmp.name)
        (self.root / "speechless.png").write_bytes(PNG)
        with (self.root / "index.csv").open("w", encoding="utf-8", newline="") as f:
            writer = csv.writer(f)
            writer.writerow(["id", "kind", "file", "note"])
            writer.writerow(["speechless", "无语", "speechless.png", "被离谱消息整无语"])
        self.library = StickerLibrary(self.root)

    def tearDown(self) -> None:
        self._tmp.cleanup()

    def test_search_returns_bounded_csv_without_host_paths(self) -> None:
        result = search_sticker_library_impl("无语", 20, library=self.library)
        self.assertTrue(result.ok)
        self.assertEqual(result.total, 1)
        self.assertIn("speechless,无语,speechless.png", result.csv)
        self.assertNotIn(str(self.root), result.csv)


if __name__ == "__main__":
    unittest.main()
