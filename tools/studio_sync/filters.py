"""Filtros de artefatos gravados no .studio-sync.json da raiz da pasta sincronizada.

São aplicados sobre a listagem do Studio, que já traz título e atributos: artefatos filtrados
não são baixados, comparados nem publicados, e as pastas locais deles ficam intocadas.
"""

from __future__ import annotations

import json
import os
import tempfile
import unicodedata
from dataclasses import dataclass
from pathlib import Path
from typing import Any

FILENAME = ".studio-sync.json"


def normalize(text: str) -> str:
    """Comparação sem diferenciar maiúsculas nem acentos."""
    decomposed = unicodedata.normalize("NFD", text.strip())
    return "".join(char for char in decomposed if not unicodedata.combining(char)).casefold()


def _boolean_alias(value: str) -> str:
    """O Studio grava "Sim"/"Não"; true/false no filtro valem o mesmo."""
    return {"true": "sim", "false": "nao"}.get(value, value)


def summary_title(summary: dict[str, Any]) -> str:
    return str(summary.get("titulo") or summary.get("title") or summary.get("nome") or "")


@dataclass(frozen=True)
class Rule:
    """Atributo com a chave informada; sem valor, vale para qualquer valor."""

    key: str
    value: str = ""

    def matches(self, attribute: dict[str, Any]) -> bool:
        if normalize(str(attribute.get("chave") or "")) != normalize(self.key):
            return False
        if not self.value:
            return True
        return _boolean_alias(normalize(str(attribute.get("valor") or ""))) == _boolean_alias(
            normalize(self.value)
        )

    def to_json(self) -> dict[str, str]:
        return {"chave": self.key, "valor": self.value} if self.value else {"chave": self.key}


@dataclass(frozen=True)
class Filters:
    ignore_words: tuple[str, ...] = ()
    only_words: tuple[str, ...] = ()
    ignore_attributes: tuple[Rule, ...] = ()
    only_attributes: tuple[Rule, ...] = ()

    @property
    def active_rules(self) -> int:
        return (
            len(self.ignore_words)
            + len(self.only_words)
            + len(self.ignore_attributes)
            + len(self.only_attributes)
        )

    def is_empty(self) -> bool:
        return self.active_rules == 0

    def accepts(self, summary: dict[str, Any]) -> bool:
        """Se o artefato da listagem deve ser buscado e sincronizado."""
        title = normalize(summary_title(summary))
        raw = summary.get("atributos")
        attributes = [item for item in raw if isinstance(item, dict)] if isinstance(raw, list) else []

        def any_word(words: tuple[str, ...]) -> bool:
            return any(normalize(word) in title for word in words)

        def any_attribute(rules: tuple[Rule, ...]) -> bool:
            return any(rule.matches(attribute) for rule in rules for attribute in attributes)

        # Dentro de um campo vale qualquer regra (ou); entre campos, todos precisam valer (e).
        ignored = (
            bool(self.ignore_words or self.ignore_attributes)
            and (not self.ignore_words or any_word(self.ignore_words))
            and (not self.ignore_attributes or any_attribute(self.ignore_attributes))
        )
        return (
            not ignored
            and (not self.only_words or any_word(self.only_words))
            and (not self.only_attributes or any_attribute(self.only_attributes))
        )

    @staticmethod
    def _words(data: dict[str, Any], field: str) -> tuple[str, ...]:
        value = data.get(field)
        if value is None:
            return ()
        if not isinstance(value, list) or not all(isinstance(item, str) for item in value):
            raise ValueError(f'"{field}" deve ser uma lista de textos.')
        return tuple(dict.fromkeys(item.strip() for item in value if item.strip()))

    @staticmethod
    def _rules(data: dict[str, Any], field: str) -> tuple[Rule, ...]:
        value = data.get(field)
        if value is None:
            return ()
        if not isinstance(value, list):
            raise ValueError(f'"{field}" deve ser uma lista de atributos.')
        result: list[Rule] = []
        for item in value:
            if not isinstance(item, dict) or not isinstance(item.get("chave"), str) or not item["chave"].strip():
                raise ValueError(f'Todo atributo em "{field}" precisa de uma "chave".')
            raw_value = item.get("valor")
            rule = Rule(item["chave"].strip(), "" if raw_value is None else str(raw_value).strip())
            if rule not in result:
                result.append(rule)
        return tuple(result)

    @classmethod
    def from_json(cls, data: dict[str, Any]) -> Filters:
        return cls(
            cls._words(data, "ignorarPalavras"),
            cls._words(data, "somentePalavras"),
            cls._rules(data, "ignorarAtributos"),
            cls._rules(data, "somenteAtributos"),
        )

    def to_json(self) -> dict[str, Any]:
        return {
            "ignorarPalavras": list(self.ignore_words),
            "somentePalavras": list(self.only_words),
            "ignorarAtributos": [rule.to_json() for rule in self.ignore_attributes],
            "somenteAtributos": [rule.to_json() for rule in self.only_attributes],
        }


def _read_file(file: Path) -> dict[str, Any]:
    try:
        data = json.loads(file.read_text(encoding="utf-8"))
        if not isinstance(data, dict):
            raise ValueError("o conteúdo deve ser um objeto JSON.")
        return data
    except (OSError, ValueError) as exc:
        raise ValueError(f"Não foi possível ler o {FILENAME} da pasta: {exc}") from exc


def load(root: Path) -> Filters:
    """Filtros da pasta; sem o arquivo, nenhum artefato é filtrado."""
    file = root / FILENAME
    if not file.is_file():
        return Filters()
    try:
        return Filters.from_json(_read_file(file))
    except ValueError as exc:
        message = str(exc)
        if message.startswith("Não foi possível"):
            raise
        raise ValueError(f"O {FILENAME} da pasta é inválido: {message}") from exc


def save(root: Path, filters: Filters) -> None:
    """Grava os filtros preservando outras chaves que existam no arquivo."""
    file = root / FILENAME
    data = _read_file(file) if file.is_file() else {}
    data.update(filters.to_json())
    text = json.dumps(data, indent=2, ensure_ascii=False) + "\n"
    descriptor, temporary = tempfile.mkstemp(prefix=f".{FILENAME}.", dir=root)
    try:
        with os.fdopen(descriptor, "w", encoding="utf-8", newline="\n") as handle:
            handle.write(text)
        os.replace(temporary, file)
    except BaseException:
        Path(temporary).unlink(missing_ok=True)
        raise
