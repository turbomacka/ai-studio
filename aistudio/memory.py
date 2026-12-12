"""The organisational memory, in four separate parts.

1. Observations   recorded automatically in the user-level ledger (assumptions, review blockers, incidents, ...).
                  They are evidence for people and for the team's own improvement goals. They never enter a prompt.
2. Run data       objective numbers from the ledger: every agent call and every finished task.
3. Patterns       verified reusable patterns, shipped with the engine in memory/patterns/. Each one names where it
                  came from and how it was verified, and passes the secret and personal-data check in the test suite.
4. Rules          the binding working rules: prompts.RULES, the AGENTS.md block and the security policy. They change
                  only through a new engine release, which runs the regression suite, and a policy change also needs
                  the product owner's approval at activation.
"""
from __future__ import annotations

import json
import os
import re
from pathlib import Path

from . import gitx, policy
from .common import home, out, read_json, secret_hits
from .store import Ledger

PATTERN_KEYS = ("id", "title", "provenance", "verified", "sensitivity_checked")
PERSONAL = [re.compile(r"[\w.+-]+@[\w-]+\.[\w.]+"), re.compile(r"/home/[a-z_][\w-]*/"), re.compile(r"\b\d{6}-?\d{4}\b")]
SKILL_ROLES = {"plan", "plan_review", "build", "test", "review", "product", "ideate", "audit"}
SKILL_ID_RX = re.compile(r"^[a-z0-9][a-z0-9_-]{1,63}$")
MAX_SKILL_CHARS = 5000
MAX_SKILL_WORDS = 800
MAX_TOTAL_SKILL_CHARS = 10000
MAX_TOTAL_SKILL_WORDS = 1500
MAX_PLANNER_SKILLS = 3


def patterns_dir() -> Path:
    from .install import engine_folder
    return engine_folder() / "memory" / "patterns"


def parse_pattern(text: str) -> tuple:
    """(header dict, body). The header sits between two lines of three dashes."""
    head, body = {}, text
    if text.startswith("---\n") or text.startswith("---\r\n"):
        norm = text.replace("\r\n", "\n")
        end = norm.find("\n---", 4)
        if end > 0:
            cur_list = None
            for line in norm[4:end].splitlines():
                stripped = line.strip()
                if not stripped:
                    continue
                if stripped.startswith("- ") and cur_list is not None:
                    item = stripped[2:].strip().strip("\"'")
                    if item:
                        head[cur_list].append(item)
                    continue
                k, sep, v = line.partition(":")
                if sep:
                    key = k.strip()
                    val = v.strip()
                    if val == "":
                        head[key] = []
                        cur_list = key
                    elif val.startswith("[") and val.endswith("]"):
                        inner = val[1:-1].strip()
                        head[key] = [x.strip().strip("\"'") for x in inner.split(",") if x.strip().strip("\"'")] if inner else []
                        cur_list = None
                    else:
                        head[key] = val.strip("\"'")
                        cur_list = None
            body = norm[end + 4:].lstrip("\n")
    return head, body


def _as_list(val) -> list:
    if isinstance(val, list):
        return [str(x).strip() for x in val if str(x).strip()]
    if isinstance(val, str) and val.strip():
        return [x.strip() for x in val.split(",") if x.strip()]
    return []


def parse_skill(text: str, source: str = "<skill>") -> tuple:
    """Parse and strictly validate a skill markdown file. Returns (skill_dict or None, error or None)."""
    head, body = parse_pattern(text)
    sid = head.get("id")
    if not isinstance(sid, str) or not SKILL_ID_RX.match(sid):
        return None, f"{source}: invalid or missing skill id"
    roles = _as_list(head.get("roles"))
    if not roles or any(r not in SKILL_ROLES for r in roles):
        return None, f"{source}: invalid or missing roles ({roles})"
    paths = _as_list(head.get("paths"))
    summary = head.get("summary")
    if not isinstance(summary, str) or not summary.strip():
        return None, f"{source}: missing summary"
    body = body.strip()
    if not body:
        return None, f"{source}: empty skill body"
    if secret_hits(text):
        return None, f"{source}: contains something that looks like a credential"
    words = len(body.split())
    if len(body) > MAX_SKILL_CHARS or words > MAX_SKILL_WORDS:
        return None, f"{source}: skill exceeds size cap ({len(body)} chars, {words} words)"
    return {
        "id": sid,
        "roles": roles,
        "paths": paths,
        "summary": summary.strip()[:240],
        "body": body,
        "chars": len(body),
        "words": words,
        "source": source,
    }, None


def load_skills(root: Path | None = None, trusted_ref: str | None = None) -> tuple:
    """Load validated skills from trusted sources only: engine memory/patterns/ and project .ai/skills/ at trusted_ref.

    Project skills override engine skills with the same id. Raw observations never enter this loader.
    Returns (skills_by_id, warnings).
    """
    skills, warnings = {}, []
    d = patterns_dir()
    if d.is_dir():
        for f in sorted(d.glob("*.md")):
            if f.name.lower() == "readme.md":
                continue
            text = f.read_text(encoding="utf-8", errors="replace")
            head, _ = parse_pattern(text)
            if "roles" not in head and "summary" not in head:
                continue  # a verified pattern without skill metadata
            sk, err = parse_skill(text, f"engine:{f.name}")
            if err:
                warnings.append(err)
            else:
                skills[sk["id"]] = sk
    if root and trusted_ref:
        try:
            tree = gitx.ls_tree(root, trusted_ref)
        except Exception as e:
            warnings.append(f"could not read .ai/skills from {trusted_ref[:10]}: {e}")
            tree = []
        for p in sorted(x for x in tree if x.startswith(".ai/skills/") and x.endswith(".md")
                        and not x.lower().endswith("/readme.md")):
            raw = gitx.show(root, trusted_ref, p)
            if raw is None:
                continue
            sk, err = parse_skill(raw.decode("utf-8", "replace"), f"project:{p}")
            if err:
                warnings.append(err)
            else:
                skills[sk["id"]] = sk  # project skill takes precedence over engine skill with the same id
    return skills, warnings


def _path_matches_skill(path: str, patterns: list) -> bool:
    if not patterns:
        return False
    norm = path.replace("\\", "/").lstrip("./")
    base = os.path.basename(norm)
    for pat in patterns:
        if policy.match(norm, [pat]):
            return True
        if "/" not in pat and policy.match(base, [pat]):
            return True
    return False


def skill_catalog(skills: dict) -> str:
    """Compact id + summary listing for the planner (low token cost)."""
    if not skills:
        return ""
    return "\n".join(f"- {sid}: {sk['summary']} (roles: {', '.join(sk['roles'])})"
                     for sid, sk in sorted(skills.items()))


def select_skills(skills: dict, role: str, paths=(), requested_ids=(),
                  max_requested: int = MAX_PLANNER_SKILLS) -> tuple:
    """Select skills deterministically (by role+paths) plus up to max_requested planner-whitelisted IDs.

    Enforces cumulative MAX_TOTAL_SKILL_CHARS and MAX_TOTAL_SKILL_WORDS. Returns (selected_list, warnings).
    """
    warnings, candidates = [], []
    seen = set()
    # 1. Deterministic selection by role and path match
    for sid in sorted(skills):
        sk = skills[sid]
        if role not in sk["roles"]:
            continue
        if paths and any(_path_matches_skill(p, sk["paths"]) for p in paths):
            candidates.append(sk)
            seen.add(sid)
    # 2. Planner-requested whitelisted IDs (capped)
    req_list = [str(x).strip() for x in (requested_ids or []) if str(x).strip()]
    if len(req_list) > max_requested:
        warnings.append(f"planner requested {len(req_list)} skills; capped at {max_requested}")
        req_list = req_list[:max_requested]
    for sid in req_list:
        if sid in seen:
            continue
        sk = skills.get(sid)
        if sk is None:
            warnings.append(f"unknown skill id {sid!r} ignored")
            continue
        if role not in sk["roles"]:
            continue
        candidates.append(sk)
        seen.add(sid)
    # 3. Enforce cumulative total budget
    selected, total_chars, total_words = [], 0, 0
    for sk in candidates:
        if total_chars + sk["chars"] > MAX_TOTAL_SKILL_CHARS or total_words + sk["words"] > MAX_TOTAL_SKILL_WORDS:
            warnings.append(f"skill {sk['id']} skipped: total skill size cap reached")
            continue
        selected.append(sk)
        total_chars += sk["chars"]
        total_words += sk["words"]
    return selected, warnings


def format_skills_section(selected: list) -> str:
    if not selected:
        return ""
    blocks = ["Active skills (trusted reference — follow these standards):"]
    for sk in selected:
        blocks.append(f"--- skill: {sk['id']} ({sk['source']}) ---\n{sk['body']}\n--- end skill: {sk['id']} ---")
    return "\n\n".join(blocks)


def check_pattern(path: Path) -> list:
    """Problems that keep a pattern out of the verified set."""
    text = path.read_text(encoding="utf-8", errors="replace")
    head, _body = parse_pattern(text)
    problems = [f"missing {k}" for k in PATTERN_KEYS if not head.get(k)]
    if head.get("sensitivity_checked", "").lower() not in ("", "yes"):
        problems.append("sensitivity_checked must be yes")
    if secret_hits(text):
        problems.append("contains something that looks like a credential")
    if any(rx.search(text) for rx in PERSONAL):
        problems.append("contains an e-mail address, a home path or a personal number")
    return problems


def patterns() -> list:
    d = patterns_dir()
    found = []
    for f in sorted(d.glob("*.md")) if d.is_dir() else []:
        if f.name.lower() == "readme.md":
            continue
        head, _ = parse_pattern(f.read_text(encoding="utf-8", errors="replace"))
        found.append({"file": f.name, "id": head.get("id"), "title": head.get("title"), "problems": check_pattern(f)})
    return found


def stats(ledger: Ledger) -> dict:
    con = ledger.con
    calls = [dict(r) for r in con.execute(
        "SELECT agent, role, COUNT(*) AS calls, SUM(ok) AS ok, ROUND(AVG(seconds), 1) AS avg_seconds, "
        "SUM(CASE WHEN tokens_reported=1 THEN COALESCE(input_tokens,0)+COALESCE(output_tokens,0) END) "
        "AS reported_tokens FROM usage GROUP BY agent, role ORDER BY agent, role")]
    tasks = [dict(r) for r in con.execute(
        "SELECT tier, status, COUNT(*) AS tasks, ROUND(AVG(attempts), 2) AS avg_attempts, "
        "ROUND(AVG(review_rounds), 2) AS avg_review_rounds, ROUND(AVG(calls), 1) AS avg_calls "
        "FROM outcomes GROUP BY tier, status ORDER BY tier, status")]
    obs = [dict(r) for r in con.execute("SELECT kind, COUNT(*) AS n FROM observations GROUP BY kind ORDER BY n DESC")]
    return {"calls": calls, "tasks": tasks, "observations": obs}


def rules_text() -> str:
    from . import prompts
    from .project import AGENTS_BLOCK
    m = read_json(home() / "engines" / "current" / "MANIFEST.json", None) or {}
    return "\n".join([f"engine {m.get('version', 'source')}, policy {str(m.get('policy_sha', '-'))[:12]}", "",
                      "Rules in every agent prompt", prompts.RULES.strip(), "", "Block in AGENTS.md",
                      AGENTS_BLOCK.strip()])


def command(action: str, as_json: bool = False, limit: int = 30) -> int:
    ledger = Ledger(home() / "ledger.db")
    if action == "stats":
        data = stats(ledger)
        if as_json:
            out(json.dumps(data, indent=2))
            return 0
        out("Agent calls (seconds are measured; tokens only where the CLI reported them)")
        for r in data["calls"]:
            out(f"  {r['agent']:<7} {r['role']:<14} {r['calls']:>5} calls  {r['ok'] or 0:>5} ok  "
                f"{r['avg_seconds'] or 0:>7} s avg  tokens {r['reported_tokens'] if r['reported_tokens'] else '-'}")
        out("Finished tasks")
        for r in data["tasks"]:
            out(f"  {r['tier'] or '-':<13} {r['status']:<8} {r['tasks']:>4} tasks  attempts {r['avg_attempts']}  "
                f"review rounds {r['avg_review_rounds']}  calls {r['avg_calls']}")
        out("Observations by kind")
        for r in data["observations"]:
            out(f"  {r['kind']:<22} {r['n']}")
        return 0
    if action == "observations":
        rows = ledger.observations(limit)
        if as_json:
            out(json.dumps(rows, indent=2, ensure_ascii=False))
        else:
            for r in rows:
                out(f"{r['id']:>5} {r['kind']:<20} {r['goal'] or '-':<6} {r['task'] or '-':<6} {r['text'][:110]}")
        return 0
    if action == "patterns":
        found = patterns()
        if not found:
            out(f"no verified patterns yet ({patterns_dir()})")
        for p in found:
            out(f"{p['id'] or p['file']:<8} {'verified' if not p['problems'] else 'REJECTED: ' + '; '.join(p['problems'])}"
                f"  {p['title'] or ''}")
        return 0 if all(not p["problems"] for p in found) else 1
    if action == "rules":
        out(rules_text())
        return 0
    raise ValueError(action)
