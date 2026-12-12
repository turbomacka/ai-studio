"""Tests for AI Studio 0.4.0 speed & parallelism (tree-SHA verify cache, parallel negotiation, parallel tasks)."""
import json
import os
import shutil
import tempfile
import time
import unittest
from pathlib import Path
from unittest.mock import patch

from aistudio import gitx, pilot, project, roles, sandbox, webui
from aistudio.conductor import Conductor, open_ledger


class SpeedAndParallelismTests(unittest.TestCase):
    def setUp(self):
        self.tmp = Path(tempfile.mkdtemp(prefix="aistudio-speed-")).resolve()
        self.saved = os.environ.get("AISTUDIO_HOME")
        os.environ["AISTUDIO_HOME"] = str(self.tmp / "home")
        self.addCleanup(self._cleanup)

    def _cleanup(self):
        if self.saved is None:
            os.environ.pop("AISTUDIO_HOME", None)
        else:
            os.environ["AISTUDIO_HOME"] = self.saved
        shutil.rmtree(self.tmp, ignore_errors=True)

    def test_tree_sha_verify_cache_skips_identical_tree_and_misses_on_change(self):
        if sandbox.detect()[0] == "none":
            self.skipTest("no sandbox here")
        pilot.locate_fakeagent()
        pilot.user_config()

        proj = self.tmp / "cacheproj"
        project.spark(proj, "Testa verify tree cache", stack="python", build_ui_image=False)
        c = Conductor(proj)
        base = gitx.rev(proj, "HEAD")
        g = {"id": "G-001", "trusted_ref": base}

        # Create an empty commit (new commit SHA, IDENTICAL git tree SHA!)
        gitx.git(["commit", "--allow-empty", "-q", "-m", "same tree different commit"], proj)
        same_tree_commit = gitx.rev(proj, "HEAD")
        self.assertNotEqual(base, same_tree_commit)
        self.assertEqual(gitx.tree_sha(proj, base), gitx.tree_sha(proj, same_tree_commit))

        # Create a commit that changes 1 byte (different tree SHA -> must miss cache!)
        (proj / "README.md").write_text("changed 1 byte\n", encoding="utf-8")
        gitx.git(["add", "README.md"], proj)
        gitx.git(["commit", "-q", "-m", "changed tree"], proj)
        diff_tree_commit = gitx.rev(proj, "HEAD")

        with patch.object(sandbox, "verify", wraps=sandbox.verify) as wrapped:
            r1 = c.verify_commit(base, g, [])
            self.assertTrue(r1["ok"])
            self.assertEqual(wrapped.call_count, 1)

            # Different commit SHA, identical tree SHA -> cache HIT, 0 extra sandbox calls!
            r2 = c.verify_commit(same_tree_commit, g, [])
            self.assertTrue(r2["ok"])
            self.assertTrue(r2.get("cached_tree"))
            self.assertEqual(r2["candidate"], same_tree_commit)
            self.assertEqual(wrapped.call_count, 1)

            # Changed 1 byte -> different tree SHA -> cache MISS, runs sandbox!
            r3 = c.verify_commit(diff_tree_commit, g, [])
            self.assertTrue(r3["ok"])
            self.assertFalse(r3.get("cached_tree", False))
            self.assertEqual(wrapped.call_count, 2)

    def test_parallel_role_negotiation_runs_concurrently(self):
        pilot.locate_fakeagent()
        pilot.user_config()
        proj = self.tmp / "parneg"
        project.spark(proj, "Testa parallell rollförhandling", stack="python", build_ui_image=False)

        pitch = {
            "sleep": 0.6,
            "json": {
                "summary": "Enad laguppställning direkt.",
                "assignments": {
                    "plan": "claude", "plan_review": "codex", "build": "codex",
                    "test": "claude", "review": "claude", "product": "gemini", "arbitrate": "gemini",
                },
                "motivations": {
                    "plan": "Claude planerar.", "plan_review": "Codex granskar plan.",
                    "build": "Codex bygger.", "test": "Claude testar.",
                    "review": "Claude granskar.", "product": "Gemini verifierar.",
                    "arbitrate": "Gemini medlar.",
                },
                "agrees_with_others": True,
            },
        }
        script = {
            "claude:negotiate:r1": pitch,
            "codex:negotiate:r1": pitch,
            "gemini:negotiate:r1": pitch,
        }
        with pilot.fake_cli(script):
            pilot.clear_agents()
            t0 = time.monotonic()
            res = roles.negotiate_roles(proj, goal_title="Bygg snabbt")
            elapsed = time.monotonic() - t0
            self.assertEqual(res["status"], "ok")
            self.assertEqual(res["rounds"], 1)
            self.assertEqual(res["method"], "unanimous_round_1")
            # Sequential 3 x 0.6s would take >= 1.8s; parallel finishes well under 1.6s
            self.assertLess(elapsed, 1.6, f"expected parallel round <1.6s, took {elapsed:.2f}s")

    def test_next_tasks_file_overlap_guard_and_parallel_execution_with_serial_merge(self):
        if sandbox.detect()[0] == "none":
            self.skipTest("no sandbox here")
        pilot.locate_fakeagent()
        pilot.user_config()

        proj = self.tmp / "parproj"
        project.spark(proj, "Bygg tre oberoende moduler parallellt", stack="python", build_ui_image=False)

        plan_json = {
            "criteria": [
                {"id": "C1", "text": "Modul A finns", "test": "unit"},
                {"id": "C2", "text": "Modul B finns", "test": "unit"},
                {"id": "C3", "text": "Modul C finns", "test": "unit"},
                {"id": "C4", "text": "Sammanställning klar", "test": "unit"},
            ],
            "tasks": [
                {"title": "Modul A", "objective": "Skapa app/mod_a.py", "tier": "economy",
                 "criteria": ["C1"], "files": ["app/mod_a.py"], "depends": [], "acceptance": ["app/mod_a.py finns"]},
                {"title": "Modul B", "objective": "Skapa app/mod_b.py", "tier": "economy",
                 "criteria": ["C2"], "files": ["app/mod_b.py"], "depends": [], "acceptance": ["app/mod_b.py finns"]},
                {"title": "Modul C", "objective": "Skapa app/mod_c.py", "tier": "economy",
                 "criteria": ["C3"], "files": ["app/mod_c.py"], "depends": [], "acceptance": ["app/mod_c.py finns"]},
                {"title": "Koppla ihop", "objective": "Uppdatera README", "tier": "economy",
                 "criteria": ["C4"], "files": ["README.md"], "depends": [0, 1, 2], "acceptance": ["README uppdaterad"]},
            ],
        }
        script = {
            "plan:G-001": {"json": plan_json},
            "build:T-001": {"edits": {"app/mod_a.py": "A = 1\n"}},
            "build:T-002": {"edits": {"app/mod_b.py": "B = 2\n"}},
            "build:T-003": {"edits": {"app/mod_c.py": "C = 3\n"}},
            "build:T-004": {"append": {"README.md": "\nAll three modules wired.\n"}},
        }
        with pilot.fake_cli(script):
            pilot.clear_agents()
            c = Conductor(proj)
            self.assertEqual(c.run(max_hours=0.2, parallel=3), 0)
            self.assertEqual(c.store.goal("G-001")["status"], "done")
            self.assertEqual(len(c.store.incidents()), 0)
            for rel in ("app/mod_a.py", "app/mod_b.py", "app/mod_c.py"):
                self.assertTrue((proj / rel).is_file(), f"missing merged file {rel}")
            self.assertIn("All three modules wired.", (proj / "README.md").read_text(encoding="utf-8"))

            # Verify file-overlap guard on next_tasks() directly
            gid2 = project.add_goal(proj, "Overlappande filer")
            c.store.goal_update(gid2, status="active", trusted_ref=gitx.rev(proj, "main"))
            c.store.task_add(gid2, "A1", "economy", "sha", {"files": ["app/shared.py"], "depends": []})
            c.store.task_add(gid2, "A2", "economy", "sha", {"files": ["app/shared.py"], "depends": []})
            c.store.task_add(gid2, "A3", "economy", "sha", {"files": ["app/other.py"], "depends": []})
            g2 = c.store.goal(gid2)
            batch = c.next_tasks(g2, max_n=3)
            self.assertEqual([x["title"] for x in batch], ["A1", "A3"])

    def test_live_timing_summary_excludes_observations(self):
        pilot.locate_fakeagent()
        pilot.user_config()
        proj = self.tmp / "timingproj"
        project.spark(proj, "Testa tidsfördelning", stack="python", build_ui_image=False)
        cfg = json.loads((proj / ".ai" / "project.json").read_text(encoding="utf-8"))
        st = Conductor(proj).store
        st.con.execute("INSERT INTO ops VALUES('k1','build','G-001','T-001','codex','done',100.0,165.0,'{}')")
        st.con.execute("INSERT INTO ops VALUES('k2','verify','G-001',NULL,NULL,'done',200.0,212.0,'{}')")
        open_ledger().observe(cfg["id"], "G-001", "T-001", "codex", "note", "TIMING_SECRET_OBS_987654")
        payload = webui._live_payload(proj, cfg)
        pub = webui.public("/api/live", payload)
        self.assertEqual(len(pub["timing"]), 2)
        self.assertEqual(pub["timing"][0]["kind"], "build")
        self.assertEqual(pub["timing"][0]["seconds"], 65)
        self.assertNotIn("TIMING_SECRET_OBS_987654", json.dumps(pub))


if __name__ == "__main__":
    unittest.main()
