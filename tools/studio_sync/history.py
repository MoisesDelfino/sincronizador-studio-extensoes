"""Histórico dos MRs abertos pela sincronização automática (ao lado do perfil do navegador)."""

from __future__ import annotations

import json
import os
import tempfile
from datetime import datetime, timezone
from pathlib import Path
from typing import Any

from .auth import browser_profile_dir

MAX_ENTRIES = 200


def history_file() -> Path:
    return browser_profile_dir().parent / "history.json"


def load(file: Path | None = None) -> list[dict[str, Any]]:
    """Mais recentes primeiro; arquivo ausente ou inválido vale como histórico vazio."""
    try:
        data = json.loads((file or history_file()).read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return []
    if not isinstance(data, list):
        return []
    return [item for item in data if isinstance(item, dict) and item.get("mergeRequest")]


def add(entries: list[dict[str, Any]], file: Path | None = None) -> None:
    """Acrescenta registros novos (já com `mergeRequest`) e mantém só os mais recentes."""
    file = file or history_file()
    now = datetime.now(timezone.utc).isoformat(timespec="seconds")
    new = [{"date": now, **entry} for entry in entries if entry.get("mergeRequest")]
    if not new:
        return
    merged = (new[::-1] + load(file))[:MAX_ENTRIES]
    file.parent.mkdir(parents=True, exist_ok=True)
    descriptor, temporary = tempfile.mkstemp(prefix=".history.", dir=file.parent)
    try:
        with os.fdopen(descriptor, "w", encoding="utf-8", newline="\n") as handle:
            json.dump(merged, handle, ensure_ascii=False, indent=2)
        os.replace(temporary, file)
    except BaseException:
        Path(temporary).unlink(missing_ok=True)
        raise
