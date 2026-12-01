from __future__ import annotations

import json
import tempfile
import threading
import unittest
import urllib.request
from http.server import ThreadingHTTPServer
from pathlib import Path
from unittest.mock import patch

from tools.studio_sync import preferences
from tools.studio_sync.models import AccessOption
from tools.studio_sync.web import AppState, Handler


class PreferencesTest(unittest.TestCase):
    def setUp(self) -> None:
        self.folder = tempfile.TemporaryDirectory()
        self.addCleanup(self.folder.cleanup)
        self.file = Path(self.folder.name) / "nested" / "preferences.json"

    def test_missing_or_corrupt_file_is_empty(self) -> None:
        self.assertEqual(preferences.load(self.file), {})
        self.file.parent.mkdir()
        self.file.write_text("{", encoding="utf-8")
        self.assertEqual(preferences.load(self.file), {})

    def test_save_merges_and_keeps_only_known_keys(self) -> None:
        preferences.save({"folder": " /repo ", "kinds": ["job", "report", "job", "xx"], "lixo": 1}, self.file)
        merged = preferences.save({"entity": "7", "system": "Contratos"}, self.file)
        self.assertEqual(
            merged,
            {"folder": "/repo", "kinds": ["job", "report"], "entity": "7", "system": "Contratos"},
        )
        self.assertEqual(preferences.load(self.file), merged)

    def test_wrong_types_are_ignored(self) -> None:
        preferences.save({"folder": "/a"}, self.file)
        self.assertEqual(preferences.save({"folder": 3, "kinds": "job", "entity": None}, self.file), {"folder": "/a"})
        self.assertEqual(preferences.save([1], self.file), {"folder": "/a"})

    def test_state_prefers_saved_entity_only_when_it_still_exists(self) -> None:
        state = AppState()
        state.preferred_entity_id = "1"
        state.accesses = [AccessOption("A", "1", "10", "5", "Sis"), AccessOption("B", "2", "20", "5", "Sis")]
        state.preferences = {"entity": "2", "system": "Sis"}
        public = state.public()
        self.assertEqual((public["preferredEntity"], public["preferredSystem"]), ("2", "Sis"))
        state.preferences = {"entity": "99"}
        self.assertEqual(state.public()["preferredEntity"], "1")

    def test_routes_persist_to_file(self) -> None:
        server = ThreadingHTTPServer(("127.0.0.1", 0), Handler)
        threading.Thread(target=server.serve_forever, daemon=True).start()
        self.addCleanup(server.server_close)
        self.addCleanup(server.shutdown)
        base = f"http://127.0.0.1:{server.server_port}/api/preferences"
        with patch("tools.studio_sync.web.STATE", AppState()), patch.object(
            preferences, "preferences_file", return_value=self.file
        ):
            request = urllib.request.Request(
                base, json.dumps({"folder": "/x", "kinds": ["job"]}).encode(), {"Content-Type": "application/json"}
            )
            self.assertEqual(json.loads(urllib.request.urlopen(request).read())["folder"], "/x")
            self.assertEqual(json.loads(urllib.request.urlopen(base).read())["kinds"], ["job"])
        self.assertEqual(json.loads(self.file.read_text(encoding="utf-8"))["folder"], "/x")


if __name__ == "__main__":
    unittest.main()
