from __future__ import annotations

import json
import tempfile
import unittest
from pathlib import Path

from tools.studio_sync import revisions
from tools.studio_sync.backup import BackupStore
from tools.studio_sync.models import ArtifactKind, ChangeKind, RemoteArtifact
from tools.studio_sync.sync import Synchronizer


class FakeApi:
    def __init__(self, artifact: RemoteArtifact, history: dict[str, str | None] | None = None) -> None:
        self.artifact = artifact
        self.history = history or {}

    def fetch_artifact(self, kind: ArtifactKind, summary: dict) -> RemoteArtifact:
        return self.artifact

    def fetch_revision_source(self, kind: ArtifactKind, script_id: str, revision_id: str) -> str | None:
        return self.history.get(revision_id)


class LegacyIndexLoadTest(unittest.TestCase):
    def setUp(self) -> None:
        self.temporary = tempfile.TemporaryDirectory()
        self.addCleanup(self.temporary.cleanup)
        self.root = Path(self.temporary.name)

    def write_index(self, text: str) -> None:
        path = revisions.index_path(self.root)
        path.parent.mkdir(exist_ok=True)
        path.write_text(text, encoding="utf-8")

    def test_missing_index_is_empty(self) -> None:
        self.assertEqual({}, revisions.load(self.root))

    def test_corrupt_index_is_empty(self) -> None:
        self.write_index("{")
        self.assertEqual({}, revisions.load(self.root))

    def test_wrong_shape_is_empty(self) -> None:
        for text in ('{"artefatos": {"JOB:1": 10}}', '{"artefatos": []}', "[]", '{"outro": {}}', "null"):
            self.write_index(text)
            self.assertEqual({}, revisions.load(self.root), text)

    def test_reads_entries_by_kind_and_id(self) -> None:
        self.write_index('{"artefatos": {"JOB:1": "10", "RELATORIO:2": "20"}}')
        loaded = revisions.load(self.root)
        self.assertEqual("10", loaded[revisions.key(ArtifactKind.JOB, "1")])
        self.assertEqual("20", loaded[revisions.key(ArtifactKind.REPORT, "2")])

    def test_ignores_invalid_entries_but_keeps_valid_ones(self) -> None:
        self.write_index('{"artefatos": {"JOB:1": "10", "JOB:2": 11}}')
        self.assertEqual({"JOB:1": "10"}, revisions.load(self.root))

    def test_analysis_never_writes_the_index(self) -> None:
        artifact = RemoteArtifact(ArtifactKind.JOB, "A", "1", "10", "a")
        Synchronizer(FakeApi(artifact), self.root).analyze_summaries(  # type: ignore[arg-type]
            [(ArtifactKind.JOB, {"titulo": "A"})]
        )
        self.assertFalse(revisions.index_path(self.root).exists())


class LegacyMigrationTest(unittest.TestCase):
    def setUp(self) -> None:
        self.temporary = tempfile.TemporaryDirectory()
        self.addCleanup(self.temporary.cleanup)
        self.root = Path(self.temporary.name) / "repo"
        self.root.mkdir()
        self.loose = self.root / "Script.groovy"
        self.folder = self.root / "Scripts" / "1_Script"

    def index(self, revision: str | None) -> None:
        if revision is None:
            return
        path = revisions.index_path(self.root)
        path.parent.mkdir(exist_ok=True)
        path.write_text(json.dumps({"artefatos": {revisions.key(ArtifactKind.JOB, "1"): revision}}), encoding="utf-8")

    def analyze(self, remote_code: str, remote_revision: str, local: str, base: str | None, history=None):
        self.loose.write_text(local, encoding="utf-8")
        self.index(base)
        artifact = RemoteArtifact(
            ArtifactKind.JOB, "Script", "1", remote_revision, remote_code,
            metadata={"id": "1", "revisao": remote_revision},
        )
        sync = Synchronizer(
            FakeApi(artifact, history), self.root, BackupStore(Path(self.temporary.name) / "b")  # type: ignore[arg-type]
        )
        return sync.analyze_summaries([(ArtifactKind.JOB, {"titulo": "Script"})])[0], sync

    def code(self) -> str:
        return (self.folder / "codigo.groovy").read_text(encoding="utf-8")

    def metadata(self) -> dict:
        return json.loads((self.folder / "metadados.json").read_text(encoding="utf-8"))

    def test_loose_file_without_index_is_moved_and_receives_the_studio_code(self) -> None:
        change, sync = self.analyze("studio", "3", "local qualquer", None)
        self.assertEqual(ChangeKind.UPDATE, change.status)
        self.assertEqual(self.folder, change.path)
        self.assertEqual(((self.loose, self.folder / "codigo.groovy"),), change.moves)
        self.assertIn("será movido", change.message)
        self.assertEqual(1, sync.apply([change]))
        self.assertFalse(self.loose.exists())
        self.assertEqual("studio", self.code())
        self.assertEqual("3", self.metadata()["revisao"])

    def test_loose_file_equal_to_studio_is_only_moved(self) -> None:
        change, sync = self.analyze("igual", "3", "igual", "2")
        self.assertEqual(ChangeKind.UPDATE, change.status)
        self.assertEqual(["metadados.json"], [path.name for path, _text in change.writes])
        sync.apply([change])
        self.assertEqual("igual", self.code())
        self.assertFalse(self.loose.exists())

    def test_index_with_only_studio_changes_takes_the_studio_code(self) -> None:
        change, sync = self.analyze("novo no studio", "3", "base", "2", {"2": "base"})
        self.assertEqual(ChangeKind.UPDATE, change.status)
        self.assertNotIn("preservado", change.message)
        sync.apply([change])
        self.assertEqual("novo no studio", self.code())

    def test_legacy_index_with_local_edit_on_current_revision_preserves_the_code(self) -> None:
        change, sync = self.analyze("studio", "2", "editado local", "2")
        self.assertEqual(ChangeKind.UPDATE, change.status)
        self.assertIn("preservado", change.message)
        self.assertEqual(["metadados.json"], [path.name for path, _text in change.writes])
        sync.apply([change])
        self.assertFalse(self.loose.exists())
        self.assertEqual("editado local", self.code())
        self.assertEqual("2", self.metadata()["revisao"])
        # Na análise seguinte a edição preservada aparece como pronta para publicar.
        again = Synchronizer(
            sync.api, self.root, sync.backups
        ).analyze_summaries([(ArtifactKind.JOB, {"titulo": "Script"})])[0]
        self.assertEqual(ChangeKind.PUSH, again.status)
        self.assertEqual("editado local", again.local_source)

    def test_legacy_index_with_both_sides_changed_is_a_conflict(self) -> None:
        change, _ = self.analyze("studio", "3", "local", "2", {"2": "base"})
        self.assertEqual(ChangeKind.CONFLICT, change.status)
        self.assertEqual((), change.moves)
        self.assertEqual((), change.writes)
        self.assertTrue(self.loose.exists())
        self.assertFalse(self.folder.exists())

    def test_legacy_index_with_unavailable_base_is_a_conflict(self) -> None:
        change, _ = self.analyze("studio", "3", "local", "2", {"2": None})
        self.assertEqual(ChangeKind.CONFLICT, change.status)
        self.assertIn("2", change.message)

    def test_conflict_applies_nothing(self) -> None:
        change, sync = self.analyze("studio", "3", "local", "2", {"2": "base"})
        self.assertEqual(0, sync.apply([change]))
        self.assertEqual("local", self.loose.read_text(encoding="utf-8"))

    def test_undo_of_migration_restores_the_loose_file(self) -> None:
        change, sync = self.analyze("studio", "3", "local qualquer", None)
        sync.apply([change])
        sync.undo(sync.last_backup_id)
        self.assertEqual("local qualquer", self.loose.read_text(encoding="utf-8"))
        self.assertFalse((self.root / "Scripts").exists())

    def test_legacy_index_file_is_left_untouched_by_the_migration(self) -> None:
        change, sync = self.analyze("studio", "2", "editado local", "2")
        before = revisions.index_path(self.root).read_bytes()
        sync.apply([change])
        self.assertEqual(before, revisions.index_path(self.root).read_bytes())


if __name__ == "__main__":
    unittest.main()
