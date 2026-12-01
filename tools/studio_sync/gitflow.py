"""Operações de Git e GitLab usadas pela sincronização automática."""

from __future__ import annotations

import base64
import os
import re
import subprocess
from dataclasses import dataclass
from pathlib import Path
from typing import Any
from urllib.parse import quote, urlparse

import requests

COMMIT_TEXT = "Atualiza artefatos no git"
TICKET = re.compile(r"[A-Za-z][A-Za-z0-9]*-\d+")


class GitError(RuntimeError):
    pass


class GitLabError(RuntimeError):
    pass


def ticket_from_branch(branch: str) -> str:
    """Chave do chamado no nome da branch (feature/com-1234-ajuste → COM-1234)."""
    match = TICKET.search(branch)
    if not match:
        raise GitError(
            f"O nome da branch '{branch}' não tem a chave do chamado (por exemplo COM-1234)."
        )
    return match.group(0).upper()


def commit_message(branch: str) -> str:
    return f"#:{ticket_from_branch(branch)}: {COMMIT_TEXT}"


@dataclass(frozen=True)
class Remote:
    host: str
    project_path: str


def parse_remote(url: str) -> Remote:
    """Servidor e caminho do projeto a partir do remote (https, ssh:// ou scp-like)."""
    url = url.strip()
    scp = re.match(r"^[\w.-]+@([\w.-]+):(?!//)(.+)$", url)
    if scp:
        host, path = scp.group(1), scp.group(2)
    else:
        parsed = urlparse(url)
        if not parsed.hostname:
            if url.startswith(("/", ".", "file:")) or re.match(r"^[A-Za-z]:[\\/]", url):
                return Remote("", url)  # remote em disco: sem servidor para criar MR
            raise GitError(f"Não foi possível entender o remote '{url}'.")
        host, path = parsed.hostname, parsed.path
    path = path.strip("/")
    if path.endswith(".git"):
        path = path[:-4]
    if not path:
        raise GitError(f"Não foi possível entender o remote '{url}'.")
    return Remote(host.lower(), path)


class Git:
    def __init__(self, directory: Path, token: str = "") -> None:
        self.directory = directory
        self.token = token

    def _env(self) -> dict[str, str]:
        env = dict(os.environ)
        env["GIT_TERMINAL_PROMPT"] = "0"
        env["LC_ALL"] = "C"
        if self.token:
            # Credencial só no ambiente do processo: não vai para a linha de comando nem para o .git/config.
            basic = base64.b64encode(f"oauth2:{self.token}".encode()).decode()
            env.update({
                "GIT_CONFIG_COUNT": "1",
                "GIT_CONFIG_KEY_0": "http.extraHeader",
                "GIT_CONFIG_VALUE_0": f"Authorization: Basic {basic}",
            })
        return env

    def _execute(self, args: tuple[str, ...]) -> subprocess.CompletedProcess[str]:
        try:
            return subprocess.run(
                ["git", "-C", str(self.directory), *args],
                capture_output=True, text=True, encoding="utf-8", errors="replace",
                env=self._env(), timeout=300,
            )
        except FileNotFoundError as exc:
            raise GitError("O Git não está instalado ou não está no PATH.") from exc
        except subprocess.TimeoutExpired as exc:
            raise GitError(f"git {args[0]} demorou demais e foi interrompido.") from exc

    def run(self, *args: str, check: bool = True) -> str:
        result = self._execute(args)
        if check and result.returncode != 0:
            detail = (result.stderr or result.stdout).strip()
            if self.token:
                detail = detail.replace(self.token, "***")
            raise GitError(f"git {' '.join(args[:2])} falhou: {detail}")
        return result.stdout.strip()

    def toplevel(self) -> Path | None:
        try:
            out = self.run("rev-parse", "--show-toplevel", check=False)
        except GitError:
            return None
        return Path(out).resolve() if out else None

    def remote(self) -> Remote:
        return parse_remote(self.run("remote", "get-url", "origin"))

    def is_clean(self) -> bool:
        return not self.run("status", "--porcelain", "--untracked-files=no")

    def current_branch(self) -> str:
        return self.run("rev-parse", "--abbrev-ref", "HEAD")

    def default_branch(self) -> str:
        """main ou master do remote, conforme o que existir."""
        head = self.run("symbolic-ref", "--short", "refs/remotes/origin/HEAD", check=False)
        if head.startswith("origin/"):
            return head[len("origin/"):]
        for name in ("main", "master"):
            if self.run("rev-parse", "--verify", "--quiet", f"refs/remotes/origin/{name}", check=False):
                return name
        raise GitError("O repositório não tem a branch main nem master no remote.")

    def update_default(self) -> str:
        """Atualiza a branch principal (git pull) e deixa-a em uso."""
        self.run("fetch", "origin")
        name = self.default_branch()
        self.run("checkout", name)
        self.run("pull", "--ff-only", "origin", name)
        return name

    def checkout_branch(self, branch: str) -> None:
        exists = self.run("rev-parse", "--verify", "--quiet", f"refs/heads/{branch}", check=False)
        if exists:
            self.run("checkout", branch)
        else:
            self.run("checkout", "-b", branch)

    def commit_all(self, path: Path, message: str, exclude: tuple[Path, ...] = ()) -> bool:
        """Commita as alterações dentro de `path`, exceto `exclude`; False quando não há o que commitar."""
        top = self.toplevel() or self.directory
        specs = [str(path)]
        for item in exclude:
            try:
                specs.append(f":(exclude,top){item.resolve().relative_to(top)}")
            except ValueError:
                continue
        self.run("add", "-A", "--", *specs)
        if self._execute(("diff", "--cached", "--quiet", "--", *specs)).returncode == 0:
            return False
        self.run("commit", "-m", message, "--", *specs)
        return True

    def push(self, branch: str) -> None:
        self.run("push", "-u", "origin", branch)

    def abandon(self, branch: str, default: str) -> None:
        """Volta à branch principal e apaga a branch local vazia."""
        self.run("checkout", default, check=False)
        self.run("branch", "-D", branch, check=False)


class GitLab:
    def __init__(self, host: str, token: str, session: requests.Session | None = None) -> None:
        self.host = host
        self.token = token
        self.session = session or requests.Session()
        self.base = f"https://{host}/api/v4"

    def _request(self, method: str, path: str, **kwargs: Any) -> requests.Response:
        try:
            response = self.session.request(
                method, f"{self.base}{path}", headers={"PRIVATE-TOKEN": self.token}, timeout=30, **kwargs
            )
        except requests.RequestException as exc:
            raise GitLabError(f"Falha ao falar com o GitLab ({self.host}): {exc}") from exc
        if response.status_code == 401:
            raise GitLabError(f"O token do GitLab ({self.host}) é inválido ou expirou.")
        return response

    def current_user(self) -> dict[str, Any]:
        response = self._request("GET", "/user")
        if response.status_code != 200:
            raise GitLabError(f"O GitLab recusou a consulta do usuário (HTTP {response.status_code}).")
        return response.json()

    def create_merge_request(
        self, project_path: str, source: str, target: str, title: str, assignee_id: int
    ) -> str:
        """Abre o MR atribuído a `assignee_id`; se já existir um aberto para a branch, devolve o dele."""
        project = quote(project_path, safe="")
        response = self._request("POST", f"/projects/{project}/merge_requests", json={
            "source_branch": source, "target_branch": target, "title": title, "assignee_id": assignee_id,
        })
        if response.status_code == 201:
            return str(response.json()["web_url"])
        if response.status_code == 409:
            existing = self._request("GET", f"/projects/{project}/merge_requests", params={
                "source_branch": source, "state": "opened",
            })
            if existing.status_code == 200 and existing.json():
                return str(existing.json()[0]["web_url"])
        try:
            detail = response.json().get("message")
        except ValueError:
            detail = response.text[:200]
        raise GitLabError(f"O GitLab não criou o MR (HTTP {response.status_code}): {detail}")
