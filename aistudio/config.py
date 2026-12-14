"""User and project configuration. Existing values are never overwritten, only missing keys are added."""
from __future__ import annotations

import copy
import uuid
from pathlib import Path

from .common import home, read_json, write_json

DEFAULT_USER = {
    "agents": {
        "claude": {"bin": "claude", "enabled": True, "model": None, "effort": None},
        "codex": {"bin": "codex", "enabled": True, "model": None, "effort": None},
        "gemini": {"bin": "agy", "enabled": True, "model": None, "effort": None,
                   "write_mode": "accept-edits", "read_mode": "plan", "pty": False},
        "local": {"enabled": False, "url": "http://127.0.0.1:11434/v1", "model": None,
                  "effort": None, "max_turns": 12, "experimental": True},
    },
    # Optional per-role model profiles: {role: {agent: {"model": "...", "effort": "low|medium|high"}}}
    "role_models": {},
    # First choice first. The router skips agents that are missing, unverified, cooling down or over budget.
    "roles": {
        "plan": ["claude", "codex", "gemini"],
        "plan_review": ["codex", "gemini", "claude"],
        "build": ["codex", "claude", "gemini"],
        "test": ["claude", "codex", "gemini"],
        "review": ["codex", "claude", "gemini"],
        "product": ["gemini", "codex", "claude"],
        "arbitrate": ["gemini", "claude", "codex"],
        "ideate": ["claude", "codex", "gemini"],
        "audit": ["claude", "codex", "gemini"],
        "chat": ["claude", "codex", "gemini"],
    },
    # "static" uses configured/manual role order; "negotiate" lets the cleared agents motivate and agree before each goal.
    "role_mode": "static",
    # Conservative limits. Remaining subscription capacity cannot be read reliably, so calls and time are capped.
    "budgets": {
        "task": {"calls": 12, "seconds": 7200},
        "goal": {"calls": 60, "seconds": 43200},
        "project_day": {"calls": 200, "seconds": 86400},
        "agent_window": {"claude": {"calls_5h": 40, "calls_7d": 400},
                         "codex": {"calls_5h": 40, "calls_7d": 400},
                         "gemini": {"calls_5h": 40, "calls_7d": 400},
                         "local": {"calls_5h": 200, "calls_7d": 2000}},
    },
    "timeouts": {"agent": 1800},
    "limits": {"build_attempts": 3, "review_rounds": 2, "max_plan_tasks": 6, "replans": 2, "max_parallel": 3},
    "sandbox": {"backend": "auto", "image": None},
    # Agents allowed unattended although the isolation probe did not pass. Only the product owner adds these.
    "security_exceptions": {},
    # The product owner's standing decisions (aistudio mandate). Empty until accepted; silence grants nothing.
    "mandate": {},
    "notify": "",
    "auto_default_hours": 24,
    "poll_seconds": 60,
    "max_wait_seconds": 900,
    "ideation": {"enabled": True, "interval_days": 7, "max_calls": 2},
    "workspace_dir": "",
    "ui_allowed_hosts": [],
}

DEFAULT_PROJECT = {
    "name": "",
    "integration_branch": "dev",
    "release_branch": "main",
    "prepare": [],
    "prepare_network": False,
    "verify": [],
    "verify_timeout": 900,
    "product_flows": [],
    "product_check": {},
    "critical": [],
    "protected_extra": [],
    "sandbox_tool_dirs": [],
    "check_image": None,
    "review": {"reviewers": 1, "max_diff_lines": 800, "exclude": ["*.lock", "package-lock.json", "pnpm-lock.yaml", "yarn.lock"]},
    "economy_max_lines": 40,
    "auto_release": True,
    "ideation_enabled": True,
}


def deep_merge_missing(target: dict, defaults: dict) -> bool:
    """Add keys from defaults that target lacks. Returns True when something was added."""
    changed = False
    for k, v in defaults.items():
        if k not in target:
            target[k] = copy.deepcopy(v)
            changed = True
        elif isinstance(v, dict) and isinstance(target[k], dict):
            changed = deep_merge_missing(target[k], v) or changed
    return changed


def user_config_path() -> Path:
    return home() / "config.json"


def load_user() -> dict:
    cfg = read_json(user_config_path(), {}) or {}
    merged = copy.deepcopy(cfg)
    deep_merge_missing(merged, DEFAULT_USER)
    return merged


def ensure_user_config() -> tuple:
    """(path, created_or_extended). Keeps every value the user already has."""
    path = user_config_path()
    cfg = read_json(path, None)
    if cfg is None:
        write_json(path, DEFAULT_USER)
        return path, True
    if deep_merge_missing(cfg, DEFAULT_USER):
        write_json(path, cfg)
        return path, True
    return path, False


def load_project(root: Path) -> dict:
    cfg = read_json(root / ".ai" / "project.json", None)
    if cfg is None:
        return None
    merged = copy.deepcopy(cfg)
    deep_merge_missing(merged, DEFAULT_PROJECT)
    return merged


def new_project_config(name: str, verify: list, critical: list, flows: list, prepare: list | None = None,
                       prepare_network: bool = False) -> dict:
    cfg = copy.deepcopy(DEFAULT_PROJECT)
    cfg.update(id=str(uuid.uuid4()), name=name, verify=verify, critical=critical, product_flows=flows,
               prepare=prepare or [], prepare_network=bool(prepare_network))
    return cfg
