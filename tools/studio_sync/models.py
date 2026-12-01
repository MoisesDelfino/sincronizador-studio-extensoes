from __future__ import annotations

from dataclasses import dataclass
from enum import Enum
from pathlib import Path


class ArtifactKind(str, Enum):
    JOB = "JOB"
    COMPONENT = "COMPONENTE"
    CRITIQUE = "CRITICA"
    DYNAMIC_SOURCE = "FONTE_DINAMICA"
    REPORT = "RELATORIO"

    @property
    def directory(self) -> str:
        return {
            ArtifactKind.JOB: "",
            ArtifactKind.COMPONENT: "Componentes",
            ArtifactKind.CRITIQUE: "Criticas",
            ArtifactKind.DYNAMIC_SOURCE: "FontesDinamicas",
            ArtifactKind.REPORT: "Relatorios",
        }[self]

    @property
    def label(self) -> str:
        return {
            ArtifactKind.JOB: "Script",
            ArtifactKind.COMPONENT: "Componente",
            ArtifactKind.CRITIQUE: "Crítica",
            ArtifactKind.DYNAMIC_SOURCE: "Fonte dinâmica",
            ArtifactKind.REPORT: "Relatório",
        }[self]

    @property
    def extension(self) -> str:
        return ".jrxml" if self is ArtifactKind.REPORT else ".groovy"


class ChangeKind(str, Enum):
    CREATE = "CRIAR"
    UPDATE = "ATUALIZAR"
    UNCHANGED = "INALTERADO"
    CONFLICT = "CONFLITO"
    ERROR = "ERRO"
    # Alterado só na pasta local sobre a revisão atual do Studio: pronto para publicar.
    PUSH = "ENVIAR"


@dataclass(frozen=True)
class SessionCredentials:
    access_token: str
    user_access: str
    selected_entity_id: str = ""
    selected_database_id: str = ""
    # Autorização OAuth feita pelo Studio no login; permite renovar o token sem novo login.
    client_id: str = ""
    redirect_uri: str = ""


@dataclass(frozen=True)
class AccessOption:
    label: str
    entity_id: str
    database_id: str
    system_id: str = ""
    system_name: str = "Sistema não identificado"
    access_id: str = ""
    user_access: str = ""

    @property
    def context(self) -> str:
        return f"database:{self.database_id},entity:{self.entity_id}"


@dataclass(frozen=True)
class RemoteArtifact:
    kind: ArtifactKind
    title: str
    script_id: str
    revision_id: str
    source_code: str


@dataclass(frozen=True)
class SyncChange:
    status: ChangeKind
    artifact: RemoteArtifact | None
    path: Path | None
    message: str = ""
    directory_changes: tuple[str, ...] = ()
    # Código local no momento da análise (só em itens ENVIAR); o envio confere que não mudou.
    local_source: str | None = None

