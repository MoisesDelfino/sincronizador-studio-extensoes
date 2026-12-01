from __future__ import annotations

import json
import tempfile
import threading
import unittest
import urllib.request
from http.server import ThreadingHTTPServer
from pathlib import Path
from unittest.mock import patch

from tools.studio_sync.backup import BackupStore
from tools.studio_sync.models import ArtifactKind, ChangeKind, RemoteArtifact
from tools.studio_sync.sync import Synchronizer
from tools.studio_sync.web import AppState, Handler

META = {"id": "1", "revisao": "5", "titulo": "Script"}
PARAMS = [{"nome": "a"}]
HISTORY = [{"revisao": "5"}]


class Api:
    """Studio com a revisão atual e o código/parâmetros da revisão 4 (a base das pastas de teste)."""

    def __init__(self, artifact: RemoteArtifact, base_code: str = "codigo", base_params: list | None = None) -> None:
        self.artifact = artifact
        self.base_code = base_code
        self.base_params = PARAMS if base_params is None else base_params

    def fetch_revision_source(self, kind, script_id, revision_id):
        return self.base_code

    def fetch_revision_parameters(self, kind, script_id, revision_id):
        return self.base_params

    def fetch_artifact(self, kind, summary):
        return self.artifact

    def fetch_artifact_details(self, artifact):
        return artifact


class UpdateMessageTest(unittest.TestCase):
    def setUp(self) -> None:
        self.temporary = tempfile.TemporaryDirectory()
        self.addCleanup(self.temporary.cleanup)
        self.root = Path(self.temporary.name) / "repo"
        self.folder = self.root / "Scripts" / "1_Script"
        self.folder.mkdir(parents=True)

    def write(self, **files: object) -> None:
        for name, value in files.items():
            text = value if isinstance(value, str) else json.dumps(value, indent=2, ensure_ascii=False) + "\n"
            (self.folder / name).write_text(text, encoding="utf-8")

    def analyze(self, base_code: str = "codigo", base_params: list | None = None, root: Path | None = None, **remote):
        defaults = dict(metadata=META, parameters=PARAMS, history=HISTORY)
        artifact = RemoteArtifact(ArtifactKind.JOB, "Script", "1", "5", remote.pop("code", "codigo"), **{**defaults, **remote})
        sync = Synchronizer(Api(artifact, base_code, base_params), root or self.root, BackupStore(Path(self.temporary.name) / "b"))  # type: ignore[arg-type]
        return sync.analyze_summaries([(ArtifactKind.JOB, {"titulo": "Script"})])[0]

    def test_says_the_code_changed_in_the_studio(self) -> None:
        # local igual à base (revisão 4); o Studio mudou o código na revisão 5
        self.write(**{"codigo.groovy": "antigo", "metadados.json": {**META, "revisao": "4"},
                      "parametros.json": PARAMS, "historico.json": HISTORY})
        change = self.analyze(code="novo", base_code="antigo")
        self.assertEqual(change.status, ChangeKind.UPDATE)
        self.assertEqual(change.message, "Será atualizado: código e metadados.")

    def test_lists_only_the_parts_that_differ(self) -> None:
        self.write(**{"codigo.groovy": "codigo", "metadados.json": {**META, "revisao": "4"},
                      "parametros.json": [{"nome": "a", "descricao": "velha"}], "historico.json": HISTORY})
        change = self.analyze(base_params=[{"nome": "a", "descricao": "velha"}])
        self.assertEqual(change.status, ChangeKind.UPDATE)
        self.assertEqual(change.message, "Será atualizado: metadados e parâmetros.")

    def test_names_a_single_part(self) -> None:
        self.write(**{"codigo.groovy": "codigo", "metadados.json": META, "parametros.json": PARAMS,
                      "historico.json": [{"revisao": "4"}]})
        change = self.analyze()
        self.assertEqual(change.message, "Será atualizado: histórico.")

    def test_migration_says_what_is_written_besides_the_move(self) -> None:
        for path in self.folder.parent.iterdir():
            for child in path.iterdir():
                child.unlink()
            path.rmdir()
        (self.root / "Script.groovy").write_text("codigo", encoding="utf-8")
        change = self.analyze()
        self.assertEqual(change.status, ChangeKind.UPDATE)
        self.assertIn("será movido para", change.message)
        self.assertIn("Será atualizado: metadados, parâmetros e histórico.", change.message)

    def test_new_and_unchanged_items_have_no_update_note(self) -> None:
        empty = Path(self.temporary.name) / "vazio"
        empty.mkdir()
        created = self.analyze(root=empty)
        self.assertEqual(created.status, ChangeKind.CREATE)
        self.assertNotIn("Será atualizado", created.message)
        self.write(**{"codigo.groovy": "codigo", "metadados.json": META, "parametros.json": PARAMS, "historico.json": HISTORY})
        unchanged = self.analyze()
        self.assertEqual(unchanged.status, ChangeKind.UNCHANGED)
        self.assertEqual(unchanged.message, "")

    def test_changes_list_exposes_the_relative_path(self) -> None:
        self.write(**{"codigo.groovy": "codigo", "metadados.json": {**META, "revisao": "4"}})
        change = self.analyze()
        state = AppState()
        state.root = self.root
        state.summaries = [(ArtifactKind.JOB, {})]
        state.changes = [change]
        server = ThreadingHTTPServer(("127.0.0.1", 0), Handler)
        threading.Thread(target=server.serve_forever, daemon=True).start()
        self.addCleanup(server.server_close)
        self.addCleanup(server.shutdown)
        with patch("tools.studio_sync.web.STATE", state):
            rows = json.loads(urllib.request.urlopen(f"http://127.0.0.1:{server.server_port}/api/changes").read())
        self.assertEqual(rows[0]["relativePath"], "Scripts/1_Script")
        self.assertTrue(rows[0]["path"].startswith(str(self.root)))


if __name__ == "__main__":
    unittest.main()
