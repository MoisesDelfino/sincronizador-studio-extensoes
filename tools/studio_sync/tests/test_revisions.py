from __future__ import annotations

import json
import tempfile
import unittest
from pathlib import Path

from tools.studio_sync import revisions
from tools.studio_sync.backup import BackupStore
from tools.studio_sync.models import ArtifactKind, ChangeKind, RemoteArtifact, SyncChange
from tools.studio_sync.sync import Synchronizer


def change(kind: ArtifactKind, title: str, script_id: str, revision: str, code: str, path: Path, status=ChangeKind.CREATE):
    return SyncChange(status, RemoteArtifact(kind, title, script_id, revision, code), path)


class RevisionIndexTest(unittest.TestCase):
    def setUp(self) -> None:
        self.temporary = tempfile.TemporaryDirectory()
        self.addCleanup(self.temporary.cleanup)
        self.root = Path(self.temporary.name) / "repo"
        self.root.mkdir()
        self.backups = BackupStore(Path(self.temporary.name) / "backups")
        self.sync = Synchronizer(object(), self.root, self.backups)  # type: ignore[arg-type]

    def entries(self) -> dict:
        return json.loads(revisions.index_path(self.root).read_text(encoding="utf-8"))["artefatos"]

    def test_apply_records_revision_by_kind_and_id(self) -> None:
        written = self.sync.apply([
            change(ArtifactKind.JOB, "A", "1", "10", "a", self.root / "A.groovy"),
            change(ArtifactKind.REPORT, "R", "2", "20", "<?xml?>", self.root / "Relatorios" / "R.jrxml"),
        ])
        self.assertEqual(written, 2)
        self.assertEqual(self.entries(), {"JOB:1": "10", "RELATORIO:2": "20"})

    def test_later_apply_updates_only_the_synced_artifacts(self) -> None:
        self.sync.apply([change(ArtifactKind.JOB, "A", "1", "10", "a", self.root / "A.groovy"),
                         change(ArtifactKind.JOB, "B", "2", "20", "b", self.root / "B.groovy")])
        self.sync.apply([change(ArtifactKind.JOB, "A", "1", "11", "a2", self.root / "A.groovy", ChangeKind.UPDATE)])
        self.assertEqual(self.entries(), {"JOB:1": "11", "JOB:2": "20"})

    def test_artifact_without_revision_is_not_recorded(self) -> None:
        self.sync.apply([change(ArtifactKind.JOB, "A", "1", "", "a", self.root / "A.groovy")])
        self.assertEqual(self.entries(), {})

    def test_undo_restores_previous_index_and_counts_only_artifacts(self) -> None:
        self.sync.apply([change(ArtifactKind.JOB, "A", "1", "10", "a", self.root / "A.groovy")])
        before = revisions.index_path(self.root).read_bytes()
        self.sync.apply([change(ArtifactKind.JOB, "A", "1", "11", "a2", self.root / "A.groovy", ChangeKind.UPDATE)])
        self.assertEqual(self.sync.undo(self.sync.last_backup_id), 1)
        self.assertEqual(revisions.index_path(self.root).read_bytes(), before)
        self.assertEqual((self.root / "A.groovy").read_text(encoding="utf-8"), "a")

    def test_undo_of_first_sync_removes_the_index(self) -> None:
        self.sync.apply([change(ArtifactKind.JOB, "A", "1", "10", "a", self.root / "A.groovy")])
        self.assertEqual(self.sync.undo(self.sync.last_backup_id), 1)
        self.assertFalse(revisions.index_path(self.root).exists())
        self.assertFalse((self.root / "A.groovy").exists())

    def test_corrupt_index_blocks_sync_before_writing_anything(self) -> None:
        file = revisions.index_path(self.root)
        file.parent.mkdir()
        file.write_text("{", encoding="utf-8")
        with self.assertRaisesRegex(ValueError, "revisoes.json"):
            self.sync.apply([change(ArtifactKind.JOB, "A", "1", "10", "a", self.root / "A.groovy")])
        self.assertFalse((self.root / "A.groovy").exists())
        self.assertEqual(file.read_text(encoding="utf-8"), "{")

    def test_wrong_shape_is_rejected(self) -> None:
        file = revisions.index_path(self.root)
        file.parent.mkdir()
        file.write_text('{"artefatos": {"JOB:1": 10}}', encoding="utf-8")
        with self.assertRaises(ValueError):
            revisions.load(self.root)

    def test_index_is_sorted_with_one_line_per_artifact(self) -> None:
        text = revisions.render({"JOB:2": "b", "JOB:1": "a"}).decode()
        self.assertLess(text.index("JOB:1"), text.index("JOB:2"))
        self.assertEqual(sum("JOB:" in line for line in text.splitlines()), 2)


if __name__ == "__main__":
    unittest.main()
