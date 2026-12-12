import io
import json
import os
import shutil
import subprocess
import sys
import tempfile
import threading
import unittest
from contextlib import closing, contextmanager, redirect_stderr, redirect_stdout
from http.client import HTTPConnection
from pathlib import Path
from queue import Queue
from types import SimpleNamespace
from unittest.mock import Mock, patch

from aistudio import gitx, install, webui
from aistudio.__main__ import main
from aistudio.common import write_json


class WebUICLITests(unittest.TestCase):
    def setUp(self):
        directory = tempfile.TemporaryDirectory()
        self.addCleanup(directory.cleanup)
        self.tmp = Path(directory.name).resolve()
        env = patch.dict(os.environ, {
            "HOME": str(self.tmp),
            "AISTUDIO_HOME": str(self.tmp / "home"),
            "AISTUDIO_BIN": str(self.tmp / "bin"),
        })
        env.start()
        self.addCleanup(env.stop)
        self.addCleanup(os.chdir, Path.cwd())
        self.project_a = self.tmp / "project-a"
        self.project_b = self.tmp / "project-b"
        for root, name in ((self.project_a, "Project A"), (self.project_b, "Project B")):
            write_json(root / ".ai" / "project.json", {"id": root.name, "name": name})
        os.chdir(self.project_a)

    def run_with_fake_server(self, *args):
        calls = []

        @contextmanager
        def fake_server(project, host, port):
            server = SimpleNamespace(
                project=project, host=host, server_port=port, serve_forever=Mock(),
            )
            calls.append(server)
            yield server

        output = io.StringIO()
        with (
            patch.object(webui, "make_server", fake_server),
            patch.object(webui.webbrowser, "open") as browser,
            redirect_stdout(output),
        ):
            self.assertEqual(main(["ui", *args]), 0)
        self.assertEqual(len(calls), 1)
        calls[0].serve_forever.assert_called_once_with()
        return calls[0], output.getvalue(), browser

    def test_ui_defaults(self):
        server, output, browser = self.run_with_fake_server()
        self.assertEqual((server.host, server.server_port), ("127.0.0.1", 8765))
        url = "http://127.0.0.1:8765/"
        self.assertIn(url, output)
        browser.assert_called_once_with(url)

    def test_ui_no_browser(self):
        _, _, browser = self.run_with_fake_server("--no-browser")
        browser.assert_not_called()

    def test_ui_explicit_project(self):
        server, _, _ = self.run_with_fake_server("--project", str(self.project_b))
        self.assertEqual(Path(server.project).resolve(), self.project_b)

    def test_ui_overview_defaults_to_explicit_project(self):
        gitx.git(["init", "-b", "main"], self.project_b)
        gitx.git(["add", ".ai/project.json"], self.project_b)
        gitx.git(["commit", "-m", "Initialize synthetic project"], self.project_b)
        ready = Queue()
        make_server = webui.make_server

        def capture_server(*args, **kwargs):
            server = make_server(*args, **kwargs)
            serve_forever = server.serve_forever

            def serve_and_publish():
                ready.put(server)
                serve_forever()

            server.serve_forever = serve_and_publish
            return server

        exit_codes = []

        def run_ui():
            exit_codes.append(main([
                "ui", "--project", str(self.project_b), "--no-browser", "--port", "0",
            ]))

        thread = threading.Thread(target=run_ui, daemon=True)
        with (
            patch.object(webui, "make_server", capture_server),
            patch.object(webui.webbrowser, "open") as browser,
            redirect_stdout(io.StringIO()),
        ):
            thread.start()
            server = ready.get(timeout=15)
            try:
                with closing(HTTPConnection("127.0.0.1", server.server_port, timeout=10)) as conn:
                    conn.request("GET", "/api/overview")
                    response = conn.getresponse()
                    body = response.read()
                self.assertEqual(response.status, 200, body)
                overview = json.loads(body)
                self.assertTrue(overview["ok"])
                self.assertEqual((overview["id"], overview["name"]), ("project-b", "Project B"))
            finally:
                server.shutdown()
                thread.join(timeout=5)
        self.assertFalse(thread.is_alive())
        self.assertEqual(exit_codes, [0])
        browser.assert_not_called()

    def test_ui_rejects_non_loopback_host(self):
        # A regression must fail without opening a listening socket.
        with (
            patch.object(webui.http.server, "ThreadingHTTPServer") as bind,
            patch.object(webui.webbrowser, "open") as browser,
            redirect_stderr(io.StringIO()),
        ):
            self.assertNotEqual(main(["ui", "--host", "0.0.0.0"]), 0)
        bind.assert_not_called()
        browser.assert_not_called()


class ActivationCLITests(unittest.TestCase):
    def test_activate_and_rollback_switch_wrapper_version(self):
        kit = install.source_root()
        if kit is None:
            self.skipTest("requires the source kit")
        directory = tempfile.TemporaryDirectory()
        self.addCleanup(directory.cleanup)
        tmp = Path(directory.name)
        home, studio_home, bin_dir = tmp / "home", tmp / "studio", tmp / "bin"
        home.mkdir()
        env = dict(os.environ, HOME=str(home), AISTUDIO_HOME=str(studio_home), AISTUDIO_BIN=str(bin_dir))
        env.pop("PYTHONPATH", None)
        env.pop("AISTUDIO_FAKEAGENT", None)

        def run(*argv):
            result = subprocess.run(argv, cwd=kit, env=env, capture_output=True, text=True, timeout=60)
            self.assertEqual(result.returncode, 0, f"{argv!r}\n{result.stdout}\n{result.stderr}")
            return result.stdout.strip()

        # Isolated mode excludes the checkout from imports. Register it in a
        # temporary virtual environment using the current Python interpreter.
        venv = tmp / "venv"
        run(sys.executable, "-I", "-m", "venv", "--without-pip", venv)
        python = venv / "bin" / "python"
        site_packages = Path(run(python, "-I", "-c", "import site; print(site.getsitepackages()[0])"))
        site_packages.mkdir(parents=True, exist_ok=True)
        (site_packages / "aistudio-source.pth").write_text(f"{kit}\n", encoding="utf-8")

        # Stage the checkout's engine sources without Git metadata so activation
        # uses the checkout's code regardless of which release tags are present.
        # The installed selftest runs from a zipapp and has no checkout VERSION.
        # Give each fixture a selftest that checks its embedded version.
        def make_kit(version):
            source = tmp / f"kit-{version}"
            for name in ("aistudio", "containers", "memory"):
                if (kit / name).is_dir():
                    shutil.copytree(
                        kit / name, source / name,
                        ignore=shutil.ignore_patterns("__pycache__", "*.pyc"),
                    )
            (source / "VERSION").write_text(f"{version}\n", encoding="utf-8")
            tests = source / "tests"
            tests.mkdir()
            (tests / "test_installed_version.py").write_text(
                "import unittest\n"
                "from aistudio.common import VERSION\n\n"
                "class InstalledVersionTests(unittest.TestCase):\n"
                "    def test_embedded_version(self):\n"
                f"        self.assertEqual(VERSION, {version!r})\n",
                encoding="utf-8",
            )
            return source

        activate = (python, "-I", "-m", "aistudio", "activate")
        current = (kit / "VERSION").read_text(encoding="utf-8").strip()
        self.assertEqual(current, "1.1.1")
        run(*activate, make_kit("0.1.0"))
        run(*activate, make_kit(current), "--approve-policy")

        wrapper = bin_dir / "aistudio"
        self.assertEqual(run(wrapper, "--version"), "aistudio 1.1.1")
        manifests = [studio_home / "engines" / version / "MANIFEST.json" for version in ("0.1.0", "1.1.1")]
        for manifest in manifests:
            self.assertTrue(manifest.is_file(), f"missing {manifest}")

        run(wrapper, "rollback")
        self.assertEqual(run(wrapper, "--version"), "aistudio 0.1.0")
        for manifest in manifests:
            self.assertTrue(manifest.is_file(), f"missing after rollback: {manifest}")
