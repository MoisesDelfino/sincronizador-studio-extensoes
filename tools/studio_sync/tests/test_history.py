from __future__ import annotations

import tempfile
import unittest
from pathlib import Path

from tools.studio_sync import history


class HistoryTests(unittest.TestCase):
    def test_add_and_load_most_recent_first(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            file = Path(tmp) / "h.json"
            self.assertEqual([], history.load(file))
            history.add([{"system": "A", "mergeRequest": "u1"}, {"system": "B", "mergeRequest": ""}], file)
            history.add([{"system": "C", "mergeRequest": "u2"}], file)
            self.assertEqual(["C", "A"], [item["system"] for item in history.load(file)])
            self.assertIn("date", history.load(file)[0])

    def test_is_capped_and_tolerates_invalid_file(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            file = Path(tmp) / "h.json"
            file.write_text("não é json", encoding="utf-8")
            self.assertEqual([], history.load(file))
            history.add([{"system": str(i), "mergeRequest": "u"} for i in range(history.MAX_ENTRIES + 5)], file)
            self.assertEqual(history.MAX_ENTRIES, len(history.load(file)))


if __name__ == "__main__":
    unittest.main()
