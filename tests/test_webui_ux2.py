"""Security and functional tests for AI Studio UX 2.0 web UI endpoints."""
import json
import os
import tempfile
import threading
import unittest
from http.client import HTTPConnection
from pathlib import Path
from unittest.mock import patch

from aistudio import gitx, project, webui
from aistudio.common import write_json
from aistudio.conductor import open_ledger, open_store


class WebUIUX2Tests(unittest.TestCase):
    def setUp(self):
        self.tmp = Path(tempfile.mkdtemp(prefix="aistudio-ux2-")).resolve()
        self.addCleanup(lambda: __import__("shutil").rmtree(self.tmp, ignore_errors=True))
        self.fake_home = self.tmp / "userhome"
        self.studio_home = self.tmp / "aistudio_home"
        self.outside = self.tmp / "outside_home"
        self.fake_home.mkdir()
        self.outside.mkdir()
        (self.outside / "secret.txt").write_text("TOP_SECRET_OUTSIDE", encoding="utf-8")

        self.ws = self.fake_home / "projekt"
        self.ws.mkdir()
        (self.fake_home / ".hidden_dir").mkdir()
        (self.ws / "plain_folder").mkdir()
        (self.ws / "plain_file.txt").write_text("never list files", encoding="utf-8")
        # Symlink escaping home directory
        (self.ws / "escape_link").symlink_to(self.outside)

        # Create a real AI Studio project inside workspace
        self.proj = self.ws / "demoapp"
        self.env_patch = patch.dict(os.environ, {
            "HOME": str(self.fake_home),
            "AISTUDIO_HOME": str(self.studio_home),
        })
        self.env_patch.start()
        self.addCleanup(self.env_patch.stop)

        project.spark(self.proj, "Bygg en demoapp", stack="python", build_ui_image=False)
        self.proj_cfg = json.loads((self.proj / ".ai" / "project.json").read_text(encoding="utf-8"))

        self.server = webui.make_server(project=str(self.proj), host="127.0.0.1", port=0)
        self.thread = threading.Thread(target=self.server.serve_forever, daemon=True)
        self.thread.start()
        self.addCleanup(self._stop_server)

    def _stop_server(self):
        self.server.shutdown()
        self.server.server_close()
        self.thread.join(timeout=5)

    def _req(self, method: str, path: str, body=None, headers=None):
        conn = HTTPConnection("127.0.0.1", self.server.server_port, timeout=10)
        try:
            hdrs = {"Host": f"127.0.0.1:{self.server.server_port}"}
            if headers:
                hdrs.update(headers)
            raw = None
            if body is not None:
                raw = json.dumps(body).encode("utf-8")
                hdrs["Content-Type"] = "application/json"
                hdrs["Content-Length"] = str(len(raw))
            conn.request(method, path, body=raw, headers=hdrs)
            resp = conn.getresponse()
            data = resp.read().decode("utf-8")
            return resp.status, json.loads(data)
        finally:
            conn.close()

    def _auth_headers(self):
        return {
            "X-AIStudio-Token": self.server.session_token,
            "Origin": f"http://127.0.0.1:{self.server.server_port}",
        }

    def test_fs_list_security_token_origin_home_confinement_and_no_files(self):
        # Missing token -> 403
        st, _ = self._req("GET", "/api/fs/list")
        self.assertEqual(st, 403)
        # Evil origin -> 403
        st, _ = self._req("GET", "/api/fs/list", headers={
            "X-AIStudio-Token": self.server.session_token,
            "Origin": "https://evil.example",
        })
        self.assertEqual(st, 403)
        # Path outside home -> 403
        st, _ = self._req("GET", f"/api/fs/list?dir={self.outside}", headers=self._auth_headers())
        self.assertEqual(st, 403)
        # Path traversal with .. outside home -> 403
        st, _ = self._req("GET", f"/api/fs/list?dir={self.ws}/../../outside_home", headers=self._auth_headers())
        self.assertEqual(st, 403)
        # Symlink escaping home -> 403
        st, _ = self._req("GET", f"/api/fs/list?dir={self.ws}/escape_link", headers=self._auth_headers())
        self.assertEqual(st, 403)

        # Valid directory listing: only visible subdirs inside home, no files, no escape symlink, marks AI Studio project
        st, data = self._req("GET", f"/api/fs/list?dir={self.ws}", headers=self._auth_headers())
        self.assertEqual(st, 200)
        self.assertTrue(data["ok"])
        names = [d["name"] for d in data["dirs"]]
        self.assertIn("demoapp", names)
        self.assertIn("plain_folder", names)
        self.assertNotIn("plain_file.txt", names)
        self.assertNotIn("escape_link", names)
        demo = next(d for d in data["dirs"] if d["name"] == "demoapp")
        self.assertTrue(demo["is_project"])
        self.assertEqual(demo["project_name"], self.proj_cfg["name"])

        # Home listing hides dot-directories
        st, hdata = self._req("GET", f"/api/fs/list?dir={self.fake_home}", headers=self._auth_headers())
        self.assertEqual(st, 200)
        self.assertEqual(hdata["parent"], "")
        self.assertNotIn(".hidden_dir", [d["name"] for d in hdata["dirs"]])

    def test_workspace_discovery_and_open_existing_project(self):
        # Missing token -> 403
        st, _ = self._req("GET", "/api/workspace")
        self.assertEqual(st, 403)

        # Create a second unregistered project in workspace
        second = self.ws / "otherapp"
        project.spark(second, "Annan app", stack="python", build_ui_image=False)
        second_cfg = json.loads((second / ".ai" / "project.json").read_text(encoding="utf-8"))

        st, ws_data = self._req("GET", "/api/workspace", headers=self._auth_headers())
        self.assertEqual(st, 200)
        found_ids = {d["id"] for d in ws_data["discovered"]}
        self.assertIn(self.proj_cfg["id"], found_ids)
        self.assertIn(second_cfg["id"], found_ids)

        # Open existing project registers it cleanly
        st, opened = self._req("POST", "/api/projects/open", body={"path": str(second)}, headers=self._auth_headers())
        self.assertEqual(st, 200)
        self.assertEqual(opened["id"], second_cfg["id"])

        # Reject opening folder outside home
        st, _ = self._req("POST", "/api/projects/open", body={"path": str(self.outside)}, headers=self._auth_headers())
        self.assertEqual(st, 403)

    def test_live_stepper_redacts_observations_and_run_start_stop_endpoints(self):
        # Seed a secret raw observation and verify /api/live never leaks it
        open_ledger().observe(self.proj_cfg["id"], "G-001", "T-001", "codex", "note", "LIVE_OBS_SECRET_XYZ123")
        st, live = self._req("GET", f"/api/live?project={self.proj_cfg['id']}")
        self.assertEqual(st, 200)
        self.assertTrue(live["ok"])
        self.assertEqual(len(live["steps"]), 5)
        self.assertNotIn("LIVE_OBS_SECRET_XYZ123", json.dumps(live))

        # Start and stop require CSRF token
        st, _ = self._req("POST", "/api/run/start", body={"project": self.proj_cfg["id"]})
        self.assertEqual(st, 403)
        st, _ = self._req("POST", "/api/run/stop", body={"project": self.proj_cfg["id"]})
        self.assertEqual(st, 403)

        # Authorized start invokes _spawn_team_run; authorized stop writes STOP file
        with patch.object(webui, "_spawn_team_run", return_value=True) as sp:
            st, res = self._req("POST", "/api/run/start",
                                body={"project": self.proj_cfg["id"], "hours": 2, "negotiate_roles": True},
                                headers=self._auth_headers())
            self.assertEqual(st, 200)
            self.assertTrue(res["running"])
            sp.assert_called_once()
        st, sres = self._req("POST", "/api/run/stop", body={"project": self.proj_cfg["id"], "now": False},
                             headers=self._auth_headers())
        self.assertEqual(st, 200)
        self.assertFalse(sres["running"])

    def test_goal_park_unpark_atomic_cas_409_and_release_question_preserved(self):
        st_db = open_store(self.proj_cfg["id"])
        try:
            g_blocked = st_db.goal_add("Blockerat mål")
            st_db.goal_update(g_blocked, status="blocked")
            q_domain = st_db.question_add("domain", {"description": "Vilken färg?"}, "Blå", False, True, None, goal=g_blocked)
            q_release = st_db.question_add("release", {"description": "Släpp till main?"}, "Släpp", False, False, None, goal=g_blocked)
            g_active = st_db.goal_add("Pågående mål")
            st_db.goal_update(g_active, status="active")
            g_done = st_db.goal_add("Klart mål")
            st_db.goal_update(g_done, status="done")
        finally:
            st_db.close()

        # Missing CSRF token -> 403
        code, _ = self._req("POST", "/api/goal/park", body={"project": self.proj_cfg["id"], "goal_id": g_blocked})
        self.assertEqual(code, 403)

        # Parking active or done goal -> 409 Conflict
        for forbidden_gid in (g_active, g_done):
            code, err = self._req("POST", "/api/goal/park",
                                  body={"project": self.proj_cfg["id"], "goal_id": forbidden_gid},
                                  headers=self._auth_headers())
            self.assertEqual(code, 409)
            self.assertFalse(err["ok"])

        # Parking blocked goal succeeds atomically, closes domain question, preserves D6 release question!
        code, parked = self._req("POST", "/api/goal/park",
                                 body={"project": self.proj_cfg["id"], "goal_id": g_blocked, "reason": "Väntar på senare"},
                                 headers=self._auth_headers())
        self.assertEqual(code, 200)
        self.assertEqual(parked["status"], "parked")
        self.assertEqual(parked["closed_questions"], [q_domain])

        # Answering the closed parked question returns 409 Conflict
        code, _ = self._req("POST", "/api/answer",
                            body={"project": self.proj_cfg["id"], "id": q_domain, "accept": True},
                            headers=self._auth_headers())
        self.assertEqual(code, 409)
        code, _ = self._req("POST", "/api/answer/reply",
                            body={"project": self.proj_cfg["id"], "id": q_domain, "text": "Grön"},
                            headers=self._auth_headers())
        self.assertEqual(code, 409)

        # D6 release question is still open!
        st_db = open_store(self.proj_cfg["id"])
        try:
            open_qids = [q["id"] for q in st_db.questions("open")]
            self.assertIn(q_release, open_qids)
            self.assertNotIn(q_domain, open_qids)
        finally:
            st_db.close()

        # Overview reports parked count cleanly
        code, ov = self._req("GET", f"/api/overview?project={self.proj_cfg['id']}")
        self.assertEqual(code, 200)
        self.assertEqual(ov["counts"]["parked"], 1)

        # Unpark succeeds and restores goal; second unpark returns 409
        code, unparked = self._req("POST", "/api/goal/unpark",
                                   body={"project": self.proj_cfg["id"], "goal_id": g_blocked},
                                   headers=self._auth_headers())
        self.assertEqual(code, 200)
        self.assertEqual(unparked["status"], "queued")
        code, _ = self._req("POST", "/api/goal/unpark",
                            body={"project": self.proj_cfg["id"], "goal_id": g_blocked},
                            headers=self._auth_headers())
        self.assertEqual(code, 409)

    def test_review_config_endpoint_updates_reviewers_and_trusted_baseline(self):
        # Missing CSRF -> 403
        code, _ = self._req("POST", "/api/review/config", body={"project": self.proj_cfg["id"], "reviewers": 2})
        self.assertEqual(code, 403)
        # Invalid reviewers value -> 400
        code, _ = self._req("POST", "/api/review/config",
                            body={"project": self.proj_cfg["id"], "reviewers": 3},
                            headers=self._auth_headers())
        self.assertEqual(code, 400)
        # Enable 2 reviewers -> 200 and updates /api/roles + trusted_baseline
        code, res = self._req("POST", "/api/review/config",
                              body={"project": self.proj_cfg["id"], "reviewers": 2},
                              headers=self._auth_headers())
        self.assertEqual(code, 200)
        self.assertEqual(res["reviewers"], 2)
        self.assertTrue(len(res["baseline"]) >= 7)

        code, rdata = self._req("GET", f"/api/roles?project={self.proj_cfg['id']}")
        self.assertEqual(code, 200)
        self.assertEqual(rdata["reviewers"], 2)

        # Switch back to 1 reviewer cleanly
        code, res1 = self._req("POST", "/api/review/config",
                               body={"project": self.proj_cfg["id"], "reviewers": 1},
                               headers=self._auth_headers())
        self.assertEqual(code, 200)
        self.assertEqual(res1["reviewers"], 1)


if __name__ == "__main__":
    unittest.main()
