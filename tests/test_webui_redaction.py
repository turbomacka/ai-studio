"""Independent tests for fail-closed observation redaction and shared leak fixtures (T-013 / G-001.C9)."""
import json
import os
import sqlite3
import tempfile
import threading
import unittest
from contextlib import closing, contextmanager
from http.client import HTTPConnection
from pathlib import Path
from unittest.mock import patch

from aistudio import common, webui
from aistudio.common import Fail
from aistudio.store import Ledger

try:
    import test_webui
except ImportError:
    from tests import test_webui


FIXED_503_BODY = {"ok": False, "error": "Svaret kunde inte skyddas."}


@contextmanager
def running_server(**kwargs):
    with webui.make_server(port=0, **kwargs) as server:
        thread = threading.Thread(target=server.serve_forever, daemon=True)
        thread.start()
        try:
            yield server
        finally:
            server.shutdown()
            thread.join()


def http_request(server, path, method="GET", headers=None, body=None, *, omit_host=False):
    conn = HTTPConnection("127.0.0.1", server.server_port, timeout=5)
    try:
        hdrs = dict(headers or {})
        conn.putrequest(method, path, skip_host=omit_host or "Host" in hdrs)
        for key, value in hdrs.items():
            conn.putheader(key, value)
        if body is None:
            conn.endheaders()
        else:
            conn.endheaders(body)
        response = conn.getresponse()
        resp_headers = {key.lower(): value for key, value in response.getheaders()}
        return response.status, resp_headers, response.read().decode("utf-8")
    finally:
        conn.close()


def authorized_post(server, path="/api/goal", payload=b"{}"):
    headers = {
        "X-AIStudio-Token": server.session_token,
        "Content-Type": "application/json",
        "Content-Length": str(len(payload)),
    }
    return http_request(server, path, method="POST", headers=headers, body=payload)


class SharedLeakFixtureTests(unittest.TestCase):
    def test_shared_fixtures_are_exported_with_expected_contract(self):
        secrets_list = test_webui.SECRETS
        canary = test_webui.OBS_CANARY

        self.assertIsInstance(secrets_list, list)
        self.assertGreaterEqual(len(secrets_list), 5)
        self.assertTrue(any(s.startswith("sk-ant-TESTKEY") and len(s) >= 24 for s in secrets_list))
        self.assertTrue(any(s.startswith("ya29.TESTOAUTH") and len(s) > len("ya29.TESTOAUTH") for s in secrets_list))
        self.assertTrue(any(s.startswith("ghp_TEST") and len(s) > len("ghp_TEST") for s in secrets_list))
        self.assertTrue(any(s.startswith("AIzaTEST") and len(s) > len("AIzaTEST") for s in secrets_list))
        self.assertIn("Bearer TESTTOKEN", secrets_list)

        for secret in secrets_list:
            scrubbed = webui.scrub(f"prefix {secret} suffix")
            self.assertIn("[REDACTED]", scrubbed)
            for start in range(len(secret) - 7):
                self.assertNotIn(secret[start:start + 8], scrubbed)

        self.assertIsInstance(canary, str)
        self.assertGreater(len(canary), 8)
        self.assertEqual(common.secret_hits(canary), [])
        self.assertEqual(webui.scrub(canary), canary)
        self.assertTrue(callable(test_webui.seed_observation))
        self.assertTrue(callable(test_webui.assert_leak_free))

    def test_seed_observation_writes_canary_via_ledger_observe_in_isolated_home(self):
        home = Path(self.enterContext(tempfile.TemporaryDirectory()))
        observed = []
        original_observe = Ledger.observe

        def spy_observe(ledger_self, project, goal, task, agent, kind, text):
            observed.append((project, text))
            return original_observe(ledger_self, project, goal, task, agent, kind, text)

        with patch.object(Ledger, "observe", spy_observe):
            test_webui.seed_observation(home, "proj-alpha")

        ledger_path = home / "ledger.db"
        self.assertTrue(ledger_path.is_file())
        self.assertEqual(observed, [("proj-alpha", test_webui.OBS_CANARY)])
        with closing(sqlite3.connect(ledger_path.as_uri() + "?mode=ro", uri=True)) as conn:
            rows = conn.execute("SELECT project, text FROM observations").fetchall()
        self.assertEqual(rows, [("proj-alpha", test_webui.OBS_CANARY)])

    def test_assert_leak_free_accepts_clean_payloads_and_rejects_leaks_or_extra_fields(self):
        clean_overview = json.dumps({
            "ok": True,
            "empty": False,
            "id": "p1",
            "name": "Projekt [REDACTED]",
            "items": [{"priority": 1, "label": "Text [REDACTED]", "command": "aistudio run"}],
        })
        test_webui.assert_leak_free(self, "/api/overview", 200, clean_overview)
        test_webui.assert_leak_free(self, "/api/overview", 503, json.dumps(FIXED_503_BODY))

        with self.assertRaises(AssertionError):
            test_webui.assert_leak_free(
                self, "/api/projects", 200, json.dumps({"ok": True, "projects": [], "unexpected": "x"}),
            )

        with self.assertRaises(AssertionError):
            test_webui.assert_leak_free(
                self, "/api/overview", 500, json.dumps({"ok": False, "error": "Fel.", "detail": "extra"}),
            )

        for secret in test_webui.SECRETS:
            fragment = secret[1:9]
            body = json.dumps({"ok": True, "message": f"läcka {fragment} här"})
            with self.subTest(fragment=fragment), self.assertRaises(AssertionError):
                test_webui.assert_leak_free(self, "/api/projects", 200, body)

        canary = test_webui.OBS_CANARY
        # Pick an 8-character slice containing any non-ASCII character when present so JSON escaping is tested too.
        non_ascii = next((idx for idx, ch in enumerate(canary) if ord(ch) > 127), 0)
        start = min(max(0, non_ascii - 3), len(canary) - 8)
        canary_slice = canary[start:start + 8]
        leaked_error = json.dumps({"ok": False, "error": f"fel {canary_slice}"})
        with self.assertRaises(AssertionError):
            test_webui.assert_leak_free(self, "/api/overview", 400, leaked_error)


class _RedactionTestBase(unittest.TestCase):
    def setUp(self):
        self.home = Path(self.enterContext(tempfile.TemporaryDirectory()))
        self.project_root = self.home / "proj"
        self.project_root.mkdir()
        self.ledger_path = self.home / "ledger.db"
        self.project_id = "proj-redaction"
        self.project_cfg = {"id": self.project_id, "name": "Demoprojekt beta"}
        self.guide_payload = {
            "running": False,
            "counts": {"queued": 2},
            "items": [{
                "priority": 1,
                "label": f"Ledtext {test_webui.OBS_CANARY} slut",
                "command": "aistudio run",
            }],
            "env": {"sandbox_backend": "none", "sandbox_detail": "ok", "cleared_agents": ["codex"]},
        }
        self.preview_payload = {"command": "echo ok"}
        self.goals_payload = []
        self.tasks_payload = []

        self.enterContext(patch.dict(os.environ, {"AISTUDIO_HOME": str(self.home)}))
        self.enterContext(patch.object(webui.service, "registered", return_value=[]))
        self.enterContext(patch.object(webui.Path, "cwd", return_value=self.home))
        self.enterContext(patch.object(webui, "load_project", side_effect=self._load_project))
        self.store_mock = self.enterContext(patch.object(webui, "open_store"))
        self.store_mock.return_value.goals.side_effect = lambda: list(self.goals_payload)
        self.store_mock.return_value.tasks.side_effect = lambda: list(self.tasks_payload)
        self.guide_mock = self.enterContext(
            patch.object(webui.advisor, "guide_project", side_effect=lambda _root: dict(self.guide_payload)),
        )
        self.enterContext(
            patch.object(webui.advisor, "preview_hints", side_effect=lambda _r, _c: dict(self.preview_payload)),
        )

    def _load_project(self, root):
        if Path(root).resolve() == self.project_root.resolve():
            return dict(self.project_cfg)
        return None

    def _ledger_snapshot(self):
        return self.ledger_path.read_bytes(), self.ledger_path.stat().st_mtime_ns

    def _assert_fixed_503(self, endpoint, status, headers, body):
        self.assertEqual(status, 503)
        self.assertEqual(headers.get("content-type"), "application/json; charset=utf-8")
        self.assertEqual(headers.get("cache-control"), "no-store")
        self.assertEqual(headers.get("x-content-type-options"), "nosniff")
        self.assertEqual(headers.get("x-frame-options"), "DENY")
        self.assertEqual(headers.get("referrer-policy"), "no-referrer")
        self.assertEqual(json.loads(body), FIXED_503_BODY)
        test_webui.assert_leak_free(self, endpoint, status, body)


class ObservationRedactionBehaviorTests(_RedactionTestBase):
    def test_redacts_observations_and_secrets_across_all_allowed_fields_on_get_and_post(self):
        # Seed under a different project ID: ledger observations are user-wide and must still be redacted.
        test_webui.seed_observation(self.home, "another-project")
        before = self._ledger_snapshot()

        combined = f"{test_webui.OBS_CANARY} " + " ".join(test_webui.SECRETS)
        self.project_cfg = {"id": self.project_id, "name": f"Namn {combined}", "private": combined}
        self.goals_payload = [{"id": "G-001", "title": f"Mål {combined}", "status": "queued", "data": combined}]
        self.tasks_payload = [{"id": "T-001", "title": f"Uppgift {combined}", "status": "ready", "reason": combined}]
        self.preview_payload = {"command": f"cmd {combined}", "extra": combined}

        connect_calls = []
        opened_conns = []
        real_connect = sqlite3.connect

        def tracking_connect(*args, **kwargs):
            connect_calls.append((args, kwargs))
            conn = real_connect(*args, **kwargs)
            opened_conns.append(conn)
            return conn

        def recording_post(server, body):
            token_mix = f"{combined} {server.session_token}"
            return 200, "/api/projects", {
                "ok": True,
                "message": token_mix,
                "projects": [{"id": self.project_id, "name": token_mix}],
                "disallowed": token_mix,
            }

        with patch.object(Ledger, "__init__", side_effect=AssertionError("Ledger must not be instantiated")), \
                patch.object(Ledger, "observations", side_effect=AssertionError("Ledger.observations forbidden")), \
                patch.object(webui.sqlite3, "connect", side_effect=tracking_connect), \
                patch.dict(webui.POST_ROUTES, {"/api/goal": recording_post}), \
                running_server(project=self.project_root) as server:
            self.guide_payload = {
                "running": False,
                "counts": {"queued": 2, "leaked_key": 7},
                "items": [{
                    "priority": 1,
                    "label": f"Etikett {combined} {server.session_token}",
                    "command": f"run {test_webui.OBS_CANARY}",
                    "hidden": combined,
                }],
                "env": {
                    "sandbox_backend": "none",
                    "sandbox_detail": f"detalj {combined}",
                    "cleared_agents": ["codex"],
                },
            }

            for endpoint, response in (
                ("/api/projects", http_request(server, "/api/projects")),
                ("/api/overview", http_request(server, "/api/overview")),
                ("/api/goal", authorized_post(server, "/api/goal", b"{}")),
            ):
                status, _, body = response
                with self.subTest(endpoint=endpoint):
                    self.assertEqual(status, 200)
                    self.assertIn("[REDACTED]", body)
                    self.assertNotIn(server.session_token, body)
                    test_webui.assert_leak_free(self, "/api/projects" if endpoint == "/api/goal" else endpoint, status, body)

            overview = json.loads(http_request(server, "/api/overview")[2])
            self.assertIs(overview["ok"], True)
            self.assertEqual(overview["counts"], {"queued": 2})
            self.assertEqual(overview["items"][0]["priority"], 1)

        self.assertGreaterEqual(len(connect_calls), 4)
        for args, kwargs in connect_calls:
            self.assertTrue(args[0].startswith("file:"), args)
            self.assertTrue(args[0].endswith("?mode=ro"), args)
            self.assertIs(kwargs.get("uri"), True)
        for conn in opened_conns:
            with self.assertRaises(sqlite3.ProgrammingError):
                conn.execute("SELECT 1")
        self.assertEqual(self._ledger_snapshot(), before)

    def test_length_threshold_and_longest_first_redaction(self):
        short_7 = "sju1234"
        exact_8 = "atta1234"
        prefix_obs = "prefix observation"
        longer_obs = "prefix observation extended tail"
        regex_obs = "obs[meta].*(foo)+?$"

        with closing(Ledger(self.ledger_path)) as ledger:
            for text in (short_7, exact_8, exact_8, prefix_obs, longer_obs, regex_obs):
                ledger.observe(self.project_id, "G-001", None, "codex", "synthetic", text)
        before = self._ledger_snapshot()

        self.guide_payload["items"] = [
            {"priority": 1, "label": f"keep {short_7} hide {exact_8}", "command": "aistudio status"},
            {"priority": 2, "label": f"full {longer_obs} end", "command": f"meta {regex_obs} tail"},
        ]

        with running_server(project=self.project_root) as server:
            status, _, body = http_request(server, "/api/overview")

        self.assertEqual(status, 200)
        items = json.loads(body)["items"]
        self.assertEqual(items[0]["label"], f"keep {short_7} hide [REDACTED]")
        self.assertEqual(items[1]["label"], "full [REDACTED] end")
        self.assertNotIn("extended tail", body)
        self.assertEqual(items[1]["command"], "meta [REDACTED] tail")
        self.assertEqual(self._ledger_snapshot(), before)

    def test_error_responses_redact_observations_and_secrets_through_json_pipeline(self):
        test_webui.seed_observation(self.home, self.project_id)

        def fail_handler(_server, body):
            if body.get("kind") == "domain":
                raise Fail(f"internal {test_webui.OBS_CANARY} {test_webui.SECRETS[0]}")
            raise RuntimeError(f"crash {test_webui.OBS_CANARY} {test_webui.SECRETS[2]}")

        fail_handler.fail_message = f"Fel: {test_webui.OBS_CANARY} och {test_webui.SECRETS[1]}"

        with patch.dict(webui.POST_ROUTES, {"/api/goal": fail_handler}), \
                running_server(project=self.project_root) as server:
            status, _, body = authorized_post(server, "/api/goal", b'{"kind":"domain"}')
            self.assertEqual(status, 400)
            self.assertEqual(json.loads(body), {"ok": False, "error": "Fel: [REDACTED] och [REDACTED]"})
            test_webui.assert_leak_free(self, "/api/goal", status, body)

            status, _, body = authorized_post(server, "/api/goal", b'{"kind":"unexpected"}')
            self.assertEqual(status, 500)
            test_webui.assert_leak_free(self, "/api/goal", status, body)

            self.guide_mock.side_effect = RuntimeError(f"boom {test_webui.OBS_CANARY} {test_webui.SECRETS[3]}")
            status, _, body = http_request(server, "/api/overview")
            self.assertEqual(status, 500)
            test_webui.assert_leak_free(self, "/api/overview", status, body)

    def test_absent_ledger_and_missing_home_dir_succeed_without_creating_ledger(self):
        missing_home = self.home / "never-created-home"

        def recording_post(_server, _body):
            return 200, "/api/projects", {"ok": True, "message": test_webui.OBS_CANARY}

        with patch.dict(os.environ, {"AISTUDIO_HOME": str(missing_home)}), \
                patch.dict(webui.POST_ROUTES, {"/api/goal": recording_post}), \
                running_server(project=self.project_root) as server:
            status_get, _, body_get = http_request(server, "/api/overview")
            status_post, _, body_post = authorized_post(server, "/api/goal", b"{}")

        self.assertEqual(status_get, 200)
        self.assertIn(test_webui.OBS_CANARY, json.loads(body_get)["items"][0]["label"])
        self.assertEqual(status_post, 200)
        self.assertEqual(json.loads(body_post)["message"], test_webui.OBS_CANARY)
        self.assertFalse(missing_home.exists())
        self.assertFalse((missing_home / "ledger.db").exists())

    def test_home_path_with_spaces_reads_ledger_via_valid_uri(self):
        spaced_home = self.home / "home with spaces"
        spaced_home.mkdir()
        test_webui.seed_observation(spaced_home, self.project_id)

        with patch.dict(os.environ, {"AISTUDIO_HOME": str(spaced_home)}), \
                running_server(project=self.project_root) as server:
            status, _, body = http_request(server, "/api/overview")

        self.assertEqual(status, 200)
        self.assertIn("[REDACTED]", body)
        test_webui.assert_leak_free(self, "/api/overview", status, body)


class FailClosedRedactionTests(_RedactionTestBase):
    def _assert_get_and_post_fail_closed(self, *, check_snapshot=True):
        before = self._ledger_snapshot() if check_snapshot else None
        post_calls = []

        def recording_post(_server, body):
            post_calls.append(body)
            return 200, "/api/projects", {"ok": True, "message": test_webui.OBS_CANARY}

        with patch.dict(webui.POST_ROUTES, {"/api/goal": recording_post}), \
                running_server(project=self.project_root) as server:
            get_resp = http_request(server, "/api/overview")
            post_resp = authorized_post(server, "/api/goal", b"{}")

        self._assert_fixed_503("/api/overview", *get_resp)
        self._assert_fixed_503("/api/goal", *post_resp)
        self.assertEqual(post_calls, [{}])
        if check_snapshot:
            self.assertEqual(self._ledger_snapshot(), before)

    def test_connect_error_fails_closed_on_get_post_and_all_json_errors(self):
        test_webui.seed_observation(self.home, self.project_id)
        before = self._ledger_snapshot()

        def recording_post(_server, _body):
            return 200, "/api/projects", {"ok": True, "message": test_webui.OBS_CANARY}

        with patch.object(webui.sqlite3, "connect", side_effect=sqlite3.OperationalError("database is locked")), \
                patch.dict(webui.POST_ROUTES, {"/api/goal": recording_post}), \
                running_server(project=self.project_root) as server:
            cases = [
                ("/api/overview", http_request(server, "/api/overview")),
                ("/api/projects", http_request(server, "/api/projects")),
                ("/api/missing", http_request(server, "/api/missing")),
                ("/api/overview", http_request(server, "/api/overview", headers={"Host": "evil.example"})),
                ("/api/goal", authorized_post(server, "/api/goal", b"{}")),
                ("/api/goal", http_request(server, "/api/goal", method="POST",
                                           headers={"Content-Type": "application/json", "Content-Length": "2"},
                                           body=b"{}")),
                ("/api/goal", authorized_post(server, "/api/goal", b"not-json")),
            ]
            for endpoint, resp in cases:
                with self.subTest(endpoint=endpoint, status=resp[0]):
                    self._assert_fixed_503(endpoint, *resp)

            # HTML index page does not pass through _json and remains reachable.
            html_status, html_headers, html_body = http_request(server, "/")
            self.assertEqual(html_status, 200)
            self.assertIn("text/html", html_headers.get("content-type", ""))
            self.assertNotIn(test_webui.OBS_CANARY, html_body)

        self.assertEqual(self._ledger_snapshot(), before)

    def test_corrupt_ledger_bytes_fail_closed(self):
        test_webui.seed_observation(self.home, self.project_id)
        self.ledger_path.write_bytes(b"corrupt synthetic bytes that are not sqlite")
        self._assert_get_and_post_fail_closed()

    def test_missing_observations_table_fails_closed_and_closes_connection(self):
        with closing(sqlite3.connect(self.ledger_path)) as conn, conn:
            conn.execute("CREATE TABLE other(id INTEGER PRIMARY KEY, val TEXT)")

        opened = []
        real_connect = sqlite3.connect

        def tracking_connect(*args, **kwargs):
            conn = real_connect(*args, **kwargs)
            opened.append(conn)
            return conn

        with patch.object(webui.sqlite3, "connect", side_effect=tracking_connect):
            self._assert_get_and_post_fail_closed()

        self.assertGreaterEqual(len(opened), 2)
        for conn in opened:
            with self.assertRaises(sqlite3.ProgrammingError):
                conn.execute("SELECT 1")

    def test_exclusive_lock_fails_closed(self):
        test_webui.seed_observation(self.home, self.project_id)
        with closing(sqlite3.connect(self.ledger_path)) as lock_conn:
            lock_conn.execute("PRAGMA journal_mode=DELETE").fetchone()
            lock_conn.execute("BEGIN EXCLUSIVE")
            try:
                self._assert_get_and_post_fail_closed()
            finally:
                lock_conn.rollback()

    def test_permission_error_and_unopenable_ledger_paths_fail_closed(self):
        with self.subTest("connect PermissionError"):
            test_webui.seed_observation(self.home, self.project_id)
            try:
                with patch.object(webui.sqlite3, "connect", side_effect=PermissionError("permission denied")):
                    self._assert_get_and_post_fail_closed()
            finally:
                self.ledger_path.unlink(missing_ok=True)

        with self.subTest("ledger.db is a directory"):
            self.ledger_path.mkdir()
            try:
                self._assert_get_and_post_fail_closed(check_snapshot=False)
                self.assertTrue(self.ledger_path.is_dir())
            finally:
                self.ledger_path.rmdir()

        with self.subTest("ledger.db is a dangling symlink"):
            missing_target = self.home / "missing-target.db"
            self.ledger_path.symlink_to(missing_target)
            try:
                self._assert_get_and_post_fail_closed(check_snapshot=False)
                self.assertTrue(self.ledger_path.is_symlink())
                self.assertFalse(missing_target.exists())
            finally:
                self.ledger_path.unlink(missing_ok=True)

        if hasattr(os, "geteuid") and os.geteuid() != 0:
            with self.subTest("chmod 000 ledger.db"):
                test_webui.seed_observation(self.home, self.project_id)
                bytes_before = self.ledger_path.read_bytes()
                os.chmod(self.ledger_path, 0o000)
                try:
                    mtime_before = self.ledger_path.stat().st_mtime_ns
                    self._assert_get_and_post_fail_closed(check_snapshot=False)
                    self.assertEqual(self.ledger_path.stat().st_mtime_ns, mtime_before)
                finally:
                    os.chmod(self.ledger_path, 0o600)
                self.assertEqual(self.ledger_path.read_bytes(), bytes_before)
                self.ledger_path.unlink(missing_ok=True)


if __name__ == "__main__":
    unittest.main()
