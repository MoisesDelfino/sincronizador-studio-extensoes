from __future__ import annotations

import json
import os
import re
import shutil
import tempfile
import time
import unicodedata
from collections import Counter, defaultdict
from collections.abc import Callable, Iterable
from dataclasses import dataclass
from pathlib import Path

from . import parameters as parameter_rules
from . import revisions
from .api import PublishError, SessionExpiredError, StudioApi, StudioApiError
from .backup import BackupStore
from .models import ArtifactKind, ChangeKind, RemoteArtifact, SyncChange
from .parameters import ParameterError


INVALID_FILENAME_CHARACTERS = re.compile(r'[<>:"/\\|?*\x00-\x1f]')
WINDOWS_RESERVED_NAMES = {
    "CON", "PRN", "AUX", "NUL", *(f"COM{number}" for number in range(1, 10)),
    *(f"LPT{number}" for number in range(1, 10)),
}
DIRECTORY_ALIASES = {
    ArtifactKind.COMPONENT: {"Components"},
}


REVISION_POLL_ATTEMPTS = 10
MAX_FOLDER_TITLE = 80
METADATA_FILENAME = "metadados.json"
PARAMETERS_FILENAME = "parametros.json"
HISTORY_FILENAME = "historico.json"
ARTIFACT_FOLDER = re.compile(r"^(\d+)_")
SOURCE_FILENAMES = {kind.source_filename for kind in ArtifactKind}


def json_text(value: object) -> str:
    return json.dumps(value, indent=2, ensure_ascii=False) + "\n"


def read_text(path: Path | None) -> str | None:
    """Texto do arquivo com quebras de linha normalizadas; None quando não é um arquivo."""
    if path is None or not path.is_file():
        return None
    return path.read_text(encoding="utf-8")


def bundle(artifact: RemoteArtifact) -> dict[str, str]:
    """Arquivos da pasta do artefato; informação indisponível (None) não gera arquivo."""
    files = {artifact.kind.source_filename: artifact.source_code}
    if artifact.metadata is not None:
        files[METADATA_FILENAME] = json_text(artifact.metadata)
    if artifact.parameters is not None:
        files[PARAMETERS_FILENAME] = json_text(artifact.parameters)
    if artifact.history is not None:
        files[HISTORY_FILENAME] = json_text(artifact.history)
    return files


@dataclass(frozen=True)
class PushResult:
    PUBLISHED = "PUBLICADO"
    BLOCKED = "BLOQUEADO"
    NEEDS_CONFIRMATION = "CONFIRMAR"
    ERROR = "ERRO"

    change: SyncChange
    outcome: str
    message: str
    # Revisão criada pela publicação, quando o Studio já a informou.
    new_revision: str = ""


class Synchronizer:
    def __init__(self, api: StudioApi, root: Path, backups: BackupStore | None = None) -> None:
        self.api = api
        self.root = root.expanduser().resolve()
        self.backups = backups or BackupStore()
        self.last_backup_id = ""

    @staticmethod
    def _safe_title(title: str) -> str:
        safe_title = INVALID_FILENAME_CHARACTERS.sub(" - ", title.strip())
        safe_title = re.sub(r"\s+", " ", safe_title).strip(" .")
        if safe_title.upper() in WINDOWS_RESERVED_NAMES:
            safe_title = f"_{safe_title}"
        if not safe_title:
            raise ValueError(f"O título remoto {title!r} não pode ser usado como nome de arquivo.")
        return safe_title

    def _inside_root(self, path: Path, title: str) -> Path:
        path = path.resolve()
        if self.root != path and self.root not in path.parents:
            raise ValueError(f"O título aponta para fora da pasta escolhida: {title!r}")
        return path

    def _target(self, artifact: RemoteArtifact) -> Path:
        """Arquivo único do formato anterior, usado para localizar e migrar o legado."""
        filename = f"{self._safe_title(artifact.title)}{artifact.kind.extension}"
        return self._inside_root(self.root / artifact.kind.directory / filename, artifact.title)

    def artifact_folder(self, artifact: RemoteArtifact) -> Path:
        if not artifact.script_id.isdigit():
            raise ValueError(f"O artefato '{artifact.title}' não possui um ID numérico.")
        title = self._safe_title(artifact.title)[:MAX_FOLDER_TITLE].rstrip(" .")
        folder = self.root / artifact.kind.directory / f"{artifact.script_id}_{title}"
        return self._inside_root(folder, artifact.title)

    @staticmethod
    def _directory_key(name: str) -> str:
        decomposed = unicodedata.normalize("NFKD", name)
        without_accents = "".join(
            character for character in decomposed
            if not unicodedata.combining(character)
        )
        return "".join(character for character in without_accents.casefold() if character.isalnum())

    def _canonical_artifact_path(self, path: Path) -> Path:
        """Projeta uma pasta equivalente para o nome canônico sem alterar o disco."""
        try:
            relative = path.resolve().relative_to(self.root)
        except ValueError:
            return path
        if len(relative.parts) < 2:
            return path
        first = relative.parts[0]
        for kind in ArtifactKind:
            canonical = kind.directory
            if canonical and self._is_artifact_directory(kind, first):
                return self.root / canonical / Path(*relative.parts[1:])
        return path

    def _is_artifact_directory(self, kind: ArtifactKind, name: str) -> bool:
        if kind is ArtifactKind.JOB:
            # "scripts" é um nome comum para pastas do usuário; só o nome exato é a pasta do tipo.
            return name == kind.directory
        accepted = {kind.directory, *DIRECTORY_ALIASES.get(kind, set())}
        key = self._directory_key(name)
        return bool(kind.directory and any(self._directory_key(item) == key for item in accepted))

    def _artifact_directory_plan(self, kinds: Iterable[ArtifactKind]) -> list[tuple[Path, Path]]:
        if not self.root.is_dir():
            return []
        children = [child for child in self.root.iterdir() if child.is_dir()]
        plan: list[tuple[Path, Path]] = []
        for kind in set(kinds):
            canonical_name = kind.directory
            if not canonical_name:
                continue
            canonical = self.root / canonical_name
            if canonical.is_symlink():
                raise ValueError(f"A pasta canônica não pode ser um link simbólico: {canonical}")
            for child in children:
                if child.name != canonical_name and self._is_artifact_directory(kind, child.name):
                    if child.is_symlink():
                        raise ValueError(f"A pasta equivalente não pode ser um link simbólico: {child}")
                    plan.append((child, canonical))
        return plan

    def directory_changes(self, kinds: Iterable[ArtifactKind]) -> dict[ArtifactKind, tuple[str, ...]]:
        result: dict[ArtifactKind, list[str]] = defaultdict(list)
        for source, target in self._artifact_directory_plan(kinds):
            kind = next(item for item in ArtifactKind if item.directory == target.name)
            action = "renomeada para" if not target.exists() else "consolidada em"
            result[kind].append(
                f'A pasta local "{source.name}" será {action} "{target.name}" ao sincronizar.'
            )
        return {kind: tuple(messages) for kind, messages in result.items()}

    @staticmethod
    def _merge_conflicts(source: Path, target: Path) -> list[Path]:
        conflicts: list[Path] = []
        for item in source.rglob("*"):
            relative = item.relative_to(source)
            destination = target / relative
            if item.is_symlink() or destination.is_symlink():
                conflicts.append(relative)
                continue
            if not target.exists():
                continue
            if not destination.exists():
                continue
            if item.is_dir() and destination.is_dir():
                continue
            if item.is_file() and destination.is_file() and item.read_bytes() == destination.read_bytes():
                continue
            conflicts.append(relative)
        return conflicts

    @staticmethod
    def _merge_directory(source: Path, target: Path) -> None:
        if not target.exists():
            source.rename(target)
            return
        for item in sorted(source.rglob("*"), key=lambda path: len(path.parts)):
            relative = item.relative_to(source)
            destination = target / relative
            if item.is_dir():
                destination.mkdir(parents=True, exist_ok=True)
            elif destination.exists():
                # A preflight já confirmou que os conteúdos são idênticos.
                item.unlink()
            else:
                destination.parent.mkdir(parents=True, exist_ok=True)
                shutil.move(str(item), str(destination))
        for directory in sorted(
            (path for path in source.rglob("*") if path.is_dir()),
            key=lambda path: len(path.parts),
            reverse=True,
        ):
            directory.rmdir()
        source.rmdir()

    def _validate_directory_plan(self, plan: list[tuple[Path, Path]]) -> None:
        conflicts: list[str] = []
        for source, target in plan:
            for relative in self._merge_conflicts(source, target):
                conflicts.append(f"{source.name}/{relative.as_posix()}")
        for index, (source, target) in enumerate(plan):
            for other, other_target in plan[index + 1:]:
                if other_target == target:
                    for relative in self._merge_conflicts(source, other):
                        conflicts.append(f"{source.name}/{relative.as_posix()}")
        if conflicts:
            names = ", ".join(conflicts[:5])
            suffix = "" if len(conflicts) <= 5 else f" e mais {len(conflicts) - 5}"
            raise ValueError(
                "Não foi possível consolidar pastas equivalentes porque existem arquivos "
                f"diferentes no mesmo caminho: {names}{suffix}"
            )

    def _apply_directory_plan(self, plan: list[tuple[Path, Path]]) -> None:
        for source, target in plan:
            self._merge_directory(source, target)

    def _normalize_artifact_directories(self, kinds: Iterable[ArtifactKind]) -> None:
        plan = self._artifact_directory_plan(kinds)
        self._validate_directory_plan(plan)
        self._apply_directory_plan(plan)

    def _relative(self, path: Path) -> str:
        try:
            return path.resolve().relative_to(self.root).as_posix()
        except ValueError:
            return str(path)

    def _local_scripts(self) -> tuple[dict[str, list[Path]], list[str]]:
        """Indexa os arquivos soltos do formato anterior abaixo da raiz, em qualquer pasta."""
        found: dict[str, list[Path]] = defaultdict(list)
        errors: list[str] = []

        def report_error(error: OSError) -> None:
            errors.append(str(error))

        for directory, _subdirectories, files in os.walk(self.root, onerror=report_error):
            in_artifact_folder = bool(ARTIFACT_FOLDER.search(Path(directory).name))
            for filename in files:
                if in_artifact_folder and filename in SOURCE_FILENAMES:
                    continue
                if filename.casefold().endswith((".groovy", ".jrxml")):
                    found[filename.casefold()].append(Path(directory) / filename)
        return dict(found), errors

    @staticmethod
    def folder_id(folder: Path) -> str:
        match = ARTIFACT_FOLDER.search(folder.name)
        if match:
            return match.group(1)
        # Pasta renomeada manualmente sem o prefixo continua vinculada pelo metadados.json.
        try:
            metadata = json.loads((folder / METADATA_FILENAME).read_text(encoding="utf-8"))
            value = metadata.get("id") if isinstance(metadata, dict) else None
        except (OSError, ValueError):
            return ""
        text = str(value) if isinstance(value, (str, int)) and not isinstance(value, bool) else ""
        return text if text.isdigit() else ""

    def _local_artifact_folders(
        self, kinds: Iterable[ArtifactKind]
    ) -> tuple[dict[ArtifactKind, dict[str, list[Path]]], list[str]]:
        """Indexa as pastas de artefatos pelo ID, na pasta do tipo e em suas equivalentes."""
        found: dict[ArtifactKind, dict[str, list[Path]]] = {}
        errors: list[str] = []
        for kind in kinds:
            by_id: dict[str, list[Path]] = defaultdict(list)
            bases = [self.root / kind.directory]
            if kind is ArtifactKind.JOB:
                # Formato anterior: as pastas dos scripts ficavam direto na pasta escolhida.
                bases.append(self.root)
            if self.root.is_dir():
                bases.extend(
                    child for child in sorted(self.root.iterdir())
                    if child.is_dir() and child.name != kind.directory
                    and self._is_artifact_directory(kind, child.name)
                )
            for base in bases:
                if not base.is_dir():
                    continue
                try:
                    children = sorted(base.iterdir())
                except OSError as exc:
                    errors.append(str(exc))
                    continue
                for child in children:
                    if child.is_dir() and not child.is_symlink():
                        artifact_id = self.folder_id(child)
                        if artifact_id:
                            by_id[artifact_id].append(child)
            found[kind] = dict(by_id)
        return found, errors

    def analyze(
        self,
        kinds: Iterable[ArtifactKind],
        progress: Callable[[str], None] | None = None,
    ) -> list[SyncChange]:
        report = progress or (lambda _message: None)
        if hasattr(self.api, "cache_hits"):
            self.api.cache_hits = 0
        if hasattr(self.api, "cache_misses"):
            self.api.cache_misses = 0
        requested: list[tuple[ArtifactKind, dict]] = []
        changes: list[SyncChange] = []
        for kind in kinds:
            report(f"Listando {kind.value}...")
            try:
                kind_summaries = self.api.list_artifact_summaries(kind)
            except Exception as exc:
                changes.append(SyncChange(ChangeKind.ERROR, None, None, str(exc)))
                continue
            requested.extend((kind, summary) for summary in kind_summaries)

        changes.extend(self.analyze_summaries(requested, progress=report))
        return changes

    def remote_filename_key(self, kind: ArtifactKind, title: str) -> str:
        """Retorna o nome local normalizado sem baixar o código-fonte."""
        placeholder = RemoteArtifact(kind, title, "", "", "")
        return self._target(placeholder).name.casefold()

    def _revision_source(self, artifact: RemoteArtifact, revision_id: str) -> str | None:
        if revision_id == artifact.revision_id:
            return artifact.source_code
        fetch = getattr(self.api, "fetch_revision_source", None)
        if fetch is None:
            return None
        try:
            return fetch(artifact.kind, artifact.script_id, revision_id)
        except SessionExpiredError:
            raise
        except StudioApiError:
            return None

    @staticmethod
    def _who_changed(local: object, remote: object, load_base: Callable[[], object]) -> str:
        """Compara as duas pontas com a base: igual, studio, local, ambos ou sem-base."""
        if local == remote:
            return "igual"
        base = load_base()
        if base is None:
            return "sem-base"
        if local == base:
            return "studio"
        if remote == base:
            return "local"
        return "ambos"

    @staticmethod
    def _local_revision(folder: Path) -> str:
        """Revisão do Studio sobre a qual a pasta foi sincronizada pela última vez."""
        try:
            metadata = json.loads((folder / METADATA_FILENAME).read_text(encoding="utf-8"))
            return str(metadata.get("revisao") or "") if isinstance(metadata, dict) else ""
        except (OSError, ValueError):
            return ""

    def _revision_parameters(self, artifact: RemoteArtifact, revision_id: str) -> list | None:
        if revision_id == artifact.revision_id:
            return artifact.parameters
        fetch = getattr(self.api, "fetch_revision_parameters", None)
        if fetch is None:
            return None
        try:
            return fetch(artifact.kind, artifact.script_id, revision_id)
        except SessionExpiredError:
            raise
        except StudioApiError:
            return None

    @staticmethod
    def _local_parameters(folder: Path) -> list | None:
        text = read_text(folder / PARAMETERS_FILENAME)
        if text is None:
            return None
        try:
            return parameter_rules.validate(json.loads(text))
        except ValueError as exc:
            raise ParameterError(f"{PARAMETERS_FILENAME} inválido: {exc}") from exc

    def _plan_local_edit(
        self, artifact: RemoteArtifact, existing: Path, directory_changes: tuple[str, ...]
    ) -> SyncChange | None:
        """Protege código e parâmetros editados localmente; None mantém o fluxo de download.

        A base é a revisão registrada no metadados.json: comparando local e Studio com ela,
        sabe-se quem alterou cada parte desde a última sincronização."""
        local = read_text(existing / artifact.kind.source_filename)
        base_revision = self._local_revision(existing)
        if local is None or not base_revision:
            # Sem código ou sem metadados: não há base para comparar.
            return None
        code = self._who_changed(
            local, artifact.source_code, lambda: self._revision_source(artifact, base_revision)
        )
        parameters = "igual"
        local_parameters: list | None = None
        if artifact.parameters is not None:
            try:
                local_parameters = self._local_parameters(existing)
            except ParameterError as exc:
                return SyncChange(ChangeKind.CONFLICT, artifact, existing, f"{exc}.")
            if local_parameters is not None:
                parameters = self._who_changed(
                    parameter_rules.signature(local_parameters),
                    parameter_rules.signature(artifact.parameters),
                    lambda: parameter_rules.signature(self._revision_parameters(artifact, base_revision)),
                )
        parts = {"O código": code, "Os parâmetros": parameters}
        if all(state in ("igual", "studio") for state in parts.values()):
            return None
        unavailable = [name for name, state in parts.items() if state == "sem-base"]
        if unavailable:
            return SyncChange(
                ChangeKind.CONFLICT, artifact, existing,
                f"{unavailable[0]} local difere do Studio e a revisão de origem {base_revision} não está "
                "disponível para comparação. Confira as alterações manualmente.",
            )
        both = [name for name, state in parts.items() if state == "ambos"]
        if both:
            subject = (
                "O código foi alterado" if both == ["O código"]
                else "Os parâmetros foram alterados" if both == ["Os parâmetros"]
                else "O código e os parâmetros foram alterados"
            )
            return SyncChange(
                ChangeKind.CONFLICT, artifact, existing,
                f"{subject} localmente e também no Studio (revisão {base_revision} → "
                f"{artifact.revision_id}). Resolva manualmente.",
            )
        changed = [name for name, state in parts.items() if state == "local"]
        if len(changed) == 2:
            message = "Código e parâmetros alterados localmente; prontos para publicar no Studio."
        elif changed == ["O código"]:
            message = "Código alterado localmente; pronto para publicar no Studio."
        else:
            message = "Parâmetros alterados localmente; prontos para publicar no Studio."
        return SyncChange(
            ChangeKind.PUSH, artifact, existing, message, directory_changes,
            local_source=local,
            push_source=code == "local",
            local_parameters=local_parameters if parameters == "local" else None,
        )

    def analyze_summaries(
        self,
        summaries: Iterable[tuple[ArtifactKind, dict]],
        duplicate_names: set[str] | None = None,
        progress: Callable[[str], None] | None = None,
        cancelled: Callable[[], bool] | None = None,
    ) -> list[SyncChange]:
        """Baixa e compara somente os resumos solicitados, preservando sua ordem."""
        report = progress or (lambda _message: None)
        requested = list(summaries)
        artifacts: list[RemoteArtifact] = []
        fetch_errors: list[str] = []
        for index, (kind, summary) in enumerate(requested, 1):
            if cancelled and cancelled():
                raise RuntimeError("Operação cancelada pelo usuário.")
            title = str(summary.get("titulo") or summary.get("title") or summary.get("nome") or "desconhecido")
            report(f"Carregando {kind.value} {index}/{len(requested)}: {title}")
            try:
                artifact = self.api.fetch_artifact(kind, summary)
                details = getattr(self.api, "fetch_artifact_details", None)
                artifacts.append(details(artifact) if details else artifact)
                fetch_errors.append("")
            except SessionExpiredError:
                # Sessão sem renovação possível encerra a análise e leva ao novo login.
                raise
            except Exception as exc:
                artifacts.append(RemoteArtifact(kind, title, "", "", ""))
                fetch_errors.append(str(exc))

        local_scripts, script_errors = self._local_scripts()
        kinds = {kind for kind, _summary in requested}
        folders, folder_errors = self._local_artifact_folders(kinds)
        scan_message = "; ".join([*script_errors, *folder_errors])
        planned_directories = self.directory_changes(kinds)
        target_names: list[str] = []
        for artifact, error in zip(artifacts, fetch_errors):
            if error:
                continue
            try:
                target_names.append(self._target(artifact).name.casefold())
            except ValueError:
                pass
        duplicates = (
            duplicate_names
            if duplicate_names is not None
            else {name for name, count in Counter(target_names).items() if count > 1}
        )

        changes: list[SyncChange] = []
        for artifact, fetch_error in zip(artifacts, fetch_errors):
            if fetch_error:
                changes.append(SyncChange(ChangeKind.ERROR, artifact, None, fetch_error))
                continue
            if scan_message:
                changes.append(SyncChange(
                    ChangeKind.ERROR, artifact, self.root, f"Falha ao percorrer o repositório: {scan_message}"
                ))
                continue
            try:
                folder = self.artifact_folder(artifact)
            except ValueError as exc:
                changes.append(SyncChange(ChangeKind.CONFLICT, artifact, None, str(exc)))
                continue
            try:
                changes.append(self._plan_artifact(
                    artifact,
                    folder,
                    folders.get(artifact.kind, {}).get(artifact.script_id, []),
                    local_scripts,
                    duplicates,
                    planned_directories.get(artifact.kind, ()),
                ))
            except (OSError, UnicodeError) as exc:
                changes.append(SyncChange(ChangeKind.ERROR, artifact, folder, str(exc)))
        return changes

    def _plan_artifact(
        self,
        artifact: RemoteArtifact,
        folder: Path,
        existing_folders: list[Path],
        local_scripts: dict[str, list[Path]],
        duplicates: set[str],
        directory_changes: tuple[str, ...],
    ) -> SyncChange:
        """Compara a pasta do artefato, localizada somente pelo ID, com o conteúdo remoto."""
        if len(existing_folders) > 1:
            locations = ", ".join(self._relative(path) for path in existing_folders)
            return SyncChange(
                ChangeKind.CONFLICT, artifact, folder,
                f"O ID {artifact.script_id} está vinculado a mais de uma pasta: {locations}",
            )
        files = bundle(artifact)
        source_name = artifact.kind.source_filename
        moves: list[tuple[Path, Path]] = []
        notes: list[str] = []
        current: dict[str, Path] = {}
        created = False
        keep_local_code = False
        if existing_folders:
            existing = existing_folders[0]
            local_edit = self._plan_local_edit(artifact, existing, directory_changes)
            if local_edit is not None:
                return local_edit
            projected = self._canonical_artifact_path(existing)
            if projected != folder:
                moves.append((projected, folder))
                if projected.parent == folder.parent:
                    notes.append(f'A pasta "{projected.name}" será renomeada para "{folder.name}".')
                else:
                    notes.append(
                        f'A pasta "{self._relative(projected)}" será movida para "{self._relative(folder)}".'
                    )
            current = {name: existing / name for name in files}
        else:
            filename_key = self._target(artifact).name.casefold()
            matches = local_scripts.get(filename_key, [])
            if matches and filename_key in duplicates:
                return SyncChange(
                    ChangeKind.CONFLICT, artifact, folder,
                    "Mais de um artefato remoto tem este título; mova o arquivo antigo "
                    "manualmente para a pasta do ID correto.",
                )
            if len(matches) > 1:
                projected_matches = {self._canonical_artifact_path(path) for path in matches}
                identical = all(
                    path.is_file() and path.read_bytes() == matches[0].read_bytes() for path in matches[1:]
                )
                if len(projected_matches) != 1 or not identical:
                    locations = ", ".join(self._relative(path) for path in matches)
                    return SyncChange(
                        ChangeKind.CONFLICT, artifact, folder, f"O arquivo existe em mais de um local: {locations}"
                    )
            if matches:
                # Migração do formato anterior: o arquivo solto passa a ser o código da pasta.
                legacy = self._canonical_artifact_path(matches[0])
                destination = folder / source_name
                moves.append((legacy, destination))
                notes.append(f'O arquivo "{self._relative(legacy)}" será movido para "{self._relative(destination)}".')
                current[source_name] = matches[0]
                local = read_text(matches[0])
                base_revision = revisions.load(self.root).get(revisions.key(artifact.kind, artifact.script_id), "")
                if local is not None and base_revision and local != artifact.source_code:
                    # A revisão registrada pela versão anterior permite saber quem alterou o código.
                    code = self._who_changed(
                        local, artifact.source_code, lambda: self._revision_source(artifact, base_revision)
                    )
                    if code == "ambos" or code == "sem-base":
                        return SyncChange(
                            ChangeKind.CONFLICT, artifact, folder,
                            "O código foi alterado localmente e também no Studio, ou a revisão de origem "
                            f"{base_revision} não está disponível. Resolva manualmente antes de migrar.",
                        )
                    if code == "local":
                        keep_local_code = True
                        notes.append("O código alterado localmente foi preservado; poderá ser publicado depois.")
            else:
                created = True
        writes: list[tuple[Path, str]] = []
        for name, text in files.items():
            if keep_local_code and name == source_name:
                continue
            if text != read_text(current.get(name)):
                writes.append((folder / name, text))
        status = (
            ChangeKind.CREATE if created
            else ChangeKind.UPDATE if moves or writes
            else ChangeKind.UNCHANGED
        )
        if status is ChangeKind.UPDATE and writes:
            # Diz o que muda na pasta: código, parâmetros, metadados e/ou histórico.
            labels = {
                source_name: "código", PARAMETERS_FILENAME: "parâmetros",
                METADATA_FILENAME: "metadados", HISTORY_FILENAME: "histórico",
            }
            parts = [labels[path.name] for path, _text in writes if path.name in labels]
            joined = parts[0] if len(parts) == 1 else f"{', '.join(parts[:-1])} e {parts[-1]}"
            notes.append(f"Será atualizado: {joined}.")
        return SyncChange(
            status, artifact, folder, " ".join(notes),
            directory_changes=directory_changes, moves=tuple(moves), writes=tuple(writes),
        )

    @staticmethod
    def _write_file(path: Path, text: str) -> None:
        path.parent.mkdir(parents=True, exist_ok=True)
        descriptor, temporary_name = tempfile.mkstemp(prefix=f".{path.name}.", suffix=".tmp", dir=path.parent)
        temporary = Path(temporary_name)
        try:
            with os.fdopen(descriptor, "w", encoding="utf-8", newline="") as stream:
                stream.write(text)
                stream.flush()
                os.fsync(stream.fileno())
            os.replace(temporary, path)
        finally:
            temporary.unlink(missing_ok=True)

    @staticmethod
    def _move(source: Path, target: Path) -> None:
        same_entry = target.exists() and source.exists() and os.path.samefile(source, target)
        if not source.exists() or (target.exists() and not same_entry):
            raise ValueError("Os arquivos locais mudaram depois da análise. Analise novamente antes de sincronizar.")
        target.parent.mkdir(parents=True, exist_ok=True)
        if same_entry:
            # Renomeação só de maiúsculas/minúsculas em sistemas que não as diferenciam.
            temporary = source.with_name(f".{source.name}.studio-sync-rename")
            source.rename(temporary)
            temporary.rename(target)
            return
        shutil.move(str(source), str(target))

    def apply(
        self,
        changes: Iterable[SyncChange],
        cancelled: Callable[[], bool] | None = None,
        require_directory_preview: bool = False,
    ) -> int:
        actionable = [
            change for change in changes
            if change.status in (ChangeKind.CREATE, ChangeKind.UPDATE)
            and change.path is not None and change.artifact is not None
        ]
        if not actionable:
            return 0
        kinds = {change.artifact.kind for change in actionable}
        directory_plan = self._artifact_directory_plan(kinds)
        if require_directory_preview:
            actual = {
                message
                for messages in self.directory_changes(kinds).values()
                for message in messages
            }
            previewed = {message for change in actionable for message in change.directory_changes}
            if actual != previewed:
                raise ValueError(
                    "As pastas locais mudaram depois da análise. Analise novamente antes de sincronizar."
                )
        self._validate_directory_plan(directory_plan)
        all_moves = [*directory_plan, *(move for change in actionable for move in change.moves)]
        backup_id, manifest = self.backups.prepare(self.root, actionable, directory_moves=all_moves)
        written = 0
        try:
            self._apply_directory_plan(directory_plan)
            for change in actionable:
                if cancelled and cancelled():
                    raise RuntimeError("Operação cancelada pelo usuário.")
                for source, target in change.moves:
                    self._move(source, target)
                for path, text in change.writes:
                    self._write_file(path, text)
                written += 1
            self.backups.mark_applied(backup_id, manifest)
        except Exception:
            self.backups.abort(backup_id, manifest, self.root)
            raise
        self.last_backup_id = backup_id
        return written

    # ---------------------------------------------------------------- publicação

    revision_poll_delay = 0.5

    def push(
        self,
        changes: Iterable[SyncChange],
        overwrite: Iterable[str] = (),
        cancelled: Callable[[], bool] | None = None,
    ) -> list[PushResult]:
        """Publica o código local como nova versão no Studio.

        O fluxo é o do editor oficial: abrir o rascunho pessoal, gravar o código e publicá-lo.
        `overwrite` lista os IDs cujo rascunho pessoal com outro conteúdo pode ser substituído.
        Envia o código e os parâmetros (parametros.json) alterados localmente."""
        allowed = set(overwrite)
        results: list[PushResult] = []
        for change in changes:
            if change.status is not ChangeKind.PUSH or change.artifact is None or change.path is None:
                continue
            if cancelled and cancelled():
                raise RuntimeError("Operação cancelada pelo usuário.")
            try:
                results.append(self._push_one(change, change.artifact.script_id in allowed))
            except SessionExpiredError:
                raise
            except StudioApiError as exc:
                results.append(PushResult(change, PushResult.ERROR, str(exc)))
            except OSError as exc:
                results.append(PushResult(change, PushResult.ERROR, str(exc)))
        return results

    def _discard_quietly(self, kind: ArtifactKind, draft_id: str) -> None:
        try:
            self.api.discard_draft(kind, draft_id)
        except SessionExpiredError:
            raise
        except StudioApiError:
            pass  # O rascunho fica no Studio; o erro original é o que importa.

    def _push_one(self, change: SyncChange, allow_overwrite: bool) -> PushResult:
        artifact = change.artifact
        assert artifact is not None and change.path is not None
        try:
            local = read_text(change.path / artifact.kind.source_filename)
        except (OSError, UnicodeError):
            local = None
        stale = local is None or local != change.local_source
        if not stale and change.local_parameters is not None:
            try:
                current_parameters = self._local_parameters(change.path)
            except ParameterError:
                current_parameters = None
            stale = parameter_rules.signature(current_parameters) != parameter_rules.signature(
                change.local_parameters
            )
        if stale:
            return PushResult(
                change, PushResult.BLOCKED,
                "Os arquivos locais mudaram depois da análise. Analise novamente antes de enviar.",
            )
        kind = artifact.kind
        if self.api.current_revision(kind, artifact.script_id) != artifact.revision_id:
            return PushResult(
                change, PushResult.BLOCKED,
                "O Studio recebeu uma nova revisão depois da análise. Analise novamente antes de enviar.",
            )
        draft = self.api.open_draft(kind, artifact.script_id)
        revision = draft.get("revisao")
        draft_revision = str(revision.get("id") or "") if isinstance(revision, dict) else ""
        if draft_revision and draft_revision != artifact.revision_id:
            return PushResult(
                change, PushResult.BLOCKED,
                f"Você já tem um rascunho no Studio criado sobre a revisão {draft_revision}. "
                "Descarte-o pelo Studio antes de enviar.",
            )
        draft_id = str(draft["id"])
        # O rascunho termina com as partes alteradas localmente e o restante como publicado.
        target_source = local if change.push_source else artifact.source_code
        target_parameters = (
            change.local_parameters if change.local_parameters is not None else artifact.parameters
        )
        existing = self.api.draft_source(kind, draft)
        # Rascunho recém-aberto vem vazio ou com o código publicado; outro conteúdo é trabalho seu.
        dirty = bool(existing) and existing != artifact.source_code and existing != local
        draft_parameters: list | None = None
        # Rascunho sem alterações (version nula) tem os parâmetros publicados; não há o que ler.
        if target_parameters is not None and (
            change.local_parameters is not None or draft.get("version") is not None
        ):
            draft_parameters = self.api.draft_parameters(draft_id)
            draft_signature = parameter_rules.signature(draft_parameters)
            dirty = dirty or (
                draft_signature != parameter_rules.signature(artifact.parameters)
                and draft_signature != parameter_rules.signature(target_parameters)
            )
        if dirty and not allow_overwrite:
            return PushResult(
                change, PushResult.NEEDS_CONFIRMATION,
                f"Você já tem um rascunho com outro conteúdo no Studio para este {kind.label.lower()}.",
            )
        try:
            if (existing is not None and existing != target_source) or (existing is None and change.push_source):
                saved = self.api.save_draft_source(kind, draft, target_source)
                # Relatórios não devolvem o JRXML ao salvar; scripts ecoam o código gravado.
                if saved is not None and saved != target_source:
                    self._discard_quietly(kind, draft_id)
                    return PushResult(change, PushResult.ERROR, "O Studio não confirmou o conteúdo enviado.")
            if draft_parameters is not None and target_parameters is not None:
                self._apply_parameters(draft_id, draft_parameters, target_parameters)
            published = self.api.publish_draft(kind, draft_id)
        except (PublishError, ParameterError) as exc:
            # O rascunho recusado é descartado para o Studio ficar como estava; os arquivos seguem locais.
            self._discard_quietly(kind, draft_id)
            return PushResult(change, PushResult.ERROR, f"O Studio não publicou: {exc}")
        version = published.get("versao")
        message = f"Publicado no Studio como versão {version}." if version else "Publicado no Studio."
        new_revision = ""
        try:
            note, new_revision = self._refresh_after_publish(change, target_source)
            message += note
        except SessionExpiredError:
            raise
        except (StudioApiError, OSError, ValueError) as exc:
            message += f" Os metadados locais não foram atualizados ({exc}); analise novamente."
        return PushResult(change, PushResult.PUBLISHED, message, new_revision)

    def _apply_parameters(self, draft_id: str, draft_parameters: list, target_parameters: list) -> None:
        for operation in parameter_rules.operations(draft_parameters, target_parameters, draft_id):
            if operation.action == "delete":
                self.api.delete_draft_parameter(draft_id, operation.parameter_id)
            else:
                self.api.save_draft_parameter(draft_id, operation.parameter_id, operation.body)

    def _published_revision(self, artifact: RemoteArtifact) -> str:
        """Revisão atual, aguardando o Studio registrar a versão recém-publicada."""
        revision = artifact.revision_id
        for attempt in range(REVISION_POLL_ATTEMPTS):
            revision = self.api.current_revision(artifact.kind, artifact.script_id)
            if revision != artifact.revision_id:
                break
            if attempt < REVISION_POLL_ATTEMPTS - 1:
                time.sleep(self.revision_poll_delay)
        return revision

    def _refresh_after_publish(self, change: SyncChange, source: str) -> tuple[str, str]:
        """Faz da nova versão a base das próximas comparações.

        Devolve um complemento da mensagem e a nova revisão ("" se o Studio ainda não a informou)."""
        artifact = change.artifact
        assert artifact is not None and change.path is not None
        revision = self._published_revision(artifact)
        if revision == artifact.revision_id:
            return " O Studio ainda não informou a nova revisão; analise novamente em instantes.", ""
        note = ""
        if artifact.kind is ArtifactKind.REPORT:
            # O Studio pode reformatar o JRXML; o arquivo local passa a ser o publicado.
            published = self.api.download_report(artifact.script_id, artifact.title)
            if published != source:
                source = published
                note = " O Studio ajustou o JRXML; o arquivo local recebeu a versão publicada."
        # A pasta passa a refletir a nova versão (metadados, parâmetros e histórico); o código só
        # difere aqui quando não foi enviado ou quando o Studio o reformatou.
        refreshed = RemoteArtifact(artifact.kind, artifact.title, artifact.script_id, revision, source)
        details = getattr(self.api, "fetch_artifact_details", None)
        if details:
            refreshed = details(refreshed)
        for name, text in bundle(refreshed).items():
            path = change.path / name
            if text != read_text(path):
                self._write_file(path, text)
        return note, revision

    def undo(self, backup_id: str) -> int:
        return self.backups.undo(backup_id, self.root)

