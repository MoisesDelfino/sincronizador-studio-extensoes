from __future__ import annotations

import json
import tempfile
import unittest
from pathlib import Path

from tools.studio_sync.api import (
    EXTENSIONS_BASE,
    SCRIPTS_BASE,
    PublishError,
    SessionExpiredError,
    StudioApi,
    StudioApiError,
    artifact_metadata,
)
from tools.studio_sync.cache import ArtifactCache
from tools.studio_sync.models import ArtifactKind, RemoteArtifact, SessionCredentials


class Response:
    def __init__(self, data: object = None, status: int = 200) -> None:
        self.data = data
        self.status_code = status
        self.text = json.dumps(data) if data is not None else ""
        self.content = self.text.encode()
        self.headers: dict[str, str] = {}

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

    def post(self, url: str, **kwargs: object) -> Response:
        return self.request("POST", url, **kwargs)


DETAIL = {
    "titulo": "Arquivo GRRF",
    "natureza": "GRRF",
    "favorita": True,
    "referencia": {"id": "659532", "revisao": "14201570", "versao": 18},
    "propriedades": [
        {"chave": "identificadorPublico", "valor": "4d30c367"},
        {"chave": "tipoScript", "valor": "JOB"},
    ],
    "criadoPor": "abener.souza",
}


class DetailsTests(unittest.TestCase):
    def api(self, *responses: Response, directory: Path | None = None) -> tuple[StudioApi, Session]:
        session = Session(*responses)
        cache = ArtifactCache(directory or Path(tempfile.mkdtemp()))
        api = StudioApi(SessionCredentials("t", "c"), session=session, cache=cache)  # type: ignore[arg-type]
        api.retry_delay = 0
        return api, session

    def test_completa_script_com_metadados_parametros_e_historico(self) -> None:
        directory = Path(tempfile.mkdtemp())
        api, session = self.api(
            Response(DETAIL),
            Response({"codigoFonte": "println 'grrf'"}),
            Response({"parametros": [
                {"id": 1, "revisao": {"id": 14201570}, "nome": "dataInicial", "dadosUpload": {"url": "x"}}]}),
            Response({"content": [{"referencia": {"revisao": "14201570", "versao": 18}, "criadoPor": "thiago.julio"}],
                      "hasNext": True}),
            Response({"content": [{"referencia": {"revisao": "1", "versao": 1}, "criadoPor": "abener.souza"}],
                      "hasNext": False}),
            directory=directory,
        )
        summary = {"titulo": "Arquivo GRRF", "referencia": {"id": "659532", "revisao": "14201570"}}
        artifact = api.fetch_artifact_details(api.fetch_artifact(ArtifactKind.JOB, summary))

        self.assertEqual(5, len(session.calls))
        self.assertEqual("659532", artifact.metadata["id"])
        self.assertEqual("4d30c367", artifact.metadata["identificadorPublico"])
        self.assertEqual("JOB", artifact.metadata["propriedades"]["tipoScript"])
        self.assertNotIn("favorita", artifact.metadata)
        self.assertEqual([{"nome": "dataInicial"}], artifact.parameters)
        self.assertEqual(
            [
                {"versao": 18, "revisao": "14201570", "criadoEm": None, "criadoPor": "thiago.julio"},
                {"versao": 1, "revisao": "1", "criadoEm": None, "criadoPor": "abener.souza"},
            ],
            artifact.history,
        )
        self.assertTrue(session.calls[2][1].endswith("/revisoes/14201570/parametros/complete"))
        self.assertEqual(f"{EXTENSIONS_BASE}/revisao/SCRIPT", session.calls[3][1])
        self.assertEqual("id = '659532'", session.calls[3][2]["params"]["filter"])
        self.assertEqual("criadoEm desc", session.calls[3][2]["params"]["sort"])
        self.assertEqual("20", session.calls[3][2]["params"]["limit"])
        self.assertEqual("0", session.calls[3][2]["params"]["offset"])
        self.assertEqual("1", session.calls[4][2]["params"]["offset"])

        # Parâmetros são imutáveis por revisão e saem do cache na próxima análise.
        second_api, second = self.api(Response(DETAIL), Response({"content": [], "hasNext": False}), directory=directory)
        cached = second_api.fetch_artifact_details(artifact)
        self.assertEqual([{"nome": "dataInicial"}], cached.parameters)
        self.assertFalse(any("parametros" in call[1] for call in second.calls))

    def test_completa_relatorio_com_fonte_dinamica_e_sem_parametros(self) -> None:
        api, session = self.api(
            Response({
                "titulo": "Ficha Financeira",
                "referencia": {"id": "508194", "revisao": "9147978", "versao": 29},
                "propriedades": [
                    {"chave": "origemFonteDados", "valor": "DINAMICA_V2"},
                    {"chave": "identificadorScript", "valor": "6a6d8a69"},
                ],
            }),
            Response({"content": [], "hasNext": False}),
        )
        report = api.fetch_artifact_details(
            RemoteArtifact(ArtifactKind.REPORT, "Ficha Financeira", "508194", "9147978", "<jasperReport/>")
        )
        self.assertEqual(f"{EXTENSIONS_BASE}/extensao/RELATORIO/508194", session.calls[0][1])
        self.assertEqual(f"{EXTENSIONS_BASE}/revisao/RELATORIO", session.calls[1][1])
        self.assertEqual(
            {"origem": "DINAMICA_V2", "identificadorScript": "6a6d8a69", "chaveFonte": None},
            report.metadata["fonteDados"],
        )
        self.assertIsNone(report.parameters)
        self.assertEqual([], report.history)

    def test_falha_no_historico_nao_impede_os_demais_dados(self) -> None:
        api, _ = self.api(Response({"titulo": "Componente"}), Response({"inesperado": True}))
        component = api.fetch_artifact_details(
            RemoteArtifact(ArtifactKind.COMPONENT, "Componente", "1", "10", "codigo")
        )
        self.assertEqual("Componente", component.metadata["titulo"])
        self.assertIsNone(component.parameters)
        self.assertIsNone(component.history)

    def test_sessao_expirada_nos_detalhes_interrompe_a_analise(self) -> None:
        api, _ = self.api(Response({}, 401))
        with self.assertRaises(SessionExpiredError):
            api.fetch_artifact_details(RemoteArtifact(ArtifactKind.COMPONENT, "C", "1", "10", "codigo"))

    def test_optional_devolve_none_em_erro_e_propaga_sessao_expirada(self) -> None:
        def falha() -> None:
            raise StudioApiError("x")

        def expirada() -> None:
            raise SessionExpiredError("x")

        self.assertIsNone(StudioApi._optional(falha))
        self.assertEqual(3, StudioApi._optional(lambda: 3))
        with self.assertRaises(SessionExpiredError):
            StudioApi._optional(expirada)

    def test_detalhe_da_extensao_e_reaproveitado_uma_unica_vez(self) -> None:
        api, session = self.api(
            Response(DETAIL), Response({"codigoFonte": "c"}), Response([]), Response({"content": [], "hasNext": False}),
            Response(DETAIL),
        )
        summary = {"titulo": "A", "referencia": {"id": "659532", "revisao": "14201570"}}
        artifact = api.fetch_artifact(ArtifactKind.JOB, summary)
        api.fetch_artifact_details(artifact)
        self.assertEqual(4, len(session.calls))
        api._detail(ArtifactKind.JOB, "659532")
        self.assertEqual(5, len(session.calls))

    def test_historico_detecta_loop_de_paginacao(self) -> None:
        api, _ = self.api(
            Response({"content": [{"referencia": {}}], "hasNext": True}),
            Response({"content": [], "hasNext": True}),
        )
        self.assertEqual(1, len(api.history(ArtifactKind.JOB, "1")))

    def test_parametros_de_tipos_sem_parametros_ou_sem_revisao(self) -> None:
        api, session = self.api()
        self.assertIsNone(api.fetch_revision_parameters(ArtifactKind.COMPONENT, "1", "2"))
        self.assertIsNone(api.fetch_revision_parameters(ArtifactKind.CRITIQUE, "1", "2"))
        self.assertIsNone(api.fetch_revision_parameters(ArtifactKind.JOB, "1", ""))
        self.assertEqual([], session.calls)

    def test_parametros_de_fonte_dinamica_em_lista_pura_e_formato_invalido(self) -> None:
        api, _ = self.api(Response([{"id": 1, "nome": "a", "revisao": {}}]))
        self.assertEqual([{"nome": "a"}], api.fetch_revision_parameters(ArtifactKind.DYNAMIC_SOURCE, "1", "2"))
        api, _ = self.api(Response({"parametros": "x"}))
        with self.assertRaisesRegex(StudioApiError, "parâmetros do script"):
            api.fetch_revision_parameters(ArtifactKind.JOB, "1", "2")

    def test_metadados_de_artefato_sem_campos_opcionais(self) -> None:
        metadata = artifact_metadata(ArtifactKind.COMPONENT, {})
        self.assertEqual("", metadata["id"])
        self.assertEqual("COMPONENTE", metadata["tipo"])
        self.assertEqual([], metadata["tags"])
        self.assertEqual({}, metadata["propriedades"])
        self.assertIsNone(metadata["identificadorPublico"])
        self.assertNotIn("fonteDados", metadata)


class DraftParametersTests(unittest.TestCase):
    def api(self, *responses: Response) -> tuple[StudioApi, Session]:
        session = Session(*responses)
        cache = ArtifactCache(Path(tempfile.mkdtemp()))
        return StudioApi(SessionCredentials("t", "c"), session=session, cache=cache), session  # type: ignore[arg-type]

    def test_lista_parametros_do_rascunho(self) -> None:
        api, session = self.api(Response({"parametros": [{"id": 1, "nome": "a"}]}))
        self.assertEqual([{"id": 1, "nome": "a"}], api.draft_parameters("77"))
        self.assertEqual(f"{SCRIPTS_BASE}/rascunhos/77/parametros/complete", session.calls[0][1])

    def test_parametros_do_rascunho_em_formato_inesperado(self) -> None:
        api, _ = self.api(Response({"outro": 1}))
        with self.assertRaisesRegex(StudioApiError, "parâmetros do rascunho"):
            api.draft_parameters("77")

    def test_cria_com_post_e_altera_com_put(self) -> None:
        api, session = self.api(Response({"id": 9}), Response({"id": 3}))
        self.assertEqual({"id": 9}, api.save_draft_parameter("77", None, {"nome": "a"}))
        self.assertEqual({"id": 3}, api.save_draft_parameter("77", "3", {"nome": "a"}))
        self.assertEqual(("POST", f"{SCRIPTS_BASE}/rascunhos/77/parametros"), session.calls[0][:2])
        self.assertEqual({"nome": "a"}, session.calls[0][2]["json"])
        self.assertEqual(("PUT", f"{SCRIPTS_BASE}/rascunhos/77/parametros/3"), session.calls[1][:2])

    def test_remove_parametro(self) -> None:
        api, session = self.api(Response({}))
        api.delete_draft_parameter("77", "3")
        self.assertEqual(("DELETE", f"{SCRIPTS_BASE}/rascunhos/77/parametros/3"), session.calls[0][:2])

    def test_recusa_de_validacao_vira_publish_error(self) -> None:
        api, _ = self.api(Response({"message": "nome inválido"}, 422))
        with self.assertRaisesRegex(PublishError, "nome inválido"):
            api.save_draft_parameter("77", None, {})


if __name__ == "__main__":
    unittest.main()
