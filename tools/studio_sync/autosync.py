"""Sincronização automática: Studio → pasta do projeto → branch, commit, push e MR."""

from __future__ import annotations

import re
from collections import Counter
from collections.abc import Callable
from dataclasses import dataclass
from pathlib import Path
from typing import Any

from . import filters as filters_module
from .api import SessionExpiredError, StudioApiError
from .gitflow import Git, GitError, GitLab, GitLabError, commit_message
from .models import AccessOption, ArtifactKind, ChangeKind
from .projects import ProjectPlan
from .sync import Synchronizer

DONE = "CONCLUIDO"
NO_CHANGES = "SEM_ALTERACOES"
ERROR = "ERRO"


@dataclass(frozen=True)
class ProjectResult:
    system: str
    status: str
    message: str
    written: int = 0
    merge_request: str = ""


def collect_changes(api: Any, base: Path, kinds: list[ArtifactKind],
                    progress: Callable[[str], None], cancelled: Callable[[], bool]) -> list:
    """Analisa todos os artefatos dos tipos informados (respeitando os filtros da pasta)."""
    active = filters_module.load(base)
    synchronizer = Synchronizer(api, base)
    summaries: list[tuple[ArtifactKind, dict[str, Any]]] = []
    names: list[str] = []
    for kind in kinds:
        if cancelled():
            raise RuntimeError("Operação cancelada pelo usuário.")
        for summary in api.list_artifact_summaries(kind):
            if not active.accepts(summary):
                continue
            summaries.append((kind, summary))
            title = str(summary.get("titulo") or summary.get("title") or summary.get("nome") or "")
            try:
                names.append(synchronizer.remote_filename_key(kind, title))
            except ValueError:
                pass
    duplicates = {name for name, count in Counter(names).items() if count > 1}
    return synchronizer.analyze_summaries(
        summaries, duplicate_names=duplicates, progress=progress, cancelled=cancelled
    )


LEGACY_FOLDER = re.compile(r"^\d+_")
LEGACY_FILES = ("metadados.json", "parametros.json", "historico.json")


def legacy_folders(base: Path) -> tuple[Path, ...]:
    """Pastas `<id>_<Título>/` do formato anterior (metadados, parâmetros e histórico): nunca vão para o Git."""
    found: list[Path] = []
    for folder in base.rglob("*"):
        if (
            folder.is_dir() and LEGACY_FOLDER.match(folder.name)
            and any((folder / name).is_file() for name in LEGACY_FILES)
        ):
            found.append(folder)
    return tuple(found)


def relative_path(path: Path, repo: Path) -> str:
    try:
        return str(path.relative_to(repo))
    except ValueError:
        return str(path)


def run_project(
    api: Any,
    access: AccessOption,
    plan: ProjectPlan,
    branch: str,
    kinds: list[ArtifactKind],
    token: str,
    gitlab_factory: Callable[[str, str], GitLab] = GitLab,
    progress: Callable[[str], None] = lambda _message: None,
    cancelled: Callable[[], bool] = lambda: False,
    only: set[str] | None = None,
) -> ProjectResult:
    system = plan.system
    if not plan.ready or plan.base is None or plan.repo is None or plan.remote is None:
        return ProjectResult(system, ERROR, plan.problem)
    created_branch = False
    git = Git(plan.repo, token)
    default = ""
    try:
        message = commit_message(branch)  # valida o nome da branch antes de mexer em qualquer coisa
        if not token:
            return ProjectResult(system, ERROR, f"Informe o token do GitLab ({plan.remote.host}).")
        gitlab = gitlab_factory(plan.remote.host, token)
        user = gitlab.current_user()
        progress(f"{system}: atualizando a branch principal...")
        if not git.is_clean():
            return ProjectResult(system, ERROR, "O repositório tem alterações não commitadas. Commite ou descarte antes.")
        default = git.update_default()
        git.checkout_branch(branch)
        created_branch = True
        progress(f"{system}: consultando o Studio...")
        api.select_access(access)
        changes = collect_changes(api, plan.base, kinds, lambda text: progress(f"{system}: {text}"), cancelled)
        selected = [
            c for c in changes
            if c.status in (ChangeKind.CREATE, ChangeKind.UPDATE) and c.path is not None
            and (only is None or relative_path(c.path, plan.repo) in only)
        ]
        problems = sum(c.status in (ChangeKind.CONFLICT, ChangeKind.ERROR) for c in changes)
        note = f" {problems} item(ns) com conflito/erro não foram alterados." if problems else ""
        written = Synchronizer(api, plan.base).apply(selected, cancelled=cancelled) if selected else 0
        progress(f"{system}: gravando no Git...")
        if not git.commit_all(plan.base, message, legacy_folders(plan.base)):
            git.abandon(branch, default)
            return ProjectResult(system, NO_CHANGES, "Sem alterações em relação ao Git." + note)
        git.push(branch)
        url = gitlab.create_merge_request(plan.remote.project_path, branch, default, message, int(user["id"]))
        return ProjectResult(system, DONE, f"{written} arquivo(s) atualizado(s)." + note, written, url)
    except SessionExpiredError:
        raise
    except (GitError, GitLabError, StudioApiError, OSError, ValueError, RuntimeError) as exc:
        if created_branch and default and not _has_commits(git, default):
            git.abandon(branch, default)
        return ProjectResult(system, ERROR, str(exc))


def _has_commits(git: Git, default: str) -> bool:
    try:
        return bool(git.run("rev-list", f"{default}..HEAD", check=False))
    except GitError:
        return True
