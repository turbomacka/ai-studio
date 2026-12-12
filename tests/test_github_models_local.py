"""Tests for AI Studio 0.7.0:
1. Hardening (.github/** HARD_PROTECTED, host credential env stripping) & GitHub integration
2. Per-role model profiles (global + project overrides, vendor separation preserved)
3. Experimental local OpenAI-compatible HTTP adapter (loopback/private only, no redirects, no shell tools)
"""
import http.server
import json
import os
import shutil
import tempfile
import threading
import unittest
from http.client import HTTPConnection
from pathlib import Path

from aistudio import adapters, common, github, gitx, local_http, mandate, policy, project, roles, webui
from aistudio.config import load_project, load_user


class HardeningAndGitHubTests(unittest.TestCase):
    def setUp(self):
        self.tmp = Path(tempfile.mkdtemp(prefix="aistudio-gh-")).resolve()
        self.saved_home = os.environ.get("AISTUDIO_HOME")
        os.environ["AISTUDIO_HOME"] = str(self.tmp / "home")
        self.addCleanup(self._cleanup)

    def _cleanup(self):
        if self.saved_home is None:
            os.environ.pop("AISTUDIO_HOME", None)
        else:
            os.environ["AISTUDIO_HOME"] = self.saved_home
        shutil.rmtree(self.tmp, ignore_errors=True)

    def test_github_workflows_are_hard_protected_and_host_creds_stripped(self):
        cfg = {}
        for p in (".github/workflows/ci.yml", ".github/actions/run/action.yml", "sub/.github/workflows/x.yml"):
            self.assertTrue(policy.match(p, policy.protected_patterns(cfg)), p)
            self.assertTrue(policy.match(p, policy.hard_protected_patterns(cfg)), p)

        # Agent env drops GH_TOKEN / SSH_AUTH_SOCK and refuses explicit injection
        saved = {k: os.environ.get(k) for k in ("GH_TOKEN", "GITHUB_TOKEN", "SSH_AUTH_SOCK")}
        try:
            os.environ["GH_TOKEN"] = "ghp_" + "A" * 36
            os.environ["SSH_AUTH_SOCK"] = "/tmp/fake-ssh-sock"
            env = common.agent_env()
            self.assertNotIn("GH_TOKEN", env)
            self.assertNotIn("SSH_AUTH_SOCK", env)
            with self.assertRaises(common.Fail):
                common.agent_env({"GH_TOKEN": "ghp_" + "B" * 36})
        finally:
            for k, v in saved.items():
                if v is None:
                    os.environ.pop(k, None)
                else:
                    os.environ[k] = v

    def test_remote_url_validation_rejects_unsafe_urls(self):
        self.assertEqual(
            github._validate_remote_url("https://github.com/octocat/hello-world"),
            "https://github.com/octocat/hello-world.git",
        )
        self.assertEqual(
            github._validate_remote_url("git@github.com:octocat/hello-world.git"),
            "git@github.com:octocat/hello-world.git",
        )
        for bad in (
            "ext::sh -c id",
            "https://ghp_secret123@github.com/octocat/hello",
            "https://evil.example.com/octocat/hello.git",
            "file:///tmp/repo",
            "",
        ):
            with self.assertRaises(common.Fail, msg=f"should reject {bad!r}"):
                github._validate_remote_url(bad)

    def test_github_lifecycle_push_guards_divergence_and_d9_backup(self):
        bare = self.tmp / "origin.git"
        bare.mkdir()
        gitx.git(["init", "--bare", "-b", "main"], bare)

        proj = self.tmp / "app"
        project.spark(proj, "Testa GitHub", stack="python", build_ui_image=False)
        cfg = load_project(proj)

        # 1. Unconnected initially
        info0 = github.remote_info(proj, cfg)
        self.assertFalse(info0["connected"])
        self.assertEqual(info0["state"], "unconnected")

        # 2. Connect to bare remote (test-only local remote override)
        info1 = github.connect(proj, cfg, remote_url=str(bare), allow_local_remote=True)
        self.assertTrue(info1["connected"])
        self.assertEqual(info1["state"], "local_only")

        # 3. Push dev and verify synced
        info2 = github.push_branch(proj, cfg, "dev")
        self.assertEqual(info2["state"], "synced")
        self.assertEqual(info2["ahead"], 0)

        # 4. Pre-push guard blocks secrets in diff
        gitx.git(["checkout", "-q", "dev"], proj)
        (proj / "leak.txt").write_text("token = ghp_" + "X" * 36 + "\n", encoding="utf-8")
        gitx.git(["add", "leak.txt"], proj)
        gitx.git(["commit", "-q", "-m", "accidental secret"], proj)
        with self.assertRaises(common.Fail) as ctx:
            github.push_branch(proj, cfg, "dev")
        self.assertIn("hemligheter", str(ctx.exception))
        gitx.git(["reset", "--hard", "HEAD~1"], proj)

        # 5. Pre-push guard blocks .github/workflows unless allow_workflows=True
        wf = proj / ".github" / "workflows" / "ci.yml"
        wf.parent.mkdir(parents=True, exist_ok=True)
        wf.write_text("name: CI\non: push\n", encoding="utf-8")
        gitx.git(["add", ".github"], proj)
        gitx.git(["commit", "-q", "-m", "add workflow"], proj)
        info_wf = github.remote_info(proj, cfg)
        self.assertTrue(info_wf["touches_workflows"])
        with self.assertRaises(common.Fail) as ctx2:
            github.push_branch(proj, cfg, "dev", allow_workflows=False)
        self.assertIn(".github/", str(ctx2.exception))
        info_wf_ok = github.push_branch(proj, cfg, "dev", allow_workflows=True)
        self.assertEqual(info_wf_ok["state"], "synced")

        # 6. Simulate external push from another machine -> behind -> safe --ff-only sync
        clone = self.tmp / "other-machine"
        gitx.git(["clone", "-q", "-b", "dev", str(bare), str(clone)], self.tmp)
        (clone / "from_other.txt").write_text("hello from laptop\n", encoding="utf-8")
        gitx.git(["add", "from_other.txt"], clone)
        gitx.git(["commit", "-q", "-m", "edit on laptop"], clone)
        gitx.git(["push", "-q", "origin", "dev"], clone)

        info_behind = github.remote_info(proj, cfg, fetch=True)
        self.assertEqual(info_behind["state"], "behind")
        self.assertEqual(info_behind["behind"], 1)
        info_synced = github.sync_pull(proj, cfg, "dev")
        self.assertEqual(info_synced["state"], "synced")
        self.assertTrue((proj / "from_other.txt").is_file())

        # 7. Diverged history fails closed on both sync_pull and push_branch (never force-pushes)
        (clone / "div_remote.txt").write_text("remote change\n", encoding="utf-8")
        gitx.git(["add", "div_remote.txt"], clone)
        gitx.git(["commit", "-q", "-m", "remote commit"], clone)
        gitx.git(["push", "-q", "origin", "dev"], clone)

        (proj / "div_local.txt").write_text("local change\n", encoding="utf-8")
        gitx.git(["add", "div_local.txt"], proj)
        gitx.git(["commit", "-q", "-m", "local commit"], proj)
        with self.assertRaises(common.Fail):
            github.sync_pull(proj, cfg, "dev")
        with self.assertRaises(common.Fail):
            github.push_branch(proj, cfg, "dev")

        # 8. D9 mandate (github_backup) defaults to open; when accepted, auto_backup pushes clean ahead dev
        gitx.git(["reset", "--hard", "origin/dev"], proj)
        (proj / "d9.txt").write_text("auto backup test\n", encoding="utf-8")
        gitx.git(["add", "d9.txt"], proj)
        gitx.git(["commit", "-q", "-m", "d9 commit"], proj)
        self.assertIsNone(github.auto_backup_if_mandated(proj, cfg, load_user()))
        mandate.accept(["github_backup"])
        bk = github.auto_backup_if_mandated(proj, cfg, load_user())
        self.assertIsNotNone(bk)
        self.assertTrue(bk["ok"])
        self.assertEqual(bk["state"], "synced")

        # 9. PR body contains commit SHA and engine version
        body = github.pr_body(proj, cfg, "dev", "main")
        self.assertIn(common.VERSION, body)
        self.assertIn("Verifierad commit", body)

    def test_initial_upload_main_first_full_history_scan_d9_binding_and_disconnect(self):
        bare1 = self.tmp / "empty1.git"
        bare1.mkdir()
        gitx.git(["init", "--bare", "-b", "main"], bare1)
        bare2 = self.tmp / "empty2.git"
        bare2.mkdir()
        gitx.git(["init", "--bare", "-b", "main"], bare2)

        proj = self.tmp / "initproj"
        project.spark(proj, "Testa 2-stegs GitHub", stack="python", build_ui_image=False)
        cfg = load_project(proj)

        # 1. Connect does NOT push; remote_empty is True
        info = github.connect(proj, cfg, remote_url=str(bare1), allow_local_remote=True)
        self.assertTrue(info["connected"])
        self.assertTrue(info["remote_empty"])
        self.assertFalse(info["auto_backup"])

        # 2. Buried secret in an older commit (even after deleting the file in a newer commit) is caught!
        gitx.git(["checkout", "-q", "dev"], proj)
        (proj / "old_secret.txt").write_text("KEY=sk-ant-" + "Z" * 24 + "\n", encoding="utf-8")
        gitx.git(["add", "old_secret.txt"], proj)
        gitx.git(["commit", "-q", "-m", "old commit with secret"], proj)
        (proj / "old_secret.txt").unlink()
        gitx.git(["add", "-A"], proj)
        gitx.git(["commit", "-q", "-m", "delete secret later"], proj)

        pf_bad = github.preflight_upload(proj, cfg)
        self.assertTrue(pf_bad["blocked"])
        self.assertTrue(any(f["file"] == "old_secret.txt" for f in pf_bad["secret_findings"]))
        self.assertNotIn("ZZZZZZZZ", json.dumps(pf_bad))
        with self.assertRaises(common.Fail):
            github.initial_upload(proj, cfg)

        # Reset dev back to clean history
        gitx.git(["reset", "--hard", "HEAD~2"], proj)

        # 3. Clean preflight schedules main FIRST, then dev
        pf_ok = github.preflight_upload(proj, cfg)
        self.assertFalse(pf_ok["blocked"])
        self.assertEqual(pf_ok["branches"], ["main", "dev"])
        self.assertGreater(pf_ok["file_count"], 0)

        # 4. Initial upload pushes main + dev and logs commands
        after = github.initial_upload(proj, cfg)
        self.assertFalse(after["remote_empty"])
        self.assertEqual(after["state"], "synced")
        self.assertTrue(gitx.branch_exists(bare1, "main"))
        self.assertTrue(gitx.branch_exists(bare1, "dev"))
        self.assertTrue(any("git push -u origin main" in c["cmd"] for c in after["commands"]))
        self.assertTrue(any("git push -u origin dev" in c["cmd"] for c in after["commands"]))

        # 5. Repo-bound D9 auto-backup works for bare1, then fails closed if origin is swapped to bare2
        s1 = github.set_settings(proj, cfg, auto_backup=True)
        self.assertTrue(s1["auto_backup"])
        gitx.git(["remote", "set-url", "origin", str(bare2)], proj)
        bk_mismatch = github.auto_backup_if_mandated(proj, cfg, load_user())
        self.assertIsNotNone(bk_mismatch)
        self.assertFalse(bk_mismatch["ok"])
        info_err = github.remote_info(proj, cfg)
        self.assertIn("ändrats", info_err["last_backup_error"])
        self.assertFalse(info_err["auto_backup"])

        # 6. Manual-only mode disables push and D9
        gitx.git(["remote", "set-url", "origin", str(bare1)], proj)
        s_man = github.set_settings(proj, cfg, manual_only=True)
        self.assertTrue(s_man["manual_only"])
        self.assertFalse(s_man["auto_backup"])
        with self.assertRaises(common.Fail):
            github.push_branch(proj, cfg, "dev")

        # 7. Disconnect removes origin locally and leaves bare1 untouched
        disc = github.disconnect(proj, cfg)
        self.assertFalse(disc["connected"])
        self.assertTrue(gitx.branch_exists(bare1, "main"))

        # 8. GH007 privacy error translated clearly
        msg = github._translate_push_error("remote: error: GH007: Your push would publish a private email address.")
        self.assertIn("noreply", msg)

    def test_symmetric_project_import_local_and_github_with_stack_detection(self):
        # 1. Create a realistic existing TypeScript project (like ekonomiassistent) with ignored private folder
        src_ts = self.tmp / "ekonomi_src"
        src_ts.mkdir()
        gitx.git(["init", "-b", "main"], src_ts)
        (src_ts / ".gitignore").write_text("/agare/\n/node_modules/\n", encoding="utf-8")
        (src_ts / "package.json").write_text(json.dumps({
            "name": "ekonomi-demo",
            "scripts": {"build": "tsc -p tsconfig.json"},
        }), encoding="utf-8")
        (src_ts / "package-lock.json").write_text("{}", encoding="utf-8")
        (src_ts / "tsconfig.json").write_text("{}", encoding="utf-8")
        (src_ts / "agare").mkdir()
        (src_ts / "agare" / "private_data.txt").write_text("PRIVATE_OWNER_DATA", encoding="utf-8")
        gitx.git(["add", "-A"], src_ts)
        gitx.git(["commit", "-q", "-m", "initial ts app"], src_ts)

        # inspect_folder detects node-ts, npm ci, npm run build
        insp = project.inspect_folder(src_ts)
        self.assertEqual(insp["stack"], "node-ts")
        self.assertTrue(insp["is_git"])
        self.assertFalse(insp["has_aistudio"])
        self.assertIn("npm run build", insp["verify"])
        self.assertTrue(any("npm ci" in c for c in insp["prepare"]))
        self.assertTrue(insp["prepare_network"])

        # Import from local folder into workspace: respects .gitignore (agare/ NOT copied), strips local origin, flags needs_github_connect
        dest_local = self.tmp / "ws" / "ekonomi-imported"
        res_loc = project.import_project(
            source_kind="local",
            source_path=src_ts,
            dest=dest_local,
            name="Ekonomi Demo",
            prepare_network=True,
        )
        self.assertTrue(res_loc["ok"])
        self.assertTrue(res_loc["needs_github_connect"])
        self.assertFalse(res_loc["connected_github"])
        self.assertFalse((dest_local / "agare").exists())
        self.assertTrue((dest_local / ".ai" / "project.json").is_file())
        self.assertTrue(gitx.branch_exists(dest_local, "dev"))
        self.assertEqual(github._origin_url(dest_local), "")
        cfg_loc = load_project(dest_local)
        self.assertIn("npm run build", cfg_loc["verify"])
        self.assertTrue(cfg_loc["prepare_network"])

        # 2. Import from a Git remote (simulating GitHub): keeps origin, flags connected_github=True, adds .ai/
        bare = self.tmp / "gh_remote.git"
        bare.mkdir()
        gitx.git(["init", "--bare", "-b", "main"], bare)
        gitx.git(["remote", "add", "origin", str(bare)], src_ts)
        gitx.git(["push", "-q", "origin", "main"], src_ts)

        dest_gh = self.tmp / "ws" / "from-github"
        res_gh = project.import_project(
            source_kind="github",
            remote_url=str(bare),
            dest=dest_gh,
            name="From GitHub",
            allow_local_remote=True,
        )
        self.assertTrue(res_gh["ok"])
        self.assertTrue(res_gh["connected_github"])
        self.assertFalse(res_gh["needs_github_connect"])
        self.assertTrue((dest_gh / ".ai" / "project.json").is_file())
        self.assertEqual(github._origin_url(dest_gh), str(bare))

        # 3. Non-git local folder import skips .env secret files cleanly
        plain = self.tmp / "plain_app"
        plain.mkdir()
        (plain / "index.html").write_text("<h1>Hi</h1>", encoding="utf-8")
        (plain / ".env").write_text("SECRET=never_copy", encoding="utf-8")
        dest_plain = self.tmp / "ws" / "plain-imported"
        res_p = project.import_project(source_kind="local", source_path=plain, dest=dest_plain)
        self.assertTrue(res_p["ok"])
        self.assertTrue((dest_plain / "index.html").is_file())
        self.assertFalse((dest_plain / ".env").exists())

    def test_github_device_flow_captures_code_completes_and_runs_setup_git(self):
        if os.name == "nt":
            self.skipTest("PTY device flow runs on Linux/WSL2")
        import time as _time
        setup_marker = self.tmp / "setup_git_called.txt"
        gate = self.tmp / "approve.flag"
        fake_gh = self.tmp / "fake-gh"
        fake_gh.write_text(
            "#!/usr/bin/env python3\n"
            "import sys, time\n"
            "from pathlib import Path\n"
            "args = sys.argv[1:]\n"
            "if args[:2] == ['auth', 'setup-git']:\n"
            f"    Path({str(setup_marker)!r}).write_text('ok')\n"
            "    sys.exit(0)\n"
            "if args[:2] == ['auth', 'login']:\n"
            "    print('! First copy your one-time code: ABCD-1234', flush=True)\n"
            "    print('Press Enter to open https://github.com/login/device in your browser...', flush=True)\n"
            "    sys.stdin.readline()\n"
            "    end = time.time() + 10\n"
            f"    while not Path({str(gate)!r}).exists() and time.time() < end:\n"
            "        time.sleep(0.05)\n"
            "    print('✓ Authentication complete.', flush=True)\n"
            "    sys.exit(0)\n"
            "sys.exit(1)\n",
            encoding="utf-8",
        )
        fake_gh.chmod(0o755)
        flow = github.AuthFlow(gh_bin=str(fake_gh))
        try:
            st = flow.start(timeout=5.0)
            self.assertEqual(st["status"], "pending")
            self.assertEqual(st["code"], "ABCD-1234")
            self.assertEqual(st["url"], "https://github.com/login/device")
            self.assertFalse(st["logged_in"])

            gate.write_text("approved", encoding="utf-8")
            deadline = _time.monotonic() + 5.0
            while _time.monotonic() < deadline:
                cur = flow.status()
                if cur["status"] == "complete":
                    break
                _time.sleep(0.05)
            cur = flow.status()
            self.assertEqual(cur["status"], "complete")
            self.assertTrue(cur["logged_in"])
            self.assertTrue(setup_marker.is_file())
        finally:
            flow.cancel()


class RoleModelProfilesAndLocalHTTPTests(unittest.TestCase):
    def setUp(self):
        self.tmp = Path(tempfile.mkdtemp(prefix="aistudio-lm-")).resolve()
        self.saved_home = os.environ.get("AISTUDIO_HOME")
        os.environ["AISTUDIO_HOME"] = str(self.tmp / "home")
        self.addCleanup(self._cleanup)

    def _cleanup(self):
        if self.saved_home is None:
            os.environ.pop("AISTUDIO_HOME", None)
        else:
            os.environ["AISTUDIO_HOME"] = self.saved_home
        shutil.rmtree(self.tmp, ignore_errors=True)

    def test_role_model_profiles_and_vendor_separation(self):
        proj = self.tmp / "rmproj"
        project.spark(proj, "Testa modellprofiler", stack="python", build_ui_image=False)

        # Flag injection in model name is rejected
        with self.assertRaises(common.Fail):
            roles.set_role_model("plan", "claude", "--dangerously-skip", project_path=proj)
        with self.assertRaises(common.Fail):
            roles.set_role_model("plan", "claude", "opus", effort="extreme", project_path=proj)

        # Global profile overridden by project profile
        roles.set_role_model("plan", "claude", "claude-sonnet-4", effort="medium")
        roles.set_role_model("plan", "claude", "claude-opus-4-1", effort="high", project_path=proj)
        _, _, st = roles.project_store(proj, allow_configured_root=True)
        try:
            self.assertEqual(roles.role_model_for("plan", "claude", load_user(), st), ("claude-opus-4-1", "high"))
            self.assertEqual(roles.role_model_for("build", "claude", load_user(), st), (None, None))
        finally:
            st.close()

        # Adapter make applies override without mutating agents_cfg, and keeps vendor intact
        agents_cfg = {"claude": {"bin": "claude", "model": None, "effort": None}}
        ad = adapters.make("claude", agents_cfg, model="claude-opus-4-1", effort="high")
        argv = ad.argv(False, None)
        self.assertIn("--model", argv)
        self.assertIn("claude-opus-4-1", argv)
        self.assertIn("--effort", argv)
        self.assertIn("high", argv)
        self.assertEqual(ad.vendor, "claude")
        self.assertIsNone(agents_cfg["claude"]["model"])

    def test_local_endpoint_validation_blocks_public_hosts(self):
        for good in ("http://127.0.0.1:11434/v1", "http://localhost:1234/v1", "http://172.24.16.1:11434/v1"):
            self.assertTrue(local_http.validate_local_endpoint(good))
        for bad in (
            "https://api.openai.com/v1",
            "https://openrouter.ai/api/v1",
            "http://8.8.8.8:11434/v1",
            "http://user:pass@127.0.0.1:11434/v1",
            "ftp://127.0.0.1/v1",
        ):
            with self.assertRaises(common.Fail, msg=f"should block {bad!r}"):
                local_http.validate_local_endpoint(bad)

    def test_local_http_tool_loop_confinement_and_structured_retry(self):
        work = self.tmp / "ws"
        work.mkdir()
        (work / "hello.txt").write_text("ALPHA_42\n", encoding="utf-8")
        (work / ".env").write_text("SECRET=1\n", encoding="utf-8")
        outside = self.tmp / "outside.txt"
        outside.write_text("OUTSIDE_CANARY\n", encoding="utf-8")
        try:
            (work / "link.txt").symlink_to(outside)
            has_sym = True
        except OSError:
            has_sym = False

        # Direct tool security checks: no shell, no traversal, no .env, no HARD_PROTECTED writes
        self.assertIn("ERROR", local_http.execute_tool(work, "run_shell", {"cmd": "id"}, write=True))
        self.assertIn("ERROR", local_http.execute_tool(work, "read_file", {"path": "../outside.txt"}, write=False))
        self.assertIn("ERROR", local_http.execute_tool(work, "read_file", {"path": ".env"}, write=False))
        if has_sym:
            self.assertIn("ERROR", local_http.execute_tool(work, "read_file", {"path": "link.txt"}, write=False))
        self.assertIn("ERROR", local_http.execute_tool(work, "write_file", {"path": ".github/workflows/x.yml", "content": "x"}, write=True))
        self.assertIn("ERROR", local_http.execute_tool(work, "write_file", {"path": "ok.txt", "content": "hi"}, write=False))
        self.assertIn("OK:", local_http.execute_tool(work, "write_file", {"path": "ok.txt", "content": "hi"}, write=True))
        self.assertEqual((work / "ok.txt").read_text(encoding="utf-8"), "hi")

        # Mock local OpenAI-compatible HTTP server on loopback:
        # Turn 1: tool call read_file("hello.txt")
        # Turn 2: invalid JSON (triggers 1 automatic schema retry)
        # Turn 3: valid JSON matching schema
        calls = {"n": 0}

        class MockLocalHandler(http.server.BaseHTTPRequestHandler):
            def log_message(self, *args):
                pass

            def do_GET(self):
                if self.path == "/v1/models":
                    body = json.dumps({"data": [{"id": "qwen2.5-coder:14b"}]}).encode("utf-8")
                    self.send_response(200)
                    self.send_header("Content-Type", "application/json")
                    self.send_header("Content-Length", str(len(body)))
                    self.end_headers()
                    self.wfile.write(body)
                elif self.path == "/redirect/models":
                    self.send_response(302)
                    self.send_header("Location", "https://api.openai.com/v1/models")
                    self.end_headers()
                else:
                    self.send_error(404)

            def do_POST(self):
                length = int(self.headers.get("Content-Length", "0"))
                req_body = json.loads(self.rfile.read(length).decode("utf-8"))
                calls["n"] += 1
                if calls["n"] == 1:
                    resp = {
                        "model": "qwen2.5-coder:14b",
                        "choices": [{"message": {
                            "role": "assistant",
                            "content": "",
                            "tool_calls": [{
                                "id": "tc1",
                                "type": "function",
                                "function": {"name": "read_file", "arguments": json.dumps({"path": "hello.txt"})},
                            }],
                        }}],
                        "usage": {"prompt_tokens": 10, "completion_tokens": 5},
                    }
                elif calls["n"] == 2:
                    # Confirm tool output was fed back
                    tool_msgs = [m for m in req_body["messages"] if m.get("role") == "tool"]
                    assert tool_msgs and "ALPHA_42" in tool_msgs[-1]["content"]
                    resp = {
                        "model": "qwen2.5-coder:14b",
                        "choices": [{"message": {"role": "assistant", "content": "not valid json"}}],
                        "usage": {"prompt_tokens": 15, "completion_tokens": 4},
                    }
                else:
                    resp = {
                        "model": "qwen2.5-coder:14b",
                        "choices": [{"message": {"role": "assistant", "content": '{"probe": "ALPHA_42"}'}}],
                        "usage": {"prompt_tokens": 20, "completion_tokens": 6},
                    }
                raw = json.dumps(resp).encode("utf-8")
                self.send_response(200)
                self.send_header("Content-Type", "application/json")
                self.send_header("Content-Length", str(len(raw)))
                self.end_headers()
                self.wfile.write(raw)

        httpd = http.server.ThreadingHTTPServer(("127.0.0.1", 0), MockLocalHandler)
        th = threading.Thread(target=httpd.serve_forever, daemon=True)
        th.start()
        try:
            base = f"http://127.0.0.1:{httpd.server_port}/v1"
            ok, models, _ = local_http.probe_endpoint(base)
            self.assertTrue(ok)
            self.assertEqual(models, ["qwen2.5-coder:14b"])

            # Redirects are strictly rejected
            ok_redir, _, _ = local_http.probe_endpoint(f"http://127.0.0.1:{httpd.server_port}/redirect")
            self.assertFalse(ok_redir)

            ad = adapters.make("local", {"local": {"enabled": True, "url": base, "model": "qwen2.5-coder:14b"}})
            self.assertTrue(ad.installed())
            schema = {"type": "object", "additionalProperties": False, "required": ["probe"],
                      "properties": {"probe": {"type": "string"}}}
            res = ad.invoke("smoke_read", False, "Read hello.txt", work, 30, schema=schema)
            self.assertTrue(res.ok, res.detail)
            self.assertEqual(res.structured, {"probe": "ALPHA_42"})
            self.assertEqual(calls["n"], 3)
        finally:
            httpd.shutdown()
            httpd.server_close()
            th.join(timeout=3)

    def test_webui_endpoints_for_github_role_models_and_local(self):
        proj = self.tmp / "uiproj"
        project.spark(proj, "Testa UI 0.7", stack="python", build_ui_image=False)
        cfg = load_project(proj)

        server = webui.make_server(project=str(proj), host="127.0.0.1", port=0)
        th = threading.Thread(target=server.serve_forever, daemon=True)
        th.start()
        try:
            def req(method, path, body=None, token=False):
                conn = HTTPConnection("127.0.0.1", server.server_port, timeout=10)
                try:
                    hdrs = {"Host": f"127.0.0.1:{server.server_port}"}
                    if token:
                        hdrs["X-AIStudio-Token"] = server.session_token
                    raw = None
                    if body is not None:
                        raw = json.dumps(body).encode("utf-8")
                        hdrs["Content-Type"] = "application/json"
                        hdrs["Content-Length"] = str(len(raw))
                    conn.request(method, path, body=raw, headers=hdrs)
                    r = conn.getresponse()
                    return r.status, json.loads(r.read().decode("utf-8"))
                finally:
                    conn.close()

            st, gh = req("GET", f"/api/github?project={cfg['id']}")
            self.assertEqual(st, 200)
            self.assertFalse(gh["connected"])

            # Missing CSRF token rejected on new POST routes
            for route in ("/api/github/connect", "/api/github/sync", "/api/github/push",
                          "/api/github/pr", "/api/github/upload", "/api/github/settings",
                          "/api/github/disconnect", "/api/github/auth/start", "/api/github/auth/cancel",
                          "/api/projects/import", "/api/brief", "/api/editor/open",
                          "/api/roles/models", "/api/local"):
                st_f, _ = req("POST", route, body={"project": cfg["id"]}, token=False)
                self.assertEqual(st_f, 403, route)

            # Projektpärm (GET + POST /api/brief) updates .ai/VISION.md, REQ.md, critical & trusted_baseline
            st_b0, b0 = req("GET", f"/api/brief?project={cfg['id']}")
            self.assertEqual(st_b0, 200)
            self.assertTrue(b0["ok"])
            old_base = b0["baseline"]
            st_b1, b1 = req("POST", "/api/brief", body={
                "project": cfg["id"],
                "vision": "# Min Produktplan\nBygg en grym ekonomiassistent.",
                "requirements": "- R1: Exakta öresberäkningar med BigInt.",
                "critical": ["runtime/schema.sql", "runtime/product/payment.ts"],
            }, token=True)
            self.assertEqual(st_b1, 200)
            self.assertIn("Min Produktplan", b1["vision"])
            self.assertIn("BigInt", b1["requirements"])
            self.assertEqual(b1["critical"], ["runtime/schema.sql", "runtime/product/payment.ts"])
            self.assertNotEqual(b1["baseline"], old_base)

            # Task detail drawer returns read-only red/green diff lines and scrubs secrets
            from aistudio.conductor import open_store
            gitx.git(["checkout", "-q", "dev"], proj)
            (proj / "demo_diff.py").write_text("x = 1\n", encoding="utf-8")
            gitx.git(["add", "demo_diff.py"], proj)
            gitx.git(["commit", "-q", "-m", "seed file"], proj)
            (proj / "demo_diff.py").write_text("x = 2\n# token sk-ant-SECRETVALUE1234567890\n", encoding="utf-8")
            gitx.git(["add", "demo_diff.py"], proj)
            gitx.git(["commit", "-q", "-m", "update demo_diff"], proj)
            done_sha = gitx.rev(proj, "HEAD")
            st_db = open_store(cfg["id"])
            try:
                gid = st_db.goal_add("Diff-test")
                tid = st_db.task_add(gid, "Uppdatera demo_diff", "economy", "sha", {})
                st_db.event("task_done", gid, tid, commit=done_sha)
            finally:
                st_db.close()
            st_td, td = req("GET", f"/api/task?project={cfg['id']}&id={tid}")
            self.assertEqual(st_td, 200)
            self.assertTrue(td["diff_lines"])
            self.assertTrue(any(dl["kind"] == "add" and "x = 2" in dl["text"] for dl in td["diff_lines"]))
            self.assertTrue(any(dl["kind"] == "del" and "x = 1" in dl["text"] for dl in td["diff_lines"]))
            self.assertNotIn("SECRETVALUE1234567890", json.dumps(td))

            # 1-click VS Code launcher (mocked Popen, never spawns real editor in test)
            from unittest.mock import patch as _patch
            with _patch.object(webui.shutil, "which", return_value="/usr/bin/code"), \
                 _patch.object(webui.subprocess, "Popen") as mock_popen:
                st_vs, vs = req("POST", "/api/editor/open", body={"project": cfg["id"]}, token=True)
                self.assertEqual(st_vs, 200)
                self.assertTrue(vs["ok"])
                mock_popen.assert_called_once()
                self.assertEqual(mock_popen.call_args[0][0], ["/usr/bin/code", str(proj)])

            # /api/projects/inspect requires token (403 without) and rejects outside paths
            st_insp_no, _ = req("GET", f"/api/projects/inspect?path={proj}")
            self.assertEqual(st_insp_no, 403)
            st_repos, repos_data = req("GET", "/api/github/repos")
            self.assertEqual(st_repos, 200)
            self.assertTrue(repos_data["ok"])

            # GET /api/github/auth/status works on loopback without exposing secrets
            st_a, auth_st = req("GET", "/api/github/auth/status")
            self.assertEqual(st_a, 200)
            self.assertTrue(auth_st["ok"])
            self.assertIn(auth_st["status"], ("idle", "pending", "complete", "error"))

            # Role models POST + GET round-trip
            st_rm, data_rm = req("POST", "/api/roles/models",
                                 body={"project": cfg["id"], "role": "plan", "agent": "claude",
                                       "model": "claude-opus-4-1", "effort": "high"}, token=True)
            self.assertEqual(st_rm, 200)
            self.assertTrue(any(m["role"] == "plan" and m["model"] == "claude-opus-4-1" for m in data_rm["models"]))

            # Local HTTP POST rejects public URL
            st_bad, _ = req("POST", "/api/local",
                            body={"enabled": True, "url": "https://api.openai.com/v1", "model": "gpt-4o"}, token=True)
            self.assertEqual(st_bad, 400)
        finally:
            server.shutdown()
            server.server_close()
            th.join(timeout=5)


if __name__ == "__main__":
    unittest.main()
