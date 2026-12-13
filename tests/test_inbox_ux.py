"""Tests for Inbox UX 2.0 details endpoint, free-text reply, and planner Q&A continuation."""
from __future__ import annotations

import http.client
import json
import sqlite3
import tempfile
import threading
import unittest
from contextlib import ExitStack, closing, contextmanager
from pathlib import Path
from unittest.mock import patch

from aistudio import gitx, prompts, webui
from aistudio.common import write_json
from aistudio.conductor import open_store


@contextmanager
def running_server(project: Path):
    with webui.make_server(project=project, port=0) as server:
        thread = threading.Thread(target=server.serve_forever, daemon=True)
        thread.start()
        try:
            yield server
        finally:
            server.shutdown()
            thread.join(timeout=5)


def http_req(server, path: str, method: str = "GET", headers=None, body: bytes = b""):
    conn = http.client.HTTPConnection("127.0.0.1", server.server_port, timeout=10)
    try:
        hdrs = dict(headers or {})
        hdrs.setdefault("Host", f"127.0.0.1:{server.server_port}")
        conn.request(method, path, body=body, headers=hdrs)
        resp = conn.getresponse()
        raw = resp.read().decode("utf-8")
        return resp.status, json.loads(raw), raw
    finally:
        conn.close()


class InboxUXTests(unittest.TestCase):
    def setUp(self):
        self.stack = ExitStack()
        self.addCleanup(self.stack.close)
        folder = Path(self.stack.enter_context(tempfile.TemporaryDirectory())).resolve()
        self.home = folder / "home"
        self.stack.enter_context(patch.dict("os.environ", {"AISTUDIO_HOME": str(self.home)}))
        self.stack.enter_context(patch.object(webui.Path, "cwd", return_value=folder))
        self.root = folder / "proj"
        self.root.mkdir()
        self.project_id = "synthetic-inbox-ux"
        gitx.git(["init", "-b", "main"], self.root)
        write_json(self.root / ".ai" / "project.json", {"id": self.project_id, "name": "Demo UX", "verify": []})
        gitx.git(["add", ".ai/project.json"], self.root)
        gitx.git(["commit", "-m", "init"], self.root)
        self.server = self.stack.enter_context(running_server(self.root))

    def _post_reply(self, payload: dict, token: str | None = None, origin: str | None = None):
        body = json.dumps(payload).encode("utf-8")
        host = f"127.0.0.1:{self.server.server_port}"
        hdrs = {
            "Host": host,
            "Origin": origin if origin is not None else f"http://{host}",
            "Content-Type": "application/json",
            "Content-Length": str(len(body)),
        }
        if token is not None:
            hdrs["X-AIStudio-Token"] = token
        return http_req(self.server, "/api/answer/reply", "POST", headers=hdrs, body=body)

    def test_inbox_details_returns_full_text_metadata_and_redacts_observations(self):
        canary = "PRIVATE_INBOX_CANARY_9981"
        self.home.mkdir(parents=True, exist_ok=True)
        with closing(sqlite3.connect(self.home / "ledger.db")) as con:
            con.execute("CREATE TABLE IF NOT EXISTS observations (id INTEGER PRIMARY KEY, text TEXT)")
            con.execute("INSERT INTO observations(text) VALUES (?)", (canary,))
            con.commit()

        long_desc = ("Detta är en utförlig fråga från planeraren. " * 12) + f"Hemlighet: {canary} sk-ant-SECRETKEY123456"
        self.assertGreater(len(long_desc), 400)

        with closing(open_store(self.project_id)) as store:
            gid = store.goal_add("Bygg chattflöde")
            store.goal_update(gid, status="blocked")
            q_dom = store.question_add(
                "domain",
                {
                    "description": long_desc,
                    "consequence": f"Goal {gid} waits for the answer.",
                    "continues": "Other goals.",
                },
                "Answer the question clearly.",
                False,
                False,
                None,
                goal=gid,
            )
            q_idea = store.question_add(
                "ideation",
                {"title": "Förbättra meny", "goal_text": "Gör menyn snabbare"},
                "Gör menyn snabbare",
                False,
                True,
                None,
            )

        status, data, raw = http_req(self.server, f"/api/inbox/details?project={self.project_id}")
        self.assertEqual(status, 200)
        self.assertNotIn(canary, raw)
        self.assertNotIn("SECRETKEY123456", raw)
        by_id = {it["id"]: it for it in data["items"]}
        self.assertEqual(set(by_id), {q_dom, q_idea})

        dom = by_id[q_dom]
        self.assertGreater(len(dom["text"]), 300)
        self.assertEqual(dom["goal"], gid)
        self.assertEqual(dom["goal_title"], "Bygg chattflöde")
        self.assertTrue(dom["needs_text"])
        self.assertIn("Godkänn", "Godkänn " + dom["accept_help"])
        self.assertTrue(dom["consequence"])
        self.assertTrue(dom["recommendation"])
        self.assertIn("[REDACTED]", dom["text"])

        idea = by_id[q_idea]
        self.assertFalse(idea["needs_text"])
        self.assertIn("mål", idea["accept_help"].lower())

    def test_answer_reply_requires_csrf_validates_text_and_unblocks_goal(self):
        with closing(open_store(self.project_id)) as store:
            gid = store.goal_add("Bygg ekonomi-chatt")
            store.goal_update(gid, status="blocked")
            qid = store.question_add(
                "domain",
                {"description": "Ska Docker Compose krävas?"},
                "Answer the question.",
                False,
                False,
                None,
                goal=gid,
            )

        # Missing token -> 403
        st, _, _ = self._post_reply({"project": self.project_id, "id": qid, "text": "Nej"}, token=None)
        self.assertEqual(st, 403)
        # Wrong origin -> 403
        st, _, _ = self._post_reply(
            {"project": self.project_id, "id": qid, "text": "Nej"},
            token=self.server.session_token,
            origin="http://evil.example",
        )
        self.assertEqual(st, 403)
        # Empty / whitespace text -> 400
        for bad_text in ("", "   ", "x" * 4001, 123, None):
            st, _, _ = self._post_reply(
                {"project": self.project_id, "id": qid, "text": bad_text},
                token=self.server.session_token,
            )
            self.assertEqual(st, 400)

        # Valid reply saves answer & unblocks goal to queued
        st, data, _ = self._post_reply(
            {"project": self.project_id, "id": qid, "text": "Skippa Docker, testa allt i sandlådan."},
            token=self.server.session_token,
        )
        self.assertEqual(st, 200)
        self.assertTrue(data["ok"])
        with closing(open_store(self.project_id)) as store:
            q = next(x for x in store.questions(None) if x["id"] == qid)
            self.assertEqual(q["status"], "answered")
            self.assertEqual(q["answer"], "Skippa Docker, testa allt i sandlådan.")
            self.assertEqual(store.goal(gid)["status"], "queued")

    def test_plan_prompt_includes_owner_answers(self):
        prompt = prompts.plan(
            {"id": "G-002", "title": "Bygg periodrapport"},
            "Vision text",
            "Reqs text",
            "",
            4,
            answers="- Q-005: Ska Docker användas?\n  Answer: Nej, kör enbart i sandlådan.",
        )
        self.assertIn("Product owner's answers to earlier planning questions", prompt)
        self.assertIn("Nej, kör enbart i sandlådan.", prompt)


if __name__ == "__main__":
    unittest.main()
