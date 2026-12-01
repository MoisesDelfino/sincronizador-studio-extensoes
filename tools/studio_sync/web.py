from __future__ import annotations

import json
import mimetypes
import os
import threading
import webbrowser
from collections import Counter
from dataclasses import replace
from http import HTTPStatus
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from typing import Any

from .api import SessionExpiredError, StudioApi, StudioApiError
from .auth import authenticate_interactively
from . import filters as filters_module
from .backup import BackupStore
from . import local_guard, preferences
from .instance import clear_running_instance, register_running_instance, running_instance_url
from .models import AccessOption, ArtifactKind, ChangeKind, SyncChange
from . import autosync, history
from .credentials import TokenStore
from .gitflow import GitLab, GitLabError, commit_message
from .projects import plan_project
from .sync import Synchronizer

STATIC = Path(__file__).with_name("static")
ORCHESTRATOR_SYSTEM_IDS = {"103"}
AUTO_KINDS = (
    ("job", ArtifactKind.JOB), ("component", ArtifactKind.COMPONENT), ("critique", ArtifactKind.CRITIQUE),
    ("dynamicSource", ArtifactKind.DYNAMIC_SOURCE), ("report", ArtifactKind.REPORT),
)


def _is_orchestrator(access: AccessOption) -> bool:
    return (
        access.system_id in ORCHESTRATOR_SYSTEM_IDS
        or access.system_name.strip().casefold() == "orquestrador"
    )


class StaleOperationError(RuntimeError):
    pass


class AppState:
    def __init__(self) -> None:
        self.lock = threading.Lock()
        self.status = "Pronto para autenticar."
        self.busy = False
        self.user = ""
        self.api: StudioApi | None = None
        self.preferred_entity_id = ""
        self.accesses: list[AccessOption] = []
        self.orchestrator_entities: set[str] = set()
        self.summaries: list[tuple[ArtifactKind, dict[str, Any]]] = []
        self.changes: list[SyncChange | None] = []
        self.duplicate_names: set[str] = set()
        self.root: Path | None = None
        self.ignored_by_filters = 0
        self.preferences: dict[str, Any] = {}
        self.tokens = TokenStore()
        self.last_backup_id = ""
        self.cancel_event = threading.Event()

    def update(self, status: str, busy: bool | None = None) -> None:
        with self.lock:
            self.status = status
            if busy is not None:
                self.busy = busy

    def begin_operation(self) -> None:
        self.cancel_event.clear()

    def cancel_operation(self) -> bool:
        with self.lock:
            if not self.busy:
                return False
            self.cancel_event.set()
            self.status = "Cancelando operação..."
            return True

    def cancelled(self) -> bool:
        return self.cancel_event.is_set()

    def ensure_not_cancelled(self) -> None:
        if self.cancelled():
            raise RuntimeError("Operação cancelada pelo usuário.")

    def expire_session(self, status: str, source: object | None = None) -> bool:
        with self.lock:
            if source is not None and self.api is not None and source is not self.api:
                return False
            self.status = status
            self.busy = False
            self.user = ""
            self.api = None
            self.preferred_entity_id = ""
            self.accesses = []
            self.orchestrator_entities = set()
            self.summaries = []
            self.changes = []
            self.duplicate_names = set()
            self.root = None
            self.ignored_by_filters = 0
            self.last_backup_id = ""
            self.cancel_event.set()
            return True

    def public(self) -> dict[str, Any]:
        with self.lock:
            counts = {item.value: 0 for item in ChangeKind}
            for change in self.changes:
                if change is not None:
                    counts[change.status.value] += 1
            counts["PENDENTE"] = sum(change is None for change in self.changes)
            entities: dict[str, dict[str, Any]] = {}
            for index, access in enumerate(self.accesses):
                entity = entities.setdefault(
                    access.entity_id,
                    {
                        "id": access.entity_id,
                        "label": access.label,
                        "systems": [],
                        "orchestrator": access.entity_id in self.orchestrator_entities,
                    },
                )
                if _is_orchestrator(access):
                    entity["orchestrator"] = True
                system_key = access.system_id or access.system_name
                if not access.system_id and access.system_name == "Sistema não identificado":
                    continue
                duplicate = any(
                    item["key"] == system_key
                    or (
                        access.system_name == "Sistema não identificado"
                        and item["label"] == access.system_name
                    )
                    for item in entity["systems"]
                )
                if not duplicate:
                    entity["systems"].append(
                        {
                            "key": system_key,
                            "label": access.system_name,
                            "access": index,
                        }
                    )
            return {
                "status": self.status,
                "busy": self.busy,
                "authenticated": self.api is not None,
                "preferredEntity": (
                    self.preferences.get("entity")
                    if any(item.entity_id == self.preferences.get("entity") for item in self.accesses)
                    else self.preferred_entity_id
                ),
                "preferredSystem": self.preferences.get("system", ""),
                "user": self.user,
                "accesses": [
                    {"label": item.label, "system": item.system_name} for item in self.accesses
                ],
                "entities": sorted(
                    (item for item in entities.values() if item["orchestrator"]),
                    key=lambda item: item["label"].casefold(),
                ),
                "counts": counts,
                "canUndo": bool(self.last_backup_id and self.root),
                "ignoredByFilters": self.ignored_by_filters,
                "versionStatus": os.environ.get("STUDIO_SYNC_VERSION_STATUS", "local"),
            }


STATE = AppState()


class Handler(BaseHTTPRequestHandler):
    server_version = "StudioSync/0.2"

    def log_message(self, _format: str, *args: object) -> None:
        return

    def send_json(self, data: Any, status: int = 200) -> None:
        payload = json.dumps(data, ensure_ascii=False).encode()
        self.send_response(status)
        self.send_header("Content-Type", "application/json; charset=utf-8")
        self.send_header("Content-Length", str(len(payload)))
        self.send_header("Cache-Control", "no-store")
        self.end_headers()
        self.wfile.write(payload)

    def rejected(self, method: str) -> bool:
        """Recusa requisições que não vieram da própria interface; True se já respondeu."""
        rejection = local_guard.check(
            method,
            self.headers.get("Host"),
            self.headers.get("Origin"),
            self.headers.get("Sec-Fetch-Site"),
            self.headers.get("Content-Type"),
        )
        if rejection is None:
            return False
        status, message = rejection
        self.send_json({"error": message}, status)
        return True

    def read_json(self) -> dict[str, Any]:
        length = int(self.headers.get("Content-Length", "0"))
        return json.loads(self.rfile.read(length) or b"{}")

    def do_GET(self) -> None:
        if self.rejected("GET"):
            return
        if self.path == "/api/state":
            self.send_json(STATE.public())
            return
        if self.path == "/api/history":
            self.send_json({"items": history.load()})
            return
        if self.path == "/api/preferences":
            self.send_json(STATE.preferences)
            return
        if self.path == "/api/changes":
            rows = []
            for index, (kind, summary) in enumerate(STATE.summaries):
                change = STATE.changes[index]
                title = str(summary.get("titulo") or summary.get("title") or summary.get("nome") or "desconhecido")
                rows.append({
                    "index": index,
                    "status": change.status.value if change else "PENDENTE",
                    "kind": change.artifact.kind.value if change and change.artifact else kind.value,
                    "title": change.artifact.title if change and change.artifact else title,
                    "path": str(change.path) if change and change.path else "",
                    "message": change.message if change else "O conteúdo será carregado ao abrir esta página.",
                    "directoryChanges": list(change.directory_changes) if change else [],
                    "actionable": bool(
                        change and change.status in (ChangeKind.CREATE, ChangeKind.UPDATE)
                    ),
                    "loaded": change is not None,
                })
            self.send_json(rows)
            return
        relative = "index.html" if self.path in ("/", "") else self.path.lstrip("/")
        path = (STATIC / relative).resolve()
        if STATIC.resolve() not in path.parents and path != STATIC.resolve():
            self.send_error(HTTPStatus.NOT_FOUND)
            return
        if not path.is_file():
            self.send_error(HTTPStatus.NOT_FOUND)
            return
        content = path.read_bytes()
        self.send_response(200)
        self.send_header("Content-Type", mimetypes.guess_type(path.name)[0] or "application/octet-stream")
        self.send_header("Content-Length", str(len(content)))
        self.end_headers()
        self.wfile.write(content)

    def do_POST(self) -> None:
        if self.rejected("POST"):
            return
        try:
            if self.path == "/api/authenticate":
                self.authenticate()
            elif self.path == "/api/accesses":
                self.refresh_accesses()
            elif self.path == "/api/folders":
                self.list_folders()
            elif self.path == "/api/preferences":
                self.save_preferences()
            elif self.path == "/api/filters":
                self.load_filters()
            elif self.path == "/api/saveFilters":
                self.save_filters()
            elif self.path == "/api/autoPlan":
                self.auto_plan()
            elif self.path == "/api/autoPreview":
                self.auto_preview()
            elif self.path == "/api/autoRun":
                self.auto_run()
            elif self.path == "/api/gitlabTokenRemove":
                self.remove_gitlab_token()
            elif self.path == "/api/gitlabToken":
                self.save_gitlab_token()
            elif self.path == "/api/systems":
                self.load_systems()
            elif self.path == "/api/analyze":
                self.analyze()
            elif self.path == "/api/page":
                self.load_page()
            elif self.path == "/api/apply":
                self.apply_changes()
            elif self.path == "/api/undo":
                self.undo_changes()
            elif self.path == "/api/cancel":
                self.send_json({"cancelled": STATE.cancel_operation()})
            elif self.path == "/api/shutdown":
                self.send_json({"ok": True})
                threading.Thread(target=self.server.shutdown, daemon=True).start()
            else:
                self.send_error(HTTPStatus.NOT_FOUND)
        except StaleOperationError:
            self.send_json(STATE.public())
        except SessionExpiredError as exc:
            source = None if self.path == "/api/authenticate" else exc.source
            if STATE.expire_session(str(exc), source):
                self.send_json({"error": str(exc)}, 400)
            else:
                self.send_json(STATE.public())
        except Exception as exc:
            STATE.update(f"Erro: {exc}", False)
            self.send_json({"error": str(exc)}, 400)

    def authenticate(self) -> None:
        STATE.begin_operation()
        body = self.read_json()
        STATE.update("Abrindo sua sessão Betha...", True)
        credentials = authenticate_interactively(
            status=lambda value: STATE.update(value, True),
            reset_session=bool(body.get("resetSession")),
            cancelled=STATE.cancelled,
        )
        STATE.ensure_not_cancelled()
        api = StudioApi(credentials)
        user = api.current_user()
        # Garante o client_id logo após o login, enquanto o token ainda é válido.
        api.prepare_token_refresh()
        STATE.ensure_not_cancelled()
        accesses = api.list_accesses()
        STATE.ensure_not_cancelled()
        STATE.api = api
        STATE.summaries = []
        STATE.changes = []
        STATE.duplicate_names = set()
        STATE.last_backup_id = ""
        STATE.preferred_entity_id = credentials.selected_entity_id
        STATE.accesses = accesses
        STATE.orchestrator_entities = {
            item.entity_id for item in accesses if _is_orchestrator(item)
        }
        STATE.user = str(user.get("name") or user.get("nome") or user.get("email") or "Autenticado")
        entity_count = len({item.entity_id for item in accesses})
        STATE.update(f"Sessão conectada. {entity_count} entidade(s) disponível(is).", False)
        self.send_json(STATE.public())

    def refresh_accesses(self) -> None:
        STATE.begin_operation()
        if STATE.api is None:
            raise ValueError("Faça a autenticação primeiro.")
        api = STATE.api
        STATE.update("Atualizando entidades e sistemas permitidos...", True)
        refreshed = api.list_accesses(quick=True)
        STATE.ensure_not_cancelled()
        with STATE.lock:
            previous = {
                (item.database_id, item.entity_id, item.system_id): item
                for item in STATE.accesses
            }
        accesses = [
            replace(
                item,
                label=(
                    previous.get((item.database_id, item.entity_id, item.system_id), item).label
                    if item.label == f"Entidade {item.entity_id}"
                    else item.label
                ),
                system_name=(
                    previous.get((item.database_id, item.entity_id, item.system_id), item).system_name
                    if item.system_name.startswith("Sistema ")
                    else item.system_name
                ),
            )
            for item in refreshed
        ]
        accesses = api.resolve_entity_names(accesses)
        STATE.ensure_not_cancelled()
        with STATE.lock:
            if STATE.api is not api:
                raise StaleOperationError("A sessão mudou durante a atualização de acessos.")
            STATE.accesses = accesses
            STATE.orchestrator_entities = {
                item.entity_id for item in accesses if _is_orchestrator(item)
            }
            STATE.summaries = []
            STATE.changes = []
            STATE.duplicate_names = set()
        entity_count = len({item.entity_id for item in accesses})
        STATE.update(f"Acessos atualizados. {entity_count} entidade(s) disponível(is).", False)
        self.send_json(STATE.public())

    def save_preferences(self) -> None:
        STATE.preferences = preferences.save(self.read_json())
        self.send_json(STATE.preferences)

    @staticmethod
    def _filters_root(body: dict[str, Any]) -> Path:
        folder = str(body.get("folder") or "").strip()
        if not folder:
            raise ValueError("Escolha a pasta local antes de configurar os filtros.")
        root = Path(folder).expanduser()
        if not root.is_dir():
            raise ValueError("Selecione uma pasta local válida.")
        return root

    def load_filters(self) -> None:
        current = filters_module.load(self._filters_root(self.read_json()))
        self.send_json({"filters": current.to_json(), "active": current.active_rules})

    def save_filters(self) -> None:
        body = self.read_json()
        root = self._filters_root(body)
        data = body.get("filters")
        if not isinstance(data, dict):
            raise ValueError("Informe os filtros.")
        current = filters_module.Filters.from_json(data)
        filters_module.save(root, current)
        self.send_json({"filters": current.to_json(), "active": current.active_rules})

    def list_folders(self) -> None:
        body = self.read_json()
        requested = str(body.get("path") or Path.home())
        current = Path(requested).expanduser().resolve()
        if not current.is_dir():
            raise ValueError("A pasta informada não existe ou não está acessível.")
        try:
            directories = sorted(
                (
                    {"name": child.name, "path": str(child.resolve())}
                    for child in current.iterdir()
                    if child.is_dir() and not child.name.startswith(".")
                ),
                key=lambda item: item["name"].casefold(),
            )
        except PermissionError as exc:
            raise ValueError("Sem permissão para visualizar esta pasta.") from exc
        parent = current.parent if current.parent != current else None
        self.send_json(
            {
                "path": str(current),
                "parent": str(parent) if parent else "",
                "directories": directories,
            }
        )

    @staticmethod
    def _refresh_systems(entity_id: str) -> list[AccessOption]:
        api = STATE.api
        if api is None:
            raise ValueError("Faça a autenticação primeiro.")
        base = next((item for item in STATE.accesses if item.entity_id == entity_id), None)
        if base is None:
            raise ValueError("Selecione uma entidade válida.")
        STATE.update("Consultando os sistemas permitidos para a entidade...", True)
        systems = api.list_permitted_systems(base)
        with STATE.lock:
            if STATE.api is None:
                raise SessionExpiredError("Sessão expirada ou acesso não autorizado.")
            if STATE.api is not api:
                raise StaleOperationError()
            existing = {
                item.system_id: item
                for item in STATE.accesses
                if item.entity_id == entity_id and item.system_id
            }
            systems = [
                replace(
                    existing.get(item.system_id, item),
                    system_name=item.system_name,
                )
                for item in systems
            ]
            STATE.accesses = [item for item in STATE.accesses if item.entity_id != entity_id]
            STATE.accesses.extend(systems)
        STATE.update(f"{len(systems)} sistema(s) disponível(is) para a entidade.", False)
        return systems

    def load_systems(self) -> None:
        body = self.read_json()
        self._refresh_systems(str(body.get("entity", "")))
        self.send_json(STATE.public())

    # ------------------------------------------------------- sincronização automática

    @staticmethod
    def _auto_context(body: dict[str, Any]) -> tuple[str, Path]:
        entity = str(body.get("entity") or "")
        if entity not in STATE.orchestrator_entities and not any(
            item.entity_id == entity and _is_orchestrator(item) for item in STATE.accesses
        ):
            raise ValueError("Selecione uma entidade com acesso ao Orquestrador.")
        folder = str(body.get("folder") or "").strip()
        root = Path(folder).expanduser() if folder else None
        if root is None or not root.is_dir():
            raise ValueError("Escolha a pasta raiz dos projetos.")
        return entity, root.resolve()

    @staticmethod
    def _plan_rows(plans: list[Any]) -> list[dict[str, Any]]:
        return [
            {
                "system": plan.system,
                "access": plan.access_index,
                "folder": str(plan.folder) if plan.folder else "",
                "base": str(plan.base) if plan.base else "",
                "host": plan.remote.host if plan.remote else "",
                "hasToken": bool(plan.remote and (not plan.remote.host or STATE.tokens.get(plan.remote.host))),
                "problem": plan.problem,
            }
            for plan in plans
        ]

    def auto_plan(self) -> None:
        STATE.begin_operation()
        body = self.read_json()
        entity, root = self._auto_context(body)
        systems = self._refresh_systems(entity)
        saved = dict(STATE.preferences.get("projectFolders", {}))
        overrides = body.get("folders")
        if isinstance(overrides, dict):
            saved.update({str(k): v.strip() for k, v in overrides.items() if isinstance(v, str) and v.strip()})
            STATE.preferences = preferences.save({"projectFolders": saved})
        STATE.update("Procurando as pastas dos projetos...", True)
        plans = [
            plan_project(root, item.system_name, STATE.accesses.index(item), saved)
            for item in sorted(systems, key=lambda value: value.system_name.casefold())
            if item.system_id or item.system_name != "Sistema não identificado"
        ]
        STATE.update(f"{sum(plan.ready for plan in plans)} de {len(plans)} projeto(s) localizado(s).", False)
        self.send_json({"projects": self._plan_rows(plans)})

    def save_gitlab_token(self) -> None:
        body = self.read_json()
        host = str(body.get("host") or "").strip().lower()
        token = str(body.get("token") or "").strip()
        if not host or not token:
            raise ValueError("Informe o token do GitLab.")
        try:
            user = GitLab(host, token).current_user()
        except GitLabError as exc:
            raise ValueError(str(exc)) from exc
        persisted = STATE.tokens.save(host, token)
        self.send_json({"user": str(user.get("name") or user.get("username") or ""), "persisted": persisted})

    def remove_gitlab_token(self) -> None:
        host = str(self.read_json().get("host") or "").strip().lower()
        if not host:
            raise ValueError("Informe o servidor do GitLab.")
        STATE.tokens.delete(host)
        self.send_json({"removed": True})

    def auto_preview(self) -> None:
        """Arquivos que cada projeto receberia, sem gravar nada nem mexer no Git."""
        STATE.begin_operation()
        body = self.read_json()
        if STATE.api is None:
            raise ValueError("Faça a autenticação primeiro.")
        _entity, root = self._auto_context(body)
        kinds = [kind for flag, kind in AUTO_KINDS if body.get(flag, True)]
        requested = body.get("projects")
        if not kinds or not isinstance(requested, list) or not requested:
            raise ValueError("Selecione ao menos um projeto e um tipo de artefato.")
        saved = STATE.preferences.get("projectFolders", {})
        projects = []
        for item in requested:
            STATE.ensure_not_cancelled()
            index = int(item.get("access", -1)) if isinstance(item, dict) else -1
            if not 0 <= index < len(STATE.accesses):
                continue
            access = STATE.accesses[index]
            plan = plan_project(root, access.system_name, index, saved)
            row: dict[str, Any] = {"system": access.system_name, "files": [], "problems": 0, "error": plan.problem}
            if plan.ready and plan.base is not None:
                STATE.update(f"{access.system_name}: consultando o Studio...", True)
                try:
                    STATE.api.select_access(access)
                    changes = autosync.collect_changes(
                        STATE.api, plan.base, kinds, lambda text: STATE.update(text, True), STATE.cancelled
                    )
                except (StudioApiError, OSError, ValueError) as exc:
                    row["error"] = str(exc)
                    changes = []
                repo = plan.repo or plan.base
                for change in changes:
                    if change.status in (ChangeKind.CREATE, ChangeKind.UPDATE) and change.path is not None:
                        row["files"].append({"path": autosync.relative_path(change.path, repo), "action": change.status.value})
                    elif change.status in (ChangeKind.CONFLICT, ChangeKind.ERROR):
                        row["problems"] += 1
            projects.append(row)
        STATE.update("Prévia pronta.", False)
        self.send_json({"projects": projects})

    def auto_run(self) -> None:
        STATE.begin_operation()
        body = self.read_json()
        if STATE.api is None:
            raise ValueError("Faça a autenticação primeiro.")
        entity, root = self._auto_context(body)
        branch = str(body.get("branch") or "").strip()
        if not branch:
            raise ValueError("Informe o nome da branch.")
        commit_message(branch)  # exige a chave do chamado no nome
        kinds = [kind for flag, kind in AUTO_KINDS if body.get(flag, True)]
        if not kinds:
            raise ValueError("Selecione ao menos um tipo de artefato.")
        requested = body.get("projects")
        if not isinstance(requested, list) or not requested:
            raise ValueError("Selecione ao menos um projeto.")
        saved = dict(STATE.preferences.get("projectFolders", {}))
        for item in requested:
            if isinstance(item, dict) and item.get("folder") and item.get("system"):
                saved[str(item["system"])] = str(item["folder"]).strip()
        STATE.preferences = preferences.save({"projectFolders": saved, "folder": str(root), "entity": entity})
        results = []
        for item in requested:
            STATE.ensure_not_cancelled()
            access_index = int(item.get("access", -1)) if isinstance(item, dict) else -1
            if not 0 <= access_index < len(STATE.accesses):
                continue
            access = STATE.accesses[access_index]
            plan = plan_project(root, access.system_name, access_index, saved)
            files = item.get("files") if isinstance(item, dict) else None
            only = {str(path) for path in files} if isinstance(files, list) else None
            token = STATE.tokens.get(plan.remote.host) if plan.remote else ""
            STATE.update(f"{access.system_name}: iniciando...", True)
            results.append(autosync.run_project(
                STATE.api, access, plan, branch, kinds, token,
                progress=lambda text: STATE.update(text, True), cancelled=STATE.cancelled, only=only,
            ))
        history.add([
            {
                "system": r.system, "branch": branch, "mergeRequest": r.merge_request,
                "files": r.written, "message": r.message,
            }
            for r in results if r.merge_request
        ])
        done = sum(result.status == autosync.DONE for result in results)
        STATE.update(f"Concluído: {done} MR(s) aberto(s) em {len(results)} projeto(s).", False)
        self.send_json({"results": [
            {"system": r.system, "status": r.status, "message": r.message, "mergeRequest": r.merge_request}
            for r in results
        ]})

    def analyze(self) -> None:
        STATE.begin_operation()
        body = self.read_json()
        if STATE.api is None:
            raise ValueError("Faça a autenticação primeiro.")
        access_index = int(body.get("access", -1))
        if not 0 <= access_index < len(STATE.accesses):
            raise ValueError("Selecione uma entidade.")
        folder = str(body.get("folder") or "").strip()
        if not folder:
            raise ValueError("Escolha a pasta local antes de analisar as diferenças.")
        root = Path(folder).expanduser()
        if not root.is_dir():
            raise ValueError("Selecione uma pasta local válida.")
        kinds = []
        if body.get("job"):
            kinds.append(ArtifactKind.JOB)
        if body.get("component"):
            kinds.append(ArtifactKind.COMPONENT)
        if body.get("critique"):
            kinds.append(ArtifactKind.CRITIQUE)
        if body.get("dynamicSource"):
            kinds.append(ArtifactKind.DYNAMIC_SOURCE)
        if body.get("report"):
            kinds.append(ArtifactKind.REPORT)
        if not kinds:
            raise ValueError("Selecione ao menos um tipo de artefato.")
        STATE.update("Selecionando a entidade...", True)
        STATE.api.select_access(STATE.accesses[access_index])
        STATE.ensure_not_cancelled()
        STATE.root = root
        STATE.last_backup_id = BackupStore().latest_applied(root)
        # Lido antes da listagem: um arquivo inválido interrompe a análise sem consultar o Studio.
        active_filters = filters_module.load(root)
        STATE.api.cache_hits = 0
        STATE.api.cache_misses = 0
        summaries: list[tuple[ArtifactKind, dict[str, Any]]] = []
        synchronizer = Synchronizer(STATE.api, root)
        names: list[str] = []
        ignored = 0
        STATE.update("Carregando a lista de scripts...", True)
        for kind in kinds:
            STATE.ensure_not_cancelled()
            kind_summaries = STATE.api.list_artifact_summaries(kind)
            total = len(kind_summaries)
            STATE.ensure_not_cancelled()
            kind_summaries = [item for item in kind_summaries if active_filters.accepts(item)]
            ignored += total - len(kind_summaries)
            summaries.extend((kind, summary) for summary in kind_summaries)
            for summary in kind_summaries:
                title = str(summary.get("titulo") or summary.get("title") or summary.get("nome") or "")
                try:
                    names.append(synchronizer.remote_filename_key(kind, title))
                except ValueError:
                    pass
        STATE.summaries = summaries
        STATE.ignored_by_filters = ignored
        STATE.changes = [None] * len(summaries)
        STATE.duplicate_names = {name for name, count in Counter(names).items() if count > 1}
        filtered = f" {ignored} ignorado(s) pelos filtros." if ignored else ""
        STATE.update(
            f"Lista carregada: {len(summaries)} item(ns).{filtered} Abra uma página para analisar seu conteúdo.",
            False,
        )
        self.send_json(STATE.public())

    def load_page(self) -> None:
        STATE.begin_operation()
        if STATE.api is None or STATE.root is None or not STATE.summaries:
            raise ValueError("Execute a análise antes de carregar uma página.")
        body = self.read_json()
        requested = body.get("changes")
        if not isinstance(requested, list):
            raise ValueError("Informe os itens da página.")
        indexes = sorted({
            int(value) for value in requested
            if (isinstance(value, int) or (isinstance(value, str) and value.isdigit()))
            and 0 <= int(value) < len(STATE.summaries)
        })
        missing = [index for index in indexes if STATE.changes[index] is None]
        if missing:
            STATE.update(f"Carregando conteúdo de {len(missing)} item(ns) desta página...", True)
            selected = [STATE.summaries[index] for index in missing]
            analyzed = Synchronizer(STATE.api, STATE.root).analyze_summaries(
                selected,
                duplicate_names=STATE.duplicate_names,
                progress=lambda value: STATE.update(value, True),
                cancelled=STATE.cancelled,
            )
            for index, change in zip(missing, analyzed):
                STATE.changes[index] = change
        STATE.update(
            "Página analisada. "
            f"Cache: {STATE.api.cache_hits} reutilizado(s), {STATE.api.cache_misses} baixado(s).",
            False,
        )
        self.send_json({"loaded": len(missing)})

    def apply_changes(self) -> None:
        STATE.begin_operation()
        if STATE.api is None or STATE.root is None or not STATE.changes:
            raise ValueError("Execute a análise antes de sincronizar.")
        body = self.read_json()
        requested = body.get("changes")
        if not isinstance(requested, list):
            raise ValueError("Selecione ao menos um script para sincronizar.")
        selected_indexes = {
            int(value)
            for value in requested
            if isinstance(value, int) or (isinstance(value, str) and value.isdigit())
        }
        selected = [
            change
            for index, change in enumerate(STATE.changes)
            if index in selected_indexes and change is not None
            and change.status in (ChangeKind.CREATE, ChangeKind.UPDATE)
        ]
        if not selected:
            raise ValueError("Selecione ao menos um script novo ou atualizado.")
        details = [
            {
                "title": change.artifact.title if change.artifact else "Script sem título",
                "kind": change.artifact.kind.value if change.artifact else "",
                "action": change.status.value,
                "path": str(change.path) if change.path else "",
            }
            for change in selected
        ]
        applied_indexes = {
            index
            for index, change in enumerate(STATE.changes)
            if index in selected_indexes and change is not None
            and change.status in (ChangeKind.CREATE, ChangeKind.UPDATE)
        }
        STATE.update("Gravando arquivos com segurança...", True)
        synchronizer = Synchronizer(STATE.api, STATE.root)
        # Itens já iguais ao Studio ganham a revisão atual como base das próximas comparações.
        count = synchronizer.apply(
            selected,
            cancelled=STATE.cancelled,
            require_directory_preview=True,
            adopt=[
                change for change in STATE.changes
                if change is not None and change.status is ChangeKind.UNCHANGED and change.artifact is not None
            ],
        )
        STATE.last_backup_id = synchronizer.last_backup_id
        for index in applied_indexes:
            change = STATE.changes[index]
            if change is not None:
                STATE.changes[index] = replace(change, status=ChangeKind.UNCHANGED)
        STATE.update(f"Sincronização concluída: {count} arquivo(s) gravado(s).", False)
        self.send_json({
            "written": count,
            "created": sum(item["action"] == ChangeKind.CREATE.value for item in details),
            "updated": sum(item["action"] == ChangeKind.UPDATE.value for item in details),
            "items": details,
            "remaining": len(STATE.changes),
        })

    @staticmethod
    def _indexes(value: Any) -> set[int]:
        if not isinstance(value, list):
            return set()
        return {
            int(item) for item in value
            if (isinstance(item, int) and not isinstance(item, bool)) or (isinstance(item, str) and item.isdigit())
        }

    def undo_changes(self) -> None:
        STATE.begin_operation()
        if STATE.api is None or STATE.root is None or not STATE.last_backup_id:
            raise ValueError("Não há uma sincronização desta sessão para desfazer.")
        STATE.update("Restaurando os arquivos anteriores...", True)
        STATE.ensure_not_cancelled()
        count = Synchronizer(STATE.api, STATE.root).undo(STATE.last_backup_id)
        STATE.last_backup_id = ""
        STATE.summaries = []
        STATE.changes = []
        STATE.duplicate_names = set()
        STATE.update(f"Última sincronização desfeita: {count} arquivo(s) restaurado(s).", False)
        self.send_json({"restored": count})


def run() -> None:
    STATE.preferences = preferences.load()
    existing = running_instance_url()
    if existing:
        webbrowser.open(existing)
        return
    server = ThreadingHTTPServer(("127.0.0.1", 0), Handler)
    url = f"http://127.0.0.1:{server.server_port}"
    register_running_instance(server.server_port)
    threading.Timer(0.5, lambda: webbrowser.open(url)).start()
    try:
        server.serve_forever()
    finally:
        clear_running_instance(server.server_port)
        server.server_close()

