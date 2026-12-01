from __future__ import annotations

import tempfile
import unittest
from pathlib import Path

from tools.studio_sync.backup import BackupError, BackupStore
from tools.studio_sync.models import ArtifactKind, ChangeKind, RemoteArtifact, SyncChange
from tools.studio_sync.sync import Synchronizer


class FailingBackupStore(BackupStore):
    def mark_applied(self, backup_id: str, manifest: dict[str, object]) -> None:
        raise OSError("falha simulada ao finalizar o snapshot")


def create(kind: ArtifactKind, title: str, script_id: str, folder: Path, **files: str) -> SyncChange:
    """Mudança de criação que grava os arquivos informados (nome: texto) na pasta."""
    writes = tuple((folder / name, text) for name, text in files.items())
    return SyncChange(
        ChangeKind.CREATE, RemoteArtifact(kind, title, script_id, "1", "x"), folder, writes=writes
    )


def update(kind: ArtifactKind, title: str, script_id: str, folder: Path, moves=(), **files: str) -> SyncChange:
    return SyncChange(
        ChangeKind.UPDATE, RemoteArtifact(kind, title, script_id, "1", "x"), folder,
        moves=tuple(moves), writes=tuple((folder / name, text) for name, text in files.items()),
    )


class BackupTests(unittest.TestCase):
    def setUp(self) -> None:
        self.temporary = tempfile.TemporaryDirectory()
        self.addCleanup(self.temporary.cleanup)
        self.base = Path(self.temporary.name)
        self.repository = self.base / "repository"
        self.repository.mkdir()

    def synchronizer(self, store: type[BackupStore] = BackupStore) -> Synchronizer:
        return Synchronizer(None, self.repository, store(self.base / "backups"))  # type: ignore[arg-type]

    def test_undo_restores_updated_file_and_removes_created_folder(self) -> None:
        repository = self.repository
        existing = repository / "Scripts" / "1_Existente"
        existing.mkdir(parents=True)
        (existing / "codigo.groovy").write_text("antes", encoding="utf-8")
        created = repository / "Scripts" / "2_Novo"
        changes = [
            update(ArtifactKind.JOB, "Existente", "1", existing, **{"codigo.groovy": "depois"}),
            create(ArtifactKind.JOB, "Novo", "2", created, **{"codigo.groovy": "novo", "metadados.json": "{}"}),
        ]
        synchronizer = self.synchronizer()

        self.assertEqual(2, synchronizer.apply(changes))
        self.assertEqual("depois", (existing / "codigo.groovy").read_text(encoding="utf-8"))
        self.assertTrue((created / "metadados.json").exists())
        self.assertEqual(3, synchronizer.undo(synchronizer.last_backup_id))
        self.assertEqual("antes", (existing / "codigo.groovy").read_text(encoding="utf-8"))
        self.assertFalse(created.exists())
        self.assertEqual("", synchronizer.backups.latest_applied(repository))

    def test_undo_of_creation_removes_files_and_empty_folders_but_not_the_repository(self) -> None:
        folder = self.repository / "Relatorios" / "1_Ata"
        synchronizer = self.synchronizer()
        synchronizer.apply([create(
            ArtifactKind.REPORT, "Ata", "1", folder, **{"relatorio.jrxml": "<r/>", "historico.json": "[]\n"}
        )])
        self.assertTrue((folder / "relatorio.jrxml").exists())

        self.assertEqual(2, synchronizer.undo(synchronizer.last_backup_id))

        self.assertFalse((self.repository / "Relatorios").exists())
        self.assertTrue(self.repository.is_dir())

    def test_undo_of_creation_keeps_folder_with_files_the_user_added(self) -> None:
        folder = self.repository / "Scripts" / "1_A"
        synchronizer = self.synchronizer()
        synchronizer.apply([create(ArtifactKind.JOB, "A", "1", folder, **{"codigo.groovy": "a"})])
        (folder / "anotacoes.txt").write_text("meu", encoding="utf-8")

        synchronizer.undo(synchronizer.last_backup_id)

        self.assertFalse((folder / "codigo.groovy").exists())
        self.assertTrue((folder / "anotacoes.txt").exists())

    def test_prepare_records_a_backup_for_each_existing_file_in_the_writes(self) -> None:
        folder = self.repository / "Scripts" / "1_A"
        folder.mkdir(parents=True)
        (folder / "codigo.groovy").write_text("antes", encoding="utf-8")
        store = BackupStore(self.base / "backups")
        backup_id, manifest = store.prepare(
            self.repository,
            [update(ArtifactKind.JOB, "A", "1", folder, **{"codigo.groovy": "depois", "metadados.json": "{}"})],
        )
        entries = {entry["path"]: entry for entry in manifest["entries"]}
        self.assertEqual(ChangeKind.UPDATE.value, entries["Scripts/1_A/codigo.groovy"]["action"])
        self.assertEqual(ChangeKind.CREATE.value, entries["Scripts/1_A/metadados.json"]["action"])
        saved = store.root / backup_id / "files" / entries["Scripts/1_A/codigo.groovy"]["backup"]
        self.assertEqual("antes", saved.read_text(encoding="utf-8"))
        self.assertEqual("", entries["Scripts/1_A/metadados.json"]["backup"])

    def test_undo_refuses_to_overwrite_a_later_user_edit(self) -> None:
        repository = self.repository
        folder = repository / "Scripts" / "1_Arquivo"
        folder.mkdir(parents=True)
        target = folder / "codigo.groovy"
        target.write_text("antes", encoding="utf-8")
        synchronizer = self.synchronizer()
        synchronizer.apply([update(ArtifactKind.JOB, "Arquivo", "1", folder, **{"codigo.groovy": "sincronizado"})])
        target.write_text("edição posterior", encoding="utf-8")

        with self.assertRaisesRegex(BackupError, "mudaram depois"):
            synchronizer.undo(synchronizer.last_backup_id)
        self.assertEqual("edição posterior", target.read_text(encoding="utf-8"))
        self.assertEqual(synchronizer.last_backup_id, synchronizer.backups.latest_applied(repository))

    def test_apply_rolls_back_every_written_file_if_snapshot_cannot_be_finalized(self) -> None:
        repository = self.repository
        existing = repository / "Scripts" / "1_Existente"
        existing.mkdir(parents=True)
        (existing / "codigo.groovy").write_text("antes", encoding="utf-8")
        created = repository / "Scripts" / "2_Novo"
        changes = [
            update(ArtifactKind.JOB, "Existente", "1", existing, **{"codigo.groovy": "depois"}),
            create(ArtifactKind.JOB, "Novo", "2", created, **{"codigo.groovy": "novo", "metadados.json": "{}"}),
        ]
        synchronizer = self.synchronizer(FailingBackupStore)

        with self.assertRaisesRegex(OSError, "falha simulada"):
            synchronizer.apply(changes)
        self.assertEqual("antes", (existing / "codigo.groovy").read_text(encoding="utf-8"))
        self.assertFalse(created.exists())
        self.assertEqual("", synchronizer.last_backup_id)

    def test_undo_of_update_restores_every_file_of_the_bundle(self) -> None:
        folder = self.repository / "Scripts" / "1_A"
        folder.mkdir(parents=True)
        for name, text in {"codigo.groovy": "c0", "metadados.json": "m0"}.items():
            (folder / name).write_text(text, encoding="utf-8")
        synchronizer = self.synchronizer()
        synchronizer.apply([update(
            ArtifactKind.JOB, "A", "1", folder,
            **{"codigo.groovy": "c1", "metadados.json": "m1", "historico.json": "h1"},
        )])
        self.assertEqual("m1", (folder / "metadados.json").read_text(encoding="utf-8"))

        synchronizer.undo(synchronizer.last_backup_id)

        self.assertEqual("c0", (folder / "codigo.groovy").read_text(encoding="utf-8"))
        self.assertEqual("m0", (folder / "metadados.json").read_text(encoding="utf-8"))
        self.assertFalse((folder / "historico.json").exists())

    def test_undo_restores_renamed_artifact_folder(self) -> None:
        old = self.repository / "Componentes" / "1_Antigo"
        old.mkdir(parents=True)
        (old / "codigo.groovy").write_text("c0", encoding="utf-8")
        (old / "anotacoes.txt").write_text("minhas", encoding="utf-8")
        new = self.repository / "Componentes" / "1_Novo"
        synchronizer = self.synchronizer()
        synchronizer.apply([update(
            ArtifactKind.COMPONENT, "Novo", "1", new, moves=[(old, new)], **{"codigo.groovy": "c1"}
        )])
        self.assertFalse(old.exists())
        self.assertEqual("minhas", (new / "anotacoes.txt").read_text(encoding="utf-8"))

        synchronizer.undo(synchronizer.last_backup_id)

        self.assertFalse(new.exists())
        self.assertEqual("c0", (old / "codigo.groovy").read_text(encoding="utf-8"))
        self.assertEqual("minhas", (old / "anotacoes.txt").read_text(encoding="utf-8"))

    def test_undo_of_loose_file_migration_restores_the_original_file(self) -> None:
        loose = self.repository / "Existente.groovy"
        loose.write_text("antes", encoding="utf-8")
        folder = self.repository / "Scripts" / "1_Existente"
        synchronizer = self.synchronizer()
        synchronizer.apply([update(
            ArtifactKind.JOB, "Existente", "1", folder, moves=[(loose, folder / "codigo.groovy")],
            **{"codigo.groovy": "depois", "metadados.json": "{}"},
        )])
        self.assertFalse(loose.exists())
        self.assertEqual("depois", (folder / "codigo.groovy").read_text(encoding="utf-8"))

        synchronizer.undo(synchronizer.last_backup_id)

        self.assertEqual("antes", loose.read_text(encoding="utf-8"))
        self.assertFalse((self.repository / "Scripts").exists())

    def test_apply_failure_restores_loose_file_when_migration_cannot_be_finalized(self) -> None:
        loose = self.repository / "Existente.groovy"
        loose.write_text("antes", encoding="utf-8")
        folder = self.repository / "Scripts" / "1_Existente"
        synchronizer = self.synchronizer(FailingBackupStore)

        with self.assertRaisesRegex(OSError, "falha simulada"):
            synchronizer.apply([update(
                ArtifactKind.JOB, "Existente", "1", folder, moves=[(loose, folder / "codigo.groovy")],
                **{"codigo.groovy": "depois"},
            )])

        self.assertEqual("antes", loose.read_text(encoding="utf-8"))
        self.assertFalse((self.repository / "Scripts").exists())

    def test_undo_restores_directory_name_and_contents_before_synchronization(self) -> None:
        repository = self.repository
        legacy = repository / "Components"
        legacy.mkdir()
        old = legacy / "Existente.groovy"
        old.write_text("antes", encoding="utf-8")
        folder = repository / "Componentes" / "1_Existente"
        synchronizer = self.synchronizer()
        change = update(
            ArtifactKind.COMPONENT, "Existente", "1", folder,
            moves=[(repository / "Componentes" / "Existente.groovy", folder / "codigo.groovy")],
            **{"codigo.groovy": "depois"},
        )

        synchronizer.apply([change])
        self.assertFalse(legacy.exists())
        self.assertEqual("depois", (folder / "codigo.groovy").read_text(encoding="utf-8"))

        self.assertEqual(1, synchronizer.undo(synchronizer.last_backup_id))
        self.assertFalse((repository / "Componentes").exists())
        self.assertEqual("antes", old.read_text(encoding="utf-8"))

    def test_undo_restores_both_directories_after_consolidation(self) -> None:
        repository = self.repository
        canonical = repository / "FontesDinamicas"
        legacy = repository / "Fontes Dinâmicas"
        canonical.mkdir()
        legacy.mkdir()
        (canonical / "Canonica.groovy").write_text("canonica", encoding="utf-8")
        (legacy / "Legada.groovy").write_text("legada", encoding="utf-8")
        synchronizer = self.synchronizer()
        change = create(
            ArtifactKind.DYNAMIC_SOURCE, "Nova", "1", canonical / "1_Nova", **{"codigo.groovy": "nova"}
        )

        synchronizer.apply([change])
        self.assertFalse(legacy.exists())
        self.assertTrue((canonical / "Legada.groovy").exists())
        synchronizer.undo(synchronizer.last_backup_id)

        self.assertFalse((canonical / "1_Nova").exists())
        self.assertTrue((canonical / "Canonica.groovy").exists())
        self.assertFalse((canonical / "Legada.groovy").exists())
        self.assertTrue((legacy / "Legada.groovy").exists())

    def test_undo_refuses_directory_restore_after_a_later_user_edit(self) -> None:
        repository = self.repository
        legacy = repository / "Components"
        legacy.mkdir()
        (legacy / "Legado.groovy").write_text("legado", encoding="utf-8")
        synchronizer = self.synchronizer()
        change = create(
            ArtifactKind.COMPONENT, "Novo", "1", repository / "Componentes" / "1_Novo",
            **{"codigo.groovy": "novo"},
        )
        synchronizer.apply([change])
        (repository / "Componentes" / "EditadoDepois.groovy").write_text("usuario", encoding="utf-8")

        with self.assertRaisesRegex(BackupError, "mudaram depois"):
            synchronizer.undo(synchronizer.last_backup_id)

        self.assertTrue((repository / "Componentes" / "EditadoDepois.groovy").exists())
        self.assertFalse(legacy.exists())

    def test_apply_failure_restores_directory_name_and_original_content(self) -> None:
        repository = self.repository
        legacy = repository / "Components"
        legacy.mkdir()
        original = legacy / "Existente.groovy"
        original.write_text("antes", encoding="utf-8")
        folder = repository / "Componentes" / "1_Existente"
        synchronizer = self.synchronizer(FailingBackupStore)
        change = update(
            ArtifactKind.COMPONENT, "Existente", "1", folder,
            moves=[(repository / "Componentes" / "Existente.groovy", folder / "codigo.groovy")],
            **{"codigo.groovy": "depois"},
        )

        with self.assertRaisesRegex(OSError, "falha simulada"):
            synchronizer.apply([change])

        self.assertFalse((repository / "Componentes").exists())
        self.assertEqual("antes", original.read_text(encoding="utf-8"))


if __name__ == "__main__":
    unittest.main()
