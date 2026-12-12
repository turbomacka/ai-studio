import io
import json
import os
import re
import select
import shutil
import socket
import subprocess
import sys
import tempfile
import threading
import time
import unittest
from contextlib import closing, contextmanager, redirect_stderr, redirect_stdout
from http.client import HTTPConnection
from pathlib import Path
from queue import Queue
from types import SimpleNamespace
from unittest.mock import Mock, patch

from aistudio import gitx, install, webui
from aistudio.__main__ import main
from aistudio.common import sha256_file, write_json
from aistudio.conductor import open_store


def _make_git_project(root: Path, project_id: str, name: str, goal_title: str) -> None:
    write_json(root / ".ai" / "project.json", {"id": project_id, "name": name})
    gitx.git(["init", "-b", "main"], root)
    gitx.git(["add", ".ai/project.json"], root)
    gitx.git(["commit", "-m", f"Initialize {project_id}"], root)
    with closing(open_store(project_id)) as store:
        store.goal_add(goal_title)


def _http_get(port: int, path: str, headers: dict | None = None) -> tuple[int, bytes]:
    with closing(HTTPConnection("127.0.0.1", port, timeout=10)) as conn:
        conn.request("GET", path, headers=headers or {})
        resp = conn.getresponse()
        return resp.status, resp.read()


class WebUICLIContractTests(unittest.TestCase):
    def setUp(self):
        directory = tempfile.TemporaryDirectory()
        self.addCleanup(directory.cleanup)
        self.tmp = Path(directory.name).resolve()
        home = self.tmp / "home"
        home.mkdir()
        env = patch.dict(os.environ, {
            "HOME": str(home),
            "AISTUDIO_HOME": str(self.tmp / "studio"),
            "AISTUDIO_BIN": str(self.tmp / "bin"),
        })
        env.start()
        self.addCleanup(env.stop)
        self.addCleanup(os.chdir, Path.cwd())
        self.project_a = self.tmp / "project-alpha"
        self.project_b = self.tmp / "project-beta"
        _make_git_project(self.project_a, "project-alpha", "Projekt Alfa", "Syntetiskt mål för Alfa")
        _make_git_project(self.project_b, "project-beta", "Projekt Beta", "Syntetiskt mål för Beta")
        os.chdir(self.project_a)

    def _run_fake_ui(self, *args, bound_port=None, serve_side_effect=None):
        recorded = []

        @contextmanager
        def fake_make_server(project, host, port):
            server = SimpleNamespace(
                project=project,
                host=host,
                port=port,
                server_port=port if bound_port is None else bound_port,
                serve_forever=Mock(side_effect=serve_side_effect),
                exited=False,
            )
            recorded.append(server)
            try:
                yield server
            finally:
                server.exited = True

        stdout = io.StringIO()
        with (
            patch.object(webui, "make_server", fake_make_server),
            patch.object(webui.webbrowser, "open") as browser_open,
            redirect_stdout(stdout),
        ):
            code = main(["ui", *args])
        self.assertEqual(len(recorded), 1)
        self.assertTrue(recorded[0].exited)
        recorded[0].serve_forever.assert_called_once_with()
        return code, recorded[0], stdout.getvalue(), browser_open

    @contextmanager
    def _running_real_ui(self, *args):
        events = Queue()
        real_make_server = webui.make_server

        def capture_server(*sargs, **skwargs):
            server = real_make_server(*sargs, **skwargs)
            real_serve_forever = server.serve_forever

            def serve_and_publish():
                events.put(("server", server))
                real_serve_forever()

            server.serve_forever = serve_and_publish
            return server

        def run_cli():
            try:
                events.put(("exit", main(["ui", *args])))
            except BaseException as exc:
                events.put(("error", exc))

        stdout = io.StringIO()
        thread = threading.Thread(target=run_cli, daemon=True)
        with (
            patch.object(webui, "make_server", capture_server),
            patch.object(webui.webbrowser, "open") as browser_open,
            redirect_stdout(stdout),
        ):
            thread.start()
            kind, payload = events.get(timeout=15)
            if kind != "server":
                thread.join(timeout=5)
                self.fail(f"aistudio ui did not start server ({kind}: {payload!r})")
            try:
                yield payload, browser_open, stdout
            finally:
                payload.shutdown()
                thread.join(timeout=5)
        self.assertFalse(thread.is_alive())
        self.assertEqual(events.get(timeout=5), ("exit", 0))

    def test_ui_default_host_port_url_and_single_browser_open(self):
        code, server, stdout, browser_open = self._run_fake_ui()
        self.assertEqual(code, 0)
        self.assertIsNone(server.project)
        self.assertEqual((server.host, server.port), ("127.0.0.1", 8765))
        expected_url = "http://127.0.0.1:8765/"
        self.assertIn(expected_url, stdout)
        browser_open.assert_called_once_with(expected_url)

    def test_ui_no_browser_prints_url_and_suppresses_launch(self):
        code, server, stdout, browser_open = self._run_fake_ui("--no-browser")
        self.assertEqual(code, 0)
        self.assertEqual((server.host, server.port), ("127.0.0.1", 8765))
        self.assertIn("http://127.0.0.1:8765/", stdout)
        browser_open.assert_not_called()

    def test_ui_custom_host_ephemeral_port_and_interrupt_handling(self):
        code, server, stdout, browser_open = self._run_fake_ui("--host", "localhost", "--port", "9042")
        self.assertEqual(code, 0)
        self.assertEqual((server.host, server.port), ("localhost", 9042))
        self.assertIn("http://localhost:9042/", stdout)
        browser_open.assert_called_once_with("http://localhost:9042/")

        code, server, stdout, browser_open = self._run_fake_ui("--port", "0", bound_port=43210)
        self.assertEqual(code, 0)
        self.assertEqual(server.port, 0)
        self.assertIn("http://127.0.0.1:43210/", stdout)
        self.assertNotIn(":0/", stdout)
        browser_open.assert_called_once_with("http://127.0.0.1:43210/")

        code, _, stdout, browser_open = self._run_fake_ui(
            "--no-browser", serve_side_effect=KeyboardInterrupt,
        )
        self.assertEqual(code, 0)
        self.assertIn("http://127.0.0.1:8765/", stdout)
        browser_open.assert_not_called()

    def test_ui_explicit_project_overrides_cwd_for_fake_and_real_server(self):
        code, server, _, browser_open = self._run_fake_ui("--project", str(self.project_b), "--no-browser")
        self.assertEqual(code, 0)
        self.assertEqual(Path(server.project).resolve(), self.project_b)
        browser_open.assert_not_called()

        with self._running_real_ui("--project", "../project-beta", "--no-browser", "--port", "0") as (
            server, browser_open, stdout,
        ):
            status, body = _http_get(server.server_port, "/api/overview")
            self.assertEqual(status, 200)
            overview = json.loads(body)
            self.assertTrue(overview["ok"])
            self.assertEqual((overview["id"], overview["name"]), ("project-beta", "Projekt Beta"))
            self.assertEqual([g["title"] for g in overview["goals"]], ["Syntetiskt mål för Beta"])

            status, body = _http_get(server.server_port, "/api/projects")
            self.assertEqual(status, 200)
            self.assertEqual([p["id"] for p in json.loads(body)["projects"]], ["project-beta", "project-alpha"])

            status, body = _http_get(server.server_port, "/api/overview?project=project-alpha")
            self.assertEqual(status, 200)
            self.assertEqual(json.loads(body)["id"], "project-alpha")
            browser_open.assert_not_called()
            self.assertIn(f"http://127.0.0.1:{server.server_port}/", stdout.getvalue())

    def test_ui_rejects_non_loopback_hosts_without_socket_or_browser(self):
        rejected = ("0.0.0.0", "::1", "::", "192.168.1.10", "example.com", "127.0.0.2")
        with (
            patch.object(socket, "socket") as sock,
            patch.object(webui.http.server, "ThreadingHTTPServer") as http_server,
            patch.object(webui.webbrowser, "open") as browser_open,
        ):
            for host in rejected:
                with self.subTest(host=host):
                    stdout, stderr = io.StringIO(), io.StringIO()
                    with redirect_stdout(stdout), redirect_stderr(stderr):
                        code = main(["ui", "--host", host])
                    self.assertNotEqual(code, 0)
                    self.assertEqual(stdout.getvalue(), "")
                    self.assertIn(host, stderr.getvalue())
                    self.assertIn("inte tillåten", stderr.getvalue())
            sock.assert_not_called()
            http_server.assert_not_called()
            browser_open.assert_not_called()

    def test_ui_accepts_localhost_and_enforces_host_header(self):
        with self._running_real_ui("--host", "localhost", "--port", "0", "--no-browser") as (
            server, browser_open, stdout,
        ):
            self.assertEqual(server.server_address[0], "127.0.0.1")
            status, body = _http_get(server.server_port, "/", {"Host": f"localhost:{server.server_port}"})
            self.assertEqual(status, 200)
            self.assertIn(b'data-app="aistudio-ui"', body)

            status, _ = _http_get(server.server_port, "/", {"Host": "evil.example"})
            self.assertEqual(status, 403)
            browser_open.assert_not_called()
            self.assertIn(f"http://localhost:{server.server_port}/", stdout.getvalue())


class IsolatedActivateRollbackContractTests(unittest.TestCase):
    def _wait_for_ui_port(self, process):
        deadline = time.monotonic() + 15
        output = bytearray()
        while (remaining := deadline - time.monotonic()) > 0:
            readable, _, _ = select.select([process.stdout], [], [], remaining)
            if not readable:
                break
            chunk = os.read(process.stdout.fileno(), 4096)
            if not chunk:
                break
            output.extend(chunk)
            match = re.search(rb"(?m)^AI Studio UI: http://127\.0\.0\.1:([1-9]\d*)/\n", output)
            if match:
                return int(match[1])
        stderr_tail = process.stderr.read().decode("utf-8", "replace") if process.poll() is not None else ""
        self.fail(
            f"Activated wrapper did not print loopback URL (rc={process.poll()}): "
            f"stdout={bytes(output)!r} stderr={stderr_tail!r}"
        )

    def test_isolated_activate_policy_gate_wrapper_ui_and_rollback(self):
        kit = install.source_root()
        if kit is None:
            self.skipTest("requires the source kit")
        self.assertEqual((kit / "VERSION").read_text(encoding="utf-8").strip(), "1.2.0")

        directory = tempfile.TemporaryDirectory()
        self.addCleanup(directory.cleanup)
        tmp = Path(directory.name).resolve()
        home, studio_home, bin_dir, outside = tmp / "home", tmp / "studio", tmp / "bin", tmp / "outside"
        home.mkdir()
        outside.mkdir()

        env = dict(os.environ, HOME=str(home), AISTUDIO_HOME=str(studio_home), AISTUDIO_BIN=str(bin_dir))
        env.pop("PYTHONPATH", None)
        env.pop("AISTUDIO_FAKEAGENT", None)
        wrapper_env = {k: v for k, v in env.items() if k != "AISTUDIO_HOME"}

        def run_cmd(argv, *, cwd, run_env=env, expect_ok=True):
            result = subprocess.run(argv, cwd=cwd, env=run_env, capture_output=True, text=True, timeout=60)
            if expect_ok:
                self.assertEqual(result.returncode, 0, f"{argv!r}\n{result.stdout}\n{result.stderr}")
            return result

        venv = tmp / "venv"
        run_cmd([sys.executable, "-I", "-m", "venv", "--without-pip", str(venv)], cwd=kit)
        python = venv / "bin" / "python"
        site_packages = Path(
            run_cmd([str(python), "-I", "-c", "import site; print(site.getsitepackages()[0])"], cwd=kit).stdout.strip()
        )
        site_packages.mkdir(parents=True, exist_ok=True)
        (site_packages / "aistudio-source.pth").write_text(f"{kit}\n", encoding="utf-8")

        def stage_kit(version: str, *, policy_comment: str = "") -> Path:
            dest = tmp / f"kit-{version}"
            for name in ("aistudio", "containers", "memory"):
                if (kit / name).is_dir():
                    shutil.copytree(
                        kit / name, dest / name,
                        ignore=shutil.ignore_patterns("__pycache__", "*.pyc"),
                    )
            if policy_comment:
                policy_file = dest / "aistudio" / "policy.py"
                policy_file.write_text(
                    policy_file.read_text(encoding="utf-8") + f"\n# {policy_comment}\n",
                    encoding="utf-8",
                )
            (dest / "VERSION").write_text(f"{version}\n", encoding="utf-8")
            tests = dest / "tests"
            tests.mkdir()
            (tests / "test_version_selftest.py").write_text(
                "import unittest\n"
                "from aistudio.common import VERSION\n\n"
                "class VersionSelftest(unittest.TestCase):\n"
                "    def test_version(self):\n"
                f"        self.assertEqual(VERSION, {version!r})\n",
                encoding="utf-8",
            )
            return dest

        kit_010 = stage_kit("0.1.0", policy_comment="synthetic 0.1.0 policy fixture")
        kit_020 = stage_kit("0.2.0")
        activate_cmd = [str(python), "-I", "-m", "aistudio", "activate"]

        run_cmd([*activate_cmd, str(kit_010)], cwd=kit)
        wrapper = bin_dir / "aistudio"
        self.assertTrue(wrapper.is_file())
        self.assertIn("python3 -I", wrapper.read_text(encoding="utf-8"))
        self.assertEqual(
            run_cmd([str(wrapper), "--version"], cwd=outside, run_env=wrapper_env).stdout.strip(),
            "aistudio 0.1.0",
        )

        # Policy changes require --approve-policy and leave the active engine untouched on refusal.
        rejected = run_cmd([*activate_cmd, str(kit_020)], cwd=kit, expect_ok=False)
        self.assertNotEqual(rejected.returncode, 0)
        self.assertIn("--approve-policy", rejected.stderr)
        self.assertEqual(
            run_cmd([str(wrapper), "--version"], cwd=outside, run_env=wrapper_env).stdout.strip(),
            "aistudio 0.1.0",
        )
        self.assertFalse((studio_home / "engines" / "0.2.0").exists())
        self.assertFalse((studio_home / "engines" / ".staging-0.2.0").exists())

        # Approving the policy installs 0.2.0 beside 0.1.0 and switches current to 0.2.0.
        run_cmd([*activate_cmd, str(kit_020), "--approve-policy"], cwd=kit)
        self.assertEqual(
            run_cmd([str(wrapper), "--version"], cwd=outside, run_env=wrapper_env).stdout.strip(),
            "aistudio 0.2.0",
        )

        engines = studio_home / "engines"
        for version in ("0.1.0", "0.2.0"):
            manifest_path = engines / version / "MANIFEST.json"
            self.assertTrue(manifest_path.is_file(), f"missing {manifest_path}")
            manifest = json.loads(manifest_path.read_text(encoding="utf-8"))
            self.assertEqual(manifest["version"], version)
            self.assertEqual(manifest["files"]["aistudio.pyz"], sha256_file(engines / version / "aistudio.pyz"))

        manifest_020_bytes = (engines / "0.2.0" / "MANIFEST.json").read_bytes()
        archive_020_sha = sha256_file(engines / "0.2.0" / "aistudio.pyz")

        # The activated 0.2.0 wrapper serves the local web UI in isolated mode.
        with subprocess.Popen(
            [str(wrapper), "ui", "--port", "0", "--no-browser"],
            cwd=outside,
            env=wrapper_env,
            stdout=subprocess.PIPE,
            stderr=subprocess.PIPE,
        ) as process:
            try:
                port = self._wait_for_ui_port(process)
                status, body = _http_get(port, "/")
                self.assertEqual(status, 200)
                self.assertIn(b'data-app="aistudio-ui"', body)

                status, body = _http_get(port, "/api/projects")
                self.assertEqual(status, 200)
                self.assertTrue(json.loads(body)["empty"])
            finally:
                process.terminate()
                try:
                    process.wait(timeout=5)
                except subprocess.TimeoutExpired:
                    process.kill()
                    process.wait(timeout=5)

        # Rollback returns the wrapper to 0.1.0 while keeping 0.2.0 intact on disk.
        run_cmd([str(wrapper), "rollback"], cwd=outside, run_env=wrapper_env)
        self.assertEqual(
            run_cmd([str(wrapper), "--version"], cwd=outside, run_env=wrapper_env).stdout.strip(),
            "aistudio 0.1.0",
        )
        self.assertEqual((engines / "0.2.0" / "MANIFEST.json").read_bytes(), manifest_020_bytes)
        self.assertEqual(sha256_file(engines / "0.2.0" / "aistudio.pyz"), archive_020_sha)
        self.assertTrue((engines / "0.1.0" / "MANIFEST.json").is_file())

        # Rolling back to an unknown version fails without changing the active engine.
        missing = run_cmd(
            [str(wrapper), "rollback", "--to", "9.9.9"], cwd=outside, run_env=wrapper_env, expect_ok=False,
        )
        self.assertNotEqual(missing.returncode, 0)
        self.assertEqual(
            run_cmd([str(wrapper), "--version"], cwd=outside, run_env=wrapper_env).stdout.strip(),
            "aistudio 0.1.0",
        )

        # Switching back explicitly to 0.2.0 succeeds because both engines were preserved.
        run_cmd([str(wrapper), "rollback", "--to", "0.2.0"], cwd=outside, run_env=wrapper_env)
        self.assertEqual(
            run_cmd([str(wrapper), "--version"], cwd=outside, run_env=wrapper_env).stdout.strip(),
            "aistudio 0.2.0",
        )
        self.assertFalse((home / ".aistudio").exists())


if __name__ == "__main__":
    unittest.main()
