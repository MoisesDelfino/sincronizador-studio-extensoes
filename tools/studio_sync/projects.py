"""Descoberta da pasta de cada sistema dentro da pasta raiz dos projetos."""

from __future__ import annotations

import re
import unicodedata
from dataclasses import dataclass
from pathlib import Path

from .gitflow import Git, GitError, Remote

SKIP = {"node_modules", "__pycache__", "venv", ".venv"}
MAX_DEPTH = 2
BASE_FOLDER_NAME = "scripts"
CONNECTORS = {"de", "da", "do", "das", "dos", "e"}


def norm(text: str) -> str:
    """Só letras e números, sem acento nem maiúsculas ("Prestação de Contas" = "PrestacaoContas")."""
    decomposed = unicodedata.normalize("NFD", text)
    stripped = "".join(char for char in decomposed if not unicodedata.combining(char))
    words = re.findall(r"[a-z0-9]+", stripped.casefold())
    return "".join(word for word in words if word not in CONNECTORS)


def _subdirectories(folder: Path) -> list[Path]:
    try:
        return sorted(
            (child for child in folder.iterdir()
             if child.is_dir() and not child.name.startswith(".") and child.name not in SKIP),
            key=lambda item: item.name.casefold(),
        )
    except OSError:
        return []


def find_system_folder(root: Path, system_name: str) -> Path | None:
    """Pasta do sistema até 2 níveis abaixo da raiz (ou a própria raiz, se tiver o nome dele)."""
    wanted = norm(system_name)
    if not wanted:
        return None
    if norm(root.name) == wanted:
        return root
    level = [root]
    partial: list[Path] = []
    for _depth in range(MAX_DEPTH):
        next_level: list[Path] = []
        for folder in level:
            for child in _subdirectories(folder):
                name = norm(child.name)
                if name == wanted:
                    return child
                if len(name) >= 4 and (wanted in name or name in wanted):
                    partial.append(child)
                next_level.append(child)
        level = next_level
    return partial[0] if len(partial) == 1 else None


def base_folder(project: Path) -> Path:
    """A pasta `scripts` do projeto, se existir; senão o próprio projeto."""
    for child in _subdirectories(project):
        if child.name.casefold() == BASE_FOLDER_NAME:
            return child
    return project


@dataclass(frozen=True)
class ProjectPlan:
    system: str
    access_index: int
    folder: Path | None = None
    base: Path | None = None
    repo: Path | None = None
    remote: Remote | None = None
    problem: str = ""

    @property
    def ready(self) -> bool:
        return not self.problem


def plan_project(
    root: Path, system: str, access_index: int, saved: dict[str, str] | None = None
) -> ProjectPlan:
    chosen = (saved or {}).get(system)
    folder = Path(chosen).expanduser() if chosen else find_system_folder(root, system)
    if folder is None or not folder.is_dir():
        return ProjectPlan(system, access_index, problem=f"Pasta do sistema não encontrada em {root}.")
    base = folder if chosen else base_folder(folder)
    git = Git(base)
    repo = git.toplevel()
    if repo is None:
        return ProjectPlan(system, access_index, folder, base, problem="A pasta não está em um repositório Git.")
    try:
        remote = git.remote()
    except GitError as exc:
        return ProjectPlan(system, access_index, folder, base, repo, problem=str(exc))
    return ProjectPlan(system, access_index, folder, base, repo, remote)
