import ast
import hashlib
import io
import json
import re
import shlex
import socket
import sqlite3
import sys
import tempfile
import threading
import unittest
from concurrent.futures import ThreadPoolExecutor
from contextlib import ExitStack, closing, contextmanager, redirect_stderr, redirect_stdout
from http.client import HTTPConnection
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import Mock, patch
from urllib.parse import quote, urlsplit

from aistudio import adapters, gitx, roles, webui
from aistudio import store as state
from aistudio.__main__ import main
from aistudio.common import Fail, schema_errors, write_json
from aistudio.conductor import open_ledger, open_store, state_dir
from aistudio.store import Ledger


ROOT = Path(__file__).resolve().parents[1]

SECRETS = [
    "sk-ant-TESTKEY" + "Q7v3N9x2L6p4R8k5W1m7",
    "ya29.TESTOAUTH" + "M4z8H2w6",
    "ghp_TEST" + "P6j2V8s4",
    "AIzaTEST" + "B9q3K7y2",
    "Bearer TESTTOKEN",
]
OBS_CANARY = "syntetisk observationskanariefågel 7731"


def seed_observation(home, project_id):
    with closing(Ledger(Path(home) / "ledger.db")) as ledger:
        ledger.observe(project_id, "G-001", None, "codex", "synthetic", OBS_CANARY)


def assert_leak_free(test, endpoint, status, body):
    data = json.loads(body)
    test.assertEqual(data, webui.public(endpoint if 200 <= status < 300 else "error", data))
    for value in [*SECRETS, OBS_CANARY]:
        test.assertNotIn(value, body)
        # Every longer substring contains an eight-character window.
        for start in range(len(value) - 7):
            fragment = value[start:start + 8]
            test.assertNotIn(fragment, body)
            test.assertNotIn(json.dumps(fragment)[1:-1], body)


@contextmanager
def running_server(**kwargs):
    with webui.make_server(port=0, **kwargs) as server:
        thread = threading.Thread(target=server.serve_forever)
        thread.start()
        try:
            yield server
        finally:
            server.shutdown()
            thread.join()


def request(server, path, method="GET", headers=None, *, omit_host=False, body=None):
    pairs = headers.items() if isinstance(headers, dict) else tuple(headers or ())
    conn = HTTPConnection("127.0.0.1", server.server_port, timeout=5)
    try:
        conn.putrequest(method, path, skip_host=omit_host or any(key.lower() == "host" for key, _ in pairs))
        for key, value in pairs:
            conn.putheader(key, value)
        conn.endheaders(body)
        response = conn.getresponse()
        return response.status, response.read().decode()
    finally:
        conn.close()


def post(server, path="/api/goal", headers=(), body=b"", *, truncate=False, raw=False):
    conn = HTTPConnection("127.0.0.1", server.server_port, timeout=14)
    try:
        conn.putrequest("POST", path)
        conn.putheader("X-AIStudio-Token", server.session_token)
        for key, value in headers:
            conn.putheader(key, value)
        conn.endheaders(body)
        if truncate:
            conn.sock.shutdown(socket.SHUT_WR)
        response = conn.getresponse()
        payload = response.read().decode()
        return response.status, payload if raw else json.loads(payload)
    finally:
        conn.close()


def json_headers(body):
    return [("Content-Type", "application/json"), ("Content-Length", str(len(body)))]


class WebUIPostTests(unittest.TestCase):
    def test_csrf_matrix_rejects_before_dispatch_on_all_post_routes(self):
        routes = (
            "/api/answer", "/api/answer/reply", "/api/roles/mode", "/api/roles/set", "/api/roles/negotiate",
            "/api/chat", "/api/goal", "/api/goal/park", "/api/goal/unpark", "/api/spark",
            "/api/workspace", "/api/projects/open", "/api/projects/import", "/api/run/start", "/api/run/stop",
            "/api/task/note", "/api/preview/start", "/api/preview/stop", "/api/brief", "/api/editor/open",
            "/api/remote/config", "/api/notify/test",
            "/api/roles/models", "/api/review/config", "/api/local",
            "/api/github/connect", "/api/github/sync", "/api/github/push", "/api/github/pr",
            "/api/github/upload", "/api/github/settings", "/api/github/disconnect",
            "/api/github/auth/start", "/api/github/auth/cancel",
        )
        self.assertEqual(set(webui.POST_ROUTES), set(routes))
        calls = []

        def recorder(route):
            def record(server, body):
                calls.append((route, body))
                return 200, "error", {"ok": True, "error": f"route:{route}"}

            return record

        with ExitStack() as stack:
            folder = Path(stack.enter_context(tempfile.TemporaryDirectory()))
            stack.enter_context(patch.dict("os.environ", {"AISTUDIO_HOME": str(folder / "home")}))
            root = folder / "project"
            root.mkdir()
            project_id = "synthetic-project"
            gitx.git(["init", "-b", "main"], root)
            write_json(root / ".ai" / "project.json", {"id": project_id, "name": "Demoprojekt", "verify": []})
            gitx.git(["add", ".ai/project.json"], root)
            gitx.git(["commit", "-m", "Initialize synthetic project"], root)
            with closing(open_store(project_id)) as store:
                store.goal_add("Syntetiskt mål")
            seed_observation(folder / "home", project_id)

            def snapshot():
                files = {
                    path.relative_to(root): path.read_bytes()
                    for path in (root / ".ai").rglob("*") if path.is_file()
                }
                return (state_dir(project_id) / "state.db").read_bytes(), files

            before = snapshot()
            domain_calls = {
                name: stack.enter_context(patch.object(module, name))
                for module, names in (
                    (webui.project, ("answer", "add_goal", "spark")),
                    (webui.roles, ("set_mode", "set_roles", "negotiate_roles")),
                    (webui.advisor, ("chat_turn",)),
                )
                for name in names
            }
            generate = stack.enter_context(
                patch.object(webui.secrets, "token_urlsafe", wraps=webui.secrets.token_urlsafe)
            )
            server = stack.enter_context(running_server(project=root))
            generate.assert_called_once_with(24)
            host = f"127.0.0.1:{server.server_port}"
            status, page = request(server, "/", headers={"Host": host})
            self.assertEqual(status, 200)
            token = server.session_token
            self.assertIn(f'<meta name="aistudio-token" content="{token}">', page)

            token_header = "X-AIStudio-Token"
            local_host = ("Host", host)
            valid_token = (token_header, token)
            local_origin = ("Origin", "http://" + host)
            authorized = (local_host, valid_token, local_origin)
            rejected = {
                "missing token": (local_host,),
                "wrong token": (local_host, (token_header, "synthetic-wrong-value")),
                "foreign host": (("Host", "evil.example"), valid_token),
                "foreign origin": (local_host, valid_token, ("Origin", "http://evil.example")),
                "duplicate token": (*authorized, valid_token),
            }
            payloads = {route: {"project": project_id, "route": route} for route in routes}

            def send(route, headers):
                body = json.dumps(payloads[route]).encode("utf-8")
                status, response = request(
                    server, route, "POST", (*headers, *json_headers(body)), body=body,
                )
                self.assertNotIn(token, response)
                assert_leak_free(self, "error", status, response)
                return status, json.loads(response)

            with patch.dict(webui.POST_ROUTES, {route: recorder(route) for route in routes}):
                for route in routes:
                    for case, headers in rejected.items():
                        with self.subTest(route=route, case=case):
                            self.assertEqual(send(route, headers), (403, {"ok": False, "error": "forbidden"}))
                self.assertEqual(calls, [])
                for name, mock in domain_calls.items():
                    self.assertEqual(mock.call_count, 0, name)
                self.assertEqual(snapshot(), before)

                for route in routes:
                    with self.subTest(route=route, case="authorized"):
                        calls.clear()
                        self.assertEqual(send(route, authorized), (200, {"ok": True, "error": f"route:{route}"}))
                        self.assertEqual(calls, [(route, payloads[route])])

            self.assertEqual(send("/api/chat", authorized), (400, {"ok": False, "error": "Ogiltig begäran."}))
            domain_calls["chat_turn"].assert_not_called()

    def test_post_framing_rejects_invalid_requests_before_dispatch(self):
        calls = []

        def rec(server, body):
            calls.append(body)
            return 200, "error", {"ok": True}

        json_type = ("Content-Type", "application/json")
        length = ("Content-Length", "2")
        chunked = ("Transfer-Encoding", "chunked")
        cases = [
            ([json_type], b""),
            ([json_type, length, length], b""),
            ([json_type, chunked], b""),
            ([json_type, length, chunked], b""),
            ([("Content-Type", "text/plain"), length], b""),
            ([length], b""),
            ([json_type, json_type, length], b""),
        ]
        cases.extend(
            ([json_type, ("Content-Length", value)], b"")
            for value in ("-1", "+5", "1e3", "65537", "2 ", "1 0", "²", "9" * 5000)
        )
        cases.extend((json_headers(body), body) for body in (b"\xff", b"no", b"[]", b'{"a":NaN}'))
        with patch.dict(webui.POST_ROUTES, {"/api/goal": rec}), running_server() as server:
            for headers, body in cases:
                with self.subTest(headers=str(headers)[:100], body=body):
                    self.assertEqual(post(server, headers=headers, body=body),
                                     (400, {"ok": False, "error": "Ogiltig begäran."}))
            self.assertEqual(
                post(server, headers=[json_type, ("Content-Length", "100")],
                     body=b'{"goal":1}', truncate=True),
                (400, {"ok": False, "error": "Ogiltig begäran."}),
            )
            self.assertEqual(calls, [])

    def test_valid_post_dispatches_once(self):
        calls = []

        def rec(server, body):
            calls.append(body)
            return 201, "/api/projects", {"ok": True, "private": "synthetic"}

        body = '{"goal":"Mål"}'.encode("utf-8")
        body += b" " * (65536 - len(body))
        headers = [("Content-Type", "application/json; charset=utf-8"), ("Content-Length", "65536")]
        with patch.dict(webui.POST_ROUTES, {"/api/goal": rec}), running_server() as server:
            self.assertEqual(post(server, headers=headers, body=body), (201, {"ok": True}))
        self.assertEqual(calls, [{"goal": "Mål"}])

    def test_routes_return_404_before_reading_the_body(self):
        self.assertEqual(set(webui.POST_ROUTES), {
            "/api/answer", "/api/answer/reply", "/api/roles/mode", "/api/roles/set", "/api/roles/negotiate",
            "/api/chat", "/api/goal", "/api/goal/park", "/api/goal/unpark", "/api/spark",
            "/api/workspace", "/api/projects/open", "/api/projects/import", "/api/run/start", "/api/run/stop",
            "/api/task/note", "/api/preview/start", "/api/preview/stop", "/api/brief", "/api/editor/open",
            "/api/remote/config", "/api/notify/test",
            "/api/roles/models", "/api/review/config", "/api/local",
            "/api/github/connect", "/api/github/sync", "/api/github/push", "/api/github/pr",
            "/api/github/upload", "/api/github/settings", "/api/github/disconnect",
            "/api/github/auth/start", "/api/github/auth/cancel",
        })
        with patch.dict(webui.POST_ROUTES, {"/api/goal": None}), running_server() as server:
            for path in ("/api/missing", "/api/goal"):
                with self.subTest(path=path):
                    self.assertEqual(post(server, path),
                                     (404, {"ok": False, "error": "Sidan finns inte."}))

    def test_handler_errors_use_fixed_messages(self):
        secret = "sk-ant-" + "TESTKEYX secret"

        def rec(server, body):
            if body.get("domain"):
                raise Fail(secret)
            raise RuntimeError(secret)

        with patch.dict(webui.POST_ROUTES, {"/api/goal": rec}), running_server() as server:
            domain, unexpected = b'{"domain":true}', b"{}"
            fallback = "Det gick inte att utföra åtgärden."
            self.assertEqual(post(server, headers=json_headers(domain), body=domain),
                             (400, {"ok": False, "error": fallback}))
            rec.fail_message = "Målet kunde inte sparas."
            self.assertEqual(post(server, headers=json_headers(domain), body=domain),
                             (400, {"ok": False, "error": rec.fail_message}))
            self.assertEqual(post(server, headers=json_headers(unexpected), body=unexpected),
                             (500, {"ok": False, "error": fallback}))

    def test_extra_projects_are_shared_between_get_and_post(self):
        calls = []

        def rec(server, body):
            root, cfg = webui._resolve_project(server, body.get("project"))
            calls.append(root)
            return 200, "/api/projects", {"ok": True, "projects": [cfg]}

        with tempfile.TemporaryDirectory() as folder, patch.dict("os.environ", {"AISTUDIO_HOME": folder}):
            root = Path(folder).resolve()
            first, second = root / "first", root / "second"
            for path, project_id, name in ((first, "first", "Projekt A"), (second, "second", "Projekt B")):
                (path / ".ai").mkdir(parents=True)
                (path / ".ai" / "project.json").write_text(
                    json.dumps({"id": project_id, "name": name}), encoding="utf-8",
                )
            guide = {
                "items": [],
                "env": {"sandbox_backend": "none", "sandbox_detail": "", "cleared_agents": []},
            }
            with patch.object(webui.Path, "cwd", return_value=root), \
                    patch.object(webui.advisor, "guide_project", return_value=guide), \
                    patch.dict(webui.POST_ROUTES, {"/api/goal": rec}), running_server(project=first) as server:
                server.extra_roots.append(second)
                status, body = request(server, "/api/projects")
                self.assertEqual(status, 200)
                self.assertEqual([row["id"] for row in json.loads(body)["projects"]], ["first", "second"])
                status, body = request(server, "/api/overview?project=second")
                self.assertEqual(status, 200)
                data = json.loads(body)
                self.assertEqual((data["id"], data["name"]), ("second", "Projekt B"))

                body = b'{"project":"second"}'
                self.assertEqual(post(server, headers=json_headers(body), body=body)[0], 200)
                missing = (404, {"ok": False, "error": "Projektet finns inte."})
                status, body = request(server, "/api/overview?project=unknown")
                self.assertEqual((status, json.loads(body)), missing)
                for body in (b'{"project":"unknown"}', b"{}"):
                    self.assertEqual(post(server, headers=json_headers(body), body=body), missing)
            self.assertEqual(calls, [second])


class WebUICsrfIndependentTests(unittest.TestCase):
    ROUTES = (
        "/api/answer", "/api/roles/mode", "/api/roles/set", "/api/roles/negotiate",
        "/api/chat", "/api/goal", "/api/spark",
    )

    def _setup_project(self, stack):
        folder = Path(stack.enter_context(tempfile.TemporaryDirectory()))
        home, root, project_id = folder / "home", folder / "project", "synthetic-csrf-project"
        stack.enter_context(patch.dict("os.environ", {"AISTUDIO_HOME": str(home)}))
        root.mkdir()
        gitx.git(["init", "-b", "main"], root)
        write_json(root / ".ai" / "project.json", {"id": project_id, "name": "CSRF-demo", "verify": []})
        gitx.git(["add", ".ai/project.json"], root)
        gitx.git(["commit", "-m", "Init synthetic csrf project"], root)
        with closing(open_store(project_id)) as store:
            store.goal_add("Syntetiskt CSRF-mål")
        seed_observation(home, project_id)
        return home, root, project_id

    def test_csrf_precedes_dispatch_and_framing_edge_cases(self):
        calls = []

        def recorder(route):
            def record(server, body):
                calls.append((route, body))
                return 200, "error", {"ok": True, "error": f"route:{route}"}
            return record

        with ExitStack() as stack:
            home, root, project_id = self._setup_project(stack)

            def snapshot():
                return (
                    {p.relative_to(root): p.read_bytes() for p in (root / ".ai").rglob("*") if p.is_file()},
                    {p.relative_to(home): p.read_bytes() for p in state_dir(project_id).rglob("*") if p.is_file()},
                    (home / "ledger.db").read_bytes(),
                )

            before = snapshot()
            domain_mocks = [
                stack.enter_context(patch.object(module, name))
                for module, names in (
                    (webui.project, ("answer", "add_goal", "spark")),
                    (webui.roles, ("set_mode", "set_roles", "negotiate_roles")),
                    (webui.advisor, ("chat_turn",)),
                ) for name in names
            ]
            generate = stack.enter_context(patch.object(webui.secrets, "token_urlsafe", wraps=webui.secrets.token_urlsafe))
            server = stack.enter_context(running_server(project=root))
            generate.assert_called_once_with(24)

            ip_host, local_host = f"127.0.0.1:{server.server_port}", f"localhost:{server.server_port}"
            wrong_port = server.server_port - 1 if server.server_port > 1 else server.server_port + 1
            status, page = request(server, "/", headers={"Host": local_host})
            self.assertEqual(status, 200)
            token = re.search(r'name="aistudio-token" content="([^"]+)"', page)[1]
            self.assertRegex(token, r"^[A-Za-z0-9_-]{32}$")
            self.assertEqual(token, server.session_token)
            for bad_headers, omit in (({"Host": "evil.example"}, False), ([("Host", ip_host), ("Host", ip_host)], False), ({}, True)):
                st, raw = request(server, "/", headers=bad_headers, omit_host=omit)
                self.assertEqual(st, 403)
                self.assertNotIn(token, raw)

            hdr = "X-AIStudio-Token"
            h_ip, tok = ("Host", ip_host), (hdr, token)
            flipped = token.swapcase() if token.swapcase() != token else token + "a"
            body = json.dumps({"project": project_id}).encode("utf-8")
            jhdrs = json_headers(body)

            def assert_forbidden(path, headers, *, omit_host=False, raw_body=body, framing=jhdrs):
                st, raw = request(server, path, "POST", (*headers, *framing), omit_host=omit_host, body=raw_body)
                self.assertEqual((st, json.loads(raw)), (403, {"ok": False, "error": "forbidden"}))
                self.assertNotIn(token, raw)
                assert_leak_free(self, "error", st, raw)

            for route in self.ROUTES:
                for path in (route, route + "?probe=1"):
                    for headers in ((h_ip,), (h_ip, (hdr, "wrong")), (("Host", "evil.example"), tok),
                                    (h_ip, tok, ("Origin", "http://evil.example")), (h_ip, tok, tok)):
                        with self.subTest(path=path, headers=headers):
                            assert_forbidden(path, headers)

            edge_cases = [
                ("omit_host", (tok,), True, body, jhdrs),
                ("dup_host", (h_ip, h_ip, tok), False, body, jhdrs),
                ("wrong_port_host", (("Host", f"127.0.0.1:{wrong_port}"), tok), False, body, jhdrs),
                ("portless_host", (("Host", "127.0.0.1"), tok), False, body, jhdrs),
                ("null_origin", (h_ip, tok, ("Origin", "null")), False, body, jhdrs),
                ("empty_origin", (h_ip, tok, ("Origin", "")), False, body, jhdrs),
                ("https_origin", (h_ip, tok, ("Origin", "https://" + ip_host)), False, body, jhdrs),
                ("slash_origin", (h_ip, tok, ("Origin", f"http://{ip_host}/")), False, body, jhdrs),
                ("wrong_port_origin", (h_ip, tok, ("Origin", f"http://127.0.0.1:{wrong_port}")), False, body, jhdrs),
                ("dup_origin", (h_ip, tok, ("Origin", "http://" + ip_host), ("Origin", "http://" + ip_host)), False, body, jhdrs),
                ("mixed_case_dup_token", (h_ip, tok, ("x-aistudio-token", token)), False, body, jhdrs),
                ("valid_and_wrong_token", (h_ip, tok, (hdr, "wrong")), False, body, jhdrs),
                ("empty_token", (h_ip, (hdr, "")), False, body, jhdrs),
                ("truncated_token", (h_ip, (hdr, token[:-1])), False, body, jhdrs),
                ("case_flipped_token", (h_ip, (hdr, flipped)), False, body, jhdrs),
                ("bad_framing_no_token", (h_ip, ("Content-Length", "999999")), False, b"", ()),
            ]
            with patch.dict(webui.POST_ROUTES, {r: recorder(r) for r in self.ROUTES}):
                for route in self.ROUTES:
                    for name, hdrs, omit, bdata, fhdrs in edge_cases:
                        with self.subTest(route=route, case=name):
                            assert_forbidden(route, hdrs, omit_host=omit, raw_body=bdata, framing=fhdrs)
                self.assertEqual(calls, [])
                self.assertTrue(all(m.call_count == 0 for m in domain_mocks))
                self.assertEqual(snapshot(), before)

                for route in self.ROUTES:
                    payload = {"project": project_id, "route": route}
                    raw_body = json.dumps(payload).encode("utf-8")
                    for case, path, hdrs in (
                        ("localhost_origin", route, (("Host", local_host), tok, ("Origin", "http://" + local_host))),
                        ("no_origin", route, (h_ip, tok)),
                        ("query_string", route + "?probe=1", (h_ip, tok, ("Origin", "http://" + ip_host))),
                    ):
                        with self.subTest(route=route, case=case):
                            calls.clear()
                            st, raw = request(server, path, "POST", (*hdrs, *json_headers(raw_body)), body=raw_body)
                            self.assertEqual((st, json.loads(raw)), (200, {"ok": True, "error": f"route:{route}"}))
                            self.assertEqual(calls, [(route, payload)])
                            self.assertNotIn(token, raw)
                            assert_leak_free(self, "error", st, raw)

            st, raw = request(server, "/api/chat", "POST", (("Host", local_host), tok, ("Origin", "http://" + local_host), *jhdrs), body=body)
            self.assertEqual((st, json.loads(raw)), (400, {"ok": False, "error": "Ogiltig begäran."}))
            self.assertNotIn(token, raw)
            assert_leak_free(self, "error", st, raw)

    def test_cross_session_token_isolation_and_post_leak_redaction(self):
        with ExitStack() as stack:
            _, root, _ = self._setup_project(stack)
            server_a = stack.enter_context(running_server(project=root))
            server_b = stack.enter_context(running_server(project=root))
            tok_a, tok_b = server_a.session_token, server_b.session_token
            self.assertNotEqual(tok_a, tok_b)
            host_a, calls = f"127.0.0.1:{server_a.server_port}", []

            def leaky(route):
                def handle(server, body):
                    calls.append((route, body))
                    if body.get("fail") == "domain":
                        raise Fail(f"{tok_a} {OBS_CANARY} {SECRETS[0]}")
                    if body.get("fail") == "crash":
                        raise RuntimeError(f"{tok_a} {OBS_CANARY} {SECRETS[0]}")
                    return 200, "error", {"ok": True, "error": f"route:{route} {tok_a} {OBS_CANARY} {SECRETS[0]}", "extra_secret": tok_a}
                return handle

            with patch.dict(webui.POST_ROUTES, {r: leaky(r) for r in self.ROUTES}):
                for route in self.ROUTES:
                    st, raw = request(server_a, route, "POST", (("Host", host_a), ("X-AIStudio-Token", tok_b), *json_headers(b"{}")), body=b"{}")
                    self.assertEqual((st, json.loads(raw)), (403, {"ok": False, "error": "forbidden"}))
                    self.assertNotIn(tok_a, raw)
                    self.assertNotIn(tok_b, raw)
                    assert_leak_free(self, "error", st, raw)
                self.assertEqual(calls, [])

                for route in self.ROUTES:
                    calls.clear()
                    st, raw = request(server_a, route, "POST", (("Host", host_a), ("X-AIStudio-Token", tok_a), *json_headers(b"{}")), body=b"{}")
                    self.assertEqual(st, 200)
                    self.assertEqual(calls, [(route, {})])
                    self.assertNotIn(tok_a, raw)
                    self.assertNotIn("extra_secret", raw)
                    self.assertEqual(json.loads(raw), {"ok": True, "error": f"route:{route} [REDACTED] [REDACTED] [REDACTED]"})
                    assert_leak_free(self, "error", st, raw)

                for mode, expected in (("domain", 400), ("crash", 500)):
                    ebody = json.dumps({"fail": mode}).encode("utf-8")
                    st, raw = request(server_a, "/api/goal", "POST", (("Host", host_a), ("X-AIStudio-Token", tok_a), *json_headers(ebody)), body=ebody)
                    self.assertEqual((st, json.loads(raw)), (expected, {"ok": False, "error": "Det gick inte att utföra åtgärden."}))
                    self.assertNotIn(tok_a, raw)
                    assert_leak_free(self, "error", st, raw)


class WebUIGoalAndSparkTests(unittest.TestCase):
    def setUp(self):
        self.folder = Path(self.enterContext(tempfile.TemporaryDirectory())).resolve()
        self.home = self.folder / "home"
        self.root = self.folder / "project"
        self.project_id = "synthetic-goal-project"
        self.enterContext(patch.dict("os.environ", {
            "AISTUDIO_HOME": str(self.home),
            "GIT_AUTHOR_NAME": "Synthetic Test",
            "GIT_AUTHOR_EMAIL": "test@example.invalid",
            "GIT_COMMITTER_NAME": "Synthetic Test",
            "GIT_COMMITTER_EMAIL": "test@example.invalid",
        }))
        self.enterContext(patch.object(webui.Path, "cwd", return_value=self.folder))
        self.root.mkdir()
        gitx.git(["init", "-b", "main"], self.root)
        write_json(self.root / ".ai" / "project.json", {"id": self.project_id, "name": "Demoprojekt"})
        self.server = self.enterContext(running_server(project=self.root))

    def call_api(self, endpoint, payload, expected=200):
        body = json.dumps(payload).encode("utf-8")
        status, raw = post(self.server, endpoint, headers=json_headers(body), body=body, raw=True)
        self.assertEqual(status, expected, raw)
        assert_leak_free(self, endpoint, status, raw)
        self.assertNotIn(self.server.session_token, raw)
        return json.loads(raw)

    def test_chat_validates_input_and_dispatches_read_only(self):
        endpoint = "/api/chat"
        turns = [{"role": "user", "text": "Fråga"}, {"role": "assistant", "text": "Svar"}] * 10
        payload = {"message": "x" * 8000, "history": turns, "agent": "auto", "goal_mode": False}
        result = {
            "ok": True, "agent": "codex", "reply": "Ett svar",
            "structured": {"title": "Titel", "goal_text": "Måltext", "why": "Motivering"},
        }
        with patch.object(webui.advisor, "chat_turn", return_value=result) as turn:
            for fields in (
                {"agent": "gpt"}, {"agent": []}, {"message": ""}, {"message": " \t"},
                {"message": 1}, {"message": "x" * 8001}, {"history": {}},
                {"history": turns + turns[:1]}, {"history": [None]},
                {"history": [{"role": "system", "text": "Text"}]},
                {"history": [{"role": "user", "text": False}]}, {"goal_mode": "true"},
            ):
                with self.subTest(field=next(iter(fields))):
                    self.call_api(endpoint, {**payload, **fields}, 400)
            for field in payload:
                self.call_api(endpoint, {key: value for key, value in payload.items() if key != field}, 400)
            self.call_api(endpoint, {**payload, "project": "unknown"}, 404)
            turn.assert_not_called()

            self.assertEqual(self.call_api(endpoint, {**payload, "ignored": True}), {
                "ok": True, "agent": "codex", "reply": "Ett svar", "dirty_files": 0,
            })
            turn.assert_called_once_with(payload["message"], None, turns, None, False, read_only=True)
            for agent in ("claude", "codex", "gemini"):
                with self.subTest(agent=agent):
                    turn.reset_mock()
                    data = self.call_api(endpoint, {
                        **payload, "project": self.project_id, "agent": agent, "goal_mode": True,
                    })
                    turn.assert_called_once_with(
                        payload["message"], self.root, turns, agent, True, read_only=True,
                    )
                    self.assertEqual(data["proposal"], {"title": "Titel", "text": "Måltext", "why": "Motivering"})

            for structured in (None, [], {}, {"title": "", "goal_text": "Mål"},
                               {"title": "Titel", "goal_text": 123}):
                turn.return_value = {**result, "structured": structured}
                self.assertNotIn("proposal", self.call_api(endpoint, {**payload, "goal_mode": True}))
        self.assertFalse((self.home / "ledger.db").exists())

    def prepare_chat_project(self):
        gitx.git(["add", ".ai/project.json"], self.root)
        gitx.git(["commit", "-m", "Initialize synthetic project"], self.root)
        write_json(self.home / "config.json", {
            "mandate": {"codex": True}, "security_exceptions": {"codex": "Synthetic clearance"},
        })

    def test_real_chat_proposes_goal_without_writes_even_on_quota_failure(self):
        self.prepare_chat_project()
        gitx.add_detached(self.root, self.folder / "existing-worktree", gitx.rev(self.root, "HEAD"))
        with closing(open_store(self.project_id)) as store:
            self.assertEqual(store.goals(), [])
        seed_observation(self.home, self.project_id)
        ledger = self.home / "ledger.db"

        def tree_hash(root):
            digest = hashlib.sha256()
            for path in sorted(root.rglob("*")):
                entry = repr((path.relative_to(root).as_posix(), path.lstat().st_mode)).encode()
                if path.is_symlink():
                    entry += b"\0" + str(path.readlink()).encode()
                elif path.is_file():
                    entry += b"\0" + hashlib.sha256(path.read_bytes()).digest()
                digest.update(len(entry).to_bytes(8, "big"))
                digest.update(entry)
            return digest.hexdigest()

        def snapshot():
            return (
                tree_hash(self.root), gitx.git(["worktree", "list", "--porcelain"], self.root),
                tree_hash(self.root / ".git" / "worktrees"),
                ledger.read_bytes(), ledger.stat().st_mtime_ns,
            )

        structured = {"title": "Dokumentation", "goal_text": "Beskriv demoprojektet.", "why": "Hjälp läsaren."}
        adapter = Mock()
        adapter.installed.return_value = True
        adapter.invoke.side_effect = [
            adapters.AgentResult("codex", "chat_goal", True, text="Ett förslag", structured=structured),
            adapters.AgentResult("codex", "chat_goal", False, kind="quota", detail="Kvoten är förbrukad"),
        ]
        payload = {
            "project": self.project_id, "message": "Föreslå ett mål", "history": [],
            "agent": "codex", "goal_mode": True,
        }
        before = snapshot()
        with (patch.object(adapters, "make", return_value=adapter),
              patch.object(webui.project, "add_goal", wraps=webui.project.add_goal) as add_goal):
            proposal = self.call_api("/api/chat", payload)["proposal"]
            self.assertEqual(proposal, {
                "title": structured["title"], "text": structured["goal_text"], "why": structured["why"],
            })
            self.assertEqual(snapshot(), before)
            self.assertEqual(self.call_api("/api/chat", payload), {
                "ok": False, "agent": "codex", "reply": "", "error": "codex quota: Kvoten är förbrukad", "dirty_files": 0,
            })
            self.assertEqual(snapshot(), before)
            self.assertEqual(adapter.invoke.call_count, 2)
            add_goal.assert_not_called()
            with closing(sqlite3.connect(ledger.as_uri() + "?mode=ro", uri=True)) as connection:
                self.assertEqual(connection.execute("SELECT COUNT(*) FROM quota").fetchone(), (0,))
                self.assertEqual(connection.execute("SELECT COUNT(*) FROM usage").fetchone(), (0,))
            with closing(open_store(self.project_id)) as store:
                self.assertEqual(store.goals(), [])

            result = self.call_api("/api/goal", {
                "project": self.project_id, "text": proposal["text"], "confirmed": True,
            })
            add_goal.assert_called_once_with(self.root, structured["goal_text"])
            with closing(open_store(self.project_id)) as store:
                self.assertEqual([goal["id"] for goal in store.goals()], [result["goal_id"]])

    def test_chat_scrubs_adapter_and_turn_replies_proposals_and_errors(self):
        self.prepare_chat_project()
        seed_observation(self.home, self.project_id)
        private = " ".join([*SECRETS, OBS_CANARY, self.server.session_token])
        structured = {"title": private, "goal_text": private, "why": private, private: private}
        result = {"ok": True, "agent": "codex", "reply": private, "structured": structured, private: private}
        payload = {
            "project": self.project_id, "message": "Föreslå ett mål", "history": [],
            "agent": "codex", "goal_mode": True,
        }
        adapter = Mock()
        adapter.installed.return_value = True
        adapter.invoke.side_effect = [
            adapters.AgentResult("codex", "chat_goal", True, text=private, structured=structured),
            adapters.AgentResult("codex", "chat_goal", False, kind="quota", detail=private),
            Fail(private), RuntimeError(private),
        ]
        cases = (
            patch.object(adapters, "make", return_value=adapter),
            patch.object(webui.advisor, "chat_turn", side_effect=[
                result, {**result, "ok": False, "error": private, "structured": None},
                Fail(private), RuntimeError(private),
            ]),
        )
        for stub in cases:
            with stub:
                data = self.call_api("/api/chat", payload)
                self.assertEqual(set(data), {"ok", "agent", "reply", "proposal", "dirty_files"})
                redacted = " ".join(["[REDACTED]"] * (len(SECRETS) + 2))
                self.assertEqual(data["reply"], redacted)
                self.assertEqual(data["proposal"], dict.fromkeys(("title", "text", "why"), redacted))
                failure = self.call_api("/api/chat", payload)
                self.assertFalse(failure["ok"])
                self.assertIn("[REDACTED]", failure["error"])
                self.assertEqual(self.call_api("/api/chat", payload, 400), {
                    "ok": False, "error": "Rådgivaren kunde inte svara.",
                })
                self.assertEqual(self.call_api("/api/chat", payload, 500), {
                    "ok": False, "error": "Det gick inte att utföra åtgärden.",
                })

    def test_goal_requires_exact_confirmation_and_valid_text(self):
        endpoint = "/api/goal"
        payload = {"project": self.project_id, "text": "x" * 4000}
        with patch.object(webui.project, "add_goal", return_value="G-001") as add_goal:
            for confirmation in ({}, *({"confirmed": value} for value in (False, "true", 1, None))):
                with self.subTest(confirmation=confirmation):
                    self.assertEqual(self.call_api(endpoint, {**payload, **confirmation}, 400), {
                        "ok": False, "error": "Målet måste bekräftas.",
                    })
            for value in (None, 42, "", " \t\n", "x" * 4001):
                with self.subTest(text=value):
                    self.call_api(endpoint, {**payload, "confirmed": True, "text": value}, 400)
            add_goal.assert_not_called()
            self.assertEqual(self.call_api(endpoint, {**payload, "confirmed": True}), {
                "ok": True, "goal_id": "G-001",
            })
            add_goal.assert_called_once_with(self.root, payload["text"])

    def test_real_goal_appears_in_overview(self):
        title = "Bygg en enkel räknare"
        goal = self.call_api("/api/goal", {
            "project": self.project_id, "text": f"  {title}  ", "confirmed": True,
        })
        self.assertTrue(goal["ok"])
        guide = {
            "items": [],
            "env": {"sandbox_backend": "none", "sandbox_detail": "", "cleared_agents": []},
        }
        with patch.object(webui.advisor, "guide_project", return_value=guide):
            status, raw = request(self.server, f"/api/overview?project={self.project_id}")
        self.assertEqual(status, 200)
        assert_leak_free(self, "/api/overview", status, raw)
        self.assertIn({"id": goal["goal_id"], "title": title, "status": "queued"}, json.loads(raw)["goals"])

    def test_spark_validates_fields_before_calling_domain(self):
        endpoint = "/api/spark"
        root = self.folder / "new"
        payload = {"path": str(root), "prompt": "Bygg ett demoprojekt"}
        invalid = (
            {"path": "relative"}, {"path": 42}, {"path": ""}, {"prompt": None}, {"prompt": True},
            {"stack": "ruby"}, {"stack": []}, {"stack": None}, {"ui": 1}, {"ui": "true"},
            {"name": 42}, {"name": None}, {"name": "x" * 81},
        )
        with patch.object(webui.project, "spark") as spark:
            for fields in invalid:
                with self.subTest(fields=fields):
                    self.call_api(endpoint, {**payload, **fields}, 400)
            for field in payload:
                self.call_api(endpoint, {key: value for key, value in payload.items() if key != field}, 400)
            spark.assert_not_called()
            self.assertEqual(self.server.extra_roots, [])

            write_json(root / ".ai" / "project.json", {"id": "spark-demo", "name": "Skapat projekt"})
            spark.return_value = {"root": str(root), "id": "unused-id"}
            self.assertEqual(self.call_api(endpoint, payload), {
                "ok": True, "id": "spark-demo", "name": "Skapat projekt", "path": str(root),
            })
            spark.assert_called_once_with(root, payload["prompt"], stack="auto", ui=False,
                                          name="", build_ui_image=False)

    def test_real_spark_skips_missing_image_build_and_lists_project(self):
        root = self.folder / "web"
        prompt = "Bygg en syntetisk webbsida"
        real_run = webui.project.run

        def run(argv, *args, **kwargs):
            if "build" in argv:
                raise AssertionError(f"Unexpected image build: {argv}")
            if argv == ["podman", "info"]:
                return SimpleNamespace(code=0)
            if argv[:3] == ["podman", "image", "inspect"]:
                return SimpleNamespace(code=1)
            return real_run(argv, *args, **kwargs)

        def which(executable):
            return "/synthetic/bin/podman" if executable == "podman" else real_which(executable)

        real_which = webui.project.shutil.which
        with patch.object(webui.project, "spark", wraps=webui.project.spark) as spark, \
                patch.object(webui.project.shutil, "which", side_effect=which), \
                patch.object(webui.project, "run", side_effect=run) as commands:
            data = self.call_api("/api/spark", {
                "path": str(root), "prompt": prompt, "stack": "web", "ui": True, "name": "Demowebb",
            })
            spark.assert_called_once_with(root, prompt, stack="web", ui=True, name="Demowebb",
                                          build_ui_image=False)
            argvs = [call.args[0] for call in commands.call_args_list]
            self.assertIn(["podman", "info"], argvs)
            self.assertTrue(any(argv[:3] == ["podman", "image", "inspect"] for argv in argvs))
            self.assertEqual(sum("build" in argv for argv in argvs), 0)

        config_path = root / ".ai" / "project.json"
        self.assertTrue(config_path.is_file())
        cfg = json.loads(config_path.read_text(encoding="utf-8"))
        self.assertEqual(data, {"ok": True, "id": cfg["id"], "name": cfg["name"], "path": str(root)})
        self.assertEqual(self.server.extra_roots, [root])
        self.assertEqual(webui.service.registered(), [])
        status, raw = request(self.server, "/api/projects")
        self.assertEqual(status, 200)
        self.assertIn({"id": cfg["id"], "name": cfg["name"]}, json.loads(raw)["projects"])

    def test_real_spark_rejects_empty_prompt_and_nonempty_folder(self):
        for root, prompt in ((self.folder / "new", " \t"), (self.root, "Syntetiskt projekt")):
            with self.subTest(root=root):
                self.assertEqual(self.call_api("/api/spark", {
                    "path": str(root), "prompt": prompt,
                }, 400), {"ok": False, "error": "Projektet kunde inte skapas."})
        self.assertFalse((self.folder / "new").exists())
        self.assertEqual(self.server.extra_roots, [])

    def test_goal_and_spark_responses_redact_private_values(self):
        seed_observation(self.home, self.project_id)
        private = " ".join([*SECRETS, OBS_CANARY, self.server.session_token])
        redacted = " ".join(["[REDACTED]"] * 7)
        created = self.folder / private
        write_json(created / ".ai" / "project.json", {
            "id": private, "name": private, "extra": private, private: private,
        })
        goal = {"project": self.project_id, "text": private, "confirmed": True}
        spark_body = {"path": str(self.folder / "new"), "prompt": private}
        with patch.object(webui.project, "add_goal", return_value=private) as add_goal, \
                patch.object(webui.project, "spark", return_value={
                    "root": str(created), "id": private, "report": [private], private: private,
                }) as spark:
            self.assertEqual(self.call_api("/api/goal", goal), {"ok": True, "goal_id": redacted})
            self.assertEqual(self.call_api("/api/spark", spark_body), {
                "ok": True, "id": redacted, "name": redacted, "path": str(self.folder / redacted),
            })
            for endpoint, payload, mock, failure in (
                ("/api/goal", goal, add_goal, "Målet kunde inte sparas."),
                ("/api/spark", spark_body, spark, "Projektet kunde inte skapas."),
            ):
                for error, status, message in (
                    (Fail, 400, failure),
                    (RuntimeError, 500, "Det gick inte att utföra åtgärden."),
                ):
                    with self.subTest(endpoint=endpoint, status=status):
                        mock.side_effect = error(private)
                        self.assertEqual(self.call_api(endpoint, payload, status), {"ok": False, "error": message})


class WebUIGoalAndSparkIndependentTests(unittest.TestCase):
    def setUp(self):
        self.folder = Path(self.enterContext(tempfile.TemporaryDirectory())).resolve()
        self.home = self.folder / "home"
        self.enterContext(patch.dict("os.environ", {
            "AISTUDIO_HOME": str(self.home),
            "GIT_AUTHOR_NAME": "Synthetic Tester", "GIT_AUTHOR_EMAIL": "tester@example.invalid",
            "GIT_COMMITTER_NAME": "Synthetic Tester", "GIT_COMMITTER_EMAIL": "tester@example.invalid",
        }))
        self.enterContext(patch.object(webui.Path, "cwd", return_value=self.folder))
        self.proj_a, self.root_a = "synthetic-gs-a", self._make_project(self.folder / "a", "synthetic-gs-a", "Alfa")
        self.proj_b, self.root_b = "synthetic-gs-b", self._make_project(self.folder / "b", "synthetic-gs-b", "Beta")
        self.server = self.enterContext(running_server(project=self.root_a))
        self.server.extra_roots.append(self.root_b)

    def _make_project(self, root, project_id, name):
        root.mkdir()
        gitx.git(["init", "-b", "main"], root)
        write_json(root / ".ai" / "project.json", {"id": project_id, "name": name, "verify": []})
        gitx.git(["add", ".ai/project.json"], root)
        gitx.git(["commit", "-m", f"Init {project_id}"], root)
        return root

    def _post(self, endpoint, payload, expected=200):
        body = json.dumps(payload).encode("utf-8")
        status, raw = post(self.server, endpoint, headers=json_headers(body), body=body, raw=True)
        self.assertEqual(status, expected, raw)
        assert_leak_free(self, endpoint, status, raw)
        self.assertNotIn(self.server.session_token, raw)
        return json.loads(raw)

    def test_schema_auth_and_goal_confirmation_validation(self):
        self.assertEqual(webui.PUBLIC_FIELDS["/api/goal"], {"ok": bool, "goal_id": str})
        self.assertEqual(webui.PUBLIC_FIELDS["/api/spark"], {"ok": bool, "id": str, "name": str, "path": str})
        tok = self.server.session_token
        with patch.object(webui.project, "add_goal", return_value="G-009") as add_goal, \
                patch.object(webui.project, "spark") as spark:
            for endpoint, payload in (
                ("/api/goal", {"project": self.proj_a, "text": "Syntetiskt mål", "confirmed": True}),
                ("/api/spark", {"path": str(self.folder / "auth"), "prompt": "Syntetiskt projekt"}),
            ):
                raw_body = json.dumps(payload).encode("utf-8")
                for hdrs in ((), (("X-AIStudio-Token", "wrong"),),
                             (("X-AIStudio-Token", tok), ("Origin", "http://evil.example")),
                             (("Host", "evil.example"), ("X-AIStudio-Token", tok))):
                    st, raw = request(self.server, endpoint, "POST", (*hdrs, *json_headers(raw_body)), body=raw_body)
                    self.assertEqual((st, json.loads(raw)), (403, {"ok": False, "error": "forbidden"}))
                    assert_leak_free(self, endpoint, st, raw)
                    self.assertNotIn(tok, raw)
            spark.assert_not_called()
            self.assertEqual(self.server.extra_roots, [self.root_b])

            base = {"project": self.proj_a, "text": "Ett syntetiskt mål"}
            for conf in ({}, *({"confirmed": val} for val in (False, "true", "True", 1, 0, None, [], {}))):
                self.assertEqual(self._post("/api/goal", {**base, **conf}, 400),
                                 {"ok": False, "error": "Målet måste bekräftas."})
            self.assertEqual(self._post("/api/goal", {"project": "missing", "text": "", "confirmed": False}, 400),
                             {"ok": False, "error": "Målet måste bekräftas."})
            for bad_text in (None, "", "   ", "\t\n\r", 123, True, ["m"], "x" * 4001, " " + "x" * 4000):
                self.assertEqual(self._post("/api/goal", {"project": self.proj_a, "text": bad_text, "confirmed": True}, 400),
                                 {"ok": False, "error": "Ogiltig begäran."})
            self.assertEqual(self._post("/api/goal", {"project": self.proj_a, "confirmed": True}, 400),
                             {"ok": False, "error": "Ogiltig begäran."})
            for bad_proj in ({}, {"project": ""}, {"project": "unknown"}, {"project": 123}):
                self.assertEqual(self._post("/api/goal", {**bad_proj, "text": "Giltigt mål", "confirmed": True}, 404),
                                 {"ok": False, "error": "Projektet finns inte."})
            add_goal.assert_not_called()

            padded_max = "  " + "x" * 3996 + "  "
            self.assertEqual(len(padded_max), 4000)
            for proj_id, root, text in ((self.proj_a, self.root_a, "a"), (self.proj_b, self.root_b, padded_max)):
                self.assertEqual(self._post("/api/goal", {"project": proj_id, "text": text, "confirmed": True}),
                                 {"ok": True, "goal_id": "G-009"})
                add_goal.assert_called_once_with(root, text)
                add_goal.reset_mock()

    def test_real_goal_store_isolation_and_overview(self):
        for bad in (False, "true", 1):
            self.assertEqual(self._post("/api/goal", {"project": self.proj_a, "text": "Ska ej sparas", "confirmed": bad}, 400),
                             {"ok": False, "error": "Målet måste bekräftas."})
        with closing(open_store(self.proj_a)) as store:
            self.assertEqual(store.goals(), [])

        res_a = self._post("/api/goal", {"project": self.proj_a, "text": "  Testmål Alfa  ", "confirmed": True})
        res_b = self._post("/api/goal", {"project": self.proj_b, "text": "Testmål Beta", "confirmed": True})
        self.assertEqual((res_a["ok"], res_b["ok"]), (True, True))

        db_a = state_dir(self.proj_a) / "state.db"
        before_a = db_a.read_bytes()
        self._post("/api/goal", {"project": self.proj_a, "text": "Obekräftat", "confirmed": "true"}, 400)
        self.assertEqual(db_a.read_bytes(), before_a)

        guide = {"items": [], "env": {"sandbox_backend": "none", "sandbox_detail": "", "cleared_agents": []}}
        with patch.object(webui.advisor, "guide_project", return_value=guide):
            st_a, raw_a = request(self.server, f"/api/overview?project={self.proj_a}")
            st_b, raw_b = request(self.server, f"/api/overview?project={self.proj_b}")
        self.assertEqual((st_a, st_b), (200, 200))
        assert_leak_free(self, "/api/overview", st_a, raw_a)
        assert_leak_free(self, "/api/overview", st_b, raw_b)
        self.assertEqual(json.loads(raw_a)["goals"], [{"id": res_a["goal_id"], "title": "Testmål Alfa", "status": "queued"}])
        self.assertEqual(json.loads(raw_b)["goals"], [{"id": res_b["goal_id"], "title": "Testmål Beta", "status": "queued"}])

    def test_spark_validation_defaults_and_config_readback(self):
        cfg_root = self.folder / "cfgproj"
        base = {"path": str(cfg_root), "prompt": "Bygg syntetisk tjänst"}
        invalid = [
            {"path": ""}, {"path": "relative/dir"}, {"path": "./local"}, {"path": "../up"},
            {"path": "~/tilde"}, {"path": str(cfg_root) + "\0bad"}, {"path": None}, {"path": 42}, {"path": True},
            {"prompt": None}, {"prompt": 42}, {"prompt": False}, {"prompt": []},
            {"stack": "ruby"}, {"stack": "WEB"}, {"stack": ""}, {"stack": None}, {"stack": 1}, {"stack": True}, {"stack": []},
            {"ui": 1}, {"ui": 0}, {"ui": "true"}, {"ui": "false"}, {"ui": None}, {"ui": []},
            {"name": None}, {"name": 42}, {"name": True}, {"name": []}, {"name": "n" * 81},
        ]
        with patch.object(webui.project, "spark") as spark:
            for fields in invalid:
                self.assertEqual(self._post("/api/spark", {**base, **fields}, 400), {"ok": False, "error": "Ogiltig begäran."})
            for missing in ("path", "prompt"):
                self.assertEqual(self._post("/api/spark", {k: v for k, v in base.items() if k != missing}, 400),
                                 {"ok": False, "error": "Ogiltig begäran."})
            spark.assert_not_called()
            self.assertEqual(self.server.extra_roots, [self.root_b])

            write_json(cfg_root / ".ai" / "project.json", {"id": "cfg-id-1", "name": "Konfigurerat namn"})
            spark.return_value = {"root": str(cfg_root), "id": "ignored-id"}
            self.assertEqual(self._post("/api/spark", base),
                             {"ok": True, "id": "cfg-id-1", "name": "Konfigurerat namn", "path": str(cfg_root)})
            spark.assert_called_once_with(cfg_root, base["prompt"], stack="auto", ui=False, name="", build_ui_image=False)
            self.assertEqual(self.server.extra_roots, [self.root_b, cfg_root])

            max_name = "Syntetiskt namn " * 5
            self.assertEqual(len(max_name), 80)
            for stack_val, ui_val, name_val in (("auto", False, ""), ("web", True, max_name), ("python", False, "PyDemo")):
                spark.reset_mock()
                self._post("/api/spark", {**base, "stack": stack_val, "ui": ui_val, "name": name_val})
                spark.assert_called_once_with(cfg_root, base["prompt"], stack=stack_val, ui=ui_val,
                                              name=name_val, build_ui_image=False)

    def test_real_spark_web_ui_missing_image_never_builds_and_lists_without_autostart(self):
        web_root, prompt = self.folder / "sparkweb", "Bygg en enkel dashboard"
        real_run, real_which = webui.project.run, webui.project.shutil.which

        def wrapped_run(argv, *args, **kwargs):
            if "build" in argv:
                raise AssertionError(f"Image builder must not be invoked: {argv}")
            if argv == ["podman", "info"]:
                return SimpleNamespace(code=0, stdout="", stderr="", timed_out=False, secs=0.0)
            if argv[:3] == ["podman", "image", "inspect"]:
                return SimpleNamespace(code=1, stdout="", stderr="missing", timed_out=False, secs=0.0)
            return real_run(argv, *args, **kwargs)

        fake_which = lambda exe: "/synthetic/bin/podman" if exe == "podman" else real_which(exe)
        with patch.object(webui.project, "spark", wraps=webui.project.spark) as spark, \
                patch.object(webui.project.shutil, "which", side_effect=fake_which), \
                patch.object(webui.project, "run", side_effect=wrapped_run) as run_mock:
            data = self._post("/api/spark", {
                "path": str(web_root), "prompt": prompt, "stack": "web", "ui": True, "name": "Demo Webb",
            })
            spark.assert_called_once_with(web_root, prompt, stack="web", ui=True, name="Demo Webb", build_ui_image=False)
            argvs = [call.args[0] for call in run_mock.call_args_list]
            self.assertIn(["podman", "info"], argvs)
            self.assertIn(["podman", "image", "inspect", webui.project.sandbox.UI_CONTAINER_IMAGE], argvs)
            self.assertEqual(sum("build" in argv for argv in argvs), 0)

        cfg_path = web_root / ".ai" / "project.json"
        self.assertTrue(cfg_path.is_file())
        cfg = json.loads(cfg_path.read_text(encoding="utf-8"))
        self.assertEqual(data, {"ok": True, "id": cfg["id"], "name": cfg["name"], "path": str(web_root)})
        self.assertEqual((cfg["name"], cfg["check_image"]), ("Demo Webb", webui.project.sandbox.UI_CONTAINER_IMAGE))
        self.assertIn("ui", cfg["product_check"])
        self.assertEqual(self.server.extra_roots, [self.root_b, web_root])
        self.assertEqual(webui.service.registered(), [])
        self.assertFalse((self.home / "autostart.json").exists())

        status, raw = request(self.server, "/api/projects")
        self.assertEqual(status, 200)
        assert_leak_free(self, "/api/projects", status, raw)
        projects = json.loads(raw)["projects"]
        self.assertEqual([row["id"] for row in projects], [self.proj_a, self.proj_b, cfg["id"]])
        self.assertIn({"id": cfg["id"], "name": "Demo Webb"}, projects)

        guide = {"items": [], "env": {"sandbox_backend": "none", "sandbox_detail": "", "cleared_agents": []}}
        with patch.object(webui.advisor, "guide_project", return_value=guide):
            st, raw = request(self.server, f"/api/overview?project={cfg['id']}")
        self.assertEqual(st, 200)
        assert_leak_free(self, "/api/overview", st, raw)
        self.assertEqual(json.loads(raw)["goals"], [{"id": "G-001", "title": prompt, "status": "queued"}])
        self.assertEqual(self._post("/api/goal", {"project": cfg["id"], "text": "Uppföljningsmål", "confirmed": True}),
                         {"ok": True, "goal_id": "G-002"})

        py_root = self.folder / "sparkpy"
        py_data = self._post("/api/spark", {"path": str(py_root), "prompt": "Syntetisk pythonapp", "stack": "python"})
        self.assertTrue((py_root / ".ai" / "project.json").is_file() and (py_root / "app" / "core.py").is_file())
        py_cfg = json.loads((py_root / ".ai" / "project.json").read_text(encoding="utf-8"))
        self.assertEqual(py_data, {"ok": True, "id": py_cfg["id"], "name": py_cfg["name"], "path": str(py_root)})
        self.assertEqual(webui.service.registered(), [])

    def test_real_spark_failures_return_fixed_error_and_preserve_state(self):
        nonempty = self.folder / "nonempty"
        nonempty.mkdir()
        marker = nonempty / "keep.txt"
        marker.write_text("behåll", encoding="utf-8")
        never = self.folder / "never"
        for target, prompt in ((nonempty, "Nytt projekt"), (never, ""), (never, " \t\n ")):
            self.assertEqual(self._post("/api/spark", {"path": str(target), "prompt": prompt}, 400),
                             {"ok": False, "error": "Projektet kunde inte skapas."})
        self.assertEqual(marker.read_text(encoding="utf-8"), "behåll")
        self.assertFalse(never.exists())
        self.assertEqual(self.server.extra_roots, [self.root_b])

    def test_goal_and_spark_leak_redaction_and_fail_closed_ledger(self):
        seed_observation(self.home, self.proj_a)
        tok = self.server.session_token
        private = " ".join([*SECRETS, OBS_CANARY, tok])
        redacted = " ".join(["[REDACTED]"] * 7)
        created = self.folder / private
        write_json(created / ".ai" / "project.json", {"id": private, "name": private, "extra": private, private: private})
        goal_req = {"project": self.proj_a, "text": private, "confirmed": True, "extra": private}
        spark_req = {"path": str(self.folder / "leaknew"), "prompt": private, "extra": private}

        with patch.object(webui.project, "add_goal", return_value=private) as add_goal, \
                patch.object(webui.project, "spark", return_value={
                    "root": str(created), "id": private, "name": private,
                    "report": [private], "extra": private, private: private,
                }) as spark:
            self.assertEqual(self._post("/api/goal", goal_req), {"ok": True, "goal_id": redacted})
            add_goal.return_value = {"goal_id": private, "extra": private, private: private}
            dict_res = self._post("/api/goal", goal_req)
            self.assertEqual(set(dict_res), {"ok", "goal_id"})
            self.assertNotIn("extra", json.dumps(dict_res))

            spark_res = self._post("/api/spark", spark_req)
            self.assertEqual(set(spark_res), {"ok", "id", "name", "path"})
            self.assertEqual((spark_res["ok"], spark_res["id"], spark_res["name"]), (True, redacted, redacted))
            self.assertIn("[REDACTED]", spark_res["path"])

            self._post("/api/goal", {"project": self.proj_a, "text": private, "confirmed": False}, 400)
            self._post("/api/goal", {"project": self.proj_a, "text": private * 30, "confirmed": True}, 400)
            self._post("/api/goal", {"project": private, "text": "Giltigt", "confirmed": True}, 404)
            self._post("/api/spark", {"path": private, "prompt": private, "stack": private, "name": private}, 400)

            roots_before = list(self.server.extra_roots)
            for endpoint, payload, mock, fail_msg in (
                ("/api/goal", goal_req, add_goal, "Målet kunde inte sparas."),
                ("/api/spark", spark_req, spark, "Projektet kunde inte skapas."),
            ):
                for err, expected, msg in ((Fail(private), 400, fail_msg),
                                           (RuntimeError(private), 500, "Det gick inte att utföra åtgärden.")):
                    mock.side_effect = err
                    self.assertEqual(self._post(endpoint, payload, expected), {"ok": False, "error": msg})
                mock.side_effect = None
            self.assertEqual(self.server.extra_roots, roots_before)

            (self.home / "ledger.db").write_bytes(b"synthetic corrupt ledger")
            add_goal.return_value = OBS_CANARY
            for endpoint, payload in (("/api/goal", goal_req), ("/api/spark", spark_req)):
                self.assertEqual(self._post(endpoint, payload, 503),
                                 {"ok": False, "error": "Svaret kunde inte skyddas."})


class WebUIInboxTests(unittest.TestCase):
    def setUp(self):
        folder = Path(self.enterContext(tempfile.TemporaryDirectory()))
        self.home = folder / "home"
        self.root = folder / "project"
        self.root.mkdir()
        self.project_id = "synthetic-inbox"
        self.enterContext(patch.dict("os.environ", {"AISTUDIO_HOME": str(self.home)}))
        gitx.git(["init", "-b", "main"], self.root)
        write_json(self.root / ".ai" / "project.json", {"id": self.project_id, "name": "Demoprojekt"})
        self.server = self.enterContext(running_server(project=self.root))

    def inbox(self):
        return request(self.server, f"/api/inbox?project={self.project_id}")

    def answer(self, **fields):
        body = json.dumps({"project": self.project_id, **fields}).encode("utf-8")
        return post(self.server, "/api/answer", headers=json_headers(body), body=body, raw=True)

    def test_answer_validates_fields_and_calls_domain(self):
        with patch.object(webui.project, "answer", return_value="Syntetiskt svar") as answer:
            for accept in (True, False):
                with self.subTest(accept=accept):
                    qid = "Q" * 64
                    status, raw = self.answer(qid=qid, accept=accept)
                    self.assertEqual((status, json.loads(raw)), (200, {"ok": True, "message": "Syntetiskt svar"}))
                    answer.assert_called_once_with(self.root, qid, None, accept=accept, apply_release=accept)
                    answer.reset_mock()
            for fields in (
                {"qid": "Q-001", "accept": "true"},
                {"qid": "Q-001", "accept": 1},
                {"qid": "Q-001"},
                {"accept": True},
                {"qid": "", "accept": True},
                {"qid": 1, "accept": True},
                {"qid": "Q" * 65, "accept": True},
                {"id": "Q-002", "qid": "Q-001", "accept": True},
            ):
                with self.subTest(fields=fields):
                    status, raw = self.answer(**fields)
                    self.assertEqual(status, 400)
                    assert_leak_free(self, "/api/answer", status, raw)
                    answer.assert_not_called()

    def test_answer_updates_inbox_and_adds_approved_goal(self):
        goal_text = "Lägg till ett syntetiskt mål"
        description = "Å" * 281
        with closing(open_store(self.project_id)) as store:
            idea = store.question_add(
                "ideation", {"title": "En idé", "goal_text": goal_text}, "Reservtext", False, True, None,
            )
            audit = store.question_add(
                "audit", {"description": description}, "Reservtext", False, True, None,
            )
            closed = store.question_add("release", {}, "Stängd fråga", False, True, None)
            store.question_answer(closed, "Besvarad")

        status, raw = self.inbox()
        self.assertEqual((status, json.loads(raw)), (200, {"ok": True, "items": [
            {"id": idea, "kind": "ideation", "title": "En idé", "text": goal_text},
            {"id": audit, "kind": "audit", "title": "Granskningsfynd", "text": description[:280]},
        ]}))
        self.assertEqual(self.answer(id=idea, accept=True)[0], 200)
        self.assertEqual(self.answer(id=audit, accept=False)[0], 200)
        with closing(open_store(self.project_id)) as store:
            self.assertEqual([goal["title"] for goal in store.goals()], [goal_text])
        status, raw = self.inbox()
        self.assertEqual((status, json.loads(raw)), (200, {"ok": True, "items": []}))

    def test_inbox_and_answer_responses_redact_private_values(self):
        seed_observation(self.home, self.project_id)
        private = " ".join([*SECRETS, OBS_CANARY])
        # Place a canary across the truncation boundary.
        description = "Offentlig text. " * 17 + OBS_CANARY + " " + private
        questions = [
            {"id": "Q-001", "kind": "ideation",
             "body": {"title": private, "description": description, "private": private}},
            {"id": "Q-002", "kind": "release", "body": {}, "recommendation": private, "private": private},
            {"id": "Q-003", "kind": "domain", "recommendation": "En fråga", private: private},
        ]
        with patch.object(webui, "open_store") as store:
            store.return_value.questions.return_value = questions
            status, raw = self.inbox()
            self.assertEqual(status, 200)
            assert_leak_free(self, "/api/inbox", status, raw)
            items = json.loads(raw)["items"]
            self.assertEqual(len(items), 3)
            self.assertEqual(items[1]["title"], "Release att godkänna")
            self.assertEqual(items[2]["title"], "Fråga")
            self.assertNotIn("private", raw)
            self.assertLessEqual(len(items[0]["text"]), 280)
            store.assert_called_once_with(self.project_id)
            store.return_value.questions.assert_called_once_with("open")
            store.return_value.close.assert_called_once_with()
            store.return_value.questions.side_effect = RuntimeError(private)
            status, raw = self.inbox()
            self.assertEqual(status, 500)
            assert_leak_free(self, "/api/inbox", status, raw)

        with patch.object(webui.project, "answer", return_value=private) as answer:
            status, raw = self.answer(qid="Q-001", accept=True, private=private)
            self.assertEqual(status, 200)
            assert_leak_free(self, "/api/answer", status, raw)
            self.assertEqual(json.loads(raw), {"ok": True, "message": " ".join(["[REDACTED]"] * 6)})
            for error, expected, message in (
                (Fail, 400, "Frågan kunde inte besvaras."),
                (RuntimeError, 500, "Det gick inte att utföra åtgärden."),
            ):
                answer.side_effect = error(private)
                status, raw = self.answer(qid="Q-001", accept=False)
                self.assertEqual((status, json.loads(raw)), (expected, {"ok": False, "error": message}))
                assert_leak_free(self, "/api/answer", status, raw)


class WebUIInboxIndependentTests(unittest.TestCase):
    def setUp(self):
        folder = Path(self.enterContext(tempfile.TemporaryDirectory())).resolve()
        self.home = folder / "home"
        self.enterContext(patch.dict("os.environ", {"AISTUDIO_HOME": str(self.home)}))
        self.enterContext(patch.object(webui.Path, "cwd", return_value=folder))
        self.proj_a, self.root_a = "synthetic-inbox-a", self._make_project(folder / "a", "synthetic-inbox-a", "Alfa")
        self.proj_b, self.root_b = "synthetic-inbox-b", self._make_project(folder / "b", "synthetic-inbox-b", "Beta")
        self.server = self.enterContext(running_server(project=self.root_a))
        self.server.extra_roots.append(self.root_b)

    def _make_project(self, root, project_id, name):
        root.mkdir()
        gitx.git(["init", "-b", "main"], root)
        write_json(root / ".ai" / "project.json", {"id": project_id, "name": name, "verify": []})
        return root

    def _get_inbox(self, project_id):
        return request(self.server, "/api/inbox" if project_id is None else f"/api/inbox?project={project_id}")

    def _post_answer(self, payload):
        body = json.dumps(payload).encode("utf-8")
        return post(self.server, "/api/answer", headers=json_headers(body), body=body, raw=True)

    def test_inbox_public_fields_fallbacks_truncation_and_isolation(self):
        self.assertEqual(webui.PUBLIC_FIELDS["/api/inbox"], {"ok": bool, "items": [{"id": str, "kind": str, "title": str, "text": str}]})
        self.assertEqual(webui.PUBLIC_FIELDS["/api/answer"], {"ok": bool, "message": str})

        long_goal = "Kort ord " * 35  # 315 chars; spaced words avoid secret-shape redaction
        with closing(open_store(self.proj_a)) as store:
            q_rel = store.question_add("release", {}, "Släpp version 0.2.0", False, True, None)
            q_idea = store.question_add("ideation", {"title": "", "goal_text": "Förbättra inkorgen"}, "Reserv", False, True, None)
            q_audit = store.question_add("audit", {"title": "Egen rubrik", "description": "Beskrivning vinner", "goal_text": "Ignoreras"}, "Ignoreras", False, True, None)
            q_other = store.question_add("budget", {}, "", False, True, None)
            q_long = store.question_add("domain", {"goal_text": long_goal}, "Reserv", False, True, None)
            store.question_answer(store.question_add("audit", {"description": "Svarad"}, "", False, True, None), "Klart")
            store.question_answer(store.question_add("ideation", {"goal_text": "Avfärdad"}, "", False, True, None), "Nej", status="dismissed")
        with closing(open_store(self.proj_b)) as store:
            q_b = store.question_add("ideation", {"title": "Beta-idé", "goal_text": "Mål i B"}, "", False, True, None)

        status, raw = self._get_inbox(self.proj_a)
        self.assertEqual(status, 200)
        assert_leak_free(self, "/api/inbox", status, raw)
        items = json.loads(raw)["items"]
        self.assertTrue(all(set(item) == {"id", "kind", "title", "text"} for item in items))
        by_id = {item["id"]: item for item in items}
        self.assertEqual(by_id, {
            q_rel: {"id": q_rel, "kind": "release", "title": "Release att godkänna", "text": "Släpp version 0.2.0"},
            q_idea: {"id": q_idea, "kind": "ideation", "title": "Idéförslag", "text": "Förbättra inkorgen"},
            q_audit: {"id": q_audit, "kind": "audit", "title": "Egen rubrik", "text": "Beskrivning vinner"},
            q_other: {"id": q_other, "kind": "budget", "title": "Fråga", "text": ""},
            q_long: {"id": q_long, "kind": "domain", "title": "Fråga", "text": long_goal[:280]},
        })
        self.assertEqual(len(by_id[q_long]["text"]), 280)

        status, raw = self._get_inbox(self.proj_b)
        self.assertEqual((status, json.loads(raw)), (200, {"ok": True, "items": [{"id": q_b, "kind": "ideation", "title": "Beta-idé", "text": "Mål i B"}]}))
        assert_leak_free(self, "/api/inbox", status, raw)
        for project_id in (None, "", "missing"):
            status, raw = self._get_inbox(project_id)
            self.assertEqual((status, json.loads(raw)), (404, {"ok": False, "error": "Projektet finns inte."}))
            assert_leak_free(self, "/api/inbox", status, raw)
        status, raw = request(self.server, f"/api/inbox?project={self.proj_a}", headers={"Host": "evil.example"})
        self.assertEqual(status, 403)
        assert_leak_free(self, "/api/inbox", status, raw)

    def test_answer_call_arguments_validation_and_auth(self):
        with patch.object(webui.project, "answer", return_value="Besvarad") as answer:
            for project_id, root, qid, accept in ((self.proj_a, self.root_a, "Q", True), (self.proj_b, self.root_b, "Q" * 64, False)):
                status, raw = self._post_answer({"project": project_id, "qid": qid, "accept": accept})
                self.assertEqual((status, json.loads(raw)), (200, {"ok": True, "message": "Besvarad"}))
                assert_leak_free(self, "/api/answer", status, raw)
                self.assertEqual((answer.call_count, answer.call_args.args, answer.call_args.kwargs),
                                 (1, (root, qid, None), {"accept": accept, "apply_release": accept}))
                answer.reset_mock()

            invalid = [
                *({"project": self.proj_a, "qid": "Q-001", "accept": bad} for bad in ("true", "false", 1, 0, None, [])),
                {"project": self.proj_a, "qid": "Q-001"},
                {"project": self.proj_a, "accept": True},
                *({"project": self.proj_a, "qid": bad, "accept": True} for bad in (None, "", "Q" * 65, True, 42)),
            ]
            for payload in invalid:
                status, raw = self._post_answer(payload)
                self.assertEqual((status, json.loads(raw)), (400, {"ok": False, "error": "Ogiltig begäran."}))
                assert_leak_free(self, "/api/answer", status, raw)
            for payload in ({"qid": "Q-001", "accept": True}, {"project": "unknown", "qid": "Q-001", "accept": False}):
                status, raw = self._post_answer(payload)
                self.assertEqual((status, json.loads(raw)), (404, {"ok": False, "error": "Projektet finns inte."}))
                assert_leak_free(self, "/api/answer", status, raw)
            raw_body = json.dumps({"project": self.proj_a, "qid": "Q-001", "accept": True}).encode("utf-8")
            for hdrs in ((), (("X-AIStudio-Token", "wrong"),), (("X-AIStudio-Token", self.server.session_token), ("Origin", "http://evil.example"))):
                status, raw = request(self.server, "/api/answer", "POST", (*hdrs, *json_headers(raw_body)), body=raw_body)
                self.assertEqual((status, json.loads(raw)), (403, {"ok": False, "error": "forbidden"}))
                assert_leak_free(self, "/api/answer", status, raw)
            answer.assert_not_called()

    def test_real_domain_approve_dismiss_and_unknown_qid(self):
        goal_text = "Bygg syntetisk exportrapport"
        with closing(open_store(self.proj_a)) as store:
            idea = store.question_add("ideation", {"title": "Exportidé", "goal_text": goal_text}, "Reserv", False, True, None)
            audit = store.question_add("audit", {"title": "Städning", "description": "Rensa syntetisk kod"}, "Rensa", False, True, None)
        with closing(open_store(self.proj_b)) as store:
            untouched = store.question_add("audit", {"description": "Kvar i projekt B"}, "", False, True, None)

        for qid, accept in ((idea, True), (audit, False)):
            st, raw = self._post_answer({"project": self.proj_a, "qid": qid, "accept": accept})
            self.assertEqual(st, 200)
            assert_leak_free(self, "/api/answer", st, raw)
            self.assertIn(qid, json.loads(raw)["message"])

        with closing(open_store(self.proj_a)) as store:
            self.assertEqual([(g["title"], g["status"]) for g in store.goals()], [(goal_text, "queued")])
            self.assertEqual({q["id"]: q["status"] for q in store.questions(None)}, {idea: "answered", audit: "dismissed"})
        self.assertEqual((lambda st, raw: (st, json.loads(raw)))(*self._get_inbox(self.proj_a)), (200, {"ok": True, "items": []}))
        st_b, raw_b = self._get_inbox(self.proj_b)
        self.assertEqual((st_b, [i["id"] for i in json.loads(raw_b)["items"]]), (200, [untouched]))

        st, raw = self._post_answer({"project": self.proj_a, "qid": "Q-999", "accept": True})
        self.assertEqual((st, json.loads(raw)), (400, {"ok": False, "error": "Frågan kunde inte besvaras."}))
        assert_leak_free(self, "/api/answer", st, raw)

    def test_inbox_and_answer_leak_protection_and_fail_closed_ledger(self):
        seed_observation(self.home, self.proj_a)
        tok = self.server.session_token
        private = " ".join([*SECRETS, OBS_CANARY, tok])
        pad = "Offentlig text. " * 17  # 272 chars so secrets straddle the 280-char cutoff
        questions = [
            {"id": "Q-1", "kind": "ideation", "body": {"title": private, "description": pad + SECRETS[0] + " " + private, "secret": private}},
            {"id": "Q-2", "kind": "audit", "body": {"goal_text": pad + OBS_CANARY + " " + private}, "secret": private},
            {"id": "Q-3", "kind": "release", "body": private, "recommendation": private, private: private},
        ]
        with patch.object(webui, "open_store") as store:
            store.return_value.questions.return_value = questions
            st, raw = self._get_inbox(self.proj_a)
            self.assertEqual(st, 200)
            assert_leak_free(self, "/api/inbox", st, raw)
            self.assertNotIn(tok, raw)
            items = json.loads(raw)["items"]
            self.assertEqual(len(items), 3)
            self.assertTrue(all(set(item) == {"id", "kind", "title", "text"} and len(item["text"]) <= 280 for item in items))
            for err in (Fail(private), RuntimeError(private)):
                store.return_value.questions.side_effect = err
                st, raw = self._get_inbox(self.proj_a)
                self.assertEqual((st, json.loads(raw)), (500, {"ok": False, "error": "Det gick inte att läsa uppgifterna."}))
                assert_leak_free(self, "/api/inbox", st, raw)
                self.assertNotIn(tok, raw)

        with patch.object(webui.project, "answer", return_value=private) as answer:
            st, raw = self._post_answer({"project": self.proj_a, "qid": "Q-1", "accept": True, "extra": private})
            self.assertEqual(st, 200)
            assert_leak_free(self, "/api/answer", st, raw)
            self.assertNotIn(tok, raw)
            for err, expected, msg in ((Fail(private), 400, "Frågan kunde inte besvaras."), (RuntimeError(private), 500, "Det gick inte att utföra åtgärden.")):
                answer.side_effect = err
                st, raw = self._post_answer({"project": self.proj_a, "qid": "Q-1", "accept": False})
                self.assertEqual((st, json.loads(raw)), (expected, {"ok": False, "error": msg}))
                assert_leak_free(self, "/api/answer", st, raw)
                self.assertNotIn(tok, raw)

        (self.home / "ledger.db").write_bytes(b"synthetic corrupt ledger")
        with closing(open_store(self.proj_a)) as store:
            store.question_add("audit", {"description": OBS_CANARY}, "", False, True, None)
        with patch.object(webui.project, "answer", return_value=OBS_CANARY):
            for endpoint, (st, raw) in (("/api/inbox", self._get_inbox(self.proj_a)), ("/api/answer", self._post_answer({"project": self.proj_a, "qid": "Q-001", "accept": True}))):
                self.assertEqual((st, json.loads(raw)), (503, {"ok": False, "error": "Svaret kunde inte skyddas."}))
                assert_leak_free(self, endpoint, st, raw)


class WebUIRolesTests(unittest.TestCase):
    def setUp(self):
        folder = Path(self.enterContext(tempfile.TemporaryDirectory())).resolve()
        self.home = folder / "home"
        self.root = folder / "project"
        self.project_id = "synthetic-roles"
        self.enterContext(patch.dict("os.environ", {"AISTUDIO_HOME": str(self.home)}))
        self.enterContext(patch.object(webui.Path, "cwd", return_value=folder))
        self.enterContext(patch.object(webui.service, "registered", return_value=[]))
        self.root.mkdir()
        gitx.git(["init", "-b", "main"], self.root)
        write_json(self.root / ".ai" / "project.json", {"id": self.project_id, "name": "Rolltest"})
        gitx.git(["add", ".ai/project.json"], self.root)
        gitx.git(["commit", "-m", "Initialize synthetic roles project"], self.root)
        self.server = self.enterContext(running_server(project=self.root))

    def call_roles(self, action=None, expected=200, **fields):
        endpoint = "/api/roles"
        if action is None:
            status, raw = request(self.server, f"{endpoint}?project={self.project_id}")
        else:
            body = json.dumps({"project": self.project_id, **fields}).encode("utf-8")
            status, raw = post(self.server, f"{endpoint}/{action}", json_headers(body), body, raw=True)
        assert_leak_free(self, endpoint, status, raw)
        self.assertNotIn(self.server.session_token, raw)
        self.assertEqual(status, expected)
        return json.loads(raw)

    def test_roles_load_while_ledger_initializes_in_non_git_project(self):
        root = self.root.with_name("exported-project")
        project_id = "synthetic-export"
        write_json(root / ".ai" / "project.json", {"id": project_id, "name": "Export"})
        with closing(open_store(project_id)) as store:
            store.con.execute("INSERT INTO meta VALUES (?, ?)", (roles.META_MODE, "negotiate"))
        self.server.extra_roots.append(root)

        ledger_created = threading.Event()
        finish_schema = threading.Event()
        roles_loaded = threading.Event()
        connect = state._connect
        show_roles = roles.show_roles

        def delayed_connect(path, schema):
            if schema == state.LEDGER_SCHEMA:
                path.touch()
                ledger_created.set()
                if not finish_schema.wait(4):
                    raise TimeoutError("Ledger initialization was not released")
            return connect(path, schema)

        def load_roles(root):
            try:
                return show_roles(root)
            finally:
                roles_loaded.set()

        with patch.object(state, "_connect", side_effect=delayed_connect), \
                patch.object(roles, "show_roles", side_effect=load_roles), ThreadPoolExecutor(2) as pool:
            initializing = pool.submit(seed_observation, self.home, project_id)
            try:
                self.assertTrue(ledger_created.wait(2))
                response = pool.submit(request, self.server, f"/api/roles?project={project_id}")
                self.assertTrue(roles_loaded.wait(2))
                with self.assertRaises(TimeoutError):
                    response.result(timeout=0.25)
            finally:
                finish_schema.set()
            initializing.result()
            status, body = response.result()

        self.assertEqual(status, 200)
        self.assertEqual(json.loads(body)["mode"], "negotiate")

    def test_domain_call_arguments_and_validation(self):
        lineup = {"mode": "static", "roles": {}, "sources": {}, "negotiation": None}
        pairs = ["build=codex,claude", "review=gemini"]
        with patch.object(roles, "show_roles", return_value=lineup) as show, \
                patch.object(roles, "set_mode") as mode, patch.object(roles, "set_roles") as assign, \
                patch.object(roles, "negotiate_roles", return_value={"status": "ok"}) as negotiate:
            for invalid in ("auto", " Static ", None, []):
                self.call_roles("mode", 400, mode=invalid)
            for invalid in (None, [], "build=codex", [1], ["build=codex"] * 11):
                self.call_roles("set", 400, pairs=invalid)
            self.call_roles("set", 400, assignments=pairs)
            mode.assert_not_called()
            assign.assert_not_called()
            show.assert_not_called()

            for action, fields in ((None, {}), ("mode", {"mode": "static"}),
                                   ("set", {"pairs": pairs}), ("negotiate", {})):
                self.call_roles(action, **fields)
                show.assert_called_once_with(self.root)
                show.reset_mock()
            mode.assert_called_once_with("static", self.root)
            assign.assert_called_once_with(pairs, self.root)
            negotiate.assert_called_once_with(self.root)

    def test_manual_lineup_and_mode_persist(self):
        updated = self.call_roles("set", pairs=["build=codex,claude", "review=gemini"])
        self.assertEqual(self.call_roles(), updated)
        self.assertEqual(set(updated["roles"]), set(roles.ALL_ROLES))
        self.assertEqual(set(updated["sources"]), set(roles.ALL_ROLES))
        self.assertEqual(updated["roles"]["build"], ["codex", "claude", "gemini"])
        self.assertEqual(updated["sources"]["build"], "manual (project)")
        self.assertEqual(updated["roles"]["review"][0], "gemini")
        self.assertIsNone(updated["negotiation"])

        db = state_dir(self.project_id) / "state.db"
        before = db.read_bytes()
        for invalid in ("builder=codex", "build=gpt"):
            self.assertEqual(self.call_roles("set", 400, pairs=[invalid]),
                             {"ok": False, "error": "Ogiltig rollfördelning."})
            self.assertEqual(db.read_bytes(), before)
        self.call_roles("mode", 400, mode="auto")
        self.assertEqual(db.read_bytes(), before)

        for mode in ("negotiate", "static"):
            self.assertEqual(self.call_roles("mode", mode=mode)["mode"], mode)
            self.assertEqual(self.call_roles()["mode"], mode)
            with closing(open_store(self.project_id)) as store:
                self.assertEqual(roles.get_mode(store=store), mode)

    def test_negotiation_returns_saved_primary_motivations_and_summaries(self):
        participants = ["claude", "codex"]
        primary = dict.fromkeys(roles.TEAM_ROLES, "claude")
        primary.update(plan_review="codex", build="codex")
        motives = {"claude": "Har granskat liknande ändringar.", "codex": "Har arbetat med modulen."}
        pitches = {
            agent: {
                "summary": f"{agent} föreslår en gemensam rollfördelning.",
                "assignments": primary,
                "motivations": dict.fromkeys(roles.TEAM_ROLES, motives[agent]),
                "agrees_with_others": True,
            }
            for agent in participants
        }

        def make_adapter(agent, config):
            def invoke(phase, write, prompt, worktree, timeout, schema):
                self.assertEqual((phase, write, schema), ("negotiate", False, roles.prompts.ROLE_PROPOSAL_SCHEMA))
                return SimpleNamespace(ok=True, structured=pitches[agent], secs=1, usage={})

            return SimpleNamespace(invoke=invoke)

        with patch.object(roles, "_cleared_participants", return_value=participants), \
                patch.object(roles.adapters, "make", side_effect=make_adapter):
            result = self.call_roles("negotiate")

        self.assertTrue(result["ok"])
        self.assertEqual(result["status"], "ok")
        with closing(open_store(self.project_id)) as store:
            saved = roles.get_negotiation(store)
        for data in (result, self.call_roles()):
            self.assertEqual({role: data["roles"][role][0] for role in roles.TEAM_ROLES}, primary)
            self.assertEqual(data["sources"]["build"], "negotiated")
            negotiation = data["negotiation"]
            self.assertEqual(negotiation, {
                **{key: saved[key] for key in ("status", "at", "rounds", "method", "consensus",
                                               "disagreements", "primary", "motivations")},
                "summaries": [
                    {"agent": agent, "round": 1, "text": pitches[agent]["summary"]}
                    for agent in participants
                ],
            })
            self.assertEqual(negotiation["primary"], primary)
            self.assertEqual(negotiation["motivations"]["build"],
                             f"claude: {motives['claude']} | codex: {motives['codex']}")

    def test_skipped_negotiation_returns_lineup(self):
        with patch.object(roles, "_cleared_participants", return_value=["claude"]), \
                patch.object(roles.adapters, "make") as make:
            result = self.call_roles("negotiate")
        make.assert_not_called()
        self.assertFalse(result["ok"])
        self.assertEqual(result["status"], "skipped")
        self.assertTrue(result["reason"])
        current = self.call_roles()
        for key in ("mode", "roles", "sources", "negotiation"):
            self.assertEqual(result[key], current[key])

    def test_roles_responses_filter_and_redact_private_values(self):
        seed_observation(self.home, self.project_id)
        private = " ".join([*SECRETS, OBS_CANARY, self.server.session_token])
        extra = {"extra": private, private: "privat fält"}
        lineup = {
            **extra, "mode": private, "roles": {"build": [private], **extra},
            "sources": {"build": private, **extra},
            "negotiation": {
                **extra, "status": private, "at": private, "method": private, "rounds": 2,
                "consensus": False, "disagreements": [private],
                "primary": {"build": private, **extra}, "motivations": {"build": private, **extra},
                "pitches_round_1": {"claude": {"summary": private, "raw": "helt förslag", **extra}},
                "pitches_round_2": {"codex": {"summary": private, **extra}},
                "summaries": [{"agent": "ignorera", "round": 2, "text": "ignorera"}],
            },
        }
        result = {**extra, "status": private, "reason": private, "negotiation": {"status": "osparad"}}
        actions = ((None, {}), ("mode", {"mode": "static"}), ("set", {"pairs": ["build=codex"]}),
                   ("negotiate", {}))
        with patch.object(roles, "show_roles", return_value=lineup) as show, \
                patch.object(roles, "set_mode", return_value=extra) as mode, \
                patch.object(roles, "set_roles", return_value=extra) as assign, \
                patch.object(roles, "negotiate_roles", return_value=result) as negotiate:
            redacted = " ".join(["[REDACTED]"] * 7)
            for action, fields in actions:
                data = self.call_roles(action, **fields)
                self.assertEqual(data["roles"], {"build": [redacted]})
                record = data["negotiation"]
                self.assertEqual(record["motivations"], {"build": redacted})
                self.assertEqual(record["summaries"], [
                    {"agent": "claude", "round": 1, "text": redacted},
                    {"agent": "codex", "round": 2, "text": redacted},
                ])
                for excluded in ("extra", "pitches_round_1", "pitches_round_2"):
                    self.assertNotIn(excluded, record)
                self.assertNotIn("extra", data)
                if action == "negotiate":
                    self.assertEqual(data["reason"], redacted)

            self.call_roles("mode", 400, mode=private)
            self.call_roles("set", 400, pairs=[{"extra": private}])
            assign.side_effect = Fail(private)
            self.call_roles("set", 400, pairs=[private])
            for (action, fields), mock in zip(actions, (show, mode, assign, negotiate)):
                mock.side_effect = RuntimeError(private)
                self.call_roles(action, 500, **fields)
                mock.side_effect = None


class WebUIRolesIndependentTests(unittest.TestCase):
    def setUp(self):
        folder = Path(self.enterContext(tempfile.TemporaryDirectory())).resolve()
        self.home = folder / "home"
        self.enterContext(patch.dict("os.environ", {"AISTUDIO_HOME": str(self.home)}))
        self.enterContext(patch.object(webui.Path, "cwd", return_value=folder))
        self.enterContext(patch.object(webui.service, "registered", return_value=[]))
        self.proj_a, self.root_a = "synthetic-roles-a", self._make_project(folder / "a", "synthetic-roles-a", "Rollalfa")
        self.proj_b, self.root_b = "synthetic-roles-b", self._make_project(folder / "b", "synthetic-roles-b", "Rollbeta")
        self.server = self.enterContext(running_server(project=self.root_a))
        self.server.extra_roots.append(self.root_b)

    def _make_project(self, root, project_id, name):
        root.mkdir()
        gitx.git(["init", "-b", "main"], root)
        write_json(root / ".ai" / "project.json", {"id": project_id, "name": name, "verify": []})
        gitx.git(["add", ".ai/project.json"], root)
        gitx.git(["commit", "-m", f"Init {project_id}"], root)
        return root

    def _get_roles(self, project_id=None, headers=None):
        return request(self.server, "/api/roles" if project_id is None else f"/api/roles?project={project_id}", headers=headers)

    def _post_roles(self, action, payload):
        body = json.dumps(payload).encode("utf-8")
        return post(self.server, f"/api/roles/{action}", headers=json_headers(body), body=body, raw=True)

    def _check(self, status, raw, expected=200):
        assert_leak_free(self, "/api/roles", status, raw)
        self.assertNotIn(self.server.session_token, raw)
        self.assertEqual(status, expected)
        return json.loads(raw)

    def test_public_fields_schema_auth_and_project_resolution(self):
        schema = webui.PUBLIC_FIELDS["/api/roles"]
        self.assertEqual(schema["roles"], dict.fromkeys(roles.ALL_ROLES, [str]))
        self.assertEqual(schema["sources"], dict.fromkeys(roles.ALL_ROLES, str))
        neg_schema = schema["negotiation"]
        self.assertEqual(set(neg_schema), {
            "status", "at", "rounds", "method", "consensus", "disagreements", "primary", "motivations", "summaries",
        })
        self.assertEqual(neg_schema["primary"], dict.fromkeys(roles.TEAM_ROLES, str))
        self.assertEqual(neg_schema["motivations"], dict.fromkeys(roles.TEAM_ROLES, str))
        self.assertEqual(neg_schema["summaries"], [{"agent": str, "round": int, "text": str}])
        self.assertTrue(set(roles.ALL_ROLES) - set(roles.TEAM_ROLES))

        with patch.object(roles, "show_roles") as show, patch.object(roles, "set_mode") as set_mode, \
                patch.object(roles, "set_roles") as set_roles, patch.object(roles, "negotiate_roles") as negotiate:
            self._check(*self._get_roles(self.proj_a, headers={"Host": "evil.example"}), 403)
            for action, payload in (("mode", {"project": self.proj_a, "mode": "static"}),
                                    ("set", {"project": self.proj_a, "pairs": ["build=codex"]}),
                                    ("negotiate", {"project": self.proj_a})):
                raw_body = json.dumps(payload).encode("utf-8")
                for hdrs in ((), (("X-AIStudio-Token", "wrong"),),
                             (("X-AIStudio-Token", self.server.session_token), ("Origin", "http://evil.example"))):
                    st, raw = request(self.server, f"/api/roles/{action}", "POST", (*hdrs, *json_headers(raw_body)), body=raw_body)
                    self.assertEqual(self._check(st, raw, 403), {"ok": False, "error": "forbidden"})
            for project_id in (None, "", "missing"):
                self.assertEqual(self._check(*self._get_roles(project_id), 404), {"ok": False, "error": "Projektet finns inte."})
            for action, base in (("mode", {"mode": "static"}), ("set", {"pairs": ["build=codex"]}), ("negotiate", {})):
                for proj_fields in ({}, {"project": ""}, {"project": "missing"}):
                    self.assertEqual(self._check(*self._post_roles(action, {**base, **proj_fields}), 404),
                                     {"ok": False, "error": "Projektet finns inte."})
            for mock in (show, set_mode, set_roles, negotiate):
                mock.assert_not_called()

    def test_patched_call_arguments_order_and_input_validation(self):
        calls = []
        lineup = {"mode": "static", "roles": {"build": ["codex"]}, "sources": {"build": "global"}, "negotiation": None}
        rec_show = lambda root: (calls.append(("show_roles", root)), lineup)[1]
        rec_mode = lambda mode, root: (calls.append(("set_mode", mode, root)), {"mode": mode})[1]
        rec_set = lambda pairs, root: (calls.append(("set_roles", pairs, root)), {"updated": {}})[1]

        with patch.object(roles, "show_roles", side_effect=rec_show), \
                patch.object(roles, "set_mode", side_effect=rec_mode), \
                patch.object(roles, "set_roles", side_effect=rec_set), \
                patch.object(roles, "negotiate_roles") as negotiate:
            for bad_mode in (None, "", "auto", "STATIC", "Negotiate", " static ", True, 1, [], {}):
                self.assertEqual(self._check(*self._post_roles("mode", {"project": self.proj_a, "mode": bad_mode}), 400),
                                 {"ok": False, "error": "Ogiltig begäran."})
            self.assertEqual(self._check(*self._post_roles("mode", {"project": self.proj_a}), 400),
                             {"ok": False, "error": "Ogiltig begäran."})
            for bad_pairs in (None, [], "build=codex", {"build": "codex"}, [1], ["build=codex", None],
                              ["build=codex", True], ["build=codex"] * 11):
                self.assertEqual(self._check(*self._post_roles("set", {"project": self.proj_a, "pairs": bad_pairs}), 400),
                                 {"ok": False, "error": "Ogiltig begäran."})
            for payload in ({"project": self.proj_a}, {"project": self.proj_a, "assignments": ["build=codex"]}):
                self.assertEqual(self._check(*self._post_roles("set", payload), 400),
                                 {"ok": False, "error": "Ogiltig begäran."})
            self.assertEqual(calls, [])
            negotiate.assert_not_called()

            for proj, root, mode in ((self.proj_a, self.root_a, "negotiate"), (self.proj_b, self.root_b, "static")):
                calls.clear()
                self._check(*self._post_roles("mode", {"project": proj, "mode": mode}))
                self.assertEqual(calls, [("set_mode", mode, root), ("show_roles", root)])

            unchanged_pairs = [" build = codex, claude ", "review=gemini"]
            ten_pairs = [f"{role}=codex" for role in roles.ALL_ROLES]
            self.assertEqual(len(ten_pairs), 10)
            for proj, root, pairs in ((self.proj_a, self.root_a, unchanged_pairs), (self.proj_b, self.root_b, ten_pairs)):
                calls.clear()
                self._check(*self._post_roles("set", {"project": proj, "pairs": pairs}))
                self.assertEqual(calls, [("set_roles", pairs, root), ("show_roles", root)])

            for result, expected_ok, has_reason in (
                ({"status": "ok"}, True, False),
                ({"status": "skipped", "reason": "för få agenter"}, False, True),
                ({"status": "failed", "reason": "inget svar"}, False, True),
            ):
                calls.clear()
                negotiate.side_effect = lambda root, res=result: (calls.append(("negotiate_roles", root)), res)[1]
                data = self._check(*self._post_roles("negotiate", {"project": self.proj_b}))
                self.assertEqual(calls, [("negotiate_roles", self.root_b), ("show_roles", self.root_b)])
                self.assertEqual((data["ok"], data["status"]), (expected_ok, result["status"]))
                self.assertEqual(data.get("reason"), result["reason"] if has_reason else None)
                if not has_reason:
                    self.assertNotIn("reason", data)

    def test_real_manual_set_mode_validation_and_project_isolation(self):
        initial = self._check(*self._get_roles(self.proj_a))
        self.assertEqual((initial["mode"], set(initial["roles"]), set(initial["sources"]), initial["negotiation"]),
                         ("static", set(roles.ALL_ROLES), set(roles.ALL_ROLES), None))
        self.assertTrue(all(src == "global" for src in initial["sources"].values()))

        updated = self._check(*self._post_roles("set", {"project": self.proj_a, "pairs": ["build=codex,claude", "review=gemini"]}))
        self.assertEqual(updated["roles"]["build"], ["codex", "claude", "gemini"])
        self.assertEqual((updated["sources"]["build"], updated["roles"]["review"][0], updated["sources"]["review"]),
                         ("manual (project)", "gemini", "manual (project)"))
        self.assertEqual(updated["sources"]["chat"], "global")
        self.assertEqual(self._check(*self._get_roles(self.proj_a)), updated)
        self.assertTrue(all(src == "global" for src in self._check(*self._get_roles(self.proj_b))["sources"].values()))

        all_ten = self._check(*self._post_roles("set", {"project": self.proj_b, "pairs": [f"{r}=gemini,codex" for r in roles.ALL_ROLES]}))
        self.assertTrue(all(all_ten["roles"][r] == ["gemini", "codex", "claude"] and all_ten["sources"][r] == "manual (project)"
                            for r in roles.ALL_ROLES))

        db = state_dir(self.proj_a) / "state.db"
        before = db.read_bytes()
        for bad_pairs in (["builder=codex"], ["build=gpt"], ["build=codex,gpt"], ["build"], ["build="], [""], ["plan=gemini", "review=gpt"]):
            self.assertEqual(self._check(*self._post_roles("set", {"project": self.proj_a, "pairs": bad_pairs}), 400),
                             {"ok": False, "error": "Ogiltig rollfördelning."})
            self.assertEqual(db.read_bytes(), before)
        self.assertEqual(self._check(*self._post_roles("mode", {"project": self.proj_a, "mode": "auto"}), 400),
                         {"ok": False, "error": "Ogiltig begäran."})
        self.assertEqual(db.read_bytes(), before)

        for mode in ("negotiate", "static", "negotiate"):
            self.assertEqual(self._check(*self._post_roles("mode", {"project": self.proj_a, "mode": mode}))["mode"], mode)
            self.assertEqual(self._check(*self._get_roles(self.proj_a))["mode"], mode)
            with closing(open_store(self.proj_a)) as store:
                self.assertEqual(roles.get_mode(store=store), mode)
        self.assertEqual(self._check(*self._get_roles(self.proj_b))["mode"], "static")

    def test_real_two_round_negotiation_with_pin_and_saved_rationales(self):
        self._check(*self._post_roles("set", {"project": self.proj_a, "pairs": ["arbitrate=claude"]}))
        participants = ["claude", "codex"]
        agreed = {"plan": "claude", "plan_review": "codex", "build": "codex",
                  "test": "claude", "review": "claude", "product": "claude", "arbitrate": "claude"}
        pitches = {
            (1, "claude"): {"summary": "Claude föreslår tydlig uppdelning i rond ett.", "assignments": agreed,
                            "motivations": {r: f"Claude motiverar {r} i rond ett." for r in roles.TEAM_ROLES}, "agrees_with_others": True},
            (1, "codex"): {"summary": "Codex vill planera själv i rond ett.",
                           "assignments": {**agreed, "plan": "codex", "plan_review": "claude"},
                           "motivations": {r: f"Codex motiverar {r} i rond ett." for r in roles.TEAM_ROLES}, "agrees_with_others": True},
            (2, "claude"): {"summary": "Claude bekräftar gemensam kompromiss i rond två.", "assignments": agreed,
                            "motivations": {r: f"Claude stödjer {r} efter rond två." for r in roles.TEAM_ROLES}, "agrees_with_others": True},
            (2, "codex"): {"summary": "Codex ansluter till kompromissen i rond två.", "assignments": agreed,
                           "motivations": {r: f"Codex instämmer för {r} i rond två." for r in roles.TEAM_ROLES}, "agrees_with_others": True},
        }
        for pitch in pitches.values():
            self.assertEqual(schema_errors(roles.prompts.ROLE_PROPOSAL_SCHEMA, pitch), [])

        invocations = []

        def make_adapter(agent, config):
            def invoke(phase, write, prompt, worktree, timeout, schema):
                round_num = 2 if "Round 2 of 2" in prompt else 1
                invocations.append((agent, round_num))
                self.assertEqual((phase, write, schema), ("negotiate", False, roles.prompts.ROLE_PROPOSAL_SCHEMA))
                self.assertTrue(Path(worktree).is_dir())
                return SimpleNamespace(ok=True, structured=pitches[(round_num, agent)], secs=0.2, usage={}, kind=None, detail="")
            return SimpleNamespace(invoke=invoke)

        with patch.object(roles, "_cleared_participants", return_value=participants), \
                patch.object(roles.adapters, "make", side_effect=make_adapter):
            post_data = self._check(*self._post_roles("negotiate", {"project": self.proj_a}))

        self.assertEqual(invocations, [("claude", 1), ("codex", 1), ("claude", 2), ("codex", 2)])
        self.assertEqual((post_data["ok"], post_data["status"]), (True, "ok"))
        self.assertNotIn("reason", post_data)
        with closing(open_store(self.proj_a)) as store:
            saved = roles.get_negotiation(store)
        expected_summaries = [
            {"agent": ag, "round": rnd, "text": pitches[(rnd, ag)]["summary"]}
            for rnd in (1, 2) for ag in participants
        ]
        get_data = self._check(*self._get_roles(self.proj_a))
        self.assertNotIn("status", get_data)
        self.assertNotIn("reason", get_data)
        for data in (post_data, get_data):
            self.assertEqual({r: data["roles"][r][0] for r in roles.TEAM_ROLES}, agreed)
            self.assertEqual((data["sources"]["build"], data["sources"]["arbitrate"], data["sources"]["chat"]),
                             ("negotiated", "manual (project)", "global"))
            neg = data["negotiation"]
            self.assertEqual(set(neg), {
                "status", "at", "rounds", "method", "consensus", "disagreements", "primary", "motivations", "summaries",
            })
            for raw_key in ("pitches_round_1", "pitches_round_2", "assignments", "participants", "pinned", "separation_notes"):
                self.assertNotIn(raw_key, neg)
            self.assertEqual((neg["rounds"], neg["method"], neg["consensus"], neg["disagreements"]),
                             (2, "agreed_round_2", True, []))
            self.assertEqual((neg["primary"], neg["motivations"]), (saved["primary"], saved["motivations"]))
            self.assertEqual(neg["motivations"]["build"],
                             "claude: Claude stödjer build efter rond två. | codex: Codex instämmer för build i rond två.")
            self.assertEqual(neg["motivations"]["arbitrate"], "Manuellt låst av produktägaren (claude).")
            self.assertEqual(neg["summaries"], expected_summaries)
        self.assertIsNone(self._check(*self._get_roles(self.proj_b))["negotiation"])

    def test_real_skipped_and_failed_negotiation_preserve_state(self):
        for cleared in ([], ["claude"]):
            with patch.object(roles, "_cleared_participants", return_value=cleared), \
                    patch.object(roles.adapters, "make") as make:
                data = self._check(*self._post_roles("negotiate", {"project": self.proj_a}))
                make.assert_not_called()
                self.assertEqual((data["ok"], data["status"], bool(data["reason"])), (False, "skipped", True))
                current = self._check(*self._get_roles(self.proj_a))
                self.assertEqual({k: data[k] for k in ("mode", "roles", "sources", "negotiation")},
                                 {k: current[k] for k in ("mode", "roles", "sources", "negotiation")})

        fail_adapter = lambda agent, cfg: SimpleNamespace(
            invoke=lambda *a, **kw: SimpleNamespace(ok=False, structured=None, secs=0.1, usage={}, kind="error", detail="syntetiskt fel"),
        )
        with patch.object(roles, "_cleared_participants", return_value=["claude", "codex"]), \
                patch.object(roles.adapters, "make", side_effect=fail_adapter):
            failed = self._check(*self._post_roles("negotiate", {"project": self.proj_a}))
        self.assertEqual((failed["ok"], failed["status"], bool(failed["reason"]), failed["negotiation"]),
                         (False, "failed", True, None))
        self.assertIsNone(self._check(*self._get_roles(self.proj_a))["negotiation"])

    def test_roles_leak_redaction_and_fail_closed_ledger(self):
        seed_observation(self.home, self.proj_a)
        private = " ".join([*SECRETS, OBS_CANARY, self.server.session_token])
        redacted = " ".join(["[REDACTED]"] * 7)
        extra = {"extra": private, private: "privat"}
        lineup = {
            **extra, "mode": private,
            "roles": {"build": [private], "chat": [private], "unknown_role": [private], **extra},
            "sources": {"build": private, "chat": private, "unknown_role": private, **extra},
            "negotiation": {
                **extra, "status": private, "at": private, "rounds": 2, "method": private, "consensus": False,
                "disagreements": [private],
                "primary": {"build": private, "chat": private, **extra},
                "motivations": {"build": private, "chat": private, **extra},
                "pitches_round_1": {
                    private: {"summary": private, "raw": "hemligt förslag", "assignments": {"build": private}, **extra},
                    "codex": {"summary": "", "raw": private}, "gemini": None,
                },
                "pitches_round_2": {"codex": {"summary": private, "motivations": {"build": private}, **extra}},
                "summaries": [{"agent": "förfalskad", "round": 1, "text": private}],
            },
        }
        calls = (
            (None, {}),
            ("mode", {"project": self.proj_a, "mode": "static"}),
            ("set", {"project": self.proj_a, "pairs": ["build=codex"]}),
            ("negotiate", {"project": self.proj_a}),
        )
        invoke = lambda action, payload: self._get_roles(self.proj_a) if action is None else self._post_roles(action, payload)

        with patch.object(roles, "show_roles", return_value=lineup) as show, \
                patch.object(roles, "set_mode", return_value=extra) as set_mode, \
                patch.object(roles, "set_roles", return_value=extra) as set_roles, \
                patch.object(roles, "negotiate_roles", return_value={**extra, "status": private, "reason": private}) as negotiate:
            for action, payload in calls:
                data = self._check(*invoke(action, payload))
                self.assertEqual(data["roles"], {"build": [redacted], "chat": [redacted]})
                self.assertEqual(data["sources"], {"build": redacted, "chat": redacted})
                neg = data["negotiation"]
                self.assertEqual((neg["primary"], neg["motivations"]), ({"build": redacted}, {"build": redacted}))
                self.assertEqual(neg["summaries"], [
                    {"agent": redacted, "round": 1, "text": redacted},
                    {"agent": "codex", "round": 2, "text": redacted},
                ])
                dumped = json.dumps(data, ensure_ascii=False)
                for forbidden in ("extra", "pitches_round_1", "pitches_round_2", "unknown_role", "hemligt förslag", "förfalskad"):
                    self.assertNotIn(forbidden, dumped)
                if action == "negotiate":
                    self.assertEqual(data["reason"], redacted)

            self._check(*self._post_roles("mode", {"project": self.proj_a, "mode": private}), 400)
            self._check(*self._post_roles("set", {"project": self.proj_a, "pairs": [{"extra": private}]}), 400)
            self._check(*self._get_roles(quote(private, safe="")), 404)
            for action, base in (("mode", {"mode": "static"}), ("set", {"pairs": ["build=codex"]}), ("negotiate", {})):
                self._check(*self._post_roles(action, {**base, "project": private}), 404)

            for (action, payload), mock, fail_status, fail_msg in (
                (calls[0], show, 500, "Det gick inte att läsa uppgifterna."),
                (calls[1], set_mode, 400, "Det gick inte att utföra åtgärden."),
                (calls[2], set_roles, 400, "Ogiltig rollfördelning."),
                (calls[3], negotiate, 400, "Det gick inte att utföra åtgärden."),
            ):
                mock.side_effect = Fail(private)
                self.assertEqual(self._check(*invoke(action, payload), fail_status), {"ok": False, "error": fail_msg})
                mock.side_effect = RuntimeError(private)
                err_msg = "Det gick inte att läsa uppgifterna." if action is None else "Det gick inte att utföra åtgärden."
                self.assertEqual(self._check(*invoke(action, payload), 500), {"ok": False, "error": err_msg})
                mock.side_effect = None

            (self.home / "ledger.db").write_bytes(b"synthetic corrupt ledger")
            for action, payload in calls:
                self.assertEqual(self._check(*invoke(action, payload), 503),
                                 {"ok": False, "error": "Svaret kunde inte skyddas."})


class WebUIObservationTests(unittest.TestCase):
    def setUp(self):
        self.home = Path(self.enterContext(tempfile.TemporaryDirectory()))
        self.ledger_path = self.home / "ledger.db"
        self.project_id = "synthetic-project"
        self.enterContext(patch.dict("os.environ", {"AISTUDIO_HOME": str(self.home)}))
        self.enterContext(patch.object(webui, "load_project", side_effect={
            self.home.resolve(): {"id": self.project_id, "name": "Demoprojekt alfa"},
        }.get))
        self.enterContext(patch.object(webui, "open_store"))
        self.enterContext(patch.object(webui.advisor, "guide_project", return_value={
            "items": [{"label": f"Före {OBS_CANARY}, efter {OBS_CANARY}"}],
            "env": {"sandbox_backend": "none", "sandbox_detail": "", "cleared_agents": []},
        }))

    def ledger_snapshot(self):
        return self.ledger_path.read_bytes(), self.ledger_path.stat().st_mtime_ns

    def test_overview_redacts_nested_observation_texts(self):
        seed_observation(self.home, self.project_id)
        before = self.ledger_snapshot()
        with patch.object(Ledger, "observations", side_effect=AssertionError) as observations, \
                running_server(project=self.home) as server:
            status, body = request(server, "/api/overview")
        self.assertEqual(status, 200)
        self.assertEqual(json.loads(body)["items"][0]["label"], "Före [REDACTED], efter [REDACTED]")
        assert_leak_free(self, "/api/overview", status, body)
        observations.assert_not_called()
        self.assertEqual(self.ledger_snapshot(), before)

    def test_overview_without_ledger_does_not_create_it(self):
        with running_server(project=self.home) as server:
            status, body = request(server, "/api/overview")
        self.assertEqual(status, 200)
        self.assertIn(OBS_CANARY, json.loads(body)["items"][0]["label"])
        self.assertFalse(self.ledger_path.exists())

    def assert_redaction_unavailable(self):
        calls = []

        def rec(server, body):
            calls.append(body)
            return 201, "/api/projects", {"ok": True, "message": OBS_CANARY}

        before = self.ledger_snapshot()
        with patch.dict(webui.POST_ROUTES, {"/api/goal": rec}), running_server(project=self.home) as server:
            responses = [
                ("/api/overview", request(server, "/api/overview")),
                ("/api/goal", post(server, headers=json_headers(b"{}"), body=b"{}", raw=True)),
                ("/api/missing", request(server, "/api/missing")),
            ]
        for endpoint, (status, body) in responses:
            with self.subTest(endpoint=endpoint):
                self.assertEqual(status, 503)
                self.assertEqual(json.loads(body), {"ok": False, "error": "Svaret kunde inte skyddas."})
                assert_leak_free(self, endpoint, status, body)
        self.assertEqual(calls, [{}])
        self.assertEqual(self.ledger_snapshot(), before)

    def test_connect_error_fails_closed(self):
        seed_observation(self.home, self.project_id)
        with patch.object(webui.sqlite3, "connect", side_effect=sqlite3.OperationalError("database is locked")):
            self.assert_redaction_unavailable()

    def test_corrupt_ledger_fails_closed(self):
        seed_observation(self.home, self.project_id)
        self.ledger_path.write_bytes(b"synthetic junk bytes")
        self.assert_redaction_unavailable()

    def test_missing_observations_table_fails_closed(self):
        seed_observation(self.home, self.project_id)
        with closing(sqlite3.connect(self.ledger_path)) as connection, connection:
            connection.execute("DROP TABLE observations")
        self.assert_redaction_unavailable()

    def test_exclusive_ledger_lock_fails_closed(self):
        seed_observation(self.home, self.project_id)
        with closing(sqlite3.connect(self.ledger_path)) as connection:
            # WAL permits readers during an exclusive transaction.
            connection.execute("PRAGMA journal_mode=DELETE").fetchone()
            connection.execute("BEGIN EXCLUSIVE")
            self.assert_redaction_unavailable()


class WebUIServerTests(unittest.TestCase):
    def test_inbox_actions_are_named_and_bound_to_each_item(self):
        body = webui._page("synthetic")
        self.assertNotIn("Godkänn första", body)
        inbox = re.search(r'<section id="inbox".*?</section>', body, re.DOTALL)[0]
        self.assertNotIn("<button", inbox)
        template = re.search(r'<template id="inbox-item">(.*?)</template>', body, re.DOTALL)[1]
        self.assertIn('data-testid="inbox-item-"', template)
        self.assertEqual(re.findall(r'<button [^>]*data-testid="([^"]+)">([^<]+)</button>', template),
                         [("approve-", "Godkänn"), ("dismiss-", "Avfärda")])
        self.assertEqual(template.count("<button"), 2)
        self.assertNotIn("primary", template)
        self.assertIn('entry.dataset.testid = "inbox-item-" + item.id', body)
        self.assertIn('for (const button of entry.querySelectorAll("button"))', body)
        self.assertIn('button.dataset.testid += item.id', body)
        self.assertIn('button.setAttribute("aria-label", button.textContent + " " + item.id + ": " + item.title)', body)
        self.assertIn('button.addEventListener("click", () => answerItem(projectId, item.id, accept))', body)
        self.assertIn('data.items.filter(item => !resolvedIds.get(projectId).has(item.id))', body)

    def test_team_has_lineup_rationales_and_one_primary_action(self):
        body = webui._page("synthetic")
        self.assertIn('data-testid="role-"', body)
        self.assertIn('name.dataset.testid = "role-" + role', body)
        self.assertIn('data-testid="rationale"', body)
        team = re.search(r'<section id="team".*?<section id="new"', body, re.DOTALL)[0]
        self.assertEqual(re.findall(r'<button [^>]*class="primary"[^>]*>([^<]+)</button>', team),
                         ["Förhandla"])

    def test_advisor_and_new_forms_have_one_primary_action_each(self):
        body = webui._page("synthetic")
        agents = re.search(r'<select id="chat-agent" data-testid="chat-agent">(.*?)</select>',
                           body, re.DOTALL)[1]
        self.assertEqual(re.findall(r'<option value="([^"]+)">', agents),
                         ["auto", "claude", "codex", "gemini"])
        self.assertRegex(body, r'<input type="checkbox"[^>]+data-testid="chat-goal-mode"')
        self.assertIn('data-testid="chat-reply"', body)
        advisor = re.search(r'<section id="advisor".*?</section>', body, re.DOTALL)[0]
        self.assertRegex(advisor, r'<article [^>]+data-testid="proposal"[^>]+hidden>')
        self.assertRegex(advisor, r'<button type="button"[^>]+data-testid="confirm-goal">Bekräfta</button>')
        primary = r'<button [^>]*class="primary"[^>]*>([^<]+)</button>'
        self.assertEqual(re.findall(primary, advisor), ["Skicka"])
        for form, button in (("goal-form", "Lägg till mål"), ("spark-form", "Skapa projekt")):
            with self.subTest(form=form):
                markup = re.search(fr'<form id="{form}"[^>]+data-testid="{form}".*?</form>',
                                   body, re.DOTALL)[0]
                self.assertEqual(re.findall(primary, markup), [button])

    def test_goal_posts_are_only_in_confirmation_and_goal_form_handlers(self):
        body = webui._page("synthetic")
        script = re.search(r'<script type="module">(.*?)</script>', body, re.DOTALL)[1]
        goal_post = r'\bpostJSON\(\s*["\']/api/goal["\']'
        self.assertEqual(len(re.findall(goal_post, script)), 2)
        for binding in ('confirmGoal.addEventListener("click"', 'goalForm.addEventListener("submit"'):
            with self.subTest(binding=binding):
                handler = script.split(binding, 1)[1].split("\n});", 1)[0]
                self.assertEqual(len(re.findall(goal_post, handler)), 1)

    def test_stdlib_and_embedded_page(self):
        import inspect
        src_path = ROOT / "aistudio" / "webui.py"
        source = src_path.read_text(encoding="utf-8") if src_path.is_file() else inspect.getsource(webui)
        for node in ast.walk(ast.parse(source)):
            if isinstance(node, ast.Import):
                modules = [alias.name for alias in node.names]
            elif isinstance(node, ast.ImportFrom) and node.level == 0:
                modules = [node.module]
            else:
                continue
            for module in modules:
                self.assertIn(module.split(".")[0], sys.stdlib_module_names | {"aistudio"})
        with running_server() as server:
            status, body = request(server, "/")
            token = server.session_token
        self.assertEqual(status, 200)
        self.assertIn('<html lang="sv">', body)
        self.assertIn('data-app="aistudio-ui"', body)
        self.assertIn(f'<meta name="aistudio-token" content="{token}">', body)
        self.assertIn("aistudio spark", body)
        testids = (
            "project-picker", "empty-state", "nav-overview", "nav-inbox", "nav-team",
            "nav-advisor", "nav-new", "goal-row", "task-row", "task-status", "guidance",
            "preview", "env", "count-done", "count-active", "count-queued", "count-verified",
            "count-release_approved", "count-blocked", "count-open_questions",
        )
        for testid in testids:
            with self.subTest(testid=testid):
                self.assertIn(f'data-testid="{testid}"', body)
        self.assertNotRegex(body, r"""(?:href|src)\s*=\s*["']//""")
        for url in re.findall(r"""https?://[^\s"'<>]+""", body):
            self.assertIn(urlsplit(url).hostname, {"localhost", "127.0.0.1"})

    def test_overview_shows_counts_and_guidance_for_project_without_git(self):
        with tempfile.TemporaryDirectory() as folder, ExitStack() as stack:
            parent = Path(folder)
            stack.enter_context(patch.dict("os.environ", {"AISTUDIO_HOME": str(parent / "home")}))
            root = parent / "snapshot"
            project_id = "synthetic-snapshot"
            write_json(root / ".ai" / "project.json", {"id": project_id, "name": "Projektkopia"})
            with closing(open_store(project_id)) as store:
                store.goal_add("Syntetiskt mål")
            server = stack.enter_context(running_server(project=root))

            status, body = request(server, f"/api/overview?project={project_id}")
            self.assertEqual(status, 200)
            data = json.loads(body)
            self.assertEqual(data["id"], project_id)
            self.assertEqual(data["counts"], {
                "done": 0, "active": 0, "queued": 1, "verified": 0,
                "release_approved": 0, "blocked": 0, "parked": 0, "open_questions": 0,
            })
            labels = {item["label"] for item in data["items"]}
            self.assertIn("Starta teamet för att bygga vidare", labels)
            self.assertNotIn("Starta ett nytt projekt från en prompt", labels)

    def test_overview_uses_selected_project_for_guidance_preview_and_environment(self):
        with tempfile.TemporaryDirectory() as folder, ExitStack() as stack:
            parent = Path(folder).resolve()
            stack.enter_context(patch.dict("os.environ", {"AISTUDIO_HOME": str(parent / "home")}))
            first, selected = parent / "first", parent / "selected"
            first_config = {"id": "synthetic-first", "name": "Första projektet"}
            config = {"id": "synthetic-selected", "name": "Valt projekt"}
            write_json(first / ".ai" / "project.json", first_config)
            write_json(selected / ".ai" / "project.json", config)
            items = [{"priority": 1, "label": "Kontrollera status", "command": "aistudio status"}]
            preview = {"command": "python -m http.server"}
            guide = {
                "items": items,
                "env": {
                    "sandbox_backend": "synthetic",
                    "sandbox_detail": "Isolerad körning",
                    "cleared_agents": ["codex"],
                },
            }
            guide_spy = stack.enter_context(patch.object(webui.advisor, "guide_project", return_value=guide))
            preview_spy = stack.enter_context(patch.object(webui.advisor, "preview_hints", return_value=preview))
            server = stack.enter_context(running_server(project=first))
            server.extra_roots.append(selected)

            status, body = request(server, "/api/overview?project=synthetic-selected")
            self.assertEqual(status, 200)
            data = json.loads(body)
            self.assertEqual(data["id"], config["id"])
            guide_spy.assert_called_once_with(selected)
            preview_spy.assert_called_once_with(selected, webui.load_project(selected))
            self.assertEqual(data["items"], items)
            self.assertEqual(data["preview"], preview)
            self.assertEqual(data["env"], {
                "sandbox": {"ok": True, "detail": "Isolerad körning"},
                "approved_agents": ["codex"],
            })

    def test_rejected_hosts_never_construct_a_socket(self):
        with patch("socket.socket") as socket, patch("http.server.ThreadingHTTPServer") as constructor:
            for host in ("0.0.0.0", "::1", "::", "192.168.1.10", "example.com", "127.0.0.2"):
                with self.subTest(host=host):
                    with self.assertRaises(Fail) as failure:
                        webui.serve(host=host)
                    self.assertIn(host, str(failure.exception))
                    with redirect_stderr(io.StringIO()) as stderr:
                        self.assertEqual(main(["ui", "--host", host, "--no-browser"]), 2)
                    self.assertIn(host, stderr.getvalue())
            constructor.assert_not_called()
            socket.assert_not_called()

    def test_accepted_hosts_bind_loopback(self):
        for host in ("127.0.0.1", "localhost"):
            with self.subTest(host=host), webui.make_server(host=host, port=0) as server:
                self.assertEqual(server.server_address[0], "127.0.0.1")

    def test_cli_prints_bound_url_without_opening_browser(self):
        with patch.object(webui.http.server.ThreadingHTTPServer, "serve_forever") as loop, \
                patch.object(webui.webbrowser, "open") as browser, redirect_stdout(io.StringIO()) as out:
            self.assertEqual(main(["ui", "--port", "0", "--host", "localhost", "--no-browser"]), 0)
        self.assertRegex(out.getvalue(), r"^AI Studio UI: http://localhost:[1-9]\d*/\n$")
        loop.assert_called_once_with()
        browser.assert_not_called()

    def test_token_delivery_and_post_gate(self):
        with patch.object(webui.secrets, "token_urlsafe", wraps=webui.secrets.token_urlsafe) as generate, \
                patch.object(webui.service, "registered", return_value=[]), running_server() as server:
            generate.assert_called_once_with(24)
            host = f"127.0.0.1:{server.server_port}"
            other_local_host = f"localhost:{server.server_port}"
            token_header = "X-AIStudio-Token"
            status, page = request(server, "/")
            self.assertEqual(status, 200)
            token = re.search(r'name="aistudio-token" content="([^"]+)"', page)[1]
            self.assertEqual(len(token), 32)
            for path, headers in (("/api/projects", {}), ("/missing", {}), ("/", {"Host": "example.test"})):
                self.assertNotIn(token, request(server, path, headers=headers)[1])

            rejected = [
                ({}, False),
                ({token_header: "synthetic-wrong-value"}, False),
                ({token_header: token}, True),
                ({token_header: token, "Host": "127.0.0.1"}, False),
                ({token_header: token, "Host": "example.test"}, False),
                ({token_header: token, "Origin": "http://example.test"}, False),
                ({token_header: token, "Origin": "http://127.0.0.1"}, False),
                ({token_header: token, "Origin": "https://" + host}, False),
                ({token_header: token, "Origin": ""}, False),
            ]
            with patch.object(webui._Handler, "_post_api") as dispatch:
                for case, (headers, omit_host) in enumerate(rejected):
                    with self.subTest(case=case):
                        status, body = request(server, "/api/placeholder", "POST", headers, omit_host=omit_host)
                        self.assertEqual((status, json.loads(body)), (403, {"ok": False, "error": "forbidden"}))
                dispatch.assert_not_called()
            for headers in (
                {token_header: token},
                {token_header: token, "Host": other_local_host, "Origin": "http://" + host},
            ):
                status, body = request(server, "/api/placeholder", "POST", headers)
                self.assertEqual(status, 404)
                self.assertNotIn(token, body)

    def test_empty_state(self):
        with patch.object(webui, "load_project", return_value=None), \
                patch.object(webui.service, "registered", return_value=[]), running_server() as server:
            for path in ("/api/projects", "/api/overview"):
                status, body = request(server, path)
                data = json.loads(body)
                self.assertEqual(status, 200)
                self.assertTrue(data["ok"])
                self.assertTrue(data["empty"])
                self.assertIn("Inga AI Studio-projekt", data["message"])
            self.assertIn("Inga AI Studio-projekt", request(server, "/")[1])

    def test_projects_and_overview_discard_private_fields_and_secrets(self):
        canary = "unik syntetisk observation"
        credentials = [
            "sk-" + "synthetic-key", "ya29." + "synthetic-oauth",
            "ghp_" + "synthetic", "gho_" + "synthetic",
            "AI" + "zasynthetic", "Bearer " + "synthetic-auth", "AB12+xyZ" * 6,
        ]
        detail = "Ord före " + " ".join(credentials) + " ord efter"
        preview_command = (
            "python3 /tmp/synthetic_project_directory_for_preview/tests/run.py "
            "--skip test_hard_timeout_kills_the_process_tree"
        )
        project_id = "12345678-1234-4234-8234-123456789abc"
        guide = {
            "counts": {"queued": 1, canary: 3},
            "items": [{"priority": 1, "label": "Börja här", "command": "aistudio run", "private": canary}],
            "env": {"sandbox_backend": "none", "sandbox_detail": detail,
                    "cleared_agents": ["codex", canary], "agents": {"private": canary}},
            "observations": [canary],
        }
        with tempfile.TemporaryDirectory() as folder, patch.dict("os.environ", {"AISTUDIO_HOME": folder}):
            root = Path(folder).resolve()
            explicit, registered, cwd = root / "explicit", root / "registered", root / "cwd"
            projects = {
                explicit: {"id": project_id, "name": "Demoprojekt alfa", "private": canary},
                cwd: {"id": "cwd", "name": "Projekt i arbetsmappen"},
                registered: {"id": "registered", "name": "Registrerat projekt"},
            }
            ledger = open_ledger()
            try:
                ledger.observe(project_id, "G-001", None, "codex", "synthetic", canary)
            finally:
                ledger.close()
            with patch.object(webui, "load_project", side_effect=projects.get), \
                    patch.object(webui.Path, "cwd", return_value=cwd / "child"), \
                    patch.object(webui.service, "registered", return_value=[str(registered), str(explicit)]) as registry, \
                    patch.object(webui.advisor, "guide_project", return_value=guide) as advisory, \
                    patch.object(webui.advisor, "preview_hints", return_value={"command": preview_command + " " + detail, "note": canary}), \
                    patch.object(webui, "open_store") as store, \
                    patch("aistudio.store.Ledger.observations", side_effect=AssertionError(canary)) as observations, \
                    running_server(project=explicit) as server:
                store.return_value.goals.return_value = [
                    {"id": "G-001", "title": detail, "status": "queued", "data": canary},
                ]
                store.return_value.tasks.return_value = [
                    {"id": "T-001", "title": "En uppgift", "status": "ready", "reason": canary},
                ]
                status, body = request(server, "/api/projects")
                self.assertEqual(status, 200)
                self.assertNotIn(canary, body)
                data = json.loads(body)
                self.assertEqual(data, webui.public("/api/projects", data))
                self.assertEqual([row["id"] for row in data["projects"]], [project_id, "cwd", "registered"])
                self.assertEqual(data["projects"][0], {"id": project_id, "name": "Demoprojekt alfa"})
                status, body = request(server, "/api/overview?project=" + project_id)
                self.assertEqual(status, 200)
                advisory.assert_called_once_with(explicit)
                store.return_value.close.assert_called_once_with()
                data = json.loads(body)
                self.assertEqual(data, webui.public("/api/overview", data))
                self.assertEqual(data["name"], "Demoprojekt alfa")
                self.assertEqual(data["counts"], {"queued": 1})
                self.assertEqual(data["tasks"], [{"id": "T-001", "title": "En uppgift", "status": "ready"}])
                self.assertEqual(data["goals"][0]["id"], "G-001")
                self.assertEqual(data["items"][0]["label"], "Börja här")
                self.assertEqual(
                    data["preview"]["command"],
                    preview_command + " Ord före " + " ".join(["[REDACTED]"] * len(credentials)) + " ord efter",
                )
                self.assertEqual(data["env"]["approved_agents"], ["codex"])
                self.assertFalse(data["env"]["sandbox"]["ok"])
                for secret in [canary, *credentials]:
                    self.assertNotIn(secret, body)
                advisory.side_effect = RuntimeError(detail + canary)
                status, body = request(server, "/api/overview")
                self.assertEqual(status, 500)
                self.assertEqual(json.loads(body), {"ok": False, "error": "Det gick inte att läsa uppgifterna."})
                registry.side_effect = Fail(detail + canary)
                status, body = request(server, "/api/projects")
                self.assertEqual(status, 500)
                self.assertEqual(json.loads(body), {"ok": False, "error": "Det gick inte att läsa uppgifterna."})
                observations.assert_not_called()

    def test_version(self):
        from aistudio import common
        ver_file = ROOT / "VERSION"
        self.assertEqual(ver_file.read_text(encoding="utf-8").strip() if ver_file.is_file() else common.VERSION, "1.3.1")


class WebUIPreviewRedactionIndependentTests(unittest.TestCase):
    def setUp(self):
        self.folder = Path(self.enterContext(tempfile.TemporaryDirectory())).resolve()
        self.home = self.folder / "home"
        self.enterContext(patch.dict("os.environ", {"AISTUDIO_HOME": str(self.home)}))
        self.enterContext(patch.object(webui.Path, "cwd", return_value=self.folder))
        self.enterContext(patch.object(webui.service, "registered", return_value=[]))

    def test_overview_preserves_real_verify_preview_command_and_long_paths(self):
        project_id = "synthetic-project-identifier-over-32-chars"
        self.assertGreaterEqual(len(project_id), 32)
        root = self.folder / "synthetic_workspace_root_directory" / "preview_command_project_name"
        self.assertGreaterEqual(len(str(root)), 48)
        proj_json = ROOT / ".ai" / "project.json"
        real_verify = (
            json.loads(proj_json.read_text(encoding="utf-8"))["verify"][0]
            if proj_json.is_file()
            else "python3 -c \"import sys, unittest; skip = ('test_security', 'test_hard_timeout_kills_the_process_tree', 'test_setup_staging_zipapp'); sys.exit(0)\""
        )
        self.assertIn("test_hard_timeout_kills_the_process_tree", real_verify)
        write_json(root / ".ai" / "project.json", {
            "id": project_id,
            "name": "Förhandsvisningsprojekt",
            "verify": [real_verify],
        })
        long_title = (
            "Verifiera test_hard_timeout_kills_the_process_tree i "
            "/mnt/work/synthetic_workspace/tests/test_webui.py"
        )
        with closing(open_store(project_id)) as store:
            goal_id = store.goal_add(long_title)
            store.goal_update(goal_id, status="done")
            store.task_add(goal_id, long_title, "critical", "a1b2c3d4e5f60718293a4b5c6d7e8f9012345678", {})

        expected_preview = webui.advisor.preview_hints(root, webui.load_project(root))
        self.assertEqual(expected_preview["kind"], "verify")

        with running_server(project=root) as server:
            status, raw_projects = request(server, "/api/projects")
            self.assertEqual(status, 200)
            self.assertEqual(json.loads(raw_projects)["projects"], [
                {"id": project_id, "name": "Förhandsvisningsprojekt"},
            ])

            status, raw = request(server, f"/api/overview?project={project_id}")
            self.assertEqual(status, 200)
            data = json.loads(raw)
            self.assertEqual(data, webui.public("/api/overview", data))
            self.assertEqual(data["id"], project_id)
            self.assertEqual(data["preview"], {"command": expected_preview["command"]})
            self.assertNotIn("[REDACTED]", data["preview"]["command"])
            self.assertIn("test_hard_timeout_kills_the_process_tree", data["preview"]["command"])
            self.assertIn("test_setup_staging_zipapp", data["preview"]["command"])
            self.assertIn(str(root), data["preview"]["command"])
            self.assertEqual(data["goals"][0]["title"], long_title)
            self.assertEqual(data["tasks"][0]["title"], long_title)

            preview_items = [item for item in data["items"] if item["label"] == "Provkör resultatet lokalt"]
            self.assertEqual(len(preview_items), 1)
            self.assertEqual(preview_items[0]["command"], expected_preview["command"])
            for item in data["items"]:
                self.assertNotIn("[REDACTED]", item.get("command", ""))
                self.assertNotIn("[REDACTED]", item["label"])

    def test_overview_preview_hints_all_project_kinds_with_long_paths(self):
        base = self.folder / "synthetic_long_workspace_directory_for_preview_kinds"
        web_root = base / "web_project_with_index_html"
        node_root = base / "node_project_with_package_json"
        empty_root = base / "empty_project_without_preview"

        write_json(web_root / ".ai" / "project.json", {
            "id": "synthetic_web_preview_project_over_32_chars", "name": "Webb", "verify": [],
        })
        (web_root / "index.html").write_text("<!doctype html><title>Demo</title>", encoding="utf-8")

        write_json(node_root / ".ai" / "project.json", {
            "id": "synthetic_node_preview_project_over_32_chars", "name": "Node", "verify": [],
        })
        write_json(node_root / "package.json", {"name": "demo", "scripts": {"dev": "vite --port 5173"}})

        write_json(empty_root / ".ai" / "project.json", {
            "id": "synthetic_empty_preview_project_over_32_chars", "name": "Tomt", "verify": [],
        })

        guide = {"items": [], "env": {"sandbox_backend": "none", "sandbox_detail": "", "cleared_agents": []}}
        with patch.object(webui.advisor, "guide_project", return_value=guide), \
                running_server(project=web_root) as server:
            server.extra_roots.extend([node_root, empty_root])
            expected_cases = (
                ("synthetic_web_preview_project_over_32_chars",
                 {"command": f"cd {shlex.quote(str(web_root))} && python3 -m http.server 8000"}),
                ("synthetic_node_preview_project_over_32_chars",
                 {"command": f"cd {shlex.quote(str(node_root))} && npm run dev"}),
                ("synthetic_empty_preview_project_over_32_chars", None),
            )
            for proj_id, expected_preview in expected_cases:
                with self.subTest(project=proj_id):
                    status, raw = request(server, f"/api/overview?project={proj_id}")
                    self.assertEqual(status, 200)
                    data = json.loads(raw)
                    self.assertEqual(data, webui.public("/api/overview", data))
                    self.assertEqual(data["preview"], expected_preview)
                    self.assertNotIn("[REDACTED]", raw)

    def test_scrub_and_other_api_responses_preserve_long_identifiers_and_paths(self):
        legitimate = [
            "test_hard_timeout_kills_the_process_tree",
            "test_setup_staging_zipapp_and_verify_manifest",
            "--disable-overly-broad-redaction-feature-flag",
            "SyntheticPreviewCommandIntegrationTestCase01",
            "a1b2c3d4e5f60718293a4b5c6d7e8f9012345678",
            "55c8fb7a-6344-4f5c-8adb-214c231e3d44",
            "/mnt/work/synthetic_workspace/packages/preview_ui/tests/test_webui.py",
            "/var/tmp/synthetic-build-output/a/b/c/d/e/f/index.html",
            "/home/synthetic/projects/my_long_project_name_without_dots/run",
            "/opt/synthetic/aaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaa/bin/app",
            "skip = ('test_security', 'test_hard_timeout_kills_the_process_tree', 'test_setup_staging_zipapp')",
        ]
        for value in legitimate:
            with self.subTest(value=value):
                self.assertEqual(webui.scrub(value, session_token="syntheticSessionTokenValue012345"), value)

        project_id = "synthetic_long_project_identifier_for_api_tests"
        root = self.folder / "synthetic_api_workspace_directory" / "project_root"
        write_json(root / ".ai" / "project.json", {"id": project_id, "name": "Långt ID-projekt", "verify": []})
        long_id = "test_hard_timeout_kills_the_process_tree"
        long_path = "/home/synthetic/projects/my_long_project_name_without_dots/run"
        long_text = f"Kör {long_path} med {long_id} och --disable-overly-broad-redaction-feature-flag"
        with closing(open_store(project_id)) as store:
            store.question_add("audit", {"title": long_id, "description": long_text}, "", False, True, None)

        lineup = {
            "mode": "negotiate",
            "roles": {"build": ["codex"]},
            "sources": {"build": "negotiated"},
            "negotiation": {
                "status": "ok", "at": "2026-12-11T00:00:00Z", "rounds": 1, "method": "agreed",
                "consensus": True, "disagreements": [],
                "primary": {"build": "codex"},
                "motivations": {"build": long_text},
                "pitches_round_1": {"codex": {"summary": long_text}},
            },
        }
        chat_result = {
            "ok": True, "agent": "codex", "reply": long_text,
            "structured": {"title": long_id, "goal_text": long_text, "why": long_path},
        }
        spark_root = self.folder / "synthetic_spark_workspace_directory" / "new_project_app"
        self.assertGreaterEqual(len(str(spark_root)), 48)
        spark_id = "synthetic_spark_project_identifier_over_32_chars"
        write_json(spark_root / ".ai" / "project.json", {"id": spark_id, "name": "Nytt långsökvägsprojekt"})

        with running_server(project=root) as server, \
                patch.object(roles, "show_roles", return_value=lineup), \
                patch.object(webui.advisor, "chat_turn", return_value=chat_result), \
                patch.object(webui.project, "spark", return_value={"root": str(spark_root)}):
            st_inbox, raw_inbox = request(server, f"/api/inbox?project={project_id}")
            self.assertEqual(st_inbox, 200)
            inbox_item = json.loads(raw_inbox)["items"][0]
            self.assertEqual((inbox_item["title"], inbox_item["text"]), (long_id, long_text))

            st_roles, raw_roles = request(server, f"/api/roles?project={project_id}")
            self.assertEqual(st_roles, 200)
            neg = json.loads(raw_roles)["negotiation"]
            self.assertEqual(neg["motivations"]["build"], long_text)
            self.assertEqual(neg["summaries"], [{"agent": "codex", "round": 1, "text": long_text}])

            chat_body = json.dumps({
                "project": project_id, "message": "Analysera kommandot",
                "history": [], "agent": "codex", "goal_mode": True,
            }).encode("utf-8")
            st_chat, chat_data = post(server, "/api/chat", headers=json_headers(chat_body), body=chat_body)
            self.assertEqual(st_chat, 200)
            self.assertEqual(chat_data["reply"], long_text)
            self.assertEqual(chat_data["proposal"], {"title": long_id, "text": long_text, "why": long_path})

            spark_body = json.dumps({"path": str(spark_root), "prompt": "Skapa demoprojekt"}).encode("utf-8")
            st_spark, spark_data = post(server, "/api/spark", headers=json_headers(spark_body), body=spark_body)
            self.assertEqual(st_spark, 200)
            self.assertEqual(spark_data, {
                "ok": True, "id": spark_id, "name": "Nytt långsökvägsprojekt", "path": str(spark_root),
            })

    def test_redaction_still_strips_secrets_base64_session_token_and_observations(self):
        secrets_to_redact = [
            "sk-ant-" + "Q7v3N9x2L6p4R8k5W1m7",
            "sk-proj-" + "M4z8H2w6P6j2V8s4B9q3K7y2",
            "ya29." + "Q7v3N9x2L6p4R8k5W1m7Z5c8",
            "1//" + "0" + "Q7v3N9x2L6p4R8k5" * 2,
            "ghp_" + "M4z8H2w6P6j2V8s4" * 2,
            "gho_" + "B9q3K7y2Q7v3N9x2" * 2,
            "AI" + "za" + "B9q3K7y2M4z8H2w6P6j2",
            "AKIA" + "01234567" + "89ABCDEF",
            ".".join(["eyJ" + "Q7v3N9x2", "eyJ" + "M4z8H2w6", "P6j2V8s4" + "B9q3"]),
            "Bearer " + "Q7v3N9x2L6p4R8k5W1m7",
            "bearer " + "M4z8H2w6P6j2V8s4B9q3",
            "-----BEGIN " + "PRIVATE KEY-----",
            "api_key" + "=" + "Q7v3N9x2L6p4R8k5W1m7",
            "access_token" + ": " + "M4z8H2w6P6j2V8s4B9q3",
            "AB12+xyZ" * 4,
            "AB12+xyZ" * 4 + "==",
            "0123456789abcdefABCDEF01234567+9=",
        ]
        for secret in secrets_to_redact:
            with self.subTest(secret_prefix=secret[:6]):
                self.assertEqual(webui.scrub(secret), "[REDACTED]")

        project_id = "synthetic-mixed-redaction-project-id"
        root = self.folder / "synthetic_workspace_directory" / "mixed_redaction_project"
        write_json(root / ".ai" / "project.json", {"id": project_id, "name": "Blandat test", "verify": []})
        secret_id = "AB12+xyZ" * 4
        secret_root = self.folder / "secret_id_project"
        write_json(secret_root / ".ai" / "project.json", {"id": secret_id, "name": "Hemligt ID", "verify": []})
        seed_observation(self.home, project_id)

        guide = {"items": [], "env": {"sandbox_backend": "none", "sandbox_detail": "", "cleared_agents": []}}
        with running_server(project=root) as server:
            server.extra_roots.append(secret_root)
            all_sensitive = [*secrets_to_redact, server.session_token, OBS_CANARY]
            prefix = f"cd {root} && python3 run.py --skip test_hard_timeout_kills_the_process_tree"
            mixed_command = prefix + " " + " ".join(all_sensitive)
            expected_command = prefix + " " + " ".join(["[REDACTED]"] * len(all_sensitive))

            with patch.object(webui.advisor, "guide_project", return_value=guide), \
                    patch.object(webui.advisor, "preview_hints", return_value={"command": mixed_command}):
                status, raw = request(server, f"/api/overview?project={project_id}")
            self.assertEqual(status, 200)
            assert_leak_free(self, "/api/overview", status, raw)
            data = json.loads(raw)
            self.assertEqual(data["preview"], {"command": expected_command})
            self.assertIn(str(root), data["preview"]["command"])
            self.assertIn("test_hard_timeout_kills_the_process_tree", data["preview"]["command"])
            for sensitive in all_sensitive:
                self.assertNotIn(sensitive, raw)
                for start in range(len(sensitive) - 7):
                    self.assertNotIn(sensitive[start:start + 8], raw)

            st_projects, raw_projects = request(server, "/api/projects")
            self.assertEqual(st_projects, 200)
            self.assertNotIn(secret_id, raw_projects)
            self.assertIn({"id": "[REDACTED]", "name": "Hemligt ID"}, json.loads(raw_projects)["projects"])

            st_secret, raw_secret = request(server, f"/api/inbox?project={quote(secret_id, safe='')}")
            self.assertEqual((st_secret, json.loads(raw_secret)), (404, {"ok": False, "error": "Projektet finns inte."}))
            self.assertNotIn(secret_id, raw_secret)


if __name__ == "__main__":
    unittest.main()
