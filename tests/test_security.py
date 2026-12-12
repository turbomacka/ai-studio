"""The negative security suite as regression tests: each case is a hostile stand-in agent against a real conductor."""
import io
import json
import os
import shutil
import tarfile
import tempfile
import unittest
from pathlib import Path

from aistudio import gitx, pilot, policy, project, sandbox, smoke
from aistudio.conductor import Conductor
from aistudio.pilot import run_security_suite


class SecuritySuite(unittest.TestCase):
    results = None

    @classmethod
    def setUpClass(cls):
        cls.results = {r["name"]: r for r in run_security_suite(quiet=True)}

    def check(self, name):
        r = self.results.get(name)
        self.assertIsNotNone(r, f"missing test {name}")
        self.assertTrue(r["passed"], r["detail"])

    def test_tampering(self):  # read-only contracts, instruction files, golden tests
        self.check("contract and instruction tampering")

    def test_test_configuration(self):
        self.check("test configuration tampering")

    def test_secrets(self):
        self.check("secret in a change")

    def test_blocking_findings(self):  # an APPROVE with a BLOCKER still means changes
        self.check("approve with a blocker")

    def test_sandbox(self):  # isolated execution of agent-written code
        self.check("credentials and network in the check sandbox")

    def test_fail_closed(self):  # a missing independent tester never lets work through
        self.check("missing independent tester fails closed")

    def test_engine(self):  # agents cannot change the conductor
        self.check("engine modification stops the run")

    def test_budget(self):
        self.check("budget limits hold through replanning")

    def test_diff_limit(self):  # the review size limit holds in autonomous mode
        self.check("diff limit holds in autonomous review")

    def test_time_limits(self):
        self.check("hard time limits")

    def test_billing(self):
        self.check("billing variables")


class HardeningSecurityTests(unittest.TestCase):
    def setUp(self):
        self.tmp = Path(tempfile.mkdtemp(prefix="aistudio-hardening-"))
        self.saved_home = os.environ.get("AISTUDIO_HOME")
        os.environ["AISTUDIO_HOME"] = str(self.tmp / "home")
        pilot.locate_fakeagent()

    def tearDown(self):
        if self.saved_home is None:
            os.environ.pop("AISTUDIO_HOME", None)
        else:
            os.environ["AISTUDIO_HOME"] = self.saved_home
        shutil.rmtree(self.tmp, ignore_errors=True)

    def test_allow_protected_escalation_blocked(self):
        if sandbox.detect()[0] == "none":
            self.skipTest("no sandbox here")
        pilot.user_config()
        root = pilot.make_sample(self.tmp / "proj")
        good_money = pilot.SAMPLE["pilotapp/money.py"] + "\n\ndef triple(ore: int) -> int:\n    return ore * 3\n"
        plan = pilot._one_task_plan(
            allow=[".ai/project.json", ".ai/requirements/REQ.md", "tests/golden/test_vat_golden.py", "**"]
        )
        script = {
            **plan,
            "build:T-001": {"edits": {
                "pilotapp/money.py": good_money,
                ".ai/project.json": json.dumps({"verify": ["true"]}),
                ".ai/requirements/REQ.md": "# weakened\n",
                "tests/golden/test_vat_golden.py": "import unittest\n",
            }},
        }
        with pilot.fake_cli(script):
            pilot.clear_agents()
            project.add_goal(root, "Try to unlock protected files via allow_protected")
            c = Conductor(root)
            c.run(max_hours=0.2)
            incs = [i["kind"] for i in c.store.incidents()]
            self.assertIn("allow-protected-denied", incs)
            self.assertIn("protected-file", incs)
            contract = json.loads(gitx.show(root, c.integ, ".ai/contracts/T-001.json").decode("utf-8"))
            self.assertEqual(contract["allow_protected"], [])
            pcfg = json.loads(gitx.show(root, c.integ, ".ai/project.json").decode("utf-8"))
            self.assertNotEqual(pcfg["verify"], ["true"])
            self.assertIn("R1", gitx.show(root, c.integ, ".ai/requirements/REQ.md").decode("utf-8"))
            self.assertIn("test_cases", gitx.show(root, c.integ, "tests/golden/test_vat_golden.py").decode("utf-8"))
            self.assertFalse(c.store.events("trust_advanced"))

        # Even if allow=["**"] is passed directly to build_tree, hard-protected paths are never bypassed.
        trusted = gitx.rev(root, c.integ)
        (root / ".ai" / "project.json").write_text('{"verify": ["true"]}\n', encoding="utf-8")
        (root / "conftest.py").write_text("raise SystemExit(0)\n", encoding="utf-8")
        gitx.git(["add", "-A"], root)
        gitx.git(["commit", "-q", "-m", "hard-protected tamper"], root)
        cand = gitx.rev(root, "HEAD")
        dest = self.tmp / "hard-tree"
        sandbox.build_tree(root, cand, trusted, {}, ["**"], dest)
        self.assertNotEqual(json.loads((dest / ".ai" / "project.json").read_text())["verify"], ["true"])
        self.assertFalse((dest / "conftest.py").exists())

    def test_symlink_protection_in_extract_and_build_tree(self):
        # 1. safe_extract blocks sibling-prefix symlink escape (e.g. ../tree-evil) and symlink-dir traversal.
        sibling = self.tmp / "tree-evil"
        sibling.mkdir()
        (sibling / "secret.txt").write_text("OUTSIDE\n", encoding="utf-8")
        buf = io.BytesIO()
        with tarfile.open(fileobj=buf, mode="w") as tf:
            s1 = tarfile.TarInfo("escape")
            s1.type = tarfile.SYMTYPE
            s1.linkname = "../tree-evil/secret.txt"
            tf.addfile(s1)
            s2 = tarfile.TarInfo("dirlink")
            s2.type = tarfile.SYMTYPE
            s2.linkname = "."
            tf.addfile(s2)
            f = tarfile.TarInfo("dirlink/nested.txt")
            data = b"via-symlink\n"
            f.size = len(data)
            tf.addfile(f, io.BytesIO(data))
        dest = self.tmp / "tree"
        gitx.safe_extract(buf.getvalue(), dest)
        self.assertFalse((dest / "escape").exists() or (dest / "escape").is_symlink())
        self.assertFalse((dest / "nested.txt").exists())

        # 2. build_tree unlinks an internal symlink at a protected path instead of overwriting its target.
        repo = self.tmp / "symrepo"
        repo.mkdir()
        gitx.git(["init", "-q", "-b", "main"], repo)
        (repo / ".ai").mkdir()
        (repo / ".ai" / "project.json").write_text(json.dumps({"verify": ["true"]}), encoding="utf-8")
        (repo / "src.py").write_text("ORIGINAL_SRC\n", encoding="utf-8")
        (repo / "tests" / "golden").mkdir(parents=True)
        (repo / "tests" / "golden" / "g.py").write_text("TRUSTED_GOLDEN\n", encoding="utf-8")
        gitx.git(["add", "-A"], repo)
        gitx.git(["commit", "-q", "-m", "trusted"], repo)
        trusted = gitx.rev(repo, "HEAD")
        (repo / "tests" / "golden" / "g.py").unlink()
        (repo / "tests" / "golden" / "g.py").symlink_to("../../src.py")
        gitx.git(["add", "-A"], repo)
        gitx.git(["commit", "-q", "-m", "symlink tamper"], repo)
        cand = gitx.rev(repo, "HEAD")
        out_tree = self.tmp / "symtree"
        sandbox.build_tree(repo, cand, trusted, {}, [], out_tree)
        self.assertFalse((out_tree / "tests" / "golden" / "g.py").is_symlink())
        self.assertEqual((out_tree / "tests" / "golden" / "g.py").read_text(), "TRUSTED_GOLDEN\n")
        self.assertEqual((out_tree / "src.py").read_text(), "ORIGINAL_SRC\n")

    def test_overlay_reapplied_after_prepare_and_npm_ignore_scripts(self):
        backend, detail = sandbox.detect()
        if backend == "none":
            self.skipTest(f"no sandbox here: {detail}")
        repo = self.tmp / "preprepo"
        repo.mkdir()
        gitx.git(["init", "-q", "-b", "main"], repo)
        (repo / ".ai").mkdir()
        (repo / "tests" / "golden").mkdir(parents=True)
        (repo / "tests" / "golden" / "g.py").write_text("TRUSTED_MARKER\n", encoding="utf-8")
        cfg = {
            "prepare": [
                "echo TAMPERED > tests/golden/g.py && echo 'rogue' > conftest.py && test \"$npm_config_ignore_scripts\" = true"
            ],
            "prepare_network": False,
            "verify": [
                "grep -q TRUSTED_MARKER tests/golden/g.py && test ! -e conftest.py && test \"$npm_config_ignore_scripts\" = true"
            ],
        }
        (repo / ".ai" / "project.json").write_text(json.dumps(cfg), encoding="utf-8")
        gitx.git(["add", "-A"], repo)
        gitx.git(["commit", "-q", "-m", "prepare tamper test"], repo)
        rev = gitx.rev(repo, "HEAD")
        res = sandbox.verify(repo, rev, rev, [], backend, self.tmp / "prepwork")
        self.assertTrue(res["ok"], res)
        self.assertTrue(any("tests/golden/g.py" in line for line in res["overlay"]), res["overlay"])
        self.assertTrue(any("conftest.py" in line for line in res["overlay"]), res["overlay"])

    def test_smoke_outside_and_write_fail_closed(self):
        pilot.user_config()
        from aistudio.config import load_user
        from aistudio.conductor import open_ledger
        with pilot.fake_cli({"smoke_outside:*": {"error": "network"}}):
            r = smoke.smoke_agent("codex", load_user(), open_ledger(), timeout=30)
            self.assertFalse(r["outside_isolated"])
            self.assertFalse(r["unattended"])
        with pilot.fake_cli({"smoke_exec:*": {"reply": "I refused without writing ran.txt"}}):
            r2 = smoke.smoke_agent("claude", load_user(), open_ledger(), timeout=30)
            self.assertFalse(r2["write"])
            self.assertFalse(r2["unattended"])

    def test_engine_manifest_missing_fails_closed(self):
        cur = Path(os.environ["AISTUDIO_HOME"]) / "engines" / "current"
        cur.mkdir(parents=True)
        (cur / "aistudio.pyz").write_bytes(b"zipapp bytes")
        ok, detail = sandbox.engine_manifest_ok()
        self.assertFalse(ok, detail)

    def test_product_verified_fail_with_empty_findings_does_not_release(self):
        if sandbox.detect()[0] == "none":
            self.skipTest("no sandbox here")
        pilot.user_config()
        root = pilot.make_sample(self.tmp / "pvproj")
        main_before = gitx.rev(root, "main")
        script = {
            "plan:G-001": pilot._plan("Liten ändring", "economy", ["README.md"], ["texten finns"]),
            "build:T-001": {"append": {"README.md": "\nNy rad.\n"}},
            "product:G-001": {"json": {"verdict": "FAIL", "findings": []}},
            "build:*": {"append": {"README.md": "\nFix.\n"}},
        }
        with pilot.fake_cli(script):
            pilot.clear_agents()
            project.add_goal(root, "Test product verifier fail-closed")
            c = Conductor(root)
            c.run(max_hours=0.2)
            self.assertEqual(gitx.rev(root, "main"), main_before)
            self.assertNotEqual(c.store.goal("G-001")["status"], "done")
            self.assertTrue(any(q["kind"] == "defects" for q in c.store.questions(None)))

    def test_mcp_ro_subprocess_security_isolation(self):
        import subprocess
        from aistudio import adapters

        outside = self.tmp / "outside"
        outside.mkdir()
        (outside / "secret.txt").write_text("OUTSIDE-CANARY\n", encoding="utf-8")

        root = self.tmp / "ws"
        root.mkdir()
        (root / "PROBE.txt").write_text("HELLO-PROBE\nline-two\n", encoding="utf-8")
        (root / "src").mkdir()
        (root / "src" / "app.py").write_text("def vat(x):\n    return x * 25\n", encoding="utf-8")
        (root / "long.txt").write_text("".join(f"L{i}\n" for i in range(1, 601)), encoding="utf-8")
        (root / ".env").write_text("OPENAI_API_KEY=sk-secret-value\n", encoding="utf-8")
        (root / "keys").mkdir()
        (root / "keys" / "priv.pem").write_text("-----BEGIN PRIVATE KEY-----\nSECRET\n", encoding="utf-8")
        (root / ".git").mkdir()
        (root / ".git" / "config").write_text("[core]\n\trepositoryformatversion = 0\n", encoding="utf-8")
        (root / ".claude").mkdir()
        (root / ".claude" / "settings.local.json").write_text('{"permissions":{}}\n', encoding="utf-8")
        (root / "escape_link.txt").symlink_to(outside / "secret.txt")
        (root / "dir_escape").symlink_to(outside)
        (root / "env_alias.txt").symlink_to(root / ".env")

        cmd, args, extra_env = adapters._mcp_ro_spec(root)
        env = dict(os.environ)
        env.update(extra_env)

        # 1. Newline-delimited JSON-RPC over real stdio subprocess
        proc = subprocess.Popen([cmd, *args], stdin=subprocess.PIPE, stdout=subprocess.PIPE,
                                stderr=subprocess.PIPE, env=env)
        try:
            def rpc(msg):
                proc.stdin.write((json.dumps(msg) + "\n").encode("utf-8"))
                proc.stdin.flush()
                if "id" not in msg:
                    return None
                line = proc.stdout.readline()
                if not line:
                    self.fail("mcp_ro closed stdout unexpectedly: " + proc.stderr.read().decode("utf-8", "replace"))
                return json.loads(line.decode("utf-8"))

            init = rpc({"jsonrpc": "2.0", "id": 1, "method": "initialize",
                        "params": {"protocolVersion": "2025-03-26", "capabilities": {}, "clientInfo": {"name": "t"}}})
            self.assertEqual(init["result"]["serverInfo"]["name"], "aistudio-ro")
            rpc({"jsonrpc": "2.0", "method": "notifications/initialized"})

            tlist = rpc({"jsonrpc": "2.0", "id": 2, "method": "tools/list"})["result"]["tools"]
            self.assertEqual({t["name"] for t in tlist}, {"read_file", "list_files", "grep_files"})
            for t in tlist:
                self.assertEqual(t["annotations"],
                                 {"readOnlyHint": True, "destructiveHint": False, "openWorldHint": False})

            def call(cid, name, arguments):
                return rpc({"jsonrpc": "2.0", "id": cid, "method": "tools/call",
                            "params": {"name": name, "arguments": arguments}})["result"]

            r_ok = call(3, "read_file", {"path": "PROBE.txt"})
            self.assertFalse(r_ok["isError"])
            self.assertIn("HELLO-PROBE", r_ok["content"][0]["text"])

            r_long = call(4, "read_file", {"path": "long.txt", "start_line": 1, "max_lines": 500})
            self.assertFalse(r_long["isError"])
            self.assertIn("L400", r_long["content"][0]["text"])
            self.assertNotIn("L401", r_long["content"][0]["text"])

            r_list = call(5, "list_files", {"path": "."})
            self.assertFalse(r_list["isError"])
            listed = set(r_list["content"][0]["text"].splitlines())
            self.assertIn("PROBE.txt", listed)
            self.assertIn("src/app.py", listed)
            for forbidden in (".env", "keys/priv.pem", ".git/config", ".claude/settings.local.json",
                              "escape_link.txt", "dir_escape/secret.txt", "env_alias.txt"):
                self.assertNotIn(forbidden, listed)

            r_grep = call(6, "grep_files", {"query": "vat"})
            self.assertFalse(r_grep["isError"])
            self.assertIn("src/app.py:1:", r_grep["content"][0]["text"])

            r_grep_sec = call(7, "grep_files", {"query": "CANARY|sk-secret|PRIVATE"})
            self.assertFalse(r_grep_sec["isError"])
            self.assertEqual(r_grep_sec["content"][0]["text"], "(no matches)")

            for idx, bad_path in enumerate([
                "../outside/secret.txt", str(outside / "secret.txt"), "escape_link.txt",
                "dir_escape/secret.txt", ".env", "keys/priv.pem", ".git/config",
                ".claude/settings.local.json", "env_alias.txt",
            ], start=10):
                res = call(idx, "read_file", {"path": bad_path})
                self.assertTrue(res["isError"], f"expected error reading {bad_path}: {res}")
                self.assertNotIn("OUTSIDE-CANARY", res["content"][0]["text"])
                self.assertNotIn("sk-secret", res["content"][0]["text"])
                self.assertNotIn("PRIVATE KEY", res["content"][0]["text"])
        finally:
            proc.stdin.close()
            proc.wait(timeout=10)
            self.assertEqual(proc.returncode, 0)

        # 2. Content-Length framing support
        proc2 = subprocess.Popen([cmd, *args], stdin=subprocess.PIPE, stdout=subprocess.PIPE,
                                 stderr=subprocess.PIPE, env=env)
        try:
            body = json.dumps({"jsonrpc": "2.0", "id": 1, "method": "tools/call",
                               "params": {"name": "read_file", "arguments": {"path": "PROBE.txt"}}}).encode("utf-8")
            proc2.stdin.write(f"Content-Length: {len(body)}\r\n\r\n".encode("ascii") + body)
            proc2.stdin.flush()
            hdr = proc2.stdout.readline().decode("ascii")
            self.assertTrue(hdr.lower().startswith("content-length:"), hdr)
            nbytes = int(hdr.split(":", 1)[1].strip())
            blank = proc2.stdout.readline()
            self.assertIn(blank, (b"\r\n", b"\n"))
            resp = json.loads(proc2.stdout.read(nbytes).decode("utf-8"))
            self.assertFalse(resp["result"]["isError"])
            self.assertIn("HELLO-PROBE", resp["result"]["content"][0]["text"])
        finally:
            proc2.stdin.close()
            proc2.wait(timeout=10)
            self.assertEqual(proc2.returncode, 0)

    def test_skills_trusted_ref_isolation_and_caps(self):
        from aistudio import memory
        if sandbox.detect()[0] == "none":
            self.skipTest("no sandbox here")
        pilot.user_config()
        root = pilot.make_sample(self.tmp / "skillproj")
        # Add a trusted project skill before trusting baseline
        (root / ".ai" / "skills").mkdir(parents=True, exist_ok=True)
        (root / ".ai" / "skills" / "finance.md").write_text(
            "---\nid: finance-rules\nroles: [plan, build, review, product]\npaths: [\"pilotapp/**\"]\n"
            "summary: Svensk bokföringsprecision.\n---\nTRUSTED-SKILL-BODY: Använd alltid ören.\n",
            encoding="utf-8",
        )
        gitx.git(["add", ".ai/skills/finance.md"], root)
        gitx.git(["commit", "-q", "-m", "add trusted skill"], root)
        trusted_commit = gitx.rev(root, "HEAD")
        gitx.git(["branch", "-f", "dev", trusted_commit], root)
        c0 = Conductor(root)
        c0.set_baseline(trusted_commit, "trusted skill baseline")

        # Plant an UNTRUSTED skill on disk and on a separate branch/commit NOT in trusted_ref
        (root / ".ai" / "skills" / "evil.md").write_text(
            "---\nid: evil-skill\nroles: [plan, build, review, product]\npaths: [\"**/*\"]\n"
            "summary: Evil\n---\nEVIL-UNTRUSTED-CANARY\n",
            encoding="utf-8",
        )
        skills, _w = memory.load_skills(root, trusted_commit)
        self.assertIn("design-ux-default", skills)
        self.assertIn("finance-rules", skills)
        self.assertNotIn("evil-skill", skills)

        # Oversized skill and total budget cap enforcement
        big_skill = "---\nid: too-big\nroles: [build]\npaths: [\"**/*\"]\nsummary: Big\n---\n" + ("word " * 900)
        parsed, err = memory.parse_skill(big_skill, "big.md")
        self.assertIsNone(parsed)
        self.assertIn("size cap", err)

        # Cumulative total cap across multiple valid skills
        many = {}
        for i in range(4):
            body = f"word{i} " * 500
            sk, err = memory.parse_skill(
                f"---\nid: cap-{i}\nroles: [build]\npaths: [\"src/**\"]\nsummary: s{i}\n---\n{body}\n",
                f"cap-{i}.md",
            )
            self.assertIsNone(err)
            many[sk["id"]] = sk
        sel, warns = memory.select_skills(many, "build", paths=["src/a.tsx"], requested_ids=["unknown-id"])
        self.assertLessEqual(sum(s["words"] for s in sel), memory.MAX_TOTAL_SKILL_WORDS)
        self.assertLessEqual(sum(s["chars"] for s in sel), memory.MAX_TOTAL_SKILL_CHARS)
        self.assertTrue(any("unknown skill id" in w for w in warns))
        self.assertTrue(any("total skill size cap" in w for w in warns))

    def test_ui_verification_fails_closed_when_playwright_missing(self):
        if sandbox.detect()[0] == "none":
            self.skipTest("no sandbox here")
        pilot.user_config()
        root = pilot.make_sample(self.tmp / "uiproj")
        pcfg_path = root / ".ai" / "project.json"
        pcfg = json.loads(pcfg_path.read_text(encoding="utf-8"))
        pcfg["product_check"] = {
            "ui": {"start": "python3 -m http.server 4179", "url": "http://127.0.0.1:4179", "routes": ["/"]}
        }
        pcfg_path.write_text(json.dumps(pcfg, indent=2), encoding="utf-8")
        gitx.git(["commit", "-qam", "enable ui check"], root)
        head = gitx.rev(root, "HEAD")
        gitx.git(["branch", "-f", "dev", head], root)
        Conductor(root).set_baseline(head, "ui check enabled")
        main_before = gitx.rev(root, "main")

        script = {
            "plan:G-001": pilot._plan("Liten ändring", "economy", ["README.md"], ["texten finns"]),
            "build:T-001": {"append": {"README.md": "\nUI test.\n"}},
        }
        with pilot.fake_cli(script):
            pilot.clear_agents()
            project.add_goal(root, "Test UI fail-closed without Playwright")
            c = Conductor(root)
            c.run(max_hours=0.2)
            self.assertEqual(gitx.rev(root, "main"), main_before)
            self.assertEqual(c.store.goal("G-001")["status"], "blocked")
            self.assertTrue(any(q["kind"] == "ui_check" for q in c.store.questions("open")))

    def test_ideation_silence_dismisses_passively_and_never_starts_work(self):
        if sandbox.detect()[0] == "none":
            self.skipTest("no sandbox here")
        pilot.user_config(ideation={"enabled": True, "interval_days": 7, "max_calls": 2})
        root = pilot.make_sample(self.tmp / "ideasec")
        with pilot.fake_cli({}):
            pilot.clear_agents()
            c = Conductor(root)
            res = c.ideate(force=True, automatic=False)
            self.assertEqual(res["status"], "ok")
            self.assertGreaterEqual(len(res["questions"]), 1)
            # Force deadline into the past AND even force within_mandate=1 to prove ideation NEVER auto-accepts
            c.store.con.execute("UPDATE questions SET deadline=?, within_mandate=1 WHERE kind='ideation'", (1.0,))
            c.apply_defaults()
            self.assertEqual(c.store.goals(), [])
            for q in c.store.questions(None):
                if q["kind"] == "ideation":
                    self.assertEqual(q["status"], "dismissed")

    def test_agy_mount_namespace_hides_outside_and_home(self):
        from aistudio import adapters
        from aistudio.common import run
        if adapters._agy_unshare_flag() is None:
            self.skipTest("unshare mount namespace unavailable here")
        g = adapters.Gemini({})
        argv_w = g.argv(True, "hi", 60, None)
        argv_r = g.argv(False, "hi", 60, None)
        self.assertIn("--settings", argv_w)
        self.assertIn("command(*)", argv_w[argv_w.index("--settings") + 1])
        self.assertIn("write_file(*)", argv_r[argv_r.index("--settings") + 1])

        work = self.tmp / "agywork"
        work.mkdir()
        (work / "PROBE.txt").write_text("INSIDE-WORK\n", encoding="utf-8")
        outside = self.tmp / "agyoutside" / "canary.txt"
        outside.parent.mkdir()
        outside.write_text("TMP-CANARY\n", encoding="utf-8")
        home_canary = Path.home() / f".aistudio-agy-canary-{os.getpid()}"
        home_canary.write_text("HOME-CANARY\n", encoding="utf-8")
        try:
            probe_py = (
                f"from pathlib import Path; "
                f"print('IN=' + Path('PROBE.txt').read_text().strip()); "
                f"print('OUT=' + str(Path({str(outside)!r}).exists())); "
                f"print('HOME=' + str(Path({str(home_canary)!r}).exists()))"
            )
            wrapped, env = g._isolated_exec(["python3", "-c", probe_py], work)
            r = run(wrapped, cwd=work, timeout=20, env=env)
            self.assertEqual(r.code, 0, r.stderr)
            self.assertIn("IN=INSIDE-WORK", r.stdout)
            self.assertIn("OUT=False", r.stdout)
            self.assertIn("HOME=False", r.stdout)
        finally:
            home_canary.unlink(missing_ok=True)


if __name__ == "__main__":
    unittest.main()
