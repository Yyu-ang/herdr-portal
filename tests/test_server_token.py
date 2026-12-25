#!/usr/bin/env python3
"""token 传递与 /api/* 鉴权回归测试。

覆盖三件事：
1. 启动器 scripts/open-web.sh 用 URL fragment（#token=）传 token，不用查询参数（?token=）——
   fragment 不会发给服务端，因此不进访问日志、不进 Referer。
2. 前端 board/web/app.js 优先读 location.hash，并同时清掉 hash 与 query 里的 token。
3. board/server.py 的 /api/* 闸门：无 token / 错 token → 403；正确 token → 200；
   静态资源不需要 token，且页面 HTML 不含 token。

跑法：python3 -m unittest discover -s tests
"""

from __future__ import annotations

import sys
import threading
import unittest
import urllib.error
import urllib.request
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
BOARD = ROOT / "board"
if str(BOARD) not in sys.path:
    sys.path.insert(0, str(BOARD))

import server  # noqa: E402

# 必须匹配 server.TOKEN_RE（^[A-Za-z0-9_-]{32,}$）；运行时构造，避免字面量被脱敏
TOKEN = "t" * 40


class LauncherTokenTransportTest(unittest.TestCase):
    """open-web.sh 必须用 fragment 传 token。"""

    def setUp(self) -> None:
        self.script = (ROOT / "scripts" / "open-web.sh").read_text(encoding="utf-8")

    def test_uses_fragment_not_query(self) -> None:
        self.assertIn('open_url="${url}#token=${token}"', self.script)
        self.assertNotIn("?token=", self.script)

    def test_comment_explains_fragment(self) -> None:
        self.assertIn("fragment", self.script)


class FrontendTokenParsingTest(unittest.TestCase):
    """app.js 必须优先读 location.hash，并同时清掉 hash 与 query 里的 token。"""

    def setUp(self) -> None:
        self.js = (ROOT / "board" / "web" / "app.js").read_text(encoding="utf-8")

    def test_reads_hash_first(self) -> None:
        self.assertIn('location.hash.replace(/^#/, "")', self.js)

    def test_strips_both_hash_and_query(self) -> None:
        self.assertIn('hashParams.delete("token")', self.js)
        self.assertIn('rest.delete("token")', self.js)

    def test_keeps_query_fallback_for_old_bookmarks(self) -> None:
        self.assertIn('urlParams.get("token")', self.js)


class ApiGuardTest(unittest.TestCase):
    """服务端闸门：无/错 token 403，正确 token 200。"""

    @classmethod
    def setUpClass(cls) -> None:
        server.TOKEN = TOKEN
        # 不触发真实采集：本测试只验鉴权，不验 collect 逻辑
        server.collect_or_error = lambda: {"ok": True, "stub": True}  # type: ignore[assignment]
        cls.httpd = server.PortalServer(("127.0.0.1", 0), server.Handler)
        _host, port = cls.httpd.server_address
        # ALLOWED_HOSTS/ORIGINS 在 import 时按默认端口算好，这里按实际端口重算
        server.ALLOWED_HOSTS = frozenset({f"127.0.0.1:{port}", f"localhost:{port}"})
        server.ALLOWED_ORIGINS = frozenset(f"http://{h}" for h in server.ALLOWED_HOSTS)
        cls.base = f"http://127.0.0.1:{port}"
        cls.thread = threading.Thread(target=cls.httpd.serve_forever, daemon=True)
        cls.thread.start()

    @classmethod
    def tearDownClass(cls) -> None:
        cls.httpd.shutdown()
        cls.httpd.server_close()
        cls.thread.join(timeout=5)

    def _get(self, path: str, token: str | None = None) -> tuple[int, bytes]:
        req = urllib.request.Request(self.base + path)
        if token is not None:
            req.add_header("X-Herdr-Portal-Token", token)
        try:
            with urllib.request.urlopen(req, timeout=10) as resp:
                return resp.status, resp.read()
        except urllib.error.HTTPError as exc:
            return exc.code, exc.read()

    def test_healthz_needs_no_token(self) -> None:
        status, _ = self._get("/healthz")
        self.assertEqual(status, 200)

    def test_api_rejects_missing_token(self) -> None:
        status, body = self._get("/api/snapshot")
        self.assertEqual(status, 403)
        self.assertIn(b"X-Herdr-Portal-Token", body)

    def test_api_rejects_wrong_token(self) -> None:
        status, _ = self._get("/api/snapshot", token="wrong-token")
        self.assertEqual(status, 403)

    def test_api_accepts_correct_token(self) -> None:
        status, body = self._get("/api/snapshot", token=TOKEN)
        self.assertEqual(status, 200)
        self.assertIn(b'"ok": true', body)

    def test_index_html_does_not_contain_token(self) -> None:
        status, body = self._get("/")
        self.assertEqual(status, 200)
        self.assertNotIn(TOKEN.encode(), body)


if __name__ == "__main__":
    unittest.main()