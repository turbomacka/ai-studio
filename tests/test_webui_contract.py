"""Independent contract and requirement tests for T-002 (local web UI core)."""
from __future__ import annotations

import http.server, io, json, os, re, secrets, tempfile, threading, unittest
from contextlib import contextmanager, redirect_stdout
from http.client import HTTPConnection
from pathlib import Path
from unittest.mock import patch
from urllib.parse import urlsplit

from aistudio import advisor, common, gitx, sandbox, webui
from aistudio.__main__ import main
from aistudio.common import Fail, write_json
from aistudio.conductor import open_ledger, open_store

ROOT = Path(__file__).resolve().parents[1]


@contextmanager
def _server(**kwargs):
    with webui.make_server(port=0, **kwargs) as srv:
        t = threading.Thread(target=srv.serve_forever, daemon=True)
        t.start()
        try:
            yield srv
        finally:
            srv.shutdown()
            t.join(timeout=5)


def _send(srv, path, method="GET", headers=None, *, body=b"", omit_host=False):
    pairs = list(headers.items()) if isinstance(headers, dict) else list(headers or [])
    conn = HTTPConnection("127.0.0.1", srv.server_port, timeout=5)
    try:
        conn.putrequest(method, path, skip_host=omit_host or any(k.lower() == "host" for k, _ in pairs))
        if body and not any(k.lower() == "content-length" for k, _ in pairs):
            conn.putheader("Content-Length", str(len(body)))
        for k, v in pairs:
            conn.putheader(k, v)
        conn.endheaders(body or None)
        r = conn.getresponse()
        return r.status, r.headers, r.read().decode("utf-8")
    finally:
        conn.close()


def _token(page: str) -> str:
    m = re.search(r'name="aistudio-token" content="([^"]+)"', page)
    assert m is not None
    return m.group(1)


def _init_project(root: Path, pid: str, name: str, *, with_index: bool = False):
    root.mkdir(parents=True, exist_ok=True)
    gitx.git(["init", "-b", "main"], root)
    write_json(root / ".ai" / "project.json", {"id": pid, "name": name, "verify": []})
    if with_index:
        (root / "index.html").write_text("<!doctype html><title>Demo</title>\n", encoding="utf-8")
    gitx.git(["add", "."], root)
    gitx.git(["commit", "-m", "Synthetic init"], root)


def _secrets():
    return [
        "sk-" + "ant-" + "A" * 20, "sk-" + "proj-" + "B" * 24, "sk-" + "plain-" + "C" * 16,
        "ya29" + "." + "D" * 24, "ghp" + "_" + "E" * 34, "gho" + "_" + "F" * 34,
        "AI" + "za" + "G" * 28, "Bearer " + "H" * 24, "bearer " + "J" * 24, "Ab12+Cd34/Ef56" * 3 + "==",
    ]


class WebUIContractTests(unittest.TestCase):
    def _check_allowlist(self, schema, value, path="$"):
        if isinstance(schema, dict):
            if value is None:
                return
            self.assertIsInstance(value, dict, path)
            self.assertLessEqual(set(value), set(schema), f"{path}: {set(value) - set(schema)}")
            for k, v in value.items():
                self._check_allowlist(schema[k], v, f"{path}.{k}")
        elif isinstance(schema, list):
            self.assertIsInstance(value, list, path)
            for i, item in enumerate(value):
                self._check_allowlist(schema[0], item, f"{path}[{i}]")
        elif isinstance(schema, type):
            self.assertIs(type(value), schema, path)

    def test_c1_c2_c11_server_hosts_cli_and_version(self):
        with _server() as srv:
            self.assertIsInstance(srv, http.server.ThreadingHTTPServer)
            st, hdrs, body = _send(srv, "/")
        self.assertEqual((st, (hdrs.get("Content-Type") or "").startswith("text/html")), (200, True))
        self.assertIn("no-store", hdrs.get("Cache-Control") or "")
        self.assertTrue('<html lang="sv">' in body and 'data-app="aistudio-ui"' in body)
        self.assertIsNone(re.search(r"""(?:href|src)\s*=\s*["']//""", body, re.IGNORECASE))
        for url in re.findall(r"""https?://[^\s"'<>]+""", body):
            self.assertIn(urlsplit(url).hostname, {"127.0.0.1", "localhost"})

        bad_hosts = ("0.0.0.0", "::1", "::", "[::1]", "127.0.0.2", "192.168.1.10",
                     "example.com", "localhost.evil.test", "LOCALHOST", "127.0.0.1 ", "")
        with patch("socket.socket") as sock, patch("http.server.ThreadingHTTPServer") as srv_cls:
            for host in bad_hosts:
                with self.subTest(host=host), self.assertRaises(Fail) as exc:
                    webui.make_server(host=host, port=0)
                if host.strip():
                    self.assertIn(host, str(exc.exception))
            sock.assert_not_called()
            srv_cls.assert_not_called()

        ver_file = ROOT / "VERSION"
        ver_txt = ver_file.read_text(encoding="utf-8").strip() if ver_file.is_file() else common.VERSION
        self.assertEqual((ver_txt, common.VERSION), ("1.2.1", "1.2.1"))
        with redirect_stdout(io.StringIO()) as vout, self.assertRaises(SystemExit) as ex:
            main(["--version"])
        self.assertEqual((ex.exception.code, "1.2.1" in vout.getvalue()), (0, True))
        with patch.object(webui, "serve") as serve_mock:
            self.assertEqual(main(["ui", "--no-browser"]), 0)
            serve_mock.assert_called_once_with(project=None, host="127.0.0.1", port=8765, open_browser=False)
        with patch.object(webui, "serve") as serve_mock:
            self.assertEqual(main(["ui", "--project", "/tmp/d", "--host", "localhost", "--port", "8777"]), 0)
            serve_mock.assert_called_once_with(project="/tmp/d", host="localhost", port=8777, open_browser=True)
        with patch.object(http.server.ThreadingHTTPServer, "serve_forever", side_effect=KeyboardInterrupt), \
                patch.object(webui.webbrowser, "open") as browser_open, redirect_stdout(io.StringIO()) as obuf:
            webui.serve(host="127.0.0.1", port=0, open_browser=True)
        printed = obuf.getvalue().strip()
        self.assertRegex(printed, r"^AI Studio UI: http://127\.0\.0\.1:[1-9]\d*/$")
        browser_open.assert_called_once_with(printed.split("AI Studio UI: ", 1)[1])

    def test_c3_post_gate_foreign_token_headers_and_zero_side_effects(self):
        with tempfile.TemporaryDirectory() as tmp:
            base, pid = Path(tmp), "11111111-2222-4333-8444-555555555555"
            proj, studio_home = base / "proj", base / "home"
            _init_project(proj, pid, "Säkerhetsprojekt")
            with patch.dict(os.environ, {"AISTUDIO_HOME": str(studio_home)}):
                st = open_store(pid)
                try:
                    st.goal_add("Ursprungligt mål")
                finally:
                    st.close()
                db, cfg = studio_home / "projects" / pid / "state.db", proj / ".ai" / "project.json"
                before = (db.read_bytes(), cfg.read_bytes())
                with _server(project=proj) as srv_a, _server(project=proj) as srv_b:
                    tok_a, tok_b = _token(_send(srv_a, "/")[2]), _token(_send(srv_b, "/")[2])
                    self.assertNotEqual(tok_a, tok_b)
                    p, bp = srv_a.server_port, (srv_a.server_port + 1 if srv_a.server_port < 65535 else 8764)
                    lip, lname, body = f"127.0.0.1:{p}", f"localhost:{p}", b'{"text":"blocked"}'
                    bad = [
                        ({}, False), ({"X-AIStudio-Token": "wrong"}, False), ({"X-AIStudio-Token": tok_b}, False),
                        ([("X-AIStudio-Token", tok_a), ("X-AIStudio-Token", "x")], False), ({"X-AIStudio-Token": tok_a}, True),
                        ({"X-AIStudio-Token": tok_a, "Host": f"evil.example:{p}"}, False),
                        ({"X-AIStudio-Token": tok_a, "Host": f"127.0.0.1:{bp}"}, False),
                        ({"X-AIStudio-Token": tok_a, "Host": f"127.0.0.2:{p}"}, False),
                        ({"X-AIStudio-Token": tok_a, "Host": f"[::1]:{p}"}, False),
                        ([("X-AIStudio-Token", tok_a), ("Host", lip), ("Host", "evil.example")], False),
                        ({"X-AIStudio-Token": tok_a, "Origin": "http://evil.example"}, False),
                        ({"X-AIStudio-Token": tok_a, "Origin": f"http://localhost:{bp}"}, False),
                        ({"X-AIStudio-Token": tok_a, "Origin": f"https://{lip}"}, False),
                        ({"X-AIStudio-Token": tok_a, "Origin": "null"}, False),
                        ({"X-AIStudio-Token": tok_a, "Origin": f"http://{lip}/"}, False),
                        ([("X-AIStudio-Token", tok_a), ("Origin", f"http://{lip}"), ("Origin", "http://evil.example")], False),
                    ]
                    with patch.object(webui.secrets, "compare_digest", wraps=secrets.compare_digest) as spy:
                        for i, (hdrs, omit) in enumerate(bad):
                            with self.subTest(i=i):
                                code, _, txt = _send(srv_a, "/api/placeholder", "POST", hdrs, body=body, omit_host=omit)
                                self.assertEqual((code, json.loads(txt), tok_a in txt), (403, {"ok": False, "error": "forbidden"}, False))
                        self.assertGreater(spy.call_count, 0)
                    self.assertEqual((db.read_bytes(), cfg.read_bytes()), before)
                    for hdrs in ({"X-AIStudio-Token": tok_a, "Host": lip},
                                 {"X-AIStudio-Token": tok_a, "Host": lip, "Origin": f"http://{lip}"},
                                 {"X-AIStudio-Token": tok_a, "Host": lname, "Origin": f"http://{lname}"}):
                        code, _, txt = _send(srv_a, "/api/placeholder", "POST", hdrs, body=body)
                        self.assertEqual((code, tok_a in txt), (404, False))
                    for gp in ("/api/projects", "/api/overview"):
                        code, _, txt = _send(srv_a, gp, headers={"Host": "evil.example"})
                        self.assertEqual((code, "Säkerhetsprojekt" in txt), (403, False))

    def test_c4_c9_real_projects_overview_scrub_and_error_redaction(self):
        self.assertTrue({"error", "/api/projects", "/api/overview"} <= set(webui.PUBLIC_FIELDS))
        uid, tok = "55c8fb7a-6344-4f5c-8adb-214c231e3d44", secrets.token_urlsafe(24)
        cleaned = webui.scrub({"t": " ".join([uid, tok, *_secrets()]), "c": "cd /tmp/app && python3 -m http.server 8000"}, tok)
        self.assertEqual((uid in cleaned["t"], cleaned["c"]), (True, "cd /tmp/app && python3 -m http.server 8000"))
        for secret in (tok, *_secrets()):
            self.assertNotIn(secret, cleaned["t"])

        canary, cred = "unik syntetisk observation 9821", _secrets()[0]
        with tempfile.TemporaryDirectory() as tmp:
            base = Path(tmp).resolve()
            shome, pa, pb, pcwd = base / "home", base / "pa", base / "pb", base / "pcwd"
            ids = ("aaaaaaaa-1111-4111-8111-111111111111", "bbbbbbbb-2222-4222-8222-222222222222", "cccccccc-3333-4333-8333-333333333333")
            _init_project(pa, ids[0], "Projekt Alfa", with_index=True)
            _init_project(pb, ids[1], "Projekt Beta")
            _init_project(pcwd, ids[2], "Projekt Arbetskatalog")
            (pcwd / "sub").mkdir()
            with patch.dict(os.environ, {"AISTUDIO_HOME": str(shome)}), \
                    patch.object(sandbox, "detect", return_value=("unshare", "Linux namespaces")), \
                    patch.object(Path, "cwd", return_value=pcwd / "sub"):
                write_json(shome / "config.json", {"mandate": {"codex": True, "claude": True, "gemini": False}})
                write_json(shome / "autostart.json", {"projects": [str(base / "saknas"), str(pb), str(pa)]})
                ledger = open_ledger()
                try:
                    for ag, ok in (("codex", True), ("claude", False), ("gemini", True)):
                        ledger.set_capability(ag, "1.0", "ok", ok, {})
                    ledger.observe(ids[0], "G-001", "T-001", "codex", "incident", f"{canary} {cred}")
                finally:
                    ledger.close()
                for pid, fn in ((ids[0], lambda s: s.task_update(s.task_add(s.goal_add(f"Mål Alfa {cred}", {"p": canary}),
                                "Uppgift Alfa", "critical", "sha", {"p": canary}), reason=canary)), (ids[1], lambda s: s.goal_add("Mål Beta"))):
                    st = open_store(pid)
                    try:
                        fn(st)
                    finally:
                        st.close()
                with patch("aistudio.store.Ledger.observations", side_effect=AssertionError("obs")) as obs_mock, _server(project=pa) as srv:
                    token = _token(_send(srv, "/")[2])
                    code, _, body = _send(srv, "/api/projects")
                    pdata = json.loads(body)
                    self._check_allowlist(webui.PUBLIC_FIELDS["/api/projects"], pdata)
                    self.assertEqual((code, [p["id"] for p in pdata["projects"]]), (200, [ids[0], ids[2], ids[1]]))

                    code, _, body = _send(srv, "/api/overview")
                    ov_a = json.loads(body)
                    self._check_allowlist(webui.PUBLIC_FIELDS["/api/overview"], ov_a)
                    self.assertEqual((code, ov_a["id"], ov_a["name"], ov_a["counts"]["queued"]), (200, ids[0], "Projekt Alfa", 1))
                    self.assertIn("[REDACTED]", ov_a["goals"][0]["title"])
                    self.assertEqual(ov_a["tasks"], [{"id": "T-001", "title": "Uppgift Alfa", "status": "todo"}])
                    self.assertTrue(ov_a["items"] and "http.server 8000" in ov_a["preview"]["command"])
                    self.assertEqual(ov_a["env"], {"sandbox": {"ok": True, "detail": "Linux namespaces"}, "approved_agents": ["codex"]})
                    for bad_val in (canary, cred, token):
                        self.assertNotIn(bad_val, body)

                    code, _, body = _send(srv, f"/api/overview?project={ids[1]}")
                    ov_b = json.loads(body)
                    self._check_allowlist(webui.PUBLIC_FIELDS["/api/overview"], ov_b)
                    self.assertEqual((code, ov_b["name"], ov_b["preview"], [g["title"] for g in ov_b["goals"]]), (200, "Projekt Beta", None, ["Mål Beta"]))

                    for bad_path in ("/api/overview?project=finns-inte", "/api/okand"):
                        code, _, body = _send(srv, bad_path)
                        self._check_allowlist(webui.PUBLIC_FIELDS["error"], json.loads(body))
                        self.assertEqual((code, "finns-inte" in body), (404, False))

                    with patch.object(advisor, "guide_project", side_effect=RuntimeError(f"{canary} {cred} {'z' * 500}")):
                        code, _, body = _send(srv, "/api/overview")
                    err = json.loads(body)
                    self.assertEqual((code, err["ok"], len(err["error"]) < 200), (500, False, True))
                    self._check_allowlist(webui.PUBLIC_FIELDS["error"], err)
                    for bad_val in (canary, cred, token, "RuntimeError", "zzzzzz"):
                        self.assertNotIn(bad_val, body)
                    obs_mock.assert_not_called()


if __name__ == "__main__":
    unittest.main()
