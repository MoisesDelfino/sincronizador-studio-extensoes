from __future__ import annotations

import json
import tempfile
import unittest
from pathlib import Path

from tools.studio_sync import revisions
from tools.studio_sync.api import SessionExpiredError, StudioApiError
from tools.studio_sync.backup import BackupStore
from tools.studio_sync.models import ArtifactKind, ChangeKind, RemoteArtifact
from tools.studio_sync.sync import Synchronizer


class FakeApi:
    """Studio com a revisão atual e o histórico de códigos por revisão."""

    def __init__(self, current: RemoteArtifact, history: dict[str, str | Exception | None]) -> None:
        self.current = current
        self.history = history
        self.revision_calls: list[str] = []

    def fetch_artifact(self, kind: ArtifactKind, summary: dict) -> RemoteArtifact:
        return self.current

    def fetch_revision_source(self, kind: ArtifactKind, script_id: str, revision_id: str) -> str | None:
        self.revision_calls.append(revision_id)
        value = self.history.get(revision_id)
        if isinstance(value, Exception):
            raise value
        return value


class ThreeWayTest(unittest.TestCase):
    def setUp(self) -> None:
        self.temporary = tempfile.TemporaryDirectory()
        self.addCleanup(self.temporary.cleanup)
        self.root = Path(self.temporary.name) / "repo"
        self.root.mkdir()
        self.file = self.root / "Script.groovy"

    def analyze(self, remote_code: str, remote_revision: str, local: str, base: str | None, history=None, kind=ArtifactKind.JOB):
        if kind is ArtifactKind.REPORT:
            self.file = self.root / "Relatorios" / "Script.jrxml"
            self.file.parent.mkdir()
        self.file.write_text(local, encoding="utf-8")
        if base is not None:
            index = revisions.index_path(self.root)
            index.parent.mkdir(exist_ok=True)
            index.write_bytes(revisions.render({revisions.key(kind, "1"): base}))
        api = FakeApi(RemoteArtifact(kind, "Script", "1", remote_revision, remote_code), history or {})
        sync = Synchronizer(api, self.root, BackupStore(Path(self.temporary.name) / "b"))  # type: ignore[arg-type]
        change = sync.analyze_summaries([(kind, {"titulo": "Script"})])[0]
        return change, api, sync

    def test_equal_is_unchanged(self) -> None:
        change, api, _ = self.analyze("a", "2", "a", "1")
        self.assertEqual(change.status, ChangeKind.UNCHANGED)
        self.assertEqual(api.revision_calls, [])

    def test_without_base_keeps_previous_behavior(self) -> None:
        change, _, _ = self.analyze("novo", "2", "editado", None)
        self.assertEqual(change.status, ChangeKind.UPDATE)

    def test_local_edit_on_current_revision_is_kept_without_extra_request(self) -> None:
        change, api, _ = self.analyze("studio", "2", "editado", "2")
        self.assertEqual(change.status, ChangeKind.UNCHANGED)
        self.assertIn("não será sobrescrito", change.message)
        self.assertEqual(api.revision_calls, [])

    def test_studio_changed_only_is_update(self) -> None:
        change, api, _ = self.analyze("novo no studio", "3", "base", "2", {"2": "base"})
        self.assertEqual(change.status, ChangeKind.UPDATE)
        self.assertEqual(api.revision_calls, ["2"])

    def test_both_changed_is_conflict(self) -> None:
        change, _, _ = self.analyze("studio", "3", "local", "2", {"2": "base"})
        self.assertEqual(change.status, ChangeKind.CONFLICT)
        self.assertIn("revisão 2 → 3", change.message)

    def test_unavailable_base_is_conflict(self) -> None:
        for history in ({"2": None}, {"2": StudioApiError("falhou")}):
            change, _, _ = self.analyze("studio", "3", "local", "2", history)
            self.assertEqual(change.status, ChangeKind.CONFLICT)
            self.assertIn("não está disponível", change.message)

    def test_report_with_both_sides_different_cannot_be_resolved(self) -> None:
        change, _, _ = self.analyze("<?xml?>b", "3", "<?xml?>a", "2", {}, ArtifactKind.REPORT)
        self.assertEqual(change.status, ChangeKind.CONFLICT)

    def test_expired_session_propagates(self) -> None:
        with self.assertRaises(SessionExpiredError):
            self.analyze("studio", "3", "local", "2", {"2": SessionExpiredError("expirou")})

    def test_corrupt_index_stops_analysis(self) -> None:
        index = revisions.index_path(self.root)
        index.parent.mkdir()
        index.write_text("{", encoding="utf-8")
        self.file.write_text("x", encoding="utf-8")
        api = FakeApi(RemoteArtifact(ArtifactKind.JOB, "Script", "1", "2", "y"), {})
        with self.assertRaisesRegex(ValueError, "revisoes.json"):
            Synchronizer(api, self.root).analyze_summaries([(ArtifactKind.JOB, {"titulo": "Script"})])  # type: ignore[arg-type]

    def test_apply_adopts_unchanged_items_as_base(self) -> None:
        unchanged, api, sync = self.analyze("igual", "5", "igual", None)
        self.assertEqual(unchanged.status, ChangeKind.UNCHANGED)
        other = Path(self.temporary.name) / "repo" / "Outro.groovy"
        from tools.studio_sync.models import SyncChange
        novo = SyncChange(ChangeKind.CREATE, RemoteArtifact(ArtifactKind.JOB, "Outro", "9", "7", "x"), other)
        sync.apply([novo], adopt=[unchanged])
        entries = json.loads(revisions.index_path(self.root).read_text(encoding="utf-8"))["artefatos"]
        self.assertEqual(entries, {"JOB:1": "5", "JOB:9": "7"})


if __name__ == "__main__":
    unittest.main()
