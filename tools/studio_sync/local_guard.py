"""Aceita na API somente requisições da própria interface.

A interface não tem senha e fica em 127.0.0.1, mas qualquer site aberto no navegador consegue
enviar requisições a ela. A verificação barra:
- outros nomes no Host (DNS rebinding: evil.com resolvendo para 127.0.0.1);
- requisições de outra origem (Origin ou Sec-Fetch-Site);
- POST sem JSON: só o application/json obriga o navegador a pedir permissão (preflight) a outra
  origem, e a API não concede nenhuma.
"""

from __future__ import annotations

import re
from http import HTTPStatus

LOCAL_HOST = re.compile(r"(?:localhost|127\.0\.0\.1|\[::1\])(?::\d{1,5})?", re.IGNORECASE)
# Navegação direta (none) ou chamada da própria página (same-origin).
ALLOWED_FETCH_SITES = {"same-origin", "none"}
SAFE_METHODS = {"GET", "HEAD", "OPTIONS"}
FORBIDDEN = "Requisição recusada: a API aceita somente chamadas da própria interface do Studio Sync."
JSON_REQUIRED = "Requisição recusada: envie o corpo como application/json."


def _is_json(content_type: str | None) -> bool:
    return bool(content_type) and content_type.split(";", 1)[0].strip().lower() == "application/json"


def check(
    method: str,
    host: str | None,
    origin: str | None,
    fetch_site: str | None,
    content_type: str | None,
) -> tuple[HTTPStatus, str] | None:
    """Status e mensagem de recusa, ou None quando a requisição veio da própria interface."""
    if host is None or not LOCAL_HOST.fullmatch(host.strip()):
        return HTTPStatus.FORBIDDEN, FORBIDDEN
    if fetch_site is not None and fetch_site.strip().lower() not in ALLOWED_FETCH_SITES:
        return HTTPStatus.FORBIDDEN, FORBIDDEN
    # Sem Origin: navegação direta, curl ou GET da própria página (o navegador não o envia).
    if origin is not None and origin.strip().lower() != f"http://{host.strip()}".lower():
        return HTTPStatus.FORBIDDEN, FORBIDDEN
    if method.upper() not in SAFE_METHODS and not _is_json(content_type):
        return HTTPStatus.UNSUPPORTED_MEDIA_TYPE, JSON_REQUIRED
    return None
