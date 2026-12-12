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
