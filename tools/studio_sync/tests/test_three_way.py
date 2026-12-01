from __future__ import annotations

import json
import tempfile
import unittest
from pathlib import Path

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
        self.folder = self.root / "Scripts" / "1_Script"

    def analyze(self, remote_code: str, remote_revision: str, local: str, base: str | None, history=None, kind=ArtifactKind.JOB):
        self.folder = self.root / kind.directory / "1_Script"
        self.folder.mkdir(parents=True, exist_ok=True)
        (self.folder / kind.source_filename).write_text(local, encoding="utf-8")
        if base is not None:
            (self.folder / "metadados.json").write_text(
                json.dumps({"id": "1", "revisao": base}), encoding="utf-8"
            )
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

    def test_local_edit_on_current_revision_is_push_without_extra_request(self) -> None:
        change, api, _ = self.analyze("studio", "2", "editado", "2")
        self.assertEqual(change.status, ChangeKind.PUSH)
        self.assertIn("pronto para publicar", change.message)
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

    def test_without_base_keeps_previous_behavior_and_writes_the_studio_code(self) -> None:
        change, _, _ = self.analyze("novo", "2", "editado", None)
        self.assertEqual(change.status, ChangeKind.UPDATE)
        self.assertEqual(change.path, self.folder)
        self.assertIn((self.folder / "codigo.groovy", "novo"), change.writes)

    def test_unreadable_metadata_means_no_base(self) -> None:
        self.folder.mkdir(parents=True)
        (self.folder / "codigo.groovy").write_text("x", encoding="utf-8")
        (self.folder / "metadados.json").write_text("{", encoding="utf-8")
        api = FakeApi(RemoteArtifact(ArtifactKind.JOB, "Script", "1", "2", "y"), {})
        change = Synchronizer(api, self.root).analyze_summaries(  # type: ignore[arg-type]
            [(ArtifactKind.JOB, {"titulo": "Script"})]
        )[0]
        self.assertEqual(change.status, ChangeKind.UPDATE)
        self.assertEqual(api.revision_calls, [])

    def test_metadata_without_revision_field_means_no_base(self) -> None:
        self.folder.mkdir(parents=True)
        (self.folder / "codigo.groovy").write_text("x", encoding="utf-8")
        (self.folder / "metadados.json").write_text('{"id": "1"}', encoding="utf-8")
        api = FakeApi(RemoteArtifact(ArtifactKind.JOB, "Script", "1", "2", "y"), {})
        change = Synchronizer(api, self.root).analyze_summaries(  # type: ignore[arg-type]
            [(ArtifactKind.JOB, {"titulo": "Script"})]
        )[0]
        self.assertEqual(change.status, ChangeKind.UPDATE)

    def test_push_item_points_to_the_folder_and_keeps_local_code(self) -> None:
        change, _, _ = self.analyze("studio", "2", "editado", "2")
        self.assertEqual(change.path, self.folder)
        self.assertEqual(change.local_source, "editado")
        self.assertEqual(change.writes, ())

    def test_unchanged_item_has_nothing_to_write(self) -> None:
        change, _, sync = self.analyze("igual", "5", "igual", "5")
        self.assertEqual(change.status, ChangeKind.UNCHANGED)
        self.assertEqual((change.moves, change.writes), ((), ()))
        self.assertEqual(sync.apply([change]), 0)


if __name__ == "__main__":
    unittest.main()
