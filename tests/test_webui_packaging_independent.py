"""Independent verification tests for zipapp Web UI launch, activation and rollback."""
import json
import os
import re
import select
import shutil
import subprocess
import sys
import tempfile
import time
import unittest
from contextlib import contextmanager
from http.client import HTTPConnection
from pathlib import Path
from unittest.mock import patch
from urllib.parse import urlsplit

from aistudio import install, sandbox
from aistudio.common import Fail, sha256_file


class WebUIPackagingIndependentTests(unittest.TestCase):
    def setUp(self):
        self.kit = install.source_root()
        if self.kit is None:
            self.skipTest("requires the source kit")
        directory = tempfile.TemporaryDirectory(prefix="aistudio-pkg-indep-")
        self.addCleanup(directory.cleanup)
        self.tmp = Path(directory.name)
        self.decoy_home = self.tmp / "decoy-home"
        self.decoy_home.mkdir()
        self.studio_home = self.tmp / "home"
        self.studio_bin = self.tmp / "bin"
        env = patch.dict(os.environ, {
            "HOME": str(self.decoy_home),
            "AISTUDIO_HOME": str(self.studio_home),
            "AISTUDIO_BIN": str(self.studio_bin),
        })
        env.start()
        self.addCleanup(env.stop)

    def _copy_kit(self, dest: Path, version: str, *, modify_policy: bool = False) -> Path:
        shutil.copytree(
            self.kit,
            dest,
            ignore=shutil.ignore_patterns(
                ".git",
                "__pycache__",
                "*.pyc",
                ".aistudio-run",
                ".aistudio-ui-review",
                ".aistudio-ui-artifacts",
                "pilot-results",
            ),
        )
        (dest / "VERSION").write_text(f"{version}\n", encoding="utf-8")
        if modify_policy:
            policy_path = dest / "aistudio" / "policy.py"
            policy_path.write_text(
                policy_path.read_text(encoding="utf-8")
                + "\n# synthetic policy marker for activation gate test\n",
                encoding="utf-8",
            )
        return dest

    def _wait_for_ui_port(self, process: subprocess.Popen, expected_host: str = "127.0.0.1") -> int:
        deadline = time.monotonic() + 15.0
        output = bytearray()
        pattern = (
            rb"(?m)^AI Studio UI: http://"
            + re.escape(expected_host.encode("ascii"))
            + rb":([1-9]\d*)/\r?\n"
        )
        while (remaining := deadline - time.monotonic()) > 0:
            readable, _, _ = select.select([process.stdout], [], [], remaining)
            if not readable:
                break
            chunk = os.read(process.stdout.fileno(), 4096)
            if not chunk:
                break
            output.extend(chunk)
            match = re.search(pattern, output)
            if match:
                return int(match[1])
        stderr_out = b""
        if process.poll() is not None and process.stderr is not None:
            stderr_out = process.stderr.read()
        self.fail(
            f"Zipapp did not print http://{expected_host}:<port>/ "
            f"(exit={process.poll()}, stdout={bytes(output)!r}, stderr={stderr_out!r})"
        )

    @contextmanager
    def _running_zipapp_ui(self, argv, cwd: Path, env: dict | None = None, expected_host: str = "127.0.0.1"):
        with subprocess.Popen(
            argv,
            cwd=cwd,
            env=env,
            stdout=subprocess.PIPE,
            stderr=subprocess.PIPE,
        ) as process:
            try:
                port = self._wait_for_ui_port(process, expected_host=expected_host)
                yield port, process
            finally:
                process.terminate()
                try:
                    process.wait(timeout=5)
                except subprocess.TimeoutExpired:
                    process.kill()
                    process.wait(timeout=5)

    def _http(self, port: int, method: str, path: str, headers: dict | None = None):
        hdrs = headers or {}
        conn = HTTPConnection("127.0.0.1", port, timeout=5)
        try:
            conn.putrequest(method, path, skip_host="Host" in hdrs)
            for key, value in hdrs.items():
                conn.putheader(key, value)
            conn.endheaders()
            response = conn.getresponse()
            return response.status, {k.lower(): v for k, v in response.getheaders()}, response.read()
        finally:
            conn.close()

    def _assert_manifest_files_match(self, engine_dir: Path, expected_version: str):
        manifest_path = engine_dir / "MANIFEST.json"
        self.assertTrue(manifest_path.is_file(), f"missing {manifest_path}")
        manifest = json.loads(manifest_path.read_text(encoding="utf-8"))
        self.assertEqual(manifest.get("version"), expected_version)
        files = manifest.get("files") or {}
        self.assertIn("aistudio.pyz", files)
        for rel, expected_sha in files.items():
            target = engine_dir / rel
            self.assertTrue(target.is_file(), f"manifest file missing: {target}")
            self.assertEqual(sha256_file(target), expected_sha, f"digest mismatch for {rel}")
        return manifest

    def test_zipapp_isolated_mode_ignores_shadowing_and_serves_ui_and_apis(self):
        engine = self.tmp / "engine"
        install.build_engine(self.kit, engine)
        self._assert_manifest_files_match(engine, "1.1.1")

        outside_cwd = self.tmp / "outside-cwd"
        outside_cwd.mkdir()
        (outside_cwd / "aistudio.py").write_text(
            "raise RuntimeError('cwd module must be ignored under python3 -I')\n",
            encoding="utf-8",
        )
        shadow_pypath = self.tmp / "shadow-pypath"
        shadow_pypath.mkdir()
        (shadow_pypath / "aistudio.py").write_text(
            "raise RuntimeError('PYTHONPATH module must be ignored under python3 -I')\n",
            encoding="utf-8",
        )
        sub_env = dict(os.environ, PYTHONPATH=str(shadow_pypath))
        pyz = str(engine / "aistudio.pyz")

        ver = subprocess.run(
            [sys.executable, "-I", pyz, "--version"],
            cwd=outside_cwd,
            env=sub_env,
            capture_output=True,
            text=True,
            timeout=15,
            check=False,
        )
        self.assertEqual(ver.returncode, 0, ver.stderr)
        self.assertEqual(ver.stdout.strip(), "aistudio 1.1.1")

        with self._running_zipapp_ui(
            [sys.executable, "-I", pyz, "ui", "--port", "0", "--no-browser"],
            cwd=outside_cwd,
            env=sub_env,
        ) as (port, _proc):
            status, headers, raw = self._http(port, "GET", "/")
            body = raw.decode("utf-8")
            self.assertEqual(status, 200)
            self.assertTrue(headers.get("content-type", "").startswith("text/html"))
            self.assertEqual(headers.get("cache-control"), "no-store")
            self.assertEqual(headers.get("x-content-type-options"), "nosniff")
            self.assertEqual(headers.get("x-frame-options"), "DENY")
            self.assertEqual(headers.get("referrer-policy"), "no-referrer")
            self.assertIn('<html lang="sv">', body)
            self.assertIn('data-app="aistudio-ui"', body)
            token_match = re.search(r'name="aistudio-token" content="([^"]+)"', body)
            self.assertIsNotNone(token_match)
            token = token_match[1]
            self.assertEqual(len(token), 32)
            for url in re.findall(r"""https?://[^\s"'<>]+""", body):
                self.assertIn(urlsplit(url).hostname, {"127.0.0.1", "localhost"})

            for api_path in ("/api/projects", "/api/overview"):
                st, _hdrs, api_raw = self._http(port, "GET", api_path)
                api_text = api_raw.decode("utf-8")
                self.assertEqual(st, 200)
                self.assertNotIn(token, api_text)
                payload = json.loads(api_text)
                self.assertTrue(payload["ok"])
                if not any((p / ".ai" / "project.json").exists() for p in (outside_cwd, *outside_cwd.parents)):
                    self.assertTrue(payload["empty"])
                    self.assertIn("Inga AI Studio-projekt", payload["message"])

            st_bad_host, _hdrs, bad_host_raw = self._http(port, "GET", "/", {"Host": "evil.example"})
            self.assertEqual(st_bad_host, 403)
            self.assertNotIn(token, bad_host_raw.decode("utf-8"))

            st_no_tok, _hdrs, no_tok_raw = self._http(port, "POST", "/api/placeholder")
            self.assertEqual(st_no_tok, 403)
            self.assertEqual(json.loads(no_tok_raw.decode("utf-8")), {"ok": False, "error": "forbidden"})

            st_bad_origin, _hdrs, bad_origin_raw = self._http(
                port,
                "POST",
                "/api/placeholder",
                {"X-AIStudio-Token": token, "Origin": "http://evil.example"},
            )
            self.assertEqual(st_bad_origin, 403)
            self.assertEqual(json.loads(bad_origin_raw.decode("utf-8")), {"ok": False, "error": "forbidden"})

        self.assertEqual(list(self.decoy_home.iterdir()), [])

    def test_zipapp_host_validation_accepts_localhost_and_rejects_non_loopback(self):
        engine = self.tmp / "engine-host"
        install.build_engine(self.kit, engine)
        outside_cwd = self.tmp / "outside-host"
        outside_cwd.mkdir()
        pyz = str(engine / "aistudio.pyz")

        for host in ("0.0.0.0", "::1", "192.168.1.10"):
            with self.subTest(host=host):
                res = subprocess.run(
                    [sys.executable, "-I", pyz, "ui", "--host", host, "--port", "0", "--no-browser"],
                    cwd=outside_cwd,
                    capture_output=True,
                    text=True,
                    timeout=15,
                    check=False,
                )
                self.assertEqual(res.returncode, 2)
                self.assertIn(host, res.stderr)
                self.assertNotIn("AI Studio UI:", res.stdout)

        with self._running_zipapp_ui(
            [sys.executable, "-I", pyz, "ui", "--host", "localhost", "--port", "0", "--no-browser"],
            cwd=outside_cwd,
            expected_host="localhost",
        ) as (port, _proc):
            status, _hdrs, raw = self._http(port, "GET", "/", {"Host": f"localhost:{port}"})
            self.assertEqual(status, 200)
            self.assertIn(b'data-app="aistudio-ui"', raw)

        self.assertEqual(list(self.decoy_home.iterdir()), [])

    def test_side_by_side_activation_wrapper_execution_manifest_and_rollback(self):
        kit010 = self._copy_kit(self.tmp / "kit010", "0.1.0")
        outside_cwd = self.tmp / "outside-act"
        outside_cwd.mkdir()

        self.assertEqual((self.kit / "VERSION").read_text(encoding="utf-8").strip(), "1.1.1")
        self.assertEqual(install.install_from(kit010, selftest=False), "0.1.0")
        self.assertEqual(install.current_version(), "0.1.0")
        ok_010, detail_010 = sandbox.engine_manifest_ok()
        self.assertTrue(ok_010, detail_010)
        self.assertIn("0.1.0", detail_010)

        with self.assertRaises(Fail):
            install.rollback()
        self.assertEqual(install.current_version(), "0.1.0")

        approve_policy = (
            install.policy_digest(kit010 / "aistudio")
            != install.policy_digest(self.kit / "aistudio")
        )
        self.assertEqual(
            install.install_from(self.kit, selftest=False, approve_policy=approve_policy),
            "1.1.1",
        )
        self.assertEqual(install.current_version(), "1.1.1")

        engines = self.studio_home / "engines"
        self.assertEqual((engines / "current").resolve(), (engines / "1.1.1").resolve())
        self._assert_manifest_files_match(engines / "0.1.0", "0.1.0")
        self._assert_manifest_files_match(engines / "1.1.1", "1.1.1")
        ok_020, detail_020 = sandbox.engine_manifest_ok()
        self.assertTrue(ok_020, detail_020)
        self.assertIn("1.1.1", detail_020)

        wrapper = self.studio_bin / "aistudio"
        self.assertTrue(wrapper.is_file())
        self.assertTrue(os.access(wrapper, os.X_OK))
        wrapper_text = wrapper.read_text(encoding="utf-8")
        self.assertIn('python3 -I "$AISTUDIO_HOME/engines/current/aistudio.pyz"', wrapper_text)
        self.assertIn(str(self.studio_home), wrapper_text)
        self.assertNotIn(str(self.decoy_home), wrapper_text)

        # Run the wrapper without AISTUDIO_HOME set to prove its baked-in default stays isolated.
        wrapper_env = {k: v for k, v in os.environ.items() if k != "AISTUDIO_HOME"}
        run_020 = subprocess.run(
            [str(wrapper), "--version"],
            cwd=outside_cwd,
            env=wrapper_env,
            capture_output=True,
            text=True,
            timeout=15,
            check=False,
        )
        self.assertEqual(run_020.returncode, 0, run_020.stderr)
        self.assertEqual(run_020.stdout.strip(), "aistudio 1.1.1")

        manifest_020_before = (engines / "1.1.1" / "MANIFEST.json").read_bytes()
        self.assertEqual(install.rollback(), "0.1.0")
        self.assertEqual(install.current_version(), "0.1.0")
        self.assertEqual((engines / "current").resolve(), (engines / "0.1.0").resolve())
        ok_back, detail_back = sandbox.engine_manifest_ok()
        self.assertTrue(ok_back, detail_back)
        self.assertIn("0.1.0", detail_back)

        run_010 = subprocess.run(
            [str(wrapper), "--version"],
            cwd=outside_cwd,
            env=wrapper_env,
            capture_output=True,
            text=True,
            timeout=15,
            check=False,
        )
        self.assertEqual(run_010.returncode, 0, run_010.stderr)
        self.assertEqual(run_010.stdout.strip(), "aistudio 0.1.0")

        # 1.1.1 remains intact and can be activated again without rebuilding.
        self.assertEqual((engines / "1.1.1" / "MANIFEST.json").read_bytes(), manifest_020_before)
        self._assert_manifest_files_match(engines / "1.1.1", "1.1.1")
        self.assertEqual(install.rollback("1.1.1"), "1.1.1")
        self.assertEqual(install.current_version(), "1.1.1")
        run_020_again = subprocess.run(
            [str(wrapper), "--version"],
            cwd=outside_cwd,
            env=wrapper_env,
            capture_output=True,
            text=True,
            timeout=15,
            check=False,
        )
        self.assertEqual(run_020_again.returncode, 0, run_020_again.stderr)
        self.assertEqual(run_020_again.stdout.strip(), "aistudio 1.1.1")

        with self.assertRaises(Fail):
            install.rollback("9.9.9")
        self.assertEqual(install.current_version(), "1.1.1")

        history = json.loads((engines / "history.json").read_text(encoding="utf-8"))
        self.assertEqual(
            [(entry["from"], entry["to"]) for entry in history],
            [(None, "0.1.0"), ("0.1.0", "1.1.1"), ("1.1.1", "0.1.0"), ("0.1.0", "1.1.1")],
        )
        self.assertEqual(list(self.decoy_home.iterdir()), [])

    def test_policy_change_requires_explicit_approval_and_leaves_010_intact(self):
        kit010 = self._copy_kit(self.tmp / "kit010-policy", "0.1.0", modify_policy=True)
        self.assertNotEqual(
            install.policy_digest(kit010 / "aistudio"),
            install.policy_digest(self.kit / "aistudio"),
        )
        self.assertEqual(install.install_from(kit010, selftest=False), "0.1.0")

        engines = self.studio_home / "engines"
        with self.assertRaises(Fail) as failure:
            install.install_from(self.kit, selftest=False, approve_policy=False)
        self.assertIn("policy", str(failure.exception).lower())
        self.assertEqual(install.current_version(), "0.1.0")
        self.assertFalse((engines / "1.1.1").exists())
        self.assertFalse((engines / ".staging-1.1.1").exists())

        self.assertEqual(install.install_from(self.kit, selftest=False, approve_policy=True), "1.1.1")
        self.assertEqual(install.current_version(), "1.1.1")
        self._assert_manifest_files_match(engines / "0.1.0", "0.1.0")
        self._assert_manifest_files_match(engines / "1.1.1", "1.1.1")

        self.assertEqual(install.rollback(), "0.1.0")
        self.assertEqual(install.current_version(), "0.1.0")
        self._assert_manifest_files_match(engines / "1.1.1", "1.1.1")
        self.assertEqual(list(self.decoy_home.iterdir()), [])


if __name__ == "__main__":
    unittest.main()
