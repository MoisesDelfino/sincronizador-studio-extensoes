from __future__ import annotations

import base64
import json
import re
import threading
import time
from dataclasses import replace
from collections.abc import Iterable
from typing import Any
from urllib.parse import quote

import requests

from .models import AccessOption, ArtifactKind, RemoteArtifact, SessionCredentials
from .cache import ArtifactCache


AUTH_BASE = "https://plataforma-autorizacoes.betha.cloud/user-accounts/v0.1/api"
EXTENSIONS_BASE = "https://plataforma-extensoes.betha.cloud/api"
SCRIPTS_BASE = "https://plataforma-scripts.betha.cloud/scripts/v1/api"
REPORTS_BASE = "https://plataforma-relatorios.betha.cloud/relatorios/v1/api"
OAUTH_BASE = "https://plataforma-oauth.betha.cloud/auth/oauth2"
ORIGIN = "https://scripts.plataforma.betha.cloud"
DEFAULT_REDIRECT_URI = f"{ORIGIN}/auth-callback.html"
REPORTS_ORIGIN = "https://relatorios.plataforma.betha.cloud"


PARAMETERIZED_KINDS = frozenset({ArtifactKind.JOB, ArtifactKind.DYNAMIC_SOURCE})
# Campos que mudam a cada revisão ou consulta e só gerariam diferenças sem significado.
VOLATILE_PARAMETER_FIELDS = frozenset({"id", "revisao", "dadosUpload"})


class StudioApiError(RuntimeError):
    pass


class PublishError(StudioApiError):
    """O Studio recusou a publicação, por exemplo por erro de compilação."""


class SessionExpiredError(StudioApiError):
    def __init__(self, message: str, source: object | None = None) -> None:
        super().__init__(message)
        self.source = source


def _walk_dicts(value: Any) -> Iterable[dict[str, Any]]:
    if isinstance(value, dict):
        yield value
        for child in value.values():
            yield from _walk_dicts(child)
    elif isinstance(value, list):
        for child in value:
            yield from _walk_dicts(child)


def _first(mapping: dict[str, Any], *names: str) -> Any:
    lowered = {str(key).lower().replace("_", ""): value for key, value in mapping.items()}
    for name in names:
        value = lowered.get(name.lower().replace("_", ""))
        if value not in (None, ""):
            return value
    return None


def _nested_first(mapping: dict[str, Any], *names: str) -> Any:
    """Localiza um campo também em wrappers como access/context/sourceSystem."""
    for item in _walk_dicts(mapping):
        value = _first(item, *names)
        if value not in (None, ""):
            return value
    return None


def _has_value(value: Any) -> bool:
    if value is None or value is False:
        return False
    if isinstance(value, str):
        return value.strip().casefold() not in {"", "false", "nao", "não", "null", "none"}
    if isinstance(value, (list, dict)):
        return bool(value)
    return True


def _is_flexibilized(summary: dict[str, Any]) -> bool:
    """Identifica relatórios herdados de outra entidade na resposta de extensões."""
    descriptor_names = {
        "campo", "chave", "field", "key", "name", "nome", "property", "propriedade"
    }
    value_names = {"content", "conteudo", "valor", "value"}
    for item in _walk_dicts(summary):
        normalized = {
            re.sub(r"[^a-z0-9]", "", str(key).casefold()): value
            for key, value in item.items()
        }
        for key, value in normalized.items():
            if "flexibiliz" in key and _has_value(value):
                return True

        descriptor = next(
            (
                value
                for key, value in normalized.items()
                if key in descriptor_names and isinstance(value, str) and "flexibiliz" in value.casefold()
            ),
            None,
        )
        if descriptor is not None:
            values = [value for key, value in normalized.items() if key in value_names]
            if not values or any(_has_value(value) for value in values):
                return True
    return False


_JSONP = re.compile(r"[\w$.]*\((.*)\)\s*;?", re.DOTALL)


def _jsonp_payload(text: str) -> Any:
    """Remove somente o embrulho JSONP `callback(...)` da resposta do OAuth."""
    body = text.strip()
    match = _JSONP.fullmatch(body)
    return json.loads(match.group(1) if match else body)


def _context_ids(value: Any) -> tuple[Any, Any]:
    """Extrai database/entity de contextos textuais simples ou codificados em Base64."""
    candidates: list[str] = []
    if isinstance(value, str):
        candidates.append(value)
        try:
            candidates.append(base64.b64decode(value).decode())
        except Exception:
            pass
    for candidate in candidates:
        match = re.search(r"database:(\d+),entity:(\d+)", candidate, re.IGNORECASE)
        if match:
            return match.group(1), match.group(2)
    return None, None


def _shape(value: Any, depth: int = 0) -> str:
    """Descreve apenas a estrutura da resposta, sem vazar valores ou credenciais."""
    if depth >= 3:
        return type(value).__name__
    if isinstance(value, dict):
        parts = [f"{key}:{_shape(child, depth + 1)}" for key, child in list(value.items())[:12]]
        return "object{" + ",".join(parts) + "}"
    if isinstance(value, list):
        return f"list[{_shape(value[0], depth + 1)}]" if value else "list[]"
    return type(value).__name__


def _is_id(value: Any) -> bool:
    return isinstance(value, (int, float)) or (isinstance(value, str) and value.strip().isdigit())


def _descriptive_text(mapping: dict[str, Any], expected_ids: set[str]) -> str | None:
    """Escolhe um rótulo humano mesmo quando a API muda o nome do campo."""
    preferred = _first(
        mapping,
        "fullName",
        "nomeCompleto",
        "displayName",
        "systemName",
        "nomeSistema",
        "entityName",
        "nomeEntidade",
        "denominacao",
        "name",
        "nome",
        "title",
        "label",
        "description",
        "descricao",
        "razaoSocial",
    )
    if isinstance(preferred, str) and preferred.strip():
        return preferred.strip()

    technical = {
        "id", "value", "key", "code", "codigo", "token", "access", "type", "tipo",
        "url", "uri", "href", "active", "ativo", "status", "database", "entity", "system",
    }
    candidates: list[tuple[int, str]] = []
    for key, value in mapping.items():
        if not isinstance(value, str):
            continue
        text = value.strip()
        normalized_key = re.sub(r"[^a-z]", "", str(key).casefold())
        if (
            not text
            or text in expected_ids
            or normalized_key in technical
            or not re.search(r"[A-Za-zÀ-ÿ]", text)
            or re.match(r"^(?:https?://|[0-9a-f]{8}-[0-9a-f-]{27,})", text, re.IGNORECASE)
        ):
            continue
        score = min(len(text), 80) + (20 if " " in text else 0)
        candidates.append((score, text))
    return max(candidates, default=(0, ""))[1] or None


def artifact_metadata(kind: ArtifactKind, detail: dict[str, Any]) -> dict[str, Any]:
    """Seleciona os dados estáveis do detalhe da extensão para o metadados.json."""
    reference = detail.get("referencia")
    if not isinstance(reference, dict):
        reference = {}
    properties = {
        str(item["chave"]): item.get("valor")
        for item in (detail.get("propriedades") or [])
        if isinstance(item, dict) and item.get("chave")
    }
    metadata = {
        "id": str(reference.get("id") or ""),
        "revisao": str(reference.get("revisao") or ""),
        "versao": reference.get("versao"),
        "tipo": kind.value,
        "titulo": detail.get("titulo"),
        "descricao": detail.get("descricao"),
        "natureza": detail.get("natureza"),
        "identificadorPublico": properties.get("identificadorPublico") or None,
        "identificador": properties.get("identificador") or None,
        "tags": detail.get("tags") or [],
        "atributos": detail.get("atributos") or [],
        "eventos": detail.get("eventos") or [],
        "propriedades": properties,
        "licenca": detail.get("licenca"),
        "compatibilidades": detail.get("compatibilidades") or [],
        "contexto": detail.get("contexto"),
        "criadoEm": detail.get("criadoEm"),
        "criadoPor": detail.get("criadoPor"),
        "atualizadoEm": detail.get("atualizadoEm"),
        "atualizadoPor": detail.get("atualizadoPor"),
    }
    if kind is ArtifactKind.REPORT:
        # identificadorScript aponta para o identificadorPublico da fonte dinâmica usada.
        metadata["fonteDados"] = {
            "origem": properties.get("origemFonteDados") or None,
            "identificadorScript": properties.get("identificadorScript") or None,
            "chaveFonte": properties.get("chaveFonte") or None,
        }
    return metadata


def _stable_parameters(data: Any) -> list[Any]:
    parameters = data.get("parametros") if isinstance(data, dict) else data
    if not isinstance(parameters, list):
        raise StudioApiError("Formato inesperado nos parâmetros do script.")
    return [
        {key: value for key, value in item.items() if key not in VOLATILE_PARAMETER_FIELDS}
        if isinstance(item, dict)
        else item
        for item in parameters
    ]


def _systems(value: Any) -> list[tuple[str, str]]:
    values = value if isinstance(value, list) else [value]
    result: list[tuple[str, str]] = []
    for item in values:
        if isinstance(item, dict):
            item_id = _first(item, "id", "systemId", "idSistema")
            name = _first(item, "name", "nome", "description", "descricao")
        else:
            item_id = item if _is_id(item) else None
            name = item if isinstance(item, str) and not _is_id(item) else None
        if item_id is not None or name:
            result.append((str(item_id or ""), str(name or "")))
    return result


class StudioApi:
    def __init__(
        self,
        credentials: SessionCredentials,
        timeout: float = 30,
        session: requests.Session | None = None,
        cache: ArtifactCache | None = None,
    ) -> None:
        self.credentials = credentials
        self.timeout = timeout
        self.selected_access_id = ""
        self.cache = cache or ArtifactCache()
        self.cache_hits = 0
        self.cache_misses = 0
        self.token_refreshes = 0
        # Espera entre tentativas; os testes a zeram.
        self.retry_delay = 0.5
        self._refresh_lock = threading.Lock()
        # Detalhes já consultados por fetch_artifact, reaproveitados nos metadados.
        self._details: dict[tuple[str, str], dict[str, Any]] = {}
        self._details_lock = threading.Lock()
        self.session = session or requests.Session()
        self.session.headers.update(
            {
                "Accept": "application/json, text/plain, */*",
                "Authorization": f"Bearer {credentials.access_token}",
                "Origin": ORIGIN,
                "Referer": f"{ORIGIN}/",
                "user-access": credentials.user_access,
            }
        )

    # ---------------------------------------------------------------- renovação do token

    def can_refresh_token(self) -> bool:
        return bool(self.credentials.client_id)

    def _discover_client_id(self) -> str:
        """Consulta o tokeninfo quando o login não expôs o client_id do Studio."""
        try:
            response = self.session.get(
                f"{OAUTH_BASE}/tokeninfo",
                params={"access_token": self.credentials.access_token},
                headers={"Authorization": None, "user-access": None},
                timeout=min(self.timeout, 10),
            )
            data = response.json() if response.status_code == 200 else {}
            return str(_nested_first(data, "client_id", "clientId") or "")
        except Exception:
            # A descoberta é opcional; sem ela, a sessão expira como antes.
            return ""

    def prepare_token_refresh(self) -> bool:
        """Garante o client_id logo após o login, enquanto o token ainda é válido."""
        if not self.credentials.client_id:
            client_id = self._discover_client_id()
            if client_id:
                self.credentials = replace(self.credentials, client_id=client_id)
        return self.can_refresh_token()

    def refresh_access_token(self, previous_token: str) -> bool:
        """Renova o token silenciosamente, como o frontend oficial do Studio.

        O lock garante uma única renovação quando várias requisições recebem 401 juntas."""
        with self._refresh_lock:
            if self.credentials.access_token != previous_token:
                return True
            client_id = self.credentials.client_id or self._discover_client_id()
            if not client_id:
                return False
            try:
                response = self.session.get(
                    f"{OAUTH_BASE}/authorize",
                    params={
                        "client_id": client_id,
                        "response_type": "token",
                        "redirect_uri": self.credentials.redirect_uri or DEFAULT_REDIRECT_URI,
                        "silent": "true",
                        "callback": "",
                        "bth_ignore_origin": "true",
                        "previous_access_token": previous_token,
                    },
                    headers={"Authorization": None, "user-access": None},
                    timeout=self.timeout,
                )
                if response.status_code != 200:
                    return False
                data = _jsonp_payload(response.text)
            except (requests.RequestException, ValueError):
                return False
            token = _first(data, "accessToken", "access_token") if isinstance(data, dict) else None
            if not isinstance(token, str) or not token.strip():
                return False
            token = token.strip()
            self.credentials = replace(self.credentials, access_token=token, client_id=client_id)
            self.session.headers["Authorization"] = f"Bearer {token}"
            self.token_refreshes += 1
            return True

    def _authorized(self, call: Any) -> requests.Response:
        """Executa a requisição renovando o token uma vez quando ele expirar."""
        token = self.credentials.access_token
        response = call()
        if response.status_code == 401 and self.can_refresh_token() and self.refresh_access_token(token):
            response = call()
        if response.status_code in (401, 403):
            raise SessionExpiredError("Sessão expirada ou acesso não autorizado.", self)
        return response

    def _get(self, url: str, **kwargs: Any) -> requests.Response:
        attempts = int(kwargs.pop("_attempts", 4))
        request_timeout = float(kwargs.pop("_timeout", self.timeout))
        last_error: Exception | None = None
        for attempt in range(attempts):
            try:
                response = self._authorized(
                    lambda: self.session.get(url, timeout=request_timeout, **kwargs)
                )
                if response.status_code == 429 or response.status_code >= 500:
                    if attempt < attempts - 1:
                        time.sleep(self.retry_delay * (2**attempt))
                        continue
                response.raise_for_status()
                return response
            except StudioApiError:
                raise
            except requests.RequestException as exc:
                last_error = exc
                if attempt < attempts - 1:
                    time.sleep(self.retry_delay * (2**attempt))
                    continue
        raise StudioApiError(f"Falha ao consultar {url}: {last_error}")

    def _json(self, url: str, **kwargs: Any) -> Any:
        response = self._get(url, **kwargs)
        try:
            return response.json()
        except (ValueError, json.JSONDecodeError) as exc:
            raise StudioApiError(f"Resposta JSON inválida recebida de {url}") from exc

    @staticmethod
    def _rejection_message(response: requests.Response) -> str:
        try:
            data = response.json()
        except ValueError:
            data = None
        messages: list[str] = []
        for item in _walk_dicts(data):
            text = _first(item, "message", "mensagem", "descricao")
            if isinstance(text, str) and text.strip() and text.strip() not in messages:
                messages.append(text.strip())
        if messages:
            return "; ".join(messages[:5])
        return response.text.strip()[:300] or f"HTTP {response.status_code}"

    def _write(self, method: str, url: str, *, report: bool = False, **kwargs: Any) -> requests.Response:
        """Escrita sem novas tentativas; recusas de validação (400, 409 e 422) viram PublishError."""
        headers = dict(kwargs.pop("headers", {}))
        if report:
            headers.update({"Origin": REPORTS_ORIGIN, "Referer": f"{REPORTS_ORIGIN}/"})
        try:
            response = self._authorized(
                lambda: self.session.request(method, url, headers=headers, timeout=self.timeout, **kwargs)
            )
        except requests.RequestException as exc:
            raise StudioApiError(f"Falha ao consultar {url}: {exc}") from exc
        if response.status_code in (400, 409, 422):
            raise PublishError(self._rejection_message(response))
        try:
            response.raise_for_status()
        except requests.RequestException as exc:
            raise StudioApiError(f"Falha ao consultar {url}: {exc}") from exc
        return response

    @staticmethod
    def _draft_json(response: requests.Response, action: str) -> dict[str, Any]:
        try:
            data = response.json()
        except ValueError as exc:
            raise StudioApiError(f"Resposta inválida ao {action}.") from exc
        if not isinstance(data, dict):
            raise StudioApiError(f"Formato inesperado ao {action}.")
        return data

    @staticmethod
    def _report_component(draft: dict[str, Any]) -> str:
        component = draft.get("componentePrincipal")
        return str(component.get("id") or "") if isinstance(component, dict) else ""

    @staticmethod
    def _extension_type(kind: ArtifactKind) -> str:
        return "RELATORIO" if kind is ArtifactKind.REPORT else "SCRIPT"

    def current_revision(self, kind: ArtifactKind, script_id: str) -> str:
        """Revisão publicada agora, sem cache, para validar um envio."""
        detail = self._json(f"{EXTENSIONS_BASE}/extensao/{self._extension_type(kind)}/{quote(script_id, safe='')}")
        if not isinstance(detail, dict):
            raise StudioApiError("Formato inesperado no detalhe da extensão.")
        return self._reference(detail)[1]

    def download_report(self, report_id: str, title: str = "") -> str:
        """JRXML do componente principal na revisão publicada agora."""
        response = self._post(
            f"{REPORTS_BASE}/relatorios/{quote(report_id, safe='')}/download",
            json=[],
            headers={"Origin": REPORTS_ORIGIN, "Referer": f"{REPORTS_ORIGIN}/"},
        )
        return self._jrxml(response, title or report_id)

    @staticmethod
    def _jrxml(response: requests.Response, title: str) -> str:
        try:
            source = response.content.decode("utf-8-sig")
        except UnicodeDecodeError as exc:
            raise StudioApiError(f"O JRXML de '{title}' não está codificado em UTF-8.") from exc
        if not source.lstrip().startswith("<?xml"):
            raise StudioApiError(f"O download de '{title}' não contém um JRXML válido.")
        return source

    def open_draft(self, kind: ArtifactKind, artifact_id: str) -> dict[str, Any]:
        """Abre o rascunho pessoal do artefato, criando-o quando ainda não existe."""
        artifact = quote(artifact_id, safe="")
        if kind is ArtifactKind.REPORT:
            # 201 quando cria; 200 devolve o rascunho que já existia.
            response = self._write(
                "POST", f"{REPORTS_BASE}/relatorios/{artifact}/rascunhos", report=True,
                data=b"{}", headers={"Content-Type": "application/json"},
            )
        else:
            response = self._write(
                "POST", f"{SCRIPTS_BASE}/scripts/{artifact}/acoes/rascunho",
                data=b"{}", headers={"Content-Type": "application/json"},
            )
        draft = self._draft_json(response, "abrir o rascunho")
        if not draft.get("id"):
            raise StudioApiError("O Studio não retornou o rascunho do artefato.")
        if kind is ArtifactKind.REPORT and not self._report_component(draft):
            raise StudioApiError("O rascunho do relatório não informa o componente principal.")
        return draft

    def draft_source(self, kind: ArtifactKind, draft: dict[str, Any]) -> str | None:
        """Código atual do rascunho; None quando ele ainda não foi alterado."""
        if kind is not ArtifactKind.REPORT:
            source = draft.get("codigoFonte")
            return None if source is None else str(source)
        if not draft.get("atualizacaoDefinicao"):
            return None
        response = self._write(
            "POST",
            f"{REPORTS_BASE}/rascunhos/{quote(str(draft['id']), safe='')}/componentes/"
            f"{quote(self._report_component(draft), safe='')}/download",
            report=True, data=b"[]", headers={"Content-Type": "application/json"},
        )
        return self._jrxml(response, "rascunho")

    def save_draft_source(self, kind: ArtifactKind, draft: dict[str, Any], source: str) -> str | None:
        """Grava o código no rascunho; a nova versão só existe após publish_draft.

        Devolve o código confirmado pelo Studio, ou None quando a resposta não o inclui."""
        draft_id = quote(str(draft["id"]), safe="")
        if kind is ArtifactKind.REPORT:
            # O editor envia o JRXML como arquivo multipart no campo "report" do componente principal.
            self._write(
                "POST",
                f"{REPORTS_BASE}/rascunhos/{draft_id}/componentes/"
                f"{quote(self._report_component(draft), safe='')}/acoes/atualizar-definicao",
                report=True,
                files={"report": ("relatorio.jrxml", source.encode("utf-8"), "application/octet-stream")},
            )
            return None
        # O editor oficial envia o código puro com este Content-Type, sem serializar em JSON.
        response = self._write(
            "PUT", f"{SCRIPTS_BASE}/rascunhos/{draft_id}/fonte",
            data=source.encode("utf-8"), headers={"Content-Type": "application/json;charset=UTF-8"},
        )
        saved = self._draft_json(response, "salvar o rascunho").get("codigoFonte")
        return saved if isinstance(saved, str) else None

    def publish_draft(self, kind: ArtifactKind, draft_id: str) -> dict[str, Any]:
        """Publica o rascunho como nova versão do artefato."""
        draft = quote(draft_id, safe="")
        if kind is ArtifactKind.REPORT:
            # Inconsistências no relatório chegam como HTTP 400.
            response = self._write(
                "POST", f"{REPORTS_BASE}/rascunhos/{draft}/acoes/publicar", report=True,
                data=b"{}", headers={"Content-Type": "application/json"},
            )
            return self._draft_json(response, "publicar o relatório")
        response = self._write(
            "POST", f"{SCRIPTS_BASE}/rascunhos/{draft}/acoes/publicar",
            data=b"{}", headers={"Content-Type": "application/json"},
        )
        data = self._draft_json(response, "publicar o script")
        # Erros de compilação chegam com HTTP 200 e error=true.
        if data.get("error"):
            details: list[str] = []
            for item in data.get("errors") or []:
                if not isinstance(item, dict):
                    continue
                if item.get("lineNumber"):
                    details.append(
                        f"linha {item['lineNumber']}, coluna {item.get('columnNumber')}: {item.get('message')}"
                    )
                else:
                    details.append(str(item.get("message")))
            summary = data.get("consoleText") or "O Studio recusou a publicação."
            raise PublishError(f"{summary} {'; '.join(details)}".strip())
        return data

    def discard_draft(self, kind: ArtifactKind, draft_id: str) -> None:
        draft = quote(draft_id, safe="")
        if kind is ArtifactKind.REPORT:
            self._write("DELETE", f"{REPORTS_BASE}/rascunhos/{draft}", report=True)
        else:
            self._write("DELETE", f"{SCRIPTS_BASE}/rascunhos/{draft}")

    def _post(self, url: str, **kwargs: Any) -> requests.Response:
        try:
            response = self._authorized(lambda: self.session.post(url, timeout=self.timeout, **kwargs))
            response.raise_for_status()
            return response
        except StudioApiError:
            raise
        except requests.RequestException as exc:
            raise StudioApiError(f"Falha ao consultar {url}: {exc}") from exc

    def current_user(self) -> dict[str, Any]:
        data = self._json(f"{AUTH_BASE}/users/@me")
        if not isinstance(data, dict):
            raise StudioApiError("Resposta inesperada ao consultar o usuário atual.")
        return data

    def list_accesses(self, quick: bool = False) -> list[AccessOption]:
        data = self._json(
            f"{AUTH_BASE}/suite/users/@me/access",
            params={"includeCurrentAsSourceSystem": "true"},
            **({"_attempts": 1, "_timeout": min(self.timeout, 10)} if quick else {}),
        )
        options: dict[tuple[str, str, str], AccessOption] = {}
        for item in _walk_dicts(data):
            entity = _nested_first(item, "entity", "entidade")
            database = _nested_first(item, "database", "base")
            entity_id = _nested_first(item, "entityId", "idEntidade")
            database_id = _nested_first(item, "databaseId", "idDatabase", "idBase")
            system = _nested_first(item, "system", "sistema", "sourceSystem", "sistemaOrigem")
            system_id = _nested_first(
                item, "systemId", "idSystem", "idSistema", "sourceSystemId", "idSistemaOrigem"
            )
            system_list = _nested_first(item, "systems", "sistemas", "sourceSystems", "sistemasOrigem")
            if isinstance(entity, dict):
                entity_id = entity_id or _first(entity, "id")
                entity_name = _first(entity, "name", "nome", "description", "descricao")
            else:
                entity_name = entity if isinstance(entity, str) and not _is_id(entity) else None
                if entity_id is None and _is_id(entity):
                    entity_id = entity
            if isinstance(database, dict):
                database_id = database_id or _first(database, "id")
                database_name = _first(database, "name", "nome", "description", "descricao")
            else:
                database_name = database if isinstance(database, str) and not _is_id(database) else None
                if database_id is None and _is_id(database):
                    database_id = database
            if isinstance(system, dict):
                system_id = system_id or _first(system, "id")
                system_name = _first(system, "name", "nome", "description", "descricao")
            else:
                system_name = system if isinstance(system, str) and not _is_id(system) else None
                if system_id is None and _is_id(system):
                    system_id = system
            if entity_id is None or database_id is None:
                for context_name in ("context", "contexto", "key", "chave", "encodedContext"):
                    context_database, context_entity = _context_ids(_nested_first(item, context_name))
                    database_id = database_id or context_database
                    entity_id = entity_id or context_entity
                    if entity_id is not None and database_id is not None:
                        break
            if entity_id is None or database_id is None:
                continue
            access_id = _first(item, "accessId", "idAcesso", "id") or ""
            # O interceptor oficial UserAccessContext envia licenseId no
            # cabeçalho User-Access para a combinação entidade+sistema.
            user_access = _first(item, "licenseId", "userAccess", "user_access") or ""
            entity_name = entity_name or _nested_first(item, "entityName", "nomeEntidade")
            system_name = system_name or _first(
                item, "systemName", "nomeSistema", "sourceSystemName", "nomeSistemaOrigem"
            )
            label = str(entity_name or f"Entidade {entity_id}")
            candidates = _systems(system_list) or [(str(system_id or ""), str(system_name or ""))]
            for candidate_id, candidate_name in candidates:
                resolved_id = candidate_id or str(system_id or "")
                resolved_name = candidate_name or str(system_name or "Sistema não identificado")
                key = (str(database_id), str(entity_id), resolved_id or resolved_name)
                existing = options.get(key)
                if existing is not None:
                    if label == f"Entidade {entity_id}":
                        label = existing.label
                    if resolved_name.startswith("Sistema ") or resolved_name == "Sistema não identificado":
                        resolved_name = existing.system_name
                options[key] = AccessOption(
                    label=label,
                    entity_id=str(entity_id),
                    database_id=str(database_id),
                    system_id=resolved_id,
                    system_name=resolved_name,
                    access_id=str(access_id or (existing.access_id if existing else "")),
                    user_access=str(user_access or (existing.user_access if existing else "")),
                )
        if not options:
            raise StudioApiError(
                "A API retornou uma estrutura de acessos ainda não reconhecida: " + _shape(data)
            )
        entity_names = {} if quick else self._resource_names(
            "entities",
            [
                option.entity_id
                for option in options.values()
                if option.label == f"Entidade {option.entity_id}"
            ],
        )
        system_names = {} if quick else self._resource_names(
            "systems",
            [option.system_id for option in options.values() if option.system_id and option.system_name.startswith("Sistema ")],
        )
        enriched = [
            replace(
                option,
                label=entity_names.get(option.entity_id, option.label),
                system_name=system_names.get(option.system_id, option.system_name),
            )
            for option in options.values()
        ]
        return sorted(enriched, key=lambda option: option.label.casefold())

    def resolve_entity_names(self, accesses: Iterable[AccessOption]) -> list[AccessOption]:
        """Resolve apenas os rótulos técnicos ainda sem descrição humana."""
        options = list(accesses)
        names = self._resource_names(
            "entities",
            [
                option.entity_id
                for option in options
                if option.label == f"Entidade {option.entity_id}"
            ],
        )
        return [
            replace(option, label=names.get(option.entity_id, option.label))
            for option in options
        ]

    def _resource_names(self, endpoint: str, ids: Iterable[str]) -> dict[str, str]:
        unique_ids = sorted(set(str(value) for value in ids if value))
        if not unique_ids:
            return {}
        try:
            data = self._json(f"{AUTH_BASE}/{endpoint}", params=[("id", value) for value in unique_ids])
        except StudioApiError:
            return {}
        names: dict[str, str] = {}
        if isinstance(data, dict):
            for key, value in data.items():
                resource_id = str(key)
                if resource_id not in unique_ids:
                    continue
                if isinstance(value, str) and value.strip():
                    names[resource_id] = value.strip()
                elif isinstance(value, dict):
                    name = _descriptive_text(value, set(unique_ids))
                    if name:
                        names[resource_id] = name
        for item in _walk_dicts(data):
            id_names = (
                ("id", "systemId", "idSystem", "idSistema", "value", "codigo")
                if endpoint == "systems"
                else ("id", "entityId", "idEntidade", "value", "codigo")
            )
            item_id = _first(item, *id_names)
            name = _first(
                item,
                "fullName",
                "nomeCompleto",
                "displayName",
                "systemName",
                "nomeSistema",
                "entityName",
                "nomeEntidade",
                "denominacao",
                "name",
                "nome",
                "title",
                "label",
                "description",
                "descricao",
                "razaoSocial",
            )
            if item_id is None:
                # Algumas respostas usam chaves não documentadas, como
                # codigoSistema. Correlacionamos qualquer valor escalar ao ID pedido.
                item_id = next(
                    (
                        str(value)
                        for value in item.values()
                        if not isinstance(value, (dict, list)) and str(value) in unique_ids
                    ),
                    None,
                )
            if item_id is not None and str(item_id) in unique_ids:
                resolved_name = name.strip() if isinstance(name, str) and name.strip() else _descriptive_text(item, set(unique_ids))
                if resolved_name:
                    names[str(item_id)] = resolved_name
        return names

    def select_access(self, option: AccessOption) -> str:
        # A lista de acessos traz um user-access diferente para cada sistema.
        # Usá-lo diretamente replica o UserAccessContext do frontend oficial.
        if option.user_access:
            self.credentials = SessionCredentials(
                self.credentials.access_token,
                option.user_access,
                self.credentials.selected_entity_id,
                self.credentials.selected_database_id,
            )
            self.session.headers["user-access"] = option.user_access
            self.selected_access_id = option.access_id
            return option.user_access
        context = base64.b64encode(option.context.encode()).decode()
        response = self._get(f"{AUTH_BASE}/suite/users/@me/access/{quote(context, safe='')}")
        try:
            data = response.json()
        except ValueError:
            data = {}
        access_id = _first(data, "accessId", "idAcesso", "id") if isinstance(data, dict) else None
        if access_id is None:
            for item in _walk_dicts(data):
                access_id = _first(item, "accessId", "idAcesso")
                if access_id:
                    break
        self.selected_access_id = str(access_id or option.access_id or "")
        user_access = response.headers.get("user-access", "")
        if not user_access and isinstance(data, str):
            user_access = data
        if not user_access:
            for item in _walk_dicts(data):
                candidate = _first(item, "userAccess", "user_access", "accessToken", "token")
                if candidate:
                    user_access = str(candidate)
                    break
        if not user_access:
            user_access = option.user_access
        if not user_access:
            # A sessão capturada já corresponde ao acesso atualmente selecionado.
            user_access = self.credentials.user_access
        self.credentials = SessionCredentials(
            self.credentials.access_token,
            user_access,
            self.credentials.selected_entity_id,
            self.credentials.selected_database_id,
        )
        self.session.headers["user-access"] = user_access
        return user_access

    def list_permitted_systems(self, option: AccessOption) -> list[AccessOption]:
        """Usa o mesmo endpoint do Studio para listar os sistemas da entidade."""
        context = base64.b64encode(option.context.encode()).decode()
        data = self._json(
            f"{AUTH_BASE}/suite/users/@me/access/{quote(context, safe='')}/systems",
            params={"includeCurrentAsSourceSystem": "true"},
        )
        systems: dict[str, str] = {}
        if isinstance(data, list):
            for item in data:
                if not isinstance(item, dict):
                    continue
                system_id = _first(item, "id", "systemId", "idSistema", "value", "codigo")
                system_name = _first(item, "name", "nome", "systemName", "nomeSistema", "label")
                if system_id is not None:
                    systems[str(system_id)] = str(system_name or "")
        plural_names = ("systems", "sistemas", "sourceSystems", "sistemasOrigem")
        for item in _walk_dicts(data):
            for plural_name in plural_names:
                values = _first(item, plural_name)
                if values is not None:
                    for system_id, system_name in _systems(values):
                        if system_id:
                            systems[system_id] = system_name

            system = _first(item, "system", "sistema", "sourceSystem", "sistemaOrigem")
            system_id = _first(
                item, "systemId", "idSystem", "idSistema", "sourceSystemId", "idSistemaOrigem"
            )
            system_name = _first(
                item, "systemName", "nomeSistema", "sourceSystemName", "nomeSistemaOrigem"
            )
            if isinstance(system, dict):
                system_id = system_id or _first(system, "id", "value", "codigo")
                system_name = system_name or _descriptive_text(system, set())
            elif system_id is None and _is_id(system):
                system_id = system
            elif not system_name and isinstance(system, str) and not _is_id(system):
                system_name = system
            if system_id is not None:
                systems[str(system_id)] = str(system_name or systems.get(str(system_id), ""))

        if not systems:
            raise StudioApiError(
                "Nenhum sistema foi identificado para esta entidade. Formato recebido: "
                + _shape(data)
            )
        result = [
            replace(
                option,
                system_id=system_id,
                system_name=name or f"Sistema {system_id}",
            )
            for system_id, name in systems.items()
        ]
        return sorted(result, key=lambda access: access.system_name.casefold())

    def _list_page(self, kind: ArtifactKind, offset: int, limit: int = 20) -> dict[str, Any]:
        filter_value = (
            "tipo = 'RELATORIO'"
            if kind is ArtifactKind.REPORT
            else "tipo = 'SCRIPT' and propriedades in(new Propriedade"
            f"('tipoScript', '{kind.value}'))"
        )
        data = self._json(
            f"{EXTENSIONS_BASE}/extensao",
            params={"filter": filter_value, "sort": "", "offset": offset, "limit": limit},
        )
        if not isinstance(data, dict) or not isinstance(data.get("content"), list):
            raise StudioApiError("Formato inesperado na listagem de extensões.")
        return data

    def list_artifact_summaries(self, kind: ArtifactKind) -> list[dict[str, Any]]:
        result: list[dict[str, Any]] = []
        offset = 0
        seen_offsets: set[int] = set()
        while True:
            if offset in seen_offsets:
                raise StudioApiError("Loop detectado durante a paginação.")
            seen_offsets.add(offset)
            page = self._list_page(kind, offset)
            content = page["content"]
            result.extend(
                item
                for item in content
                if isinstance(item, dict) and not _is_flexibilized(item)
            )
            if not page.get("hasNext"):
                return result
            if not content:
                raise StudioApiError("A API indicou outra página, mas retornou uma página vazia.")
            offset += len(content)

    @staticmethod
    def _reference(summary: dict[str, Any]) -> tuple[str, str]:
        reference = summary.get("referencia") or summary.get("reference") or {}
        if not isinstance(reference, dict):
            reference = {}
        script_id = _first(reference, "id", "scriptId", "idScript")
        revision_id = _first(reference, "revisao", "revision", "revisionId", "idRevisao")
        if script_id is None:
            script_id = _first(summary, "scriptId", "idScript", "referenciaId")
        return str(script_id or ""), str(revision_id or "")

    def fetch_revision_source(self, kind: ArtifactKind, script_id: str, revision_id: str) -> str | None:
        """Código de uma revisão específica; None quando não há como obtê-lo (relatórios só
        têm download da revisão atual)."""
        context = self.credentials.user_access
        cached = self.cache.get(context, kind, "", script_id, revision_id)
        if cached is not None:
            return cached.source_code
        if kind is ArtifactKind.REPORT or not revision_id:
            return None
        revision = self._json(
            f"{SCRIPTS_BASE}/scripts/{quote(script_id, safe='')}/revisoes/{quote(revision_id, safe='')}"
        )
        if not isinstance(revision, dict) or not isinstance(revision.get("codigoFonte"), str):
            raise StudioApiError("A revisão de origem não contém codigoFonte.")
        try:
            self.cache.put(context, RemoteArtifact(kind, "", script_id, revision_id, revision["codigoFonte"]))
        except OSError:
            pass
        return revision["codigoFonte"]

    def fetch_artifact(self, kind: ArtifactKind, summary: dict[str, Any]) -> RemoteArtifact:
        title = _first(summary, "titulo", "title", "nome")
        script_id, revision_id = self._reference(summary)
        if not title:
            raise StudioApiError("Artefato sem título na listagem.")
        if not script_id:
            raise StudioApiError(f"Não foi possível identificar o script de '{title}'.")
        context = self.credentials.user_access
        cached = self.cache.get(context, kind, str(title), script_id, revision_id)
        if cached is not None:
            self.cache_hits += 1
            return cached
        if kind is ArtifactKind.REPORT:
            self.cache_misses += 1
            response = self._post(
                f"{REPORTS_BASE}/relatorios/{quote(script_id, safe='')}/download",
                json=[],
                headers={"Origin": REPORTS_ORIGIN, "Referer": f"{REPORTS_ORIGIN}/"},
            )
            source_code = self._jrxml(response, str(title))
            artifact = RemoteArtifact(kind, str(title), script_id, revision_id, source_code)
            try:
                self.cache.put(context, artifact)
            except OSError:
                pass
            return artifact
        # O detalhe é a fonte confiável da revisão atual.
        detail = self._json(f"{EXTENSIONS_BASE}/extensao/SCRIPT/{quote(script_id, safe='')}")
        if isinstance(detail, dict):
            with self._details_lock:
                self._details[("SCRIPT", script_id)] = detail
            detail_script_id, detail_revision_id = self._reference(detail)
            script_id = detail_script_id or script_id
            revision_id = detail_revision_id or revision_id
        if not revision_id:
            raise StudioApiError(f"Não foi possível identificar a revisão de '{title}'.")
        cached = self.cache.get(context, kind, str(title), script_id, revision_id)
        if cached is not None:
            self.cache_hits += 1
            return cached
        self.cache_misses += 1
        revision = self._json(
            f"{SCRIPTS_BASE}/scripts/{quote(script_id, safe='')}/revisoes/{quote(revision_id, safe='')}"
        )
        if not isinstance(revision, dict) or not isinstance(revision.get("codigoFonte"), str):
            raise StudioApiError(f"A revisão de '{title}' não contém codigoFonte.")
        artifact = RemoteArtifact(kind, str(title), script_id, revision_id, revision["codigoFonte"])
        try:
            self.cache.put(context, artifact)
        except OSError:
            # Cache é uma otimização; falhas de disco não impedem a sincronização.
            pass
        return artifact

    def _detail(self, kind: ArtifactKind, script_id: str) -> dict[str, Any]:
        extension_type = self._extension_type(kind)
        with self._details_lock:
            cached = self._details.pop((extension_type, script_id), None)
        if cached is not None:
            return cached
        detail = self._json(f"{EXTENSIONS_BASE}/extensao/{extension_type}/{quote(script_id, safe='')}")
        if not isinstance(detail, dict):
            raise StudioApiError("Formato inesperado no detalhe da extensão.")
        return detail

    def parameters(self, kind: ArtifactKind, script_id: str, revision_id: str) -> list[Any] | None:
        """Parâmetros estáveis da revisão; None para tipos sem parâmetros."""
        if kind not in PARAMETERIZED_KINDS or not revision_id:
            return None
        context = self.credentials.user_access
        cached = self.cache.get_value(context, "parametros", script_id, revision_id)
        if isinstance(cached, list):
            return cached
        data = self._json(
            f"{SCRIPTS_BASE}/scripts/{quote(script_id, safe='')}/revisoes/{quote(revision_id, safe='')}/parametros/complete"
        )
        parameters = _stable_parameters(data)
        try:
            self.cache.put_value(context, "parametros", script_id, revision_id, parameters)
        except OSError:
            pass
        return parameters

    def history(self, kind: ArtifactKind, script_id: str) -> list[dict[str, Any]]:
        result: list[dict[str, Any]] = []
        offset = 0
        seen_offsets: set[int] = set()
        while True:
            if offset in seen_offsets:
                raise StudioApiError("Loop detectado durante a paginação do histórico.")
            seen_offsets.add(offset)
            data = self._json(
                f"{EXTENSIONS_BASE}/revisao/{self._extension_type(kind)}",
                params={
                    "filter": f"id = '{script_id}'",
                    "sort": "criadoEm desc",
                    "offset": str(offset),
                    "limit": "20",
                },
            )
            if not isinstance(data, dict) or not isinstance(data.get("content"), list):
                raise StudioApiError("Formato inesperado no histórico de revisões.")
            content = data["content"]
            for item in content:
                if not isinstance(item, dict):
                    continue
                reference = item.get("referencia")
                if not isinstance(reference, dict):
                    reference = {}
                result.append(
                    {
                        "versao": reference.get("versao"),
                        "revisao": str(reference.get("revisao") or ""),
                        "criadoEm": item.get("criadoEm"),
                        "criadoPor": item.get("criadoPor"),
                    }
                )
            if not data.get("hasNext") or not content:
                return result
            offset += len(content)

    def fetch_revision_parameters(self, kind: ArtifactKind, script_id: str, revision_id: str) -> list[Any] | None:
        return self.parameters(kind, script_id, revision_id)

    @staticmethod
    def _optional(loader: Any) -> Any:
        """Informações complementares não impedem a sincronização do código-fonte."""
        try:
            return loader()
        except SessionExpiredError:
            raise
        except StudioApiError:
            return None

    def fetch_artifact_details(self, artifact: RemoteArtifact) -> RemoteArtifact:
        """Completa o artefato com metadados, parâmetros e histórico; o indisponível fica None."""
        kind, script_id = artifact.kind, artifact.script_id
        return replace(
            artifact,
            metadata=self._optional(lambda: artifact_metadata(kind, self._detail(kind, script_id))),
            parameters=self._optional(lambda: self.parameters(kind, script_id, artifact.revision_id)),
            history=self._optional(lambda: self.history(kind, script_id)),
        )

    def draft_parameters(self, draft_id: str) -> list[Any]:
        """Parâmetros completos do rascunho, com ids, layout e configuração dinâmica."""
        data = self._json(f"{SCRIPTS_BASE}/rascunhos/{quote(str(draft_id), safe='')}/parametros/complete")
        parameters = data.get("parametros") if isinstance(data, dict) else None
        if not isinstance(parameters, list):
            raise StudioApiError("Formato inesperado nos parâmetros do rascunho.")
        return parameters

    def save_draft_parameter(self, draft_id: str, parameter_id: str | None, body: dict[str, Any]) -> dict[str, Any]:
        """Cria (sem id) ou altera um parâmetro do rascunho, como o editor oficial."""
        url = f"{SCRIPTS_BASE}/rascunhos/{quote(str(draft_id), safe='')}/parametros"
        headers = {"Content-Type": "application/json"}
        if parameter_id is None:
            response = self._write("POST", url, json=body, headers=headers)
        else:
            response = self._write("PUT", f"{url}/{quote(str(parameter_id), safe='')}", json=body, headers=headers)
        return self._draft_json(response, "salvar o parâmetro")

    def delete_draft_parameter(self, draft_id: str, parameter_id: str) -> None:
        self._write(
            "DELETE",
            f"{SCRIPTS_BASE}/rascunhos/{quote(str(draft_id), safe='')}/parametros/{quote(str(parameter_id), safe='')}",
        )
