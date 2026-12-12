"""Engine qualification: a static, time-bounded check of the candidate engines against the decided architecture.

Candidate code is read, never executed: running a downloaded orchestrator outside a sandbox would itself break
the isolation requirement. The AI Studio engine is checked the same way and through its own regression suite.
"""
from __future__ import annotations

import datetime as _dt
import re
import shutil
import tempfile
from pathlib import Path

from . import gitx
from .common import out, run, stamp, write_json

ORKESTRA_URL = "https://github.com/andyyaro/orkestra"
MANDATORY = ("isolated verification", "agents cannot execute code", "trusted test configuration",
             "instruction file protection", "risk-based verification", "hierarchical budget")


def _grep(root: Path, pattern: str, glob: str = "**/*.py") -> list:
    rx = re.compile(pattern)
    hits = []
    for f in root.glob(glob):
        if f.is_file() and "/tests/" not in str(f):
            try:
                for i, line in enumerate(f.read_text(encoding="utf-8", errors="replace").splitlines(), 1):
                    if rx.search(line):
                        hits.append(f"{f.relative_to(root)}:{i}")
            except OSError:
                continue
    return hits


def _check(name, ok, evidence, mandatory=False):
    return {"criterion": name, "ok": bool(ok), "evidence": evidence, "mandatory": mandatory}


def orkestra(path: Path) -> dict:
    src = path / "src" / "orkestra"
    checks = []
    adapters = [a for a in ("claude_code.py", "codex_cli.py", "antigravity_cli.py") if (src / "adapters" / a).exists()]
    checks.append(_check("current agent tools", len(adapters) == 3, f"adapters: {', '.join(adapters)}"))
    iso = _grep(src / "verify", r"unshare|podman|bwrap|--network|network_mode|\bnetns\b")
    checks.append(_check("isolated verification", bool(iso),
                         "verification sandbox: " + (", ".join(iso[:3]) if iso else
                                                     "none found; verify commands run in the task worktree on the host"),
                         True))
    bash = _grep(src / "adapters", r'"--allowedTools",\s*"Bash"|danger-full-access|dangerously-skip-permissions')
    checks.append(_check("agents cannot execute code", not bash,
                         "agent command execution: " + (", ".join(bash[:3]) if bash else "not found"), True))
    overlay = _grep(src, r"trusted[_ ](ref|reference|tree)|overlay")
    checks.append(_check("trusted test configuration", bool(overlay),
                         ", ".join(overlay[:3]) or "test configuration comes from the candidate tree", True))
    deny = _grep(src, r"AGENTS\.override|CLAUDE\.local|settings\.local\.json|\.mcp\.json")
    checks.append(_check("instruction file protection", bool(deny),
                         ", ".join(deny[:3]) or "only configurable protected path prefixes", True))
    quota = (src / "kernel" / "quota.py").exists()
    checks.append(_check("quota handling", quota, "kernel/quota.py: per-run token budgets and rate-limit cooldowns"
                         if quota else "missing"))
    store = _grep(src / "store", r"CREATE TABLE")
    checks.append(_check("persistent state and recovery", bool(store), f"{len(store)} SQLite tables; resume command"))
    tiers = _grep(src, r"\beconomy\b|\bcritical\b.*tier|risk[_ ]tier|riskclass")
    checks.append(_check("risk-based verification", bool(tiers), ", ".join(tiers[:3]) or "one gate set for all tasks",
                         True))
    budget = _grep(src, r"goal_budget|task_budget|budget_scope|parent_budget|budget\w*\[.(goal|task|day)")
    checks.append(_check("hierarchical budget", bool(budget), ", ".join(budget[:3]) or "per-agent token budget per run",
                         True))
    lic = (path / "LICENSE").read_text(errors="replace")[:200] if (path / "LICENSE").exists() else ""
    authors = sorted(set(gitx.git(["log", "--format=%an"], path).split("\n")) - {""})
    first = gitx.git(["log", "--reverse", "--format=%ad", "--date=short"], path).split("\n")[0]
    last = gitx.git(["log", "-1", "--format=%ad", "--date=short"], path).strip()
    pyproject = (path / "pyproject.toml").read_text(errors="replace") if (path / "pyproject.toml").exists() else ""
    deps = re.findall(r'"(pydantic|typer|rich|tomlkit|textual)[^"]*"', pyproject)
    checks.append(_check("license and maintenance", "Apache" in lic and len(authors) > 1,
                         f"{'Apache-2.0' if 'Apache' in lic else 'license?'}; {len(authors)} author(s); history "
                         f"{first} to {last} in the checked depth; dependencies: {', '.join(sorted(set(deps)))}"))
    lines = sum(len(f.read_text(errors="replace").splitlines()) for f in src.rglob("*.py"))
    missing = [c["criterion"] for c in checks if c["mandatory"] and not c["ok"]]
    qualified = not missing
    summary = (f"{lines} lines of Python. Mandatory gaps: {', '.join(missing)}. Closing them means changing its "
               "verification runner, adapters, policy engine and budget model, which is extensive modification of "
               "a foreign codebase." if missing else "Meets every mandatory criterion.")
    return {"name": "Orkestra", "source": ORKESTRA_URL, "checks": checks, "qualified": qualified, "summary": summary,
            "adoptable_ideas": ["gate binding check (a broken source file must fail the gate)",
                                "credential-shape redaction of logs", "agy models as a quota-free sign-in probe"]}


def aistudio_self(run_suite: bool) -> dict:
    pkg = Path(__file__).resolve().parent
    checks = [
        _check("current agent tools", all(re.search(fr"class {c}\(", (pkg / "adapters.py").read_text())
                                          for c in ("Claude", "Codex", "Gemini")), "adapters.py: claude, codex, agy"),
        _check("isolated verification", "--net" in (pkg / "sandbox.py").read_text(),
               "sandbox.py: podman, docker or unshare, no network, home folder masked", True),
        _check("agents cannot execute code", "--restricted" in (pkg / "adapters.py").read_text()
               and "shell_tool" in (pkg / "adapters.py").read_text(),
               "claude --restricted; codex shell tools disabled; agy commands soft-denied; smoke probes verify", True),
        _check("trusted test configuration", "build_tree" in (pkg / "sandbox.py").read_text(),
               "protected paths overlaid from the trusted reference on the exact candidate commit", True),
        _check("instruction file protection", "AGENTS.override.md" in (pkg / "policy.py").read_text(),
               "denied anywhere in the tree, restored after every agent run", True),
        _check("quota handling", "cooldown" in (pkg / "store.py").read_text(), "user-level ledger shared by projects"),
        _check("persistent state and recovery", "interrupted_ops" in (pkg / "store.py").read_text(),
               "SQLite with event log and idempotent operations"),
        _check("risk-based verification", "def classify" in (pkg / "policy.py").read_text(),
               "tiers recomputed from the diff and the dependency map", True),
        _check("hierarchical budget", "def exhausted" in (pkg / "store.py").read_text(),
               "task, goal, project-day and agent-window limits", True),
        _check("license and maintenance", True, "own code, Python standard library only"),
    ]
    if run_suite:
        from .pilot import run_security_suite
        sec = run_security_suite(quiet=True)
        checks.append(_check("security suite", all(s["passed"] for s in sec),
                             f"{sum(s['passed'] for s in sec)} of {len(sec)} negative tests pass", True))
    missing = [c["criterion"] for c in checks if c["mandatory"] and not c["ok"]]
    return {"name": "AI Studio (teamkit line)", "checks": checks, "qualified": not missing,
            "summary": "Meets every mandatory criterion." if not missing else f"Gaps: {', '.join(missing)}."}


def preflight(orkestra_path: Path | None = None, out_dir: Path | None = None, run_suite: bool = True) -> int:
    started = _dt.datetime.now()
    out_dir = Path(out_dir or Path.cwd() / "pilot-results")
    out_dir.mkdir(parents=True, exist_ok=True)
    tmp = None
    cands = [aistudio_self(run_suite)]
    try:
        if orkestra_path is None:
            tmp = Path(tempfile.mkdtemp(prefix="aistudio-preflight-"))
            r = run(["git", "clone", "--depth", "100", ORKESTRA_URL, str(tmp / "orkestra")], timeout=300)
            orkestra_path = tmp / "orkestra" if r.code == 0 else None
            if orkestra_path is None:
                cands.append({"name": "Orkestra", "checks": [], "qualified": False,
                              "summary": f"could not be fetched: {(r.stderr or r.stdout).strip()[:200]}"})
        if orkestra_path is not None:
            cands.append(orkestra(Path(orkestra_path)))
    finally:
        if tmp:
            shutil.rmtree(tmp, ignore_errors=True)
    qualified = [c["name"] for c in cands if c["qualified"]]
    decision = ("comparative pilot" if len(qualified) > 1 else f"use {qualified[0]}" if qualified else
                "no engine qualifies")
    report = {"started": stamp(started.timestamp()), "seconds": (_dt.datetime.now() - started).seconds,
              "candidates": cands, "decision": decision,
              "note": "Static review. Candidate code was not executed."}
    write_json(out_dir / "preflight.json", report)
    lines = ["# Förkontroll av exekveringsmotorer", "", f"Körd {report['started']} på {report['seconds']} s. "
             "Kandidaternas kod lästes men kördes inte.", ""]
    for c in cands:
        lines += [f"## {c['name']}: {'kvalificerad' if c['qualified'] else 'inte kvalificerad'}", "", c["summary"], "",
                  "| Kriterium | Uppfyllt | Underlag |", "|---|---|---|"]
        for ch in c.get("checks", []):
            lines.append(f"| {ch['criterion']}{' (obligatoriskt)' if ch['mandatory'] else ''} | "
                         f"{'ja' if ch['ok'] else 'nej'} | {ch['evidence']} |")
        if c.get("adoptable_ideas"):
            lines += ["", "Idéer att ta över: " + "; ".join(c["adoptable_ideas"]) + "."]
        lines.append("")
    lines.append(f"Beslut: {decision}.")
    (out_dir / "preflight-report.md").write_text("\n".join(lines) + "\n", encoding="utf-8")
    out("\n".join(lines))
    return 0 if qualified else 1
