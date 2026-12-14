"""Exercise the real advisor path with synthetic Git and SQLite state."""
import hashlib
import os
import tempfile
import unittest
from pathlib import Path
from unittest.mock import patch

from aistudio import adapters, advisor, gitx, prompts
from aistudio.common import schema_errors, write_json
from aistudio.store import Ledger


def tree_digest(root: Path) -> str | None:
    if not root.exists():
        return None
    digest = hashlib.sha256()
    for path in sorted(root.rglob("*")):
        info = path.lstat()
        entry = repr((path.relative_to(root).as_posix(), info.st_mode)).encode()
        if path.is_symlink():
            entry += b"\0" + os.fsencode(path.readlink())
        elif path.is_file():
            entry += b"\0" + hashlib.sha256(path.read_bytes()).digest()
        digest.update(len(entry).to_bytes(8, "big"))
        digest.update(entry)
    return digest.hexdigest()


class ReadOnlyAdvisorTest(unittest.TestCase):
    def check_turn(self, *, existing_ledger: bool, quota: bool, goal_mode: bool = False):
        with tempfile.TemporaryDirectory() as tmp:
            base = Path(tmp)
            root = base / "project"
            root.mkdir()
            gitx.git(["init", "-b", "main"], root)
            readme = root / "README.md"
            readme.write_text("Committed main content\n", encoding="utf-8")
            write_json(root / ".ai" / "project.json", {"id": "test-project", "name": "Synthetic project"})
            gitx.git(["add", "."], root)
            gitx.git(["commit", "-m", "Synthetic main"], root)
            gitx.git(["checkout", "-b", "dev"], root)
            readme.write_text("Committed integration content\n", encoding="utf-8")
            gitx.git(["commit", "-am", "Synthetic integration"], root)
            gitx.git(["checkout", "main"], root)
            readme.write_text("Uncommitted content\n", encoding="utf-8")

            studio_home = base / "home"
            ledger_path = studio_home / "ledger.db"
            config = {"mandate": {"codex": True}}
            if existing_ledger:
                ledger = Ledger(ledger_path)
                try:
                    ledger.set_capability("codex", "synthetic", "", True, {})
                finally:
                    ledger.close()
                gitx.add_detached(root, base / "existing-worktree", gitx.rev(root, "HEAD"))
            else:
                config["security_exceptions"] = {"codex": "Synthetic clearance"}
            write_json(studio_home / "config.json", config)

            worktrees_dir = root / ".git" / "worktrees"

            def snapshot():
                return (
                    ledger_path.read_bytes() if ledger_path.exists() else None,
                    gitx.git(["worktree", "list", "--porcelain"], root),
                    tree_digest(worktrees_dir),
                    tree_digest(root),
                    tree_digest(studio_home),
                )

            before = snapshot()
            test = self
            structured = {
                "title": "Explain the example",
                "goal_text": "Document the synthetic project.",
                "why": "Help readers understand it.",
            } if goal_mode else None
            reply = "Synthetic advisor reply"
            workspaces = []

            class FakeAdapter:
                def installed(self):
                    return True

                def invoke(self, role, write, prompt, cwd, timeout, schema):
                    workspaces.append(cwd)
                    test.assertEqual(snapshot(), before)
                    test.assertFalse(cwd.resolve().is_relative_to(root))
                    test.assertFalse((cwd / ".git").exists())
                    test.assertEqual((cwd / "README.md").read_text(encoding="utf-8"),
                                     "Committed integration content\n")
                    test.assertFalse(write)
                    test.assertIn("Synthetic prompt", prompt)
                    test.assertEqual(role, "chat_goal" if goal_mode else "chat")
                    test.assertEqual(schema, prompts.CHAT_GOAL_SCHEMA if goal_mode else None)
                    if quota:
                        return adapters.AgentResult("codex", role, False, kind="quota", detail="Synthetic quota")
                    return adapters.AgentResult("codex", role, True, text=f"  {reply}\n", structured=structured)

            with patch.dict(os.environ, {"AISTUDIO_HOME": str(studio_home)}):
                with patch.object(adapters, "make", return_value=FakeAdapter()):
                    result = advisor.chat_turn("Synthetic prompt", project_path=root, agent="codex",
                                               goal_mode=goal_mode, read_only=True)

            self.assertEqual(len(workspaces), 1)
            self.assertFalse(workspaces[0].exists())
            self.assertEqual(snapshot(), before)
            self.assertEqual(result["agent"], "codex")
            self.assertEqual(result["ok"], not quota)
            self.assertEqual(result["reply"], "" if quota else reply)
            self.assertEqual(result["structured"], structured)
            if quota:
                self.assertEqual(result["error"], "codex quota: Synthetic quota")
            else:
                self.assertEqual(result["project"], "Synthetic project")
            if goal_mode:
                self.assertEqual(schema_errors(prompts.CHAT_GOAL_SCHEMA, result["structured"]), [])

    def test_success_and_quota_without_ledger(self):
        for quota in (False, True):
            with self.subTest(quota=quota):
                self.check_turn(existing_ledger=False, quota=quota)

    def test_goal_success_and_quota_with_existing_ledger(self):
        for quota in (False, True):
            with self.subTest(quota=quota):
                self.check_turn(existing_ledger=True, quota=quota, goal_mode=not quota)

    def test_readonly_context_includes_state_config_and_redacted_logs_without_writes_or_observations(self):
        from aistudio.store import Store

        with tempfile.TemporaryDirectory() as tmp:
            base = Path(tmp)
            root = base / "project"
            root.mkdir()
            gitx.git(["init", "-b", "main"], root)
            write_json(root / ".ai" / "project.json", {
                "id": "ctx-proj",
                "name": "ContextDemo",
                "check_image": "localhost/aistudio-check-ui:0.1",
                "verify": ["npm run build", "node test.mjs"],
                "product_check": {"ui": {"start": "DEMO_MODEL_DOUBLE=1 node server.mjs", "url": "http://127.0.0.1:4385"}},
            })
            gitx.git(["add", "."], root)
            gitx.git(["commit", "-m", "init"], root)
            gitx.git(["checkout", "-b", "dev"], root)

            studio_home = base / "home"
            write_json(studio_home / "config.json", {"mandate": {"codex": True}, "security_exceptions": {"codex": "test"}})

            # Seed ledger with a secret observation canary (MUST NEVER enter advisor prompt!)
            obs_canary = "CANARY_RAW_OBSERVATION_NEVER_INJECT_8877"
            led = Ledger(studio_home / "ledger.db")
            try:
                led.set_capability("codex", "0.175.0", "", True, {})
                led.observe("ctx-proj", "G-001", "T-001", "claude", "review", obs_canary)
            finally:
                led.close()

            # Seed project state.db, run.log, preview log, and blocked review log with a fake secret
            sdir = studio_home / "projects" / "ctx-proj"
            st = Store(sdir / "state.db")
            try:
                gid = st.goal_add("Bygg smart ekonomichatt")
                tid = st.task_add(gid, "Fix: demo/KORPROTOKOLL saknar utfall", "critical", "sha1", {})
                st.task_update(tid, status="blocked", stage="review", reason="no approval after 2 review rounds", rounds=2)
                st.event("product_verified", gid, None, verdict="FAIL", findings=1)
            finally:
                st.close()

            secret_val = "sk-" + "ant-ADVISORSECRET9988776655443322"
            (sdir / "run.log").write_text(f"[01:00:00] G-001 T-001 blocked token={secret_val}\n", encoding="utf-8")
            (sdir / "tmp" / "preview").mkdir(parents=True, exist_ok=True)
            (sdir / "tmp" / "preview" / "preview-ctx.log").write_text("Server listening on 4385 (testdubblett)\n", encoding="utf-8")
            (sdir / "runs").mkdir(parents=True, exist_ok=True)
            (sdir / "runs" / "20261213-T-001-review-claude.log").write_text(
                f'{{"verdict":"CHANGES","blockers":[{{"problem":"Missing runtime proof","key":"{secret_val}"}}]}}\n',
                encoding="utf-8",
            )

            before_home = tree_digest(studio_home)
            before_root = tree_digest(root)
            captured = []

            class CaptureAdapter:
                def installed(self):
                    return True

                def invoke(self, role, write, prompt, cwd, timeout, schema):
                    captured.append(prompt)
                    return adapters.AgentResult("codex", role, True, text="Diagnos klar.")

            with patch.dict(os.environ, {"AISTUDIO_HOME": str(studio_home)}):
                with patch.object(adapters, "make", return_value=CaptureAdapter()):
                    res = advisor.chat_turn("Varför fastnade bygget?", project_path=root, agent="codex", read_only=True)

            self.assertTrue(res["ok"])
            self.assertEqual(tree_digest(studio_home), before_home)
            self.assertEqual(tree_digest(root), before_root)
            prompt_text = captured[0]
            self.assertIn("DEMO_MODEL_DOUBLE=1 node server.mjs", prompt_text)
            self.assertIn("localhost/aistudio-check-ui:0.1", prompt_text)
            self.assertIn("no approval after 2 review rounds", prompt_text)
            self.assertIn("Server listening on 4385 (testdubblett)", prompt_text)
            self.assertIn("Missing runtime proof", prompt_text)
            self.assertIn("80/20", prompt_text)
            self.assertNotIn(obs_canary, prompt_text)
            self.assertNotIn(secret_val, prompt_text)

    def test_quota_uses_reset_without_crash_auto_fallback_and_pinned_stop(self):
        with tempfile.TemporaryDirectory() as tmp:
            base = Path(tmp)
            studio_home = base / "home"
            write_json(studio_home / "config.json", {
                "mandate": {"claude": True, "codex": True},
                "security_exceptions": {"claude": "test", "codex": "test"},
                "roles": {"chat": ["claude", "codex"]},
            })
            led = Ledger(studio_home / "ledger.db")
            try:
                led.set_capability("claude", "1.0", "ok", True, {})
                led.set_capability("codex", "1.0", "ok", True, {})
            finally:
                led.close()

            calls = []
            reset_ts = 9999999999.0

            def fake_make(name, _cfg):
                class _Ad:
                    def installed(self):
                        return True

                    def invoke(self, role, write, prompt, cwd, timeout, schema):
                        calls.append(name)
                        if name == "claude":
                            return adapters.AgentResult(
                                "claude", role, False, kind="quota", reset=reset_ts, detail="5-hour limit reached"
                            )
                        return adapters.AgentResult("codex", role, True, text="Fallback answer from codex")
                return _Ad()

            with patch.dict(os.environ, {"AISTUDIO_HOME": str(studio_home)}), \
                    patch.object(adapters, "make", side_effect=fake_make):
                # 1) Pinned mode: pinned claude returns clean quota error without silently switching to codex, and records cooldown from r.reset!
                res_pin = advisor.chat_turn("Hej pinnad", project_path=None, agent="claude", read_only=False)
                self.assertFalse(res_pin["ok"])
                self.assertEqual(calls, ["claude"])
                self.assertIn("quota", res_pin["error"])
                led2 = Ledger(studio_home / "ledger.db")
                try:
                    self.assertEqual(led2.quota_until("claude"), reset_ts)
                    # Clear cooldown to test auto-mode live fallback on quota hit
                    led2.con.execute("DELETE FROM quota")
                finally:
                    led2.close()

                # 2) Auto mode: claude hits quota -> records cooldown via r.reset (no AttributeError!) and falls back to codex
                calls.clear()
                res_auto = advisor.chat_turn("Hej auto", project_path=None, agent=None, read_only=False)
                self.assertTrue(res_auto["ok"])
                self.assertEqual(res_auto["agent"], "codex")
                self.assertEqual(calls, ["claude", "codex"])
                led3 = Ledger(studio_home / "ledger.db")
                try:
                    self.assertEqual(led3.quota_until("claude"), reset_ts)
                finally:
                    led3.close()

    def test_dirty_files_generic_notice_never_leaks_untracked_filenames(self):
        with tempfile.TemporaryDirectory() as tmp:
            base = Path(tmp)
            root = base / "project"
            root.mkdir()
            gitx.git(["init", "-b", "main"], root)
            write_json(root / ".ai" / "project.json", {"id": "dirty-proj", "name": "DirtyDemo"})
            gitx.git(["add", "."], root)
            gitx.git(["commit", "-m", "init"], root)
            secret_file = ".env.secret_canary_9911"
            (root / secret_file).write_text("API_KEY=supersecret\n", encoding="utf-8")

            studio_home = base / "home"
            write_json(studio_home / "config.json", {
                "mandate": {"codex": True},
                "security_exceptions": {"codex": "test"},
            })
            before_root = tree_digest(root)
            captured = []

            class CaptureAd:
                def installed(self):
                    return True

                def invoke(self, role, write, prompt, cwd, timeout, schema):
                    captured.append(prompt)
                    return adapters.AgentResult("codex", role, True, text="OK")

            with patch.dict(os.environ, {"AISTUDIO_HOME": str(studio_home)}), \
                    patch.object(adapters, "make", return_value=CaptureAd()):
                res = advisor.chat_turn("Status?", project_path=root, agent="codex", read_only=True)

            self.assertTrue(res["ok"])
            self.assertEqual(res["dirty_files"], 1)
            self.assertEqual(tree_digest(root), before_root)
            self.assertIn("1 lokala ocommittade ändringar", captured[0])
            self.assertNotIn(secret_file, captured[0])
            self.assertNotIn(secret_file, repr(res))
