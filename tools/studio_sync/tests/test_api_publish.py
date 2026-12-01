from __future__ import annotations

import json
import tempfile
import unittest
from pathlib import Path

from tools.studio_sync.api import PublishError, SCRIPTS_BASE, REPORTS_BASE, REPORTS_ORIGIN, SessionExpiredError, StudioApi, StudioApiError
from tools.studio_sync.cache import ArtifactCache
from tools.studio_sync.models import ArtifactKind, SessionCredentials


class Response:
    def __init__(self, data: object = None, status: int = 200, text: str = "") -> None:
        self.data = data
        self.status_code = status
        self.text = text or (json.dumps(data) if data is not None else "")
        self.content = self.text.encode()

    def json(self) -> object:
        if self.data is None:
            raise ValueError("sem JSON")
        return self.data

    def raise_for_status(self) -> None:
        if self.status_code >= 400:
            import requests
            raise requests.HTTPError(f"HTTP {self.status_code}")


class Session:
    def __init__(self, *responses: Response) -> None:
        self.headers: dict[str, str] = {}
        self.responses = list(responses)
        self.calls: list[tuple[str, str, dict]] = []

    def request(self, method: str, url: str, **kwargs: object) -> Response:
        self.calls.append((method, url, kwargs))
        return self.responses.pop(0)

    def get(self, url: str, **kwargs: object) -> Response:
        return self.request("GET", url, **kwargs)


class PublishApiTest(unittest.TestCase):
    def api(self, *responses: Response) -> tuple[StudioApi, Session]:
        session = Session(*responses)
        cache = ArtifactCache(Path(tempfile.mkdtemp()))
        return StudioApi(SessionCredentials("t", "c"), session=session, cache=cache), session  # type: ignore[arg-type]

    def test_open_script_draft(self) -> None:
        api, session = self.api(Response({"id": "d1", "revisao": {"id": "5"}}))
        self.assertEqual(api.open_draft(ArtifactKind.JOB, "10")["id"], "d1")
        method, url, kwargs = session.calls[0]
        self.assertEqual((method, url), ("POST", f"{SCRIPTS_BASE}/scripts/10/acoes/rascunho"))
        self.assertEqual(kwargs["headers"]["Content-Type"], "application/json")

    def test_open_report_draft_uses_report_origin_and_requires_component(self) -> None:
        api, session = self.api(Response({"id": "d1", "componentePrincipal": {"id": "c9"}}))
        api.open_draft(ArtifactKind.REPORT, "10")
        self.assertEqual(session.calls[0][2]["headers"]["Origin"], REPORTS_ORIGIN)
        api, _ = self.api(Response({"id": "d1"}))
        with self.assertRaisesRegex(StudioApiError, "componente principal"):
            api.open_draft(ArtifactKind.REPORT, "10")

    def test_save_script_source_sends_raw_code_and_returns_the_echo(self) -> None:
        api, session = self.api(Response({"codigoFonte": "codigo"}))
        self.assertEqual(api.save_draft_source(ArtifactKind.JOB, {"id": "d1"}, "codigo"), "codigo")
        method, url, kwargs = session.calls[0]
        self.assertEqual((method, url), ("PUT", f"{SCRIPTS_BASE}/rascunhos/d1/fonte"))
        self.assertEqual(kwargs["data"], b"codigo")
        self.assertEqual(kwargs["headers"]["Content-Type"], "application/json;charset=UTF-8")

    def test_save_report_source_sends_multipart_to_main_component(self) -> None:
        api, session = self.api(Response({}))
        draft = {"id": "d1", "componentePrincipal": {"id": "c9"}}
        self.assertIsNone(api.save_draft_source(ArtifactKind.REPORT, draft, "<?xml?>"))
        _method, url, kwargs = session.calls[0]
        self.assertEqual(url, f"{REPORTS_BASE}/rascunhos/d1/componentes/c9/acoes/atualizar-definicao")
        self.assertEqual(kwargs["files"]["report"][0], "relatorio.jrxml")
        self.assertNotIn("Content-Type", kwargs["headers"])

    def test_script_compile_error_arrives_with_http_200(self) -> None:
        api, _ = self.api(Response({"error": True, "consoleText": "Falhou.", "errors": [
            {"lineNumber": 3, "columnNumber": 7, "message": "símbolo"}]}))
        with self.assertRaisesRegex(PublishError, "Falhou. linha 3, coluna 7: símbolo"):
            api.publish_draft(ArtifactKind.JOB, "d1")

    def test_validation_rejection_becomes_publish_error_with_server_message(self) -> None:
        api, _ = self.api(Response({"erros": [{"mensagem": "Inconsistência X"}]}, status=400))
        with self.assertRaisesRegex(PublishError, "Inconsistência X"):
            api.publish_draft(ArtifactKind.REPORT, "d1")

    def test_publish_returns_version(self) -> None:
        api, session = self.api(Response({"versao": "2.1"}))
        self.assertEqual(api.publish_draft(ArtifactKind.JOB, "d1")["versao"], "2.1")
        self.assertEqual(session.calls[0][1], f"{SCRIPTS_BASE}/rascunhos/d1/acoes/publicar")

    def test_authorization_failure_is_session_expiry_and_server_error_is_not_retried(self) -> None:
        api, _ = self.api(Response({}, status=401))
        with self.assertRaises(SessionExpiredError):
            api.publish_draft(ArtifactKind.JOB, "d1")
        api, session = self.api(Response({}, status=500), Response({}))
        with self.assertRaises(StudioApiError):
            api.publish_draft(ArtifactKind.JOB, "d1")
        self.assertEqual(len(session.calls), 1)

    def test_discard_uses_delete(self) -> None:
        api, session = self.api(Response({}), Response({}))
        api.discard_draft(ArtifactKind.JOB, "d1")
        api.discard_draft(ArtifactKind.REPORT, "d2")
        self.assertEqual([call[:2] for call in session.calls], [
            ("DELETE", f"{SCRIPTS_BASE}/rascunhos/d1"), ("DELETE", f"{REPORTS_BASE}/rascunhos/d2")])

    def test_current_revision_reads_the_extension_detail(self) -> None:
        api, session = self.api(Response({"referencia": {"id": "10", "revisao": "77"}}))
        self.assertEqual(api.current_revision(ArtifactKind.JOB, "10"), "77")
        self.assertTrue(session.calls[0][1].endswith("/extensao/SCRIPT/10"))


if __name__ == "__main__":
    unittest.main()
