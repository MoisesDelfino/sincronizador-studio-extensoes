from __future__ import annotations

import json
import tempfile
import threading
import unittest
import urllib.error
import urllib.request
from http.server import ThreadingHTTPServer
from pathlib import Path
from unittest.mock import Mock, patch

from tools.studio_sync.models import ArtifactKind, ChangeKind, RemoteArtifact, SyncChange
from tools.studio_sync.sync import PushResult
from tools.studio_sync.web import AppState, Handler


class WebPushTest(unittest.TestCase):
    def setUp(self) -> None:
        self.temporary = tempfile.TemporaryDirectory()
        self.addCleanup(self.temporary.cleanup)
        self.root = Path(self.temporary.name)
        self.state = AppState()
        self.state.api = Mock()
        self.state.root = self.root
        self.changes = []
        for number in (1, 2, 3):
            path = self.root / "Scripts" / f"{number}_S{number}"
            path.mkdir(parents=True)
            (path / "codigo.groovy").write_text(f"local {number}", encoding="utf-8")
            artifact = RemoteArtifact(ArtifactKind.JOB, f"S{number}", str(number), "5", "studio")
            self.changes.append(SyncChange(ChangeKind.PUSH, artifact, path, local_source=f"local {number}"))
        self.changes.append(SyncChange(ChangeKind.UPDATE, self.changes[0].artifact, self.changes[0].path))
        self.state.changes = list(self.changes)
        self.state.summaries = [(ArtifactKind.JOB, {}) for _ in self.changes]
        server = ThreadingHTTPServer(("127.0.0.1", 0), Handler)
        threading.Thread(target=server.serve_forever, daemon=True).start()
        self.addCleanup(server.server_close)
        self.addCleanup(server.shutdown)
        self.base = f"http://127.0.0.1:{server.server_port}"

    def post(self, body: dict) -> tuple[int, dict]:
        request = urllib.request.Request(
            self.base + "/api/push", json.dumps(body).encode(), {"Content-Type": "application/json"}
        )
        try:
            response = urllib.request.urlopen(request)
            return response.status, json.loads(response.read())
        except urllib.error.HTTPError as error:
            return error.code, json.loads(error.read())

    def run_push(self, body: dict, outcomes: dict[str, PushResult.__class__ | tuple]) -> tuple[int, dict, Mock]:
        captured = Mock()

        class FakeSynchronizer:
            def __init__(self, api, root) -> None:
                pass

            def push(self, changes, overwrite, cancelled):
                captured.changes, captured.overwrite = changes, set(overwrite)
                return [PushResult(c, *outcomes[c.artifact.script_id]) for c in changes]

        with patch("tools.studio_sync.web.STATE", self.state), patch("tools.studio_sync.web.Synchronizer", FakeSynchronizer):
            status, data = self.post(body)
        return status, data, captured

    def test_publishes_only_push_items_and_updates_state(self) -> None:
        status, data, captured = self.run_push(
            {"changes": [0, 1, 3, 99], "overwrite": [1]},
            {"1": (PushResult.PUBLISHED, "ok", "6"), "2": (PushResult.BLOCKED, "mudou", "")},
        )
        self.assertEqual(status, 200)
        self.assertEqual([c.artifact.script_id for c in captured.changes], ["1", "2"])  # o item 3 (UPDATE) fica de fora
        self.assertEqual(captured.overwrite, {"2"})
        self.assertEqual((data["published"], data["blocked"], data["errors"]), (1, 1, 0))
        published = self.state.changes[0]
        self.assertEqual(published.status, ChangeKind.UNCHANGED)
        self.assertEqual((published.artifact.revision_id, published.artifact.source_code), ("6", "local 1"))
        self.assertEqual(self.state.changes[1].status, ChangeKind.PUSH)  # bloqueado segue pronto para reenviar

    def test_published_without_known_revision_goes_back_to_pending(self) -> None:
        self.run_push({"changes": [0]}, {"1": (PushResult.PUBLISHED, "ok", "")})
        self.assertIsNone(self.state.changes[0])

    def test_requires_a_push_selection(self) -> None:
        status, data, _ = self.run_push({"changes": [3]}, {})
        self.assertEqual(status, 400)
        self.assertIn("alterado localmente", data["error"])
        status, _, _ = self.run_push({"changes": "x"}, {})
        self.assertEqual(status, 400)

    def test_changes_list_marks_push_items_as_actionable(self) -> None:
        with patch("tools.studio_sync.web.STATE", self.state):
            rows = json.loads(urllib.request.urlopen(self.base + "/api/changes").read())
        self.assertEqual([row["actionable"] for row in rows], [True, True, True, True])
        self.assertEqual(rows[0]["status"], "ENVIAR")


if __name__ == "__main__":
    unittest.main()
