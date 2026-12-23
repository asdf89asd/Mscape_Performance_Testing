#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""协议性能测试台前端按钮/DOM/API路由全量静态校验 + 本地真实 HTTP 闭环回归测试。"""

import json
import os
import re
import socket
import sys
import threading
import unittest
import urllib.request

ROOT_DIR = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
if ROOT_DIR not in sys.path:
    sys.path.insert(0, ROOT_DIR)

import server as bench_server  # noqa: E402
from app.compat import ThreadingHTTPServer  # noqa: E402

HTML_PATH = os.path.join(ROOT_DIR, "web", "index.html")
JS_PATH = os.path.join(ROOT_DIR, "web", "app.js")
SRV_PATH = os.path.join(ROOT_DIR, "server.py")


class TestBenchUiAndBindings(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        with open(HTML_PATH, "r", encoding="utf-8") as f:
            cls.html = f.read()
        with open(JS_PATH, "r", encoding="utf-8") as f:
            cls.js = f.read()
        with open(SRV_PATH, "r", encoding="utf-8") as f:
            cls.srv = f.read()

    def test_tabs_match_sections(self):
        nav_tabs = set(re.findall(r'data-tab="([^"]+)"', self.html))
        sec_ids = set(re.findall(r'id="tab-([^"]+)"', self.html))
        self.assertGreaterEqual(len(nav_tabs), 14)
        self.assertEqual(nav_tabs, sec_ids)
        self.assertIn("modem5g", nav_tabs)
        self.assertIn("interference", nav_tabs)

    def test_all_static_buttons_bound(self):
        btns = re.findall(r"<button\b[^>]*>.*?</button>", self.html, flags=re.S)
        self.assertGreaterEqual(len(btns), 30)
        for b in btns:
            self.assertTrue(("onclick=" in b) or ("id=" in b), "未绑定按钮: " + b[:90])

    def test_inline_handlers_defined(self):
        defined = set(re.findall(r"\b(?:async\s+)?function\s+([A-Za-z_$][\w$]*)\s*\(", self.js))
        builtins = {"document", "window", "event", "this", "getElementById", "stopPropagation", "click"}
        missing = []
        for src_name, src in (("index.html", self.html), ("app.js", self.js)):
            for m in re.finditer(r'\b(on(?:click|change|input))="([^"]+)"', src):
                expr = m.group(2)
                for fn in re.findall(r"(?<![.\w$])([A-Za-z_$][\w$]*)\s*\(", expr):
                    if fn not in builtins and fn not in defined:
                        missing.append((src_name, fn, expr))
        self.assertEqual(missing, [], "未定义内联事件函数: " + str(missing))

    def test_dom_ids_exist(self):
        html_ids = set(re.findall(r'\bid="([^"]+)"', self.html))
        dyn_exact = set()
        dyn_prefix = set()
        for m in re.finditer(r'\bid="([^"]+)"', self.js):
            val = m.group(1)
            if "${" in val:
                dyn_prefix.add(val.split("${")[0])
            else:
                dyn_exact.add(val)
        all_static = html_ids | dyn_exact
        js_ids = sorted(set(re.findall(r'getElementById\s*\(\s*["\']([^"\']+)["\']\s*\)', self.js)))
        missing = [g for g in js_ids if g not in all_static and not any(g.startswith(p) for p in dyn_prefix)]
        self.assertEqual(missing, [], "缺失 DOM ID: " + str(missing))

    def test_frontend_apis_match_server(self):
        get_block = self.srv.split("def do_GET(self):")[1].split("def do_POST(self):")[0]
        post_block = self.srv.split("def do_POST(self):")[1].split("def main():")[0]
        get_exact = set(re.findall(r'path\s*==\s*"([^"]+)"', get_block))
        get_prefix = set(re.findall(r'path\.startswith\("([^"]+)"\)', get_block))
        post_exact = set(re.findall(r'path\s*==\s*"([^"]+)"', post_block))
        post_prefix = set(re.findall(r'path\.startswith\("([^"]+)"\)', post_block))

        calls = set()
        for m in re.finditer(r'api\(\s*([`"\'])(/api/[^`"\']*)\1(?:\s*,\s*\{([^}]*)\})?', self.js, flags=re.S):
            opts = m.group(3) or ""
            method = "POST" if re.search(r'method\s*:\s*["\']POST["\']', opts) else "GET"
            calls.add((method, m.group(2).split("?")[0]))
        for m in re.finditer(r'api\(\s*"(/api/[^"]+)"\s*\+', self.js):
            calls.add(("GET", m.group(1).split("?")[0]))

        bad = []
        for method, url_path in sorted(calls):
            exact = get_exact if method == "GET" else post_exact
            prefix = get_prefix if method == "GET" else post_prefix
            ok = (url_path in exact) or any(url_path.startswith(p) or p.startswith(url_path) for p in prefix)
            if not ok:
                bad.append((method, url_path))
        self.assertEqual(bad, [], "前端 API 在 server.py 未匹配: " + str(bad))


class TestBenchHttpEndpoints(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        sock = socket.socket(socket.AF_INET, socket.SOCK_STREAM)
        sock.bind(("127.0.0.1", 0))
        cls.port = sock.getsockname()[1]
        sock.close()
        cls.httpd = ThreadingHTTPServer(("127.0.0.1", cls.port), bench_server.BenchRequestHandler)
        cls.th = threading.Thread(target=cls.httpd.serve_forever, daemon=True)
        cls.th.start()
        cls.base = "http://127.0.0.1:{}".format(cls.port)
        cls.opener = urllib.request.build_opener(urllib.request.ProxyHandler({}))

    @classmethod
    def tearDownClass(cls):
        cls.httpd.shutdown()
        cls.httpd.server_close()

    def _req(self, method, path, body=None):
        data = json.dumps(body).encode("utf-8") if body is not None else None
        headers = {"Content-Type": "application/json"} if body is not None else {}
        req = urllib.request.Request(self.base + path, data=data, headers=headers, method=method)
        with self.opener.open(req, timeout=10) as resp:
            raw = resp.read()
            if "json" in resp.headers.get("Content-Type", ""):
                return resp.status, json.loads(raw.decode("utf-8"))
            return resp.status, raw.decode("utf-8", errors="replace")

    def test_all_readonly_and_control_endpoints(self):
        code, html = self._req("GET", "/")
        self.assertEqual(code, 200)
        self.assertIn("协议层性能测试台", html)

        code, health = self._req("GET", "/api/health")
        self.assertEqual(code, 200)
        self.assertTrue(health["ok"])
        mod_keys = {m["key"] for m in health["modules"]}
        for must in ("gpio", "serial", "can", "usb", "ethernet", "spi", "i2c", "modem5g", "pcie_wifi", "interference"):
            self.assertIn(must, mod_keys)

        for ep in (
            "/api/branding",
            "/api/sysinfo",
            "/api/discover",
            "/api/jtop",
            "/api/topology",
            "/api/dmesg?level=important&limit=20",
            "/api/logs?after=0",
            "/api/bench/status",
            "/api/profiles",
            "/api/profiles/template",
            "/api/baselines",
            "/api/reports",
        ):
            c, d = self._req("GET", ep)
            self.assertEqual(c, 200, "GET {} 失败".format(ep))
            self.assertIsInstance(d, dict)

        c, d = self._req("POST", "/api/bench/stop", {})
        self.assertEqual(c, 200)
        self.assertTrue(d["ok"])

        c, d = self._req("POST", "/api/bench/clear", {})
        self.assertEqual(c, 200)
        self.assertTrue(d["ok"])


if __name__ == "__main__":
    unittest.main()
