"""webui 只读看板的 HTTP 行为测试。"""
import json
import threading
import unittest
import urllib.error
import urllib.request
from http.server import ThreadingHTTPServer
from pathlib import Path

from memctl import webui


class WebUITests(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.root = Path(__file__).resolve().parents[1]
        cls.srv = ThreadingHTTPServer(("127.0.0.1", 0), webui._Handler)
        cls.srv.root = cls.root
        cls.port = cls.srv.server_port
        cls.thread = threading.Thread(target=cls.srv.serve_forever, daemon=True)
        cls.thread.start()

    @classmethod
    def tearDownClass(cls):
        cls.srv.shutdown()
        cls.srv.server_close()

    def _req(self, path, host=None, method="GET"):
        req = urllib.request.Request(
            f"http://127.0.0.1:{self.port}{path}",
            data=b"x" if method == "POST" else None, method=method)
        if host:
            req.add_header("Host", host)
        try:
            with urllib.request.urlopen(req, timeout=10) as r:
                return r.status, r.read().decode("utf-8")
        except urllib.error.HTTPError as e:
            return e.code, e.read().decode("utf-8")

    def test_home_renders(self):
        code, body = self._req("/")
        self.assertEqual(code, 200)
        self.assertIn("memctl 看板", body)
        self.assertNotIn("Traceback", body)

    def test_api_status_is_json(self):
        code, body = self._req("/api/status")
        self.assertEqual(code, 200)
        data = json.loads(body)
        for key in ("summary", "git", "stale", "flags", "leases"):
            self.assertIn(key, data)

    def test_foreign_host_rejected(self):
        code, _ = self._req("/", host="evil.example:80")
        self.assertEqual(code, 403)

    def test_write_methods_rejected(self):
        code, _ = self._req("/", method="POST")
        self.assertEqual(code, 405)

    def test_report_param_cannot_traverse(self):
        code, body = self._req("/?report=../../etc/passwd")
        self.assertEqual(code, 200)
        self.assertNotIn("root:x:", body)

    def test_escape(self):
        self.assertEqual(webui.E("<script>"), "&lt;script&gt;")


if __name__ == "__main__":
    unittest.main()
