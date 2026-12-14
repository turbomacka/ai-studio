"""The conductor: plans goals, drives tasks through build, verification, tests, review and integration,
verifies the product and releases. It spends no model tokens itself and owns every git change.
"""
from __future__ import annotations

import concurrent.futures
import datetime as _dt
import json
import os
import re
import shlex
import shutil
import tempfile
import threading
import time
from pathlib import Path

from . import adapters, gitx, memory, policy, prompts, roles, sandbox
from .common import Fail, home, now, out, read_json, redact, run, stamp, write_json
from .config import load_project, load_user
from .store import Ledger, Store

TIER_ORDER = policy.TIERS


class Stop(Exception):
    """Raised when a stop was requested or the engine integrity check failed."""


def state_dir(project_id: str) -> Path:
    return home() / "projects" / project_id


def is_running(project_id: str) -> bool:
    """Return True only when a live conductor process currently holds the project lock."""
    lock = state_dir(project_id) / "lock"
    if not lock.exists():
        return False
    try:
        pid = int(lock.read_text(encoding="utf-8").strip() or 0)
    except (ValueError, OSError):
        return False
    if pid <= 0:
        return False
    try:
        os.kill(pid, 0)
        return True
    except ProcessLookupError:
        return False
    except PermissionError:
        return True


def open_ledger() -> Ledger:
    return Ledger(home() / "ledger.db")


def open_store(project_id: str) -> Store:
    return Store(state_dir(project_id) / "state.db")


class _LiveTracker:
    """Thread-safe ringbuffer of active agent calls and recent redacted reasoning/tool steps (outside git)."""

    def __init__(self, path: Path):
        self.path = path
        self._lock = threading.Lock()
        self._active: dict[str, dict] = {}
        self._feed: list[dict] = []
        self._last_flush = 0.0
        # Load existing recent feed if present so history survives across runs.
        try:
            if path.is_file():
                old = json.loads(path.read_text(encoding="utf-8"))
                if isinstance(old, dict) and isinstance(old.get("feed"), list):
                    self._feed = [x for x in old["feed"][-25:] if isinstance(x, dict)]
        except Exception:
            pass

    def _flush_locked(self, force: bool = False) -> None:
        t = time.monotonic()
        if not force and (t - self._last_flush) < 0.8:
            return
        self._last_flush = t
        payload = {"active": list(self._active.values()), "feed": self._feed[-25:]}
        try:
            self.path.parent.mkdir(parents=True, exist_ok=True)
            tmp = self.path.with_suffix(".json.tmp")
            tmp.write_text(json.dumps(payload, ensure_ascii=False), encoding="utf-8")
            os.replace(tmp, self.path)
        except OSError:
            pass

    def begin(self, key: str, agent: str, role: str, task_ref: str) -> None:
        with self._lock:
            self._active[key] = {
                "agent": agent,
                "role": role,
                "task": task_ref,
                "started": time.time(),
                "activity": "Startar…",
            }
            self._feed.append({
                "at": time.strftime("%H:%M"),
                "agent": agent,
                "role": role,
                "task": task_ref,
                "kind": "start",
                "text": f"Påbörjar {role}" + (f" för {task_ref}" if task_ref else ""),
            })
            self._feed = self._feed[-25:]
            self._flush_locked(force=True)

    def event(self, key: str, agent: str, role: str, task_ref: str, ev: dict) -> None:
        text = redact(str(ev.get("text") or "")).strip()[:220]
        if not text:
            return
        kind = str(ev.get("kind") or "thought")[:24]
        with self._lock:
            if key in self._active:
                self._active[key]["activity"] = text
            # Avoid duplicate consecutive identical feed lines
            if not self._feed or self._feed[-1].get("text") != text or self._feed[-1].get("agent") != agent:
                self._feed.append({
                    "at": time.strftime("%H:%M"),
                    "agent": agent,
                    "role": role,
                    "task": task_ref,
                    "kind": kind,
                    "text": text,
                })
                self._feed = self._feed[-25:]
            self._flush_locked(force=False)

    def end(self, key: str, agent: str, role: str, task_ref: str, summary: str = "") -> None:
        with self._lock:
            self._active.pop(key, None)
            if summary:
                self._feed.append({
                    "at": time.strftime("%H:%M"),
                    "agent": agent,
                    "role": role,
                    "task": task_ref,
                    "kind": "done",
                    "text": redact(summary)[:220],
                })
                self._feed = self._feed[-25:]
            self._flush_locked(force=True)


class Conductor:
    def __init__(self, project: Path, user_cfg: dict | None = None, backend: str | None = None):
        self.root = gitx.toplevel(project)
        self.pcfg = load_project(self.root)
        if not self.pcfg or not self.pcfg.get("id"):
            raise Fail(f"{self.root} has no AI Studio project layer (run: aistudio init {self.root})")
        self.ucfg = user_cfg or load_user()
        self.id = self.pcfg["id"]
        self.sdir = state_dir(self.id)
        self.sdir.mkdir(parents=True, exist_ok=True)
        self.store = open_store(self.id)
        self.ledger = open_ledger()
        self.store.observer = self.observe
        self.integ = self.pcfg["integration_branch"]
        self.main = self.pcfg["release_branch"]
        self.limits = self.ucfg["limits"]
        if backend is None:
            backend, detail = sandbox.detect(self.ucfg["sandbox"].get("backend") or "auto")
        self.backend = backend
        self.agents = {n: adapters.make(n, self.ucfg["agents"]) for n in adapters.ADAPTERS}
        self.deadline = None
        self.forever = False
        self.negotiate_roles_flag = False
        self.skip = set()
        self._state_lock = threading.RLock()
        self._git_lock = threading.RLock()
        self._integrate_lock = threading.RLock()
        self._verify_tree_cache = {}
        self._sandbox_preflight_cache = {}
        self._live = _LiveTracker(self.sdir / "live.json")

    # ------------------------------------------------------------------ small helpers
    OBSERVED = {"assumption": "text", "incident": "detail", "arbitration": "note", "plan_review_overruled": None,
                "lead_handover": None, "quota_pause": None, "replanned": None, "task_blocked": None}

    def observe(self, kind: str, goal, task, data: dict) -> None:
        """Copy notable events into the user-level observation log. Observations never become instructions."""
        if kind in ("task_done", "task_blocked") and task:
            t = self.store.task(task)
            b = self.store.budget("task", task) or {}
            if t:
                self.ledger.record_outcome(self.id, t, int(b.get("used_calls") or 0))
            if kind == "task_done":
                return
        if kind == "review" and not data.get("blockers"):
            return
        if kind == "product_verified" and not data.get("findings"):
            return
        if kind not in self.OBSERVED and kind not in ("review", "product_verified"):
            return
        field = self.OBSERVED.get(kind)
        text = str(data.get(field) if field else json.dumps(data, default=str, ensure_ascii=False))
        agent = data.get("by") or data.get("reviewer") or data.get("arbiter") or data.get("verifier") or data.get("agent")
        self.ledger.observe(self.id, goal, task, agent, kind, redact(text))

    def say(self, msg: str) -> None:
        with self._state_lock:
            out(f"[{time.strftime('%H:%M:%S')}] {msg}")

    def stop_requested(self) -> bool:
        return (self.sdir / "STOP").exists()

    def check_stop(self) -> None:
        if self.stop_requested():
            raise Stop("stop requested")
        if self.deadline and time.monotonic() > self.deadline:
            raise Stop("time limit reached")

    def inbox(self, msg: str) -> None:
        with self._state_lock:
            with (self.sdir / "INBOX.md").open("a", encoding="utf-8") as f:
                f.write(f"- [{stamp()}] {msg}\n")
        self.say(msg)

    def notify(self, message: str) -> None:
        tmpl = (self.ucfg.get("notify") or "").strip()
        if not tmpl:
            return
        from .common import send_notification
        send_notification(tmpl, message, allow_command=True)

    def today(self) -> str:
        return _dt.date.today().isoformat()

    def chain(self, task: str | None, goal: str | None, extra: tuple | None = None) -> list:
        c = []
        if extra:
            c.append(extra)
        if task:
            c.append(("task", task))
        if goal:
            c.append(("goal", goal))
        c.append(("project_day", f"{self.id}:{self.today()}"))
        return c

    def _skills_at(self, ref: str | None, goal=None, task=None) -> dict:
        skills, warnings = memory.load_skills(self.root, ref)
        if warnings:
            self.store.event("skills_warning", goal, task, warnings=warnings)
        return skills

    def _skills_prompt(self, ref: str | None, role: str, paths=(), requested_ids=(), goal=None, task=None) -> str:
        skills = self._skills_at(ref, goal, task)
        selected, warnings = memory.select_skills(skills, role, paths=paths, requested_ids=requested_ids)
        if warnings:
            self.store.event("skills_warning", goal, task, role=role, warnings=warnings)
        return memory.format_skills_section(selected)

    def ensure_budgets(self, goal: str | None = None, task: str | None = None) -> None:
        b = self.ucfg["budgets"]
        self.store.budget_set("project_day", f"{self.id}:{self.today()}", None, b["project_day"]["calls"],
                              b["project_day"]["seconds"])
        if goal:
            self.store.budget_set("goal", goal, None, b["goal"]["calls"], b["goal"]["seconds"])
        if task:
            self.store.budget_set("task", task, goal, b["task"]["calls"], b["task"]["seconds"])

    def engine_check(self) -> None:
        ok, detail = sandbox.engine_manifest_ok()
        if not ok:
            self.store.incident("engine-modified", detail)
            self.notify(f"AI Studio stopped: {detail}")
            raise Stop(f"the engine was modified ({detail})")

    # ------------------------------------------------------------------ routing
    def unattended_ok(self, agent: str) -> bool:
        if not (self.ucfg.get("mandate") or {}).get(agent):
            return False  # decisions D1 to D3: the product owner has not accepted unattended use
        if agent in (self.ucfg.get("security_exceptions") or {}):
            return True
        cap = self.ledger.capability(agent)
        if not (cap and cap.get("unattended")):
            return False
        # A CLI that updated itself is probed again before it works unattended.
        checked = getattr(self, "_version_checked", {})
        self._version_checked = checked
        if now() - checked.get(agent, 0) > 600:
            checked[agent] = now()
            ad = adapters.make(agent, self.ucfg["agents"])
            current = ad.version() if ad.installed() else None
            if not current:
                return False  # fail-closed when the CLI version cannot be read
            if not cap.get("version") or current != cap["version"]:
                from .smoke import smoke_agent
                self.say(f"{agent} changed from {cap.get('version') or 'unknown'} to {current}; running the isolation probes again")
                res = smoke_agent(agent, self.ucfg, self.ledger)
                self.store.event("reverified", agent=agent, version=current, unattended=res["unattended"])
                return bool(res["unattended"])
        return True

    def window_block(self, agent: str) -> float | None:
        w = (self.ucfg["budgets"].get("agent_window") or {}).get(agent) or {}
        t = now()
        if w.get("calls_5h") and self.ledger.calls_since(agent, t - 5 * 3600) >= w["calls_5h"]:
            return t + 1800
        if w.get("calls_7d") and self.ledger.calls_since(agent, t - 7 * 86400) >= w["calls_7d"]:
            return t + 6 * 3600
        return None

    def role_order(self, role: str) -> list:
        eff, _src = roles.effective_roles(self.ucfg, self.store)
        return list(eff.get(role) or [])

    def pick(self, role: str, exclude=(), prefer: str | None = None) -> tuple:
        """(agent, wait_until, reason). agent None means nobody is available now; wait_until says when one may be."""
        order = self.role_order(role)
        if prefer in order:
            order.remove(prefer)
            order.insert(0, prefer)
        earliest, reasons = None, []
        for a in order:
            ad = self.agents.get(a)
            if a in exclude:
                continue
            if not ad or not (self.ucfg["agents"].get(a) or {}).get("enabled", True):
                reasons.append(f"{a} disabled")
                continue
            if not ad.installed():
                reasons.append(f"{a} not installed")
                continue
            if not self.unattended_ok(a):
                reasons.append(f"{a} has no accepted mandate (aistudio mandate show)"
                               if not (self.ucfg.get("mandate") or {}).get(a)
                               else f"{a} has not passed the isolation check")
                continue
            until = max(self.ledger.quota_until(a), self.window_block(a) or 0)
            if until > now():
                earliest = until if earliest is None else min(earliest, until)
                reasons.append(f"{a} paused until {stamp(until)}")
                continue
            return a, None, ""
        return None, earliest, "; ".join(reasons) or f"no agent configured for {role}"

    def idle_wait(self, what: str) -> bool:
        """In --forever mode: sleep one idle interval, then look again. False once the time limit is reached."""
        interval = float(self.ucfg.get("idle_poll_seconds", 120))
        if self.deadline and time.monotonic() + interval > self.deadline:
            return False
        if getattr(self, "_idle_what", None) != what:
            self.say(f"idle, waiting for {what}; checking every {interval:g} s")
            self._idle_what = what
        end = time.monotonic() + interval
        while time.monotonic() < end:
            self.check_stop()
            time.sleep(min(5.0, max(0.2, end - time.monotonic())))
        return True

    def wait_for(self, until: float, what: str) -> bool:
        limit = float(self.ucfg.get("max_wait_seconds", 900))
        delay = until - now()
        if delay > limit and not self.forever:
            return False
        self.say(f"waiting until {stamp(until)} for {what}")
        end = until
        while now() < end:
            self.check_stop()
            time.sleep(min(float(self.ucfg.get("poll_seconds", 60)), max(0.2, end - now())))
        return True

    # ------------------------------------------------------------------ agent calls
    def call(self, role: str, agent: str, prompt: str, cwd: Path, write: bool, goal: str | None,
             task: str | None, key: str, schema: dict | None = None, allow: list | None = None,
             extra_budget: tuple | None = None):
        """One agent run with budget, quota, logging, the post-run guard and the engine check."""
        self.check_stop()
        self.engine_check()
        self.ensure_budgets(goal, task)
        bchain = self.chain(task, goal, extra_budget)
        exhausted = self.store.exhausted(bchain)
        if exhausted:
            return None, f"budget: {exhausted}"
        state = self.store.op_state(key)
        if state == "done":
            return self.store.op_result(key), "cached"
        self.store.op_begin(key, role, goal, task, agent)
        self.store.charge(bchain, calls=1)  # charged up front: a crash never refunds a call
        git_entry = Path(cwd) / ".git"
        expected_git_file = git_entry.read_bytes() if git_entry.is_file() and not git_entry.is_symlink() else None
        timeout = float(self.ucfg["timeouts"]["agent"])
        model_ov, effort_ov = roles.role_model_for(role, agent, self.ucfg, self.store)
        if model_ov or effort_ov:
            ad = adapters.make(agent, self.ucfg["agents"], model=model_ov, effort=effort_ov)
            label = f"{agent}[{model_ov or 'default'}" + (f":{effort_ov}]" if effort_ov else "]")
        else:
            ad = self.agents[agent]
            label = agent
        self.say(f"{task or goal or role} {role} by {label}")
        task_ref = task or goal or ""
        self._live.begin(key, agent, role, task_ref)
        res = None
        try:
            def _on_ev(ev: dict):
                self._live.event(key, agent, role, task_ref, ev)
            try:
                res = ad.invoke(role, write, prompt, cwd, timeout, schema, on_event=_on_ev)
            except TypeError:
                res = ad.invoke(role, write, prompt, cwd, timeout, schema)
        finally:
            if res is not None:
                done_txt = f"Klar ({res.secs:.0f} s)" if res.ok else f"Avbruten ({res.kind or 'fel'})"
            else:
                done_txt = "Avbruten"
            self._live.end(key, agent, role, task_ref, done_txt)
        if model_ov:
            res.usage.setdefault("requested_model", model_ov)
        if effort_ov:
            res.usage.setdefault("requested_effort", effort_ov)
        tokens = int(res.usage.get("input_tokens") or 0) + int(res.usage.get("output_tokens") or 0)
        self.store.charge(bchain, seconds=res.secs, tokens=tokens)
        self.ledger.record_usage(self.id, agent, role, res.secs, res.usage, res.ok)
        log = self.sdir / "runs" / f"{time.strftime('%Y%m%d-%H%M%S')}-{(task or goal or 'x')}-{role}-{agent}.log"
        log.parent.mkdir(parents=True, exist_ok=True)
        log.write_text(redact(f"ok={res.ok} kind={res.kind} secs={res.secs:.1f}\n{res.detail}\n\n{res.text}"),
                       encoding="utf-8")
        self.store.event("agent_call", goal, task, role=role, agent=agent, ok=res.ok, kind=res.kind,
                         secs=round(res.secs, 1), usage=res.usage, model=res.model, session=res.session, log=str(log))
        violations = []
        if git_entry.exists() or expected_git_file is not None:
            violations = policy.guard_worktree(Path(cwd), self.trusted_cfg(goal), allow or [],
                                               expected_git_file=expected_git_file)
            for kind, path in violations:
                self.store.incident(kind, f"{agent} changed {path} during {role}; the change was undone", goal, task)
        self.engine_check()
        if not res.ok and write and (Path(cwd) / ".git").exists():
            # A failed run may leave half an edit behind. The next agent starts from the last accepted commit.
            gitx.git_ok(["reset", "-q", "--hard", "HEAD"], cwd)
            gitx.git_ok(["clean", "-q", "-fd", "-e", ".aistudio-run"], cwd)
        result = {"ok": res.ok, "text": res.text, "structured": res.structured, "kind": res.kind,
                  "detail": res.detail, "violations": violations, "agent": agent}
        if not res.ok:
            if res.kind == "quota":
                until = res.reset or now() + 3600
                self.ledger.cooldown(agent, until, f"usage limit during {role}")
                self.store.event("quota_pause", goal, task, agent=agent, until=until)
            elif res.kind in ("auth", "network", "timeout", "error"):
                pause = {"auth": 6 * 3600, "network": 600, "timeout": 300, "error": 300}[res.kind]
                self.ledger.cooldown(agent, now() + pause, f"{res.kind} during {role}")
                if res.kind == "auth":
                    self.ask("login", {"description": f"{agent} is not signed in, so AI Studio cannot use it.",
                                       "consequence": "Work continues with the other agents.",
                                       "continues": "All tasks that other agents can do."},
                             recommendation=f"Sign in again: see MANUAL.md, step for {agent}.",
                             within_mandate=False, reversible=True, goal=goal, task=task, once_key=f"login:{agent}")
        self.store.op_end(key, "done" if res.ok else "failed", result)
        return result, ""

    def run_role(self, role: str, prompt_fn, cwd: Path, write: bool, goal: str | None, task: str | None,
                 key_base: str, exclude=(), prefer=None, schema=None, allow=None, tries: int = 4,
                 extra_budget: tuple | None = None):
        """Pick an agent for a role and call it, moving to the next agent on quota, auth or format problems."""
        tried, last = set(), ""
        for n in range(tries):
            agent, until, why = self.pick(role, exclude=set(exclude) | tried, prefer=prefer)
            if not agent:
                if until and self.wait_for(until, f"an agent for {role}"):
                    tried.clear()
                    continue
                if tried:
                    return None, f"every available agent failed ({last})", None
                return None, why or "nobody available", None
            result, note = self.call(role, agent, prompt_fn(agent), cwd, write, goal, task, f"{key_base}:{agent}:{n}",
                                     schema=schema, allow=allow, extra_budget=extra_budget)
            if result is None:
                return None, note, agent
            if result["ok"]:
                return result, "", agent
            last = f"{agent} {result.get('kind')}: {(result.get('detail') or '')[:160]}"
            tried.add(agent)
            prefer = None
        return None, f"every available agent failed ({last})", None

    # ------------------------------------------------------------------ questions to the product owner
    def ask(self, kind: str, body: dict, recommendation: str, within_mandate: bool, reversible: bool,
            goal=None, task=None, once_key: str | None = None, deadline_override: float | None = None) -> str:
        if once_key:
            for q in self.store.questions("open"):
                if (q.get("body") or {}).get("once_key") == once_key:
                    return q["id"]
            body = dict(body, once_key=once_key)
        hours = float(self.ucfg.get("auto_default_hours", 24))
        if deadline_override is not None:
            deadline = deadline_override
        else:
            deadline = now() + hours * 3600 if (within_mandate and reversible and kind not in ("ideation", "audit")) else None
        qid = self.store.question_add(kind, body, recommendation, within_mandate, reversible, deadline, goal, task)
        lines = [f"{qid} ({kind}) {body.get('description', '')}", f"  Recommendation: {recommendation}",
                 f"  Consequence: {body.get('consequence', '')}", f"  Continues meanwhile: {body.get('continues', '')}"]
        if deadline and kind in ("ideation", "audit"):
            lines.append(f"  Without an answer this proposal expires and is passively dismissed at {stamp(deadline)}.")
        elif deadline:
            lines.append(f"  Without an answer the recommendation applies at {stamp(deadline)}.")
        lines.append(f"  Answer with: aistudio answer {qid} --accept   or   aistudio answer {qid} \"your answer\"")
        self.inbox("\n".join(lines))
        self.notify(f"AI Studio needs a decision: {qid} {body.get('description', '')}")
        return qid

    def apply_defaults(self) -> None:
        """Silence applies a recommendation only for reversible decisions inside the existing mandate.
        Expired ideation and audit proposals are ALWAYS passively dismissed and never start work.
        """
        for q in self.store.questions("open"):
            if q["kind"] in ("ideation", "audit"):
                if q["deadline"] and now() > q["deadline"]:
                    self.store.question_answer(q["id"], "dismissed (expired)", status="dismissed")
                    self.store.event(f"{q['kind']}_dismissed", q["goal"], q["task"], question=q["id"], reason="expired")
                continue
            if q["within_mandate"] and q["reversible"] and q["deadline"] and now() > q["deadline"]:
                self.store.question_answer(q["id"], q["recommendation"], status="defaulted")
                self.store.event("assumption", q["goal"], q["task"], question=q["id"], applied=q["recommendation"])

    # ------------------------------------------------------------------ trust and contracts
    def trusted_cfg(self, goal: str | None) -> dict:
        g = self.store.goal(goal) if goal else None
        ref = (g or {}).get("trusted_ref") or self.trusted_baseline()
        try:
            return sandbox.trusted_config(self.root, ref)
        except Fail:
            return self.pcfg

    def trusted_baseline(self) -> str:
        r = self.store.con.execute("SELECT value FROM meta WHERE key='trusted_baseline'").fetchone()
        if not r:
            raise Fail("no trusted baseline yet (run: aistudio init)")
        return r["value"]

    def set_baseline(self, commit: str, why: str) -> None:
        self.store.con.execute("INSERT OR REPLACE INTO meta VALUES('trusted_baseline', ?)", (commit,))
        self.store.event("trust_baseline", commit=commit, reason=why)

    def contract(self, task: dict, ref: str) -> dict:
        raw = gitx.show(self.root, ref, f".ai/contracts/{task['id']}.json")
        if raw is None:
            raise Fail(f"contract {task['id']} is missing at {ref[:10]}")
        text = raw.decode("utf-8")
        if policy.contract_sha(text) != task["contract_sha"]:
            self.store.incident("contract-mismatch", f"{task['id']} at {ref[:10]} differs from the locked contract",
                                task["goal"], task["id"])
            raise Fail(f"the contract for {task['id']} changed after it was locked")
        return json.loads(text)

    # ------------------------------------------------------------------ verification and integration
    def verify_commit(self, commit: str, goal: dict, allow: list, flows: bool = False,
                      retry_failed: bool = False, ui_artifacts_dir: Path | None = None) -> dict:
        allow_key = ",".join(sorted(allow))
        key = f"verify:{commit}:{goal['trusted_ref']}:{int(flows)}:{allow_key}"
        try:
            tree_sha = gitx.tree_sha(self.root, commit)
        except Fail:
            tree_sha = commit
        tree_key = f"verify-tree:{tree_sha}:{goal['trusted_ref']}:{int(flows)}:{allow_key}"
        if ui_artifacts_dir is None:
            if self.store.op_state(key) == "done":
                cached = self.store.op_result(key)
                if not (retry_failed and not cached.get("ok")):
                    return cached
            with self._state_lock:
                cached_tree = self._verify_tree_cache.get(tree_key)
            if cached_tree is None:
                with self.store._lock:
                    row = self.store.con.execute("SELECT value FROM meta WHERE key=?", (tree_key,)).fetchone()
                if row:
                    try:
                        cached_tree = json.loads(row["value"])
                    except (TypeError, ValueError):
                        cached_tree = None
            if cached_tree and cached_tree.get("ok"):
                reused = dict(cached_tree, candidate=commit, cached_tree=True)
                self.store.event("verified_cached", goal["id"], commit=commit, tree=tree_sha[:10],
                                 trusted_ref=goal["trusted_ref"])
                return reused
        self.store.op_begin(key, "verify", goal["id"])
        workdir = sandbox.new_workdir(self.id)
        try:
            res = sandbox.verify(self.root, commit, goal["trusted_ref"], allow, self.backend, workdir, flows=flows,
                                 image=self.ucfg["sandbox"].get("image"), ui_artifacts_dir=ui_artifacts_dir)
        finally:
            shutil.rmtree(workdir, ignore_errors=True)
        self.store.event("verified", goal["id"], commit=commit, ok=res["ok"], trusted_ref=goal["trusted_ref"],
                         backend=res["backend"], overlay=res.get("overlay"), error=res.get("error"))
        self.store.op_end(key, "done", res)
        if res.get("ok") and ui_artifacts_dir is None:
            with self._state_lock:
                self._verify_tree_cache[tree_key] = dict(res)
            with self.store._lock:
                self.store.con.execute("INSERT OR REPLACE INTO meta VALUES(?, ?)",
                                       (tree_key, json.dumps(res, default=str)))
        return res

    def baseline_gate(self) -> bool:
        """The integration branch must verify under the trusted configuration before any goal is planned.

        A broken starting point would make every builder fail on someone else's error and burn calls.
        """
        tip = gitx.rev(self.root, self.pcfg["integration_branch"])
        base = self.trusted_baseline()
        fake_goal = {"id": None, "trusted_ref": base}
        v = self.verify_commit(tip, fake_goal, [], retry_failed=True)
        if v["ok"]:
            for q in self.store.questions("open"):
                if q["kind"] == "baseline":
                    self.store.question_answer(q["id"], "resolved: the starting point verifies", status="resolved")
            return True
        prepare_failed = v.get("error_kind") == "prepare"
        offline = prepare_failed and not self.trusted_cfg(None).get("prepare_network")
        if offline:
            rec = ("Allow network for the dependency step (decision D7): rerun aistudio init --prepare-network "
                   "or set prepare_network true in .ai/project.json, commit, then run aistudio trust")
        else:
            rec = ("Fix the verification commands in .ai/project.json or the failing tests on "
                   f"{self.pcfg['integration_branch']}, commit, then run aistudio trust")
        self.ask("baseline", {"description": "The starting point does not pass verification, so no goal is planned",
                              "consequence": "Builders would fail on errors that are not theirs and spend the budget",
                              "continues": "Nothing; the team waits",
                              "evidence": self.failure_tail(v)[-3000:]},
                 rec, within_mandate=False, reversible=True, once_key=f"baseline:{tip}:{base}")
        self.say("the starting point does not verify; a question is waiting in INBOX.md")
        return False

    @staticmethod
    def failure_tail(v: dict) -> str:
        if v.get("error"):
            return v["error"]
        lines = [f"$ {c['command']} (exit {c['code']}{', timed out' if c['timed_out'] else ''})\n{c['tail']}"
                 for c in v.get("commands", []) if c["code"] != 0]
        if v.get("overlay"):
            lines.append("Verification replaced protected files with their trusted versions:\n" + "\n".join(v["overlay"]))
        return "\n\n".join(lines)

    def advance(self, branch: str, commit: str, expected: str | None, goal: dict, verified: dict) -> str:
        if not verified.get("ok") or verified.get("candidate") != commit:
            raise Fail("refusing to move a branch to an unverified commit")
        reason = gitx.advance_branch(self.root, branch, commit, expected)
        if not reason:
            self.store.event("ref_update", goal["id"], branch=branch, commit=commit, verified=True)
        return reason

    def integrate(self, t: dict, g: dict, allow: list) -> tuple:
        branch = t["branch"]
        with self._integrate_lock:
            for _ in range(3):
                self.check_stop()
                tip = gitx.rev(self.root, self.integ)
                if gitx.is_ancestor(self.root, gitx.rev(self.root, branch), tip):
                    return "ok", None
                tmp = self.sdir / "tmp" / f"merge-{t['id']}"
                with self._git_lock:
                    merged, conflict = gitx.merge_in_temp(self.root, tip, branch, f"{t['id']}: {t['title']}", tmp)
                if merged is None:
                    return "conflict", conflict
                v = self.verify_commit(merged, g, allow)
                if not v["ok"]:
                    return "fail", v
                with self._git_lock:
                    reason = self.advance(self.integ, merged, tip, g, v)
                if not reason:
                    return "ok", None
                if "moved" not in reason:
                    return "blocked", reason
            return "blocked", f"{self.integ} kept moving"

    # ------------------------------------------------------------------ planning
    def read_text_at(self, ref: str, path: str) -> str:
        raw = gitx.show(self.root, ref, path)
        return raw.decode("utf-8", "replace") if raw else ""

    def requirements_at(self, ref: str) -> str:
        files = [p for p in gitx.ls_tree(self.root, ref) if p.startswith(".ai/requirements/")]
        return "\n\n".join(f"# {p}\n{self.read_text_at(ref, p)}" for p in files)

    @staticmethod
    def _parse_node_major_requirement(spec: str) -> int | None:
        m = re.search(r"(\d{2})(?:\.\d+)?", str(spec or ""))
        return int(m.group(1)) if m else None

    @staticmethod
    def _defect_tokens(text: str) -> set[str]:
        words = re.findall(r"[a-zåäö0-9]{3,}", (text or "").lower())
        stop = {"fix", "the", "and", "for", "med", "och", "att", "det", "som", "inte", "har", "still", "defect"}
        return {w for w in words if w not in stop and not w.isdigit()}

    @classmethod
    def _defect_matches_existing(cls, problem: str, existing_titles: list[str]) -> int:
        toks = cls._defect_tokens(problem)
        norm_p = re.sub(r"\s+", " ", (problem or "").strip().lower())[:55]
        hits = 0
        for title in existing_titles:
            t_clean = re.sub(r"^fix:\s*", "", (title or "").strip(), flags=re.I)
            norm_t = re.sub(r"\s+", " ", t_clean.lower())[:55]
            if norm_p and norm_t and (norm_p == norm_t or norm_p[:40] == norm_t[:40]):
                hits += 1
                continue
            t_toks = cls._defect_tokens(t_clean)
            if toks and t_toks:
                jaccard = len(toks & t_toks) / max(1, len(toks | t_toks))
                if jaccard >= 0.5:
                    hits += 1
        return hits

    def check_sandbox_preflight(self, g: dict, tip: str) -> str:
        """Fail fast before planning if the configured container sandbox lacks required image or Node runtime."""
        if self.backend not in ("podman", "docker"):
            return ""
        cfg = self.trusted_cfg(g["id"])
        img = cfg.get("check_image") or self.ucfg["sandbox"].get("image") or sandbox.CONTAINER_IMAGE
        cache_key = (self.backend, img)
        cached = self._sandbox_preflight_cache.get(cache_key)
        if cached is None:
            insp = run([self.backend, "image", "inspect", img], timeout=20)
            if insp.code != 0:
                cached = {"exists": False, "node_major": None}
            else:
                nr = run([self.backend, "run", "--rm", "--network", "none", img, "node", "-v"], timeout=20)
                nm = re.search(r"v(\d+)\.", nr.stdout or "") if nr.code == 0 else None
                cached = {"exists": True, "node_major": int(nm.group(1)) if nm else None}
            self._sandbox_preflight_cache[cache_key] = cached
        if not cached["exists"]:
            msg = f"Sandbox image {img!r} is missing for {self.backend}."
            self.ask("env", {"description": msg,
                             "consequence": f"Goal {g['id']} cannot be verified until the image is built.",
                             "continues": "Other goals using available images."},
                     recommendation=f"Build {img} (or run `aistudio setup`) and retry.",
                     within_mandate=False, reversible=True, goal=g["id"], once_key=f"env:img:{img}")
            return msg
        raw_pkg = gitx.show(self.root, tip, "package.json")
        if raw_pkg:
            try:
                pkg = json.loads(raw_pkg.decode("utf-8", errors="replace"))
            except ValueError:
                pkg = {}
            eng = (pkg.get("engines") or {}).get("node") if isinstance(pkg, dict) else None
            req_major = self._parse_node_major_requirement(eng) if eng else None
            have_major = cached.get("node_major")
            if req_major and have_major is not None and have_major < req_major:
                msg = (f"Project package.json requires Node {eng} (major {req_major}), "
                       f"but sandbox image {img} has Node {have_major}.")
                self.ask("env", {"description": msg,
                                 "consequence": f"Goal {g['id']} pauses before planning so budget is not wasted on an incompatible sandbox.",
                                 "continues": "Other goals."},
                         recommendation=f"Rebuild {img} with Node {req_major}+ (or set check_image in .ai/project.json).",
                         within_mandate=False, reversible=True, goal=g["id"],
                         once_key=f"env:node:{img}:{req_major}")
                return msg
        return ""

    def plan_goal(self, g: dict) -> str:
        """Plan, review and lock a goal. Returns '' or a reason the goal could not be planned."""
        tip = gitx.rev(self.root, self.integ)
        preflight_err = self.check_sandbox_preflight(g, tip)
        if preflight_err:
            return preflight_err
        base_ref = self.trusted_baseline()
        vision = self.read_text_at(tip, ".ai/VISION.md")
        reqs = self.requirements_at(tip)
        existing = "\n".join(f"{t['id']} {t['title']} ({t['status']})" for t in self.store.tasks())
        max_tasks = int(self.limits["max_plan_tasks"])
        trusted_skills = self._skills_at(base_ref, g["id"])
        catalog = memory.skill_catalog(trusted_skills)
        tree_files = gitx.ls_tree(self.root, tip)
        plan_skills = self._skills_prompt(base_ref, "plan", paths=tree_files, goal=g["id"])
        work = self.sdir / "tmp" / f"plan-{g['id']}"
        if work.exists():
            gitx.remove_worktree(self.root, work)
        gitx.add_detached(self.root, work, tip)
        try:
            if self.negotiate_roles_flag or roles.get_mode(self.ucfg, self.store) == "negotiate":
                def _neg_budget(_ag: str) -> bool:
                    chain = self.chain(None, g["id"])
                    if self.store.exhausted(chain):
                        return False
                    self.store.charge(chain, calls=1)
                    return True

                neg = roles.negotiate_roles(
                    self.root, goal_id=g["id"], goal_title=g["title"],
                    ucfg=self.ucfg, store=self.store, ledger=self.ledger,
                    worktree=work, budget_fn=_neg_budget,
                    say_fn=lambda msg: self.say(f"{g['id']} {msg}"),
                )
                if neg.get("status") == "ok":
                    prim = ", ".join(f"{r}={neg['primary'][r]}" for r in roles.TEAM_ROLES)
                    self.say(f"{g['id']} team agreed on roles ({neg['method']}, {neg['rounds']}r): {prim}")
                    for r in ("plan", "build", "review", "product"):
                        self.say(f"  {r}->{neg['primary'][r]}: {neg['motivations'].get(r, '')[:140]}")
                elif neg.get("status") in ("skipped", "failed"):
                    self.say(f"{g['id']} role negotiation {neg['status']}: {neg.get('reason', '')}; using current order")
            answered_qs = [
                q for q in self.store.questions("answered")
                if q.get("goal") == g["id"] and not q.get("task") and (q.get("answer") or "").strip()
            ]
            answers_text = "\n".join(
                f"- {q['id']}: {(q.get('body') or {}).get('description') or q.get('kind')}\n"
                f"  Answer: {q['answer']}"
                for q in answered_qs[-6:]
            )
            ans_tag = f":a{len(answered_qs)}" if answered_qs else ""
            issues, plan, lead = "", None, g.get("lead")
            for rnd in range(2):
                res, why, agent = self.run_role(
                    "plan", lambda a: prompts.plan(g, vision, reqs, existing, max_tasks, issues,
                                                   skill_catalog=catalog, skills_text=plan_skills,
                                                   answers=answers_text),
                    work, False, g["id"], None, f"plan:{g['id']}:{rnd}{ans_tag}", prefer=lead, schema=prompts.PLAN_SCHEMA)
                if not res:
                    return f"no plan: {why}"
                if lead and agent != lead:
                    self.store.event("lead_handover", g["id"], from_agent=lead, to_agent=agent)
                lead = agent
                self.store.goal_update(g["id"], lead=agent)
                plan = res["structured"]
                if len(plan["tasks"]) > max_tasks:
                    plan["tasks"] = plan["tasks"][:max_tasks]
                if plan.get("questions"):
                    self.ask("domain", {"description": "; ".join(plan["questions"])[:800],
                                        "consequence": f"Goal {g['id']} waits for the answer.",
                                        "continues": "Other goals and tasks."},
                             recommendation="Answer the question, or point to the authoritative source.",
                             within_mandate=False, reversible=False, goal=g["id"])
                    return "waiting for an answer to the planner's questions"
                rv, why, _ = self.run_role("plan_review", lambda a: prompts.plan_review(g, plan, reqs), work, False,
                                           g["id"], None, f"plan_review:{g['id']}:{rnd}{ans_tag}", exclude={agent},
                                           schema=prompts.PLAN_REVIEW_SCHEMA)
                if not rv:
                    return f"no independent plan review: {why}"
                if rv["structured"]["verdict"] == "APPROVE" or rnd == 1:
                    if rv["structured"]["verdict"] != "APPROVE":
                        self.store.event("plan_review_overruled", g["id"], issues=rv["structured"]["issues"])
                    break
                issues = "\n".join(f"- {i}" for i in rv["structured"]["issues"])
        finally:
            gitx.remove_worktree(self.root, work)
        err = self.lock_plan(g, plan)
        if not err and (g.get("data") or {}).get("review_plan") and not (g.get("data") or {}).get("plan_approved"):
            summary = "; ".join(f"{t['title']} [{t['tier']}]" for t in (plan.get("tasks") or []))[:600]
            self.store.goal_update(g["id"], status="plan_draft")
            self.ask(
                "plan_approval",
                {
                    "title": f"Granska plan för {g['id']}",
                    "description": f"{len(plan.get('tasks') or [])} uppgifter klara för start: {summary}",
                    "consequence": "Teamet börjar inte bygga uppgifterna förrän du godkänner planen.",
                    "continues": "Övriga mål i kön.",
                },
                recommendation="Godkänn planen och börja bygga.",
                within_mandate=False,
                reversible=True,
                goal=g["id"],
                once_key=f"plan_draft:{g['id']}",
            )
            self.store.event("plan_draft_waiting", g["id"], tasks=len(plan.get("tasks") or []))
        return err

    def lock_plan(self, g: dict, plan: dict, replan_reason: str = "", replaced_task: str | None = None) -> str:
        for _ in range(3):
            tip = gitx.rev(self.root, self.integ)
            work = self.sdir / "tmp" / f"lock-{g['id']}"
            if work.exists():
                gitx.remove_worktree(self.root, work)
            gitx.add_detached(self.root, work, tip)
            try:
                gdoc = read_json(work / ".ai" / "goals" / f"{g['id']}.json", None) or {
                    "id": g["id"], "order": g["title"], "criteria": [], "created": stamp()}
                gdoc["criteria"] = gdoc.get("criteria", []) + [
                    dict(c, id=f"{g['id']}.{c['id']}") for c in plan.get("criteria", [])
                    if f"{g['id']}.{c['id']}" not in {x["id"] for x in gdoc.get("criteria", [])}]
                if replan_reason:
                    gdoc.setdefault("replans", []).append({"at": stamp(), "reason": replan_reason})
                write_json(work / ".ai" / "goals" / f"{g['id']}.json", gdoc)
                created, index_to_id, denied_allows, skill_warnings = [], {}, [], []
                trusted_skills = self._skills_at(g.get("trusted_ref") or self.trusted_baseline(), g["id"])
                start = int(self.store.next_id("tasks", "T")[1])
                for i, spec in enumerate(plan["tasks"]):
                    tid = f"T-{start + i:03d}"
                    index_to_id[i] = tid
                    deps = [index_to_id[d] for d in (spec.get("depends") or []) if d in index_to_id]
                    requested_allow = list(spec.get("allow_protected") or [])
                    if requested_allow:
                        denied_allows.append((tid, requested_allow))
                    req_skills = [str(s).strip() for s in (spec.get("skills") or []) if str(s).strip()]
                    if len(req_skills) > memory.MAX_PLANNER_SKILLS:
                        skill_warnings.append(f"{tid}: capped planner skills at {memory.MAX_PLANNER_SKILLS}")
                        req_skills = req_skills[:memory.MAX_PLANNER_SKILLS]
                    valid_skills = []
                    for sid in req_skills:
                        if sid in trusted_skills and sid not in valid_skills:
                            valid_skills.append(sid)
                        elif sid not in trusted_skills:
                            skill_warnings.append(f"{tid}: ignored unknown skill id {sid!r}")
                    # Planners may never autonomously unlock protected paths; only the product owner can change them.
                    contract = {
                        "id": tid, "goal": g["id"], "title": spec["title"], "objective": spec["objective"],
                        "tier": spec["tier"], "criteria": [f"{g['id']}.{c}" for c in (spec.get("criteria") or [])],
                        "files": list(spec.get("files") or []), "depends": deps, "acceptance": spec["acceptance"],
                        "skills": valid_skills,
                        "allow_protected": [],
                        "limits": {"max_attempts": int(self.limits["build_attempts"]),
                                   "max_review_rounds": int(self.limits["review_rounds"])}}
                    text = json.dumps(contract, indent=2, ensure_ascii=False) + "\n"
                    (work / ".ai" / "contracts").mkdir(parents=True, exist_ok=True)
                    (work / ".ai" / "contracts" / f"{tid}.json").write_text(text, encoding="utf-8")
                    created.append((tid, contract, text))
                gitx.git(["add", "--", ".ai"], work)
                gitx.git(["commit", "-q", "-m", f"{g['id']}: lock plan" + (f" ({replan_reason[:60]})" if replan_reason else "")], work)
                new = gitx.rev(work, "HEAD")
            finally:
                gitx.remove_worktree(self.root, work)
            reason = gitx.advance_branch(self.root, self.integ, new, tip)
            if reason and "moved" in reason:
                continue
            if reason:
                return reason
            self.store.event("ref_update", g["id"], branch=self.integ, commit=new, verified=False, kind="plan-lock")
            for tid, pats in denied_allows:
                self.store.incident("allow-protected-denied",
                                    f"planner requested allow_protected={pats} for {tid}; stripped (requires product owner)",
                                    g["id"], tid)
            if skill_warnings:
                self.store.event("skills_warning", g["id"], warnings=skill_warnings)
            new_ids = []
            for tid, contract, text in created:
                got = self.store.task_add(g["id"], contract["title"], contract["tier"], policy.contract_sha(text),
                                          {"depends": contract["depends"], "allow": [], "skills": contract["skills"]})
                if got != tid:
                    raise Fail(f"task numbering drifted ({got} != {tid})")
                new_ids.append(tid)
                self.ensure_budgets(g["id"], tid)
            if replaced_task and new_ids:
                for other in self.store.tasks(g["id"]):
                    if other["id"] == replaced_task or other["id"] in new_ids:
                        continue
                    odata = dict(other.get("data") or {})
                    deps = list(odata.get("depends") or [])
                    if replaced_task in deps:
                        rewired = []
                        for d in deps:
                            rewired.extend(new_ids if d == replaced_task else [d])
                        odata["depends"] = list(dict.fromkeys(rewired))
                        self.store.task_update(other["id"], data=odata)
                        self.store.event("depends_rewired", g["id"], other["id"],
                                         replaced=replaced_task, now_depends=odata["depends"])
            self.store.goal_activate_if_not_parked(g["id"], new)
            self.store.event("plan_locked", g["id"], trusted_ref=new, tasks=new_ids)
            return ""
        return f"{self.integ} kept moving while the plan was locked"

    # ------------------------------------------------------------------ the task pipeline
    def worktree(self, t: dict) -> Path:
        wt = self.sdir / "worktrees" / t["id"]
        with self._git_lock:
            if not t.get("branch"):
                branch = f"ai/{t['id'].lower()}"
                base = gitx.rev(self.root, self.integ)
                if wt.exists():
                    gitx.remove_worktree(self.root, wt)
                gitx.add_worktree(self.root, wt, branch, base)
                self.store.task_update(t["id"], branch=branch, base=base, status="doing")
                t.update(branch=branch, base=base, status="doing")
            elif not wt.exists():
                gitx.add_worktree(self.root, wt, t["branch"], t["base"])
        return wt

    def commit_work(self, wt: Path, t: dict, label: str) -> bool:
        gitx.git(["add", "-A", "--", ".", ":(exclude).aistudio-run", f":(exclude){policy.REVIEW_DIR}"], wt)
        for path, kinds in policy.staged_secret_hits(wt):
            gitx.git(["reset", "-q", "--", path], wt)
            q = self.sdir / "quarantine" / time.strftime("%Y%m%d-%H%M%S")
            q.mkdir(parents=True, exist_ok=True)
            src = wt / path
            if src.exists():
                shutil.move(str(src), str(q / path.replace("/", "__")))
            self.store.incident("secret-in-change", f"{path} looked like it held {', '.join(kinds)}; moved to {q}",
                                t["goal"], t["id"])
        if not gitx.git(["diff", "--cached", "--name-only"], wt).strip():
            return False
        gitx.git(["commit", "-q", "-m", f"{t['id']}: {label}"], wt)
        return True

    @staticmethod
    def parse_markers(text: str) -> dict:
        res = {"blocked": [], "assumptions": [], "disputes": {}}
        for line in (text or "").splitlines():
            s = line.strip().lstrip("-* ")
            if s.upper().startswith("BLOCKED:"):
                res["blocked"].append(s[8:].strip())
            elif s.upper().startswith("ASSUMPTION:"):
                res["assumptions"].append(s[11:].strip())
            else:
                m = re.match(r"(?i)DISPUTE\s+(\d+)\s*:\s*(.+)", s)
                if m:
                    res["disputes"][int(m.group(1))] = m.group(2).strip()
        return res

    def build_step(self, t: dict, g: dict, wt: Path, contract: dict, kind: str, detail: str = "",
                   data: dict | None = None) -> tuple:
        data = data if data is not None else {}
        attempts = int(t.get("attempts") or 0)
        if kind != "fix_review" and attempts >= int(contract["limits"]["max_attempts"]):
            return "exhausted", f"no green build after {attempts} attempts"
        calls = int(data.get("build_calls") or 0)
        data["build_calls"] = calls + 1
        builders = list(t.get("builders") or [])
        cleared_reviewers = {
            a for a in self.role_order("review")
            if self.agents.get(a) and self.agents[a].installed() and self.unattended_ok(a)
        }
        untouched = cleared_reviewers - set(builders)
        # Only escalate build onto a second vendor when at least one independent reviewer still remains untouched.
        can_escalate = attempts >= 2 and bool(builders) and len(untouched) >= 2
        prefer = builders[-1] if builders and not can_escalate else None
        exclude = set(builders[-1:]) if can_escalate else set()
        if builders and len(untouched) == 1:
            exclude |= untouched
        build_skills = self._skills_prompt(g["trusted_ref"], "build", paths=contract.get("files") or [],
                                           requested_ids=contract.get("skills") or [], goal=g["id"], task=t["id"])
        owner_answers = [
            f"- {q['id']}: {q['answer']}"
            for q in self.store.questions("answered")
            if q.get("task") == t["id"] and q.get("kind") == "domain" and q.get("answer")
        ]
        owner_notes = [
            f"- {n.get('text', '').strip()}"
            for n in ((t.get("data") or {}).get("owner_notes") or [])
            if isinstance(n, dict) and str(n.get("text") or "").strip()
        ]
        guidance_parts = []
        if owner_answers:
            guidance_parts.append("Product owner answers to earlier BLOCKED questions (follow these):\n" + "\n".join(owner_answers))
        if owner_notes:
            guidance_parts.append("Product owner guidance notes for this task (follow these):\n" + "\n".join(owner_notes[-8:]))
        if guidance_parts:
            ans_block = "\n\n".join(guidance_parts)
            detail = f"{ans_block}\n\n{detail}" if detail else ans_block
        res, why, agent = self.run_role("build", lambda a: prompts.build(t, contract, kind, detail,
                                                                         skills_text=build_skills),
                                        wt, True, g["id"], t["id"], f"build:{t['id']}:{calls}", exclude=exclude,
                                        prefer=prefer, allow=contract.get("allow_protected", []))
        if kind != "fix_review":
            t["attempts"] = attempts + 1
        self.store.task_update(t["id"], attempts=t.get("attempts") or 0, data=data)
        if not res:
            return "wait" if "budget" not in why else "budget", why
        if agent not in builders:
            builders.append(agent)
        t["builders"] = builders
        self.store.task_update(t["id"], builders=builders, owner=agent)
        marks = self.parse_markers(res["text"])
        for a in marks["assumptions"]:
            self.store.event("assumption", g["id"], t["id"], text=a, by=agent)
        self.commit_work(wt, t, f"{kind.replace('_', ' ')} by {agent} (call {calls + 1})")
        if marks["blocked"]:
            return "question", "; ".join(marks["blocked"])
        return "ok", marks

    def review_step(self, t: dict, g: dict, wt: Path, contract: dict) -> tuple:
        base = gitx.git(["merge-base", self.integ, "HEAD"], wt).strip()
        cfg = self.trusted_cfg(g["id"])
        excl = cfg.get("review", {}).get("exclude", [])
        diff_text = gitx.diff(wt, base, "HEAD", excl)
        limit = int(cfg.get("review", {}).get("max_diff_lines", 800))
        n_lines = diff_text.count("\n")
        if n_lines > limit:
            return "too_large", f"the diff has {n_lines} lines, above the review limit of {limit}"
        stat = gitx.git(["diff", "--stat", f"{base}..HEAD"], wt)
        changed_paths = [p for _s, p in gitx.changed_files(wt, base, "HEAD")]
        review_skills = self._skills_prompt(g["trusted_ref"], "review",
                                            paths=changed_paths + list(contract.get("files") or []),
                                            requested_ids=contract.get("skills") or [], goal=g["id"], task=t["id"])
        builders = set(t.get("builders") or [])
        exclude = set(builders)
        if (t.get("tier_final") or t.get("tier")) == "critical":
            exclude.add("local")  # experimental local models may never satisfy Critical review gates alone
        reviewers_wanted = int((cfg.get("review") or {}).get("reviewers", 1) or 1)
        if reviewers_wanted >= 2:
            return self._review_parallel_two(t, g, wt, contract, diff_text, stat, review_skills, exclude)
        res, why, agent = self.run_role("review", lambda a: prompts.review(t, contract, diff_text, stat,
                                                                           skills_text=review_skills),
                                        wt, False, g["id"], t["id"], f"review:{t['id']}:{t.get('rounds') or 0}",
                                        exclude=exclude, schema=prompts.REVIEW_SCHEMA)
        if not res:
            return "wait", f"no independent reviewer: {why}"
        rv = res["structured"]
        blockers = rv.get("blockers") or []
        verdict = "CHANGES" if blockers else rv["verdict"]  # one blocker means changes, whatever the verdict says
        self.store.event("review", g["id"], t["id"], reviewer=agent, verdict=rv["verdict"], effective=verdict,
                         blockers=len(blockers))
        return verdict, {"blockers": blockers, "reviewer": agent, "diff": diff_text}

    @staticmethod
    def _tag_blocker(agent: str, blocker):
        prefix = f"[{agent}] "
        if isinstance(blocker, dict):
            out_b = dict(blocker)
            for key in ("problem", "detail", "summary", "text"):
                if isinstance(out_b.get(key), str) and out_b[key].strip():
                    if not out_b[key].startswith(prefix):
                        out_b[key] = prefix + out_b[key]
                    break
            out_b.setdefault("reviewer", agent)
            return out_b
        s = str(blocker)
        return s if s.startswith(prefix) else prefix + s

    def _review_parallel_two(self, t: dict, g: dict, wt: Path, contract: dict, diff_text: str,
                             stat: str, review_skills: str, exclude: set) -> tuple:
        """Thread-safe parallel 2-model code review: isolated read-only snapshots per worker,
        ONLY ad.invoke() in worker threads, and sequential main-thread SQLite/ledger writes."""
        a1, _u1, why1 = self.pick("review", exclude=exclude)
        if not a1:
            return "wait", f"no independent reviewer: {why1}"
        a2, _u2, why2 = self.pick("review", exclude=exclude | {a1})
        if not a2:
            self.store.event("review_degraded", g["id"], t["id"], reason=why2 or "only one reviewer available",
                             active_reviewers=[a1])
            res, why, agent = self.run_role(
                "review", lambda a: prompts.review(t, contract, diff_text, stat, skills_text=review_skills),
                wt, False, g["id"], t["id"], f"review:{t['id']}:{t.get('rounds') or 0}",
                exclude=exclude, schema=prompts.REVIEW_SCHEMA,
            )
            if not res:
                return "wait", f"no independent reviewer: {why}"
            rv = res["structured"]
            blockers = [self._tag_blocker(agent, b) for b in (rv.get("blockers") or [])]
            verdict = "CHANGES" if blockers else rv["verdict"]
            self.store.event("review", g["id"], t["id"], reviewer=agent, reviewers=[agent],
                             verdict=rv["verdict"], effective=verdict, blockers=len(blockers),
                             parallel=False, degraded=True)
            return verdict, {"blockers": blockers, "reviewer": agent, "reviewers": [agent], "diff": diff_text}

        # Main thread: pre-flight, budget, op_begin, adapter setup & separate read-only snapshots
        self.check_stop()
        self.engine_check()
        self.ensure_budgets(g["id"], t["id"])
        bchain = self.chain(t["id"], g["id"])
        exhausted = self.store.exhausted(bchain)
        if exhausted:
            return "budget", f"budget: {exhausted}"

        head = gitx.rev(wt, "HEAD")
        timeout = float(self.ucfg["timeouts"]["agent"])
        prompt_text = prompts.review(t, contract, diff_text, stat, skills_text=review_skills)
        round_no = t.get("rounds") or 0
        ordered_agents = [a1, a2]
        cached_results: dict[str, dict] = {}
        jobs: list[tuple[str, str, object, Path, str | None, str | None]] = []

        with tempfile.TemporaryDirectory(prefix=f"aistudio-parrev-{t['id']}-") as tmp:
            for ag in ordered_agents:
                op_key = f"review:{t['id']}:{round_no}:{ag}"
                if self.store.op_state(op_key) == "done":
                    cached = self.store.op_result(op_key)
                    if isinstance(cached, dict):
                        cached_results[ag] = cached
                        continue
                if self.store.exhausted(bchain):
                    break
                self.store.op_begin(op_key, "review", g["id"], t["id"], ag)
                self.store.charge(bchain, calls=1)
                model_ov, effort_ov = roles.role_model_for("review", ag, self.ucfg, self.store)
                ad = (adapters.make(ag, self.ucfg["agents"], model=model_ov, effort=effort_ov)
                      if (model_ov or effort_ov) else self.agents[ag])
                snap_dir = Path(tmp) / f"snap-{ag}"
                gitx.archive_to(wt, head, snap_dir)
                self.say(f"{t['id']} parallel review by {ag}")
                jobs.append((ag, op_key, ad, snap_dir, model_ov, effort_ov))

            # Worker threads execute ONLY ad.invoke(...) — zero SQLite/ledger writes!
            raw_outcomes: dict[str, adapters.AgentResult] = {}
            outcome_lock = threading.Lock()
            timed_out_agents: set[str] = set()

            def _worker(ag_name, adapter_obj, snap_path):
                try:
                    r = adapter_obj.invoke(
                        "review", False, prompt_text, snap_path, timeout, prompts.REVIEW_SCHEMA
                    )
                except Exception as exc:  # defensive capture so main thread records clean failure
                    r = adapters.AgentResult(
                        ag_name, "review", False, kind="error", detail=f"worker exception: {exc}"
                    )
                with outcome_lock:
                    if ag_name not in timed_out_agents:
                        raw_outcomes[ag_name] = r

            threads = []
            for ag, op_key, ad, snap_dir, _m, _e in jobs:
                self._live.begin(op_key, ag, "review", t["id"])
                th = threading.Thread(target=_worker, args=(ag, ad, snap_dir), daemon=True, name=f"rev-{ag}")
                th.start()
                threads.append((ag, op_key, th))
            for ag, op_key, th in threads:
                th.join(timeout=timeout + 30.0)
                with outcome_lock:
                    if th.is_alive() and ag not in raw_outcomes:
                        timed_out_agents.add(ag)
                        raw_outcomes[ag] = adapters.AgentResult(
                            ag, "review", False, kind="timeout", detail="parallel review thread timed out"
                        )
                    r_done = raw_outcomes.get(ag)
                done_txt = f"Klar ({r_done.secs:.0f} s)" if (r_done and r_done.ok) else f"Avbruten ({(r_done.kind if r_done else 'fel') or 'fel'})"
                self._live.end(op_key, ag, "review", t["id"], done_txt)

        # Main thread ONLY: integrity check + sequential SQLite/ledger writes in deterministic [a1, a2] order
        self.engine_check()
        final_results: dict[str, dict] = {}
        for ag, op_key, _ad, _snap_dir, model_ov, effort_ov in jobs:
            with outcome_lock:
                res = raw_outcomes.get(ag) or adapters.AgentResult(ag, "review", False, kind="error", detail="no result")
            if model_ov:
                res.usage.setdefault("requested_model", model_ov)
            if effort_ov:
                res.usage.setdefault("requested_effort", effort_ov)
            tokens = int(res.usage.get("input_tokens") or 0) + int(res.usage.get("output_tokens") or 0)
            self.store.charge(bchain, seconds=res.secs, tokens=tokens)
            self.ledger.record_usage(self.id, ag, "review", res.secs, res.usage, res.ok)
            log = self.sdir / "runs" / f"{time.strftime('%Y%m%d-%H%M%S')}-{t['id']}-review-{ag}.log"
            log.parent.mkdir(parents=True, exist_ok=True)
            log.write_text(redact(f"ok={res.ok} kind={res.kind} secs={res.secs:.1f}\n{res.detail}\n\n{res.text}"),
                           encoding="utf-8")
            self.store.event("agent_call", g["id"], t["id"], role="review", agent=ag, ok=res.ok, kind=res.kind,
                             secs=round(res.secs, 1), usage=res.usage, model=res.model, session=res.session, log=str(log))
            result_dict = {
                "ok": res.ok, "text": res.text, "structured": res.structured, "kind": res.kind,
                "detail": res.detail, "violations": [], "agent": ag,
            }
            if not res.ok:
                if res.kind == "quota":
                    until = res.reset or now() + 3600
                    self.ledger.cooldown(ag, until, "usage limit during review")
                    self.store.event("quota_pause", g["id"], t["id"], agent=ag, until=until)
                elif res.kind in ("auth", "network", "timeout", "error"):
                    pause = {"auth": 6 * 3600, "network": 600, "timeout": 300, "error": 300}[res.kind]
                    self.ledger.cooldown(ag, now() + pause, f"{res.kind} during review")
                    if res.kind == "auth":
                        self.ask("login", {"description": f"{ag} is not signed in, so AI Studio cannot use it.",
                                           "consequence": "Work continues with the other agents.",
                                           "continues": "All tasks that other agents can do."},
                                 recommendation=f"Sign in again: see MANUAL.md, step for {ag}.",
                                 within_mandate=False, reversible=True, goal=g["id"], task=t["id"], once_key=f"login:{ag}")
            self.store.op_end(op_key, "done" if res.ok else "failed", result_dict)
            final_results[ag] = result_dict

        for ag in ordered_agents:
            if ag in cached_results:
                final_results[ag] = cached_results[ag]

        # Simple V1 merge in deterministic agent order
        succeeded: list[tuple[str, dict]] = []
        failed_reasons: list[str] = []
        for ag in ordered_agents:
            rdict = final_results.get(ag)
            if rdict and rdict.get("ok") and isinstance(rdict.get("structured"), dict):
                succeeded.append((ag, rdict["structured"]))
            elif rdict:
                failed_reasons.append(f"{ag} {rdict.get('kind') or 'error'}: {str(rdict.get('detail') or '')[:120]}")
            else:
                failed_reasons.append(f"{ag}: skipped (budget)")

        if not succeeded:
            return "wait", f"no independent reviewer succeeded: {'; '.join(failed_reasons)}"

        degraded = len(succeeded) < 2
        if degraded:
            self.store.event("review_degraded", g["id"], t["id"],
                             reason="; ".join(failed_reasons) or "second reviewer unavailable",
                             active_reviewers=[ag for ag, _ in succeeded])

        merged_blockers = []
        any_changes = False
        for ag, rv in succeeded:
            if rv.get("verdict") == "CHANGES":
                any_changes = True
            for b in (rv.get("blockers") or []):
                merged_blockers.append(self._tag_blocker(ag, b))
        verdict = "CHANGES" if (any_changes or merged_blockers) else "APPROVE"
        ok_agents = [ag for ag, _ in succeeded]
        self.store.event("review", g["id"], t["id"], reviewer=ok_agents[0], reviewers=ok_agents,
                         verdict=verdict, effective=verdict, blockers=len(merged_blockers),
                         parallel=not degraded, degraded=degraded)
        return verdict, {"blockers": merged_blockers, "reviewer": ok_agents[0], "reviewers": ok_agents, "diff": diff_text}

    def arbitrate(self, t: dict, g: dict, wt: Path, blockers: list, disputes: dict, reviewer: str,
                  diff_text: str, reviewers: list | None = None) -> list:
        """Settle disputed blockers on evidence with an independent model (excluding all builders & reviewers)."""
        standing = []
        rev_set = set(reviewers or ()) | ({reviewer} if reviewer else set())
        for i, b in enumerate(blockers, start=1):
            if i not in disputes:
                standing.append(b)
                continue
            b_rev = {b["reviewer"]} if isinstance(b, dict) and b.get("reviewer") else set()
            exclude = set(t.get("builders") or []) | rev_set | b_rev
            res, why, agent = self.run_role("arbitrate", lambda a: prompts.arbitrate(t, b, disputes[i], diff_text),
                                            wt, False, g["id"], t["id"], f"arbitrate:{t['id']}:{t.get('rounds')}:{i}",
                                            exclude=exclude, schema=prompts.ARBITRATION_SCHEMA)
            decision = res["structured"]["decision"] if res else "UPHOLD"  # without an arbiter the blocker stands
            self.store.event("arbitration", g["id"], t["id"], blocker=i, decision=decision, arbiter=agent,
                             note=why or res["structured"].get("evidence", "")[:300])
            if decision == "UPHOLD":
                standing.append(b)
        return standing

    def tests_step(self, t: dict, g: dict, wt: Path, contract: dict) -> tuple:
        builders = set(t.get("builders") or [])
        exclude = builders | {"local"}  # Critical independent tests require a cleared non-local vendor
        res, why, agent = self.run_role("test", lambda a: prompts.tests(t, contract), wt, True, g["id"], t["id"],
                                        f"tests:{t['id']}", exclude=exclude, allow=[])
        if not res:
            return "wait", f"no independent tester from another vendor: {why}"
        self.commit_work(wt, t, f"independent tests by {agent}")
        return "ok", agent

    def process(self, t: dict, g: dict) -> str:
        """Drive one task as far as it can go now. Returns 'done', 'blocked', 'waiting' or 'budget'."""
        wt = self.worktree(t)
        trusted = g["trusted_ref"]
        try:
            contract = self.contract(t, trusted)
        except Fail as e:
            return self.block(t, g, str(e))
        allow = contract.get("allow_protected", [])
        max_rounds = int(contract["limits"]["max_review_rounds"])
        data = t.get("data") or {}
        while True:
            self.check_stop()
            stage = t["stage"]
            if stage == "build":
                kind, detail = data.pop("next_kind", "build"), data.pop("detail", "")
                st, info = self.build_step(t, g, wt, contract, kind, detail, data)
                if st != "ok":
                    return self.handle(t, g, st, info)
                self.set_stage(t, "verify")
            elif stage == "verify":
                head = gitx.rev(wt, "HEAD")
                if head == t["base"]:
                    data.update(next_kind="build", detail="Nothing was changed. Implement the contract.")
                    self.set_stage(t, "build", data)
                    continue
                v = self.verify_commit(head, g, allow)
                if not v["ok"]:
                    if v.get("error"):
                        return self.block(t, g, f"verification could not run: {v['error']}")
                    data.update(next_kind="fix_tests" if data.get("tests_done") else "fix_checks",
                                detail=self.failure_tail(v))
                    self.set_stage(t, "build", data)
                    continue
                tier, reasons = self.classify(t, g, wt)
                self.store.task_update(t["id"], tier_final=tier)
                self.store.event("risk", g["id"], t["id"], tier=tier, reasons=reasons)
                t["tier_final"] = tier
                if tier == "critical" and not data.get("tests_done"):
                    self.set_stage(t, "tests", data)
                elif tier in ("professional", "critical") and not data.get("approved_at") == head:
                    self.set_stage(t, "review", data)
                else:
                    self.set_stage(t, "integrate", data)
            elif stage == "tests":
                st, info = self.tests_step(t, g, wt, contract)
                if st != "ok":
                    return self.handle(t, g, st, info)
                data["tests_done"] = True
                self.set_stage(t, "verify", data)
            elif stage == "review":
                if int(t.get("rounds") or 0) >= max_rounds:
                    return self.block(t, g, f"no approval after {max_rounds} review rounds")
                verdict, info = self.review_step(t, g, wt, contract)
                if verdict in ("wait", "too_large"):
                    return self.handle(t, g, "wait" if verdict == "wait" else "too_large", info)
                t["rounds"] = int(t.get("rounds") or 0) + 1
                self.store.task_update(t["id"], rounds=t["rounds"])
                if verdict == "APPROVE":
                    data["approved_at"] = gitx.rev(wt, "HEAD")
                    self.set_stage(t, "integrate", data)
                    continue
                blockers = info["blockers"]
                detail = json.dumps(blockers, indent=2, ensure_ascii=False)
                head_before = gitx.rev(wt, "HEAD")
                st, marks = self.build_step(t, g, wt, contract, "fix_review", detail, data)
                if st != "ok":
                    return self.handle(t, g, st, marks)
                if marks["disputes"]:
                    standing = self.arbitrate(t, g, wt, blockers, marks["disputes"], info["reviewer"], info["diff"],
                                              reviewers=info.get("reviewers"))
                    if not standing and gitx.rev(wt, "HEAD") == head_before:
                        data["approved_at"] = head_before
                        self.store.event("approved_by_arbitration", g["id"], t["id"], commit=head_before)
                self.set_stage(t, "verify", data)
            elif stage == "integrate":
                head = gitx.rev(wt, "HEAD")
                st, info = self.integrate(t, g, allow)
                if st == "ok":
                    self.store.task_update(t["id"], status="done", stage="done", reason="")
                    self.store.event("task_done", g["id"], t["id"], commit=head)
                    with self._git_lock:
                        gitx.remove_worktree(self.root, wt)
                    with self._integrate_lock:
                        from . import github
                        bk = github.auto_backup_if_mandated(self.root, self.pcfg, self.ucfg)
                        if bk is not None:
                            self.store.event("github_backup", g["id"], t["id"],
                                             ok=bool(bk.get("ok")), branch=self.integ,
                                             error=bk.get("error", ""))
                    return "done"
                if st == "fail":
                    data.update(next_kind="fix_checks", detail="After merging with the latest "
                                f"{self.integ}, verification failed:\n" + self.failure_tail(info))
                    self.set_stage(t, "build", data)
                    continue
                return self.block(t, g, f"integration: {info}")
            else:
                return "done"

    def set_stage(self, t: dict, stage: str, data: dict | None = None) -> None:
        t["stage"] = stage
        fields = {"stage": stage}
        if data is not None:
            fields["data"] = data
            t["data"] = data
        self.store.task_update(t["id"], **fields)

    def classify(self, t: dict, g: dict, wt: Path) -> tuple:
        base = gitx.git(["merge-base", self.integ, "HEAD"], wt).strip()
        changed = gitx.changed_files(wt, base, "HEAD")
        diff_text = gitx.diff(wt, base, "HEAD")
        files = gitx.ls_tree(wt, "HEAD")

        def read(p):
            raw = gitx.show(wt, "HEAD", p)
            return raw.decode("utf-8", "replace") if raw is not None else None

        return policy.classify(self.trusted_cfg(g["id"]), changed, diff_text, read, files, t["tier"])

    def handle(self, t: dict, g: dict, status: str, info) -> str:
        if status == "wait":
            self.store.task_update(t["id"], reason=str(info))
            self.store.event("waiting", g["id"], t["id"], reason=str(info))
            return "waiting"
        if status == "budget":
            self.ask("budget", {"description": f"{t['id']} used up its budget ({info}).",
                                "consequence": "The task stays unfinished until the budget is raised or the goal "
                                               "is changed.", "continues": "Other tasks with budget left."},
                     recommendation="Raise the goal budget once, or simplify the goal.", within_mandate=False,
                     reversible=True, goal=g["id"], task=t["id"], once_key=f"budget:{t['id']}")
            return self.block(t, g, str(info), status="budget")
        if status == "question":
            self.ask("domain", {"description": f"{t['id']}: {info}", "consequence": f"{t['id']} waits.",
                                "continues": "Tasks that do not depend on it."},
                     recommendation="Answer from the product requirements or an authoritative source.",
                     within_mandate=False, reversible=False, goal=g["id"], task=t["id"])
            return self.block(t, g, f"question: {info}")
        if status == "too_large":
            return self.replan(g, t, f"{t['id']} is too large to review ({info}); split it")
        if status == "exhausted":
            return self.replan(g, t, f"{t['id']}: {info}")
        return self.block(t, g, str(info))

    def block(self, t: dict, g: dict, reason: str, status: str = "blocked") -> str:
        self.store.task_update(t["id"], status=status, reason=reason)
        self.store.event("task_blocked", g["id"], t["id"], reason=reason)
        self.inbox(f"{t['id']} is {status}: {reason}")
        return "blocked"

    def replan(self, g: dict, t: dict, reason: str) -> str:
        """Replace a failed task with new tasks. The goal's budget is not increased."""
        with self._integrate_lock:
            return self._replan_locked(g, t, reason)

    def _replan_locked(self, g: dict, t: dict, reason: str) -> str:
        g = self.store.goal(g["id"]) or g
        replans = int(g.get("replans") or 0)
        max_replans = int(self.limits["replans"]) + int((g.get("data") or {}).get("extra_replans") or 0)
        if replans >= max_replans:
            self.ask("replan", {"description": f"Goal {g['id']} needs another replan ({replans + 1}): {reason}",
                                "consequence": "The goal stops until you decide.",
                                "continues": "Other goals."},
                     recommendation="Allow one extra replan to split or adjust the task (accept with --accept).",
                     within_mandate=False, reversible=True, goal=g["id"], task=t["id"],
                     once_key=f"replan:{g['id']}:{replans}")
            return self.block(t, g, reason)
        self.store.goal_update(g["id"], replans=replans + 1)
        g["replans"] = replans + 1
        self.store.task_update(t["id"], status="replaced", reason=reason)
        tip = gitx.rev(self.root, self.integ)
        work = self.sdir / "tmp" / f"replan-{t['id']}"
        if work.exists():
            gitx.remove_worktree(self.root, work)
        gitx.add_detached(self.root, work, tip)
        try:
            vision = self.read_text_at(tip, ".ai/VISION.md")
            reqs = self.requirements_at(tip)
            max_tasks = int(self.limits["max_plan_tasks"])
            gtxt = dict(g, title=f"{g['title']}\n\nReplan: {reason}\nReplace task {t['id']} ({t['title']}) "
                                 f"with smaller tasks. Keep every requirement.")
            issues, plan, agent, why = "", None, None, ""
            for rnd in range(2):
                res, why, agent = self.run_role(
                    "plan", lambda a: prompts.plan(gtxt, vision, reqs, "", max_tasks, issues),
                    work, False, g["id"], None, f"replan:{g['id']}:{g['replans']}:{rnd}", prefer=g.get("lead"),
                    schema=prompts.PLAN_SCHEMA)
                if not res:
                    plan = None
                    break
                plan = res["structured"]
                if len(plan["tasks"]) > max_tasks:
                    plan["tasks"] = plan["tasks"][:max_tasks]
                rv, rv_why, _ = self.run_role(
                    "plan_review", lambda a: prompts.plan_review(gtxt, plan, reqs), work, False,
                    g["id"], None, f"replan_review:{g['id']}:{g['replans']}:{rnd}", exclude={agent},
                    schema=prompts.PLAN_REVIEW_SCHEMA)
                if not rv:
                    plan, why = None, f"no independent plan review: {rv_why}"
                    break
                if rv["structured"]["verdict"] == "APPROVE" or rnd == 1:
                    if rv["structured"]["verdict"] != "APPROVE":
                        self.store.event("plan_review_overruled", g["id"], issues=rv["structured"]["issues"])
                    break
                issues = "\n".join(f"- {i}" for i in rv["structured"]["issues"])
        finally:
            gitx.remove_worktree(self.root, work)
        if not plan:
            if "budget" in why:
                return self.handle(t, g, "budget", why)
            return self.block(t, g, f"replan failed: {why}")
        self.store.event("replanned", g["id"], t["id"], reason=reason, by=agent)
        err = self.lock_plan(g, plan, replan_reason=reason, replaced_task=t["id"])
        return self.block(t, g, err) if err else "replaced"

    # ------------------------------------------------------------------ goals
    def next_task(self, g: dict):
        tasks = self.store.tasks(g["id"])
        done = {x["id"] for x in tasks if x["status"] == "done"}
        for x in tasks:
            if x["id"] in self.skip:
                continue
            if x["status"] in ("todo", "doing") and all(d in done for d in (x.get("data") or {}).get("depends", [])):
                return x
        return None

    def _task_file_set(self, t: dict, g: dict) -> set[str]:
        files = (t.get("data") or {}).get("files")
        if not files and g.get("trusted_ref"):
            try:
                files = self.contract(t, g["trusted_ref"]).get("files") or []
            except Exception:
                files = []
        return {str(p).strip().lstrip("./") for p in (files or []) if str(p).strip()}

    def next_tasks(self, g: dict, max_n: int = 1) -> list:
        """Select up to max_n runnable independent tasks whose declared file sets do not overlap."""
        tasks = self.store.tasks(g["id"])
        done = {x["id"] for x in tasks if x["status"] == "done"}
        runnable = [
            x for x in tasks
            if x["id"] not in self.skip
            and x["status"] in ("todo", "doing")
            and all(d in done for d in (x.get("data") or {}).get("depends", []))
        ]
        if not runnable or max_n <= 1:
            return runnable[:1]
        picked: list = []
        used_files: set[str] = set()
        for x in runnable:
            fset = self._task_file_set(x, g)
            if not fset:
                # Tasks with unspecified file scope run solo to avoid hidden write collisions.
                if not picked:
                    return [x]
                continue
            if fset & used_files:
                continue
            picked.append(x)
            used_files |= fset
            if len(picked) >= max_n:
                break
        return picked or runnable[:1]

    def finish_goal(self, g: dict) -> str:
        tip = gitx.rev(self.root, self.integ)
        ui_cfg = (self.trusted_cfg(g["id"]).get("product_check") or {}).get("ui")
        ui_art_dir = (self.sdir / "tmp" / f"ui-{g['id']}") if (isinstance(ui_cfg, dict) and ui_cfg) else None
        try:
            v = self.verify_commit(tip, g, [], flows=True, retry_failed=True, ui_artifacts_dir=ui_art_dir)
            if not v["ok"]:
                if v.get("error_kind") == "missing_playwright":
                    msg = v.get("error") or "Playwright is missing from the check image"
                    self.store.incident("ui-check-missing-playwright", msg, g["id"])
                    self.ask("ui_check", {
                        "description": f"Goal {g['id']} requires UI verification, but Playwright is missing: {msg}",
                        "consequence": "Goal is blocked fail-closed until a Playwright check image is configured.",
                        "continues": "Other goals without UI checks.",
                    }, recommendation="Build containers/check-ui.Containerfile and set check_image in .ai/project.json, commit, then run aistudio trust.",
                        within_mandate=False, reversible=True, goal=g["id"], once_key=f"ui_pw:{g['id']}")
                    self.store.goal_update(g["id"], status="blocked")
                    return "blocked"
                if v.get("error_kind") == "ui_check":
                    return self.defects(g, [{
                        "requirement": "ui_verification",
                        "problem": v.get("error") or "UI visual verification failed",
                        "evidence": json.dumps(v.get("ui") or {}, ensure_ascii=False)[:2000],
                    }])
                self.store.incident("integration-regression", f"{self.integ} at {tip[:10]} fails verification", g["id"])
                return self.defects(g, [{"requirement": "verify", "problem": "integrated verification fails",
                                         "evidence": self.failure_tail(v)}])
            builders, goal_skills = set(), []
            for x in self.store.tasks(g["id"]):
                builders |= set(x.get("builders") or [])
                for sid in ((x.get("data") or {}).get("skills") or []):
                    if sid not in goal_skills:
                        goal_skills.append(sid)
            work = self.sdir / "tmp" / f"product-{g['id']}"
            if work.exists():
                gitx.remove_worktree(self.root, work)
            gitx.add_detached(self.root, work, tip)
            try:
                if ui_art_dir and ui_art_dir.is_dir():
                    rev_dir = work / policy.REVIEW_DIR
                    rev_dir.mkdir(parents=True, exist_ok=True)
                    for item in sorted(ui_art_dir.iterdir()):
                        if item.is_file():
                            dst = rev_dir / item.name
                            shutil.copy2(item, dst)
                            dst.chmod(0o444)
                vision = self.read_text_at(tip, ".ai/VISION.md")
                reqs = self.requirements_at(g["trusted_ref"])
                tree_files = gitx.ls_tree(self.root, tip)
                prod_skills = self._skills_prompt(g["trusted_ref"], "product", paths=tree_files,
                                                  requested_ids=goal_skills, goal=g["id"])
                ui_rep = v.get("ui")
                res, why, agent = self.run_role(
                    "product", lambda a: prompts.product(g, vision, reqs, v.get("flows", []),
                                                         skills_text=prod_skills, ui_report=ui_rep,
                                                         ui_dir_rel=policy.REVIEW_DIR),
                    work, False, g["id"], None, f"product:{g['id']}:{g.get('replans') or 0}",
                    exclude=builders | {"local"} | ({g["lead"]} if g.get("lead") else set()),
                    schema=prompts.PRODUCT_SCHEMA)
                if not res:
                    res, why, agent = self.run_role(
                        "product", lambda a: prompts.product(g, vision, reqs, v.get("flows", []),
                                                             skills_text=prod_skills, ui_report=ui_rep,
                                                             ui_dir_rel=policy.REVIEW_DIR),
                        work, False, g["id"], None, f"product2:{g['id']}:{g.get('replans') or 0}",
                        exclude=builders | {"local"}, schema=prompts.PRODUCT_SCHEMA)
            finally:
                rev_dir = work / policy.REVIEW_DIR
                if rev_dir.exists():
                    for item in rev_dir.rglob("*"):
                        try:
                            item.chmod(0o600 if item.is_file() else 0o700)
                        except OSError:
                            pass
                gitx.remove_worktree(self.root, work)
        finally:
            if ui_art_dir and ui_art_dir.exists():
                for item in ui_art_dir.rglob("*"):
                    try:
                        item.chmod(0o600 if item.is_file() else 0o700)
                    except OSError:
                        pass
                shutil.rmtree(ui_art_dir, ignore_errors=True)
        if not res:
            self.store.event("waiting", g["id"], reason=f"no independent product verifier: {why}")
            return "waiting"
        pv = res["structured"]
        findings = list(pv.get("findings") or [])
        ui_summary = (v.get("ui") or {}).get("summary") if isinstance(v.get("ui"), dict) else None
        self.store.event("product_verified", g["id"], verdict=pv["verdict"], verifier=agent,
                         findings=len(findings), commit=tip, ui_summary=ui_summary)
        if pv["verdict"] != "PASS" or findings:
            if not findings:
                findings = [{"requirement": "product verification",
                             "problem": f"product verifier returned {pv['verdict']} without detailed findings",
                             "evidence": f"verdict={pv['verdict']} by {agent}"}]
            return self.defects(g, findings)
        return self.release(g, tip, v)

    def defects(self, g: dict, findings: list) -> str:
        replans = int(g.get("replans") or 0)
        extra = int((g.get("data") or {}).get("extra_replans") or 0)
        max_replans = int(self.limits["replans"]) + extra
        existing_fix_titles = [
            x.get("title") or "" for x in self.store.tasks(g["id"])
            if str(x.get("title") or "").lower().startswith("fix:")
        ]
        repeated = [
            f for f in findings
            if self._defect_matches_existing(f.get("problem", ""), existing_fix_titles) >= (1 + extra)
        ]
        if repeated:
            summary = "; ".join(f.get("problem", "") for f in repeated)[:600]
            self.ask("defects", {
                "description": f"Goal {g['id']} repeated the same product verification defect after an earlier fix attempt: {summary}",
                "consequence": "The goal pauses instead of looping on redundant Fix tasks (this often indicates an environment/sandbox gap or an external requirement that a shell-less agent cannot run).",
                "continues": "Other goals.",
            }, recommendation="Check the environment/requirements, update .ai/project.json or answer with --accept to allow one more fix round.",
                within_mandate=False, reversible=True, goal=g["id"], once_key=f"defects:repeat:{g['id']}:{replans}")
            self.store.event("defect_loop_stopped", g["id"], replans=replans, repeated=len(repeated))
            self.store.goal_update(g["id"], status="blocked")
            return "blocked"
        if replans >= max_replans:
            self.ask("defects", {"description": f"Goal {g['id']} still has defects after {replans} rounds: "
                                                + "; ".join(f.get("problem", "") for f in findings)[:600],
                                 "consequence": "The goal is not released.", "continues": "Other goals."},
                     recommendation="Allow one extra defect-fix round (accept with --accept) or decide manually.",
                     within_mandate=False, reversible=True, goal=g["id"], once_key=f"defects:{g['id']}:{replans}")
            self.store.goal_update(g["id"], status="blocked")
            return "blocked"
        self.store.goal_update(g["id"], replans=replans + 1)
        tiers = [x.get("tier_final") or x["tier"] for x in self.store.tasks(g["id"])]
        tier = max(tiers, key=TIER_ORDER.index) if tiers else "professional"
        plan = {"criteria": [], "tasks": [{
            "title": f"Fix: {f.get('problem', '')[:70]}", "objective": f"{f.get('problem', '')}\nEvidence: "
                     f"{f.get('evidence', '')}", "tier": tier, "criteria": [], "files": [],
            "acceptance": [f"The defect is gone: {f.get('problem', '')}",
                           f"Requirement holds: {f.get('requirement') or 'see .ai/requirements'}"]} for f in findings[:3]]}
        err = self.lock_plan(g, plan, replan_reason="product verification found defects")
        return "blocked" if err else "continue"

    def release(self, g: dict, tip: str, verified: dict, approved: bool = False) -> str:
        if not approved and not (self.pcfg.get("auto_release", True) and (self.ucfg.get("mandate") or {}).get("release")):
            data = dict(g.get("data") or {}, release_tip=tip)
            self.store.goal_update(g["id"], status="verified", data=data)
            self.ask("release", {"description": f"Goal {g['id']} is verified and ready for {self.main}.",
                                 "consequence": "Nothing reaches the release branch until you approve.",
                                 "continues": "Next goals."}, recommendation="Approve the release.",
                     within_mandate=False, reversible=True, goal=g["id"])
            return "done"
        main_tip = gitx.try_rev(self.root, f"refs/heads/{self.main}")
        if main_tip and gitx.is_ancestor(self.root, tip, main_tip):
            candidate, v = tip, verified
        elif not main_tip or gitx.is_ancestor(self.root, main_tip, tip):
            candidate, v = tip, verified
        else:
            tmp = self.sdir / "tmp" / f"release-{g['id']}"
            candidate, conflict = gitx.merge_in_temp(self.root, main_tip, self.integ,
                                                     f"release {g['id']}: {g['title'][:60]}", tmp)
            if not candidate:
                self.store.incident("release-conflict", conflict, g["id"])
                return "blocked"
            v = self.verify_commit(candidate, g, [])
            if not v["ok"]:
                self.store.incident("release-verification", self.failure_tail(v)[:500], g["id"])
                return "blocked"
        reason = "" if main_tip == candidate else self.advance(self.main, candidate, main_tip, g, v)
        if reason:
            self.ask("release", {"description": f"{g['id']} is verified but {self.main} could not be updated: {reason}",
                                 "consequence": "The release waits.", "continues": "Everything else."},
                     recommendation=f"Commit or stash your changes on {self.main}; AI Studio retries next run.",
                     within_mandate=True, reversible=True, goal=g["id"], once_key=f"release:{g['id']}")
            self.store.goal_update(g["id"], status="verified")
            return "done"
        gitx.git_ok(["tag", "-f", f"aistudio/{g['id']}", candidate], self.root)
        self.store.goal_update(g["id"], status="done")
        self.store.event("released", g["id"], branch=self.main, commit=candidate)
        self.inbox(f"{g['id']} released to {self.main} at {candidate[:10]}: {g['title'][:80]}")
        from . import advisor
        pv = advisor.preview_hints(self.root, self.pcfg)
        if pv and pv.get("kind") == "web":
            self.say(f"preview ready: {pv['command']}  ({pv['url']})")
        self.notify(f"AI Studio released {g['id']}: {g['title'][:80]}")
        self.maybe_auto_ideate(trigger=f"released {g['id']}")
        return "done"

    # ------------------------------------------------------------------ read-only ideation engine
    def ideation_due(self) -> tuple:
        """(due, remaining_seconds): enforces at most 1 automatic ideation run per interval_days (default 7)."""
        icfg = self.ucfg.get("ideation") or {}
        interval = float(icfg.get("interval_days", 7)) * 86400.0
        r = self.store.con.execute("SELECT value FROM meta WHERE key='last_ideation_ts'").fetchone()
        if not r:
            return True, 0.0
        try:
            last_ts = float(r["value"])
        except (TypeError, ValueError):
            return True, 0.0
        elapsed = now() - last_ts
        return (elapsed >= interval), max(0.0, interval - elapsed)

    def ideate(self, force: bool = False, automatic: bool = False) -> dict:
        """Strictly read-only ideation: proposes 2-3 concrete goals into INBOX.md.

        Enforces max 1 automatic run per 7 days, max 2 agent calls per run, pre-charged against normal budgets,
        and never modifies files or commits.
        """
        icfg = self.ucfg.get("ideation") or {}
        if automatic and (not icfg.get("enabled", True) or not self.pcfg.get("ideation_enabled", True)):
            return {"status": "disabled", "ideas": [], "questions": []}
        if not any((self.ucfg.get("mandate") or {}).get(a) for a in ("claude", "codex", "gemini")):
            raise Fail("no agent has an accepted mandate yet; read and decide D1 to D3 with: aistudio mandate show")
        due, rem = self.ideation_due()
        if not force and not due:
            return {"status": "cooldown", "remaining_seconds": round(rem), "ideas": [], "questions": []}
        max_calls = max(1, min(2, int(icfg.get("max_calls", 2))))
        self.ensure_integration_branch()
        self.apply_defaults()
        base_ref = self.trusted_baseline()
        tip = gitx.try_rev(self.root, self.integ) or base_ref
        run_id = f"ideate-{int(now() * 1000)}"
        self.store.budget_set("ideation", run_id, None, max_calls, float(self.ucfg["timeouts"]["agent"]) * max_calls)
        self.store.con.execute("INSERT OR REPLACE INTO meta VALUES('last_ideation_ts', ?)", (str(now()),))
        vision = self.read_text_at(base_ref, ".ai/VISION.md") or self.read_text_at(tip, ".ai/VISION.md")
        reqs = self.requirements_at(base_ref)
        tree_files = gitx.ls_tree(self.root, tip)
        tree_summary = "\n".join(tree_files[:120]) + (f"\n... ({len(tree_files) - 120} more)" if len(tree_files) > 120 else "")
        pvs = self.store.events("product_verified")
        last_review = json.dumps(pvs[-1]["data"], ensure_ascii=False) if pvs else ""
        existing_goals = "\n".join(f"- {g['id']} ({g['status']}): {g['title']}" for g in self.store.goals())
        prev_qs = [q for q in self.store.questions(None) if q["kind"] == "ideation"]
        past_ideas = "\n".join(
            f"- [{q['status']}] {(q.get('body') or {}).get('title', '')}: {(q.get('body') or {}).get('goal_text', q.get('recommendation', ''))}"
            for q in prev_qs[-30:]
        )
        seen_norms = {g["title"].strip().lower() for g in self.store.goals()}
        for q in prev_qs:
            b = q.get("body") or {}
            if b.get("title"):
                seen_norms.add(str(b["title"]).strip().lower())
            if b.get("goal_text"):
                seen_norms.add(str(b["goal_text"]).strip().lower())
        ideate_skills = self._skills_prompt(base_ref, "ideate", paths=tree_files)
        work = self.sdir / "tmp" / f"ideate-{os.getpid()}"
        if work.exists():
            gitx.remove_worktree(self.root, work)
        gitx.add_detached(self.root, work, tip)
        try:
            res, why, agent = self.run_role(
                "ideate",
                lambda a: prompts.ideate(self.pcfg["name"], vision, reqs, tree_summary, last_review,
                                         past_ideas, existing_goals, skills_text=ideate_skills),
                work, False, None, None, run_id, schema=prompts.IDEATION_SCHEMA, tries=max_calls,
                extra_budget=("ideation", run_id),
            )
        finally:
            gitx.remove_worktree(self.root, work)
        if not res:
            self.store.event("ideation_failed", reason=why)
            return {"status": "failed", "reason": why, "ideas": [], "questions": []}
        raw_ideas = list((res.get("structured") or {}).get("ideas") or [])[:3]
        hours = float(self.ucfg.get("auto_default_hours", 24))
        expiry = now() + hours * 3600
        created_qs, accepted_ideas = [], []
        for idea in raw_ideas:
            title = str(idea.get("title") or "").strip()
            goal_text = str(idea.get("goal_text") or "").strip()
            if not title or not goal_text:
                continue
            if title.lower() in seen_norms or goal_text.lower() in seen_norms:
                continue
            seen_norms.add(title.lower())
            seen_norms.add(goal_text.lower())
            benefit = str(idea.get("benefit") or "").strip()
            desc = str(idea.get("description") or "").strip()
            scope = str(idea.get("scope") or "medium").strip()
            body = {
                "title": title,
                "benefit": benefit,
                "description": f"{title} [{scope}] — {desc} (Nytta: {benefit})",
                "scope": scope,
                "goal_text": goal_text,
                "consequence": "Accept queues this as a new goal; ignoring it dismisses it passively without starting work.",
                "continues": "Nothing starts until you accept.",
            }
            qid = self.ask("ideation", body, recommendation=goal_text, within_mandate=False, reversible=True,
                           once_key=f"ideation:{title.lower()}", deadline_override=expiry)
            created_qs.append(qid)
            accepted_ideas.append(idea)
        self.store.event("ideated", agent=agent, count=len(accepted_ideas), questions=created_qs, automatic=automatic)
        return {"status": "ok", "agent": agent, "ideas": accepted_ideas, "questions": created_qs}

    def audit(self, focus: str = "", save_questions: bool = True) -> dict:
        """Strictly read-only deep review of the repository. Never modifies files or creates commits."""
        if not any((self.ucfg.get("mandate") or {}).get(a) for a in ("claude", "codex", "gemini")):
            raise Fail("no agent has an accepted mandate yet; read and decide D1 to D3 with: aistudio mandate show")
        self.ensure_integration_branch()
        self.apply_defaults()
        base_ref = self.trusted_baseline()
        tip = gitx.try_rev(self.root, self.integ) or base_ref
        run_id = f"audit-{int(now() * 1000)}"
        max_calls = 2
        self.store.budget_set("audit", run_id, None, max_calls, float(self.ucfg["timeouts"]["agent"]) * max_calls)
        vision = self.read_text_at(base_ref, ".ai/VISION.md") or self.read_text_at(tip, ".ai/VISION.md")
        reqs = self.requirements_at(base_ref)
        tree_files = gitx.ls_tree(self.root, tip)
        tree_summary = "\n".join(tree_files[:150]) + (f"\n... ({len(tree_files) - 150} more)" if len(tree_files) > 150 else "")
        audit_skills = self._skills_prompt(base_ref, "audit", paths=tree_files)
        work = self.sdir / "tmp" / f"audit-{os.getpid()}"
        if work.exists():
            gitx.remove_worktree(self.root, work)
        gitx.add_detached(self.root, work, tip)
        try:
            res, why, agent = self.run_role(
                "audit",
                lambda a: prompts.audit(self.pcfg["name"], vision, reqs, tree_summary,
                                        focus=focus, skills_text=audit_skills),
                work, False, None, None, run_id, schema=prompts.AUDIT_SCHEMA, tries=max_calls,
                extra_budget=("audit", run_id),
            )
        finally:
            gitx.remove_worktree(self.root, work)
        if not res:
            self.store.event("audit_failed", reason=why)
            return {"status": "failed", "reason": why, "summary": "", "findings": [], "questions": []}
        st = res.get("structured") or {}
        summary = str(st.get("summary") or "").strip()
        findings = list(st.get("findings") or [])[:8]
        created_qs = []
        if save_questions and findings:
            hours = float(self.ucfg.get("auto_default_hours", 24))
            expiry = now() + hours * 3600
            priority = [f for f in findings if f.get("severity") in ("critical", "high")] or findings[:3]
            for f in priority[:3]:
                title = str(f.get("title") or "").strip()
                fix_goal = str(f.get("fix_goal") or "").strip()
                if not title or not fix_goal:
                    continue
                sev = str(f.get("severity") or "medium").upper()
                cat = str(f.get("category") or "bug")
                loc = f" ({f['file']})" if f.get("file") else ""
                body = {
                    "title": title,
                    "severity": f.get("severity"),
                    "category": cat,
                    "file": f.get("file") or "",
                    "problem": str(f.get("problem") or ""),
                    "recommendation": str(f.get("recommendation") or ""),
                    "fix_goal": fix_goal,
                    "description": f"[{sev}/{cat}] {title}{loc} — {f.get('problem', '')}",
                    "consequence": "Accept queues fix_goal as a new goal; ignoring it dismisses it passively.",
                    "continues": "Nothing changes until you accept.",
                }
                qid = self.ask("audit", body, recommendation=fix_goal, within_mandate=False, reversible=True,
                               once_key=f"audit:{title.lower()}", deadline_override=expiry)
                created_qs.append(qid)
        self.store.event("audited", agent=agent, findings=len(findings), questions=created_qs, focus=focus)
        return {"status": "ok", "agent": agent, "summary": summary, "findings": findings, "questions": created_qs}

    def maybe_auto_ideate(self, trigger: str = "idle") -> None:
        icfg = self.ucfg.get("ideation") or {}
        if not icfg.get("enabled", True) or not self.pcfg.get("ideation_enabled", True):
            return
        due, _rem = self.ideation_due()
        if not due:
            return
        try:
            self.ideate(force=False, automatic=True)
        except Exception as e:
            self.store.event("ideation_skipped", trigger=trigger, reason=str(e))

    # ------------------------------------------------------------------ recovery and the main loop
    def recover(self) -> None:
        timeout = float(self.ucfg["timeouts"]["agent"])
        for op in self.store.interrupted_ops():
            if op["kind"] != "verify":
                self.store.charge(self.chain(op["task"], op["goal"]), seconds=timeout)  # conservative, never refunded
            self.store.op_end(op["key"], "interrupted", {"ok": False, "kind": "interrupted"})
            self.store.event("recovered", op["goal"], op["task"], op=op["key"])
        for g in self.store.goals("planning"):
            if not g.get("trusted_ref"):
                self.store.goal_update(g["id"], status="queued")
                self.store.event("recovered", g["id"], reason="interrupted during planning")
        for t in self.store.tasks():
            if t["status"] == "doing" and t["stage"] == "integrate" and t.get("branch"):
                tip = gitx.try_rev(self.root, t["branch"])
                if tip and gitx.is_ancestor(self.root, tip, gitx.rev(self.root, self.integ)):
                    self.store.task_update(t["id"], status="done", stage="done")
                    self.store.event("task_done", t["goal"], t["id"], commit=tip, recovered=True)

    def lock(self) -> Path:
        """One conductor per project. The lock is taken atomically; a lock left by a dead process is replaced."""
        lock = self.sdir / "lock"
        for _ in range(3):
            try:
                fd = os.open(lock, os.O_CREAT | os.O_EXCL | os.O_WRONLY, 0o644)
                os.write(fd, str(os.getpid()).encode())
                os.close(fd)
                return lock
            except FileExistsError:
                try:
                    pid = int(lock.read_text().strip() or 0)
                except (ValueError, OSError):
                    pid = 0
                alive = False
                if pid:
                    try:
                        os.kill(pid, 0)
                        alive = True
                    except ProcessLookupError:
                        alive = False
                    except PermissionError:
                        alive = True
                if alive and pid != os.getpid():
                    raise Fail(f"another AI Studio run is active for this project (pid {pid}); use aistudio stop")
                lock.unlink(missing_ok=True)
        raise Fail("could not take the project lock")

    def apply_approved_releases(self) -> list:
        """Verify and publish any goals in status 'release_approved' to the release branch."""
        if self.backend == "none":
            raise Fail("no check sandbox is available, so release verification is refused (see: aistudio doctor)")
        lock = self.lock()
        self.engine_check()
        results = []
        try:
            self.ensure_integration_branch()
            for rg in self.store.goals("release_approved"):
                tip = (rg.get("data") or {}).get("release_tip") or gitx.rev(self.root, self.integ)
                v = self.verify_commit(tip, rg, [], flows=True)
                if v["ok"]:
                    st = self.release(rg, tip, v, approved=True)
                    done = self.store.goal(rg["id"])
                    results.append({
                        "goal": rg["id"],
                        "status": (done or {}).get("status", st),
                        "commit": tip[:10],
                        "branch": self.main,
                    })
                else:
                    self.store.goal_update(rg["id"], status="blocked")
                    self.inbox(f"{rg['id']} was approved for release, but {tip[:10]} no longer verifies")
                    results.append({"goal": rg["id"], "status": "blocked", "commit": tip[:10], "branch": self.main})
        finally:
            lock.unlink(missing_ok=True)
        return results

    def ensure_integration_branch(self) -> None:
        if not gitx.branch_exists(self.root, self.integ):
            base = gitx.try_rev(self.root, f"refs/heads/{self.main}") or gitx.rev(self.root, "HEAD")
            gitx.git(["branch", self.integ, base], self.root)

    def run(self, max_hours: float | None = None, forever: bool = False, negotiate_roles: bool = False,
            parallel: int | None = None) -> int:
        if self.backend == "none":
            raise Fail("no check sandbox is available, so unattended runs are refused (see: aistudio doctor)")
        if not any((self.ucfg.get("mandate") or {}).get(a) for a in ("claude", "codex", "gemini")):
            raise Fail("no agent has an accepted mandate yet; read and decide D1 to D3 with: aistudio mandate show")
        self.forever = forever
        self.negotiate_roles_flag = bool(negotiate_roles)
        max_parallel = max(1, min(4, int(parallel if parallel is not None else self.limits.get("max_parallel", 3))))
        self.deadline = time.monotonic() + max_hours * 3600 if max_hours else None
        (self.sdir / "STOP").unlink(missing_ok=True)
        lock = self.lock()
        self.engine_check()
        try:
            self.ensure_integration_branch()
            self.recover()
            self.store.event("run_start", backend=self.backend)
            while True:
                self.check_stop()
                self.apply_defaults()
                for rg in self.store.goals("release_approved"):
                    tip = (rg.get("data") or {}).get("release_tip") or gitx.rev(self.root, self.integ)
                    v = self.verify_commit(tip, rg, [], flows=True)
                    if v["ok"]:
                        self.release(rg, tip, v, approved=True)
                    else:
                        self.store.goal_update(rg["id"], status="blocked")
                        self.inbox(f"{rg['id']} was approved for release, but {tip[:10]} no longer verifies")
                g = next(iter(self.store.goals("active")), None)
                if g is None:
                    q = next(iter(self.store.goals("queued")), None)
                    if q is None:
                        self.maybe_auto_ideate(trigger="empty_queue")
                        if self.forever and self.idle_wait("new goals"):
                            continue
                        self.say("no queued goals: the team is idle")
                        return 0
                    if not self.baseline_gate():
                        if self.forever and self.idle_wait("an answer about the starting point"):
                            continue
                        return 3
                    if not self.store.goal_claim_for_planning(q["id"]):
                        continue
                    self.ensure_budgets(q["id"])
                    err = self.plan_goal(q)
                    if err:
                        self.store.goal_update(q["id"], status="blocked")
                        self.inbox(f"{q['id']} could not be planned: {err}")
                        continue
                    continue
                batch = self.next_tasks(g, max_parallel)
                if not batch:
                    open_tasks = [x for x in self.store.tasks(g["id"]) if x["status"] not in ("done", "replaced")]
                    if open_tasks:
                        waiting = [x for x in open_tasks if x["status"] in ("todo", "doing")]
                        if not waiting:
                            self.store.goal_update(g["id"], status="blocked")
                            self.inbox(f"{g['id']} is blocked: " + "; ".join(f"{x['id']} {x['reason']}" for x in open_tasks))
                            continue
                        self.say("every runnable task is waiting: " + "; ".join(
                            f"{x['id']} {x.get('reason') or ''}" for x in waiting))
                        if self.forever and self.idle_wait("answers"):
                            continue
                        return 3
                    st = self.finish_goal(g)
                    if st == "waiting":
                        if self.forever and self.idle_wait("answers or agent capacity"):
                            continue
                        return 3
                    continue
                if len(batch) == 1:
                    results = [(batch[0], self.process(batch[0], g))]
                else:
                    self.say(f"{g['id']} running {len(batch)} independent tasks in parallel: "
                             + ", ".join(x["id"] for x in batch))
                    results = []
                    stop_exc = None
                    with concurrent.futures.ThreadPoolExecutor(max_workers=len(batch)) as pool:
                        futs = {pool.submit(self.process, dict(x), dict(g)): x for x in batch}
                        for fut in concurrent.futures.as_completed(futs):
                            task_item = futs[fut]
                            try:
                                results.append((task_item, fut.result()))
                            except Stop as e:
                                stop_exc = e
                    if stop_exc is not None:
                        raise stop_exc
                self._idle_what = None
                all_waiting = True
                for task_item, st in results:
                    if st == "waiting":
                        self.skip.add(task_item["id"])
                    else:
                        all_waiting = False
                if all_waiting:
                    if self.next_task(g) is not None:
                        continue
                    _a, until, _r = self.pick("build")
                    if until and self.wait_for(until, "agent capacity"):
                        self.skip.clear()
                        continue
                    if self.forever and self.idle_wait("answers or agent capacity"):
                        self.skip.clear()
                        continue
                    return 3
        except Stop as e:
            self.say(f"stopped: {e}")
            self.store.event("run_stop", reason=str(e))
            return 0
        finally:
            lock.unlink(missing_ok=True)
