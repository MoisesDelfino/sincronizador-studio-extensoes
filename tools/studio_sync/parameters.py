"""Comparação e envio dos parâmetros de scripts e fontes dinâmicas.

O parametros.json local vem da revisão publicada, que não traz ids de rascunho nem a
configuração de listas dinâmicas (dinamico). Por isso os parâmetros são casados pelo nome
e as alterações locais são aplicadas sobre o parâmetro completo do rascunho.
"""

from __future__ import annotations

import copy
from dataclasses import dataclass
from typing import Any

# Campos editáveis no parametros.json; os demais (ids, layout, dinamico) vêm do rascunho.
EDITABLE_FIELDS = (
    "nome", "descricao", "tipo", "tipoOpcoesLista", "listaOpcoes", "valorPadrao",
    "obrigatorio", "habilitado", "visivel", "marcador", "dicaPreenchimento",
)
DYNAMIC_OPTIONS = 2
# Espaçamento usado pelo editor oficial no campo ordem.
ORDER_STEP = 65535


class ParameterError(ValueError):
    """O parametros.json local não pode ser enviado como está."""


@dataclass(frozen=True)
class Operation:
    """Operação que deixa o rascunho igual ao alvo: (ação, id do parâmetro no rascunho, corpo)."""

    action: str
    parameter_id: str | None
    body: dict[str, Any] | None


def _enum_value(value: Any) -> dict[str, Any] | None:
    if isinstance(value, dict):
        return {"value": value.get("value")}
    return None if value is None else {"value": value}


def _blank(value: Any) -> Any:
    return None if value == "" else value


def _options(items: Any) -> list[dict[str, Any]]:
    if not isinstance(items, list):
        return []
    return [
        {"valorItem": item.get("valorItem"), "descricao": item.get("descricao")}
        for item in items
        if isinstance(item, dict)
    ]


def _order_key(item: dict[str, Any]) -> float:
    order = item.get("ordem")
    return order if isinstance(order, (int, float)) else 0


def _ordered(parameters: list[Any]) -> list[dict[str, Any]]:
    # A ordenação é estável: sem ordem, vale a posição no arquivo.
    return sorted((item for item in parameters if isinstance(item, dict)), key=_order_key)


def normalize(parameter: dict[str, Any]) -> dict[str, Any]:
    """Somente o que o usuário edita, num formato comparável entre revisão e rascunho."""
    return {
        "nome": parameter.get("nome"),
        "descricao": parameter.get("descricao"),
        "tipo": _enum_value(parameter.get("tipo")),
        "tipoOpcoesLista": _enum_value(parameter.get("tipoOpcoesLista")),
        "listaOpcoes": _options(parameter.get("listaOpcoes")),
        "valorPadrao": _blank(parameter.get("valorPadrao")),
        "obrigatorio": bool(parameter.get("obrigatorio")),
        "habilitado": bool(parameter.get("habilitado")),
        "visivel": bool(parameter.get("visivel")),
        "marcador": bool(parameter.get("marcador")),
        "dicaPreenchimento": _blank(parameter.get("dicaPreenchimento")),
    }


def signature(parameters: list[Any] | None) -> list[dict[str, Any]] | None:
    """Parâmetros na ordem de exibição; None quando não há parâmetros conhecidos."""
    if parameters is None:
        return None
    return [normalize(item) for item in _ordered(parameters)]


def validate(parameters: Any) -> list[dict[str, Any]]:
    if not isinstance(parameters, list) or not all(isinstance(item, dict) for item in parameters):
        raise ParameterError("o parametros.json deve ser uma lista de objetos")
    names = [item.get("nome") for item in parameters]
    if any(not isinstance(name, str) or not name.strip() for name in names):
        raise ParameterError("todo parâmetro precisa de um nome")
    duplicated = sorted({name for name in names if names.count(name) > 1})
    if duplicated:
        raise ParameterError("nomes repetidos: " + ", ".join(duplicated))
    return parameters


def _merged_options(target: Any, current: Any) -> list[dict[str, Any]]:
    """Opções desejadas, reaproveitando o registro do rascunho com o mesmo valor."""
    existing = {
        item.get("valorItem"): item
        for item in (current if isinstance(current, list) else [])
        if isinstance(item, dict)
    }
    merged = []
    for position, option in enumerate(_options(target)):
        base = copy.deepcopy(existing.get(option["valorItem"], {}))
        base.update(option)
        base["ordem"] = position
        merged.append(base)
    return merged


def _body(target: dict[str, Any], current: dict[str, Any], draft_id: str, order: Any) -> dict[str, Any]:
    body = copy.deepcopy(current)
    wanted = normalize(target)
    for field in EDITABLE_FIELDS:
        body[field] = wanted[field]
    body["listaOpcoes"] = _merged_options(target.get("listaOpcoes"), current.get("listaOpcoes"))
    if "dinamico" in target:
        body["dinamico"] = copy.deepcopy(target["dinamico"])
    draft = str(draft_id)
    body["rascunho"] = {"id": int(draft) if draft.isdigit() else draft_id}
    body["ordem"] = order
    return body


def operations(
    draft_parameters: list[Any],
    target_parameters: Any,
    draft_id: str,
) -> list[Operation]:
    """Operações (delete, update, create) que deixam o rascunho igual ao alvo."""
    target = _ordered(validate(target_parameters))
    current = _ordered(draft_parameters)
    by_name = {item.get("nome"): item for item in current}
    wanted_names = [item.get("nome") for item in target]

    kept_in_draft_order = [item.get("nome") for item in current if item.get("nome") in wanted_names]
    kept_in_target_order = [name for name in wanted_names if name in by_name]
    new_at_end = all(name in by_name for name in wanted_names[: len(kept_in_target_order)])
    renumber = kept_in_draft_order != kept_in_target_order or not new_at_end
    last_order = max(
        (item["ordem"] if item.get("ordem") and isinstance(item["ordem"], (int, float)) else 0 for item in current),
        default=0,
    )

    result = [
        Operation("delete", str(item.get("id")), None)
        for item in current
        if item.get("nome") not in wanted_names
    ]
    creations: list[Operation] = []
    for position, parameter in enumerate(target):
        existing = by_name.get(parameter.get("nome"))
        if renumber:
            order = (position + 1) * ORDER_STEP
        elif existing is not None:
            order = existing.get("ordem")
        else:
            last_order += ORDER_STEP
            order = last_order
        if existing is None:
            options = _enum_value(parameter.get("tipoOpcoesLista"))
            if options is not None and options.get("value") == DYNAMIC_OPTIONS and not parameter.get("dinamico"):
                raise ParameterError(
                    f'o parâmetro "{parameter.get("nome")}" é uma lista dinâmica nova; informe a '
                    'configuração em "dinamico" ou crie-o pelo Studio'
                )
            creations.append(Operation("create", None, _body(parameter, {}, draft_id, order)))
            continue
        body = _body(parameter, existing, draft_id, order)
        changed = normalize(body) != normalize(existing) or order != existing.get("ordem")
        changed = changed or ("dinamico" in parameter and parameter["dinamico"] != existing.get("dinamico"))
        if changed:
            result.append(Operation("update", str(existing.get("id")), body))
    return result + creations
