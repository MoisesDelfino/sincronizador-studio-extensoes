from __future__ import annotations

import os
import subprocess
import tempfile
import unittest
import unittest.mock
from pathlib import Path

from tools.studio_sync import autosync
from tools.studio_sync.credentials import TokenStore
from tools.studio_sync.gitflow import (
    Git, GitError, GitLabError, commit_message, parse_remote, ticket_from_branch,
)
from tools.studio_sync.models import AccessOption, ArtifactKind, RemoteArtifact
from tools.studio_sync.projects import base_folder, find_system_folder, norm, plan_project


def git(cwd: Path, *args: str) -> str:
    return subprocess.run(
        ["git", "-C", str(cwd), "-c", "user.name=T", "-c", "user.email=t@t", *args],
        check=True, capture_output=True, text=True,
    ).stdout.strip()


class FakeApi:
    def __init__(self, artifacts: list[RemoteArtifact]) -> None:
        self.artifacts = artifacts
        self.selected: list[str] = []

    def select_access(self, access: AccessOption) -> str:
        self.selected.append(access.system_name)
        return ""

    def list_artifact_summaries(self, kind: ArtifactKind) -> list[dict[str, str]]:
        return [{"titulo": a.title} for a in self.artifacts if a.kind is kind]

    def fetch_artifact(self, kind: ArtifactKind, summary: dict[str, str]) -> RemoteArtifact:
        return next(a for a in self.artifacts if a.title == summary["titulo"])


class FakeGitLab:
    created: list[tuple] = []

    def __init__(self, host: str, token: str) -> None:
        self.host = host

    def current_user(self) -> dict:
        return {"id": 7, "username": "eu"}

    def create_merge_request(self, project: str, source: str, target: str, title: str, assignee: int) -> str:
        FakeGitLab.created.append((project, source, target, title, assignee))
        return "https://gitlab.example/mr/1"


class PureFunctionTests(unittest.TestCase):
    def test_ticket_and_message(self) -> None:
        self.assertEqual("COM-1234", ticket_from_branch("feature/com-1234-ajuste"))
        self.assertEqual("#:COM-1234: Atualiza artefatos no git", commit_message("COM-1234"))
        with self.assertRaises(GitError):
            ticket_from_branch("minha-branch")

    def test_parse_remote(self) -> None:
        for url in ("https://gitlab.x.com/g/s/p.git", "git@gitlab.x.com:g/s/p.git", "ssh://git@gitlab.x.com:22/g/s/p"):
            remote = parse_remote(url)
            self.assertEqual(("gitlab.x.com", "g/s/p"), (remote.host, remote.project_path))

    def test_norm_and_discovery(self) -> None:
        self.assertEqual("prestacaocontas", norm("Prestação de Contas"))
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            (root / "Orquestrador" / "PrestacaoContas" / "scripts").mkdir(parents=True)
            (root / "Compras").mkdir()
            self.assertEqual(root / "Orquestrador" / "PrestacaoContas", find_system_folder(root, "Prestação de Contas"))
            self.assertEqual(root / "Compras", find_system_folder(root, "compras"))
            self.assertIsNone(find_system_folder(root, "Frotas"))
            self.assertEqual(
                root / "Orquestrador" / "PrestacaoContas" / "scripts",
                base_folder(root / "Orquestrador" / "PrestacaoContas"),
            )
            self.assertEqual(root / "Compras", base_folder(root / "Compras"))

    def test_token_store_memory_only(self) -> None:
        store = TokenStore(use_system=False)
        self.assertFalse(store.save("GitLab.X", "abc"))
        self.assertEqual("abc", store.get("gitlab.x"))


class FlowTests(unittest.TestCase):
    def setUp(self) -> None:
        identity = {
            "GIT_AUTHOR_NAME": "T", "GIT_AUTHOR_EMAIL": "t@t",
            "GIT_COMMITTER_NAME": "T", "GIT_COMMITTER_EMAIL": "t@t",
        }
        patcher = unittest.mock.patch.dict(os.environ, identity)
        patcher.start()
        self.addCleanup(patcher.stop)
        self._tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self._tmp.cleanup)
        tmp = Path(self._tmp.name)
        self.remote = tmp / "remote.git"
        subprocess.run(["git", "init", "-q", "--bare", "-b", "main", str(self.remote)], check=True)
        seed = tmp / "seed"
        subprocess.run(["git", "clone", "-q", str(self.remote), str(seed)], check=True, capture_output=True)
        git(seed, "checkout", "-q", "-b", "main")
        (seed / "scripts").mkdir()
        (seed / "scripts" / "Antigo.groovy").write_text("velho", encoding="utf-8")
        git(seed, "add", "-A")
        git(seed, "commit", "-q", "-m", "inicial")
        git(seed, "push", "-q", "-u", "origin", "main")
        self.root = tmp / "projetos"
        (self.root / "Compras").mkdir(parents=True)
        subprocess.run(["git", "clone", "-q", str(self.remote), str(self.root / "Compras")], check=True, capture_output=True)
        self.project = self.root / "Compras"
        self.access = AccessOption("E", "1", "2", "10", "Compras")
        FakeGitLab.created = []

    def run_flow(self, artifacts: list[RemoteArtifact], branch: str = "feature/COM-1234",
                 only: set[str] | None = None) -> autosync.ProjectResult:
        plan = plan_project(self.root, "Compras", 0)
        # O remote é um caminho local: usa um host fictício só para o MR.
        from dataclasses import replace
        from tools.studio_sync.gitflow import Remote
        plan = replace(plan, remote=Remote("gitlab.example", "g/compras"))
        return autosync.run_project(
            FakeApi(artifacts), self.access, plan, branch, [ArtifactKind.JOB], "tok", FakeGitLab, only=only,
        )

    def test_plan_uses_scripts_folder_and_repo(self) -> None:
        plan = plan_project(self.root, "Compras", 0)
        self.assertTrue(plan.ready)
        self.assertEqual(self.project / "scripts", plan.base)
        self.assertEqual(self.project.resolve(), plan.repo)

    def test_creates_branch_commit_push_and_mr(self) -> None:
        result = self.run_flow([RemoteArtifact(ArtifactKind.JOB, "Novo", "1", "5", "codigo")])
        self.assertEqual(autosync.DONE, result.status, result.message)
        self.assertEqual("https://gitlab.example/mr/1", result.merge_request)
        self.assertEqual(("g/compras", "feature/COM-1234", "main", "#:COM-1234: Atualiza artefatos no git", 7),
                         FakeGitLab.created[0])
        self.assertEqual("#:COM-1234: Atualiza artefatos no git", git(self.project, "log", "-1", "--format=%s"))
        self.assertIn("feature/COM-1234", git(self.remote, "branch", "--list"))
        self.assertTrue((self.project / "scripts" / "Novo.groovy").is_file())

    def test_only_selected_files_are_written_and_committed(self) -> None:
        artifacts = [
            RemoteArtifact(ArtifactKind.JOB, "Um", "1", "5", "a"),
            RemoteArtifact(ArtifactKind.JOB, "Dois", "2", "6", "b"),
        ]
        result = self.run_flow(artifacts, only={"scripts/Um.groovy"})
        self.assertEqual(autosync.DONE, result.status, result.message)
        self.assertTrue((self.project / "scripts" / "Um.groovy").is_file())
        self.assertFalse((self.project / "scripts" / "Dois.groovy").exists())

    def test_legacy_artifact_folders_never_enter_the_commit(self) -> None:
        legacy = self.project / "scripts" / "Scripts" / "1_Antigo"
        legacy.mkdir(parents=True)
        for name in ("codigo.groovy", "metadados.json", "parametros.json", "historico.json"):
            (legacy / name).write_text("x", encoding="utf-8")
        result = self.run_flow([RemoteArtifact(ArtifactKind.JOB, "Novo", "2", "5", "codigo")])
        self.assertEqual(autosync.DONE, result.status, result.message)
        committed = git(self.project, "show", "--name-only", "--format=", "HEAD")
        self.assertIn("scripts/Novo.groovy", committed)
        self.assertNotIn("1_Antigo", committed)
        self.assertTrue((legacy / "historico.json").is_file())  # o disco não é tocado

    def test_no_changes_returns_to_main_and_drops_branch(self) -> None:
        artifacts = [RemoteArtifact(ArtifactKind.JOB, "Antigo", "1", "5", "velho")]
        result = self.run_flow(artifacts)
        self.assertEqual(autosync.NO_CHANGES, result.status, result.message)
        self.assertEqual("main", git(self.project, "rev-parse", "--abbrev-ref", "HEAD"))
        self.assertEqual("", git(self.project, "branch", "--list", "feature/COM-1234"))
        self.assertEqual([], FakeGitLab.created)

    def test_dirty_repository_is_refused(self) -> None:
        (self.project / "scripts" / "Antigo.groovy").write_text("editado", encoding="utf-8")
        result = self.run_flow([])
        self.assertEqual(autosync.ERROR, result.status)
        self.assertIn("não commitadas", result.message)

    def test_branch_without_ticket_fails_before_touching_anything(self) -> None:
        result = self.run_flow([], branch="sem-chave")
        self.assertEqual(autosync.ERROR, result.status)
        self.assertIn("chave do chamado", result.message)


if __name__ == "__main__":
    unittest.main()
