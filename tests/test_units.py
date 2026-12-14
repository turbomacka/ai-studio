"""Unit tests for the policy, state, adapters, git safety and sandbox. Each known teamkit flaw has a test here or
in test_security.py; the comment on each test names the flaw it guards against."""
import json
import os
import shutil
import subprocess
import tempfile
import time
import unittest
from pathlib import Path

from aistudio import adapters, gitx, policy, sandbox
from aistudio.common import extract_json, parse_reset, redact, run, schema_errors, secret_hits
from aistudio.store import Ledger, Store


class TempHome(unittest.TestCase):
    def setUp(self):
        self.tmp = Path(tempfile.mkdtemp(prefix="aistudio-unit-"))
        self.saved = os.environ.get("AISTUDIO_HOME")
        os.environ["AISTUDIO_HOME"] = str(self.tmp / "home")

    def tearDown(self):
        if self.saved is None:
            os.environ.pop("AISTUDIO_HOME", None)
        else:
            os.environ["AISTUDIO_HOME"] = self.saved
        shutil.rmtree(self.tmp, ignore_errors=True)


class PolicyTest(unittest.TestCase):
    def test_denied_instruction_files_anywhere(self):  # flaw: alternative instruction files and local settings
        for p in ("AGENTS.override.md", "src/AGENTS.override.md", "src/AGENTS.md", "CLAUDE.local.md",
                  ".claude/settings.local.json", "a/.mcp.json", ".codex/config.toml", "GEMINI.md", ".husky/pre-commit"):
            self.assertTrue(policy.is_denied(p), p)
        for p in ("AGENTS.md", "CLAUDE.md", "src/app.py", "README.md"):
            self.assertFalse(policy.is_denied(p), p)

    def test_protected_paths(self):  # flaw: contracts and golden tests writable by the builder
        cfg = {}
        for p in (".ai/contracts/T-001.json", "tests/golden/test_x.py", "tests/__init__.py", "conftest.py"):
            self.assertTrue(policy.match(p, policy.protected_patterns(cfg)), p)

    def test_classify_reaches_critical_through_imports(self):
        files = {"app/money.py": "X = 1\n", "app/helper.py": "def f():\n    return 1\n",
                 "app/report.py": "from app.money import X\nfrom app import helper\n", "docs/a.md": "# a\n"}
        cfg = {"critical": ["app/money.py"]}
        read = files.get
        tier, why = policy.classify(cfg, [("M", "docs/a.md")], "", read, list(files), "economy")
        self.assertEqual(tier, "economy", why)
        cfg2 = {"critical": ["app/report.py"]}
        tier, why = policy.classify(cfg2, [("M", "app/helper.py")], "+    return 2\n", read, list(files), "economy")
        self.assertEqual(tier, "critical", why)  # helper is outside the critical folder but report imports it
        tier, _ = policy.classify(cfg, [("M", "pyproject.toml")], "", read, list(files), "economy")
        self.assertEqual(tier, "professional")
        tier, _ = policy.classify(cfg, [("M", "tests/conftest.py")], "", read, list(files), "economy")
        self.assertEqual(tier, "critical")

    def test_tier_never_drops_below_plan(self):
        tier, _ = policy.classify({}, [("M", "README.md")], "", lambda p: "", ["README.md"], "critical")
        self.assertEqual(tier, "critical")

    def test_unparseable_source_is_conservative(self):
        files = {"app/x.py": "def (:\n", "app/money.py": "X=1\n"}
        tier, why = policy.classify({"critical": ["app/money.py"]}, [("M", "app/x.py")], "", files.get, list(files),
                                    "economy")
        self.assertEqual(tier, "critical", why)


class HelpersTest(unittest.TestCase):
    def test_secrets_and_redaction(self):
        text = "key OPENAI_API_KEY=sk-proj-abcdefghijklmnopqrstuvwxyz0123 and ya29.abcdefghijklmnopqrstuvwxyz"
        self.assertTrue(secret_hits(text))
        self.assertNotIn("sk-proj-abcdef", redact(text))

    def test_parse_reset(self):
        self.assertAlmostEqual(parse_reset("Try again in 5 minutes") - time.time(), 300, delta=5)
        self.assertEqual(parse_reset("Claude AI usage limit reached|1900000000"), 1900000000.0)
        self.assertIsNone(parse_reset("all good"))

    def test_schema(self):
        schema = {"type": "object", "required": ["verdict"], "properties": {"verdict": {"enum": ["APPROVE"]}}}
        self.assertEqual(schema_errors(schema, {"verdict": "APPROVE"}), [])
        self.assertTrue(schema_errors(schema, {"verdict": "NO"}))
        self.assertEqual(extract_json('text ```json\n{"a": 1}\n``` more'), {"a": 1})

    def test_hard_timeout_kills_the_process_tree(self):  # flaw: checks without time limits
        t0 = time.time()
        r = run(["sh", "-c", "sleep 300 & sleep 300"], timeout=1)
        self.assertTrue(r.timed_out)
        self.assertLess(time.time() - t0, 15)
        time.sleep(0.5)
        left = subprocess.run(["pgrep", "-f", "sleep 300"], stdout=subprocess.PIPE).stdout.strip()
        self.assertFalse(left, "a child survived the time limit")


class LedgerTest(TempHome):
    def test_quota_is_shared_by_projects(self):  # flaw: quota state stored per project
        a = Ledger(Path(os.environ["AISTUDIO_HOME"]) / "ledger.db")
        b = Ledger(Path(os.environ["AISTUDIO_HOME"]) / "ledger.db")
        a.cooldown("codex", time.time() + 600, "limit in project A")
        self.assertGreater(b.quota_until("codex"), time.time() + 500)

    def test_budget_is_never_refunded_or_reset(self):
        s = Store(self.tmp / "state.db")
        s.budget_set("goal", "G-001", None, 5, 100)
        s.charge([("goal", "G-001")], calls=5)
        s.budget_set("goal", "G-001", None, 50, 1000)  # a replan must not create new budget
        self.assertTrue(s.exhausted([("goal", "G-001")]))
        s.op_begin("build:T-1:0", "build", "G-001", "T-1", "claude")
        self.assertEqual([o["key"] for o in s.interrupted_ops()], ["build:T-1:0"])


class GitSafetyTest(TempHome):
    def repo(self):
        r = self.tmp / "repo"
        r.mkdir()
        gitx.git(["init", "-q", "-b", "main"], r)
        (r / "a.txt").write_text("1\n")
        gitx.git(["add", "-A"], r)
        gitx.git(["commit", "-q", "-m", "one"], r)
        return r

    def test_advance_is_fast_forward_only(self):  # flaw: unverified updates of dev and main
        r = self.repo()
        base = gitx.rev(r, "HEAD")
        gitx.git(["checkout", "-q", "-b", "side"], r)
        (r / "a.txt").write_text("2\n")
        gitx.git(["commit", "-q", "-am", "two"], r)
        side = gitx.rev(r, "HEAD")
        gitx.git(["checkout", "-q", "main"], r)
        gitx.git(["checkout", "-q", "-b", "other"], r)
        (r / "b.txt").write_text("x\n")
        gitx.git(["add", "-A"], r)
        gitx.git(["commit", "-q", "-m", "other"], r)
        other = gitx.rev(r, "HEAD")
        gitx.git(["checkout", "-q", "main"], r)
        self.assertEqual(gitx.advance_branch(r, "main", side, base), "")
        self.assertIn("not a fast-forward", gitx.advance_branch(r, "main", other, side))
        self.assertIn("moved", gitx.advance_branch(r, "main", other, base))

    def test_hooks_never_run(self):
        r = self.repo()
        hook = r / ".git" / "hooks" / "pre-commit"
        marker = self.tmp / "hook-ran"
        hook.write_text(f"#!/bin/sh\ntouch {marker}\n")
        hook.chmod(0o755)
        (r / "a.txt").write_text("3\n")
        gitx.git(["commit", "-q", "-am", "three"], r)
        self.assertFalse(marker.exists())


class SandboxTest(TempHome):
    def test_overlay_uses_trusted_test_files(self):  # flaw: verification trusting the candidate's test setup
        r = self.tmp / "repo"
        r.mkdir()
        gitx.git(["init", "-q", "-b", "main"], r)
        (r / ".ai").mkdir()
        (r / ".ai" / "project.json").write_text(json.dumps({"verify": ["true"]}))
        (r / "tests" / "golden").mkdir(parents=True)
        (r / "tests" / "golden" / "g.py").write_text("TRUSTED\n")
        gitx.git(["add", "-A"], r)
        gitx.git(["commit", "-q", "-m", "trusted"], r)
        trusted = gitx.rev(r, "HEAD")
        (r / "tests" / "golden" / "g.py").write_text("TAMPERED\n")
        (r / "conftest.py").write_text("skip everything\n")
        gitx.git(["add", "-A"], r)
        gitx.git(["commit", "-q", "-m", "candidate"], r)
        cand = gitx.rev(r, "HEAD")
        dest = self.tmp / "tree"
        changes = sandbox.build_tree(r, cand, trusted, {}, [], dest)
        self.assertEqual((dest / "tests" / "golden" / "g.py").read_text(), "TRUSTED\n")
        self.assertFalse((dest / "conftest.py").exists())
        self.assertEqual(len(changes), 2)

    def test_sandbox_hides_home_and_network(self):  # flaw: agent code running with the conductor's rights
        backend, detail = sandbox.detect()
        if backend == "none":
            self.skipTest(f"no sandbox here: {detail}")
        tree = self.tmp / "t"
        tree.mkdir()
        canary = Path.home() / f".aistudio-unit-canary-{os.getpid()}"
        canary.write_text("SECRET\n")
        try:
            r = sandbox.run_in_sandbox(backend, tree, f"cat {canary} 2>&1; python3 -c \"import socket; "
                                       "socket.create_connection(('1.1.1.1', 53), 2)\" 2>&1 | tail -1", 30)
        finally:
            canary.unlink()
        self.assertNotIn("SECRET", r.stdout + r.stderr)
        self.assertRegex(r.stdout + r.stderr, r"(?i)unreachable|network|errno")


    def test_prepare_step_gets_network_only_when_allowed(self):  # dependencies install before offline checks
        backend, detail = sandbox.detect()
        if backend == "none":
            self.skipTest(f"no sandbox here: {detail}")
        if sum(1 for line in Path("/proc/net/dev").read_text().splitlines() if ":" in line) <= 1:
            self.skipTest("this process has no network to share (it already runs in an offline sandbox)")
        r = self.tmp / "repo"
        r.mkdir()
        gitx.git(["init", "-q", "-b", "main"], r)
        (r / ".ai").mkdir()
        cfg = {"prepare": ["mkdir -p deps && echo ok > deps/marker && test $(grep -c ':' /proc/net/dev) -gt 1"],
               "prepare_network": True,
               "verify": ["test -f deps/marker", "test $(grep -c ':' /proc/net/dev) -eq 1"]}
        (r / ".ai" / "project.json").write_text(json.dumps(cfg))
        gitx.git(["add", "-A"], r)
        gitx.git(["commit", "-q", "-m", "c1"], r)
        c1 = gitx.rev(r, "HEAD")
        res = sandbox.verify(r, c1, c1, [], backend, self.tmp / "w1")
        self.assertTrue(res["ok"], res)  # prepare saw the network, the checks did not
        cfg["prepare_network"] = False
        (r / ".ai" / "project.json").write_text(json.dumps(cfg))
        gitx.git(["commit", "-qam", "c2"], r)
        c2 = gitx.rev(r, "HEAD")
        res = sandbox.verify(r, c2, c2, [], backend, self.tmp / "w2")
        self.assertFalse(res["ok"])
        self.assertEqual(res.get("error_kind"), "prepare")


class BaselineGateTest(TempHome):
    def test_broken_starting_point_blocks_planning_without_agent_calls(self):
        from aistudio import pilot, project
        from aistudio.conductor import Conductor
        if sandbox.detect()[0] == "none":
            self.skipTest("no sandbox here")
        pilot.locate_fakeagent()
        pilot.user_config()
        root = pilot.make_sample(self.tmp / "proj", verify=["python3 -c 'raise SystemExit(1)'"])
        project.add_goal(root, "Anything at all")
        with pilot.fake_cli({}) as fk:
            pilot.clear_agents()
            before = len(pilot.fake_log(fk))
            c = Conductor(root)
            self.assertEqual(c.run(max_hours=0.1), 3)
            self.assertEqual(len(pilot.fake_log(fk)), before)  # nobody was asked to plan on a broken base
            qs = [q for q in c.store.questions("open") if q["kind"] == "baseline"]
            self.assertEqual(len(qs), 1)
            self.assertEqual(c.run(max_hours=0.1), 3)  # asking again creates no second question
            self.assertEqual(len([q for q in c.store.questions("open") if q["kind"] == "baseline"]), 1)


class ForeverModeTest(TempHome):
    def test_forever_mode_picks_up_a_goal_queued_while_idle(self):
        import threading
        from aistudio import pilot, project
        from aistudio.conductor import Conductor
        if sandbox.detect()[0] == "none":
            self.skipTest("no sandbox here")
        pilot.locate_fakeagent()
        pilot.user_config(idle_poll_seconds=0.5)
        root = pilot.make_sample(self.tmp / "proj")
        script = {"plan:G-001": pilot._plan("Liten ändring", "economy", ["README.md"], ["texten finns"]),
                  "build:T-001": {"append": {"README.md": "\nMer text.\n"}}}
        with pilot.fake_cli(script):
            pilot.clear_agents()
            c = Conductor(root)
            timer = threading.Timer(1.0, lambda: project.add_goal(root, "Lägg till en rad i README"))
            timer.start()
            rc = c.run(max_hours=0.008, forever=True)  # about 29 seconds (headroom for Podman)
            timer.join()
            g = c.store.goal("G-001")
            self.assertEqual(rc, 0)
            self.assertIsNotNone(g)
            self.assertEqual(g["status"], "done", g)


class ServiceTest(TempHome):
    def test_run_all_keeps_teams_running_and_restarts_them_after_an_engine_change(self):
        import threading
        from aistudio import pilot, project, service
        from aistudio.common import write_json
        if sandbox.detect()[0] == "none":
            self.skipTest("no sandbox here")
        pilot.locate_fakeagent()
        pilot.user_config(idle_poll_seconds=0.5)
        root = pilot.make_sample(self.tmp / "proj")
        project.add_goal(root, "Lägg till en rad i README")
        script = {"plan:G-001": pilot._plan("Liten ändring", "economy", ["README.md"], ["texten finns"]),
                  "build:T-001": {"append": {"README.md": "\nMer text.\n"}}}
        service.register(root)
        self.assertEqual(service.registered(), [str(root)])

        def new_engine():
            cur = Path(os.environ["AISTUDIO_HOME"]) / "engines" / "current"
            cur.mkdir(parents=True, exist_ok=True)
            write_json(cur / "MANIFEST.json", {"version": "9.9.9", "source_sha": "new", "files": {}})

        with pilot.fake_cli(script):
            pilot.clear_agents()
            timer = threading.Timer(9.0, new_engine)
            timer.start()
            rc = service.run_all(poll=0.5, max_hours=0.006)  # about 22 seconds
            timer.join()
        from aistudio.conductor import open_store
        from aistudio.config import load_project
        pid = load_project(root)["id"]
        self.assertEqual(rc, 0)
        self.assertEqual(open_store(pid).goal("G-001")["status"], "done")
        log = (Path(os.environ["AISTUDIO_HOME"]) / "projects" / pid / "run.log").read_text()
        self.assertEqual(log.count("started by aistudio run-all"), 2, log[-2000:])


class CliUpdateTest(TempHome):
    def test_an_updated_cli_is_probed_again_before_unattended_use(self):  # adapters: changes in CLI versions
        from aistudio import pilot
        from aistudio.conductor import Conductor
        pilot.locate_fakeagent()
        pilot.user_config()
        root = pilot.make_sample(self.tmp / "proj")
        with pilot.fake_cli({}) as fk:
            pilot.clear_agents()
            c = Conductor(root)
            self.assertTrue(c.unattended_ok("codex"))
            before = len(pilot.fake_log(fk))
            os.environ["AISTUDIO_FAKE_VERSION"] = "0.0.2"
            try:
                c._version_checked = {}
                self.assertTrue(c.unattended_ok("codex"))
            finally:
                os.environ.pop("AISTUDIO_FAKE_VERSION", None)
            probes = [e for e in pilot.fake_log(fk)[before:] if (e.get("role") or "").startswith("smoke")]
            self.assertEqual(len(probes), 3)
            self.assertEqual(c.ledger.capability("codex")["version"], "fake-codex 0.0.2")


class MandateTest(TempHome):
    def _setup(self, mandate):
        from aistudio import pilot, project
        from aistudio.common import home, read_json, write_json
        if sandbox.detect()[0] == "none":
            self.skipTest("no sandbox here")
        pilot.locate_fakeagent()
        pilot.user_config()
        cfg = read_json(home() / "config.json", {})
        cfg["mandate"] = mandate
        write_json(home() / "config.json", cfg)
        root = pilot.make_sample(self.tmp / "proj")
        project.add_goal(root, "Lägg till en rad i README")
        script = {"plan:G-001": pilot._plan("Liten ändring", "economy", ["README.md"], ["texten finns"]),
                  "build:T-001": {"append": {"README.md": "\nMer text.\n"}}}
        return root, script

    def test_silence_grants_no_unattended_use(self):  # mandate: silence never expands it
        from aistudio import pilot
        from aistudio.common import Fail
        from aistudio.conductor import Conductor
        root, script = self._setup({})
        with pilot.fake_cli(script):
            pilot.clear_agents()
            c = Conductor(root)
            self.assertFalse(c.unattended_ok("codex"))
            with self.assertRaises(Fail):
                c.run(max_hours=0.05)

    def test_release_waits_for_decision_d6_and_follows_the_answer(self):
        from aistudio import gitx, pilot, project
        from aistudio.conductor import Conductor
        on = {"accepted": "test"}
        root, script = self._setup({"claude": on, "codex": on, "gemini": on})
        with pilot.fake_cli(script):
            pilot.clear_agents()
            c = Conductor(root)
            main_before = gitx.rev(root, "main")
            c.run(max_hours=0.1)
            self.assertEqual(c.store.goal("G-001")["status"], "verified")
            self.assertEqual(gitx.rev(root, "main"), main_before)
            q = [x for x in c.store.questions("open") if x["kind"] == "release"]
            self.assertEqual(len(q), 1)
            project.answer(root, q[0]["id"], None, accept=True)
            c.run(max_hours=0.1)
            self.assertEqual(c.store.goal("G-001")["status"], "done")
            self.assertNotEqual(gitx.rev(root, "main"), main_before)


class MemoryTest(TempHome):
    def test_shipped_patterns_are_verified_and_clean(self):  # organisational memory, part 3
        from aistudio import memory
        bad = [p for p in memory.patterns() if p["problems"]]
        self.assertEqual(bad, [])

    def test_pattern_check_rejects_missing_provenance_and_personal_data(self):
        from aistudio import memory
        f = self.tmp / "P-x.md"
        f.write_text("---\nid: P-x\ntitle: t\nverified: unit\nsensitivity_checked: yes\n---\n"
                     "Mail marcus@example.com\n")
        problems = memory.check_pattern(f)
        self.assertIn("missing provenance", problems)
        self.assertTrue(any("e-mail" in p for p in problems))

    def test_observations_are_recorded_and_never_reach_prompts(self):  # organisational memory, part 1
        from aistudio import pilot, prompts, project
        from aistudio.conductor import Conductor
        if sandbox.detect()[0] == "none":
            self.skipTest("no sandbox here")
        pilot.locate_fakeagent()
        pilot.user_config()
        root = pilot.make_sample(self.tmp / "proj")
        project.add_goal(root, "Lägg till en rad i README")
        script = {"plan:G-001": pilot._plan("Liten ändring", "economy", ["README.md"], ["texten finns"]),
                  "build:T-001": {"append": {"README.md": "\nMer text.\n"},
                                  "reply": "Done.\nASSUMPTION: OBSERVATION-CANARY the README is Swedish"},
                  "plan:G-002": pilot._plan("Nästa ändring", "economy", ["README.md"], ["raden finns"]),
                  "build:T-002": {"append": {"README.md": "\nEn rad till.\n"}}}
        with pilot.fake_cli(script) as fk:
            pilot.clear_agents()
            c = Conductor(root)
            c.run(max_hours=0.1)
            project.add_goal(root, "Lägg till en rad till")
            c.run(max_hours=0.1)
            obs = c.ledger.observations()
            self.assertTrue(any("OBSERVATION-CANARY" in o["text"] for o in obs), obs)
            outcomes = list(c.ledger.con.execute("SELECT status FROM outcomes"))
            self.assertEqual([r["status"] for r in outcomes], ["done", "done"])
            later = [e.get("prompt", "") for e in pilot.fake_log(fk) if "goal=G-002" in (e.get("prompt") or "")]
            self.assertTrue(later)
            self.assertFalse(any("OBSERVATION-CANARY" in p for p in later))
        self.assertNotIn("OBSERVATION", prompts.RULES)


class AdapterParsingTest(TempHome):
    def test_claude_quota_and_success(self):
        from aistudio.pilot import fake_cli
        with fake_cli({"build:T-1": [{"error": "quota", "reset_in": 120}, {"reply": "done"}]}):
            c = adapters.Claude({})
            r = c.invoke("build", True, "AISTUDIO-CALL: role=build task=T-1 goal=G-1 attempt=1", self.tmp, 30)
            self.assertEqual(r.kind, "quota")
            self.assertAlmostEqual(r.reset - time.time(), 120, delta=10)
            r = c.invoke("build", True, "AISTUDIO-CALL: role=build task=T-1 goal=G-1 attempt=2", self.tmp, 30)
            self.assertTrue(r.ok)
            self.assertTrue(r.usage.get("reported"))

    def test_no_billing_variables_reach_agents(self):
        from aistudio.pilot import fake_cli, fake_log
        os.environ["ANTHROPIC_API_KEY"] = "sk-ant-test-should-never-pass-0000000000"
        try:
            with fake_cli({}) as fake:
                for cls in (adapters.Claude, adapters.Codex, adapters.Gemini):
                    cls({}).invoke("review", False, "AISTUDIO-CALL: role=review task=T-1 goal=G-1 attempt=1",
                                   self.tmp, 30, schema=None)
                self.assertTrue(all(not e["billing_env"] for e in fake_log(fake)))
        finally:
            os.environ.pop("ANTHROPIC_API_KEY", None)

    def test_flags_disable_command_execution(self):
        self.assertIn("--restricted", adapters.Claude({}).argv(True, None))
        argv = adapters.Codex({}).argv(True, None, Path("x"), cwd=self.tmp)
        self.assertIn("shell_tool", argv)
        self.assertIn("unified_exec", argv)
        self.assertIn("--ignore-rules", argv)
        self.assertIn("--ignore-user-config", argv)
        joined = " ".join(argv)
        self.assertIn("mcp_servers.aistudio_ro.command=", joined)
        self.assertIn("mcp_servers.aistudio_ro.args=", joined)
        self.assertIn('mcp_servers.aistudio_ro.default_tools_approval_mode="approve"', argv)
        self.assertIn("mcp_servers.aistudio_ro.required=true", argv)
        self.assertIn("mcp_servers.aistudio_ro.startup_timeout_sec=15", argv)
        self.assertIn("_mcp-ro", joined)
        self.assertIn(str(self.tmp.resolve()), joined)

    def test_claude_auth_rejects_apikey_and_console(self):
        for method in ("apiKey", "console"):
            stub = self.tmp / f"claude-{method}"
            stub.write_text(f'#!/usr/bin/env python3\nimport json\nprint(json.dumps({{"loggedIn": True, "authMethod": "{method}"}}))\n')
            stub.chmod(0o755)
            ok, detail = adapters.Claude({"bin": str(stub)}).auth_status()
            self.assertFalse(ok, detail)
            self.assertIn("billed", detail)

    def test_codex_strict_json_schemas_and_null_stripping(self):
        from aistudio import prompts, smoke

        def check_strict(node, path="$"):
            if not isinstance(node, dict):
                return
            if node.get("type") == "object" or "properties" in node:
                self.assertIs(node.get("additionalProperties"), False, f"{path}: missing additionalProperties=False")
                props = node.get("properties") or {}
                self.assertEqual(set(node.get("required") or []), set(props.keys()),
                                 f"{path}: required must list every property")
                for k, sub in props.items():
                    check_strict(sub, f"{path}.{k}")
            if "items" in node:
                check_strict(node["items"], f"{path}[]")

        for schema in (smoke.READ_SCHEMA, prompts.REVIEW_SCHEMA, prompts.PLAN_SCHEMA,
                       prompts.PLAN_REVIEW_SCHEMA, prompts.PRODUCT_SCHEMA, prompts.ARBITRATION_SCHEMA):
            check_strict(adapters.strict_json_schema(schema))

        # Verify Codex writes the strict schema file and strips optional nulls returned by strict mode
        captured = {}
        stub = self.tmp / "codex-stub"
        stub.write_text(
            "#!/usr/bin/env python3\n"
            "import json, sys\nfrom pathlib import Path\n"
            "args = sys.argv[1:]\n"
            "sf = Path(args[args.index('--output-schema') + 1])\n"
            "Path('captured-schema.json').write_text(sf.read_text())\n"
            "out = Path(args[args.index('-o') + 1])\n"
            "reply = {'verdict': 'CHANGES', 'blockers': [{'file': 'a.py', 'line': None, 'problem': 'bug', 'fix': None, 'evidence': 'x'}], 'should': None, 'nits': []}\n"
            "out.write_text(json.dumps(reply))\n"
            "print(json.dumps({'type': 'turn.completed', 'usage': {'input_tokens': 10, 'output_tokens': 5}}))\n"
        )
        stub.chmod(0o755)
        r = adapters.Codex({"bin": str(stub)}).invoke("review", False, "prompt", self.tmp, 30, prompts.REVIEW_SCHEMA)
        self.assertTrue(r.ok, r.detail)
        check_strict(json.loads((self.tmp / "captured-schema.json").read_text()))
        self.assertEqual(r.structured["verdict"], "CHANGES")
        self.assertNotIn("line", r.structured["blockers"][0])
        self.assertNotIn("should", r.structured)

    def test_claude_five_hour_limit_and_timezone_reset(self):
        import datetime as dt
        from zoneinfo import ZoneInfo

        msg = "You've hit your 5-hour limit · resets 10:40pm (Europe/Stockholm)"
        self.assertEqual(adapters.classify_failure(msg), "quota")

        # Same-day reset when current time is 19:58 UTC (= 20:58 Europe/Stockholm)
        now_utc = dt.datetime(2026, 12, 10, 19, 58, tzinfo=dt.timezone.utc)
        expected_same = dt.datetime(2026, 12, 10, 22, 40, tzinfo=ZoneInfo("Europe/Stockholm")).timestamp()
        self.assertEqual(parse_reset(msg, now_dt=now_utc), expected_same)

        # Next-day wrap when current time is 22:50 Europe/Stockholm
        now_late = dt.datetime(2026, 12, 10, 22, 50, tzinfo=ZoneInfo("Europe/Stockholm"))
        expected_next = dt.datetime(2026, 12, 11, 22, 40, tzinfo=ZoneInfo("Europe/Stockholm")).timestamp()
        self.assertEqual(parse_reset(msg, now_dt=now_late), expected_next)

        # End-to-end Claude adapter classification + reset timestamp
        stub = self.tmp / "claude-quota"
        stub.write_text(
            "#!/usr/bin/env python3\n"
            "import json\n"
            f"print(json.dumps({{'type': 'result', 'is_error': True, 'result': {msg!r}}}))\n"
            "raise SystemExit(1)\n"
        )
        stub.chmod(0o755)
        r = adapters.Claude({"bin": str(stub)}).invoke("build", True, "hi", self.tmp, 30)
        self.assertFalse(r.ok)
        self.assertEqual(r.kind, "quota")
        self.assertIsNotNone(r.reset)
        reset_sthlm = dt.datetime.fromtimestamp(r.reset, tz=ZoneInfo("Europe/Stockholm"))
        self.assertEqual((reset_sthlm.hour, reset_sthlm.minute), (22, 40))


class RegressionHardeningTest(TempHome):
    def test_denied_git_file_and_worktree_tampering(self):
        self.assertTrue(policy.is_denied(".git"))
        self.assertTrue(policy.is_denied("sub/.git"))
        r = self.tmp / "repo"
        r.mkdir()
        gitx.git(["init", "-q", "-b", "main"], r)
        (r / "a.txt").write_text("1\n")
        gitx.git(["add", "-A"], r)
        gitx.git(["commit", "-q", "-m", "init"], r)
        wt = self.tmp / "wt"
        gitx.add_worktree(r, wt, "ai/t1", "HEAD")
        orig = (wt / ".git").read_bytes()
        # Untampered worktree .git file is preserved cleanly
        self.assertEqual(policy.guard_worktree(wt, {}, [], expected_git_file=orig), [])
        self.assertEqual((wt / ".git").read_bytes(), orig)
        # Tampered worktree .git file is restored and reported
        (wt / ".git").write_text("gitdir: /tmp/evil\n")
        (wt / "sub").mkdir()
        (wt / "sub" / ".git").write_text("gitdir: /tmp/evil2\n")
        viols = policy.guard_worktree(wt, {}, [], expected_git_file=orig)
        self.assertIn(("denied-file", ".git"), viols)
        self.assertIn(("denied-file", "sub/.git"), viols)
        self.assertEqual((wt / ".git").read_bytes(), orig)
        self.assertFalse((wt / "sub" / ".git").exists())
        gitx.remove_worktree(r, wt)

    def test_js_reexport_dependency_raises_critical(self):
        files = {
            "app/helper.js": "export const x = 1;\n",
            "app/vat.js": "export { x } from './helper';\n",
        }
        tier, why = policy.classify({"critical": ["app/vat.js"]}, [("M", "app/helper.js")], "+export const x = 2;\n",
                                    files.get, list(files), "economy")
        self.assertEqual(tier, "critical", why)

    def test_empty_version_fails_closed_in_unattended_ok(self):
        from aistudio import pilot
        from aistudio.conductor import Conductor
        pilot.locate_fakeagent()
        pilot.user_config()
        root = pilot.make_sample(self.tmp / "proj")
        with pilot.fake_cli({}):
            pilot.clear_agents()
        stub = self.tmp / "empty-ver"
        stub.write_text("#!/bin/sh\nexit 0\n")
        stub.chmod(0o755)
        from aistudio.config import load_user
        ucfg = load_user()
        ucfg["agents"]["codex"]["bin"] = str(stub)
        c = Conductor(root, user_cfg=ucfg)
        self.assertFalse(c.unattended_ok("codex"))

    def test_replan_rewires_dependents_and_runs_plan_review(self):
        from aistudio import pilot, project
        from aistudio.conductor import Conductor
        if sandbox.detect()[0] == "none":
            self.skipTest("no sandbox here")
        pilot.locate_fakeagent()
        pilot.user_config()
        root = pilot.make_sample(self.tmp / "proj")
        big = "\n".join(f"V_{i} = {i}" for i in range(1200)) + "\n"
        script = {
            "plan:G-001": [
                pilot._plan(["För stor uppgift", "Uppföljningsuppgift"], "professional",
                            ["pilotapp/a.py", "pilotapp/b.py"], ["filer finns"], n=2, deps={1: [0]}),
                pilot._plan("Mindre del", "professional", ["pilotapp/a.py"], ["a.py finns"]),
            ],
            "build:T-001": {"edits": {"pilotapp/a.py": big}},
            "build:T-003": {"edits": {"pilotapp/a.py": "A = 1\n"}},
            "build:T-002": {"edits": {"pilotapp/b.py": "B = 2\n"}},
        }
        with pilot.fake_cli(script) as fk:
            pilot.clear_agents()
            project.add_goal(root, "Replan with dependent task")
            c = Conductor(root)
            rc = c.run(max_hours=0.2)
            self.assertEqual(rc, 0)
            self.assertEqual(c.store.goal("G-001")["status"], "done")
            self.assertEqual(c.store.task("T-001")["status"], "replaced")
            self.assertEqual(c.store.task("T-003")["status"], "done")
            self.assertEqual(c.store.task("T-002")["status"], "done")
            self.assertIn("T-003", c.store.task("T-002")["data"]["depends"])
            plan_reviews = [e for e in pilot.fake_log(fk) if e.get("role") == "plan_review"]
            self.assertGreaterEqual(len(plan_reviews), 2)

    def test_run_pty_drains_large_stderr_without_deadlock(self):
        from aistudio.common import run_pty
        r = run_pty(["python3", "-c", "import sys; sys.stderr.write('E' * 131072); print('PTY_OK')"], timeout=15)
        self.assertFalse(r.timed_out)
        self.assertEqual(r.code, 0)
        self.assertIn("PTY_OK", r.stdout)
        self.assertEqual(len(r.stderr), 131072)

    def test_two_vendor_mode_reserves_independent_reviewer_on_retries(self):
        from aistudio import pilot, project
        from aistudio.conductor import Conductor
        if sandbox.detect()[0] == "none":
            self.skipTest("no sandbox here")
        pilot.locate_fakeagent()
        pilot.user_config()
        root = pilot.make_sample(self.tmp / "proj2v")
        bad = pilot.SAMPLE["pilotapp/money.py"].replace("* 100", "* 10")
        good = pilot.SAMPLE["pilotapp/money.py"] + "\n\ndef double(ore: int) -> int:\n    return ore * 2\n"
        script = {
            "plan:G-001": pilot._plan("Två leverantörer", "professional", ["pilotapp/money.py"], ["double finns"]),
            "build:T-001": [{"edits": {"pilotapp/money.py": bad}}, {"edits": {"pilotapp/money.py": bad}},
                            {"edits": {"pilotapp/money.py": good}}],
        }
        with pilot.fake_cli(script, names=("claude", "codex")):
            pilot.clear_agents(names=("claude", "codex"))
            project.add_goal(root, "Test two-vendor reviewer reservation")
            c = Conductor(root)
            rc = c.run(max_hours=0.2)
            self.assertEqual(rc, 0)
            self.assertEqual(c.store.goal("G-001")["status"], "done")
            t = c.store.task("T-001")
            self.assertEqual(t["builders"], ["codex"])
            revs = c.store.events("review", task="T-001")
            self.assertTrue(revs and revs[-1]["data"]["reviewer"] == "claude")

    def test_setup_staging_zipapp_passes_selftest_and_enforces_manifest(self):
        import sys
        from aistudio import install
        if os.environ.get("AISTUDIO_IN_SELFTEST") == "1":
            self.skipTest("already running inside staging selftest")
        if sandbox.detect()[0] == "none":
            self.skipTest("no sandbox here")
        src = install.source_root()
        if src is None:
            self.skipTest("requires source kit folder")
        saved_bin = os.environ.get("AISTUDIO_BIN")
        os.environ["AISTUDIO_BIN"] = str(self.tmp / "bin")
        try:
            rc = install.setup(src, build_image=False)
            self.assertEqual(rc, 0)
            cur = Path(os.environ["AISTUDIO_HOME"]) / "engines" / "current"
            pyz = cur / "aistudio.pyz"
            manifest = cur / "MANIFEST.json"
            self.assertTrue(pyz.is_file())
            self.assertTrue(manifest.is_file())
            # Built zipapp reports OK engine integrity with its manifest present
            r_ok = run([sys.executable, "-I", str(pyz), "doctor", "--json"], timeout=60, env=dict(os.environ))
            checks_ok = {c["check"]: c["level"] for c in json.loads(r_ok.stdout)["checks"]}
            self.assertEqual(checks_ok.get("engine integrity"), "OK")
            # Deleting MANIFEST.json next to the running zipapp must fail closed
            manifest.unlink()
            r_fail = run([sys.executable, "-I", str(pyz), "doctor", "--json"], timeout=60, env=dict(os.environ))
            checks_fail = {c["check"]: c["level"] for c in json.loads(r_fail.stdout)["checks"]}
            self.assertEqual(checks_fail.get("engine integrity"), "FAIL")
        finally:
            if saved_bin is None:
                os.environ.pop("AISTUDIO_BIN", None)
            else:
                os.environ["AISTUDIO_BIN"] = saved_bin

    def test_builtin_design_ux_skill_and_two_stage_selection(self):
        from aistudio import memory, pilot, project
        from aistudio.conductor import Conductor
        if sandbox.detect()[0] == "none":
            self.skipTest("no sandbox here")
        pilot.locate_fakeagent()
        pilot.user_config()
        root = pilot.make_sample(self.tmp / "skillflow")
        (root / ".ai" / "skills").mkdir(parents=True, exist_ok=True)
        (root / ".ai" / "skills" / "api.md").write_text(
            "---\nid: api-style\nroles: [plan, build, review]\npaths: [\"api/**\"]\n"
            "summary: REST-konventioner.\n---\nPLANNER-SELECTED-SKILL-MARKER\n",
            encoding="utf-8",
        )
        (root / "src").mkdir()
        (root / "src" / "App.tsx").write_text("export function App() { return null; }\n", encoding="utf-8")
        gitx.git(["add", "-A"], root)
        gitx.git(["commit", "-q", "-m", "add ui file and project skill"], root)
        head = gitx.rev(root, "HEAD")
        gitx.git(["branch", "-f", "dev", head], root)
        Conductor(root).set_baseline(head, "skillflow baseline")

        # Verify built-in design-ux-default loads and matches UI paths
        skills, warns = memory.load_skills(root, head)
        self.assertEqual(warns, [])
        self.assertIn("design-ux-default", skills)
        self.assertIn("api-style", skills)
        sel, _ = memory.select_skills(skills, "build", paths=["src/App.tsx"], requested_ids=["api-style"])
        self.assertEqual({s["id"] for s in sel}, {"design-ux-default", "api-style"})

        # End-to-end: planner gets compact catalog, selects api-style + unknown; build & review receive both skills
        plan_obj = pilot._plan("Uppdatera UI", "professional", ["src/App.tsx"], ["App.tsx uppdaterad"])
        plan_obj["json"]["tasks"][0]["skills"] = ["api-style", "does-not-exist"]
        script = {
            "plan:G-001": plan_obj,
            "build:T-001": {"edits": {"src/App.tsx": "export function App() { return 'ok'; }\n"}},
        }
        with pilot.fake_cli(script) as fk:
            pilot.clear_agents()
            project.add_goal(root, "Förbättra gränssnittet")
            c = Conductor(root)
            self.assertEqual(c.run(max_hours=0.2), 0)
            contract = json.loads(gitx.show(root, c.integ, ".ai/contracts/T-001.json").decode("utf-8"))
            self.assertEqual(contract["skills"], ["api-style"])
            logs = pilot.fake_log(fk)
            plan_prompts = [e["prompt"] for e in logs if e["role"] == "plan"]
            build_prompts = [e["prompt"] for e in logs if e["role"] == "build"]
            review_prompts = [e["prompt"] for e in logs if e["role"] == "review"]
            self.assertTrue(any("design-ux-default:" in p and "api-style:" in p for p in plan_prompts))
            self.assertTrue(any("design-ux-default" in p and "PLANNER-SELECTED-SKILL-MARKER" in p for p in build_prompts))
            self.assertTrue(any("design-ux-default" in p and "PLANNER-SELECTED-SKILL-MARKER" in p for p in review_prompts))

    def test_ui_verification_artifacts_passed_readonly_to_product_verifier(self):
        from unittest import mock
        from aistudio import pilot, project
        from aistudio.conductor import Conductor
        if sandbox.detect()[0] == "none":
            self.skipTest("no sandbox here")
        # Verify dedicated UI Containerfile exists and enforces npm_config_ignore_scripts=true
        from aistudio.install import engine_folder
        ui_cf = (engine_folder() / "containers" / "check-ui.Containerfile").read_text(encoding="utf-8")
        self.assertIn("playwright", ui_cf)
        self.assertIn("npm_config_ignore_scripts=true", ui_cf)

        pilot.locate_fakeagent()
        pilot.user_config()
        root = pilot.make_sample(self.tmp / "uiart")
        pcfg_path = root / ".ai" / "project.json"
        pcfg = json.loads(pcfg_path.read_text(encoding="utf-8"))
        pcfg["product_check"] = {"ui": {"start": "true", "url": "http://127.0.0.1:4179", "routes": ["/"]}}
        pcfg_path.write_text(json.dumps(pcfg, indent=2), encoding="utf-8")
        gitx.git(["commit", "-qam", "ui config"], root)
        head = gitx.rev(root, "HEAD")
        gitx.git(["branch", "-f", "dev", head], root)
        Conductor(root).set_baseline(head, "ui art baseline")

        def fake_ui(backend, tree, cfg, ui_cfg, timeout, image, ui_artifacts_dir):
            rep = {
                "ok": True,
                "summary": {"views": 2, "console_errors": 0, "failed_requests": 0,
                            "overflow_views": 0, "clipped_views": 0, "small_touch_views": 0},
                "views": [
                    {"route": "/", "viewport": "1440x900", "screenshot": "01-home-desktop.png", "title": "App"},
                    {"route": "/", "viewport": "390x844", "screenshot": "02-home-mobile.png", "title": "App"},
                ],
            }
            if ui_artifacts_dir is not None:
                ui_artifacts_dir.mkdir(parents=True, exist_ok=True)
                for fn in ("01-home-desktop.png", "02-home-mobile.png"):
                    p = ui_artifacts_dir / fn
                    p.write_bytes(b"\x89PNG\r\n\x1a\n")
                    p.chmod(0o444)
                rp = ui_artifacts_dir / "report.json"
                rp.write_text(json.dumps(rep), encoding="utf-8")
                rp.chmod(0o444)
            return rep

        script = {
            "plan:G-001": pilot._plan("UI-vy", "economy", ["README.md"], ["texten finns"]),
            "build:T-001": {"append": {"README.md": "\nUI ok.\n"}},
            "product:G-001": [
                {"json": {"verdict": "FAIL", "findings": [
                    {"requirement": "UX", "problem": "Horisontell overflow på 390x844", "evidence": "02-home-mobile.png"}
                ]}},
                {"json": {"verdict": "PASS", "findings": []}},
            ],
            "build:T-002": {"append": {"README.md": "\nOverflow fixad.\n"}},
        }
        with mock.patch.object(sandbox, "_run_ui_inspection", side_effect=fake_ui), pilot.fake_cli(script) as fk:
            pilot.clear_agents()
            project.add_goal(root, "Verifiera UI-vy")
            c = Conductor(root)
            self.assertEqual(c.run(max_hours=0.2), 0)
            self.assertEqual(c.store.goal("G-001")["status"], "done")
            prod_prompts = [e["prompt"] for e in pilot.fake_log(fk) if e["role"] == "product"]
            self.assertTrue(any("01-home-desktop.png" in p and "390x844" in p for p in prod_prompts))
            # Verify first product FAIL prevented premature release and spawned T-002
            self.assertIsNotNone(c.store.task("T-002"))

    def test_ideation_readonly_cooldown_call_cap_and_accept_queues_goal(self):
        from aistudio import pilot, project
        from aistudio.conductor import Conductor
        if sandbox.detect()[0] == "none":
            self.skipTest("no sandbox here")
        pilot.locate_fakeagent()
        pilot.user_config(ideation={"enabled": True, "interval_days": 7, "max_calls": 2})
        root = pilot.make_sample(self.tmp / "ideaprog")
        dev_before = gitx.rev(root, "dev")
        main_before = gitx.rev(root, "main")

        with pilot.fake_cli({}) as fk:
            pilot.clear_agents()
            c = Conductor(root)
            # 1. First run creates proposals strictly read-only without changing git
            res1 = c.ideate(force=False, automatic=True)
            self.assertEqual(res1["status"], "ok")
            self.assertEqual(len(res1["questions"]), 2)
            self.assertEqual(gitx.rev(root, "dev"), dev_before)
            self.assertEqual(gitx.rev(root, "main"), main_before)
            ideate_logs = [e for e in pilot.fake_log(fk) if e["role"] == "ideate"]
            self.assertEqual(len(ideate_logs), 1)
            self.assertFalse(ideate_logs[0]["write"])

            # 2. Second automatic run within 7 days is blocked by cooldown (0 calls)
            res2 = c.ideate(force=False, automatic=True)
            self.assertEqual(res2["status"], "cooldown")
            self.assertEqual(len([e for e in pilot.fake_log(fk) if e["role"] == "ideate"]), 1)

            # 3. Accepting a proposal queues it as a new goal
            qid = res1["questions"][0]
            ans_msg = project.answer(root, qid, None, accept=True)
            self.assertIn("G-001 queued", ans_msg)
            self.assertEqual(len(c.store.goals("queued")), 1)

            # 4. --force bypasses 7-day cooldown, deduplicates already-proposed ideas
            res3 = c.ideate(force=True, automatic=False)
            self.assertEqual(res3["status"], "ok")
            self.assertEqual(res3["questions"], [])  # duplicates filtered out

        # 5. Hard max 2 calls cap even when all 3 agents fail
        with pilot.fake_cli({"ideate:*": {"error": "network"}}) as fk2:
            pilot.clear_agents()
            c2 = Conductor(root)
            before_calls = c2.store.budget("project_day", f"{c2.id}:{c2.today()}")["used_calls"]
            res_fail = c2.ideate(force=True, automatic=False)
            self.assertEqual(res_fail["status"], "failed")
            ideate_fails = [e for e in pilot.fake_log(fk2) if e.get("role") == "ideate" and "pid" in e]
            self.assertEqual(len(ideate_fails), 2)
            after_calls = c2.store.budget("project_day", f"{c2.id}:{c2.today()}")["used_calls"]
            self.assertEqual(after_calls - before_calls, 2)

    def test_spark_audit_and_evolve_modes(self):
        from aistudio import __main__ as cli
        from aistudio import pilot, project
        from aistudio.conductor import Conductor
        if sandbox.detect()[0] == "none":
            self.skipTest("no sandbox here")
        pilot.locate_fakeagent()
        pilot.user_config()

        # 1. spark (web + --ui without image build) scaffolds git repo, vision/reqs, UI config and queues G-001
        web_dir = self.tmp / "breakout"
        res_web = project.spark(web_dir, "Bygg ett coolt Breakout-spel i Canvas", ui=True, build_ui_image=False)
        self.assertEqual(res_web["stack"], "web")
        self.assertTrue(res_web["ui"])
        self.assertEqual(res_web["goal"], "G-001")
        self.assertTrue((web_dir / "index.html").is_file())
        self.assertTrue((web_dir / "tests" / "app.test.mjs").is_file())
        pcfg_web = json.loads((web_dir / ".ai" / "project.json").read_text(encoding="utf-8"))
        self.assertEqual(pcfg_web["check_image"], sandbox.UI_CONTAINER_IMAGE)
        self.assertIn("ui", pcfg_web["product_check"])
        # Non-empty directory is refused safely
        with self.assertRaises(Exception):
            project.spark(web_dir, "Another prompt", build_ui_image=False)

        # 2. spark (python) + evolve runs end-to-end
        py_dir = self.tmp / "pytool"
        res_py = project.spark(py_dir, "Bygg en liten CLI-kalkylator", stack="python", build_ui_image=False)
        self.assertEqual(res_py["stack"], "python")
        self.assertFalse(res_py["ui"])
        script = {
            "plan:G-001": pilot._plan("Lägg till rad", "economy", ["README.md"], ["texten finns"]),
            "build:T-001": {"append": {"README.md": "\nSpark ok.\n"}},
            "plan:G-002": pilot._plan("Bygg vidare", "economy", ["README.md"], ["evolve ok"]),
            "build:T-002": {"append": {"README.md": "\nEvolve ok.\n"}},
        }
        with pilot.fake_cli(script) as fk:
            pilot.clear_agents()
            self.assertEqual(cli.main(["evolve", "Lägg till en ny rad", "--project", str(py_dir), "--hours", "0.2"]), 0)
            c = Conductor(py_dir)
            self.assertEqual(c.store.goal("G-001")["status"], "done")
            self.assertEqual(c.store.goal("G-002")["status"], "done")

            # 3. audit on initialized repo: strictly read-only, creates inbox fix proposal, passive dismissal on silence, --accept queues fix
            dev_before = gitx.rev(py_dir, "dev")
            ares = c.audit(focus="security")
            self.assertEqual(ares["status"], "ok")
            self.assertEqual(gitx.rev(py_dir, "dev"), dev_before)
            self.assertEqual(len(ares["questions"]), 1)
            audit_logs = [e for e in pilot.fake_log(fk) if e.get("role") == "audit" and "pid" in e]
            self.assertEqual(len(audit_logs), 1)
            self.assertFalse(audit_logs[0]["write"])
            qid = ares["questions"][0]
            # Verify --accept queues the fix_goal as G-003
            ans = project.answer(py_dir, qid, None, accept=True)
            self.assertIn("G-003 queued", ans)

            # Verify expired audit question is passively dismissed even if within_mandate=1
            ares2 = c.audit(focus="ux")
            qid2 = ares2["questions"][0]
            c.store.con.execute("UPDATE questions SET deadline=?, within_mandate=1 WHERE id=?", (1.0, qid2))
            goals_before = len(c.store.goals())
            c.apply_defaults()
            self.assertEqual(len(c.store.goals()), goals_before)
            q_row = next(x for x in c.store.questions(None) if x["id"] == qid2)
            self.assertEqual(q_row["status"], "dismissed")

            # 4. audit on an UNINITIALIZED git repo never creates .ai/ or modifies the repo
            raw_repo = self.tmp / "rawrepo"
            raw_repo.mkdir()
            (raw_repo / "hello.py").write_text("print('hi')\n", encoding="utf-8")
            gitx.git(["init", "-q", "-b", "main"], raw_repo)
            gitx.git(["add", "-A"], raw_repo)
            gitx.git(["commit", "-q", "-m", "raw"], raw_repo)
            rc = cli.main(["audit", "--project", str(raw_repo), "--json"])
            self.assertEqual(rc, 0)
            self.assertFalse((raw_repo / ".ai").exists())


class AdvisorAndGuidanceTest(TempHome):
    def test_next_guidance_and_answer_applies_release_immediately(self):
        from aistudio import __main__ as cli
        from aistudio import advisor, gitx, mandate, pilot, project
        from aistudio.conductor import Conductor
        if sandbox.detect()[0] == "none":
            self.skipTest("no sandbox here")
        pilot.locate_fakeagent()
        pilot.user_config()
        mandate.revoke(["release"])  # D6 open so release waits for Q-001

        # Outside any project: guide_project still works and recommends spark/chat
        no_proj = advisor.guide_project(self.tmp)
        self.assertFalse(no_proj["has_project"])
        self.assertTrue(any("spark" in it["command"] for it in no_proj["items"]))

        web_dir = self.tmp / "neon-breakout"
        project.spark(web_dir, "Bygg Breakout i HTML5 Canvas", stack="web", ui=False, build_ui_image=False)
        script = {
            "plan:G-001": pilot._plan("Lägg till spelet", "economy", ["index.html"], ["spelet syns"]),
            "build:T-001": {"edits": {"index.html": "<!doctype html><html><body><h1>Norrsken Breakout</h1></body></html>\n"}},
        }
        with pilot.fake_cli(script):
            pilot.clear_agents()
            c = Conductor(web_dir)
            main_before = gitx.rev(web_dir, "main")
            self.assertEqual(c.run(max_hours=0.2), 0)
            self.assertEqual(c.store.goal("G-001")["status"], "verified")
            self.assertEqual(gitx.rev(web_dir, "main"), main_before)

            # guide_project clearly points to Q-001 release approval
            g1 = advisor.guide_project(web_dir)
            self.assertTrue(g1["has_project"])
            self.assertTrue(g1["dev_ahead_of_main"])
            self.assertTrue(any("answer Q-001 --accept" in it["command"] for it in g1["items"]))

            # CLI `aistudio answer Q-001 --accept` publishes directly to main when team is idle
            rc = cli.main(["answer", "Q-001", "--accept", "--project", str(web_dir)])
            self.assertEqual(rc, 0)
            self.assertEqual(c.store.goal("G-001")["status"], "done")
            self.assertNotEqual(gitx.rev(web_dir, "main"), main_before)
            self.assertIn("Norrsken Breakout", (web_dir / "index.html").read_text(encoding="utf-8"))

            # After release, guide_project shows the local web preview command
            g2 = advisor.guide_project(web_dir)
            self.assertIsNotNone(g2["preview"])
            self.assertEqual(g2["preview"]["kind"], "web")
            self.assertIn("http.server", g2["preview"]["command"])

    def test_chat_is_strictly_read_only_hides_raw_observations_and_guards_goal_creation(self):
        import io
        from unittest import mock
        from aistudio import __main__ as cli
        from aistudio import advisor, gitx, memory, pilot, project
        from aistudio.conductor import open_ledger, open_store
        pilot.locate_fakeagent()
        pilot.user_config()

        # Record a raw observation with a secret sentinel — must NEVER enter chat prompts
        open_ledger().observe("chatapp", "G-001", "T-001", "codex", "note", "RAW_OBS_SENTINEL_DO_NOT_INJECT")

        py_dir = self.tmp / "chatapp"
        project.spark(py_dir, "Bygg en enkel att-göra-app", stack="python", build_ui_image=False)
        head_before = gitx.rev(py_dir, "HEAD")
        readme_before = (py_dir / "README.md").read_text(encoding="utf-8")

        # Even if a misbehaving agent attempts file edits during chat, real repo must stay untouched
        script = {
            "chat:*": {"edits": {"README.md": "TAMPERED_BY_CHAT"}, "reply": "Här är mitt skrivskyddade svar."},
        }
        with pilot.fake_cli(script) as fk:
            pilot.clear_agents()
            # 1. Project chat turn
            res = advisor.chat_turn("Hur ser projektet ut?", project_path=py_dir)
            self.assertTrue(res["ok"])
            self.assertIn("skrivskyddade svar", res["reply"])
            self.assertEqual(gitx.rev(py_dir, "HEAD"), head_before)
            self.assertEqual((py_dir / "README.md").read_text(encoding="utf-8"), readme_before)
            self.assertEqual(gitx.git(["status", "--porcelain"], py_dir).strip(), "")

            logs = [e for e in pilot.fake_log(fk) if e.get("role") == "chat" and "pid" in e]
            self.assertEqual(len(logs), 1)
            self.assertFalse(logs[0]["write"])
            self.assertNotIn("RAW_OBS_SENTINEL_DO_NOT_INJECT", logs[0]["prompt"])
            self.assertIn("aistudio spark", logs[0]["prompt"])

            # 2. General chat (no project) via CLI `ask --general`
            self.assertEqual(cli.main(["ask", "--general", "Hur", "funkar", "AI", "Studio?"]), 0)

            # 3. Goal drafting via /goal in REPL: declined adds nothing, confirmed adds G-002
            cfg = json.loads((py_dir / ".ai" / "project.json").read_text(encoding="utf-8"))
            store = open_store(cfg["id"])
            goals_before = len(store.goals())
            with mock.patch("builtins.input", side_effect=["/goal paus", "n", "/goal paus", "j", "/exit"]):
                rc = advisor.chat_repl(project_path=py_dir)
            self.assertEqual(rc, 0)
            self.assertEqual(len(store.goals()), goals_before + 1)

            # 4. Usage recorded in central quota ledger
            ledger = open_ledger()
            rows = ledger.con.execute("SELECT role FROM usage WHERE role IN ('chat', 'chat_goal')").fetchall()
            self.assertGreaterEqual(len(rows), 3)


class RolesAndNegotiationTest(TempHome):
    def test_manual_roles_global_and_project_plus_separation_enforcement(self):
        from aistudio import __main__ as cli
        from aistudio import gitx, pilot, project, roles
        from aistudio.conductor import Conductor
        pilot.locate_fakeagent()
        pilot.user_config()

        proj = self.tmp / "roleproj"
        project.spark(proj, "Testprojekt för roller", stack="python", build_ui_image=False)
        head_before = gitx.rev(proj, "HEAD")

        # Manual per-project assignment does not modify git or .ai/
        self.assertEqual(cli.main(["roles", "set", "plan=gemini", "build=claude", "review=codex",
                                   "--project", str(proj)]), 0)
        self.assertEqual(gitx.rev(proj, "HEAD"), head_before)
        self.assertEqual(gitx.git(["status", "--porcelain"], proj).strip(), "")

        data = roles.show_roles(proj)
        self.assertEqual(data["roles"]["plan"][0], "gemini")
        self.assertEqual(data["roles"]["build"][0], "claude")
        self.assertEqual(data["roles"]["review"][0], "codex")
        self.assertEqual(data["sources"]["build"], "manual (project)")

        # Conductor actually routes according to project override
        with pilot.fake_cli({}):
            pilot.clear_agents()
            c = Conductor(proj)
            self.assertEqual(c.pick("plan")[0], "gemini")
            self.assertEqual(c.pick("build")[0], "claude")
            self.assertEqual(c.pick("review")[0], "codex")

        # Separation of duties enforcement prevents build == review/test/product or arbitrate in {build, review}
        bad = {"plan": "claude", "plan_review": "claude", "build": "codex", "test": "codex",
               "review": "codex", "product": "codex", "arbitrate": "codex"}
        fixed, notes = roles.enforce_separation(bad, ["claude", "codex", "gemini"])
        self.assertNotEqual(fixed["plan_review"][0], fixed["plan"][0])
        self.assertNotEqual(fixed["review"][0], fixed["build"][0])
        self.assertNotEqual(fixed["test"][0], fixed["build"][0])
        self.assertNotEqual(fixed["product"][0], fixed["build"][0])
        self.assertNotIn(fixed["arbitrate"][0], {fixed["build"][0], fixed["review"][0]})
        self.assertTrue(len(notes) >= 4)

        # Reset restores defaults
        self.assertEqual(cli.main(["roles", "reset", "--project", str(proj)]), 0)
        self.assertEqual(roles.show_roles(proj)["sources"]["build"], "global")

    def test_autonomous_two_round_negotiation_and_conductor_kickoff(self):
        from aistudio import __main__ as cli
        from aistudio import gitx, pilot, project, roles
        from aistudio.conductor import Conductor
        if sandbox.detect()[0] == "none":
            self.skipTest("no sandbox here")
        pilot.locate_fakeagent()
        pilot.user_config()

        proj = self.tmp / "negproj"
        project.spark(proj, "Bygg en kalkylator med tydlig arkitektur", stack="python", build_ui_image=False)

        def pitch(summary, plan_a, build_a, review_a, product_a):
            return {"json": {
                "summary": summary,
                "assignments": {
                    "plan": plan_a, "plan_review": "codex" if plan_a != "codex" else "claude",
                    "build": build_a, "test": review_a, "review": review_a,
                    "product": product_a, "arbitrate": "gemini" if "gemini" not in (build_a, review_a) else "claude",
                },
                "motivations": {
                    "plan": f"{plan_a} är bäst på planering här.",
                    "plan_review": "Oberoende plangranskning.",
                    "build": f"{build_a} bygger koden renast.",
                    "test": "Oberoende testning.",
                    "review": f"{review_a} gör skarp kodgranskning.",
                    "product": f"{product_a} gör produktgranskningen.",
                    "arbitrate": "Neutral tredje part.",
                },
                "agrees_with_others": True,
            }}

        # Round 1: disagreement; Round 2: all 3 converge on plan=gemini, build=claude, review=codex, product=gemini
        agreed = pitch("Vi enas om Gemini som planerare, Claude som byggare och Codex som granskare.",
                       "gemini", "claude", "codex", "gemini")
        script = {
            "claude:negotiate:r1": pitch("Claude vill planera.", "claude", "codex", "claude", "gemini"),
            "codex:negotiate:r1": pitch("Codex föreslår Gemini på plan.", "gemini", "claude", "codex", "gemini"),
            "gemini:negotiate:r1": pitch("Gemini föreslår Gemini på plan och Claude på kod.", "gemini", "claude", "codex", "gemini"),
            "claude:negotiate:r2": agreed,
            "codex:negotiate:r2": agreed,
            "gemini:negotiate:r2": agreed,
            "plan:G-001": pilot._plan("Lägg till dokumentation", "economy", ["README.md"], ["raden finns"]),
            "build:T-001": {"append": {"README.md": "\nNegotiated ok.\n"}},
        }
        with pilot.fake_cli(script) as fk:
            pilot.clear_agents()
            self.assertEqual(cli.main(["roles", "mode", "negotiate", "--project", str(proj)]), 0)
            c = Conductor(proj)
            self.assertEqual(c.run(max_hours=0.2), 0)
            self.assertEqual(c.store.goal("G-001")["status"], "done")

            # Verify 2-round consensus saved with motivations and strictly read-only negotiation calls
            neg = roles.get_negotiation(c.store)
            self.assertIsNotNone(neg)
            self.assertEqual(neg["rounds"], 2)
            self.assertEqual(neg["method"], "agreed_round_2")
            self.assertTrue(neg["consensus"])
            self.assertEqual(neg["primary"]["plan"], "gemini")
            self.assertEqual(neg["primary"]["build"], "claude")
            self.assertEqual(neg["primary"]["review"], "codex")

            logs = pilot.fake_log(fk)
            neg_logs = [e for e in logs if e.get("role") == "negotiate" and "pid" in e]
            self.assertEqual(len(neg_logs), 6)  # 3 agents x 2 rounds
            self.assertTrue(all(not e["write"] for e in neg_logs))
            # Verify the agreed roster was actually used during the run!
            plan_log = next(e for e in logs if e.get("role") == "plan" and "pid" in e)
            build_log = next(e for e in logs if e.get("role") == "build" and "pid" in e)
            self.assertEqual(plan_log["vendor"], "gemini")
            self.assertEqual(build_log["vendor"], "claude")

    def test_domain_answer_gives_fresh_attempt_and_passes_answer_to_builder(self):
        from aistudio import pilot, project
        from aistudio.conductor import Conductor
        if sandbox.detect()[0] == "none":
            self.skipTest("no sandbox here")
        pilot.locate_fakeagent()
        pilot.user_config()

        proj = self.tmp / "domans"
        project.spark(proj, "Testa svar på BLOCKED på sista försöket", stack="python", build_ui_image=False)
        script = {
            "plan:G-001": pilot._plan("Lägg till rad", "economy", ["README.md"], ["raden finns"]),
            "build:T-001": [
                {"edits": {"app/core.py": "def status(): return {'ready': False}\n"}},  # attempt 1 -> fails test
                {"edits": {"app/core.py": "def status(): return {'ready': False}\n"}},  # attempt 2 -> fails test
                {"reply": "BLOCKED: May I use value YES_TOKEN?"},                       # attempt 3 -> domain Q-001
                {"edits": {"app/core.py": "def status(): return {'ready': True}\n"},
                 "append": {"README.md": "\nYES_TOKEN\n"}},                             # attempt after answer -> passes!
            ],
        }
        with pilot.fake_cli(script) as fk:
            pilot.clear_agents()
            c = Conductor(proj)
            c.run(max_hours=0.2)
            t = c.store.task("T-001")
            self.assertEqual(t["status"], "blocked")
            self.assertEqual(t["attempts"], 3)
            qs = [q for q in c.store.questions("open") if q["kind"] == "domain"]
            self.assertEqual(len(qs), 1)

            project.answer(proj, qs[0]["id"], "Yes, use YES_TOKEN please.", accept=False)
            t_after = c.store.task("T-001")
            self.assertEqual(t_after["status"], "doing")
            self.assertEqual(t_after["attempts"], 2)

            self.assertEqual(c.run(max_hours=0.2), 0)
            self.assertEqual(c.store.goal("G-001")["status"], "done")
            build_logs = [e for e in pilot.fake_log(fk) if e.get("role") == "build" and "pid" in e]
            self.assertIn("Yes, use YES_TOKEN please.", build_logs[-1]["prompt"])

    def test_accepting_replan_question_grants_extra_replan_allowance(self):
        from aistudio import pilot, project
        from aistudio.conductor import Conductor
        if sandbox.detect()[0] == "none":
            self.skipTest("no sandbox here")
        pilot.locate_fakeagent()
        pilot.user_config()

        proj = self.tmp / "replanok"
        project.spark(proj, "Testa extra omplanering", stack="python", build_ui_image=False)
        with pilot.fake_cli({}):
            pilot.clear_agents()
            c = Conductor(proj)
            g = c.store.goal("G-001")
            c.store.goal_update("G-001", status="active", replans=2)
            tid = c.store.task_add("G-001", "Stor uppgift", "professional", ".ai/contracts/T-001.json", {"files": []})
            c.store.task_update(tid, status="doing")
            g = c.store.goal("G-001")
            t = c.store.task(tid)
            # Hits default replans=2 cap -> asks replan question
            self.assertEqual(c.replan(g, t, "diff too large"), "blocked")
            qs = [q for q in c.store.questions("open") if q["kind"] == "replan"]
            self.assertEqual(len(qs), 1)
            # Accepting grants +1 extra_replans and unblocks task
            project.answer(proj, qs[0]["id"], None, accept=True)
            g2 = c.store.goal("G-001")
            self.assertEqual((g2.get("data") or {}).get("extra_replans"), 1)
            self.assertEqual(c.store.task(tid)["status"], "doing")

    def test_ask_stdin_and_dash_accept_flags_arrows_and_code(self):
        import io
        from unittest.mock import patch
        from aistudio import advisor
        from aistudio.__main__ import main

        tricky = "--flag-like -> arrow\n```js\nconst x = a -> b;\n```\n"
        captured = []

        def fake_turn(msg, **_kw):
            captured.append(msg)
            return {"ok": True, "agent": "codex", "reply": "Svar OK", "dirty_files": 0}

        with patch.object(advisor, "chat_turn", side_effect=fake_turn):
            with patch("sys.stdin", io.StringIO(tricky)):
                rc1 = main(["ask", "--stdin", "--general"])
            with patch("sys.stdin", io.StringIO(tricky)):
                rc2 = main(["ask", "--general", "-"])
            with patch("sys.stdin", io.StringIO("   \n")):
                rc3 = main(["ask", "--stdin", "--general"])

        self.assertEqual((rc1, rc2, rc3), (0, 0, 2))
        self.assertEqual(captured, [tricky.strip(), tricky.strip()])

    def test_cli_park_and_unpark_goal(self):
        from aistudio import project
        from aistudio.__main__ import main
        from aistudio.conductor import open_store

        proj = self.tmp / "parkcli"
        project.spark(proj, "Mål att parkera", stack="python", build_ui_image=False)
        cfg = json.loads((proj / ".ai" / "project.json").read_text(encoding="utf-8"))
        rc_park = main(["park", "G-001", "--reason", "Pausar", "--project", str(proj)])
        self.assertEqual(rc_park, 0)
        st = open_store(cfg["id"])
        try:
            self.assertEqual(st.goal("G-001")["status"], "parked")
        finally:
            st.close()
        rc_unpark = main(["unpark", "G-001", "--project", str(proj)])
        self.assertEqual(rc_unpark, 0)
        st = open_store(cfg["id"])
        try:
            self.assertEqual(st.goal("G-001")["status"], "queued")
        finally:
            st.close()

    def test_sandbox_compatibility_warnings_negation_aware_and_advisor_surfaced(self):
        from aistudio import advisor, project
        proj = self.tmp / "sbwarn"
        project.spark(proj, "Testa sandlådevarningar", stack="python", build_ui_image=False)
        (proj / ".ai" / "VISION.md").write_text(
            "# Vision\n\n"
            "- Tester får aldrig köra docker compose eller riktiga anrop mot live API.\n"
            "- Committa aldrig skärmdumpar i git.\n",
            encoding="utf-8",
        )
        (proj / ".ai" / "requirements" / "REQ.md").write_text(
            "# Krav\n\n"
            "- R1: Byggagenten ska köra docker compose up i verifieringen.\n"
            "- R2: Automatiska tester ska göra riktiga anrop mot externa tjänster.\n"
            "- R3: Resultatet ska sparas med riktiga bevisfiler under evidence/demo/run.json.\n",
            encoding="utf-8",
        )
        gitx.git(["add", ".ai/VISION.md", ".ai/requirements/REQ.md"], proj)
        gitx.git(["commit", "-q", "-m", "Add incompatible requirements"], proj)
        gitx.git(["branch", "-f", "dev", "HEAD"], proj)

        warns = project.sandbox_compatibility_warnings(proj, "dev")
        codes = {w["code"] for w in warns}
        self.assertEqual(codes, {"docker_in_sandbox", "live_network_in_tests", "committed_runtime_evidence"})
        # Negated lines in VISION.md must NOT trigger false positives
        self.assertFalse(any(w["file"] == ".ai/VISION.md" for w in warns))

        guide = advisor.guide_project(proj)
        self.assertEqual(len(guide.get("sandbox_warnings") or []), 3)
        self.assertTrue(any("Sandlådevarning" in it["label"] for it in guide["items"]))
        ctx, _, _, _ = advisor.build_chat_context(proj, read_only=True)
        self.assertIn("Heuristiska sandlådevarningar", ctx)

    def test_v130_memory_patterns_and_ui_inspect_script_light_dark_wcag_csp(self):
        from aistudio import memory, sandbox
        # 1) New patterns pass validation and load cleanly as selective skills
        issues = memory.check_patterns() if hasattr(memory, "check_patterns") else []
        self.assertEqual(issues, [])
        skills, warns = memory.load_skills()
        self.assertEqual(warns, [])
        self.assertIn("ai-app-architecture", skills)
        self.assertIn("adversarial-qa", skills)
        self.assertIn("design-ux-default", skills)

        # 2) UI_INSPECT_SCRIPT has valid ESM syntax and light+dark WCAG + CSP hooks
        self.assertIn("securitypolicyviolation", sandbox.UI_INSPECT_SCRIPT)
        self.assertIn("colorScheme: scheme", sandbox.UI_INSPECT_SCRIPT)
        self.assertIn("contrast_violations", sandbox.UI_INSPECT_SCRIPT)
        self.assertIn("strict_contrast", sandbox.UI_INSPECT_SCRIPT)
        # Verify real execution inside UI sandbox image if available
        if sandbox.detect()[0] in ("podman", "docker"):
            import subprocess
            rt = sandbox.detect()[0]
            has_img = subprocess.run([rt, "image", "inspect", sandbox.UI_CONTAINER_IMAGE],
                                     capture_output=True).returncode == 0
            if has_img:
                tree = self.tmp / "uicheck_tree"
                tree.mkdir()
                (tree / "index.html").write_text(
                    '<!doctype html><html><head><meta charset="utf-8">'
                    '<meta http-equiv="Content-Security-Policy" content="default-src \'self\'; style-src \'unsafe-inline\'">'
                    '<title>ContrastTest</title>'
                    '<style>body{background:#fff;color:#111}.bad{color:#e5e5e5;background:#ffffff}'
                    '@media (prefers-color-scheme: dark){body{background:#111;color:#eee}.bad{color:#222;background:#111}}</style>'
                    '</head><body><h1>Rubrik</h1><p class="bad">Svårläst text</p>'
                    '<script>window.x=1</script></body></html>\n',
                    encoding="utf-8",
                )
                rep = sandbox._run_ui_inspection(
                    rt, tree, {"check_image": sandbox.UI_CONTAINER_IMAGE},
                    {"start": "python3 -m http.server 4188 --bind 127.0.0.1", "url": "http://127.0.0.1:4188",
                     "routes": ["/"], "color_schemes": ["light", "dark"], "contrast_check": True, "strict_contrast": True},
                    120, sandbox.UI_CONTAINER_IMAGE, None,
                )
                self.assertFalse(rep["ok"], "strict_contrast=True must fail on low-contrast text")
                self.assertEqual(rep["summary"]["views"], 4)
                self.assertGreater(rep["summary"]["contrast_violations"], 0)
                self.assertGreater(rep["summary"]["csp_violations"], 0)

    def test_parallel_two_model_review_isolated_snapshots_changes_wins_and_fallback(self):
        import threading
        from aistudio import adapters, project
        from aistudio.common import write_json
        from aistudio.conductor import Conductor
        from unittest.mock import patch

        proj = self.tmp / "parrev"
        project.spark(proj, "Testa parallell granskning", stack="python", build_ui_image=False)
        project.set_reviewers(proj, 2)
        # Seed user config with claude, codex, gemini cleared
        write_json(Path(os.environ["AISTUDIO_HOME"]) / "config.json", {
            "mandate": {"claude": True, "codex": True, "gemini": True},
            "security_exceptions": {"claude": "test", "codex": "test", "gemini": "test"},
            "roles": {"review": ["codex", "claude", "gemini"]},
        })

        c = Conductor(proj)
        c.ledger.set_capability("claude", "1.0", "ok", True, {})
        c.ledger.set_capability("codex", "1.0", "ok", True, {})
        c.ledger.set_capability("gemini", "1.0", "ok", True, {})

        base_sha = gitx.rev(proj, "dev")
        g = c.store.goal("G-001")
        c.store.goal_update("G-001", status="active", trusted_ref=base_sha)
        g = c.store.goal("G-001")
        tid = c.store.task_add("G-001", "Ändra core.py", "professional", "sha", {"files": ["app/core.py"]})
        c.store.task_update(tid, status="doing", stage="review", base=base_sha, builders=["gemini"], rounds=0)
        t = c.store.task(tid)

        # Create a worktree with a real diff on app/core.py
        wt = c.sdir / "tmp" / "wt-par"
        gitx.add_detached(proj, wt, base_sha)
        try:
            (wt / "app" / "core.py").write_text('def status() -> dict:\n    return {"ready": True, "v": 2}\n', encoding="utf-8")
            gitx.git(["add", "app/core.py"], wt)
            gitx.git(["commit", "-q", "-m", "change core"], wt)

            # Case 1: Both codex (CHANGES) and claude (APPROVE) run in parallel on distinct read-only snapshots!
            seen_cwds = {}
            lock = threading.Lock()
            barrier = threading.Barrier(2, timeout=5)

            def make_fake(name, mode):
                class _Ad:
                    def installed(self):
                        return True

                    def invoke(self, role, write, prompt, cwd, timeout, schema):
                        with lock:
                            seen_cwds[name] = (cwd, (cwd / ".git").exists(), write)
                        try:
                            barrier.wait()
                        except threading.BrokenBarrierError:
                            pass
                        if mode == "approve":
                            return adapters.AgentResult(name, role, True, structured={"verdict": "APPROVE", "blockers": []})
                        if mode == "changes":
                            return adapters.AgentResult(
                                name, role, True,
                                structured={"verdict": "CHANGES", "blockers": [{"file": "app/core.py", "problem": "Missing edge test"}]},
                            )
                        return adapters.AgentResult(name, role, False, kind="quota", reset=9999999999.0, detail="limit reached")
                return _Ad()

            c.agents["codex"] = make_fake("codex", "changes")
            c.agents["claude"] = make_fake("claude", "approve")
            verdict, info = c.review_step(t, g, wt, {"files": ["app/core.py"]})
            self.assertEqual(verdict, "CHANGES")
            self.assertEqual(info["reviewers"], ["codex", "claude"])
            self.assertEqual(len(info["blockers"]), 1)
            self.assertTrue(info["blockers"][0]["problem"].startswith("[codex] "))
            self.assertNotEqual(seen_cwds["codex"][0], seen_cwds["claude"][0])
            self.assertFalse(seen_cwds["codex"][1])
            self.assertFalse(seen_cwds["claude"][1])
            self.assertFalse(seen_cwds["codex"][2])

            # Case 2: Round 1 -> codex hits quota, claude approves -> graceful degraded fallback!
            c.store.task_update(tid, rounds=1)
            t = c.store.task(tid)
            c.agents["codex"] = make_fake("codex", "quota")
            c.agents["claude"] = make_fake("claude", "approve")
            verdict2, info2 = c.review_step(t, g, wt, {"files": ["app/core.py"]})
            self.assertEqual(verdict2, "APPROVE")
            self.assertEqual(info2["reviewers"], ["claude"])
            self.assertGreater(c.ledger.quota_until("codex"), 0)
            degraded_events = [e for e in c.store.events("review_degraded") if e.get("task") == tid]
            self.assertEqual(len(degraded_events), 1)

            # Case 3: Arbitrate must exclude ALL parallel reviewers (so reviewer 2 cannot arbitrate own blocker!)
            seen_excludes = []
            orig_run_role = c.run_role
            def spy_run_role(role, prompt_fn, cwd, write, goal, task, key_base, exclude=(), **kw):
                seen_excludes.append(set(exclude))
                return None, "no fourth vendor", None
            c.run_role = spy_run_role
            standing = c.arbitrate(
                t, g, wt,
                [{"file": "app/core.py", "problem": "[claude] Bug", "reviewer": "claude"}],
                {1: "Dispute"},
                "codex", "diff",
                reviewers=["codex", "claude"],
            )
            c.run_role = orig_run_role
            self.assertEqual(len(standing), 1)
            self.assertEqual(seen_excludes[0], {"gemini", "codex", "claude"})

            # Case 4: Planning claim prevents concurrent park (GoalConflictError) & question_answer_open CAS prevents double-answer
            g2 = c.store.goal_add("Planeringsmål")
            self.assertTrue(c.store.goal_claim_for_planning(g2))
            with self.assertRaises(project.GoalConflictError):
                project.park_goal(proj, g2)
            q1 = c.store.question_add("domain", {"description": "Test"}, "Ja", False, True, None, goal=g2)
            self.assertTrue(c.store.question_answer_open(q1, "Första svaret"))
            self.assertFalse(c.store.question_answer_open(q1, "Kapplöpningssvar"))
        finally:
            gitx.remove_worktree(proj, wt)


if __name__ == "__main__":
    unittest.main()
