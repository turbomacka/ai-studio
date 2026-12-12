"""Manual role assignment and autonomous read-only team role negotiation.

Supports two modes (global in ~/.aistudio/config.json or per-project in state.db meta):
- static:    fixed role priority lists (defaults + any manual overrides via `aistudio roles set`)
- negotiate: cleared agents hold a bounded (max 2 rounds), strictly read-only kickoff huddle,
             motivate why each teammate fits each role, and converge on an agreed roster while
             preserving mandatory cross-vendor separation of duties.
"""
from __future__ import annotations

import concurrent.futures
import copy
import json
import tempfile
from collections import Counter
from pathlib import Path

from . import adapters, gitx, prompts
from .common import Fail, home, now, out, stamp, write_json
from .config import DEFAULT_USER, ensure_user_config, load_project, load_user, user_config_path
from .store import Ledger, Store


def _open_ledger() -> Ledger:
    return Ledger(home() / "ledger.db")


def _open_store(project_id: str) -> Store:
    return Store(home() / "projects" / project_id / "state.db")

AGENTS = ("claude", "codex", "gemini")
ALL_AGENTS = ("claude", "codex", "gemini", "local")
TEAM_ROLES = ("plan", "plan_review", "build", "test", "review", "product", "arbitrate")
ALL_ROLES = tuple(DEFAULT_USER["roles"].keys())
ROLE_MODES = ("static", "negotiate")
VALID_EFFORTS = ("low", "medium", "high")

META_MODE = "role_mode"
META_OVERRIDES = "role_overrides"
META_NEGOTIATION = "role_negotiation"
META_ROLE_MODELS = "role_models"


def _meta_get(store, key: str, default=None):
    row = store.con.execute("SELECT value FROM meta WHERE key=?", (key,)).fetchone()
    if not row:
        return default
    try:
        return json.loads(row["value"])
    except (TypeError, ValueError):
        return row["value"]


def _meta_set(store, key: str, value) -> None:
    raw = json.dumps(value, ensure_ascii=False) if not isinstance(value, str) else value
    store.con.execute("INSERT OR REPLACE INTO meta VALUES(?, ?)", (key, raw))


def _meta_delete(store, key: str) -> None:
    store.con.execute("DELETE FROM meta WHERE key=?", (key,))


def normalize_order(spec, base_order: list | None = None) -> list[str]:
    """Validate an agent or priority list and append remaining fallback agents cleanly."""
    if isinstance(spec, str):
        chosen = [x.strip().lower() for x in spec.split(",") if x.strip()]
    elif isinstance(spec, (list, tuple)):
        chosen = [str(x).strip().lower() for x in spec if str(x).strip()]
    else:
        raise Fail(f"invalid agent list: {spec!r}")
    if not chosen:
        raise Fail("at least one agent must be given (claude, codex, or gemini)")
    result = []
    for a in chosen:
        if a not in ALL_AGENTS:
            raise Fail(f"unknown agent {a!r}; choose from: {', '.join(ALL_AGENTS)}")
        if a not in result:
            result.append(a)
    for a in (base_order or list(AGENTS)):
        if a in ALL_AGENTS and a not in result:
            result.append(a)
    for a in AGENTS:
        if a not in result:
            result.append(a)
    return result


def parse_assignments(pairs: list[str]) -> dict[str, list[str]]:
    """Parse CLI args like ['plan=gemini', 'build=codex,claude'] into {role: [agents...]}."""
    if not pairs:
        raise Fail("specify at least one assignment like: plan=gemini build=codex review=claude")
    parsed: dict[str, list[str]] = {}
    for item in pairs:
        if "=" not in item:
            raise Fail(f"invalid assignment {item!r}; use ROLE=AGENT (e.g. build=codex)")
        role, spec = item.split("=", 1)
        role = role.strip().lower()
        if role not in ALL_ROLES:
            raise Fail(f"unknown role {role!r}; valid roles: {', '.join(ALL_ROLES)}")
        base = DEFAULT_USER["roles"].get(role, list(AGENTS))
        parsed[role] = normalize_order(spec, base)
    return parsed


def project_store(project_path: Path | None, *, allow_configured_root: bool = False):
    """Return (root, cfg, store) when project_path is given and initialized, else (None, None, None)."""
    if project_path is None:
        return None, None, None
    root = project_path.expanduser().resolve()
    if allow_configured_root:
        cfg = load_project(root)
        if cfg and cfg.get("id"):
            return root, cfg, _open_store(cfg["id"])
    root = gitx.toplevel(root)
    cfg = load_project(root)
    if not cfg:
        raise Fail(f"{root} has no AI Studio project layer (run: aistudio init {root})")
    return root, cfg, _open_store(cfg["id"])


def get_mode(ucfg: dict | None = None, store=None) -> str:
    ucfg = ucfg or load_user()
    if store is not None:
        pm = _meta_get(store, META_MODE, None)
        if pm in ROLE_MODES:
            return pm
    gm = (ucfg.get("role_mode") or "static").strip().lower()
    return gm if gm in ROLE_MODES else "static"


def get_overrides(store) -> dict:
    if store is None:
        return {}
    val = _meta_get(store, META_OVERRIDES, None)
    return val if isinstance(val, dict) else {}


def get_negotiation(store) -> dict | None:
    if store is None:
        return None
    val = _meta_get(store, META_NEGOTIATION, None)
    return val if isinstance(val, dict) else None


def get_role_models(store) -> dict:
    if store is None:
        return {}
    val = _meta_get(store, META_ROLE_MODELS, None)
    return val if isinstance(val, dict) else {}


def _validate_model_name(model: str) -> str:
    import re
    m = (model or "").strip()
    if not m or len(m) > 80 or m.startswith("-") or not re.fullmatch(r"[A-Za-z0-9][A-Za-z0-9._:/-]{0,79}", m):
        raise Fail(f"invalid model name {model!r}; use letters, digits, and . _ : / -")
    return m


def _normalize_profile_entry(entry) -> dict:
    if isinstance(entry, str) and entry.strip():
        return {"model": entry.strip(), "effort": ""}
    if isinstance(entry, dict):
        return {
            "model": str(entry.get("model") or "").strip(),
            "effort": str(entry.get("effort") or "").strip().lower(),
        }
    return {"model": "", "effort": ""}


def effective_role_models(ucfg: dict | None = None, store=None) -> dict[str, dict[str, dict]]:
    """Return {role: {agent: {'model': str, 'effort': str}}} merging global -> project overrides."""
    ucfg = ucfg or load_user()
    merged: dict[str, dict[str, dict]] = {}
    for layer in (ucfg.get("role_models") or {}, get_role_models(store)):
        if not isinstance(layer, dict):
            continue
        for role, amap in layer.items():
            if role not in ALL_ROLES or not isinstance(amap, dict):
                continue
            dest = merged.setdefault(role, {})
            for ag, raw in amap.items():
                if ag not in ALL_AGENTS:
                    continue
                norm = _normalize_profile_entry(raw)
                if norm["model"] or norm["effort"]:
                    dest[ag] = norm
                else:
                    dest.pop(ag, None)
    return merged


def role_model_for(role: str, agent: str, ucfg: dict | None = None, store=None) -> tuple[str | None, str | None]:
    """Return (model_override, effort_override) for (role, agent), or (None, None)."""
    prof = (effective_role_models(ucfg, store).get(role) or {}).get(agent)
    if not prof:
        return None, None
    return (prof.get("model") or None), (prof.get("effort") or None)


def set_role_model(role: str, agent: str, model: str | None = None, effort: str | None = None,
                   project_path: Path | None = None, *, clear: bool = False) -> dict:
    """Set or clear a per-role model/effort profile (project-scoped when project_path is given, else global)."""
    role = (role or "").strip().lower()
    agent = (agent or "").strip().lower()
    if role not in ALL_ROLES:
        raise Fail(f"unknown role {role!r}; valid roles: {', '.join(ALL_ROLES)}")
    if agent not in ALL_AGENTS:
        raise Fail(f"unknown agent {agent!r}; valid agents: {', '.join(ALL_AGENTS)}")
    clean_model = ""
    clean_effort = ""
    if not clear:
        if model:
            clean_model = _validate_model_name(model)
        if effort:
            ef = effort.strip().lower()
            if ef not in VALID_EFFORTS:
                raise Fail(f"invalid effort {effort!r}; choose from: {', '.join(VALID_EFFORTS)}")
            clean_effort = ef
        if not clean_model and not clean_effort:
            clear = True

    if project_path is not None:
        _, _, store = project_store(project_path, allow_configured_root=True)
        try:
            cur = get_role_models(store)
            rmap = dict(cur.get(role) or {})
            if clear:
                rmap.pop(agent, None)
            else:
                rmap[agent] = {"model": clean_model, "effort": clean_effort}
            if rmap:
                cur[role] = rmap
            else:
                cur.pop(role, None)
            _meta_set(store, META_ROLE_MODELS, cur)
            return effective_role_models(load_user(), store)
        finally:
            store.close()

    ensure_user_config()
    ucfg = load_user()
    rm = dict(ucfg.get("role_models") or {})
    rmap = dict(rm.get(role) or {})
    if clear:
        rmap.pop(agent, None)
    else:
        rmap[agent] = {"model": clean_model, "effort": clean_effort}
    if rmap:
        rm[role] = rmap
    else:
        rm.pop(role, None)
    ucfg["role_models"] = rm
    write_json(user_config_path(), ucfg)
    return effective_role_models(ucfg, None)


def effective_roles(ucfg: dict | None = None, store=None) -> tuple[dict, dict]:
    """Return (roles_map, sources_map) applying global defaults -> negotiated roster -> manual pins."""
    ucfg = ucfg or load_user()
    base = copy.deepcopy(ucfg.get("roles") or DEFAULT_USER["roles"])
    sources = {r: "global" for r in base}
    if store is not None:
        neg = get_negotiation(store)
        if neg and isinstance(neg.get("assignments"), dict):
            for r, order in neg["assignments"].items():
                if r in ALL_ROLES and isinstance(order, list) and order:
                    base[r] = list(order)
                    sources[r] = "negotiated"
        overrides = get_overrides(store)
        for r, order in overrides.items():
            if r in ALL_ROLES and isinstance(order, list) and order:
                base[r] = list(order)
                sources[r] = "manual (project)"
    return base, sources


def set_roles(pairs: list[str], project_path: Path | None = None) -> dict:
    """Save manual role assignments either globally (~/.aistudio/config.json) or per project (state.db)."""
    parsed = parse_assignments(pairs)
    if project_path is not None:
        root, cfg, store = project_store(project_path)
        cur = get_overrides(store)
        cur.update(parsed)
        _meta_set(store, META_OVERRIDES, cur)
        store.event("roles_set", scope="project", assignments={r: v[0] for r, v in parsed.items()})
        return {"scope": "project", "project": cfg["name"], "root": str(root), "updated": parsed}
    ensure_user_config()
    path = user_config_path()
    ucfg = load_user()
    ucfg.setdefault("roles", {})
    for r, order in parsed.items():
        ucfg["roles"][r] = order
    write_json(path, ucfg)
    return {"scope": "global", "path": str(path), "updated": parsed}


def set_mode(mode: str, project_path: Path | None = None) -> dict:
    mode = (mode or "").strip().lower()
    if mode not in ROLE_MODES:
        raise Fail(f"unknown role mode {mode!r}; choose: {', '.join(ROLE_MODES)}")
    if project_path is not None:
        root, cfg, store = project_store(project_path)
        _meta_set(store, META_MODE, mode)
        store.event("role_mode_set", scope="project", mode=mode)
        return {"scope": "project", "project": cfg["name"], "root": str(root), "mode": mode}
    ensure_user_config()
    path = user_config_path()
    ucfg = load_user()
    ucfg["role_mode"] = mode
    write_json(path, ucfg)
    return {"scope": "global", "path": str(path), "mode": mode}


def reset_roles(project_path: Path | None = None) -> dict:
    if project_path is not None:
        root, cfg, store = project_store(project_path)
        _meta_delete(store, META_OVERRIDES)
        _meta_delete(store, META_NEGOTIATION)
        _meta_delete(store, META_MODE)
        store.event("roles_reset", scope="project")
        return {"scope": "project", "project": cfg["name"], "root": str(root)}
    ensure_user_config()
    path = user_config_path()
    ucfg = load_user()
    ucfg["roles"] = copy.deepcopy(DEFAULT_USER["roles"])
    ucfg["role_mode"] = "static"
    write_json(path, ucfg)
    return {"scope": "global", "path": str(path)}


def enforce_separation(primary_map: dict[str, str], participants: list[str], pinned: dict[str, str] | None = None) -> tuple[dict[str, list[str]], list[str]]:
    """Enforce mandatory cross-vendor separation of duties while preserving fallback priority lists."""
    pinned = pinned or {}
    notes: list[str] = []
    avail = [a for a in participants if a in AGENTS] or list(AGENTS)
    chosen: dict[str, str] = {}
    for r in TEAM_ROLES:
        cand = pinned.get(r) or primary_map.get(r) or DEFAULT_USER["roles"][r][0]
        if cand not in avail:
            cand = next((a for a in DEFAULT_USER["roles"][r] if a in avail), avail[0])
        chosen[r] = cand

    def pick_other(role: str, forbidden: set[str]) -> None:
        if chosen[role] not in forbidden:
            return
        alt = next((a for a in DEFAULT_USER["roles"][role] if a in avail and a not in forbidden), None)
        if not alt:
            alt = next((a for a in avail if a not in forbidden), None)
        if alt and alt != chosen[role]:
            notes.append(f"adjusted {role} from {chosen[role]} to {alt} to preserve cross-vendor independence")
            chosen[role] = alt

    if len(avail) >= 2:
        if "plan_review" not in pinned:
            pick_other("plan_review", {chosen["plan"]})
        for indep in ("review", "test", "product"):
            if indep not in pinned:
                pick_other(indep, {chosen["build"]})
    if len(avail) >= 3 and "arbitrate" not in pinned:
        pick_other("arbitrate", {chosen["build"], chosen["review"]})

    full = {r: normalize_order([chosen[r]], DEFAULT_USER["roles"][r]) for r in TEAM_ROLES}
    return full, notes


def _cleared_participants(ucfg: dict, ledger) -> list[str]:
    mandate = ucfg.get("mandate") or {}
    exceptions = ucfg.get("security_exceptions") or {}
    ready = []
    for a in AGENTS:
        if not mandate.get(a):
            continue
        if not (ucfg.get("agents") or {}).get(a, {}).get("enabled", True):
            continue
        ad = adapters.make(a, ucfg["agents"])
        if not ad.installed():
            continue
        cap = ledger.capability(a)
        if not ((cap and cap.get("unattended")) or a in exceptions):
            continue
        if ledger.quota_until(a) > now():
            continue
        ready.append(a)
    return ready


def _resolve_consensus(pitches: dict[str, dict], participants: list[str], pinned: dict[str, str]) -> tuple[dict[str, str], dict[str, str], list[str], bool]:
    """Return (primary_map, motivations, disagreements, unanimous)."""
    primary: dict[str, str] = {}
    motivations: dict[str, str] = {}
    disagreements: list[str] = []
    responders = list(pitches.keys())
    for r in TEAM_ROLES:
        if r in pinned:
            primary[r] = pinned[r]
            motivations[r] = f"Manuellt låst av produktägaren ({pinned[r]})."
            continue
        votes = []
        for ag, p in pitches.items():
            cand = str((p.get("assignments") or {}).get(r) or "").strip().lower()
            if cand in participants:
                votes.append((ag, cand))
        if not votes:
            primary[r] = next((a for a in DEFAULT_USER["roles"][r] if a in participants), participants[0])
            motivations[r] = "Standardval (inget giltigt förslag inkom)."
            continue
        counts = Counter(cand for _, cand in votes)
        distinct = list(counts.keys())
        if len(distinct) > 1:
            disagreements.append(r)
        # Winner: highest vote count, tie-broken by default role priority order
        default_order = DEFAULT_USER["roles"][r]
        winner = max(
            distinct,
            key=lambda c: (counts[c], -(default_order.index(c) if c in default_order else 99)),
        )
        primary[r] = winner
        # Collect concise, deduplicated motivations from agents supporting the winner
        reasons = []
        for ag, cand in votes:
            if cand == winner:
                m = str((pitches[ag].get("motivations") or {}).get(r) or "").strip()
                if m and m not in reasons:
                    reasons.append(f"{ag}: {m}")
        motivations[r] = " | ".join(reasons[:2]) or f"Vald med {counts[winner]}/{len(votes)} röster."
    unanimous = len(disagreements) == 0 and len(responders) >= 2
    return primary, motivations, disagreements, unanimous


def negotiate_roles(project_path: Path, goal_id: str = "", goal_title: str = "",
                    ucfg: dict | None = None, store=None, ledger=None,
                    worktree: Path | None = None, budget_fn=None, say_fn=None) -> dict:
    """Run a strictly read-only, max-2-round team huddle where cleared agents motivate and agree on roles."""
    ucfg = ucfg or load_user()
    ledger = ledger or _open_ledger()
    root = gitx.toplevel(project_path.expanduser().resolve())
    cfg = load_project(root)
    if not cfg:
        raise Fail(f"{root} has no AI Studio project layer (run: aistudio init {root})")
    store = store or _open_store(cfg["id"])

    participants = _cleared_participants(ucfg, ledger)
    if len(participants) < 2:
        return {
            "status": "skipped",
            "reason": f"need at least 2 cleared agents to negotiate (available: {', '.join(participants) or 'none'})",
            "participants": participants,
        }

    overrides = get_overrides(store)
    pinned = {r: order[0] for r, order in overrides.items() if r in TEAM_ROLES and order}
    integ_br = cfg.get("integration_branch", "dev")
    tip = gitx.try_rev(root, f"refs/heads/{integ_br}") or gitx.try_rev(root, "HEAD")
    base_row = store.con.execute("SELECT value FROM meta WHERE key='trusted_baseline'").fetchone()
    base_ref = base_row["value"] if base_row else tip
    raw_vis = (gitx.show(root, base_ref, ".ai/VISION.md") if base_ref else None) or (gitx.show(root, tip, ".ai/VISION.md") if tip else None)
    vision = raw_vis.decode("utf-8", errors="replace") if raw_vis else ""
    tree = gitx.ls_tree(root, tip) if tip else []
    tree_summary = "\n".join(tree[:120]) + (f"\n... ({len(tree) - 120} more)" if len(tree) > 120 else "")
    timeout = float((ucfg.get("timeouts") or {}).get("agent", 1800))

    def _run_round(round_num: int, r1_pitches=None, r1_disagreements=None) -> dict[str, dict]:
        eligible = []
        for ag in participants:
            if budget_fn and not budget_fn(ag):
                continue
            eligible.append(ag)
        if not eligible:
            return {}

        def _invoke_one(ag: str):
            prompt_text = prompts.role_negotiate(
                ag, participants, cfg["name"], goal_title, vision, tree_summary,
                pinned, round_num, r1_pitches, r1_disagreements,
            )
            if say_fn:
                say_fn(f"roles negotiate round {round_num} by {ag}")
            r = adapters.make(ag, ucfg["agents"]).invoke(
                "negotiate", False, prompt_text, wt_path, timeout, prompts.ROLE_PROPOSAL_SCHEMA
            )
            return ag, r

        results_map = {}
        if len(eligible) == 1:
            ag, r = _invoke_one(eligible[0])
            results_map[ag] = r
        else:
            with concurrent.futures.ThreadPoolExecutor(max_workers=len(eligible)) as pool:
                futs = [pool.submit(_invoke_one, ag) for ag in eligible]
                for fut in futs:
                    ag, r = fut.result()
                    results_map[ag] = r

        pitches: dict[str, dict] = {}
        for ag in eligible:
            r = results_map[ag]
            ledger.record_usage(cfg["id"], ag, "negotiate", r.secs, r.usage, r.ok)
            if r.ok and isinstance(r.structured, dict):
                pitches[ag] = {
                    "summary": str(r.structured.get("summary") or "").strip(),
                    "assignments": dict(r.structured.get("assignments") or {}),
                    "motivations": dict(r.structured.get("motivations") or {}),
                    "agrees_with_others": bool(r.structured.get("agrees_with_others", True)),
                }
            elif r.kind == "quota":
                ledger.cooldown(ag, r.reset_at or (now() + 1800), r.detail[:200])
        return pitches

    tmp_ctx = None
    created_wt = False
    if worktree is not None:
        wt_path = worktree
    else:
        tmp_ctx = tempfile.TemporaryDirectory(prefix="aistudio-roles-")
        wt_path = Path(tmp_ctx.name) / "wt"
        gitx.add_detached(root, wt_path, tip)
        created_wt = True
    try:
        r1 = _run_round(1)
        if len(r1) < 2:
            return {"status": "failed", "reason": f"only {len(r1)} agent(s) responded in round 1",
                    "participants": participants}
        primary, motivations, disagreements, unanimous = _resolve_consensus(r1, participants, pinned)
        rounds_used = 1
        final_pitches = r1
        method = "unanimous_round_1"
        r2 = {}
        if not unanimous:
            r2 = _run_round(2, r1_pitches=r1, r1_disagreements=disagreements)
            if len(r2) >= 2:
                rounds_used = 2
                final_pitches = r2
                primary, motivations, disagreements2, unanimous2 = _resolve_consensus(r2, participants, pinned)
                method = "agreed_round_2" if unanimous2 else "majority_after_round_2"
                unanimous = unanimous2
                disagreements = disagreements2
            else:
                method = "majority_round_1"
    finally:
        if created_wt:
            gitx.remove_worktree(root, wt_path)
        if tmp_ctx is not None:
            tmp_ctx.cleanup()

    full_assignments, sep_notes = enforce_separation(primary, participants, pinned)
    if sep_notes:
        for note in sep_notes:
            for r in TEAM_ROLES:
                if f"adjusted {r} " in note:
                    motivations[r] = f"{motivations.get(r, '')} [oberoendespärr: {note}]".strip()

    record = {
        "status": "ok",
        "at": stamp(),
        "goal": goal_id or "",
        "goal_title": goal_title or "",
        "participants": participants,
        "rounds": rounds_used,
        "consensus": unanimous,
        "method": method,
        "disagreements": disagreements,
        "separation_notes": sep_notes,
        "pinned": pinned,
        "assignments": full_assignments,
        "primary": {r: full_assignments[r][0] for r in TEAM_ROLES},
        "motivations": motivations,
        "pitches_round_1": r1,
        "pitches_round_2": r2,
    }
    _meta_set(store, META_NEGOTIATION, record)
    store.event("roles_negotiated", goal_id or None, rounds=rounds_used, method=method,
                consensus=unanimous, primary=record["primary"])
    return record


def show_roles(project_path: Path | None = None) -> dict:
    ucfg = load_user()
    root, cfg, store = project_store(project_path, allow_configured_root=True)
    eff, sources = effective_roles(ucfg, store)
    mode = get_mode(ucfg, store)
    neg = get_negotiation(store) if store is not None else None
    return {
        "scope": "project" if cfg else "global",
        "project": cfg["name"] if cfg else "",
        "root": str(root) if root else "",
        "mode": mode,
        "roles": eff,
        "sources": sources,
        "negotiation": neg,
    }


def format_roles(data: dict) -> str:
    lines = []
    if data.get("project"):
        lines.append(f"Rollfördelning för {data['project']} ({data['root']})")
    else:
        lines.append("Global rollfördelning (~/.aistudio/config.json)")
    lines.append(f"Läge: {data['mode']}  ({'teamet förhandlar inför mål' if data['mode'] == 'negotiate' else 'fast/manuell ordning'})")
    lines.append("")
    for r in ALL_ROLES:
        order = data["roles"].get(r) or []
        src = data["sources"].get(r, "global")
        prim = order[0] if order else "-"
        fallbacks = ", ".join(order[1:]) if len(order) > 1 else "-"
        lines.append(f"  {r:<12} {prim:<8} (reserv: {fallbacks:<15})  [{src}]")
    neg = data.get("negotiation")
    if neg and neg.get("status") == "ok":
        lines.append("")
        lines.append(f"Senaste teamförhandling ({neg.get('at', '')[:16]}, {neg.get('rounds')} runda/rundor, {neg.get('method')}):")
        if neg.get("goal_title"):
            lines.append(f"  Mål: {neg['goal']} {neg['goal_title'][:70]}")
        for ag, p in (neg.get("pitches_round_1") or {}).items():
            if p.get("summary"):
                lines.append(f"  [{ag} runda 1] {p['summary']}")
        for ag, p in (neg.get("pitches_round_2") or {}).items():
            if p.get("summary"):
                lines.append(f"  [{ag} runda 2] {p['summary']}")
        lines.append("  Enad motivering per roll:")
        for r in TEAM_ROLES:
            prim = (neg.get("primary") or {}).get(r, "?")
            mot = (neg.get("motivations") or {}).get(r, "")
            lines.append(f"    - {r} -> {prim}: {mot}")
    return "\n".join(lines)
