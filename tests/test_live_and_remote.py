"""Tests for AI Studio 1.1.0: live streaming reasoning feed, Tailscale remote access, and same-port preview."""
from __future__ import annotations

import http.client
import json
import os
import sys
import tempfile
import threading
import unittest
from pathlib import Path
from unittest.mock import patch

from aistudio import adapters, common, conductor, project, webui
from aistudio.store import Ledger


def _http_req(server, method, path, headers=None, body=b""):
    conn = http.client.HTTPConnection("127.0.0.1", server.server_port, timeout=5)
    try:
        conn.request(method, path, body=body, headers=headers or {})
        resp = conn.getresponse()
        raw = resp.read()
        return resp.status, dict(resp.getheaders()), raw
    finally:
        conn.close()


class LiveStreamingTests(unittest.TestCase):
    def test_common_run_streams_lines_and_enforces_timeout(self):
        seen = []
        r = common.run(
            [sys.executable, "-c", "import sys; print('alpha', flush=True); print('beta', flush=True)"],
            timeout=10,
            on_line=seen.append,
        )
        self.assertEqual(r.code, 0)
        self.assertEqual(seen, ["alpha", "beta"])
        self.assertIn("alpha", r.stdout)

        r2 = common.run(
            [sys.executable, "-c", "import time; print('start', flush=True); time.sleep(10)"],
            timeout=0.4,
            on_line=seen.append,
        )
        self.assertTrue(r2.timed_out)
        self.assertNotEqual(r2.code, 0)

    def test_stream_parsers_extract_and_redact(self):
        # Claude tool_use + thinking + secret redaction
        c_tool = json.dumps({
            "type": "assistant",
            "message": {"content": [{"type": "tool_use", "name": "Edit", "input": {"file_path": "src/app.js"}}]},
        })
        ev = adapters.parse_claude_stream_line(c_tool)
        self.assertEqual(ev["kind"], "edit")
        self.assertIn("app.js", ev["text"])

        c_think = json.dumps({
            "type": "assistant",
            "message": {"content": [{"type": "thinking", "thinking": "Kontrollerar sk-ant-SECRETKEY123456789012345 i koden"}]},
        })
        ev2 = adapters.parse_claude_stream_line(c_think)
        self.assertEqual(ev2["kind"], "thought")
        self.assertNotIn("SECRETKEY123456789012345", ev2["text"])

        # Codex reasoning + command/patch
        x_reason = json.dumps({
            "type": "item.completed",
            "item": {"type": "reasoning", "text": "Granskar validering för inmatningsfält"},
        })
        ev3 = adapters.parse_codex_stream_line(x_reason)
        self.assertEqual(ev3["kind"], "thought")
        self.assertIn("Granskar validering", ev3["text"])

        x_patch = json.dumps({
            "type": "item.completed",
            "item": {"type": "file_change", "changes": [{"path": "index.html", "kind": "update"}]},
        })
        ev4 = adapters.parse_codex_stream_line(x_patch)
        self.assertEqual(ev4["kind"], "edit")
        self.assertIn("index.html", ev4["text"])

    def test_live_tracker_ringbuffer_and_api_live_redaction(self):
        with tempfile.TemporaryDirectory() as td:
            home = Path(td) / "home"
            proj = Path(td) / "webapp"
            with patch.dict(os.environ, {"AISTUDIO_HOME": str(home)}):
                res = project.spark(proj, "Bygg en enkel startsida", name="LiveDemo", stack="web", ui=False)
                cfg = json.loads((proj / ".ai" / "project.json").read_text(encoding="utf-8"))
                pid = cfg["id"]

                # Record a canary observation in ledger.db to verify /api/live redacts it
                canary = "INTERNAL_CANARY_OBSERVATION_TEXT_9911"
                led = Ledger(home / "ledger.db")
                led.observe(pid, "G-001", "T-001", "claude", "review", canary)
                led.close()

                tracker = conductor._LiveTracker(conductor.state_dir(pid) / "live.json")
                tracker.begin("k1", "codex", "build", "T-001")
                for i in range(30):
                    tracker.event("k1", "codex", "build", "T-001", {"kind": "thought", "text": f"Steg {i} {canary}"})
                # Force flush
                tracker._flush_locked(force=True)
                raw = json.loads((conductor.state_dir(pid) / "live.json").read_text(encoding="utf-8"))
                self.assertEqual(len(raw["active"]), 1)
                self.assertLessEqual(len(raw["feed"]), 25)

                with webui.make_server(project=proj, port=0) as server:
                    t = threading.Thread(target=server.serve_forever, kwargs={"poll_interval": 0.05}, daemon=True)
                    t.start()
                    try:
                        # When not running, active_calls must be empty even if live.json has a stale entry
                        st, _, body = _http_req(server, "GET", f"/api/live?project={pid}",
                                                headers={"Host": f"127.0.0.1:{server.server_port}"})
                        self.assertEqual(st, 200)
                        data = json.loads(body)
                        self.assertEqual(data["active_calls"], [])
                        self.assertGreater(len(data["feed"]), 0)
                        self.assertEqual(data["preview_path"], f"/preview/{pid}/")
                        self.assertNotIn(canary, body.decode("utf-8"))

                        # When running=True, active_calls is returned
                        with patch.object(webui, "is_running", return_value=True):
                            st2, _, body2 = _http_req(server, "GET", f"/api/live?project={pid}",
                                                      headers={"Host": f"127.0.0.1:{server.server_port}"})
                            self.assertEqual(st2, 200)
                            data2 = json.loads(body2)
                            self.assertEqual(len(data2["active_calls"]), 1)
                            self.assertEqual(data2["active_calls"][0]["agent"], "codex")
                            self.assertEqual(data2["active_calls"][0]["role"], "build")
                    finally:
                        server.shutdown()
                        t.join(timeout=2)

                tracker.end("k1", "codex", "build", "T-001", "Klar")
                raw2 = json.loads((conductor.state_dir(pid) / "live.json").read_text(encoding="utf-8"))
                self.assertEqual(raw2["active"], [])


class RemoteAccessAndPreviewTests(unittest.TestCase):
    def test_validate_tailscale_host_strict(self):
        self.assertEqual(webui._validate_tailscale_host("My-PC.tail12ab.ts.net"), "my-pc.tail12ab.ts.net")
        self.assertEqual(webui._validate_tailscale_host("pc.tail12ab.ts.net:443"), "pc.tail12ab.ts.net:443")
        for bad in (
            "evil.example",
            "*.ts.net",
            "https://pc.tail12ab.ts.net",
            "pc.tail12ab.ts.net/path",
            "0.0.0.0",
            "192.168.1.10",
            "ts.net",
            ".ts.net",
            "pc.tail12ab.ts.net:99999",
            "",
        ):
            with self.subTest(bad=bad):
                with self.assertRaises(common.Fail):
                    webui._validate_tailscale_host(bad)

    def test_allow_host_binds_loopback_and_enforces_host_origin_csrf(self):
        with tempfile.TemporaryDirectory() as td:
            home = Path(td) / "home"
            proj = Path(td) / "webapp"
            with patch.dict(os.environ, {"AISTUDIO_HOME": str(home)}):
                project.spark(proj, "Bygg en demo", name="DemoRemote", stack="web", ui=False)
                cfg = json.loads((proj / ".ai" / "project.json").read_text(encoding="utf-8"))
                pid = cfg["id"]
                (proj / ".env").write_text("SECRET=should-never-leak\n", encoding="utf-8")
                outside = Path(td) / "outside.txt"
                outside.write_text("OUTSIDE_SECRET", encoding="utf-8")
                try:
                    os.symlink(outside, proj / "escape.txt")
                    has_symlink = True
                except OSError:
                    has_symlink = False

                ts_host = "desktop-test.tail99aa.ts.net"
                # Invalid --allow-host must fail closed before binding
                with self.assertRaises(common.Fail):
                    webui.make_server(project=proj, port=0, allow_hosts=["evil.example"])

                with webui.make_server(project=proj, port=0, allow_hosts=[ts_host]) as server:
                    # Bind address MUST remain strictly loopback!
                    self.assertEqual(server.server_address[0], "127.0.0.1")
                    t = threading.Thread(target=server.serve_forever, kwargs={"poll_interval": 0.05}, daemon=True)
                    t.start()
                    try:
                        # 1. Allowed Tailscale Host header works on GET /
                        st, _, _ = _http_req(server, "GET", "/", headers={"Host": ts_host})
                        self.assertEqual(st, 200)

                        # 2. Unknown Host header is rejected (403)
                        st, _, _ = _http_req(server, "GET", "/", headers={"Host": "evil.example"})
                        self.assertEqual(st, 403)

                        # 3. POST over Tailscale requires matching https:// Origin + X-AIStudio-Token
                        body = json.dumps({"allowed_hosts": [ts_host], "notify": "aistudio-test-123"}).encode()
                        base_hdrs = {
                            "Host": ts_host,
                            "Content-Type": "application/json",
                            "Content-Length": str(len(body)),
                            "X-AIStudio-Token": server.session_token,
                        }
                        # Wrong Origin -> 403
                        st, _, _ = _http_req(server, "POST", "/api/remote/config",
                                             headers={**base_hdrs, "Origin": "https://evil.example"}, body=body)
                        self.assertEqual(st, 403)
                        # Plain http:// Origin for Tailscale host -> 403
                        st, _, _ = _http_req(server, "POST", "/api/remote/config",
                                             headers={**base_hdrs, "Origin": f"http://{ts_host}"}, body=body)
                        self.assertEqual(st, 403)
                        # Missing token -> 403
                        no_tok = {k: v for k, v in base_hdrs.items() if k != "X-AIStudio-Token"}
                        st, _, _ = _http_req(server, "POST", "/api/remote/config",
                                             headers={**no_tok, "Origin": f"https://{ts_host}"}, body=body)
                        self.assertEqual(st, 403)
                        # Valid https:// Origin + Token -> 200
                        st, _, resp = _http_req(server, "POST", "/api/remote/config",
                                                headers={**base_hdrs, "Origin": f"https://{ts_host}"}, body=body)
                        self.assertEqual(st, 200)
                        rdata = json.loads(resp)
                        self.assertEqual(rdata["allowed_hosts"], [ts_host])
                        self.assertEqual(rdata["notify"], "https://ntfy.sh/aistudio-test-123")

                        # 4. Command injection in notify is rejected (400)
                        bad_notify = json.dumps({"notify": "sh -c 'id'"}).encode()
                        st, _, _ = _http_req(
                            server, "POST", "/api/remote/config",
                            headers={**base_hdrs, "Origin": f"https://{ts_host}", "Content-Length": str(len(bad_notify))},
                            body=bad_notify,
                        )
                        self.assertEqual(st, 400)

                        # 5. GET /api/remote requires session token
                        st, _, _ = _http_req(server, "GET", "/api/remote", headers={"Host": ts_host})
                        self.assertEqual(st, 403)
                        st, _, _ = _http_req(server, "GET", "/api/remote",
                                             headers={"Host": ts_host, "X-AIStudio-Token": server.session_token})
                        self.assertEqual(st, 200)

                        # 6. Same-port static preview works over Tailscale host & enforces strict confinement
                        st, hdrs, _ = _http_req(server, "GET", f"/preview/{pid}", headers={"Host": ts_host})
                        self.assertEqual(st, 302)
                        self.assertEqual(hdrs.get("Location"), f"/preview/{pid}/")

                        st, hdrs, raw = _http_req(server, "GET", f"/preview/{pid}/", headers={"Host": ts_host})
                        self.assertEqual(st, 200)
                        self.assertEqual(hdrs.get("Cache-Control"), "no-store")
                        self.assertEqual(hdrs.get("X-Content-Type-Options"), "nosniff")
                        self.assertIn(b"<html", raw.lower())

                        for forbidden in (
                            f"/preview/{pid}/.env",
                            f"/preview/{pid}/.git/HEAD",
                            f"/preview/{pid}/.ai/project.json",
                            f"/preview/{pid}/../outside.txt",
                            f"/preview/{pid}/%2e%2e/outside.txt",
                        ):
                            st, _, _ = _http_req(server, "GET", forbidden, headers={"Host": ts_host})
                            self.assertEqual(st, 403, f"expected 403 for {forbidden}")

                        if has_symlink:
                            st, _, _ = _http_req(server, "GET", f"/preview/{pid}/escape.txt", headers={"Host": ts_host})
                            self.assertEqual(st, 403)
                    finally:
                        server.shutdown()
                        t.join(timeout=2)

    def test_notify_validation_blocks_commands_from_ui(self):
        self.assertEqual(common.normalize_ntfy_target("my-secret-topic"), "https://ntfy.sh/my-secret-topic")
        self.assertEqual(common.normalize_ntfy_target("https://ntfy.sh/my-secret-topic"), "https://ntfy.sh/my-secret-topic")
        self.assertEqual(common.normalize_ntfy_target(""), "")
        for bad in ("curl https://evil.example", "https://evil.example/topic", "a", "has space"):
            with self.assertRaises(common.Fail):
                common.normalize_ntfy_target(bad)
        ok, _ = common.send_notification("echo hacked", "hi", allow_command=False)
        self.assertFalse(ok)


if __name__ == "__main__":
    unittest.main()
