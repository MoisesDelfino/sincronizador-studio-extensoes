from __future__ import annotations

import json
import threading
import unittest
import urllib.error
import urllib.request
from http import HTTPStatus
from http.server import ThreadingHTTPServer

from tools.studio_sync import local_guard
from tools.studio_sync.web import Handler

JSON = "application/json"


class LocalGuardTest(unittest.TestCase):
    def test_accepts_own_interface(self) -> None:
        for host in ("127.0.0.1:8765", "localhost:8765", "[::1]:8765", "LOCALHOST"):
            self.assertIsNone(local_guard.check("POST", host, f"http://{host}", "same-origin", JSON))
        self.assertIsNone(local_guard.check("GET", "127.0.0.1:1", None, "none", None))
        self.assertIsNone(local_guard.check("POST", "127.0.0.1:1", None, None, "application/json; charset=utf-8"))

    def test_rejects_other_host(self) -> None:
        for host in (None, "evil.com", "evil.com:8765", "127.0.0.1.evil.com", "127.0.0.1:80@evil.com"):
            result = local_guard.check("GET", host, None, None, None)
            self.assertEqual(result[0], HTTPStatus.FORBIDDEN, host)

    def test_rejects_other_origin(self) -> None:
        for fetch_site in ("cross-site", "same-site"):
            self.assertEqual(
                local_guard.check("GET", "127.0.0.1:1", None, fetch_site, None)[0], HTTPStatus.FORBIDDEN
            )
        self.assertEqual(
            local_guard.check("POST", "127.0.0.1:1", "http://evil.com", None, JSON)[0], HTTPStatus.FORBIDDEN
        )

    def test_post_requires_json(self) -> None:
        for content_type in (None, "text/plain", "application/x-www-form-urlencoded", "multipart/form-data"):
            result = local_guard.check("POST", "127.0.0.1:1", None, None, content_type)
            self.assertEqual(result[0], HTTPStatus.UNSUPPORTED_MEDIA_TYPE, content_type)


class LocalGuardServerTest(unittest.TestCase):
    def setUp(self) -> None:
        self.server = ThreadingHTTPServer(("127.0.0.1", 0), Handler)
        threading.Thread(target=self.server.serve_forever, daemon=True).start()
        self.addCleanup(self.server.server_close)
        self.addCleanup(self.server.shutdown)
        self.base = f"http://127.0.0.1:{self.server.server_port}"

    def call(self, path: str, headers: dict[str, str], data: bytes | None = None) -> int:
        request = urllib.request.Request(self.base + path, data, headers)
        try:
            return urllib.request.urlopen(request).status
        except urllib.error.HTTPError as error:
            return error.code

    def test_server_applies_guard(self) -> None:
        self.assertEqual(self.call("/api/state", {}), 200)
        self.assertEqual(self.call("/api/state", {"Host": "evil.com"}), 403)
        self.assertEqual(self.call("/api/state", {"Sec-Fetch-Site": "cross-site"}), 403)
        self.assertEqual(self.call("/", {"Host": "evil.com"}), 403)
        self.assertEqual(self.call("/api/cancel", {"Content-Type": "text/plain"}, b"{}"), 415)
        self.assertEqual(self.call("/api/cancel", {"Content-Type": JSON, "Origin": "http://evil.com"}, b"{}"), 403)
        self.assertEqual(self.call("/api/cancel", {"Content-Type": JSON}, json.dumps({}).encode()), 200)


if __name__ == "__main__":
    unittest.main()
