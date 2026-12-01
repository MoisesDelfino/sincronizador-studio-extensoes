from __future__ import annotations

import unittest

from tools.studio_sync.parameters import (
    DYNAMIC_OPTIONS,
    ORDER_STEP,
    Operation,
    ParameterError,
    normalize,
    operations,
    signature,
    validate,
)


def revision_parameter(name: str, order: int, **fields: object) -> dict:
    item = {
        "nome": name,
        "descricao": name.title(),
        "tipo": {"value": 2, "description": "Caracter"},
        "valorPadrao": None,
        "obrigatorio": False,
        "listaOpcoes": [],
        "ordem": order,
        "habilitado": True,
        "visivel": True,
        "tipoOpcoesLista": None,
        "dicaPreenchimento": None,
        "marcador": False,
    }
    item.update(fields)
    return item


def draft_parameter(parameter_id: int, name: str, order: int, **fields: object) -> dict:
    merged = {"id": parameter_id, "rascunho": {"id": 77}, "layout": None, "dinamico": None}
    merged.update(fields)
    return revision_parameter(name, order, **merged)


class SignatureTests(unittest.TestCase):
    def test_ignora_ids_descricoes_de_enum_e_valores_de_ordem(self) -> None:
        revision = [revision_parameter("b", 2), revision_parameter("a", 1)]
        draft = [draft_parameter(1, "a", 65535), draft_parameter(2, "b", 131070)]
        draft[0]["tipo"] = {"value": 2}
        self.assertEqual(signature(revision), signature(draft))

    def test_opcoes_de_lista_comparam_somente_valor_e_descricao(self) -> None:
        revision = [revision_parameter("a", 1, listaOpcoes=[
            {"id": 1, "parametro": {"id": 9}, "valorItem": "S", "descricao": "Sim"}])]
        draft = [draft_parameter(1, "a", 65535, listaOpcoes=[
            {"id": 5, "parametroRascunho": {"id": 1}, "valorItem": "S", "descricao": "Sim", "ordem": 0}])]
        self.assertEqual(signature(revision), signature(draft))

    def test_texto_vazio_equivale_a_nulo(self) -> None:
        self.assertEqual(
            signature([revision_parameter("a", 1, valorPadrao="")]),
            signature([revision_parameter("a", 1)]),
        )

    def test_sem_parametros_conhecidos_devolve_none(self) -> None:
        self.assertIsNone(signature(None))
        self.assertEqual([], signature([]))

    def test_ordenacao_estavel_sem_ordem(self) -> None:
        items = [{"nome": "x"}, {"nome": "y"}, {"nome": "z", "ordem": -1}]
        self.assertEqual(["z", "x", "y"], [item["nome"] for item in signature(items)])

    def test_enum_escalar_vira_objeto_e_booleanos_sao_normalizados(self) -> None:
        normalized = normalize({"nome": "a", "tipo": 3, "obrigatorio": 1, "habilitado": None})
        self.assertEqual({"value": 3}, normalized["tipo"])
        self.assertIsNone(normalized["tipoOpcoesLista"])
        self.assertIs(True, normalized["obrigatorio"])
        self.assertIs(False, normalized["habilitado"])
        self.assertEqual([], normalized["listaOpcoes"])


class ValidateTests(unittest.TestCase):
    def test_rejeita_nomes_repetidos(self) -> None:
        with self.assertRaisesRegex(ParameterError, "nomes repetidos: a"):
            validate([revision_parameter("a", 1), revision_parameter("a", 2)])

    def test_rejeita_nome_ausente_ou_vazio(self) -> None:
        for nome in (None, "  ", 5):
            with self.assertRaisesRegex(ParameterError, "todo parâmetro precisa de um nome"):
                validate([{"nome": nome}])
        with self.assertRaisesRegex(ParameterError, "todo parâmetro precisa de um nome"):
            validate([{}])

    def test_rejeita_formato_invalido(self) -> None:
        for value in ({}, "x", [1], None):
            with self.assertRaisesRegex(ParameterError, "lista de objetos"):
                validate(value)

    def test_parameter_error_e_value_error(self) -> None:
        self.assertTrue(issubclass(ParameterError, ValueError))

    def test_aceita_lista_valida(self) -> None:
        items = [revision_parameter("a", 1)]
        self.assertIs(items, validate(items))


class OperationsTests(unittest.TestCase):
    def test_rascunho_igual_ao_alvo_nao_gera_operacoes(self) -> None:
        draft = [draft_parameter(1, "a", 65535), draft_parameter(2, "b", 131070)]
        target = [revision_parameter("a", 1), revision_parameter("b", 2)]
        self.assertEqual([], operations(draft, target, "77"))

    def test_altera_preservando_campos_do_rascunho(self) -> None:
        dynamic = {"ativo": {"id": "x"}, "colunaValor": "id"}
        draft = [draft_parameter(1, "a", 65535, dinamico=dynamic, layout={"col": 1})]
        target = [revision_parameter("a", 1, obrigatorio=True)]
        (operation,) = operations(draft, target, "77")
        self.assertEqual(("update", "1"), (operation.action, operation.parameter_id))
        self.assertIs(True, operation.body["obrigatorio"])
        self.assertEqual(dynamic, operation.body["dinamico"])
        self.assertEqual({"col": 1}, operation.body["layout"])
        self.assertEqual(65535, operation.body["ordem"])
        self.assertEqual({"id": 77}, operation.body["rascunho"])
        self.assertEqual(1, operation.body["id"])
        self.assertIsNot(dynamic, operation.body["dinamico"])

    def test_cria_ao_final_e_remove_ausentes(self) -> None:
        draft = [draft_parameter(1, "a", 65535), draft_parameter(2, "b", 131070)]
        target = [
            revision_parameter("a", 1),
            revision_parameter("c", 2, listaOpcoes=[{"valorItem": "1", "descricao": "Um"}]),
        ]
        result = operations(draft, target, "77")
        self.assertEqual(["delete", "create"], [item.action for item in result])
        self.assertEqual("2", result[0].parameter_id)
        self.assertIsNone(result[0].body)
        body = result[1].body
        self.assertIsNone(result[1].parameter_id)
        self.assertEqual(131070 + ORDER_STEP, body["ordem"])
        self.assertNotIn("id", body)
        self.assertEqual([{"valorItem": "1", "descricao": "Um", "ordem": 0}], body["listaOpcoes"])
        self.assertEqual({"id": 77}, body["rascunho"])

    def test_reordenar_renumera_como_o_editor(self) -> None:
        draft = [draft_parameter(1, "a", 65535), draft_parameter(2, "b", 131070)]
        target = [revision_parameter("b", 1), revision_parameter("a", 2)]
        result = operations(draft, target, "77")
        self.assertEqual({"2": ORDER_STEP, "1": 2 * ORDER_STEP}, {item.parameter_id: item.body["ordem"] for item in result})

    def test_novo_no_meio_renumera_tudo(self) -> None:
        draft = [draft_parameter(1, "a", 65535), draft_parameter(2, "b", 131070)]
        target = [revision_parameter("a", 1), revision_parameter("n", 2), revision_parameter("b", 3)]
        result = operations(draft, target, "77")
        self.assertEqual(["update", "create"], [item.action for item in result])
        self.assertEqual("2", result[0].parameter_id)
        self.assertEqual(3 * ORDER_STEP, result[0].body["ordem"])
        self.assertEqual(2 * ORDER_STEP, result[1].body["ordem"])

    def test_opcao_existente_mantem_o_id_do_rascunho(self) -> None:
        draft = [draft_parameter(1, "a", 65535, listaOpcoes=[
            {"id": 5, "parametroRascunho": {"id": 1}, "valorItem": "S", "descricao": "Sim", "ordem": 0}])]
        target = [revision_parameter("a", 1, listaOpcoes=[
            {"valorItem": "S", "descricao": "Sim, confirmar"},
            {"valorItem": "N", "descricao": "Não"},
        ])]
        (operation,) = operations(draft, target, "77")
        options = operation.body["listaOpcoes"]
        self.assertEqual(5, options[0]["id"])
        self.assertEqual("Sim, confirmar", options[0]["descricao"])
        self.assertEqual({"valorItem": "N", "descricao": "Não", "ordem": 1}, options[1])

    def test_lista_dinamica_nova_exige_configuracao(self) -> None:
        target = [revision_parameter("a", 1, tipo={"value": 4}, tipoOpcoesLista={"value": DYNAMIC_OPTIONS})]
        with self.assertRaisesRegex(ParameterError, "lista dinâmica nova"):
            operations([], target, "77")
        target[0]["dinamico"] = {"ativo": {"id": "x"}}
        (operation,) = operations([], target, "77")
        self.assertEqual("create", operation.action)
        self.assertEqual({"ativo": {"id": "x"}}, operation.body["dinamico"])

    def test_alvo_com_nomes_repetidos_e_rejeitado(self) -> None:
        with self.assertRaisesRegex(ParameterError, "repetidos: a"):
            operations([], [revision_parameter("a", 1), revision_parameter("a", 2)], "77")

    def test_dinamico_alterado_gera_update(self) -> None:
        draft = [draft_parameter(1, "a", 65535, dinamico={"x": 1})]
        target = [revision_parameter("a", 1, dinamico={"x": 2})]
        (operation,) = operations(draft, target, "77")
        self.assertEqual({"x": 2}, operation.body["dinamico"])

    def test_id_de_rascunho_nao_numerico_e_mantido(self) -> None:
        (operation,) = operations([], [revision_parameter("a", 1)], "abc")
        self.assertEqual({"id": "abc"}, operation.body["rascunho"])

    def test_operation_e_imutavel(self) -> None:
        with self.assertRaises(Exception):
            Operation("delete", "1", None).action = "x"  # type: ignore[misc]


if __name__ == "__main__":
    unittest.main()
