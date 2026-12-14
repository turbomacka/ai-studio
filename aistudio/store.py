"""Persistent state in SQLite: a project database and a user-level ledger shared by all projects.

Both live under AI Studio's own directory, outside every repository, so no agent can write to them.
"""
from __future__ import annotations

import json
import sqlite3
import threading
import time
from pathlib import Path

# The SQLite file can exist before its observations table has been created.
ledger_init_lock = threading.Lock()

PROJECT_SCHEMA = """
CREATE TABLE IF NOT EXISTS meta(key TEXT PRIMARY KEY, value TEXT);
CREATE TABLE IF NOT EXISTS events(id INTEGER PRIMARY KEY AUTOINCREMENT, ts REAL, goal TEXT, task TEXT,
    kind TEXT, data TEXT);
CREATE TABLE IF NOT EXISTS ops(key TEXT PRIMARY KEY, kind TEXT, goal TEXT, task TEXT, agent TEXT, status TEXT,
    started REAL, ended REAL, result TEXT);
CREATE TABLE IF NOT EXISTS budgets(scope TEXT, id TEXT, parent TEXT, max_calls INTEGER, max_seconds REAL,
    max_tokens INTEGER, used_calls INTEGER DEFAULT 0, used_seconds REAL DEFAULT 0, used_tokens INTEGER DEFAULT 0,
    PRIMARY KEY(scope, id));
CREATE TABLE IF NOT EXISTS goals(id TEXT PRIMARY KEY, seq INTEGER, title TEXT, status TEXT, trusted_ref TEXT,
    lead TEXT, replans INTEGER DEFAULT 0, created REAL, updated REAL, data TEXT);
CREATE TABLE IF NOT EXISTS tasks(id TEXT PRIMARY KEY, goal TEXT, seq INTEGER, title TEXT, status TEXT, stage TEXT,
    tier TEXT, tier_final TEXT, branch TEXT, base TEXT, contract_sha TEXT, owner TEXT, builders TEXT,
    attempts INTEGER DEFAULT 0, rounds INTEGER DEFAULT 0, reason TEXT, updated REAL, data TEXT);
CREATE TABLE IF NOT EXISTS questions(id TEXT PRIMARY KEY, ts REAL, goal TEXT, task TEXT, kind TEXT, body TEXT,
    recommendation TEXT, within_mandate INTEGER, reversible INTEGER, deadline REAL, status TEXT, answer TEXT);
CREATE TABLE IF NOT EXISTS incidents(id INTEGER PRIMARY KEY AUTOINCREMENT, ts REAL, goal TEXT, task TEXT,
    kind TEXT, detail TEXT);
"""

LEDGER_SCHEMA = """
CREATE TABLE IF NOT EXISTS quota(agent TEXT PRIMARY KEY, until REAL, reason TEXT, updated REAL);
CREATE TABLE IF NOT EXISTS usage(id INTEGER PRIMARY KEY AUTOINCREMENT, ts REAL, project TEXT, agent TEXT,
    role TEXT, seconds REAL, input_tokens INTEGER, output_tokens INTEGER, cost_estimate_usd REAL,
    tokens_reported INTEGER, model TEXT, ok INTEGER);
CREATE TABLE IF NOT EXISTS capabilities(agent TEXT PRIMARY KEY, version TEXT, auth TEXT, unattended INTEGER,
    details TEXT, checked REAL);
CREATE TABLE IF NOT EXISTS observations(id INTEGER PRIMARY KEY AUTOINCREMENT, ts REAL, project TEXT, goal TEXT,
    task TEXT, agent TEXT, kind TEXT, text TEXT);
CREATE TABLE IF NOT EXISTS outcomes(id INTEGER PRIMARY KEY AUTOINCREMENT, ts REAL, project TEXT, goal TEXT,
    task TEXT, tier TEXT, builders TEXT, attempts INTEGER, review_rounds INTEGER, calls INTEGER, status TEXT);
"""


def _connect(path: Path, schema: str) -> sqlite3.Connection:
    path.parent.mkdir(parents=True, exist_ok=True)
    con = sqlite3.connect(str(path), timeout=30, isolation_level=None, check_same_thread=False)
    con.row_factory = sqlite3.Row
    con.execute("PRAGMA journal_mode=WAL")
    con.execute("PRAGMA busy_timeout=30000")
    con.executescript(schema)
    return con


def _row(r):
    if r is None:
        return None
    d = dict(r)
    for k in ("data", "builders", "result", "details"):
        if k in d and isinstance(d[k], str) and d[k][:1] in "[{":
            try:
                d[k] = json.loads(d[k])
            except ValueError:
                pass
    return d


class _Db:
    def _init_lock(self) -> None:
        self._lock = threading.RLock()

    def close(self) -> None:
        lock = getattr(self, "_lock", None)
        if lock is not None:
            with lock:
                con = getattr(self, "con", None)
                if con is not None:
                    con.close()
                    self.con = None
        else:
            con = getattr(self, "con", None)
            if con is not None:
                con.close()
                self.con = None

    def __del__(self):
        try:
            self.close()
        except Exception:
            pass


class Ledger(_Db):
    """User-level: usage limits, capabilities and usage across all projects."""

    def __init__(self, path: Path):
        self._init_lock()
        self.path = path
        with ledger_init_lock:
            self.con = _connect(path, LEDGER_SCHEMA)

    def cooldown(self, agent: str, until: float, reason: str) -> None:
        with self._lock:
            cur = self.quota_until(agent)
            if until > cur:
                self.con.execute("INSERT OR REPLACE INTO quota VALUES(?,?,?,?)", (agent, until, reason, time.time()))

    def quota_until(self, agent: str) -> float:
        with self._lock:
            r = self.con.execute("SELECT until FROM quota WHERE agent=?", (agent,)).fetchone()
            return float(r["until"]) if r else 0.0

    def record_usage(self, project: str, agent: str, role: str, seconds: float, usage: dict, ok: bool) -> None:
        with self._lock:
            self.con.execute(
                "INSERT INTO usage(ts, project, agent, role, seconds, input_tokens, output_tokens, cost_estimate_usd,"
                " tokens_reported, model, ok) VALUES(?,?,?,?,?,?,?,?,?,?,?)",
                (time.time(), project, agent, role, seconds, usage.get("input_tokens"), usage.get("output_tokens"),
                 usage.get("cost_estimate_usd"), 1 if usage.get("reported") else 0, usage.get("model"), 1 if ok else 0))

    def observe(self, project: str, goal, task, agent, kind: str, text: str) -> None:
        """Organisational memory, part 1. Recorded automatically, never turned into instructions."""
        with self._lock:
            self.con.execute("INSERT INTO observations(ts, project, goal, task, agent, kind, text) VALUES(?,?,?,?,?,?,?)",
                             (time.time(), project, goal, task, agent, kind, text[:600]))

    def observations(self, limit: int = 50) -> list:
        with self._lock:
            return [_row(r) for r in self.con.execute("SELECT * FROM observations ORDER BY id DESC LIMIT ?", (limit,))]

    def record_outcome(self, project: str, task: dict, calls: int) -> None:
        """Organisational memory, part 2. Objective run data per finished task."""
        with self._lock:
            self.con.execute("INSERT INTO outcomes(ts, project, goal, task, tier, builders, attempts, review_rounds, calls,"
                             " status) VALUES(?,?,?,?,?,?,?,?,?,?)",
                             (time.time(), project, task.get("goal"), task.get("id"),
                              task.get("tier_final") or task.get("tier"), json.dumps(task.get("builders") or []),
                              int(task.get("attempts") or 0), int(task.get("rounds") or 0), calls,
                              task.get("status")))

    def calls_since(self, agent: str, since: float) -> int:
        with self._lock:
            r = self.con.execute("SELECT COUNT(*) AS n FROM usage WHERE agent=? AND ts>=?", (agent, since)).fetchone()
            return int(r["n"])

    def set_capability(self, agent: str, version: str, auth: str, unattended: bool, details: dict) -> None:
        with self._lock:
            self.con.execute("INSERT OR REPLACE INTO capabilities VALUES(?,?,?,?,?,?)",
                             (agent, version, auth, 1 if unattended else 0, json.dumps(details), time.time()))

    def capability(self, agent: str):
        with self._lock:
            return _row(self.con.execute("SELECT * FROM capabilities WHERE agent=?", (agent,)).fetchone())


class Store(_Db):
    """One project's execution state, event log and budgets."""

    def __init__(self, path: Path):
        self._init_lock()
        self.path = path
        self.con = _connect(path, PROJECT_SCHEMA)

    # ----- events and incidents
    observer = None

    def event(self, event_kind: str, goal: str | None = None, task: str | None = None, **data) -> None:
        with self._lock:
            self.con.execute("INSERT INTO events(ts, goal, task, kind, data) VALUES(?,?,?,?,?)",
                             (time.time(), goal, task, event_kind, json.dumps(data, default=str)))
        if self.observer is not None:
            try:
                self.observer(event_kind, goal, task, data)
            except Exception:  # memory is best effort and never stops the work
                pass

    def events(self, kind: str | None = None, task: str | None = None) -> list:
        with self._lock:
            q, args = "SELECT * FROM events WHERE 1=1", []
            if kind:
                q, args = q + " AND kind=?", args + [kind]
            if task:
                q, args = q + " AND task=?", args + [task]
            return [_row(r) for r in self.con.execute(q + " ORDER BY id", args)]

    def incident(self, kind: str, detail: str, goal: str | None = None, task: str | None = None) -> None:
        with self._lock:
            self.con.execute("INSERT INTO incidents(ts, goal, task, kind, detail) VALUES(?,?,?,?,?)",
                             (time.time(), goal, task, kind, detail))
        self.event("incident", goal, task, incident=kind, detail=detail)

    def incidents(self) -> list:
        with self._lock:
            return [_row(r) for r in self.con.execute("SELECT * FROM incidents ORDER BY id")]

    # ----- idempotent operations
    def op_state(self, key: str) -> str | None:
        with self._lock:
            r = self.con.execute("SELECT status FROM ops WHERE key=?", (key,)).fetchone()
            return r["status"] if r else None

    def op_result(self, key: str):
        with self._lock:
            r = self.con.execute("SELECT result FROM ops WHERE key=?", (key,)).fetchone()
            return _row(r)["result"] if r else None

    def op_begin(self, key: str, kind: str, goal=None, task=None, agent=None) -> None:
        with self._lock:
            self.con.execute("INSERT OR REPLACE INTO ops(key, kind, goal, task, agent, status, started) "
                             "VALUES(?,?,?,?,?,?,?)", (key, kind, goal, task, agent, "started", time.time()))

    def op_end(self, key: str, status: str, result=None) -> None:
        with self._lock:
            self.con.execute("UPDATE ops SET status=?, ended=?, result=? WHERE key=?",
                             (status, time.time(), json.dumps(result, default=str), key))

    def interrupted_ops(self) -> list:
        with self._lock:
            return [_row(r) for r in self.con.execute("SELECT * FROM ops WHERE status='started'")]

    # ----- budgets
    def budget_set(self, scope: str, ident: str, parent: str | None, calls: int, seconds: float,
                   tokens: int | None = None) -> None:
        """Create a budget once. A budget that exists is never reset or enlarged by this call."""
        with self._lock:
            self.con.execute("INSERT OR IGNORE INTO budgets(scope, id, parent, max_calls, max_seconds, max_tokens) "
                             "VALUES(?,?,?,?,?,?)", (scope, ident, parent, calls, seconds, tokens))

    def budget(self, scope: str, ident: str):
        with self._lock:
            return _row(self.con.execute("SELECT * FROM budgets WHERE scope=? AND id=?", (scope, ident)).fetchone())

    def budget_raise(self, scope: str, ident: str, calls: int = 0, seconds: float = 0) -> None:
        """Only after an explicit mandate from the product owner."""
        with self._lock:
            self.con.execute("UPDATE budgets SET max_calls=max_calls+?, max_seconds=max_seconds+? WHERE scope=? AND id=?",
                             (calls, seconds, scope, ident))

    def charge(self, chain, calls: int = 0, seconds: float = 0, tokens: int = 0) -> None:
        with self._lock:
            for scope, ident in chain:
                self.con.execute("UPDATE budgets SET used_calls=used_calls+?, used_seconds=used_seconds+?, "
                                 "used_tokens=used_tokens+? WHERE scope=? AND id=?",
                                 (calls, seconds, tokens, scope, ident))

    def exhausted(self, chain) -> str | None:
        with self._lock:
            for scope, ident in chain:
                b = self.budget(scope, ident)
                if not b:
                    continue
                if b["max_calls"] is not None and b["used_calls"] >= b["max_calls"]:
                    return f"{scope} {ident}: {b['used_calls']} of {b['max_calls']} agent calls used"
                if b["max_seconds"] is not None and b["used_seconds"] >= b["max_seconds"]:
                    return f"{scope} {ident}: {b['used_seconds']:.0f} of {b['max_seconds']:.0f} seconds used"
                if b["max_tokens"] and b["used_tokens"] >= b["max_tokens"]:
                    return f"{scope} {ident}: {b['used_tokens']} of {b['max_tokens']} tokens used"
            return None

    # ----- goals and tasks
    def next_id(self, table: str, prefix: str) -> tuple:
        with self._lock:
            r = self.con.execute(f"SELECT COALESCE(MAX(seq), 0) AS n FROM {table}").fetchone()
            n = int(r["n"]) + 1
            return f"{prefix}-{n:03d}", n

    def goal_add(self, title: str, data: dict | None = None) -> str:
        with self._lock:
            gid, n = self.next_id("goals", "G")
            self.con.execute("INSERT INTO goals(id, seq, title, status, created, updated, data) VALUES(?,?,?,?,?,?,?)",
                             (gid, n, title, "queued", time.time(), time.time(), json.dumps(data or {})))
        self.event("goal_queued", gid, title=title)
        return gid

    def goal(self, gid: str):
        with self._lock:
            return _row(self.con.execute("SELECT * FROM goals WHERE id=?", (gid,)).fetchone())

    def goals(self, status: str | None = None) -> list:
        with self._lock:
            q, args = "SELECT * FROM goals", []
            if status:
                q, args = q + " WHERE status=?", [status]
            return [_row(r) for r in self.con.execute(q + " ORDER BY seq", args)]

    def goal_update(self, gid: str, **fields) -> None:
        self._update("goals", gid, fields)

    def goal_park(self, gid: str, reason: str = "") -> tuple[bool, str, list[str]]:
        """Atomically park a queued/blocked/paused goal and close its open non-release questions."""
        clean_reason = (reason or "").strip()[:300]
        closed_qids: list[str] = []
        with self._lock:
            self.con.execute("BEGIN IMMEDIATE")
            try:
                row = self.con.execute("SELECT status, data FROM goals WHERE id=?", (gid,)).fetchone()
                if not row:
                    self.con.execute("ROLLBACK")
                    return False, "not_found", []
                cur_status = str(row["status"] or "")
                if cur_status not in ("queued", "blocked", "paused"):
                    self.con.execute("ROLLBACK")
                    return False, cur_status, []
                try:
                    gdata = json.loads(row["data"]) if isinstance(row["data"], str) and row["data"] else {}
                except ValueError:
                    gdata = {}
                if not isinstance(gdata, dict):
                    gdata = {}
                gdata["parked_from"] = cur_status
                if clean_reason:
                    gdata["park_reason"] = clean_reason
                cur = self.con.execute(
                    "UPDATE goals SET status='parked', updated=?, data=? WHERE id=? AND status IN ('queued', 'blocked', 'paused')",
                    (time.time(), json.dumps(gdata), gid),
                )
                if cur.rowcount != 1:
                    self.con.execute("ROLLBACK")
                    return False, cur_status, []
                qrows = self.con.execute(
                    "SELECT id FROM questions WHERE goal=? AND status='open' AND kind != 'release' ORDER BY ts",
                    (gid,),
                ).fetchall()
                closed_qids = [str(q["id"]) for q in qrows]
                if closed_qids:
                    close_note = f"Stängd automatiskt när mål {gid} parkerades" + (f": {clean_reason}" if clean_reason else ".")
                    self.con.execute(
                        "UPDATE questions SET status='closed_parked', answer=? WHERE goal=? AND status='open' AND kind != 'release'",
                        (close_note, gid),
                    )
                self.con.execute("COMMIT")
            except Exception:
                self.con.execute("ROLLBACK")
                raise
        self.event("goal_parked", gid, reason=clean_reason, closed_questions=closed_qids)
        return True, "parked", closed_qids

    def goal_unpark(self, gid: str) -> tuple[bool, str]:
        """Atomically unpark a parked goal back to active (if already planned) or queued."""
        with self._lock:
            self.con.execute("BEGIN IMMEDIATE")
            try:
                row = self.con.execute("SELECT status, trusted_ref, data FROM goals WHERE id=?", (gid,)).fetchone()
                if not row:
                    self.con.execute("ROLLBACK")
                    return False, "not_found"
                cur_status = str(row["status"] or "")
                if cur_status != "parked":
                    self.con.execute("ROLLBACK")
                    return False, cur_status
                try:
                    gdata = json.loads(row["data"]) if isinstance(row["data"], str) and row["data"] else {}
                except ValueError:
                    gdata = {}
                if not isinstance(gdata, dict):
                    gdata = {}
                prev = str(gdata.pop("parked_from", "") or "")
                gdata.pop("park_reason", None)
                next_status = "active" if (row["trusted_ref"] and prev != "queued") else "queued"
                cur = self.con.execute(
                    "UPDATE goals SET status=?, updated=?, data=? WHERE id=? AND status='parked'",
                    (next_status, time.time(), json.dumps(gdata), gid),
                )
                if cur.rowcount != 1:
                    self.con.execute("ROLLBACK")
                    return False, cur_status
                self.con.execute("COMMIT")
            except Exception:
                self.con.execute("ROLLBACK")
                raise
        self.event("goal_unparked", gid, restored_status=next_status)
        return True, next_status

    def goal_claim_for_planning(self, gid: str) -> bool:
        """Atomically transition a queued goal to 'planning' so concurrent park returns 409."""
        with self._lock:
            self.con.execute("BEGIN IMMEDIATE")
            try:
                cur = self.con.execute(
                    "UPDATE goals SET status='planning', updated=? WHERE id=? AND status='queued'",
                    (time.time(), gid),
                )
                self.con.execute("COMMIT")
                return cur.rowcount == 1
            except Exception:
                self.con.execute("ROLLBACK")
                raise

    def goal_activate_if_not_parked(self, gid: str, trusted_ref: str) -> bool:
        """Atomically set goal active + trusted_ref only if it was not parked concurrently."""
        with self._lock:
            self.con.execute("BEGIN IMMEDIATE")
            try:
                cur = self.con.execute(
                    "UPDATE goals SET status='active', trusted_ref=?, updated=? WHERE id=? AND status != 'parked'",
                    (trusted_ref, time.time(), gid),
                )
                self.con.execute("COMMIT")
                return cur.rowcount == 1
            except Exception:
                self.con.execute("ROLLBACK")
                raise

    def task_add(self, goal: str, title: str, tier: str, contract_sha: str, data: dict) -> str:
        with self._lock:
            tid, n = self.next_id("tasks", "T")
            self.con.execute("INSERT INTO tasks(id, goal, seq, title, status, stage, tier, contract_sha, builders, "
                             "updated, data) VALUES(?,?,?,?,?,?,?,?,?,?,?)",
                             (tid, goal, n, title, "todo", "build", tier, contract_sha, "[]", time.time(),
                              json.dumps(data)))
            return tid

    def task(self, tid: str):
        with self._lock:
            return _row(self.con.execute("SELECT * FROM tasks WHERE id=?", (tid,)).fetchone())

    def tasks(self, goal: str | None = None) -> list:
        with self._lock:
            q, args = "SELECT * FROM tasks", []
            if goal:
                q, args = q + " WHERE goal=?", [goal]
            return [_row(r) for r in self.con.execute(q + " ORDER BY seq", args)]

    def task_update(self, tid: str, **fields) -> None:
        self._update("tasks", tid, fields)

    def _update(self, table: str, ident: str, fields: dict) -> None:
        if not fields:
            return
        fields = dict(fields)
        fields["updated"] = time.time()
        for k, v in list(fields.items()):
            if isinstance(v, (dict, list)):
                fields[k] = json.dumps(v)
        cols = ", ".join(f"{k}=?" for k in fields)
        with self._lock:
            self.con.execute(f"UPDATE {table} SET {cols} WHERE id=?", (*fields.values(), ident))

    # ----- questions to the product owner
    def question_add(self, kind: str, body: dict, recommendation: str, within_mandate: bool, reversible: bool,
                     deadline: float | None, goal=None, task=None) -> str:
        with self._lock:
            qid, _ = self.next_id_questions()
            self.con.execute("INSERT INTO questions VALUES(?,?,?,?,?,?,?,?,?,?,?,?)",
                             (qid, time.time(), goal, task, kind, json.dumps(body), recommendation,
                              1 if within_mandate else 0, 1 if reversible else 0, deadline, "open", None))
        self.event("question", goal, task, question=qid, kind=kind)
        return qid

    def next_id_questions(self) -> tuple:
        with self._lock:
            r = self.con.execute("SELECT COUNT(*) AS n FROM questions").fetchone()
            n = int(r["n"]) + 1
            return f"Q-{n:03d}", n

    def questions(self, status: str | None = "open") -> list:
        with self._lock:
            q, args = "SELECT * FROM questions", []
            if status:
                q, args = q + " WHERE status=?", [status]
            rows = [_row(r) for r in self.con.execute(q + " ORDER BY ts", args)]
        for r in rows:
            try:
                r["body"] = json.loads(r["body"])
            except (TypeError, ValueError):
                pass
        return rows

    def question_answer(self, qid: str, answer: str, status: str = "answered") -> None:
        with self._lock:
            self.con.execute("UPDATE questions SET status=?, answer=? WHERE id=?", (status, answer, qid))
        self.event("answer", question=qid, status=status)

    def question_answer_open(self, qid: str, answer: str, status: str = "answered") -> bool:
        """Atomically answer a question ONLY if it is still 'open' (prevents race with goal_park)."""
        with self._lock:
            self.con.execute("BEGIN IMMEDIATE")
            try:
                cur = self.con.execute(
                    "UPDATE questions SET status=?, answer=? WHERE id=? AND status='open'",
                    (status, answer, qid),
                )
                self.con.execute("COMMIT")
                changed = cur.rowcount == 1
            except Exception:
                self.con.execute("ROLLBACK")
                raise
        if changed:
            self.event("answer", question=qid, status=status)
        return changed
