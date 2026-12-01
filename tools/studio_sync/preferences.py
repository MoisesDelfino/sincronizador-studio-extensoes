"""Escolhas lembradas entre as sessões: entidade, sistema, pasta local e tipos de artefato.

Ficam num arquivo ao lado do perfil do navegador, e não no localStorage, porque a interface abre
numa porta diferente a cada execução e o navegador guarda o localStorage por origem.
"""

from __future__ import annotations

import json
import os
import tempfile
from pathlib import Path
from typing import Any

from .auth import browser_profile_dir

KINDS = {"job", "component", "critique", "dynamic-source", "report"}


def preferences_file() -> Path:
    return browser_profile_dir().parent / "preferences.json"


def _clean(data: Any) -> dict[str, Any]:
    """Mantém somente as chaves conhecidas, com o tipo esperado."""
    if not isinstance(data, dict):
        return {}
    result: dict[str, Any] = {}
    for key in ("folder", "entity", "system"):
        if isinstance(data.get(key), str):
            result[key] = data[key].strip()
    folders = data.get("projectFolders")
    if isinstance(folders, dict):
        result["projectFolders"] = {
            str(key): value.strip() for key, value in folders.items() if isinstance(value, str) and value.strip()
        }
    kinds = data.get("kinds")
    if isinstance(kinds, list) and all(isinstance(item, str) for item in kinds):
        result["kinds"] = [item for item in dict.fromkeys(kinds) if item in KINDS]
    return result


def load(file: Path | None = None) -> dict[str, Any]:
    try:
        return _clean(json.loads((file or preferences_file()).read_text(encoding="utf-8")))
    except (OSError, ValueError):
        return {}


def save(patch: Any, file: Path | None = None) -> dict[str, Any]:
    """Mescla o patch às escolhas gravadas e devolve o resultado."""
    file = file or preferences_file()
    merged = {**load(file), **_clean(patch)}
    file.parent.mkdir(parents=True, exist_ok=True)
    descriptor, temporary = tempfile.mkstemp(prefix=".preferences.", dir=file.parent)
    try:
        with os.fdopen(descriptor, "w", encoding="utf-8", newline="\n") as handle:
            json.dump(merged, handle, ensure_ascii=False, indent=2)
        os.replace(temporary, file)
    except BaseException:
        Path(temporary).unlink(missing_ok=True)
        raise
    return merged
