"""Tests for AI Studio 1.1.1 general sandbox guards: preflight, defect-loop breaker, import detection, Containerfiles."""
from __future__ import annotations

import json
import os
import tempfile
import unittest
from pathlib import Path
from unittest.mock import patch

from aistudio import common, conductor, gitx, project, prompts


ROOT = Path(__file__).resolve().parent.parent


class SandboxGuardTests(unittest.TestCase):
    def test_containerfiles_use_node22_and_pinned_shared_playwright(self):
        c_base = (ROOT / "containers" / "check.Containerfile").read_text(encoding="utf-8")
        c_ui = (ROOT / "containers" / "check-ui.Containerfile").read_text(encoding="utf-8")
        self.assertIn("FROM docker.io/library/node:22-slim AS node22", c_base)
        self.assertIn("FROM docker.io/library/node:22-slim AS node22", c_ui)
        self.assertIn("ARG PLAYWRIGHT_VERSION=", c_ui)
        self.assertIn("playwright==${PLAYWRIGHT_VERSION}", c_ui)
        self.assertIn("playwright@${PLAYWRIGHT_VERSION}", c_ui)
        self.assertIn("PLAYWRIGHT_BROWSERS_PATH=/opt/playwright-browsers", c_ui)

    def test_prompts_forbid_shell_evidence_tasks_across_roles(self):
        g = {"id": "G-001", "title": "Build feature"}
        t = {"id": "T-001", "goal": "G-001", "title": "Task"}
        plan_txt = prompts.plan(g, "", "", "", 4)
        pr_txt = prompts.plan_review(g, {"criteria": [], "tasks": []}, "")
        rev_txt = prompts.review(t, {}, "", "")
        prod_txt = prompts.product(g, "", "", [])
        self.assertIn("Docker Compose", plan_txt)
        self.assertIn("questions", plan_txt)
        self.assertIn("runtime-generated screenshots", pr_txt)
        self.assertIn("runtime-generated screenshots", rev_txt)
        self.assertIn("commit runtime logs, screenshots, or evidence files", prod_txt)

    def test_detect_verify_and_inspect_folder_capture_build_test_and_nested_web(self):
        with tempfile.TemporaryDirectory() as td:
            p = Path(td) / "app"
            (p / "demo" / "public").mkdir(parents=True)
            (p / "demo" / "public" / "index.html").write_text("<html></html>", encoding="utf-8")
            (p / "package.json").write_text(json.dumps({
                "name": "sample",
                "scripts": {"build": "tsc", "test": "node --test"},
            }), encoding="utf-8")
            (p / "tsconfig.json").write_text("{}", encoding="utf-8")
            info = project.inspect_folder(p)
            self.assertEqual(info["stack"], "node-ts")
            self.assertEqual(info["verify"], ["npm run build", "npm test --silent"])
            self.assertTrue(info["has_web_ui"])

            # Default npm init placeholder test script must be skipped
            (p / "package.json").write_text(json.dumps({
                "name": "sample",
                "scripts": {"build": "tsc", "test": 'echo "Error: no test specified" && exit 1'},
            }), encoding="utf-8")
            self.assertEqual(project.detect_verify(p), ["npm run build"])

    def test_sandbox_preflight_blocks_incompatible_node_or_missing_image(self):
        with tempfile.TemporaryDirectory() as td:
            home = Path(td) / "home"
            proj = Path(td) / "node22app"
            proj.mkdir()
            (proj / "package.json").write_text(json.dumps({
                "name": "demo", "engines": {"node": ">=22.0.0"}, "scripts": {"build": "true"},
            }), encoding="utf-8")
            gitx.git(["init", "-q", "-b", "main"], proj)
            gitx.git(["add", "package.json"], proj)
            gitx.git(["commit", "-q", "-m", "init"], proj)
            with patch.dict(os.environ, {"AISTUDIO_HOME": str(home)}):
                project.init(proj, name="Node22App", verify=["true"], commit=True)
                gid = project.add_goal(proj, "Test preflight")
                c = conductor.Conductor(proj, backend="podman")
                try:
                    g = c.store.goal(gid)
                    tip = gitx.rev(proj, c.integ)

                    # 1. Missing image blocks with env question
                    with patch.object(conductor, "run", return_value=common.Run(1, "", "not found", False, 0.1)):
                        err = c.check_sandbox_preflight(g, tip)
                    self.assertIn("missing", err)
                    self.assertTrue(any(q["kind"] == "env" for q in c.store.questions("open")))

                    # 2. Node 20 in sandbox vs engines.node >=22 blocks cleanly
                    c._sandbox_preflight_cache.clear()
                    def fake_run_old(argv, **_kw):
                        if argv[1:3] == ["image", "inspect"]:
                            return common.Run(0, "[]", "", False, 0.1)
                        return common.Run(0, "v20.19.2\n", "", False, 0.1)
                    with patch.object(conductor, "run", side_effect=fake_run_old):
                        err2 = c.check_sandbox_preflight(g, tip)
                    self.assertIn("requires Node", err2)
                    self.assertIn("has Node 20", err2)

                    # 3. Node 22 in sandbox passes
                    c._sandbox_preflight_cache.clear()
                    def fake_run_ok(argv, **_kw):
                        if argv[1:3] == ["image", "inspect"]:
                            return common.Run(0, "[]", "", False, 0.1)
                        return common.Run(0, "v22.15.0\n", "", False, 0.1)
                    with patch.object(conductor, "run", side_effect=fake_run_ok):
                        err3 = c.check_sandbox_preflight(g, tip)
                    self.assertEqual(err3, "")
                finally:
                    c.store.close()
                    c.ledger.close()

    def test_repeated_product_defect_stops_loop_and_escalates_question(self):
        with tempfile.TemporaryDirectory() as td:
            home = Path(td) / "home"
            proj = Path(td) / "loopapp"
            with patch.dict(os.environ, {"AISTUDIO_HOME": str(home)}):
                project.spark(proj, "Demo goal", name="LoopApp", stack="python", ui=False)
                c = conductor.Conductor(proj, backend="unshare")
                try:
                    g = c.store.goals()[0]
                    finding = [{
                        "requirement": "R1",
                        "problem": "KORPROTOKOLL.md saknar dokumenterat körutfall och bevisfiler under evidence/demo/",
                        "evidence": "evidence/demo/ missing",
                    }]
                    # First time creates one Fix: task
                    st1 = c.defects(g, finding)
                    self.assertEqual(st1, "continue")
                    fix_tasks = [t for t in c.store.tasks(g["id"]) if t["title"].startswith("Fix:")]
                    self.assertEqual(len(fix_tasks), 1)

                    # Second time with the same/similar problem must stop looping and ask the product owner
                    g = c.store.goal(g["id"])
                    st2 = c.defects(g, [{
                        "requirement": "R1",
                        "problem": "KORPROTOKOLL.md saknar dokumenterat körutfall och bevisfiler i evidence/demo/",
                        "evidence": "still missing",
                    }])
                    self.assertEqual(st2, "blocked")
                    fix_tasks2 = [t for t in c.store.tasks(g["id"]) if t["title"].startswith("Fix:")]
                    self.assertEqual(len(fix_tasks2), 1)  # NO redundant second Fix task
                    self.assertTrue(any(q["kind"] == "defects" for q in c.store.questions("open")))
                    self.assertTrue(any(e["kind"] == "defect_loop_stopped" for e in c.store.events("defect_loop_stopped")))
                finally:
                    c.store.close()
                    c.ledger.close()


if __name__ == "__main__":
    unittest.main()
