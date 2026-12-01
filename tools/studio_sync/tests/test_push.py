from __future__ import annotations

import json
import tempfile
import unittest
from dataclasses import replace
from pathlib import Path

from tools.studio_sync.api import PublishError, SessionExpiredError
from tools.studio_sync.backup import BackupStore
from tools.studio_sync.models import ArtifactKind, ChangeKind, RemoteArtifact, SyncChange
from tools.studio_sync.sync import PushResult, Synchronizer


class FakeStudio:
    def __init__(self, revision: str = "5", published_revision: str = "6") -> None:
        self.revision = revision
        self.published_revision = published_revision
        self.draft: dict = {"id": "d1", "revisao": {"id": revision}}
        self.draft_code: str | None = None
        self.saved: list[str] = []
        self.discarded: list[str] = []
        self.published: list[str] = []
        self.publish_error: Exception | None = None
        self.echo: str | None = None  # força o código "confirmado" pelo Studio
        self.report_download = ""
        self.with_details = False

    def fetch_artifact_details(self, artifact):
        if not self.with_details:
            return artifact
        return replace(
            artifact,
            metadata={"id": artifact.script_id, "revisao": artifact.revision_id, "titulo": artifact.title},
            parameters=[{"nome": "p"}],
            history=[{"revisao": artifact.revision_id}],
        )

    def current_revision(self, kind, script_id):
        return self.revision

    def open_draft(self, kind, artifact_id):
        return self.draft

    def draft_source(self, kind, draft):
        return self.draft_code

    def save_draft_source(self, kind, draft, source):
        self.saved.append(source)
        return self.echo if self.echo is not None else (None if kind is ArtifactKind.REPORT else source)

    def publish_draft(self, kind, draft_id):
        if self.publish_error:
            raise self.publish_error
        self.published.append(draft_id)
        self.revision = self.published_revision
        return {"versao": "3.0"}

    def discard_draft(self, kind, draft_id):
        self.discarded.append(draft_id)

    def download_report(self, report_id, title=""):
        return self.report_download


class PushTest(unittest.TestCase):
    def setUp(self) -> None:
        self.temporary = tempfile.TemporaryDirectory()
        self.addCleanup(self.temporary.cleanup)
        self.root = Path(self.temporary.name) / "repo"
        self.root.mkdir()
        self.studio = FakeStudio()
        self.sync = Synchronizer(self.studio, self.root, BackupStore(Path(self.temporary.name) / "b"))  # type: ignore[arg-type]
        self.sync.revision_poll_delay = 0

    def folder(self, kind=ArtifactKind.JOB) -> Path:
        return self.root / kind.directory / "1_Script"

    def change(self, kind=ArtifactKind.JOB, local="editado", remote="original") -> SyncChange:
        folder = self.folder(kind)
        folder.mkdir(parents=True, exist_ok=True)
        (folder / kind.source_filename).write_text(local, encoding="utf-8")
        (folder / "metadados.json").write_text(json.dumps({"id": "1", "revisao": "5"}), encoding="utf-8")
        artifact = RemoteArtifact(kind, "Script", "1", "5", remote)
        return SyncChange(ChangeKind.PUSH, artifact, folder, local_source=local)

    def push(self, change, overwrite=()):
        return self.sync.push([change], overwrite)[0]

    def metadata(self, kind=ArtifactKind.JOB) -> dict:
        return json.loads((self.folder(kind) / "metadados.json").read_text(encoding="utf-8"))

    def base(self, kind=ArtifactKind.JOB) -> str:
        return self.metadata(kind)["revisao"]

    def code(self, kind=ArtifactKind.JOB) -> str:
        return (self.folder(kind) / kind.source_filename).read_text(encoding="utf-8")

    def test_publishes_and_moves_the_base_to_the_new_revision(self) -> None:
        self.studio.with_details = True
        result = self.push(self.change())
        self.assertEqual(result.outcome, PushResult.PUBLISHED)
        self.assertIn("versão 3.0", result.message)
        self.assertEqual(self.studio.saved, ["editado"])
        self.assertEqual(self.studio.published, ["d1"])
        self.assertEqual(self.base(), "6")
        self.assertEqual(result.new_revision, "6")
        self.assertEqual(self.code(), "editado")
        folder = self.folder()
        self.assertEqual(json.loads((folder / "parametros.json").read_text(encoding="utf-8")), [{"nome": "p"}])
        self.assertEqual(json.loads((folder / "historico.json").read_text(encoding="utf-8")), [{"revisao": "6"}])

    def test_publishes_without_details_api_keeps_folder_metadata(self) -> None:
        result = self.push(self.change())
        self.assertEqual(result.outcome, PushResult.PUBLISHED)
        self.assertEqual(self.code(), "editado")
        self.assertEqual(self.base(), "5")
        self.assertFalse((self.folder() / "parametros.json").exists())

    def test_ignores_items_that_are_not_push(self) -> None:
        change = self.change()
        other = SyncChange(ChangeKind.UPDATE, change.artifact, change.path)
        self.assertEqual(self.sync.push([other]), [])

    def test_blocks_when_local_file_changed_after_analysis(self) -> None:
        change = self.change()
        (change.path / "codigo.groovy").write_text("mexeu de novo", encoding="utf-8")
        result = self.push(change)
        self.assertEqual(result.outcome, PushResult.BLOCKED)
        self.assertEqual(self.studio.published, [])

    def test_blocks_when_studio_got_a_new_revision(self) -> None:
        self.studio.revision = "9"
        result = self.push(self.change())
        self.assertEqual(result.outcome, PushResult.BLOCKED)
        self.assertIn("nova revisão", result.message)
        self.assertEqual(self.studio.saved, [])

    def test_blocks_when_personal_draft_is_on_another_revision(self) -> None:
        self.studio.draft = {"id": "d1", "revisao": {"id": "4"}}
        result = self.push(self.change())
        self.assertEqual(result.outcome, PushResult.BLOCKED)
        self.assertIn("revisão 4", result.message)

    def test_asks_before_replacing_a_different_personal_draft(self) -> None:
        self.studio.draft_code = "trabalho em andamento"
        change = self.change()
        result = self.push(change)
        self.assertEqual(result.outcome, PushResult.NEEDS_CONFIRMATION)
        self.assertEqual(self.studio.saved, [])
        self.assertEqual(self.push(change, overwrite={"1"}).outcome, PushResult.PUBLISHED)
        self.assertEqual(self.studio.saved, ["editado"])

    def test_draft_equal_to_published_or_local_is_not_dirty(self) -> None:
        for code in ("original", "editado", ""):
            self.studio = FakeStudio()
            self.sync.api = self.studio  # type: ignore[assignment]
            self.studio.draft_code = code
            self.assertEqual(self.push(self.change()).outcome, PushResult.PUBLISHED, code)
        # rascunho já com o código local: não regrava
        self.studio = FakeStudio()
        self.sync.api = self.studio  # type: ignore[assignment]
        self.studio.draft_code = "editado"
        self.push(self.change())
        self.assertEqual(self.studio.saved, [])

    def test_rejected_publication_discards_the_draft_and_keeps_the_file(self) -> None:
        self.studio.publish_error = PublishError("linha 3, coluna 1: erro de compilação")
        change = self.change()
        result = self.push(change)
        self.assertEqual(result.outcome, PushResult.ERROR)
        self.assertIn("erro de compilação", result.message)
        self.assertEqual(self.studio.discarded, ["d1"])
        self.assertEqual(self.code(), "editado")
        self.assertEqual(self.base(), "5")

    def test_unconfirmed_content_discards_the_draft(self) -> None:
        self.studio.echo = "outra coisa"
        result = self.push(self.change())
        self.assertEqual(result.outcome, PushResult.ERROR)
        self.assertEqual(self.studio.discarded, ["d1"])
        self.assertEqual(self.studio.published, [])

    def test_revision_not_yet_visible_keeps_the_old_base(self) -> None:
        self.studio.published_revision = "5"
        result = self.push(self.change())
        self.assertEqual(result.outcome, PushResult.PUBLISHED)
        self.assertIn("analise novamente", result.message)
        self.assertEqual(self.base(), "5")

    def test_report_takes_the_jrxml_reformatted_by_the_studio(self) -> None:
        self.studio.with_details = True
        self.studio.report_download = "<?xml version='1.0'?>\n<reformatado/>"
        change = self.change(ArtifactKind.REPORT, local="<?xml?><r/>", remote="<?xml?><orig/>")
        result = self.push(change)
        self.assertEqual(result.outcome, PushResult.PUBLISHED)
        self.assertIn("ajustou o JRXML", result.message)
        self.assertEqual(self.code(ArtifactKind.REPORT), self.studio.report_download)
        self.assertTrue((change.path / "relatorio.jrxml").is_file())
        self.assertEqual(self.base(ArtifactKind.REPORT), "6")

    def test_session_expiry_propagates(self) -> None:
        self.studio.publish_error = SessionExpiredError("expirou")
        with self.assertRaises(SessionExpiredError):
            self.push(self.change())

    def test_cancellation_stops_before_publishing(self) -> None:
        with self.assertRaises(RuntimeError):
            self.sync.push([self.change()], cancelled=lambda: True)
        self.assertEqual(self.studio.published, [])


if __name__ == "__main__":
    unittest.main()
