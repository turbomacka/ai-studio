"""Tests for AI Studio 0.5.0 observability & human-in-the-loop enhancements:
model telemetry, task detail drawer + inline guidance, opt-in plan draft gate, attention alerts, and SSE."""
import json
import os
import shutil
import tempfile
import threading
import unittest
from http.client import HTTPConnection
from pathlib import Path

from aistudio import pilot, project, sandbox, webui
from aistudio.conductor import Conductor, open_ledger


class ObservabilityAndWorkflowTests(unittest.TestCase):
    def setUp(self):
        self.tmp = Path(tempfile.mkdtemp(prefix="aistudio-obs-")).resolve()
        self.saved = os.environ.get("AISTUDIO_HOME")
        os.environ["AISTUDIO_HOME"] = str(self.tmp / "home")
        self.addCleanup(self._cleanup)

    def _cleanup(self):
        if self.saved is None:
            os.environ.pop("AISTUDIO_HOME", None)
        else:
            os.environ["AISTUDIO_HOME"] = self.saved
        shutil.rmtree(self.tmp, ignore_errors=True)

    def _req(self, server, method: str, path: str, body=None, headers=None):
        conn = HTTPConnection("127.0.0.1", server.server_port, timeout=10)
        try:
            hdrs = {"Host": f"127.0.0.1:{server.server_port}"}
            if headers:
                hdrs.update(headers)
            raw = None
            if body is not None:
                raw = json.dumps(body).encode("utf-8")
                hdrs["Content-Type"] = "application/json"
                hdrs["Content-Length"] = str(len(raw))
            conn.request(method, path, body=raw, headers=hdrs)
            resp = conn.getresponse()
            return resp.status, json.loads(resp.read().decode("utf-8"))
        finally:
            conn.close()

    def test_model_telemetry_aggregates_outcomes_and_redacts_observations(self):
        pilot.locate_fakeagent()
        pilot.user_config()
        proj = self.tmp / "telproj"
        project.spark(proj, "Testa telemetri", stack="python", build_ui_image=False)

        ledger = open_ledger()
        ledger.record_usage("p1", "codex", "build", 60.0, {}, True)
        ledger.record_usage("p1", "codex", "build", 40.0, {}, True)
        ledger.record_usage("p1", "claude", "review", 30.0, {}, True)
        ledger.record_outcome("p1", {"goal": "G-001", "id": "T-001", "tier": "professional",
                                     "builders": ["codex"], "attempts": 1, "rounds": 1, "status": "done"}, 2)
        ledger.record_outcome("p1", {"goal": "G-001", "id": "T-002", "tier": "professional",
                                     "builders": ["codex"], "attempts": 2, "rounds": 2, "status": "done"}, 4)
        ledger.observe("p1", "G-001", "T-001", "codex", "note", "TELEMETRY_SECRET_OBS_DO_NOT_LEAK")

        server = webui.make_server(project=str(proj), host="127.0.0.1", port=0)
        th = threading.Thread(target=server.serve_forever, daemon=True)
        th.start()
        try:
            st, data = self._req(server, "GET", "/api/telemetry")
            self.assertEqual(st, 200)
            self.assertTrue(data["ok"])
            self.assertNotIn("TELEMETRY_SECRET_OBS_DO_NOT_LEAK", json.dumps(data))
            by_ag = {m["agent"]: m for m in data["models"]}
            self.assertEqual(by_ag["codex"]["tasks_built"], 2)
            self.assertEqual(by_ag["codex"]["first_pass_pct"], 50)
            self.assertEqual(by_ag["codex"]["avg_build_seconds"], 50)
            self.assertEqual(by_ag["claude"]["avg_review_seconds"], 30)
        finally:
            server.shutdown()
            server.server_close()
            th.join(timeout=5)

    def test_opt_in_plan_draft_gate_pauses_before_build_and_resumes_on_approval(self):
        if sandbox.detect()[0] == "none":
            self.skipTest("no sandbox here")
        pilot.locate_fakeagent()
        pilot.user_config()
        proj = self.tmp / "draftproj"
        project.spark(proj, "Första målet", stack="python", build_ui_image=False)
        c = Conductor(proj)
        # Replace G-001 with a draft-reviewed goal
        c.store.goal_update("G-001", status="done")
        gid = project.add_goal(proj, "Bygg med plangranskning", review_plan=True)

        script = {
            f"plan:{gid}": pilot._plan("Lägg till dokumentation", "economy", ["README.md"], ["texten finns"]),
            "build:T-001": {"append": {"README.md": "\nDraft approved build.\n"}},
        }
        with pilot.fake_cli(script) as fk:
            pilot.clear_agents()
            # First run: plans & locks, pauses at plan_draft without building T-001!
            self.assertEqual(c.run(max_hours=0.2), 0)
            self.assertEqual(c.store.goal(gid)["status"], "plan_draft")
            build_calls = [e for e in pilot.fake_log(fk) if e.get("role") == "build" and "pid" in e]
            self.assertEqual(len(build_calls), 0)
            qs = [q for q in c.store.questions("open") if q["kind"] == "plan_approval"]
            self.assertEqual(len(qs), 1)

            # Live endpoint surfaces plan_draft alert
            cfg = json.loads((proj / ".ai" / "project.json").read_text(encoding="utf-8"))
            live = webui._live_payload(proj, cfg)
            self.assertTrue(any(a["kind"] == "plan_draft" for a in live["alerts"]))

            # Approving Q-xxx activates the goal and builds cleanly
            msg = project.answer(proj, qs[0]["id"], None, accept=True)
            self.assertIn("plan approved", msg)
            self.assertEqual(c.run(max_hours=0.2), 0)
            self.assertEqual(c.store.goal(gid)["status"], "done")
            self.assertIn("Draft approved build.", (proj / "README.md").read_text(encoding="utf-8"))

    def test_task_drawer_inline_guidance_review_loop_alert_and_sse_stream(self):
        if sandbox.detect()[0] == "none":
            self.skipTest("no sandbox here")
        pilot.locate_fakeagent()
        pilot.user_config()
        proj = self.tmp / "drawerproj"
        project.spark(proj, "Testa drawer och SSE", stack="python", build_ui_image=False)
        cfg = json.loads((proj / ".ai" / "project.json").read_text(encoding="utf-8"))

        # Lock a plan so T-001 has a real contract in git, and block T-001 with 2 review rounds
        script = {
            "plan:G-001": pilot._plan("Lägg till info", "economy", ["README.md"], ["info finns"]),
            "build:T-001": [
                {"reply": "BLOCKED: Need hint"},
                {"append": {"README.md": "\nGuided ok.\n"}},
            ],
        }
        with pilot.fake_cli(script) as fk:
            pilot.clear_agents()
            c = Conductor(proj)
            c.run(max_hours=0.2)
            c.store.task_update("T-001", rounds=2, status="blocked")

            server = webui.make_server(project=str(proj), host="127.0.0.1", port=0)
            th = threading.Thread(target=server.serve_forever, daemon=True)
            th.start()
            try:
                # 1. Task detail endpoint returns contract & metadata
                st, td = self._req(server, "GET", f"/api/task?project={cfg['id']}&id=T-001")
                self.assertEqual(st, 200)
                self.assertEqual(td["id"], "T-001")
                self.assertIn("README.md", td["files"])

                # 2. POST /api/task/note requires CSRF token
                st, _ = self._req(server, "POST", "/api/task/note",
                                  body={"project": cfg["id"], "task": "T-001", "note": "Använd svensk text"})
                self.assertEqual(st, 403)

                # 3. Authorized note saves guidance & unblocks T-001
                auth = {"X-AIStudio-Token": server.session_token,
                        "Origin": f"http://127.0.0.1:{server.server_port}"}
                st, updated = self._req(server, "POST", "/api/task/note",
                                        body={"project": cfg["id"], "task": "T-001",
                                              "note": "GUIDANCE_MARKER_SV_050", "unblock": True},
                                        headers=auth)
                self.assertEqual(st, 200)
                self.assertEqual(updated["status"], "doing")
                self.assertTrue(any("GUIDANCE_MARKER_SV_050" in n["text"] for n in updated["notes"]))

                # 4. Review-loop alert appears in /api/live (rounds >= 2 and doing)
                st, live = self._req(server, "GET", f"/api/live?project={cfg['id']}")
                self.assertEqual(st, 200)
                self.assertTrue(any(a["kind"] == "review_loop" and a["task"] == "T-001" for a in live["alerts"]))

                # 5. SSE rejects foreign origin (403) and streams event: ready on loopback
                st_evil, _ = self._req(server, "GET", f"/api/events?project={cfg['id']}",
                                       headers={"Origin": "https://evil.example"})
                self.assertEqual(st_evil, 403)

                conn = HTTPConnection("127.0.0.1", server.server_port, timeout=5)
                try:
                    conn.request("GET", f"/api/events?project={cfg['id']}",
                                 headers={"Host": f"127.0.0.1:{server.server_port}"})
                    resp = conn.getresponse()
                    self.assertEqual(resp.status, 200)
                    self.assertIn("text/event-stream", resp.getheader("Content-Type", ""))
                    first_line = resp.readline().decode("utf-8")
                    self.assertIn("event: ready", first_line)
                finally:
                    conn.close()
            finally:
                server.shutdown()
                server.server_close()
                th.join(timeout=5)

            # 6. Resuming injects our inline owner note directly into the builder prompt!
            c.store.goal_update("G-001", status="active")
            self.assertEqual(c.run(max_hours=0.2), 0)
            self.assertEqual(c.store.goal("G-001")["status"], "done")
            build_logs = [e for e in pilot.fake_log(fk) if e.get("role") == "build" and "pid" in e]
            self.assertIn("GUIDANCE_MARKER_SV_050", build_logs[-1]["prompt"])

    def test_one_click_web_preview_endpoint_and_confinement(self):
        from urllib.parse import urlsplit
        from aistudio.config import load_project
        proj = self.tmp / "webdemo"
        secret_outside = self.tmp / "outside_secret.txt"
        secret_outside.write_text("TOP_SECRET_OUTSIDE", encoding="utf-8")
        project.spark(proj, "Testa preview", stack="python", build_ui_image=False)
        cfg = load_project(proj)

        server = webui.make_server(project=str(proj), host="127.0.0.1", port=0)
        th = threading.Thread(target=server.serve_forever, daemon=True)
        th.start()
        tok = {"X-AIStudio-Token": server.session_token}
        preview_port = None
        try:
            # 1. Without index.html: can_preview is False, /api/preview/start returns 400
            st, live = self._req(server, "GET", f"/api/live?project={cfg['id']}")
            self.assertEqual(st, 200)
            self.assertFalse(live["can_preview"])
            self.assertEqual(live["preview_url"], "")
            st_no_idx, _ = self._req(server, "POST", "/api/preview/start",
                                     body={"project": cfg["id"]}, headers=tok)
            self.assertEqual(st_no_idx, 400)

            # 2. Add index.html + sensitive files + escape symlink
            (proj / "index.html").write_text("<h1>Norrsken</h1>", encoding="utf-8")
            (proj / ".env").write_text("API_KEY=leaked", encoding="utf-8")
            try:
                (proj / "escape.txt").symlink_to(secret_outside)
                has_symlink = True
            except OSError:
                has_symlink = False

            st, live2 = self._req(server, "GET", f"/api/live?project={cfg['id']}")
            self.assertEqual(st, 200)
            self.assertTrue(live2["can_preview"])

            # 3. Missing CSRF token rejected (403)
            st_unauth, _ = self._req(server, "POST", "/api/preview/start",
                                     body={"project": cfg["id"]})
            self.assertEqual(st_unauth, 403)

            # 4. Authorized start returns loopback URL and reuses on repeat call
            st_ok, res = self._req(server, "POST", "/api/preview/start",
                                   body={"project": cfg["id"]}, headers=tok)
            self.assertEqual(st_ok, 200)
            self.assertTrue(res["ok"])
            self.assertTrue(res["url"].startswith("http://127.0.0.1:"))
            st_ok2, res2 = self._req(server, "POST", "/api/preview/start",
                                     body={"project": cfg["id"]}, headers=tok)
            self.assertEqual(st_ok2, 200)
            self.assertEqual(res2["url"], res["url"])

            # /api/live now exposes the active preview_url
            _, live3 = self._req(server, "GET", f"/api/live?project={cfg['id']}")
            self.assertEqual(live3["preview_url"], res["url"])

            # 5. Preview server serves index.html and strictly blocks dotfiles, traversal, and symlink escape
            parsed = urlsplit(res["url"])
            preview_port = parsed.port
            conn = HTTPConnection("127.0.0.1", preview_port, timeout=5)
            try:
                conn.request("GET", "/")
                r = conn.getresponse()
                body = r.read().decode("utf-8")
                self.assertEqual(r.status, 200)
                self.assertIn("Norrsken", body)
                self.assertEqual(r.getheader("Cache-Control"), "no-store")
                self.assertEqual(r.getheader("X-Content-Type-Options"), "nosniff")

                for forbidden_path in ("/.env", "/.git/HEAD", "/.ai/project.json", "/../outside_secret.txt"):
                    conn.request("GET", forbidden_path)
                    rf = conn.getresponse()
                    rf.read()
                    self.assertEqual(rf.status, 403, f"expected 403 for {forbidden_path}")

                if has_symlink:
                    conn.request("GET", "/escape.txt")
                    rs = conn.getresponse()
                    rs.read()
                    self.assertEqual(rs.status, 403)
            finally:
                conn.close()
        finally:
            server.shutdown()
            server.server_close()
            th.join(timeout=5)

        # 6. Preview server must be closed after main server shutdown
        self.assertIsNotNone(preview_port)
        with self.assertRaises(OSError):
            c_dead = HTTPConnection("127.0.0.1", preview_port, timeout=1)
            try:
                c_dead.request("GET", "/")
                c_dead.getresponse()
            finally:
                c_dead.close()


if __name__ == "__main__":
    unittest.main()
