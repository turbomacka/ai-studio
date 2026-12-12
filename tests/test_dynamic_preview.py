"""Unit and security tests for AI Studio 1.2.0 dynamic Podman preview & same-port reverse proxy."""
from __future__ import annotations

import http.client
import http.server
import json
import os
import tempfile
import threading
import time
import unittest
from pathlib import Path
from unittest.mock import MagicMock, patch

from aistudio import gitx, preview, project, webui


def _req(server, method, path, headers=None, body=b""):
    conn = http.client.HTTPConnection("127.0.0.1", server.server_port, timeout=5)
    try:
        conn.request(method, path, body=body, headers=headers or {})
        resp = conn.getresponse()
        return resp.status, dict(resp.getheaders()), resp.read()
    finally:
        conn.close()


class DynamicPreviewUnitTests(unittest.TestCase):
    def test_parse_dynamic_spec_validates_loopback_only(self):
        cfg = {
            "check_image": "localhost/aistudio-check-ui:0.1",
            "product_check": {
                "ui": {"start": "node demo/server.mjs", "url": "http://127.0.0.1:4385", "routes": ["/"], "ready_timeout": 20}
            },
        }
        spec = preview.parse_dynamic_spec(cfg)
        self.assertIsNotNone(spec)
        self.assertEqual(spec["container_port"], 4385)
        self.assertEqual(spec["image"], "localhost/aistudio-check-ui:0.1")

        # Reject non-loopback or external URLs (SSRF prevention)
        for bad_url in ("https://example.com:443", "http://10.0.0.5:8080", "http://169.254.169.254:80", "http://127.0.0.1:99999"):
            bad = {"product_check": {"ui": {"start": "node s.js", "url": bad_url}}}
            self.assertIsNone(preview.parse_dynamic_spec(bad), f"must reject {bad_url}")

    def test_html_cookie_location_and_csp_rewrites(self):
        html_in = b'<!doctype html><html><head><link href="/style.css"><script src="/app.js"></script></head><body><a href="/about">A</a></body></html>'
        out = preview.rewrite_html_for_prefix(html_in, "/preview/abc-1").decode("utf-8")
        self.assertIn('href="/preview/abc-1/style.css"', out)
        self.assertIn('src="/preview/abc-1/app.js"', out)
        self.assertIn('href="/preview/abc-1/about"', out)
        self.assertIn(f'<script src="/preview/abc-1/{preview.PROXY_SHIM_NAME}"></script>', out)
        # Idempotent: running again does not double-prefix
        out2 = preview.rewrite_html_for_prefix(out.encode("utf-8"), "/preview/abc-1").decode("utf-8")
        self.assertNotIn("/preview/abc-1/preview/abc-1/", out2)

        self.assertEqual(
            preview.rewrite_set_cookie("syn_demo=abc; Path=/; HttpOnly; SameSite=Strict", "/preview/abc-1"),
            "syn_demo=abc; Path=/preview/abc-1/; HttpOnly; SameSite=Strict",
        )
        self.assertIn("; Path=/preview/abc-1/", preview.rewrite_set_cookie("sid=1", "/preview/abc-1"))
        self.assertEqual(preview.rewrite_location("/dashboard", "/preview/abc-1", 4385), "/preview/abc-1/dashboard")
        self.assertEqual(
            preview.rewrite_location("http://127.0.0.1:4385/login", "/preview/abc-1", 4385),
            "/preview/abc-1/login",
        )
        csp = preview.build_preview_csp("https://pc.tail123.ts.net", "/preview/abc-1")
        self.assertIn("connect-src https://pc.tail123.ts.net/preview/abc-1/;", csp)
        self.assertIn("frame-ancestors 'none'", csp)


class DynamicPreviewProxySecurityTests(unittest.TestCase):
    def test_proxy_forwards_rewrites_strips_token_and_blocks_preview_referer(self):
        seen_requests = []

        class _FakeApp(http.server.BaseHTTPRequestHandler):
            def log_message(self, *args):
                pass

            def do_GET(self):
                seen_requests.append(("GET", self.path, dict(self.headers)))
                if self.path == "/":
                    body = b'<html><head><script src="/app.js"></script></head><body>DemoApp</body></html>'
                    self.send_response(200)
                    self.send_header("Content-Type", "text/html; charset=utf-8")
                    self.send_header("Set-Cookie", "syn_demo=tok123; Path=/; HttpOnly; SameSite=Strict")
                    self.send_header("Content-Length", str(len(body)))
                    self.end_headers()
                    self.wfile.write(body)
                else:
                    body = b'{"ok":true}'
                    self.send_response(200)
                    self.send_header("Content-Type", "application/json")
                    self.send_header("Content-Length", str(len(body)))
                    self.end_headers()
                    self.wfile.write(body)

            def do_POST(self):
                n = int(self.headers.get("Content-Length") or 0)
                raw = self.rfile.read(n)
                seen_requests.append(("POST", self.path, dict(self.headers), raw))
                body = json.dumps({
                    "echo": raw.decode("utf-8"),
                    "saw_token": "X-AIStudio-Token" in self.headers or "x-aistudio-token" in {k.lower() for k in self.headers},
                    "origin": self.headers.get("Origin", ""),
                    "host": self.headers.get("Host", ""),
                }).encode("utf-8")
                self.send_response(200)
                self.send_header("Content-Type", "application/json")
                self.send_header("Content-Length", str(len(body)))
                self.end_headers()
                self.wfile.write(body)

        upstream = http.server.ThreadingHTTPServer(("127.0.0.1", 0), _FakeApp)
        up_thread = threading.Thread(target=upstream.serve_forever, kwargs={"poll_interval": 0.05}, daemon=True)
        up_thread.start()
        try:
            with tempfile.TemporaryDirectory() as td:
                home = Path(td) / "home"
                proj = Path(td) / "dynapp"
                proj.mkdir()
                (proj / "server.js").write_text("console.log('hi');\n", encoding="utf-8")
                gitx.git(["init", "-q", "-b", "main"], proj)
                gitx.git(["add", "server.js"], proj)
                gitx.git(["commit", "-q", "-m", "init"], proj)
                with patch.dict(os.environ, {"AISTUDIO_HOME": str(home)}):
                    project.init(proj, name="DynApp", verify=["true"], commit=True)
                    cfg_path = proj / ".ai" / "project.json"
                    cfg = json.loads(cfg_path.read_text(encoding="utf-8"))
                    pid = cfg["id"]
                    cfg["product_check"] = {
                        "ui": {"start": "node server.js", "url": f"http://127.0.0.1:{upstream.server_port}", "routes": ["/"]}
                    }
                    cfg_path.write_text(json.dumps(cfg), encoding="utf-8")

                    ts_host = "pc.tail1234.ts.net"
                    with webui.make_server(project=proj, port=0, allow_hosts=[ts_host]) as server:
                        t = threading.Thread(target=server.serve_forever, kwargs={"poll_interval": 0.05}, daemon=True)
                        t.start()
                        try:
                            # Before start -> /api/live reports dynamic preview not yet running; /preview/<pid>/ returns 503
                            st, _, raw = _req(server, "GET", f"/api/live?project={pid}", headers={"Host": ts_host})
                            self.assertEqual(st, 200)
                            live = json.loads(raw)
                            self.assertTrue(live["can_preview"])
                            self.assertEqual(live["preview_kind"], "dynamic")
                            self.assertFalse(live["preview_running"])

                            st, _, _ = _req(server, "GET", f"/preview/{pid}/", headers={"Host": ts_host})
                            self.assertEqual(st, 503)

                            # Inject a live fake session pointing to our real local test HTTP server
                            fake_proc = MagicMock()
                            fake_proc.poll.return_value = None
                            sess = preview._PreviewSession(
                                project_id=pid, commit="abc", backend="podman", container_name="fake-c",
                                host_port=upstream.server_port, container_port=upstream.server_port,
                                ready_path="/", workdir=proj, proc=fake_proc, log_path=proj / "l.log",
                                started_at=time.monotonic(), last_used=time.monotonic(),
                            )
                            server._dyn_previews._sessions[pid] = sess

                            # 1. GET /preview/<pid>/ rewrites HTML, scopes cookie, sets path-scoped CSP
                            st, hdrs, body = _req(server, "GET", f"/preview/{pid}/", headers={"Host": ts_host})
                            self.assertEqual(st, 200)
                            txt = body.decode("utf-8")
                            self.assertIn(f'src="/preview/{pid}/app.js"', txt)
                            self.assertIn(f'src="/preview/{pid}/{preview.PROXY_SHIM_NAME}"', txt)
                            self.assertIn(f"Path=/preview/{pid}/", hdrs.get("Set-Cookie", ""))
                            self.assertIn(f"connect-src https://{ts_host}/preview/{pid}/;", hdrs.get("Content-Security-Policy", ""))
                            self.assertEqual(hdrs.get("Referrer-Policy"), "same-origin")

                            # 2. Proxy shim JS is served
                            st, hdrs, body = _req(server, "GET", f"/preview/{pid}/{preview.PROXY_SHIM_NAME}", headers={"Host": ts_host})
                            self.assertEqual(st, 200)
                            self.assertIn("javascript", hdrs.get("Content-Type", ""))
                            self.assertIn(b"window.fetch", body)

                            # 3. POST /preview/<pid>/api/action strips X-AIStudio-Token and rewrites Origin for upstream
                            payload = b'{"type":"bank-import"}'
                            st, _, resp = _req(
                                server, "POST", f"/preview/{pid}/api/action",
                                headers={
                                    "Host": ts_host,
                                    "Origin": f"https://{ts_host}",
                                    "X-AIStudio-Token": server.session_token,
                                    "Content-Type": "application/json",
                                    "Content-Length": str(len(payload)),
                                },
                                body=payload,
                            )
                            self.assertEqual(st, 200)
                            pdata = json.loads(resp)
                            self.assertFalse(pdata["saw_token"])
                            self.assertEqual(pdata["origin"], f"http://127.0.0.1:{upstream.server_port}")

                            # 4. POST /preview/<pid>/api/action with foreign Origin -> 403
                            st, _, _ = _req(
                                server, "POST", f"/preview/{pid}/api/action",
                                headers={
                                    "Host": ts_host,
                                    "Origin": "https://evil.example",
                                    "Content-Length": str(len(payload)),
                                },
                                body=payload,
                            )
                            self.assertEqual(st, 403)

                            # 5. Referer guard: requests from /preview/<pid>/ to AI Studio's / or /api/* are blocked (403)
                            st, _, _ = _req(
                                server, "GET", "/",
                                headers={"Host": ts_host, "Referer": f"https://{ts_host}/preview/{pid}/"},
                            )
                            self.assertEqual(st, 403)
                            st, _, _ = _req(
                                server, "GET", "/api/projects",
                                headers={"Host": ts_host, "Referer": f"https://{ts_host}/preview/{pid}/"},
                            )
                            self.assertEqual(st, 403)

                            # 6. POST /api/preview/stop clears the session
                            stop_body = json.dumps({"project": pid}).encode("utf-8")
                            with patch.object(server._dyn_previews, "_kill_session"):
                                st, _, raw = _req(
                                    server, "POST", "/api/preview/stop",
                                    headers={
                                        "Host": ts_host,
                                        "Origin": f"https://{ts_host}",
                                        "X-AIStudio-Token": server.session_token,
                                        "Content-Type": "application/json",
                                        "Content-Length": str(len(stop_body)),
                                    },
                                    body=stop_body,
                                )
                            self.assertEqual(st, 200)
                            self.assertFalse(json.loads(raw)["running"])
                            st, _, _ = _req(server, "GET", f"/preview/{pid}/", headers={"Host": ts_host})
                            self.assertEqual(st, 503)
                        finally:
                            server._dyn_previews._sessions.clear()
                            server.shutdown()
                            t.join(timeout=2)
        finally:
            upstream.shutdown()
            upstream.server_close()
            up_thread.join(timeout=2)


if __name__ == "__main__":
    unittest.main()
