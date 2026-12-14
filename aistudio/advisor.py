"""Read-only project guidance (next/guide) and interactive advisor chat (chat/ask).

Designed as clean, UI-agnostic functions so both the CLI and any future local web UI
can call guide_project(), preview_hints(), build_chat_context() and chat_turn() directly.
"""
from __future__ import annotations

import json
import shlex
import sqlite3
import subprocess
import tempfile
from contextlib import closing
from pathlib import Path

from . import adapters, gitx, prompts, sandbox
from .common import VERSION, Fail, home, now, out, redact
from .config import load_project, load_user
from .conductor import is_running, open_ledger, open_store, state_dir
from . import service

AISTUDIO_GUIDE_TEXT = f"""AI Studio {VERSION} — Snabbreferens och säkerhetsmodell
======================================================
Vad AI Studio är:
- En lokal, deterministisk orkestreringsmotor i Python (utan externa beroenden, körs via `python3 -I`).
- Låter Claude Code (`claude`), OpenAI Codex (`codex`), Google Antigravity / Gemini (`agy`) samt valfri
  experimentell lokal OpenAI-kompatibel modell (Ollama / LM Studio) samarbeta som ett utvecklingsteam på
  användarens egna abonnemang (inga moln-API-nycklar eller automatisk API-debitering).
- Agenter får ALDRIG köra skalkommandon, Docker eller webbläsare. All kodexekvering, testning och
  Playwright-kontroll sker i en separat, isolerad, nätverkslös kontrollsandlåda (Podman/Docker med Node 22
  och synkad Node + Python Playwright i `localhost/aistudio-check-ui:0.1`).
- Sandlådan kastar sin temporära arbetsmapp efter varje körning — agenter kan alltså aldrig själva köra
  appen och committa skärmdumpar, körutfall eller bevisfiler i git.
- Skyddade filer (`.ai/**`, `.github/**`, `AGENTS.md`, `CLAUDE.md`, `tests/golden/`, testkonfig) och
  motorns `MANIFEST.json` är låsta för agenterna (fail-closed). Produktägaren kan redigera Vision, Krav
  och känsliga filer direkt i Web UI via knappen **Projektpärm** (som sparar och låser ny baslinje).
- Råa observationer i organisationsminnet (`ledger.db`) injiceras aldrig i prompter.

Webbgränssnitt, förhandsvisning och mobilåtkomst:
- `aistudio ui [--port 8765] [--allow-host <dator>.ts.net]`:
  Startar det lokala webbgränssnittet (binder alltid enbart till `127.0.0.1`). Innehåller Översikt med
  live-animering, "Just nu"-rad och Live-resonemang (SSE), Inkorg för beslut/releaser, Team (roller,
  modellprofiler & ansträngningsnivå `low`/`medium`/`high`, lokal modell), Rådgivare, Projektpärm,
  skrivskyddad kod-diff per uppgift, GitHub-synk/PR och **Mobilåtkomst** via Tailscale + valfria ntfy-notiser.
- **Provkör appen** (1-klicks förhandsvisning på `/preview/<projekt-id>/`, fungerar på både dator och mobil):
  * Statiska webbappar (`index.html` i rot/`dist`/`public`) serveras direkt.
  * Dynamiska backend-appar med `product_check.ui` i `.ai/project.json` startas isolerat i Podman och
    reverse-proxas på samma port (med path-låst CSP och omskrivna cookies). Observera att `product_check.ui.start`
    ofta startar appen med en testdubblett (t.ex. `DEMO_MODEL_DOUBLE=1`) om inget annat konfigurerats.

Viktigaste CLI-kommandona:
- `aistudio spark <mapp> "<idé>" [--ui] [--run]` (alias: `new`): nytt projekt från en prompt.
- `aistudio evolve --project <mapp> "<nästa funktion>" [--hours 2]` (alias: `grow`): nytt mål + starta.
- `aistudio audit --project <mapp> [--focus security|ux|...]` (alias: `inspect`): skrivskyddad granskning.
- `aistudio ideate --project <mapp> [--force]`: skrivskyddad idémotor (2-3 förslag i Inkorgen).
- `aistudio run --project <mapp> [--hours 2] [--forever]`: kör teamet på köade mål.
- `aistudio next [--project <mapp>]` / `aistudio status [--project <mapp>]` / `aistudio stop [--project <mapp>]`.
- `aistudio answer <Q-id> --accept --project <mapp>`: godkänn release till `main` eller köa idéförslag.
- `aistudio roles show | set | mode | negotiate | model | reset [--project <mapp>]`.
- `aistudio github status | connect | sync | push | pr --project <mapp>`.
- `aistudio doctor` / `aistudio smoke` / `aistudio mandate show | accept | revoke`.

Grenar och release:
- Teamet bygger, testar och granskar på integrationsgrenen (`dev`).
- När målet passerat verifiering + oberoende produktkontroll (inkl. Playwright vid `product_check.ui`):
  * Om mandat `D6` (`release`) är `open`: väntar en release-fråga i Inkorgen på användarens godkännande.
  * Om `D6` är `accepted`: publiceras verifierad kod automatiskt till `main`.
"""


def _find_project(path: Path | None) -> tuple[Path | None, dict | None]:
    """Return (git_root, project_cfg) if inside a git repo (cfg may be None if no .ai/)."""
    if path is None:
        return None, None
    try:
        root = gitx.toplevel(path.expanduser().resolve())
    except Fail:
        return None, None
    return root, load_project(root)


def _count_dirty_files(root: Path | None) -> int:
    """Safely count uncommitted changes without touching .git/index or leaking any filenames."""
    if root is None or not (root / ".git").exists():
        return 0
    try:
        cp = subprocess.run(
            ["git", "-c", "core.fsmonitor=", "-c", "core.hooksPath=/dev/null",
             "--no-optional-locks", "status", "--porcelain"],
            cwd=str(root),
            capture_output=True,
            text=True,
            timeout=3,
            check=False,
        )
    except (OSError, subprocess.SubprocessError):
        return 0
    if cp.returncode != 0:
        return 0
    return sum(1 for ln in cp.stdout.splitlines() if ln.strip())


def preview_hints(root: Path, pcfg: dict | None = None) -> dict | None:
    """Detect the simplest safe local command to preview or run the project."""
    qroot = shlex.quote(str(root))
    if (root / "index.html").is_file():
        return {
            "kind": "web",
            "command": f"cd {qroot} && python3 -m http.server 8000",
            "url": "http://localhost:8000",
            "note": "Starta lokal webbserver och öppna http://localhost:8000 i webbläsaren (ladda om med Ctrl+Shift+R om sidan redan var öppen).",
        }
    pkg = root / "package.json"
    if pkg.is_file():
        try:
            scripts = json.loads(pkg.read_text(encoding="utf-8")).get("scripts") or {}
        except (OSError, ValueError):
            scripts = {}
        for key in ("dev", "start", "preview"):
            if key in scripts:
                return {
                    "kind": "node",
                    "command": f"cd {qroot} && npm run {key}",
                    "url": "",
                    "note": f"Starta projektet med npm-skriptet `{key}`.",
                }
    verify = (pcfg or {}).get("verify") or []
    if verify:
        return {
            "kind": "verify",
            "command": f"cd {qroot} && {verify[0]}",
            "url": "",
            "note": "Kör projektets verifieringskommando lokalt.",
        }
    return None


def _env_readiness() -> dict:
    ucfg = load_user()
    ledger = open_ledger()
    backend, detail = sandbox.detect()
    mandate = ucfg.get("mandate") or {}
    exceptions = ucfg.get("security_exceptions") or {}
    agents = {}
    cleared = []
    for name in ("claude", "codex", "gemini"):
        cap = ledger.capability(name) or {}
        has_mandate = bool(mandate.get(name))
        ok = bool(cap.get("unattended")) or name in exceptions
        agents[name] = {
            "installed": bool(cap.get("installed")),
            "unattended": ok,
            "mandate": has_mandate,
            "version": cap.get("version") or "",
        }
        if has_mandate and ok:
            cleared.append(name)
    return {
        "sandbox_backend": backend,
        "sandbox_detail": detail,
        "agents": agents,
        "cleared_agents": cleared,
        "auto_release": bool(mandate.get("release")),
    }


def guide_project(path: Path | None = None) -> dict:
    """Inspect environment and optional project state, returning concrete plain-language next steps."""
    env = _env_readiness()
    root = path.expanduser().resolve() if path is not None else None
    cfg = load_project(root) if root is not None else None
    if not cfg:
        root, cfg = _find_project(path)
    items: list[dict] = []

    if env["sandbox_backend"] == "none":
        items.append({
            "priority": 1,
            "label": "Kontrollsandlåda saknas",
            "detail": env["sandbox_detail"],
            "command": "aistudio doctor",
        })
    if not any(v["mandate"] for v in env["agents"].values()):
        items.append({
            "priority": 1,
            "label": "Godkänn minst en agent (D1-D3)",
            "detail": "Tystnad ger aldrig mandat i AI Studio.",
            "command": "aistudio mandate show",
        })
    elif not env["cleared_agents"]:
        items.append({
            "priority": 1,
            "label": "Kör rök- och isoleringsprov på agenterna",
            "detail": "Ingen agent är ännu godkänd för obevakad drift.",
            "command": "aistudio smoke",
        })

    if not root or not cfg:
        reg = [str(p) for p in service.registered()]
        if root and not cfg:
            summary = f"Mappen {root} är ett git-repo utan AI Studio-lager (.ai/)."
            items.append({
                "priority": 2,
                "label": "Granska projektet skrivskyddat",
                "detail": "Få en säkerhets-, bugg- och UX-genomgång utan att ändra någon fil.",
                "command": f"aistudio audit --project {shlex.quote(str(root))}",
            })
            items.append({
                "priority": 3,
                "label": "Koppla in AI Studio och börja bygga vidare",
                "detail": "Initierar .ai/ och lägger in ett första mål.",
                "command": f'aistudio evolve --project {shlex.quote(str(root))} "Beskriv vad du vill bygga"',
            })
            items.append({
                "priority": 4,
                "label": "Diskutera koden med rådgivaren",
                "detail": "Skrivskyddad chatt om koden eller AI Studio.",
                "command": f"aistudio chat --project {shlex.quote(str(root))}",
            })
        else:
            summary = f"Inget aktivt projekt i nuvarande mapp. Redo agenter: {', '.join(env['cleared_agents']) or 'inga'}."
            items.append({
                "priority": 2,
                "label": "Starta ett nytt projekt från en prompt",
                "detail": "Skapar repo, tester, Playwright-UI (--ui) och köar G-001.",
                "command": 'aistudio spark ~/projekt/min-app "Beskriv vad du vill bygga" --ui',
            })
            items.append({
                "priority": 3,
                "label": "Fråga AI Studio-rådgivaren",
                "detail": "Ställ frågor om kommandon, arkitektur eller idéer.",
                "command": "aistudio chat",
            })
        return {
            "has_project": False,
            "root": str(root) if root else "",
            "env": env,
            "registered_projects": reg,
            "summary": summary,
            "items": items,
            "preview": None,
        }

    store = open_store(cfg["id"])
    running = is_running(cfg["id"])
    goals = store.goals()
    qs = store.questions("open")
    main_br = cfg.get("release_branch", "main")
    integ_br = cfg.get("integration_branch", "dev")
    cur_branch = ""
    dev_ahead = False
    # A snapshot can have project configuration without its own Git metadata.
    if (root / ".git").exists():
        try:
            cur_branch = gitx.git(["rev-parse", "--abbrev-ref", "HEAD"], root).strip()
        except Fail:
            pass
        main_rev = gitx.try_rev(root, f"refs/heads/{main_br}")
        integ_rev = gitx.try_rev(root, f"refs/heads/{integ_br}")
        dev_ahead = bool(main_rev and integ_rev and main_rev != integ_rev
                         and not gitx.is_ancestor(root, integ_rev, main_rev))
    qroot = shlex.quote(str(root))

    release_approved = [g for g in goals if g["status"] == "release_approved"]
    verified_goals = [g for g in goals if g["status"] == "verified"]
    active_goals = [g for g in goals if g["status"] == "active"]
    queued_goals = [g for g in goals if g["status"] == "queued"]
    blocked_goals = [g for g in goals if g["status"] == "blocked"]
    parked_goals = [g for g in goals if g["status"] == "parked"]
    done_goals = [g for g in goals if g["status"] == "done"]

    rel_qs = [q for q in qs if q["kind"] == "release"]
    blocking_qs = [q for q in qs if q["kind"] not in ("release", "ideation", "audit")]
    proposal_qs = [q for q in qs if q["kind"] in ("ideation", "audit")]

    if running:
        branch_detail = f" (gren: {cur_branch})" if cur_branch else ""
        summary = f"{cfg['name']} körs just nu i bakgrunden{branch_detail}."
    elif release_approved:
        summary = f"{cfg['name']} har godkänd release ({', '.join(g['id'] for g in release_approved)}) som väntar på att publiceras till {main_br}."
    elif rel_qs:
        summary = f"{cfg['name']} har färdigt, verifierat arbete på {integ_br} som väntar på ditt release-godkännande ({', '.join(q['id'] for q in rel_qs)})."
    elif active_goals or queued_goals:
        summary = f"{cfg['name']} står still med {len(active_goals)} aktivt och {len(queued_goals)} köat mål."
    elif blocked_goals or blocking_qs:
        summary = f"{cfg['name']} är pausat och väntar på beslut från dig."
    elif done_goals:
        summary = f"{cfg['name']} är klart och släppt till {main_br} ({len(done_goals)} mål klara; {len(proposal_qs)} öppna förslag)."
    elif parked_goals:
        summary = f"{cfg['name']} har {len(parked_goals)} parkerat mål och inga aktiva mål i kön."
    else:
        summary = f"{cfg['name']} är redo men har inga mål i kön ännu."

    if release_approved and not running:
        items.append({
            "priority": 2,
            "label": f"Slutför godkänd release till {main_br}",
            "detail": f"{', '.join(g['id'] for g in release_approved)} är redan godkänd – kör motorn en kort stund så uppdateras {main_br}.",
            "command": f"aistudio run --project {qroot} --hours 1",
        })
    for q in rel_qs:
        items.append({
            "priority": 2,
            "label": f"Godkänn och släpp {q['id']} till {main_br}",
            "detail": (q.get("body") or {}).get("description", "Verifierat mål redo för release."),
            "command": f"aistudio answer {q['id']} --accept --project {qroot}",
        })
    for q in blocking_qs:
        items.append({
            "priority": 2,
            "label": f"Svara på {q['id']} ({q['kind']})",
            "detail": (q.get("body") or {}).get("description", ""),
            "command": f"aistudio answer {q['id']} --accept --project {qroot}",
        })
    if (active_goals or queued_goals) and not running:
        items.append({
            "priority": 3,
            "label": "Starta teamet för att bygga vidare",
            "detail": f"{len(active_goals)} aktivt, {len(queued_goals)} köat mål.",
            "command": f"aistudio run --project {qroot} --hours 2",
        })
    if running:
        items.append({
            "priority": 3,
            "label": "Följ framsteg eller stoppa körningen",
            "detail": "Teamet arbetar aktivt just nu.",
            "command": f"aistudio status --project {qroot}",
        })

    preview = preview_hints(root, cfg) if (done_goals or not (rel_qs or release_approved)) else None
    if done_goals and preview:
        items.append({
            "priority": 3,
            "label": "Provkör resultatet lokalt",
            "detail": preview["note"],
            "command": preview["command"],
        })
    elif dev_ahead and not done_goals:
        items.append({
            "priority": 4,
            "label": f"Obs: ny kod ligger på {integ_br}, inte på {main_br} ännu",
            "detail": f"Godkänn release-frågan först så uppdateras {main_br} automatiskt.",
            "command": f"aistudio status --project {qroot}",
        })

    for q in proposal_qs[:3]:
        b = q.get("body") or {}
        title = b.get("title") or q["id"]
        items.append({
            "priority": 4,
            "label": f"Acceptera förslag {q['id']}: {title}",
            "detail": b.get("description", ""),
            "command": f"aistudio answer {q['id']} --accept --project {qroot}",
        })

    items.append({
        "priority": 5,
        "label": "Diskutera projektet eller spåna nästa steg",
        "detail": "Skrivskyddad chatt med full koll på koden, INBOX och AI Studio.",
        "command": f"aistudio chat --project {qroot}",
    })
    if not (active_goals or queued_goals):
        items.append({
            "priority": 5,
            "label": "Beställ en ny funktion direkt",
            "detail": "Lägger till ett nytt mål och startar teamet.",
            "command": f'aistudio evolve --project {qroot} "Beskriv nästa funktion"',
        })

    from .project import sandbox_compatibility_warnings
    sb_ref = gitx.try_rev(root, f"refs/heads/{integ_br}") or gitx.try_rev(root, "HEAD") if (root / ".git").exists() else None
    sandbox_warnings = sandbox_compatibility_warnings(root, sb_ref)
    for w in sandbox_warnings:
        items.append({
            "priority": 2,
            "label": w["label"],
            "detail": w["detail"],
            "command": f"aistudio chat --project {qroot}",
        })

    items.sort(key=lambda x: x["priority"])
    return {
        "has_project": True,
        "project": cfg["name"],
        "root": str(root),
        "running": running,
        "branch": cur_branch,
        "main_branch": main_br,
        "integration_branch": integ_br,
        "dev_ahead_of_main": dev_ahead,
        "env": env,
        "sandbox_warnings": sandbox_warnings,
        "counts": {
            "done": len(done_goals),
            "active": len(active_goals),
            "queued": len(queued_goals),
            "verified": len(verified_goals),
            "release_approved": len(release_approved),
            "blocked": len(blocked_goals),
            "parked": len(parked_goals),
            "open_questions": len(qs),
        },
        "summary": summary,
        "items": items,
        "preview": preview,
    }


def format_guide(data: dict) -> str:
    lines = []
    if data.get("has_project"):
        lines.append(f"{data['project']} ({data['root']})")
        lines.append(f"Läge: {data['summary']}")
    else:
        lines.append("AI Studio — Nästa steg")
        lines.append(f"Läge: {data['summary']}")
        if data.get("registered_projects"):
            lines.append("Registrerade projekt: " + ", ".join(data["registered_projects"]))
    lines.append("")
    lines.append("Rekommenderade nästa steg:")
    for i, it in enumerate(data.get("items") or [], start=1):
        lines.append(f"  {i}. {it['label']}")
        if it.get("detail"):
            lines.append(f"     {it['detail']}")
        if it.get("command"):
            lines.append(f"     -> {it['command']}")
    return "\n".join(lines)


def _read_only_chat_clearances() -> set[str]:
    path = (home() / "ledger.db").resolve()
    if not path.is_file():
        return set()
    # Immutable reads avoid SQLite creating or updating WAL sidecars. Do not
    # use a checkpointed clearance when an active WAL may have superseded it.
    wal = path.with_name(path.name + "-wal")
    try:
        if wal.stat().st_size:
            return set()
    except FileNotFoundError:
        pass
    try:
        with closing(sqlite3.connect(path.as_uri() + "?mode=ro&immutable=1", uri=True)) as con:
            return {name for (name,) in con.execute("SELECT agent FROM capabilities WHERE unattended")}
    except sqlite3.Error:
        return set()


def pick_chat_agent(preferred: str | None = None, ucfg: dict | None = None, *,
                    read_only: bool = False) -> tuple[str, list[str]]:
    """Select an authorised, cleared agent for read-only chat. Returns (chosen, fallback_order)."""
    ucfg = ucfg or load_user()
    mandate = ucfg.get("mandate") or {}
    exceptions = ucfg.get("security_exceptions") or {}
    if not any(mandate.get(a) for a in ("claude", "codex", "gemini")):
        raise Fail("no agent has an accepted mandate yet; read and decide D1 to D3 with: aistudio mandate show")
    ledger = None if read_only else open_ledger()
    clearances = _read_only_chat_clearances() if read_only else set()
    role_order = list((ucfg.get("roles") or {}).get("chat") or ["claude", "codex", "gemini"])
    if preferred:
        if preferred not in ("claude", "codex", "gemini"):
            raise Fail(f"unknown agent {preferred!r}; choose claude, codex, or gemini")
        candidates = [preferred]
    else:
        candidates = role_order
    ready = []
    reasons = []
    for name in candidates:
        if not mandate.get(name):
            reasons.append(f"{name}: mandate not accepted")
            continue
        if not (ucfg.get("agents") or {}).get(name, {}).get("enabled", True):
            reasons.append(f"{name}: disabled")
            continue
        ad = adapters.make(name, ucfg["agents"])
        if not ad.installed():
            reasons.append(f"{name}: not installed")
            continue
        cleared = (ledger.capability(name) or {}).get("unattended") if ledger is not None else name in clearances
        if not (cleared or name in exceptions):
            reasons.append(f"{name}: not cleared for unattended use (run: aistudio smoke)")
            continue
        cd = ledger.quota_until(name) if ledger is not None else 0
        if cd > now():
            reasons.append(f"{name}: cooling down until {int(cd - now())}s")
            continue
        ready.append(name)
    if not ready:
        raise Fail("no cleared agent available for chat (" + "; ".join(reasons) + ")")
    return ready[0], ready


def _show_text(root: Path, ref: str | None, rel: str) -> str:
    if not ref:
        return ""
    raw = gitx.show(root, ref, rel)
    return raw.decode("utf-8", errors="replace") if raw else ""


def _sqlite_ro_uri(db: Path) -> str:
    wal = db.parent / (db.name + "-wal")
    return db.absolute().as_uri() + ("?mode=ro" if wal.exists() else "?mode=ro&immutable=1")


def _read_env_readonly() -> dict:
    """Read-only environment readiness snapshot without creating or writing ledger.db (never reads observations)."""
    ucfg = load_user()
    mandate = ucfg.get("mandate") or {}
    exceptions = ucfg.get("security_exceptions") or {}
    caps: dict[str, dict] = {}
    lpath = home() / "ledger.db"
    if lpath.is_file():
        try:
            with closing(sqlite3.connect(_sqlite_ro_uri(lpath), uri=True, timeout=0.3)) as con:
                con.row_factory = sqlite3.Row
                for row in con.execute("SELECT agent, version, unattended FROM capabilities"):
                    caps[str(row["agent"])] = {
                        "version": str(row["version"] or ""),
                        "unattended": bool(row["unattended"]),
                    }
        except sqlite3.Error:
            pass
    cleared = []
    for name in ("claude", "codex", "gemini", "local"):
        if name == "local" and not (ucfg.get("agents", {}).get("local") or {}).get("enabled"):
            continue
        has_mandate = bool(mandate.get(name))
        ok = bool((caps.get(name) or {}).get("unattended")) or name in exceptions
        if has_mandate and ok:
            cleared.append(name)
    return {
        "cleared_agents": cleared,
        "auto_release": bool(mandate.get("release")),
        "role_mode": str(ucfg.get("role_mode") or "static"),
    }


def _read_store_snapshot(project_id: str) -> dict | None:
    """Strictly read-only SQLite snapshot of a project's state.db (never creates or modifies files)."""
    db = state_dir(project_id) / "state.db"
    if not db.is_file():
        return None
    try:
        with closing(sqlite3.connect(_sqlite_ro_uri(db), uri=True, timeout=0.3)) as con:
            con.row_factory = sqlite3.Row
            base_row = con.execute("SELECT value FROM meta WHERE key='trusted_baseline'").fetchone()
            goals = [dict(r) for r in con.execute(
                "SELECT id, status, title, replans FROM goals ORDER BY id DESC LIMIT 15"
            ).fetchall()]
            goals.reverse()
            all_tasks = [dict(r) for r in con.execute(
                "SELECT id, goal, status, stage, tier, tier_final, attempts, rounds, reason, title "
                "FROM tasks ORDER BY id"
            ).fetchall()]
            qs = []
            for r in con.execute("SELECT id, kind, body FROM questions WHERE status='open' ORDER BY id LIMIT 15"):
                try:
                    body = json.loads(r["body"]) if r["body"] else {}
                except ValueError:
                    body = {}
                qs.append({"id": r["id"], "kind": r["kind"], "body": body})
            ev_rows = con.execute(
                "SELECT kind, goal, task, data FROM events ORDER BY id DESC LIMIT 20"
            ).fetchall()
            events = []
            for r in reversed(ev_rows):
                try:
                    d = json.loads(r["data"]) if r["data"] else {}
                except ValueError:
                    d = {}
                events.append({"kind": r["kind"], "goal": r["goal"], "task": r["task"], "data": d})
            pvs = [e for e in events if e["kind"] == "product_verified"]
            if not pvs:
                pv_row = con.execute(
                    "SELECT data FROM events WHERE kind='product_verified' ORDER BY id DESC LIMIT 1"
                ).fetchone()
                if pv_row and pv_row["data"]:
                    try:
                        pvs = [{"data": json.loads(pv_row["data"])}]
                    except ValueError:
                        pass
            return {
                "trusted_baseline": str(base_row["value"]) if base_row and base_row["value"] else None,
                "goals": goals,
                "tasks": all_tasks,
                "open_questions": qs,
                "events": events,
                "last_pv": pvs[-1]["data"] if pvs else None,
            }
    except sqlite3.Error:
        return None


def _tail_redacted(path: Path, *, max_lines: int = 25, max_chars: int = 1600) -> str:
    """Read tail of a local log file strictly read-only and redact any credentials."""
    try:
        if not path.is_file():
            return ""
        size = path.stat().st_size
        with path.open("rb") as f:
            if size > 32768:
                f.seek(size - 32768)
            raw = f.read().decode("utf-8", errors="replace")
    except OSError:
        return ""
    lines = [ln for ln in raw.splitlines() if ln.strip()][-max_lines:]
    text = redact("\n".join(lines))
    return text[-max_chars:]


def _read_log_context(project_id: str, blocked_task_ids: list[str]) -> list[str]:
    """Collect compact, redacted tails of run.log, preview logs, and blocked task review logs (read-only)."""
    sdir = state_dir(project_id)
    if not sdir.is_dir():
        return []
    out_parts: list[str] = []
    run_tail = _tail_redacted(sdir / "run.log", max_lines=25, max_chars=1800)
    if run_tail:
        out_parts += ["", "Senaste rader i körloggen (run.log, redakterad):", run_tail]

    prev_dir = sdir / "tmp" / "preview"
    if prev_dir.is_dir():
        prev_logs = sorted(prev_dir.glob("preview-*.log"), key=lambda p: p.stat().st_mtime if p.is_file() else 0, reverse=True)
        if prev_logs:
            ptail = _tail_redacted(prev_logs[0], max_lines=25, max_chars=1400)
            if ptail:
                out_parts += ["", "Senaste förhandsvisningslogg (Provkör appen, redakterad):", ptail]

    runs_dir = sdir / "runs"
    if runs_dir.is_dir() and blocked_task_ids:
        snippets = []
        for tid in blocked_task_ids[:2]:
            matches = sorted(runs_dir.glob(f"*-{tid}-review-*.log"))
            if not matches:
                matches = sorted(runs_dir.glob(f"*-{tid}-*.log"))
            if matches:
                snip = _tail_redacted(matches[-1], max_lines=20, max_chars=1000)
                if snip:
                    snippets.append(f"--- {tid} ({matches[-1].name}) ---\n{snip}")
        if snippets:
            out_parts += ["", "Senaste loggar för blockerade uppgifter (redakterade):", "\n".join(snippets)]
    return out_parts


def _format_project_config_summary(cfg: dict) -> list[str]:
    """Summarize .ai/project.json sandbox, verify and preview settings so the advisor knows how checks/preview run."""
    lines = ["", "Projektkonfiguration (.ai/project.json):"]
    lines.append(f"- Sandlådebild (check_image): {cfg.get('check_image') or 'standard (localhost/aistudio-check:0.1)'}")
    prep = cfg.get("prepare") or []
    lines.append(f"- Förberedelse (prepare, nät={bool(cfg.get('prepare_network'))}): {', '.join(prep) or '(inga)'}")
    ver = cfg.get("verify") or []
    lines.append(f"- Automatisk verifiering (verify): {', '.join(ver) or '(inga)'}")
    ui = (cfg.get("product_check") or {}).get("ui")
    if isinstance(ui, dict) and ui.get("start"):
        lines.append(f"- UI-kontroll & dynamisk förhandsvisning (product_check.ui): start=`{redact(str(ui.get('start')))}`, url=`{ui.get('url') or ''}`, routes={ui.get('routes') or ['/']}")
    else:
        lines.append("- UI-kontroll (product_check.ui): (ej konfigurerad)")
    crit = cfg.get("critical") or []
    if crit:
        lines.append(f"- Extra kritiska filer: {', '.join(str(x) for x in crit[:15])}")
    return lines


def build_chat_context(path: Path | None = None, *,
                       read_only: bool = False) -> tuple[str, Path | None, str | None, dict | None]:
    """Assemble safe, read-only context for chat_turn. Never reads raw observations or writes to disk.

    Returns (context_text, git_root, ref_to_checkout, project_cfg).
    """
    env = _read_env_readonly() if read_only else _env_readiness()
    root, cfg = _find_project(path)
    parts = [AISTUDIO_GUIDE_TEXT.strip()]
    parts += [
        "",
        "Aktuell miljöstatus (sanerad, inga hemligheter):",
        *(
            [f"- Sandlåda: {env['sandbox_backend']} ({env['sandbox_detail']})"]
            if "sandbox_backend" in env else []
        ),
        f"- Godkända agenter: {', '.join(env['cleared_agents']) or 'inga'}",
        f"- Automatisk release (D6): {'på (accepted)' if env['auto_release'] else 'av (open — kräver godkännande)'}",
    ]
    ref = None
    dirty_files = _count_dirty_files(root) if root else 0
    if root:
        if dirty_files > 0:
            parts.append(
                f"- Obs: arbetskopian har {dirty_files} lokala ocommittade ändringar som rådgivaren inte ser "
                "(rådgivaren läser alltid senaste committade version)."
            )
        if cfg:
            snap = _read_store_snapshot(cfg["id"])
            store = None if read_only else open_store(cfg["id"])
            main_br = cfg.get("release_branch", "main")
            integ_br = cfg.get("integration_branch", "dev")
            ref = gitx.try_rev(root, f"refs/heads/{integ_br}") or gitx.try_rev(root, "HEAD")
            base_ref = (snap["trusted_baseline"] if snap and snap.get("trusted_baseline") else None)
            if base_ref is None and store is not None:
                base_row = store.con.execute("SELECT value FROM meta WHERE key='trusted_baseline'").fetchone()
                base_ref = base_row["value"] if base_row else ref
            base_ref = base_ref or ref
            vision = _show_text(root, base_ref, ".ai/VISION.md") or _show_text(root, ref, ".ai/VISION.md")
            req_parts = []
            if base_ref:
                for p in gitx.ls_tree(root, base_ref):
                    if p.startswith(".ai/requirements/") and p.endswith(".md"):
                        req_parts.append(f"### {p}\n{_show_text(root, base_ref, p)[:1500]}")
            tree = gitx.ls_tree(root, ref) if ref else []
            tree_summary = "\n".join(tree[:150]) + (f"\n... ({len(tree) - 150} more)" if len(tree) > 150 else "")
            recent_log = gitx.git(["log", "--oneline", "-n", "10", ref], root).strip() if ref else ""
            parts += [
                "",
                f"Aktuellt projekt: {cfg['name']} ({root})",
                f"Körning pågår just nu: {'ja' if is_running(cfg['id']) else 'nej'}",
            ]
            if store is not None:
                guide = guide_project(root)
                from . import roles as roles_mod
                eff_roles, _ = roles_mod.effective_roles(load_user(), store)
                rmode = roles_mod.get_mode(load_user(), store)
                rline = ", ".join(f"{r}={eff_roles[r][0]}" for r in roles_mod.TEAM_ROLES if eff_roles.get(r))
                parts += [
                    f"Statussammanfattning: {guide['summary']}",
                    f"Grenar: aktiv={guide['branch']}, release={main_br}, integration={integ_br}",
                    f"Rollläge: {rmode} ({rline})",
                ]
            else:
                parts.append(f"Grenar: release={main_br}, integration={integ_br}")
            parts += _format_project_config_summary(cfg)
            parts += [
                "",
                "Vision (.ai/VISION.md):",
                (vision or "(saknas)")[:3000],
                "",
                "Krav (.ai/requirements/):",
                ("\n\n".join(req_parts) or "(inga)")[:4000],
            ]
            from .project import sandbox_compatibility_warnings
            sb_warns = sandbox_compatibility_warnings(root, ref or base_ref)
            if sb_warns:
                parts += [
                    "",
                    "Heuristiska sandlådevarningar i Vision/Krav (kontrollera före körning):",
                    *[f"- {w['label']}: {w['detail']}" for w in sb_warns],
                ]
            blocked_ids: list[str] = []
            if snap is not None:
                goals = snap["goals"]
                tasks = snap["tasks"]
                qs = snap["open_questions"]
                last_pv = redact(json.dumps(snap["last_pv"], ensure_ascii=False)) if snap["last_pv"] else "(ingen ännu)"
                non_done = [t for t in tasks if t["status"] != "done"]
                blocked_ids = [t["id"] for t in tasks if t["status"] in ("blocked", "budget")]
                recent_tasks = tasks[-10:]
                shown_tasks = {t["id"]: t for t in (non_done + recent_tasks)}.values()
                task_lines = []
                for t in sorted(shown_tasks, key=lambda x: x["id"]):
                    tier = t.get("tier_final") or t.get("tier") or ""
                    rsn = f" — {redact(str(t['reason']))[:140]}" if t.get("reason") else ""
                    task_lines.append(
                        f"- {t['id']} ({t['goal']}) [{t['status']}/{t['stage']}, {tier}, försök={t['attempts']}, gransk={t['rounds']}]: "
                        f"{t['title'][:90]}{rsn}"
                    )
                ev_lines = []
                for e in snap["events"][-10:]:
                    if e["kind"] in ("agent_call",):
                        continue
                    ref_s = " ".join(x for x in (e.get("goal"), e.get("task")) if x)
                    ev_lines.append(f"- {e['kind']} {ref_s}: {redact(json.dumps(e.get('data') or {}, ensure_ascii=False))[:180]}")
                parts += [
                    "",
                    "Mål:",
                    "\n".join(f"- {g['id']} [{g['status']}]: {g['title'][:200]}" for g in goals) or "(inga mål ännu)",
                    "",
                    "Uppgifter (aktiva, blockerade och senaste):",
                    "\n".join(task_lines) or "(inga uppgifter ännu)",
                    "",
                    "Öppna frågor och förslag (INBOX):",
                    "\n".join(
                        f"- {q['id']} ({q['kind']}): {redact(str((q.get('body') or {}).get('description', '')))[:240]}"
                        for q in qs
                    ) or "(inga öppna frågor)",
                    "",
                    f"Senaste produktverifiering: {last_pv}",
                    "",
                    "Senaste händelser i motorn:",
                    "\n".join(ev_lines) or "(inga)",
                ]
            parts += _read_log_context(cfg["id"], blocked_ids)
            parts += [
                "",
                "Senaste commits:",
                recent_log or "(inga)",
                "",
                "Filer i projektet (du kan läsa dem i arbetskatalogen i läsläge):",
                tree_summary or "(tomt)",
            ]
        else:
            ref = gitx.try_rev(root, "HEAD")
            tree = gitx.ls_tree(root, ref) if ref else []
            tree_summary = "\n".join(tree[:150]) + (f"\n... ({len(tree) - 150} more)" if len(tree) > 150 else "")
            recent_log = gitx.git(["log", "--oneline", "-n", "10", ref], root).strip() if ref else ""
            parts += [
                "",
                f"Aktuellt git-repo (utan .ai/): {root.name} ({root})",
                "Senaste commits:",
                recent_log or "(inga)",
                "",
                "Filer i repot (du kan läsa dem i arbetskatalogen i läsläge):",
                tree_summary or "(tomt)",
            ]
    return "\n".join(parts), root, ref, cfg


def chat_turn(message: str, project_path: Path | None = None, history: list | None = None,
              agent: str | None = None, goal_mode: bool = False, *, read_only: bool = False) -> dict:
    """Run an advisor turn, optionally using only a temporary project export."""
    ucfg = load_user()
    if read_only:
        ledger = None
        chosen, order = pick_chat_agent(preferred=agent, ucfg=ucfg, read_only=True)
        context_text, root, ref, cfg = build_chat_context(project_path, read_only=True)
    else:
        ledger = open_ledger()
        chosen, order = pick_chat_agent(preferred=agent, ucfg=ucfg)
        context_text, root, ref, cfg = build_chat_context(project_path)
    dirty_files = _count_dirty_files(root) if root else 0
    prompt_text = prompts.chat(context_text, history or [], message, goal_mode=goal_mode)
    schema = prompts.CHAT_GOAL_SCHEMA if goal_mode else None
    role = "chat_goal" if goal_mode else "chat"
    project_key = f"chat:{cfg['id']}" if cfg else (f"chat:{root.name}" if root else "chat:general")
    timeout = float((ucfg.get("timeouts") or {}).get("agent", 1800))

    last_err = ""
    temp_parent = None
    if read_only and root:
        # gettempdir() may probe TMPDIR by writing a file there.
        for candidate in (Path("/tmp"), Path("/var/tmp"), root.parent):
            candidate = candidate.resolve()
            if candidate.is_dir() and not candidate.is_relative_to(root):
                temp_parent = candidate
                break
        else:
            raise Fail("no temporary directory outside the project")
    with tempfile.TemporaryDirectory(prefix="aistudio-chat-", dir=temp_parent) as tmp:
        work = Path(tmp) / "wt"
        created_wt = False
        if root and ref and read_only:
            gitx.archive_to(root, ref, work)
        elif root and ref:
            gitx.add_detached(root, work, ref)
            created_wt = True
        else:
            work.mkdir(parents=True, exist_ok=True)
        try:
            for cand in order:
                ad = adapters.make(cand, ucfg["agents"])
                r = ad.invoke(role, False, prompt_text, work, timeout, schema)
                if ledger is not None:
                    ledger.record_usage(project_key, cand, role, r.secs, r.usage, r.ok)
                if r.ok:
                    return {
                        "ok": True,
                        "agent": cand,
                        "reply": (r.text or "").strip(),
                        "structured": r.structured,
                        "secs": round(r.secs, 2),
                        "project": cfg["name"] if cfg else (root.name if root else ""),
                        "dirty_files": dirty_files,
                    }
                last_err = f"{cand} {r.kind}: {r.detail[:240]}"
                if ledger is not None and r.kind == "quota":
                    until = r.reset or (now() + 1800)
                    ledger.cooldown(cand, until, r.detail[:200])
                if agent:  # user explicitly pinned this agent; do not silently switch
                    break
        finally:
            if created_wt and root:
                gitx.remove_worktree(root, work)
    return {
        "ok": False,
        "agent": chosen,
        "reply": "",
        "structured": None,
        "error": last_err or "no agent responded",
        "dirty_files": dirty_files,
    }


def _print_chat_help(has_project: bool) -> None:
    out("Kommandon i chatten:")
    out("  /next                  Visa projektets status och rekommenderade nästa steg")
    out("  /status                Visa kort status för projektet")
    out("  /agent <namn|auto>     Byt rådgivare (claude, codex, gemini eller auto)")
    if has_project:
        out("  /goal [beskrivning]    Gör om samtalet till ett färdigt mål i projektets kö (frågar först)")
    out("  /clear                 Rensa samtalshistoriken")
    out("  /help                  Visa den här hjälpen")
    out("  /exit                  Avsluta chatten")


def chat_repl(project_path: Path | None = None, agent: str | None = None) -> int:
    """Interactive strictly read-only chat loop in the terminal."""
    from .project import add_goal, status as show_status

    root, cfg = _find_project(project_path)
    active_agent = agent
    history: list[dict] = []

    scope = f"{cfg['name']} ({root})" if cfg else (f"{root.name} ({root}, utan .ai/)" if root else "Allmän AI Studio-hjälp")
    out(f"AI Studio-rådgivare (skrivskyddad) — {scope}")
    out(f"Agent: {active_agent or 'auto (claude/codex/gemini)'}. Skriv /help för kommandon eller /exit för att avsluta.")

    while True:
        try:
            line = input("\ndu> ").strip()
        except (EOFError, KeyboardInterrupt):
            out("\nAvslutar chatten.")
            return 0
        if not line:
            continue
        if line in ("/exit", "/quit", "exit", "quit"):
            out("Avslutar chatten.")
            return 0
        if line == "/help":
            _print_chat_help(bool(cfg))
            continue
        if line == "/clear":
            history.clear()
            out("Samtalshistoriken rensad.")
            continue
        if line == "/next":
            out(format_guide(guide_project(root or project_path)))
            continue
        if line == "/status":
            if root and cfg:
                show_status(root, as_json=False)
            else:
                out("Inget AI Studio-projekt valt (starta med --project <mapp>).")
            continue
        if line.startswith("/agent"):
            parts = line.split(maxsplit=1)
            val = parts[1].strip().lower() if len(parts) > 1 else ""
            if val in ("", "auto"):
                active_agent = None
                out("Agent satt till: auto")
            elif val in ("claude", "codex", "gemini"):
                active_agent = val
                out(f"Agent satt till: {active_agent}")
            else:
                out("Välj: /agent claude | codex | gemini | auto")
            continue
        if line.startswith("/goal"):
            if not (root and cfg):
                out("Inget AI Studio-projekt med .ai/ valt – starta med: aistudio chat --project <mapp>")
                continue
            note = line[5:].strip()
            out("Formulerar förslag till mål...")
            res = chat_turn(note, project_path=root, history=history, agent=active_agent, goal_mode=True)
            if not res["ok"] or not res.get("structured"):
                out(f"Kunde inte formulera mål: {res.get('error') or 'ogiltigt svar'}")
                continue
            st = res["structured"]
            out(f"\nFörslag från {res['agent']}:")
            out(f"  Titel: {st['title']}")
            out(f"  Mål:   {st['goal_text']}")
            out(f"  Varför: {st['why']}")
            try:
                confirm = input(f"\nLägga till målet i kön för {cfg['name']}? [j/N]: ").strip().lower()
            except (EOFError, KeyboardInterrupt):
                out("\nAvbrutet — inget mål skapades.")
                continue
            if confirm in ("j", "ja", "y", "yes"):
                gid = add_goal(root, st["goal_text"])
                out(f"{gid} tillagt i kön! Starta teamet med: aistudio run --project {shlex.quote(str(root))} --hours 2")
            else:
                out("Inget mål skapades.")
            continue

        res = chat_turn(line, project_path=root or project_path, history=history, agent=active_agent, goal_mode=False)
        if not res["ok"]:
            out(f"Fel: {res.get('error', 'okänt fel')}")
            continue
        out(f"\n[{res['agent']}] {res['reply']}")
        history.append({"role": "user", "text": line})
        history.append({"role": "assistant", "text": res["reply"]})
        if len(history) > 24:
            history = history[-24:]
