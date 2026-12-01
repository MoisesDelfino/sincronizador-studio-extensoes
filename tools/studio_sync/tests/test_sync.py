from __future__ import annotations

import json
import tempfile
import unittest
from pathlib import Path

from tools.studio_sync.backup import BackupStore
from tools.studio_sync.models import ArtifactKind, ChangeKind, RemoteArtifact
from tools.studio_sync.sync import Synchronizer


class FakeApi:
    def __init__(self, artifacts: dict[ArtifactKind, list[RemoteArtifact]]) -> None:
        self.artifacts = artifacts
        self.fetched: list[str] = []

    def list_artifact_summaries(self, kind: ArtifactKind) -> list[dict[str, str]]:
        return [{"titulo": item.title, "id": item.script_id} for item in self.artifacts.get(kind, [])]

    def fetch_artifact(self, kind: ArtifactKind, summary: dict[str, str]) -> RemoteArtifact:
        self.fetched.append(summary["titulo"])
        return next(
            item for item in self.artifacts[kind]
            if item.title == summary["titulo"] and item.script_id == summary.get("id", item.script_id)
        )


class SynchronizerTests(unittest.TestCase):
    def test_analyzes_only_requested_page_summaries(self) -> None:
        artifacts = [
            RemoteArtifact(ArtifactKind.JOB, f"Script {index}", str(index), str(index), "codigo")
            for index in range(1, 6)
        ]
        api = FakeApi({ArtifactKind.JOB: artifacts})
        page = [(ArtifactKind.JOB, {"titulo": item.title}) for item in artifacts[2:4]]
        with tempfile.TemporaryDirectory() as directory:
            changes = Synchronizer(api, Path(directory)).analyze_summaries(page)  # type: ignore[arg-type]

        self.assertEqual(["Script 3", "Script 4"], api.fetched)
        self.assertEqual(2, len(changes))

    def test_analyzes_and_applies_all_artifact_kinds(self) -> None:
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            (root / "Existente.groovy").write_text("antigo", encoding="utf-8")
            artifacts = {
                ArtifactKind.JOB: [
                    RemoteArtifact(ArtifactKind.JOB, "Existente", "1", "10", "novo"),
                    RemoteArtifact(ArtifactKind.JOB, "Novo", "2", "20", "codigo"),
                ],
                ArtifactKind.COMPONENT: [
                    RemoteArtifact(ArtifactKind.COMPONENT, "Componente", "3", "30", "componente")
                ],
                ArtifactKind.CRITIQUE: [
                    RemoteArtifact(ArtifactKind.CRITIQUE, "Critica", "4", "40", "critica")
                ],
                ArtifactKind.DYNAMIC_SOURCE: [
                    RemoteArtifact(
                        ArtifactKind.DYNAMIC_SOURCE, "Fonte", "5", "50", "fonte dinamica"
                    )
                ],
                ArtifactKind.REPORT: [
                    RemoteArtifact(
                        ArtifactKind.REPORT, "Ata", "6", "60", "<?xml version='1.0'?><jasperReport/>"
                    )
                ],
            }
            synchronizer = Synchronizer(
                FakeApi(artifacts), root, BackupStore(root / ".test-backups")  # type: ignore[arg-type]
            )
            changes = synchronizer.analyze(list(ArtifactKind))

            self.assertEqual(
                [
                    ChangeKind.UPDATE,
                    ChangeKind.CREATE,
                    ChangeKind.CREATE,
                    ChangeKind.CREATE,
                    ChangeKind.CREATE,
                    ChangeKind.CREATE,
                ],
                [change.status for change in changes],
            )
            self.assertEqual(6, synchronizer.apply(changes))
            # O arquivo solto do formato anterior foi migrado para a pasta do ID.
            self.assertFalse((root / "Existente.groovy").exists())
            self.assertEqual("novo", (root / "Scripts" / "1_Existente" / "codigo.groovy").read_text(encoding="utf-8"))
            self.assertEqual("codigo", (root / "Scripts" / "2_Novo" / "codigo.groovy").read_text(encoding="utf-8"))
            self.assertEqual(
                "componente",
                (root / "Componentes" / "3_Componente" / "codigo.groovy").read_text(encoding="utf-8"),
            )
            self.assertEqual(
                "critica",
                (root / "Criticas" / "4_Critica" / "codigo.groovy").read_text(encoding="utf-8"),
            )
            self.assertEqual(
                "fonte dinamica",
                (root / "FontesDinamicas" / "5_Fonte" / "codigo.groovy").read_text(encoding="utf-8"),
            )
            self.assertEqual(
                "<?xml version='1.0'?><jasperReport/>",
                (root / "Relatorios" / "6_Ata" / "relatorio.jrxml").read_text(encoding="utf-8"),
            )

    def test_compares_report_with_existing_jrxml(self) -> None:
        artifact = RemoteArtifact(
            ArtifactKind.REPORT, "Relatório", "7", "70", "<?xml version='1.0'?><jasperReport/>"
        )
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            local = root / "Relatorios" / "7_Relatório"
            local.mkdir(parents=True)
            (local / "relatorio.jrxml").write_text(artifact.source_code, encoding="utf-8")
            changes = Synchronizer(
                FakeApi({ArtifactKind.REPORT: [artifact]}), root  # type: ignore[arg-type]
            ).analyze([ArtifactKind.REPORT])
        self.assertEqual(ChangeKind.UNCHANGED, changes[0].status)
        self.assertEqual(local, changes[0].path)

    def test_sanitizes_path_separator_in_title(self) -> None:
        artifact = RemoteArtifact(ArtifactKind.JOB, "Abertura/Reabertura", "1", "2", "codigo")
        api = FakeApi({ArtifactKind.JOB: [artifact]})
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            changes = Synchronizer(api, root).analyze([ArtifactKind.JOB])  # type: ignore[arg-type]
            self.assertEqual(ChangeKind.CREATE, changes[0].status)
            self.assertEqual(root / "Scripts" / "1_Abertura - Reabertura", changes[0].path)

    def test_rejects_title_without_usable_characters(self) -> None:
        artifact = RemoteArtifact(ArtifactKind.JOB, "...", "1", "2", "codigo")
        api = FakeApi({ArtifactKind.JOB: [artifact]})
        with tempfile.TemporaryDirectory() as directory:
            changes = Synchronizer(api, Path(directory)).analyze([ArtifactKind.JOB])  # type: ignore[arg-type]
        self.assertEqual(ChangeKind.CONFLICT, changes[0].status)

    def test_same_title_with_different_ids_gets_separate_folders(self) -> None:
        artifacts = [
            RemoteArtifact(ArtifactKind.JOB, "Duplicado", "1", "10", "a"),
            RemoteArtifact(ArtifactKind.JOB, "Duplicado", "2", "20", "b"),
        ]
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            changes = Synchronizer(
                FakeApi({ArtifactKind.JOB: artifacts}), root  # type: ignore[arg-type]
            ).analyze([ArtifactKind.JOB])
        self.assertEqual([ChangeKind.CREATE, ChangeKind.CREATE], [item.status for item in changes])
        self.assertEqual(
            [root / "Scripts" / "1_Duplicado", root / "Scripts" / "2_Duplicado"],
            [item.path for item in changes],
        )

    def test_detects_duplicate_titles_when_a_legacy_loose_file_cannot_be_matched(self) -> None:
        artifacts = [
            RemoteArtifact(ArtifactKind.JOB, "Duplicado", "1", "10", "a"),
            RemoteArtifact(ArtifactKind.JOB, "Duplicado", "2", "20", "b"),
        ]
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            (root / "Duplicado.groovy").write_text("antigo", encoding="utf-8")
            changes = Synchronizer(
                FakeApi({ArtifactKind.JOB: artifacts}), root  # type: ignore[arg-type]
            ).analyze([ArtifactKind.JOB])
            self.assertEqual([ChangeKind.CONFLICT, ChangeKind.CONFLICT], [item.status for item in changes])
            self.assertIn("Mais de um artefato remoto", changes[0].message)
            self.assertTrue((root / "Duplicado.groovy").exists())

    def test_finds_job_inside_components_folder(self) -> None:
        artifact = RemoteArtifact(ArtifactKind.JOB, "JobMovido", "1", "10", "novo")
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            existing = root / "Componentes" / "JobMovido.groovy"
            existing.parent.mkdir()
            existing.write_text("antigo", encoding="utf-8")
            synchronizer = Synchronizer(
                FakeApi({ArtifactKind.JOB: [artifact]}),
                root,
                BackupStore(root / ".test-backups"),  # type: ignore[arg-type]
            )
            changes = synchronizer.analyze([ArtifactKind.JOB])
            folder = root / "Scripts" / "1_JobMovido"
            self.assertEqual(ChangeKind.UPDATE, changes[0].status)
            self.assertEqual(folder, changes[0].path)
            self.assertEqual(((existing, folder / "codigo.groovy"),), changes[0].moves)
            synchronizer.apply(changes)
            self.assertEqual("novo", (folder / "codigo.groovy").read_text(encoding="utf-8"))
            self.assertFalse(existing.exists())
            self.assertFalse((root / "JobMovido.groovy").exists())

    def test_finds_component_in_any_nested_folder(self) -> None:
        artifact = RemoteArtifact(ArtifactKind.COMPONENT, "ComponenteMovido", "1", "10", "igual")
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            existing = root / "scripts" / "internos" / "ComponenteMovido.groovy"
            existing.parent.mkdir(parents=True)
            existing.write_text("igual", encoding="utf-8")
            changes = Synchronizer(
                FakeApi({ArtifactKind.COMPONENT: [artifact]}), root  # type: ignore[arg-type]
            ).analyze([ArtifactKind.COMPONENT])
            folder = root / "Componentes" / "1_ComponenteMovido"
            # Mesmo código, mas o arquivo solto ainda precisa ir para a pasta do ID.
            self.assertEqual(ChangeKind.UPDATE, changes[0].status)
            self.assertEqual(folder, changes[0].path)
            self.assertEqual(((existing, folder / "codigo.groovy"),), changes[0].moves)
            self.assertEqual((), changes[0].writes)

    def test_reports_conflict_when_local_name_exists_more_than_once(self) -> None:
        artifact = RemoteArtifact(ArtifactKind.JOB, "Repetido", "1", "10", "codigo")
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            for folder in (root / "scripts", root / "Componentes"):
                folder.mkdir()
                (folder / "Repetido.groovy").write_text("codigo", encoding="utf-8")
            changes = Synchronizer(
                FakeApi({ArtifactKind.JOB: [artifact]}), root  # type: ignore[arg-type]
            ).analyze([ArtifactKind.JOB])
            self.assertEqual(ChangeKind.CONFLICT, changes[0].status)
            self.assertIn("mais de um local", changes[0].message)

    def test_reuses_and_renames_equivalent_artifact_directory(self) -> None:
        artifact = RemoteArtifact(ArtifactKind.COMPONENT, "Existente", "1", "10", "novo")
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            variant = root / "componentes"
            variant.mkdir()
            (variant / "Existente.groovy").write_text("antigo", encoding="utf-8")
            synchronizer = Synchronizer(
                FakeApi({ArtifactKind.COMPONENT: [artifact]}),
                root,
                BackupStore(root / ".test-backups"),  # type: ignore[arg-type]
            )

            changes = synchronizer.analyze([ArtifactKind.COMPONENT])

            folder = root / "Componentes" / "1_Existente"
            self.assertEqual(ChangeKind.UPDATE, changes[0].status)
            self.assertEqual(folder, changes[0].path)
            synchronizer.apply(changes)
            self.assertFalse(variant.exists())
            self.assertEqual("novo", (folder / "codigo.groovy").read_text(encoding="utf-8"))

    def test_recognizes_english_components_alias_and_previews_the_rename(self) -> None:
        artifact = RemoteArtifact(ArtifactKind.COMPONENT, "Novo", "1", "10", "codigo")
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            legacy = root / "Components"
            legacy.mkdir()
            (legacy / "Legado.groovy").write_text("legado", encoding="utf-8")
            synchronizer = Synchronizer(
                FakeApi({ArtifactKind.COMPONENT: [artifact]}),
                root,
                BackupStore(root / ".test-backups"),  # type: ignore[arg-type]
            )

            changes = synchronizer.analyze([ArtifactKind.COMPONENT])

            self.assertEqual(root / "Componentes" / "1_Novo", changes[0].path)
            self.assertEqual(
                ('A pasta local "Components" será renomeada para "Componentes" ao sincronizar.',),
                changes[0].directory_changes,
            )
            synchronizer.apply(changes)
            self.assertFalse(legacy.exists())
            self.assertEqual("legado", (root / "Componentes" / "Legado.groovy").read_text())

    def test_requires_new_analysis_when_directory_plan_changes(self) -> None:
        artifact = RemoteArtifact(ArtifactKind.COMPONENT, "Novo", "1", "10", "codigo")
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            synchronizer = Synchronizer(
                FakeApi({ArtifactKind.COMPONENT: [artifact]}),
                root,
                BackupStore(root / ".test-backups"),  # type: ignore[arg-type]
            )
            changes = synchronizer.analyze([ArtifactKind.COMPONENT])
            legacy = root / "Components"
            legacy.mkdir()
            (legacy / "Legado.groovy").write_text("legado", encoding="utf-8")

            with self.assertRaisesRegex(ValueError, "Analise novamente"):
                synchronizer.apply(changes, require_directory_preview=True)

            self.assertTrue(legacy.exists())
            self.assertFalse((root / "Componentes").exists())

    def test_consolidates_accented_and_canonical_directories_without_data_loss(self) -> None:
        artifact = RemoteArtifact(ArtifactKind.DYNAMIC_SOURCE, "Nova", "1", "10", "codigo")
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            canonical = root / "FontesDinamicas"
            variant = root / "Fontes Dinâmicas"
            canonical.mkdir()
            variant.mkdir()
            (canonical / "Canonica.groovy").write_text("canonica", encoding="utf-8")
            (variant / "Legada.groovy").write_text("legada", encoding="utf-8")
            synchronizer = Synchronizer(
                FakeApi({ArtifactKind.DYNAMIC_SOURCE: [artifact]}),
                root,
                BackupStore(root / ".test-backups"),  # type: ignore[arg-type]
            )

            changes = synchronizer.analyze([ArtifactKind.DYNAMIC_SOURCE])
            synchronizer.apply(changes)

            self.assertFalse(variant.exists())
            self.assertEqual("canonica", (canonical / "Canonica.groovy").read_text(encoding="utf-8"))
            self.assertEqual("legada", (canonical / "Legada.groovy").read_text(encoding="utf-8"))
            self.assertEqual("codigo", (canonical / "1_Nova" / "codigo.groovy").read_text(encoding="utf-8"))

    def test_refuses_to_merge_different_files_at_the_same_relative_path(self) -> None:
        artifact = RemoteArtifact(ArtifactKind.CRITIQUE, "Nova", "1", "10", "codigo")
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            canonical = root / "Criticas"
            variant = root / "Críticas"
            canonical.mkdir()
            variant.mkdir()
            (canonical / "Duplicada.groovy").write_text("a", encoding="utf-8")
            (variant / "Duplicada.groovy").write_text("b", encoding="utf-8")
            synchronizer = Synchronizer(
                FakeApi({ArtifactKind.CRITIQUE: [artifact]}),
                root,
                BackupStore(root / ".test-backups"),  # type: ignore[arg-type]
            )
            changes = synchronizer.analyze([ArtifactKind.CRITIQUE])

            with self.assertRaisesRegex(ValueError, "arquivos diferentes"):
                synchronizer.apply(changes)

            self.assertTrue(canonical.exists())
            self.assertTrue(variant.exists())
            self.assertFalse((canonical / "1_Nova").exists())

    def test_refuses_conflicts_between_multiple_variants_before_renaming_any_folder(self) -> None:
        artifact = RemoteArtifact(ArtifactKind.REPORT, "Novo", "1", "10", "jrxml")
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            first = root / "Relatórios"
            second = root / "RELATORIOS"
            first.mkdir()
            second.mkdir()
            (first / "Duplicado.jrxml").write_text("a", encoding="utf-8")
            (second / "Duplicado.jrxml").write_text("b", encoding="utf-8")
            synchronizer = Synchronizer(
                FakeApi({ArtifactKind.REPORT: [artifact]}),
                root,
                BackupStore(root / ".test-backups"),  # type: ignore[arg-type]
            )
            changes = synchronizer.analyze([ArtifactKind.REPORT])

            with self.assertRaisesRegex(ValueError, "arquivos diferentes"):
                synchronizer.apply(changes)

            self.assertTrue(first.exists())
            self.assertTrue(second.exists())
            self.assertFalse((root / "Relatorios").exists())

    def test_creates_folder_with_the_complete_bundle(self) -> None:
        artifact = RemoteArtifact(
            ArtifactKind.JOB, "Completo", "1", "10", "codigo",
            metadata={"id": "1", "revisao": "10"}, parameters=[{"nome": "p"}], history=[{"versao": "1.0"}],
        )
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            synchronizer = Synchronizer(
                FakeApi({ArtifactKind.JOB: [artifact]}), root, BackupStore(root / ".test-backups")  # type: ignore[arg-type]
            )
            changes = synchronizer.analyze([ArtifactKind.JOB])
            folder = root / "Scripts" / "1_Completo"
            self.assertEqual(ChangeKind.CREATE, changes[0].status)
            self.assertEqual(folder, changes[0].path)
            self.assertEqual(
                {"codigo.groovy", "metadados.json", "parametros.json", "historico.json"},
                {path.name for path, _text in changes[0].writes},
            )
            self.assertEqual(1, synchronizer.apply(changes))
            self.assertEqual("codigo", (folder / "codigo.groovy").read_text(encoding="utf-8"))
            self.assertEqual({"id": "1", "revisao": "10"}, json.loads((folder / "metadados.json").read_text(encoding="utf-8")))
            self.assertEqual([{"nome": "p"}], json.loads((folder / "parametros.json").read_text(encoding="utf-8")))
            self.assertEqual([{"versao": "1.0"}], json.loads((folder / "historico.json").read_text(encoding="utf-8")))

    def test_unavailable_details_are_not_written(self) -> None:
        artifact = RemoteArtifact(ArtifactKind.REPORT, "Sem detalhes", "1", "10", "<jasperReport/>")
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            synchronizer = Synchronizer(
                FakeApi({ArtifactKind.REPORT: [artifact]}), root, BackupStore(root / ".test-backups")  # type: ignore[arg-type]
            )
            synchronizer.apply(synchronizer.analyze([ArtifactKind.REPORT]))
            folder = root / "Relatorios" / "1_Sem detalhes"
            self.assertEqual(["relatorio.jrxml"], sorted(item.name for item in folder.iterdir()))

    def test_empty_but_present_details_are_written(self) -> None:
        artifact = RemoteArtifact(
            ArtifactKind.JOB, "Vazios", "1", "10", "codigo", metadata={}, parameters=[], history=[]
        )
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            changes = Synchronizer(
                FakeApi({ArtifactKind.JOB: [artifact]}), root  # type: ignore[arg-type]
            ).analyze([ArtifactKind.JOB])
            self.assertEqual(4, len(changes[0].writes))

    def test_updates_only_the_files_that_differ(self) -> None:
        artifact = RemoteArtifact(
            ArtifactKind.JOB, "Script", "1", "11", "igual",
            metadata={"id": "1", "revisao": "11"}, parameters=[], history=[],
        )
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            folder = root / "Scripts" / "1_Script"
            folder.mkdir(parents=True)
            (folder / "codigo.groovy").write_text("igual", encoding="utf-8")
            (folder / "metadados.json").write_text('{"id": "1", "revisao": "10"}', encoding="utf-8")
            (folder / "parametros.json").write_text("[]\n", encoding="utf-8")
            (folder / "historico.json").write_text("[]\n", encoding="utf-8")
            changes = Synchronizer(
                FakeApi({ArtifactKind.JOB: [artifact]}), root  # type: ignore[arg-type]
            ).analyze([ArtifactKind.JOB])
            self.assertEqual(ChangeKind.UPDATE, changes[0].status)
            self.assertEqual([folder / "metadados.json"], [path for path, _text in changes[0].writes])

    def test_finds_folder_renamed_manually_through_metadata_id(self) -> None:
        artifact = RemoteArtifact(ArtifactKind.JOB, "Titulo", "7", "10", "novo")
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            manual = root / "Scripts" / "meu script favorito"
            manual.mkdir(parents=True)
            (manual / "codigo.groovy").write_text("novo", encoding="utf-8")
            (manual / "metadados.json").write_text('{"id": "7", "revisao": "10"}', encoding="utf-8")
            synchronizer = Synchronizer(
                FakeApi({ArtifactKind.JOB: [artifact]}), root, BackupStore(root / ".test-backups")  # type: ignore[arg-type]
            )
            changes = synchronizer.analyze([ArtifactKind.JOB])
            folder = root / "Scripts" / "7_Titulo"
            self.assertEqual(ChangeKind.UPDATE, changes[0].status)
            self.assertEqual(folder, changes[0].path)
            self.assertEqual(((manual, folder),), changes[0].moves)
            synchronizer.apply(changes)
            self.assertFalse(manual.exists())
            self.assertEqual("novo", (folder / "codigo.groovy").read_text(encoding="utf-8"))

    def test_renames_folder_to_the_new_remote_title_with_a_note(self) -> None:
        artifact = RemoteArtifact(ArtifactKind.COMPONENT, "Titulo Novo", "3", "10", "igual")
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            old = root / "Componentes" / "3_Titulo Antigo"
            old.mkdir(parents=True)
            (old / "codigo.groovy").write_text("igual", encoding="utf-8")
            synchronizer = Synchronizer(
                FakeApi({ArtifactKind.COMPONENT: [artifact]}), root, BackupStore(root / ".test-backups")  # type: ignore[arg-type]
            )
            changes = synchronizer.analyze([ArtifactKind.COMPONENT])
            new = root / "Componentes" / "3_Titulo Novo"
            self.assertEqual(ChangeKind.UPDATE, changes[0].status)
            self.assertEqual(((old, new),), changes[0].moves)
            self.assertIn('"3_Titulo Antigo" será renomeada para "3_Titulo Novo"', changes[0].message)
            synchronizer.apply(changes)
            self.assertFalse(old.exists())
            self.assertEqual("igual", (new / "codigo.groovy").read_text(encoding="utf-8"))

    def test_reports_conflict_when_id_is_linked_to_two_folders(self) -> None:
        artifact = RemoteArtifact(ArtifactKind.JOB, "Titulo", "1", "10", "codigo")
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            for name in ("1_Titulo", "1_Copia"):
                folder = root / "Scripts" / name
                folder.mkdir(parents=True)
                (folder / "codigo.groovy").write_text("codigo", encoding="utf-8")
            changes = Synchronizer(
                FakeApi({ArtifactKind.JOB: [artifact]}), root  # type: ignore[arg-type]
            ).analyze([ArtifactKind.JOB])
            self.assertEqual(ChangeKind.CONFLICT, changes[0].status)
            self.assertIn("mais de uma pasta", changes[0].message)
            self.assertIn("Scripts/1_Copia", changes[0].message)
            self.assertIn("Scripts/1_Titulo", changes[0].message)

    def test_non_numeric_id_is_a_conflict(self) -> None:
        artifact = RemoteArtifact(ArtifactKind.JOB, "Titulo", "abc", "10", "codigo")
        with tempfile.TemporaryDirectory() as directory:
            changes = Synchronizer(
                FakeApi({ArtifactKind.JOB: [artifact]}), Path(directory)  # type: ignore[arg-type]
            ).analyze([ArtifactKind.JOB])
        self.assertEqual(ChangeKind.CONFLICT, changes[0].status)
        self.assertIsNone(changes[0].path)
        self.assertIn("ID numérico", changes[0].message)

    def test_loose_file_next_to_existing_folder_is_ignored_when_folder_is_linked_by_id(self) -> None:
        artifact = RemoteArtifact(ArtifactKind.JOB, "Script", "1", "10", "codigo")
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            folder = root / "Scripts" / "1_Script"
            folder.mkdir(parents=True)
            (folder / "codigo.groovy").write_text("codigo", encoding="utf-8")
            (root / "Script.groovy").write_text("solto", encoding="utf-8")
            changes = Synchronizer(
                FakeApi({ArtifactKind.JOB: [artifact]}), root  # type: ignore[arg-type]
            ).analyze([ArtifactKind.JOB])
            self.assertEqual(ChangeKind.UNCHANGED, changes[0].status)
            self.assertEqual(folder, changes[0].path)


if __name__ == "__main__":
    unittest.main()
