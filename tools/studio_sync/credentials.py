"""Tokens do GitLab guardados no chaveiro do sistema (Windows, macOS ou Secret Service no Linux).

Se o chaveiro não estiver disponível, o token vale só até a ferramenta fechar e é pedido de novo.
"""

from __future__ import annotations

from typing import Any, Protocol

SERVICE = "studio-sync-gitlab"


class Backend(Protocol):
    def get_password(self, service: str, username: str) -> str | None: ...
    def set_password(self, service: str, username: str, password: str) -> None: ...
    def delete_password(self, service: str, username: str) -> None: ...


def _system_keyring() -> Any | None:
    try:
        import keyring

        return keyring
    except Exception:  # noqa: BLE001 - qualquer falha de importação significa "sem chaveiro"
        return None


class TokenStore:
    def __init__(self, backend: Backend | None = None, use_system: bool = True) -> None:
        self._backend = backend if backend is not None else (_system_keyring() if use_system else None)
        self._memory: dict[str, str] = {}

    @property
    def persistent(self) -> bool:
        return self._backend is not None

    def get(self, host: str) -> str:
        key = host.casefold()
        if key in self._memory:
            return self._memory[key]
        if self._backend is not None:
            try:
                return self._backend.get_password(SERVICE, key) or ""
            except Exception:  # noqa: BLE001
                return ""
        return ""

    def save(self, host: str, token: str) -> bool:
        """Guarda o token; devolve se ficou salvo de forma persistente."""
        key = host.casefold()
        self._memory[key] = token
        if self._backend is None:
            return False
        try:
            self._backend.set_password(SERVICE, key, token)
            return True
        except Exception:  # noqa: BLE001
            return False

    def delete(self, host: str) -> None:
        key = host.casefold()
        self._memory.pop(key, None)
        if self._backend is not None:
            try:
                self._backend.delete_password(SERVICE, key)
            except Exception:  # noqa: BLE001
                pass
