from __future__ import annotations

import json
import tempfile
import unittest
from pathlib import Path

from tools.studio_sync import filters
from tools.studio_sync.filters import Filters, Rule


def summary(title: str, **attributes: str) -> dict:
    return {
        "titulo": title,
        "atributos": [{"chave": key, "valor": value} for key, value in attributes.items()],
    }


class FiltersTest(unittest.TestCase):
    def test_empty_accepts_everything(self) -> None:
        self.assertTrue(Filters().accepts(summary("Qualquer")))

    def test_words_ignore_case_and_accents(self) -> None:
        current = Filters(ignore_words=("[dev]", "Teste"))
        self.assertFalse(current.accepts(summary("Relatório [DEV]")))
        self.assertFalse(current.accepts(summary("um TÉSTE qualquer".replace("É", "E"))))
        self.assertTrue(current.accepts(summary("Produção")))

    def test_only_words_restrict(self) -> None:
        current = Filters(only_words=("contrato",))
        self.assertTrue(current.accepts(summary("Contrato novo")))
        self.assertFalse(current.accepts(summary("Outro")))

    def test_attribute_without_value_matches_any_value(self) -> None:
        current = Filters(ignore_attributes=(Rule("padrao"),))
        self.assertFalse(current.accepts(summary("A", padrao="Não")))
        self.assertTrue(current.accepts(summary("A", outro="Sim")))

    def test_boolean_alias(self) -> None:
        current = Filters(ignore_attributes=(Rule("centralExtensoesPadrao", "true"),))
        self.assertFalse(current.accepts(summary("A", centralExtensoesPadrao="Sim")))
        self.assertTrue(current.accepts(summary("A", centralExtensoesPadrao="Não")))

    def test_or_within_field_and_between_fields(self) -> None:
        current = Filters(
            ignore_words=("[DEV]", "teste"),
            ignore_attributes=(Rule("centralExtensoesPadrao", "Sim"),),
        )
        self.assertFalse(current.accepts(summary("x [DEV]", centralExtensoesPadrao="Sim")))
        self.assertFalse(current.accepts(summary("meu teste", centralExtensoesPadrao="Sim")))
        self.assertTrue(current.accepts(summary("x [DEV]", centralExtensoesPadrao="Não")))
        self.assertTrue(current.accepts(summary("limpo", centralExtensoesPadrao="Sim")))

    def test_ignore_wins_over_only(self) -> None:
        current = Filters(ignore_words=("[DEV]",), only_words=("contrato",))
        self.assertFalse(current.accepts(summary("Contrato [DEV]")))

    def test_save_and_load_preserve_other_keys(self) -> None:
        with tempfile.TemporaryDirectory() as folder:
            root = Path(folder)
            (root / filters.FILENAME).write_text('{"outra": 1}', encoding="utf-8")
            current = Filters(("[DEV]",), (), (Rule("a", "Sim"),), ())
            filters.save(root, current)
            data = json.loads((root / filters.FILENAME).read_text(encoding="utf-8"))
            self.assertEqual(data["outra"], 1)
            self.assertEqual(filters.load(root), current)
            self.assertEqual(data["ignorarAtributos"], [{"chave": "a", "valor": "Sim"}])

    def test_load_without_file_is_empty(self) -> None:
        with tempfile.TemporaryDirectory() as folder:
            self.assertTrue(filters.load(Path(folder)).is_empty())

    def test_invalid_file_is_reported(self) -> None:
        with tempfile.TemporaryDirectory() as folder:
            root = Path(folder)
            (root / filters.FILENAME).write_text('{"ignorarPalavras": "x"}', encoding="utf-8")
            with self.assertRaisesRegex(ValueError, "inválido"):
                filters.load(root)
            (root / filters.FILENAME).write_text("{", encoding="utf-8")
            with self.assertRaisesRegex(ValueError, "Não foi possível ler"):
                filters.load(root)


if __name__ == "__main__":
    unittest.main()
