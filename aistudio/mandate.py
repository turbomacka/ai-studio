"""The product owner's standing decisions. Silence never grants any of them.

D1 to D3  unattended use of each agent on its subscription, after reading the provider's terms
D4        security exceptions for an agent that fails the isolation probes (recommended: none)
D6        automatic release of verified goals to the release branch (never production, never real data)

D5 (budget caps), D7 (network for the dependency step) and D8 (start at sign-in) are settings that only restrict
or that bootstrap asks about directly; they need no entry here.
"""
from __future__ import annotations

from .common import Fail, out, read_json, stamp, write_json
from .config import ensure_user_config, user_config_path

DECISIONS = {
    "claude": ("D1", "Claude Code works unattended on your Claude subscription. Anthropic's usage limits assume "
                     "ordinary, individual use; AI Studio caps calls per 5 hours and per 7 days and never uses an "
                     "API key."),
    "codex": ("D2", "Codex works unattended on your ChatGPT plan, locally on your own machine. OpenAI documents "
                    "codex exec for automation and recommends API keys for shared CI; AI Studio uses neither CI "
                    "nor an API key."),
    "gemini": ("D3", "Antigravity (agy) works unattended on your Google account through its own unmodified CLI, "
                     "which Google's terms from 2026-12-01 allow. AI Studio never touches its sign-in tokens."),
    "release": ("D6", "Goals that pass every check, the independent review and product verification are merged "
                      "to the release branch and tagged. Nothing is deployed and no real data is touched."),
    "github_backup": ("D9", "Automatic backup push of the integration branch (dev) to the project's configured "
                            "GitHub remote after verified integrations. Never pushes main, never force-pushes, "
                            "and never pushes unapproved .github/ workflow changes."),
    "local": ("D10", "Experimental local OpenAI-compatible HTTP models (Ollama / LM Studio on loopback or an "
                     "explicitly configured local LAN/WSL host). Never uses cloud API keys or shell tools, "
                     "and never satisfies Critical cross-vendor review gates alone."),
}
CORE_DECISIONS = ("claude", "codex", "gemini", "release")


def _load() -> dict:
    ensure_user_config()
    return read_json(user_config_path(), {}) or {}


def accepted(cfg: dict, item: str) -> bool:
    return bool((cfg.get("mandate") or {}).get(item))


def accept(items: list) -> list:
    cfg = _load()
    m = cfg.setdefault("mandate", {})
    done = []
    for it in _expand(items):
        if not m.get(it):
            m[it] = {"accepted": stamp(), "decision": DECISIONS[it][0]}
            done.append(it)
    write_json(user_config_path(), cfg)
    return done


def revoke(items: list) -> list:
    cfg = _load()
    m = cfg.setdefault("mandate", {})
    done = [it for it in _expand(items) if m.pop(it, None)]
    write_json(user_config_path(), cfg)
    return done


def exception(agent: str, reason: str | None, remove: bool) -> str:
    if agent not in ("claude", "codex", "gemini", "local"):
        raise Fail(f"unknown agent {agent}")
    cfg = _load()
    ex = cfg.setdefault("security_exceptions", {})
    if remove:
        ex.pop(agent, None)
        msg = f"security exception for {agent} removed"
    else:
        if not reason:
            raise Fail("a security exception needs --reason")
        ex[agent] = {"added": stamp(), "reason": reason}
        msg = (f"security exception for {agent} added (D4). It may now work unattended although it failed an "
               "isolation probe. Remove it with: aistudio mandate exception " + agent + " --remove")
    write_json(user_config_path(), cfg)
    return msg


def _expand(items: list) -> list:
    out_items = []
    for it in items:
        if it == "all":
            out_items += list(CORE_DECISIONS)
        elif it in DECISIONS:
            out_items.append(it)
        else:
            raise Fail(f"unknown decision {it} (use {', '.join(DECISIONS)} or all)")
    return list(dict.fromkeys(out_items))


def show() -> None:
    cfg = _load()
    for item, (code, text) in DECISIONS.items():
        st = (cfg.get("mandate") or {}).get(item)
        out(f"{code} {item:<8} {'accepted ' + st['accepted'] if st else 'OPEN'}")
        out(f"   {text}")
    ex = cfg.get("security_exceptions") or {}
    out(f"D4 security exceptions: {', '.join(ex) if ex else 'none (recommended)'}")
    out("Accept with: aistudio mandate accept claude codex gemini release   (or: accept all)")
