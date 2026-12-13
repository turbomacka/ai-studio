import os
import re
import select
import shutil
import subprocess
import sys
import tempfile
import time
import unittest
from http.client import HTTPConnection
from pathlib import Path
from unittest.mock import patch

from aistudio import install
from aistudio.common import sha256_file


class WebUIPackagingTests(unittest.TestCase):
    def setUp(self):
        self.kit = install.source_root()
        if self.kit is None:
            self.skipTest("requires the source kit")
        directory = tempfile.TemporaryDirectory()
        self.addCleanup(directory.cleanup)
        self.tmp = Path(directory.name)
        env = patch.dict(os.environ, {
            "AISTUDIO_HOME": str(self.tmp / "home"),
            "AISTUDIO_BIN": str(self.tmp / "bin"),
        })
        env.start()
        self.addCleanup(env.stop)

    def test_isolated_zipapp_serves_dashboard(self):
        engine = self.tmp / "engine"
        install.build_engine(self.kit, engine)
        cwd = self.tmp / "outside-kit"
        cwd.mkdir()

        # Port zero lets the server bind a free port without a reservation race.
        with subprocess.Popen(
            [sys.executable, "-I", str(engine / "aistudio.pyz"),
             "ui", "--port", "0", "--no-browser"],
            cwd=cwd,
            stdout=subprocess.PIPE,
        ) as process:
            try:
                port = self.wait_for_ui_port(process)
                conn = HTTPConnection("127.0.0.1", port, timeout=5)
                try:
                    conn.request("GET", "/")
                    response = conn.getresponse()
                    self.assertEqual(response.status, 200)
                    self.assertIn(b'data-app="aistudio-ui"', response.read())
                finally:
                    conn.close()
            finally:
                process.terminate()
                try:
                    process.wait(timeout=5)
                except subprocess.TimeoutExpired:
                    process.kill()
                    process.wait()

    def wait_for_ui_port(self, process):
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
        self.fail(f"Zipapp did not print the loopback URL (exit code {process.poll()}): {bytes(output)!r}")

    def test_side_by_side_activation_and_rollback(self):
        kit010 = self.tmp / "kit010"
        shutil.copytree(
            self.kit, kit010,
            ignore=shutil.ignore_patterns(".git", "__pycache__", "*.pyc"),
        )
        (kit010 / "VERSION").write_text("0.1.0\n", encoding="utf-8")
        self.assertEqual((self.kit / "VERSION").read_text(encoding="utf-8").strip(), "1.2.2")
        self.assertEqual(install.install_from(kit010, selftest=False), "0.1.0")
        self.assertEqual(install.current_version(), "0.1.0")

        approve_policy = (
            install.policy_digest(kit010 / "aistudio")
            != install.policy_digest(self.kit / "aistudio")
        )
        self.assertEqual(
            install.install_from(self.kit, selftest=False, approve_policy=approve_policy),
            "1.2.2",
        )
        engines = self.tmp / "home" / "engines"
        self.assertTrue((engines / "0.1.0" / "MANIFEST.json").is_file())
        newer = engines / "1.2.2"
        manifest = newer / "MANIFEST.json"
        self.assertTrue(manifest.is_file())
        manifest_before = manifest.read_bytes()
        archive = newer / "aistudio.pyz"
        archive_before = sha256_file(archive)
        self.assertEqual(install.current_version(), "1.2.2")
        wrapper = self.tmp / "bin" / "aistudio"
        self.assertIn("python3 -I", wrapper.read_text(encoding="utf-8"))

        self.assertEqual(install.rollback(), "0.1.0")
        self.assertEqual(install.current_version(), "0.1.0")
        self.assertEqual(manifest.read_bytes(), manifest_before)
        self.assertEqual(sha256_file(archive), archive_before)
