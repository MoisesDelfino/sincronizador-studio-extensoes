"""Índice das revisões do Studio em que cada arquivo local se baseia.

Fica em .studio-sync/revisoes.json, na raiz da pasta sincronizada, e vai para o Git junto com os
arquivos: quem atualiza o repositório recebe o código e a sua revisão base. Sem a base não dá
para saber quem mudou um artefato (só o Studio, só a pasta local ou os dois).

O vínculo é pelo tipo e pelo ID do artefato, sem caminho, para não ficar desatualizado quando
uma pasta é renomeada ou consolidada. Uma linha por artefato, ordenada, para diffs pequenos:

    {"versao": 1, "artefatos": {"JOB:514747": "1203", "RELATORIO:88": "17"}}
"""

from __future__ import annotations

import json
from collections.abc import Iterable
from pathlib import Path

from .models import ArtifactKind, SyncChange

DIRECTORY = ".studio-sync"
FILENAME = "revisoes.json"
VERSION = 1


def index_path(root: Path) -> Path:
    return root / DIRECTORY / FILENAME


def key(kind: ArtifactKind, script_id: str) -> str:
    return f"{kind.value}:{script_id}"


def load(root: Path) -> dict[str, str]:
    """Revisões registradas; sem o arquivo, nenhuma. Arquivo ilegível interrompe a operação."""
    file = index_path(root)
    if not file.is_file():
        return {}
    try:
        data = json.loads(file.read_text(encoding="utf-8"))
        entries = data["artefatos"]
        if not isinstance(entries, dict) or not all(
            isinstance(name, str) and isinstance(value, str) for name, value in entries.items()
        ):
            raise ValueError("\"artefatos\" deve mapear cada artefato à sua revisão.")
    except (OSError, ValueError, KeyError, TypeError) as exc:
        raise ValueError(
            f"Não foi possível ler o {DIRECTORY}/{FILENAME} da pasta ({exc}). "
            "Corrija o arquivo ou remova-o para recriá-lo."
        ) from exc
    return dict(entries)


def render(entries: dict[str, str]) -> bytes:
    text = json.dumps({"versao": VERSION, "artefatos": dict(sorted(entries.items()))}, indent=2, ensure_ascii=False)
    return (text + "\n").encode("utf-8")


def updated(current: dict[str, str], changes: Iterable[SyncChange]) -> dict[str, str]:
    """Índice com a revisão de cada artefato gravado; artefatos sem revisão conhecida não entram."""
    result = dict(current)
    for change in changes:
        artifact = change.artifact
        if artifact is not None and artifact.script_id and artifact.revision_id:
            result[key(artifact.kind, artifact.script_id)] = artifact.revision_id
    return result
