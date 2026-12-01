from __future__ import annotations

import json
import tempfile
import threading
import unittest
from pathlib import Path

from tools.studio_sync.api import (
    DEFAULT_REDIRECT_URI, OAUTH_BASE, SessionExpiredError, StudioApi, StudioApiError, _jsonp_payload,
)
from tools.studio_sync.auth import oauth_client_from_url
from tools.studio_sync.cache import ArtifactCache
from tools.studio_sync.models import ArtifactKind, SessionCredentials


class Response:
    def __init__(self, data: object = None, status: int = 200, text: str | None = None) -> None:
        self.data = data
        self.status_code = status
        self.text = text if text is not None else json.dumps(data)
        self.content = self.text.encode()

    def json(self) -> object:
        return self.data if self.data is not None else json.loads(self.text)

    def raise_for_status(self) -> None:
        if self.status_code >= 400:
            import requests
            raise requests.HTTPError(f"HTTP {self.status_code}")


class Session:
    """Sessão que responde por URL; o Studio aceita apenas o token vigente."""

    def __init__(self, valid_token: str, refresh: Response | None = None, tokeninfo: Response | None = None) -> None:
        self.headers: dict[str, str] = {}
        self.valid_token = valid_token
        self.refresh = refresh
        self.tokeninfo = tokeninfo
        self.calls: list[tuple[str, str, dict]] = []

    def request(self, method: str, url: str, **kwargs: object) -> Response:
        self.calls.append((method, url, kwargs))
        if url == f"{OAUTH_BASE}/authorize":
            return self.refresh or Response({}, 500)
        if url == f"{OAUTH_BASE}/tokeninfo":
            return self.tokeninfo or Response({}, 500)
        if self.headers.get("Authorization") != f"Bearer {self.valid_token}":
            return Response({}, 401)
        return Response({"ok": True})

    def get(self, url: str, **kwargs: object) -> Response:
        return self.request("GET", url, **kwargs)

    def post(self, url: str, **kwargs: object) -> Response:
        return self.request("POST", url, **kwargs)

    def count(self, url: str) -> int:
        return sum(call[1] == url for call in self.calls)


def build(session: Session, client_id: str = "client-1", token: str = "velho") -> StudioApi:
    api = StudioApi(
        SessionCredentials(token, "ctx", client_id=client_id, redirect_uri="https://app/cb"),
        session=session,  # type: ignore[arg-type]
        cache=ArtifactCache(Path(tempfile.mkdtemp())),
    )
    api.retry_delay = 0
    return api


NEW_TOKEN = Response(text='callback({"accessToken": " novo "})')


class TokenRefreshTest(unittest.TestCase):
    def test_expired_token_is_renewed_and_the_request_repeated(self) -> None:
        session = Session("novo", NEW_TOKEN)
        api = build(session)
        self.assertEqual(api._json("https://x/recurso"), {"ok": True})
        self.assertEqual(api.token_refreshes, 1)
        self.assertEqual(api.credentials.access_token, "novo")
        self.assertEqual(session.headers["Authorization"], "Bearer novo")
        params = next(call[2]["params"] for call in session.calls if call[1].endswith("/authorize"))
        self.assertEqual(params["client_id"], "client-1")
        self.assertEqual(params["redirect_uri"], "https://app/cb")
        self.assertEqual(params["previous_access_token"], "velho")
        self.assertEqual(session.calls[0][2].get("headers"), None)  # a chamada comum leva as credenciais da sessão
        refresh_headers = next(call[2]["headers"] for call in session.calls if call[1].endswith("/authorize"))
        self.assertEqual(refresh_headers, {"Authorization": None, "user-access": None})

    def test_later_requests_use_the_new_token_without_renewing_again(self) -> None:
        session = Session("novo", NEW_TOKEN)
        api = build(session)
        api._json("https://x/a")
        api._json("https://x/b")
        self.assertEqual(session.count(f"{OAUTH_BASE}/authorize"), 1)

    def test_default_redirect_uri_when_login_did_not_expose_one(self) -> None:
        session = Session("novo", NEW_TOKEN)
        api = StudioApi(SessionCredentials("velho", "ctx", client_id="c"), session=session,  # type: ignore[arg-type]
                        cache=ArtifactCache(Path(tempfile.mkdtemp())))
        api._json("https://x/a")
        params = next(call[2]["params"] for call in session.calls if call[1].endswith("/authorize"))
        self.assertEqual(params["redirect_uri"], DEFAULT_REDIRECT_URI)

    def test_failed_renewal_expires_the_session(self) -> None:
        for refresh in (None, Response({}, 400), Response(text="lixo"), Response({"outro": 1})):
            session = Session("novo", refresh)
            with self.assertRaises(SessionExpiredError):
                build(session)._json("https://x/a")

    def test_token_still_rejected_after_renewal_expires_the_session(self) -> None:
        session = Session("outro-token", NEW_TOKEN)
        with self.assertRaises(SessionExpiredError):
            build(session)._json("https://x/a")
        self.assertEqual(session.count(f"{OAUTH_BASE}/authorize"), 1)

    def test_without_client_id_there_is_no_renewal(self) -> None:
        session = Session("novo", NEW_TOKEN)
        with self.assertRaises(SessionExpiredError):
            build(session, client_id="")._json("https://x/a")
        self.assertEqual(session.count(f"{OAUTH_BASE}/authorize"), 0)

    def test_403_is_never_renewed(self) -> None:
        session = Session("velho")
        session.request = lambda *a, **k: Response({}, 403)  # type: ignore[method-assign]
        session.get = lambda *a, **k: Response({}, 403)  # type: ignore[method-assign]
        with self.assertRaises(SessionExpiredError):
            build(session)._json("https://x/a")

    def test_writes_are_renewed_and_repeated_too(self) -> None:
        session = Session("novo", NEW_TOKEN)
        api = build(session)
        api.discard_draft(ArtifactKind.JOB, "d1")
        self.assertEqual(api.token_refreshes, 1)
        self.assertEqual([c[0] for c in session.calls if c[1].endswith("/rascunhos/d1")], ["DELETE", "DELETE"])

    def test_post_is_renewed_too(self) -> None:
        session = Session("novo", NEW_TOKEN)
        api = build(session)
        api._post("https://x/a", json=[])
        self.assertEqual(api.token_refreshes, 1)

    def test_concurrent_401s_renew_only_once(self) -> None:
        session = Session("novo", NEW_TOKEN)
        api = build(session)
        threads = [threading.Thread(target=api._json, args=("https://x/a",)) for _ in range(6)]
        for thread in threads:
            thread.start()
        for thread in threads:
            thread.join()
        self.assertEqual(session.count(f"{OAUTH_BASE}/authorize"), 1)
        self.assertEqual(api.token_refreshes, 1)

    def test_already_renewed_token_is_not_renewed_again(self) -> None:
        session = Session("novo", NEW_TOKEN)
        api = build(session, token="atual")
        self.assertTrue(api.refresh_access_token("token-anterior"))
        self.assertEqual(session.count(f"{OAUTH_BASE}/authorize"), 0)

    def test_prepare_discovers_the_client_id_after_login(self) -> None:
        session = Session("velho", tokeninfo=Response({"client_id": "descoberto"}))
        api = build(session, client_id="")
        self.assertTrue(api.prepare_token_refresh())
        self.assertEqual(api.credentials.client_id, "descoberto")
        self.assertEqual(session.calls[0][2]["params"], {"access_token": "velho"})

    def test_prepare_without_discovery_is_harmless(self) -> None:
        for tokeninfo in (None, Response({}), Response({}, 500)):
            session = Session("velho", tokeninfo=tokeninfo)
            self.assertFalse(build(session, client_id="").prepare_token_refresh())

    def test_prepare_keeps_a_known_client_id_without_requests(self) -> None:
        session = Session("velho")
        self.assertTrue(build(session).prepare_token_refresh())
        self.assertEqual(session.calls, [])

    def test_jsonp_wrapper_is_removed_only_around_the_payload(self) -> None:
        self.assertEqual(_jsonp_payload('cb({"a": 1});'), {"a": 1})
        self.assertEqual(_jsonp_payload('{"a": 1}'), {"a": 1})
        self.assertEqual(_jsonp_payload('  jQuery.cb( {"a": "(x)"} )  '), {"a": "(x)"})

    def test_server_errors_are_still_retried_with_backoff(self) -> None:
        session = Session("velho")
        answers = [Response({}, 503), Response({}, 503), Response({"ok": 1})]
        session.get = lambda url, **kw: answers.pop(0)  # type: ignore[method-assign]
        self.assertEqual(build(session, token="velho")._json("https://x/a"), {"ok": 1})
        answers[:] = [Response({}, 503)] * 4
        with self.assertRaises(StudioApiError):
            build(session, token="velho")._json("https://x/a")


class OAuthClientFromUrlTest(unittest.TestCase):
    def test_reads_client_and_redirect_from_the_authorize_request(self) -> None:
        url = ("https://plataforma-oauth.betha.cloud/auth/oauth2/authorize?client_id=abc"
               "&redirect_uri=https%3A%2F%2Fscripts.plataforma.betha.cloud%2Fcb.html&response_type=token")
        self.assertEqual(oauth_client_from_url(url), ("abc", "https://scripts.plataforma.betha.cloud/cb.html"))

    def test_ignores_other_hosts_and_paths(self) -> None:
        for url in ("https://evil.com/auth/oauth2/authorize?client_id=abc",
                    "https://plataforma-oauth.betha.cloud/auth/oauth2/token?client_id=abc", "::::"):
            self.assertEqual(oauth_client_from_url(url), ("", ""))


if __name__ == "__main__":
    unittest.main()
