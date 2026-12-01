"""Leitura do índice de revisões da versão anterior (.studio-sync/revisoes.json).

Antes do formato de pasta por artefato, a revisão do Studio em que cada arquivo solto se baseava
ficava neste índice. Agora ela está no metadados.json de cada pasta; o índice só é lido para
migrar arquivos soltos sem perder a base de comparação.
"""

from __future__ import annotations

import json
from pathlib import Path

from .models import ArtifactKind

DIRECTORY = ".studio-sync"
FILENAME = "revisoes.json"


def index_path(root: Path) -> Path:
    return root / DIRECTORY / FILENAME


def key(kind: ArtifactKind, script_id: str) -> str:
    return f"{kind.value}:{script_id}"


def load(root: Path) -> dict[str, str]:
    """Revisões registradas; sem o arquivo, ou se ilegível, nenhuma (o índice é só auxiliar)."""
    try:
        entries = json.loads(index_path(root).read_text(encoding="utf-8"))["artefatos"]
    except (OSError, ValueError, KeyError, TypeError):
        return {}
    if not isinstance(entries, dict):
        return {}
    return {name: value for name, value in entries.items() if isinstance(name, str) and isinstance(value, str)}
