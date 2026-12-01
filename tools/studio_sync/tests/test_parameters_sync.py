from __future__ import annotations

import json
import tempfile
import unittest
from pathlib import Path

from tools.studio_sync.api import StudioApiError
from tools.studio_sync.backup import BackupStore
from tools.studio_sync.models import ArtifactKind, ChangeKind, RemoteArtifact
from tools.studio_sync.sync import PushResult, Synchronizer


def param(name: str, order: int = 65535, **extra) -> dict:
    return {"nome": name, "tipo": {"value": 1}, "ordem": order, **extra}


BASE = [param("a")]
STUDIO_NOVO = [param("a"), param("studio", 131070)]
LOCAL = [param("a"), param("local", 131070)]


class FakeStudio:
    def __init__(self, current: RemoteArtifact, history: dict, parameter_history: dict) -> None:
        self.current = current
        self.history = history
        self.parameter_history = parameter_history
        self.draft = {"id": "d1", "revisao": {"id": current.revision_id}, "version": None}
        self.draft_params: list = [dict(item, id=f"id-{item['nome']}") for item in current.parameters or []]
        self.draft_code: str | None = None
        self.calls: list[tuple] = []

    def fetch_artifact(self, kind, summary):
        return self.current

    def fetch_artifact_details(self, artifact):
        return artifact

    def fetch_revision_source(self, kind, script_id, revision_id):
        return self.history.get(revision_id)

    def fetch_revision_parameters(self, kind, script_id, revision_id):
        value = self.parameter_history.get(revision_id)
        if isinstance(value, Exception):
            raise value
        return value

    def current_revision(self, kind, script_id):
        return self.current.revision_id if not self.calls else "9"

    def open_draft(self, kind, artifact_id):
        return self.draft

    def draft_source(self, kind, draft):
        return self.draft_code

    def save_draft_source(self, kind, draft, source):
        self.calls.append(("code", source))
        return source

    def draft_parameters(self, draft_id):
        return self.draft_params

    def save_draft_parameter(self, draft_id, parameter_id, body):
        self.calls.append(("save", parameter_id, body["nome"]))
        return {}

    def delete_draft_parameter(self, draft_id, parameter_id):
        self.calls.append(("delete", parameter_id))

    def publish_draft(self, kind, draft_id):
        self.calls.append(("publish",))
        return {"versao": "2.0"}

    def discard_draft(self, kind, draft_id):
        self.calls.append(("discard",))


class ParametersSyncTest(unittest.TestCase):
    def setUp(self) -> None:
        self.temporary = tempfile.TemporaryDirectory()
        self.addCleanup(self.temporary.cleanup)
        self.root = Path(self.temporary.name) / "repo"
        self.folder = self.root / "Scripts" / "1_Script"
        self.folder.mkdir(parents=True)
        self.backups = BackupStore(Path(self.temporary.name) / "backups")

    def analyze(self, *, local_code="codigo", local_params=None, remote_code="codigo", remote_rev="5",
                remote_params=BASE, history=None, parameter_history=None, base="5", raw_params=None):
        (self.folder / "codigo.groovy").write_text(local_code, encoding="utf-8")
        (self.folder / "metadados.json").write_text(json.dumps({"id": "1", "revisao": base}), encoding="utf-8")
        if raw_params is not None:
            (self.folder / "parametros.json").write_text(raw_params, encoding="utf-8")
        elif local_params is not None:
            (self.folder / "parametros.json").write_text(json.dumps(local_params), encoding="utf-8")
        current = RemoteArtifact(ArtifactKind.JOB, "Script", "1", remote_rev, remote_code, None, remote_params, None)
        self.studio = FakeStudio(current, history or {}, parameter_history or {})
        self.sync = Synchronizer(self.studio, self.root, self.backups)  # type: ignore[arg-type]
        self.sync.revision_poll_delay = 0
        return self.sync.analyze_summaries([(ArtifactKind.JOB, {"titulo": "Script"})])[0]

    def test_only_parameters_changed_locally_is_push_without_the_code(self) -> None:
        change = self.analyze(local_params=LOCAL)
        self.assertEqual(change.status, ChangeKind.PUSH)
        self.assertFalse(change.push_source)
        self.assertEqual(change.local_parameters, LOCAL)
        self.assertIn("Parâmetros alterados localmente", change.message)

    def test_code_and_parameters_changed_locally(self) -> None:
        change = self.analyze(local_code="editado", local_params=LOCAL)
        self.assertEqual(change.status, ChangeKind.PUSH)
        self.assertTrue(change.push_source)
        self.assertIn("Código e parâmetros", change.message)

    def test_only_code_changed_does_not_send_parameters(self) -> None:
        change = self.analyze(local_code="editado", local_params=BASE)
        self.assertEqual(change.status, ChangeKind.PUSH)
        self.assertIsNone(change.local_parameters)

    def test_parameters_changed_only_in_studio_is_a_download(self) -> None:
        change = self.analyze(local_params=BASE, remote_rev="6", remote_params=STUDIO_NOVO,
                              history={"5": "codigo"}, parameter_history={"5": BASE})
        self.assertEqual(change.status, ChangeKind.UPDATE)

    def test_parameters_changed_on_both_sides_is_a_conflict(self) -> None:
        change = self.analyze(local_params=LOCAL, remote_rev="6", remote_params=STUDIO_NOVO,
                              history={"5": "codigo"}, parameter_history={"5": BASE})
        self.assertEqual(change.status, ChangeKind.CONFLICT)
        self.assertIn("Os parâmetros foram alterados localmente e também no Studio", change.message)

    def test_unavailable_base_parameters_is_a_conflict(self) -> None:
        for history in ({}, {"5": StudioApiError("falhou")}):
            change = self.analyze(local_params=LOCAL, remote_rev="6", remote_params=STUDIO_NOVO,
                                  history={"5": "codigo"}, parameter_history=history)
            self.assertEqual(change.status, ChangeKind.CONFLICT)
            self.assertIn("Os parâmetros local difere do Studio", change.message)

    def test_invalid_parametros_json_is_a_conflict(self) -> None:
        for raw in ("{", '[{"descricao": "sem nome"}]', '[{"nome": "a"}, {"nome": "a"}]', '{"nome": "a"}'):
            change = self.analyze(raw_params=raw)
            self.assertEqual(change.status, ChangeKind.CONFLICT, raw)
            self.assertIn("parametros.json inválido", change.message)

    def test_artifact_without_parameters_ignores_the_local_file(self) -> None:
        change = self.analyze(local_params=LOCAL, remote_params=None)
        self.assertEqual(change.status, ChangeKind.UNCHANGED)

    # ---- publicação

    def push(self, change, overwrite=()):
        return self.sync.push([change], overwrite)[0]

    def test_push_applies_parameters_to_the_draft_and_publishes(self) -> None:
        change = self.analyze(local_params=LOCAL)
        result = self.push(change)
        self.assertEqual(result.outcome, PushResult.PUBLISHED, result.message)
        # só parâmetros: o código não é regravado; cria "local" e publica
        self.assertEqual(self.studio.calls, [("save", None, "local"), ("publish",)])

    def test_push_deletes_parameters_removed_locally(self) -> None:
        change = self.analyze(local_params=[], remote_params=[param("a"), param("b", 131070)])
        self.assertEqual(change.status, ChangeKind.PUSH)
        result = self.push(change)
        self.assertEqual(result.outcome, PushResult.PUBLISHED, result.message)
        self.assertEqual([call[0] for call in self.studio.calls], ["delete", "delete", "publish"])

    def test_push_with_code_and_parameters_saves_both(self) -> None:
        change = self.analyze(local_code="editado", local_params=LOCAL)
        self.studio.draft_code = ""
        result = self.push(change)
        self.assertEqual(result.outcome, PushResult.PUBLISHED, result.message)
        self.assertEqual([call[0] for call in self.studio.calls], ["code", "save", "publish"])

    def test_blocks_when_parametros_json_changed_after_analysis(self) -> None:
        change = self.analyze(local_params=LOCAL)
        (self.folder / "parametros.json").write_text(json.dumps([param("a"), param("outro", 131070)]), encoding="utf-8")
        result = self.push(change)
        self.assertEqual(result.outcome, PushResult.BLOCKED)
        self.assertEqual(self.studio.calls, [])

    def test_asks_before_replacing_a_draft_with_other_parameters(self) -> None:
        change = self.analyze(local_params=LOCAL)
        self.studio.draft_params = [dict(param("a"), id="x"), dict(param("trabalho", 131070), id="y")]
        result = self.push(change)
        self.assertEqual(result.outcome, PushResult.NEEDS_CONFIRMATION)
        self.assertEqual(self.studio.calls, [])
        self.assertEqual(self.push(change, {"1"}).outcome, PushResult.PUBLISHED)

    def test_new_dynamic_list_without_configuration_discards_the_draft(self) -> None:
        dynamic = param("lista", 131070, tipoOpcoesLista={"value": 2})
        change = self.analyze(local_params=[param("a"), dynamic])
        result = self.push(change)
        self.assertEqual(result.outcome, PushResult.ERROR)
        self.assertIn("lista dinâmica nova", result.message)
        self.assertIn(("discard",), self.studio.calls)
        self.assertNotIn(("publish",), self.studio.calls)


if __name__ == "__main__":
    unittest.main()
