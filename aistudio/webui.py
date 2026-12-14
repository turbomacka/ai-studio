"""Loopback HTTP server for the local AI Studio interface (UX 2.0)."""
from __future__ import annotations

import datetime
import html
import http.server
import json
import mimetypes
import os
import re
import secrets
import shutil
import signal
import sqlite3
import subprocess
import sys
import threading
import time
import webbrowser
from pathlib import Path
from urllib.parse import parse_qs, unquote, urlsplit

from . import advisor, common, github, gitx, local_http, preview, project, roles, service
from .conductor import is_running, open_store, state_dir
from .config import ensure_user_config, load_project, load_user, user_config_path
from .store import ledger_init_lock


_HOSTS = ("127.0.0.1", "localhost")
_EMPTY = "Inga AI Studio-projekt hittades. Skapa ett nytt projekt eller öppna en befintlig mapp."
_PROJECT = {"id": str, "name": str}
_WORK_ITEM = {"id": str, "title": str, "status": str}
_QUESTION_TITLES = {
    "release": "Release att godkänna",
    "ideation": "Idéförslag",
    "audit": "Granskningsfynd",
}
_INVALID_REQUEST = "Ogiltig begäran."
_ACTION_FAILED = "Det gick inte att utföra åtgärden."
_CHAT_FAILED = "Rådgivaren kunde inte svara."
_REDACTION_FAILURE = json.dumps({"ok": False, "error": "Svaret kunde inte skyddas."}).encode("utf-8")


class _HttpError(Exception):
    def __init__(self, status, message):
        super().__init__(message)
        self.status = status
        self.message = message


class _RedactionUnavailable(Exception):
    pass


def _reject_json_constant(value):
    raise ValueError(value)


# Each response has a recursive allowlist. A one-element list describes array items.
PUBLIC_FIELDS = {
    "error": {"ok": bool, "error": str},
    "/api/projects": {"ok": bool, "projects": [_PROJECT], "empty": bool, "message": str},
    "/api/inbox": {"ok": bool, "items": [{"id": str, "kind": str, "title": str, "text": str}]},
    "/api/inbox/details": {
        "ok": bool,
        "items": [{
            "id": str, "kind": str, "goal": str, "task": str, "goal_title": str,
            "title": str, "text": str, "consequence": str, "continues": str,
            "recommendation": str, "accept_help": str, "dismiss_help": str,
            "needs_text": bool,
        }],
    },
    "/api/answer": {"ok": bool, "message": str},
    "/api/answer/reply": {"ok": bool, "message": str},
    "/api/chat": {
        "ok": bool, "agent": str, "reply": str, "error": str, "dirty_files": int,
        "proposal": {"title": str, "text": str, "why": str},
    },
    "/api/goal": {"ok": bool, "goal_id": str},
    "/api/goal/park": {"ok": bool, "goal_id": str, "status": str, "closed_questions": [str]},
    "/api/goal/unpark": {"ok": bool, "goal_id": str, "status": str},
    "/api/spark": {"ok": bool, "id": str, "name": str, "path": str},
    "/api/roles": {
        "ok": bool, "status": str, "reason": str, "mode": str, "reviewers": int,
        "roles": dict.fromkeys(roles.ALL_ROLES, [str]),
        "sources": dict.fromkeys(roles.ALL_ROLES, str),
        "negotiation": {
            "status": str, "at": str, "rounds": int, "method": str, "consensus": bool,
            "disagreements": [str],
            "primary": dict.fromkeys(roles.TEAM_ROLES, str),
            "motivations": dict.fromkeys(roles.TEAM_ROLES, str),
            "summaries": [{"agent": str, "round": int, "text": str}],
        },
    },
    "/api/review/config": {"ok": bool, "reviewers": int, "baseline": str},
    "/api/overview": {
        "ok": bool, "empty": bool, "message": str, "id": str, "name": str, "running": bool,
        "counts": dict.fromkeys(
            ("done", "active", "queued", "verified", "release_approved", "blocked", "parked", "open_questions"),
            int,
        ),
        "goals": [_WORK_ITEM], "tasks": [_WORK_ITEM],
        "items": [{"priority": int, "label": str, "command": str}],
        "preview": {"command": str},
        "env": {"sandbox": {"ok": bool, "detail": str}, "approved_agents": [str]},
    },
    "/api/fs/list": {
        "ok": bool, "current": str, "parent": str, "home": str, "workspace": str,
        "dirs": [{"name": str, "path": str, "is_project": bool, "project_name": str}],
        "drives": [{"name": str, "path": str}],
    },
    "/api/workspace": {
        "ok": bool, "workspace": str, "home": str,
        "discovered": [{
            "id": str, "name": str, "path": str, "running": bool,
            "open_questions": int, "done": int, "active": int, "registered": bool,
        }],
    },
    "/api/projects/open": {"ok": bool, "id": str, "name": str, "path": str},
    "/api/projects/inspect": {
        "ok": bool, "path": str, "name": str, "is_git": bool, "has_aistudio": bool,
        "github_slug": str, "stack": str, "prepare": [str], "verify": [str],
        "prepare_network": bool, "has_web_ui": bool,
    },
    "/api/projects/import": {
        "ok": bool, "id": str, "name": str, "path": str,
        "connected_github": bool, "needs_github_connect": bool,
    },
    "/api/github/repos": {
        "ok": bool, "logged_in": bool, "installed": bool, "hint": str,
        "repos": [{"slug": str, "name": str, "private": bool, "url": str, "description": str}],
    },
    "/api/live": {
        "ok": bool, "running": bool, "stage": str, "stage_index": int,
        "steps": [{"key": str, "label": str, "state": str}],
        "events": [{"at": str, "kind": str, "label": str}],
        "timing": [{"kind": str, "label": str, "count": int, "seconds": int}],
        "alerts": [{"kind": str, "task": str, "label": str}],
        "active_calls": [{"agent": str, "role": str, "task": str, "elapsed_s": int, "activity": str}],
        "feed": [{"at": str, "agent": str, "role": str, "task": str, "kind": str, "text": str}],
        "can_preview": bool, "preview_url": str, "preview_path": str,
        "preview_kind": str, "preview_running": bool, "can_vscode": bool,
    },
    "/api/remote": {
        "ok": bool, "allowed_hosts": [str], "active_hosts": [str],
        "tailscale_installed": bool, "tailscale_host": str,
        "notify": str, "port": int, "message": str,
    },
    "/api/notify/test": {"ok": bool, "message": str},
    "/api/preview/start": {"ok": bool, "url": str, "running": bool},
    "/api/preview/stop": {"ok": bool, "running": bool, "message": str},
    "/api/editor/open": {"ok": bool, "message": str, "wsl_path": str},
    "/api/brief": {
        "ok": bool, "vision": str, "requirements": str,
        "critical": [str], "baseline": str, "running": bool,
    },
    "/api/github": {
        "ok": bool, "connected": bool, "state": str, "branch": str,
        "integration_branch": str, "release_branch": str,
        "remote_url": str, "web_url": str, "slug": str,
        "head_sha": str, "remote_sha": str, "ahead": int, "behind": int,
        "dirty": bool, "touches_workflows": bool,
        "unpushed": [{"sha": str, "subject": str}],
        "gh_installed": bool, "gh_logged_in": bool, "gh_user": str, "gh_hint": str,
        "fetch_error": str,
        "auto_backup": bool, "manual_only": bool, "last_sync_at": str,
        "last_backup_error": str, "remote_empty": bool,
        "commands": [{"at": str, "cmd": str}],
    },
    "/api/github/preflight": {
        "ok": bool, "slug": str, "remote_url": str, "remote_empty": bool,
        "branches": [str], "commit_count": int, "file_count": int,
        "commits": [{"sha": str, "subject": str}],
        "touches_workflows": bool,
        "secret_findings": [{"sha": str, "file": str, "kind": str}],
        "large_warnings": [{"path": str, "mb": float}],
        "large_blockers": [{"path": str, "mb": float}],
        "blocked": bool, "block_reason": str,
    },
    "/api/github/pr": {"ok": bool, "url": str, "created": bool, "message": str, "compare_url": str},
    "/api/github/auth": {
        "ok": bool, "status": str, "installed": bool, "logged_in": bool,
        "user": str, "code": str, "url": str, "message": str,
    },
    "/api/roles/models": {
        "ok": bool,
        "models": [{"role": str, "agent": str, "model": str, "effort": str}],
    },
    "/api/local": {
        "ok": bool, "enabled": bool, "url": str, "model": str,
        "reachable": bool, "models": [str], "detail": str, "experimental": bool,
    },
    "/api/telemetry": {
        "ok": bool,
        "models": [{
            "agent": str, "tasks_built": int, "first_pass_pct": int,
            "total_calls": int, "ok_calls": int, "avg_seconds": int,
            "avg_build_seconds": int, "avg_review_seconds": int, "avg_test_seconds": int,
        }],
    },
    "/api/task": {
        "ok": bool, "id": str, "goal": str, "title": str, "status": str, "stage": str,
        "tier": str, "attempts": int, "rounds": int, "builders": [str], "reason": str,
        "objective": str, "files": [str], "acceptance": [str],
        "notes": [{"at": str, "text": str}],
        "events": [{"at": str, "kind": str, "label": str}],
        "diff_stat": str, "diff_truncated": bool,
        "diff_lines": [{"kind": str, "text": str}],
    },
    "/api/run/start": {"ok": bool, "running": bool, "message": str},
    "/api/run/stop": {"ok": bool, "running": bool, "message": str},
}

_CREDENTIAL = re.compile(
    r"(?:sk-|ya29\.|gh[pousr]_|AIza)[A-Za-z0-9_-]+|(?i:\bBearer)[ \t]+[A-Za-z0-9._~+/\-=]+"
)
# A slash alone also occurs in paths. Require a plus sign when matching
# an unlabeled standard Base64 credential.
_BASE64_SECRET = re.compile(
    r"(?<![A-Za-z0-9+/_-])(?=[A-Za-z0-9+/]{32})(?=[A-Za-z0-9/]*\+)"
    r"[A-Za-z0-9+/]+={0,2}(?![A-Za-z0-9+/_=-])"
)


def _project_fields(schema, value):
    if isinstance(schema, dict) and isinstance(value, dict):
        return {
            key: _project_fields(rule, value[key])
            for key, rule in schema.items() if key in value
        }
    if isinstance(schema, list) and isinstance(value, list):
        return [_project_fields(schema[0], item) for item in value]
    if isinstance(schema, type) and type(value) is schema:
        return value
    return None


def public(endpoint, payload):
    """Keep only the fields and value types declared for this response."""
    return _project_fields(PUBLIC_FIELDS[endpoint], payload)


def scrub(value, session_token=""):
    """Redact credentials from strings inside a filtered response."""
    if isinstance(value, dict):
        return {key: scrub(item, session_token) for key, item in value.items()}
    if isinstance(value, list):
        return [scrub(item, session_token) for item in value]
    if isinstance(value, str):
        if session_token:
            value = value.replace(session_token, "[REDACTED]")
        value = _CREDENTIAL.sub("[REDACTED]", common.redact(value))
        return _BASE64_SECRET.sub("[REDACTED]", value)
    return value


def _observation_texts():
    """Read the observation texts without initializing or writing the ledger."""
    try:
        path = common.home() / "ledger.db"
        with ledger_init_lock:
            try:
                path.lstat()
            except FileNotFoundError:
                return ()
            connection = sqlite3.connect(path.absolute().as_uri() + "?mode=ro", uri=True, timeout=0.1)
            try:
                texts = set()
                for (text,) in connection.execute("SELECT text FROM observations"):
                    if not isinstance(text, str):
                        raise ValueError("Invalid observation text")
                    if len(text) >= 8:
                        texts.add(text)
            finally:
                connection.close()
        return tuple(sorted(texts, key=lambda text: (-len(text), text)))
    except Exception as error:
        raise _RedactionUnavailable from error


def _redact_observations(value, texts):
    if isinstance(value, dict):
        return {key: _redact_observations(item, texts) for key, item in value.items()}
    if isinstance(value, list):
        return [_redact_observations(item, texts) for item in value]
    if isinstance(value, str):
        for text in texts:
            value = value.replace(text, "[REDACTED]")
    return value


def _user_home() -> Path:
    return Path.home().resolve()


def _is_wsl() -> bool:
    if os.environ.get("WSL_DISTRO_NAME"):
        return True
    try:
        return "microsoft" in Path("/proc/version").read_text(encoding="utf-8", errors="ignore").lower()
    except OSError:
        return False


def _wsl_drives() -> list[dict]:
    """Return mounted Windows drives (/mnt/c, /mnt/d, ...) on WSL2 only."""
    if not _is_wsl():
        return []
    mnt = Path("/mnt")
    if not mnt.is_dir():
        return []
    drives = []
    for letter in "cdefghijklmnopqrstuvwxyz":
        p = mnt / letter
        try:
            if p.is_dir() and any(p.iterdir()):
                drives.append({"name": f"{letter.upper()}:", "path": str(p.resolve())})
        except OSError:
            continue
    return drives


def _normalize_windows_path(raw: str) -> str:
    """Translate Windows paths like D:\\Projekt\\app to /mnt/d/Projekt/app when running in WSL2."""
    s = (raw or "").strip()
    if _is_wsl():
        m = re.match(r"^([A-Za-z]):[\\/](.*)$", s)
        if m:
            drive = m.group(1).lower()
            rest = m.group(2).replace("\\", "/").lstrip("/")
            return f"/mnt/{drive}/{rest}" if rest else f"/mnt/{drive}"
    return s


def _home_confined(raw_path: str | Path) -> Path:
    """Resolve a path and enforce that it stays strictly inside the user's home directory."""
    if isinstance(raw_path, str) and ("\0" in raw_path or not raw_path.strip()):
        raise _HttpError(400, _INVALID_REQUEST)
    home_dir = _user_home()
    try:
        candidate = Path(raw_path).expanduser().resolve()
    except OSError:
        raise _HttpError(400, _INVALID_REQUEST) from None
    if not candidate.is_relative_to(home_dir):
        raise _HttpError(403, "Åtkomst utanför hemkatalogen är inte tillåten.")
    return candidate


def _import_source_confined(raw_path: str | Path) -> tuple[Path, Path]:
    """Resolve an import source path inside home OR (on WSL2) inside a mounted Windows drive /mnt/[a-z]."""
    if isinstance(raw_path, str):
        if "\0" in raw_path or not raw_path.strip():
            raise _HttpError(400, _INVALID_REQUEST)
        raw_path = _normalize_windows_path(raw_path)
    home_dir = _user_home()
    try:
        candidate = Path(raw_path).expanduser().resolve()
    except OSError:
        raise _HttpError(400, _INVALID_REQUEST) from None
    if candidate.is_relative_to(home_dir):
        return candidate, home_dir
    for drv in _wsl_drives():
        root = Path(drv["path"])
        if candidate.is_relative_to(root):
            return candidate, root
    raise _HttpError(403, "Åtkomst utanför hemkatalogen eller tillåtna Windows-enheter är inte tillåten.")


def _workspace_dir() -> Path:
    home_dir = _user_home()
    ucfg = load_user()
    raw = str(ucfg.get("workspace_dir") or "").strip()
    if raw:
        try:
            cand = Path(raw).expanduser().resolve()
            if cand.is_relative_to(home_dir):
                return cand
        except OSError:
            pass
    return (home_dir / "projekt").resolve()


def _scan_workspace(ws: Path, known_ids: set[str]) -> list[dict]:
    """Scan workspace up to depth 2 for AI Studio projects (.ai/project.json), strictly inside home."""
    home_dir = _user_home()
    if not ws.is_dir() or not ws.is_relative_to(home_dir):
        return []
    found: dict[str, dict] = {}

    def _inspect(folder: Path, depth: int) -> None:
        try:
            resolved = folder.resolve()
            if not resolved.is_relative_to(home_dir):
                return
        except OSError:
            return
        cfg = load_project(resolved)
        if cfg and cfg.get("id"):
            pid = str(cfg["id"])
            if pid not in found:
                running = is_running(pid)
                open_q, done_g, active_g = 0, 0, 0
                try:
                    st = open_store(pid)
                    try:
                        open_q = len(st.questions("open"))
                        gs = st.goals()
                        done_g = sum(1 for g in gs if g["status"] == "done")
                        active_g = sum(1 for g in gs if g["status"] in ("active", "queued", "verified", "release_approved"))
                    finally:
                        st.close()
                except Exception:
                    pass
                found[pid] = {
                    "id": pid,
                    "name": str(cfg.get("name") or resolved.name),
                    "path": str(resolved),
                    "running": running,
                    "open_questions": open_q,
                    "done": done_g,
                    "active": active_g,
                    "registered": pid in known_ids,
                }
            return
        if depth >= 2:
            return
        try:
            children = sorted(resolved.iterdir(), key=lambda p: p.name.lower())
        except OSError:
            return
        for child in children[:120]:
            if child.name.startswith(".") or child.name in ("node_modules", "__pycache__", ".venv", "venv"):
                continue
            try:
                if child.is_dir():
                    _inspect(child, depth + 1)
            except OSError:
                continue

    _inspect(ws, 0)
    return list(found.values())


def _fs_list(raw_dir: str | None, *, allow_wsl_drives: bool = False) -> dict:
    """List subdirectories inside home (or WSL Windows drives when allow_wsl_drives=True); never files, never dotfiles."""
    home_dir = _user_home()
    ws = _workspace_dir()
    if raw_dir:
        if allow_wsl_drives:
            target, root_bound = _import_source_confined(raw_dir)
        else:
            target, root_bound = _home_confined(raw_dir), home_dir
    else:
        target = ws if ws.is_dir() else home_dir
        root_bound = home_dir
    if not target.is_dir():
        raise _HttpError(404, "Mappen finns inte.")
    dirs = []
    try:
        entries = sorted(target.iterdir(), key=lambda p: p.name.lower())
    except OSError:
        raise _HttpError(403, "Mappen kunde inte läsas.") from None
    for entry in entries:
        if entry.name.startswith("."):
            continue
        try:
            if not entry.is_dir():
                continue
            resolved = entry.resolve()
            if not resolved.is_relative_to(root_bound):
                continue
        except OSError:
            continue
        cfg = load_project(resolved)
        dirs.append({
            "name": entry.name,
            "path": str(resolved),
            "is_project": bool(cfg and cfg.get("id")),
            "project_name": str(cfg.get("name") or "") if (cfg and cfg.get("id")) else "",
        })
        if len(dirs) >= 200:
            break
    parent = str(target.parent) if target != root_bound and target.parent.is_relative_to(root_bound) else ""
    return {
        "ok": True,
        "current": str(target),
        "parent": parent,
        "home": str(home_dir),
        "workspace": str(ws),
        "dirs": dirs,
        "drives": _wsl_drives() if allow_wsl_drives else [],
    }


def _projects(project_arg):
    """Index the configured roots by project ID in selection order."""
    projects = {}
    loaded = {}
    cwd = Path.cwd()
    for candidates in ((project_arg,), (cwd, *cwd.parents), *((p,) for p in service.registered())):
        for candidate in candidates:
            if not candidate:
                continue
            root = Path(candidate).expanduser().resolve()
            if root not in loaded:
                loaded[root] = load_project(root)
            cfg = loaded[root]
            if cfg and cfg.get("id"):
                projects.setdefault(cfg["id"], (root, cfg))
                break
    return projects


def _project_index(server):
    projects = _projects(server.project)
    for candidate in server.extra_roots:
        root = Path(candidate).expanduser().resolve()
        cfg = load_project(root)
        if cfg and cfg.get("id"):
            projects.setdefault(cfg["id"], (root, cfg))
    return projects


def _resolve_project(server, project_id):
    # Clients only ever see scrubbed IDs, so an ID that scrubbing would alter is not addressable.
    if (isinstance(project_id, str) and project_id
            and scrub(project_id, server.session_token) == project_id):
        selected = _project_index(server).get(project_id)
        if selected is not None:
            return selected
    raise _HttpError(404, "Projektet finns inte.")


def _overview(root, cfg):
    guide = advisor.guide_project(root)
    env = guide["env"]
    store = open_store(cfg["id"])
    try:
        goals, tasks = store.goals(), store.tasks()
    finally:
        store.close()
    return {
        "ok": True, "empty": False, "id": cfg["id"], "name": cfg["name"],
        "running": guide.get("running", False), "counts": guide.get("counts", {}),
        "goals": goals, "tasks": tasks, "items": guide["items"],
        "preview": advisor.preview_hints(root, cfg),
        "env": {
            "sandbox": {"ok": env["sandbox_backend"] != "none", "detail": env["sandbox_detail"]},
            "approved_agents": [a for a in ("claude", "codex", "gemini") if a in env["cleared_agents"]],
        },
    }


_STEP_DEFS = (
    ("plan", "Plan"),
    ("build", "Bygg"),
    ("test", "Test"),
    ("review", "Granskning"),
    ("release", "Release"),
)
_STAGE_MAP = {
    "plan": 0, "plan_review": 0, "negotiate": 0,
    "build": 1, "verify": 1,
    "tests": 2, "test": 2,
    "review": 3, "integrate": 3, "product": 3,
    "done": 4, "release": 4,
}
_EVENT_LABELS = {
    "run_start": "Körning startad",
    "run_stop": "Körning stoppad",
    "roles_negotiated": "Teamet enades om roller",
    "plan_locked": "Plan låst",
    "task_done": "Uppgift klar",
    "task_blocked": "Uppgift väntar på beslut",
    "product_verified": "Produktgranskning klar",
    "released": "Släppt till main",
    "release_approved": "Release godkänd",
    "ideated": "Nya förslag skapade",
    "audited": "Granskning klar",
    "goal_queued": "Nytt mål i kö",
    "goal_parked": "Mål parkerat",
    "goal_unparked": "Mål återaktiverat",
    "review_degraded": "Granskning kördes med 1 modell (fallback)",
    "question": "Ny fråga i inkorgen",
    "replanned": "Uppgift delad via omplanering",
    "verified_cached": "Verifiering återanvänd från cache",
    "plan_draft_waiting": "Plan väntar på godkännande",
    "plan_approved": "Plan godkänd",
    "owner_note": "Vägledning tillagd",
}
_TIMING_LABELS = {
    "build": "Bygg",
    "verify": "Sandlåda",
    "test": "Tester",
    "review": "Granskning",
    "plan": "Planering",
    "plan_review": "Plangranskning",
    "product": "Produktkontroll",
    "ideate": "Idéer",
}


def _preview_web_root(root: Path) -> Path | None:
    """Return the static web root (containing index.html) strictly inside project root, or None."""
    try:
        base = root.resolve()
    except OSError:
        return None
    for rel in (".", "dist", "public"):
        cand = (base / rel).resolve()
        if not cand.is_relative_to(base):
            continue
        idx = cand / "index.html"
        try:
            if idx.is_file() and idx.resolve().is_relative_to(cand):
                return cand
        except OSError:
            continue
    return None


_PREVIEW_MIME_OVERRIDES = {
    ".html": "text/html; charset=utf-8",
    ".htm": "text/html; charset=utf-8",
    ".js": "text/javascript; charset=utf-8",
    ".mjs": "text/javascript; charset=utf-8",
    ".css": "text/css; charset=utf-8",
    ".json": "application/json; charset=utf-8",
    ".svg": "image/svg+xml",
    ".wasm": "application/wasm",
    ".txt": "text/plain; charset=utf-8",
}


def _make_preview_handler(web_root: Path):
    root_resolved = web_root.resolve()

    class _PreviewHandler(http.server.BaseHTTPRequestHandler):
        timeout = 10

        def log_message(self, format, *args):
            pass

        def _serve_file(self, send_body: bool):
            raw_path = unquote(urlsplit(self.path).path)
            if "\0" in raw_path:
                self.send_error(400)
                return
            parts = [p for p in raw_path.split("/") if p]
            if any(p in (".", "..") or p.startswith(".") for p in parts):
                self.send_error(403)
                return
            target = root_resolved.joinpath(*parts) if parts else (root_resolved / "index.html")
            try:
                resolved = target.resolve()
            except OSError:
                self.send_error(404)
                return
            if not resolved.is_relative_to(root_resolved):
                self.send_error(403)
                return
            if resolved.is_dir():
                resolved = (resolved / "index.html").resolve()
                if not resolved.is_relative_to(root_resolved):
                    self.send_error(403)
                    return
            if not resolved.is_file():
                self.send_error(404)
                return
            ctype = _PREVIEW_MIME_OVERRIDES.get(resolved.suffix.lower())
            if not ctype:
                ctype = mimetypes.guess_type(str(resolved))[0] or "application/octet-stream"
            try:
                data = resolved.read_bytes()
            except OSError:
                self.send_error(403)
                return
            self.send_response(200)
            self.send_header("Content-Type", ctype)
            self.send_header("Content-Length", str(len(data)))
            self.send_header("Cache-Control", "no-store")
            self.send_header("X-Content-Type-Options", "nosniff")
            self.send_header("Referrer-Policy", "no-referrer")
            self.end_headers()
            if send_body:
                self.wfile.write(data)

        def do_GET(self):
            self._serve_file(True)

        def do_HEAD(self):
            self._serve_file(False)

    return _PreviewHandler


def _start_preview_server(server, root: Path, cfg: dict) -> str:
    """Start or reuse a loopback-only static HTTP server for a web project."""
    web_root = _preview_web_root(root)
    if web_root is None:
        raise _HttpError(400, "Projektet saknar en index.html att förhandsvisa.")
    pid = cfg["id"]
    with server._preview_lock:
        existing = server._preview_servers.get(pid)
        if existing is not None:
            httpd, thread, url, prev_root = existing
            if thread.is_alive() and prev_root == web_root:
                return url
            try:
                httpd.shutdown()
                httpd.server_close()
            except Exception:
                pass
            server._preview_servers.pop(pid, None)
        httpd = http.server.ThreadingHTTPServer(("127.0.0.1", 0), _make_preview_handler(web_root))
        httpd.daemon_threads = True
        url = f"http://127.0.0.1:{httpd.server_port}/"
        thread = threading.Thread(target=httpd.serve_forever, kwargs={"poll_interval": 0.2}, daemon=True)
        thread.start()
        server._preview_servers[pid] = (httpd, thread, url, web_root)
        return url


def _preview_url_for(server, pid: str) -> str:
    if server is None or not hasattr(server, "_preview_lock"):
        return ""
    with server._preview_lock:
        existing = server._preview_servers.get(pid)
        if existing is not None and existing[1].is_alive():
            return existing[2]
    return ""


def _live_payload(root, cfg, server=None) -> dict:
    """Return pipeline stepper state, aggregate timing, and recent sanitized events (never observations)."""
    running = is_running(cfg["id"])
    store = open_store(cfg["id"])
    try:
        goals = store.goals()
        tasks = store.tasks()
        rows = store.con.execute(
            "SELECT ts, kind, goal, task, data FROM events ORDER BY id DESC LIMIT 12"
        ).fetchall()
        timing_rows = store.con.execute(
            "SELECT kind, COUNT(*) AS n, "
            "SUM(CASE WHEN ended > started THEN ended - started ELSE 0 END) AS secs "
            "FROM ops WHERE ended IS NOT NULL GROUP BY kind ORDER BY secs DESC"
        ).fetchall()
    finally:
        store.close()

    stage_idx = -1
    stage_key = "idle"
    active_goal = next((g for g in reversed(goals) if g["status"] in ("active", "verified", "release_approved", "queued")), None)
    if active_goal:
        if active_goal["status"] in ("verified", "release_approved"):
            stage_idx, stage_key = 4, "release"
        elif active_goal["status"] == "queued":
            stage_idx, stage_key = 0, "plan"
        else:
            doing = next((t for t in tasks if t["goal"] == active_goal["id"] and t["status"] == "doing"), None)
            if doing:
                st = str(doing.get("stage") or "build")
                stage_idx = _STAGE_MAP.get(st, 1)
                stage_key = _STEP_DEFS[stage_idx][0]
            else:
                g_tasks = [t for t in tasks if t["goal"] == active_goal["id"]]
                if g_tasks and all(t["status"] in ("done", "replaced") for t in g_tasks):
                    stage_idx, stage_key = 4, "release"
                elif g_tasks:
                    stage_idx, stage_key = 1, "build"
                else:
                    stage_idx, stage_key = 0, "plan"
    elif any(g["status"] == "done" for g in goals):
        stage_idx, stage_key = 5, "done"

    steps = []
    for idx, (key, label) in enumerate(_STEP_DEFS):
        if stage_idx >= 5 or idx < stage_idx:
            state = "done"
        elif idx == stage_idx:
            state = "active" if running else "current"
        else:
            state = "pending"
        steps.append({"key": key, "label": label, "state": state})

    events = []
    for row in rows:
        kind = str(row["kind"] or "")
        if kind not in _EVENT_LABELS:
            continue
        ts = float(row["ts"] or 0)
        at = datetime.datetime.fromtimestamp(ts).strftime("%H:%M") if ts else ""
        ref = " ".join(x for x in (row["goal"], row["task"]) if x)
        base_lbl = _EVENT_LABELS[kind]
        label = f"{base_lbl} ({ref})" if ref else base_lbl
        events.append({"at": at, "kind": kind, "label": label})

    timing = []
    for tr in timing_rows:
        kind = str(tr["kind"] or "")
        secs = int(round(float(tr["secs"] or 0)))
        if kind in _TIMING_LABELS and secs > 0:
            timing.append({
                "kind": kind,
                "label": _TIMING_LABELS[kind],
                "count": int(tr["n"] or 0),
                "seconds": secs,
            })

    alerts = []
    now_ts = time.time()
    for g in goals:
        if g["status"] == "plan_draft":
            alerts.append({"kind": "plan_draft", "task": g["id"], "label": f"Plan för {g['id']} väntar på ditt godkännande"})
    for t in tasks:
        if t["status"] == "doing" and int(t.get("rounds") or 0) >= 2:
            alerts.append({"kind": "review_loop", "task": t["id"],
                           "label": f"{t['id']} har gått {int(t['rounds'])} granskningsrundor"})
        elif t["status"] == "doing" and not running and (now_ts - float(t.get("updated") or now_ts)) > 900:
            alerts.append({"kind": "stale", "task": t["id"],
                           "label": f"{t['id']} påbörjad men teamet står stilla"})

    static_root = _preview_web_root(root)
    dyn_spec = preview.parse_dynamic_spec(cfg)
    force_dyn = bool(isinstance((cfg.get("product_check") or {}).get("ui"), dict)
                     and (cfg["product_check"]["ui"].get("mode") == "dynamic"))
    if dyn_spec is not None and (static_root is None or force_dyn):
        preview_kind = "dynamic"
    elif static_root is not None:
        preview_kind = "static"
    else:
        preview_kind = ""
    can_preview = bool(preview_kind)
    preview_url = _preview_url_for(server, cfg["id"]) if preview_kind == "static" else ""
    preview_path = f"/preview/{cfg['id']}/" if can_preview else ""
    if preview_kind == "dynamic":
        preview_running = bool(server is not None and hasattr(server, "_dyn_previews")
                               and server._dyn_previews.is_running(cfg["id"]))
        if preview_running:
            preview_url = preview_path
    else:
        preview_running = bool(preview_url)
    active_calls, feed = _read_live_state(cfg["id"], running)
    return {
        "ok": True,
        "running": running,
        "stage": stage_key,
        "stage_index": stage_idx,
        "steps": steps,
        "events": events[:8],
        "timing": timing[:6],
        "alerts": alerts[:6],
        "active_calls": active_calls,
        "feed": feed,
        "can_preview": can_preview,
        "preview_url": preview_url,
        "preview_path": preview_path,
        "preview_kind": preview_kind,
        "preview_running": preview_running,
        "can_vscode": bool(shutil.which("code")),
    }


def _read_live_state(project_id: str, running: bool) -> tuple[list[dict], list[dict]]:
    """Read atomic live.json ringbuffer for active agent calls and recent redacted reasoning/tool steps."""
    path = state_dir(project_id) / "live.json"
    try:
        if not path.is_file():
            return [], []
        raw = json.loads(path.read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return [], []
    if not isinstance(raw, dict):
        return [], []
    now_ts = time.time()
    active_calls = []
    if running and isinstance(raw.get("active"), list):
        for item in raw["active"][:8]:
            if not isinstance(item, dict):
                continue
            started = float(item.get("started") or now_ts)
            elapsed = max(0, int(now_ts - started))
            active_calls.append({
                "agent": str(item.get("agent") or "")[:24],
                "role": str(item.get("role") or "")[:24],
                "task": str(item.get("task") or "")[:32],
                "elapsed_s": elapsed,
                "activity": str(item.get("activity") or "Arbetar…")[:220],
            })
    feed = []
    if isinstance(raw.get("feed"), list):
        for item in reversed(raw["feed"][-20:]):
            if not isinstance(item, dict):
                continue
            text = str(item.get("text") or "").strip()[:220]
            if not text:
                continue
            feed.append({
                "at": str(item.get("at") or "")[:12],
                "agent": str(item.get("agent") or "")[:24],
                "role": str(item.get("role") or "")[:24],
                "task": str(item.get("task") or "")[:32],
                "kind": str(item.get("kind") or "thought")[:24],
                "text": text,
            })
    return active_calls, feed


def _telemetry_payload() -> dict:
    """Aggregate objective per-model performance from ledger.db outcomes & usage (never observations)."""
    path = common.home() / "ledger.db"
    stats = {
        a: {
            "agent": a, "tasks_built": 0, "_first_pass": 0,
            "total_calls": 0, "ok_calls": 0, "_total_s": 0.0,
            "_build_s": 0.0, "_build_n": 0,
            "_review_s": 0.0, "_review_n": 0,
            "_test_s": 0.0, "_test_n": 0,
        }
        for a in ("claude", "codex", "gemini")
    }
    with ledger_init_lock:
        if path.exists():
            con = sqlite3.connect(path.absolute().as_uri() + "?mode=ro", uri=True, timeout=0.5)
            con.row_factory = sqlite3.Row
            try:
                for row in con.execute("SELECT agent, role, seconds, ok FROM usage"):
                    ag = str(row["agent"] or "")
                    if ag not in stats:
                        continue
                    s = stats[ag]
                    sec = float(row["seconds"] or 0.0)
                    s["total_calls"] += 1
                    if row["ok"]:
                        s["ok_calls"] += 1
                    s["_total_s"] += sec
                    role = str(row["role"] or "")
                    if role == "build":
                        s["_build_s"] += sec
                        s["_build_n"] += 1
                    elif role == "review":
                        s["_review_s"] += sec
                        s["_review_n"] += 1
                    elif role == "test":
                        s["_test_s"] += sec
                        s["_test_n"] += 1
                for row in con.execute("SELECT builders, attempts, review_rounds, status FROM outcomes"):
                    try:
                        blds = json.loads(row["builders"] or "[]")
                    except (TypeError, ValueError):
                        blds = []
                    first_pass = (row["status"] == "done" and int(row["attempts"] or 0) <= 1
                                  and int(row["review_rounds"] or 0) <= 1)
                    for ag in set(blds):
                        if ag in stats:
                            stats[ag]["tasks_built"] += 1
                            if first_pass:
                                stats[ag]["_first_pass"] += 1
            finally:
                con.close()
    models = []
    for ag in ("claude", "codex", "gemini"):
        s = stats[ag]
        tb = s["tasks_built"]
        tc = s["total_calls"]
        models.append({
            "agent": ag,
            "tasks_built": tb,
            "first_pass_pct": int(round(100 * s["_first_pass"] / tb)) if tb else -1,
            "total_calls": tc,
            "ok_calls": s["ok_calls"],
            "avg_seconds": int(round(s["_total_s"] / tc)) if tc else 0,
            "avg_build_seconds": int(round(s["_build_s"] / s["_build_n"])) if s["_build_n"] else 0,
            "avg_review_seconds": int(round(s["_review_s"] / s["_review_n"])) if s["_review_n"] else 0,
            "avg_test_seconds": int(round(s["_test_s"] / s["_test_n"])) if s["_test_n"] else 0,
        })
    return {"ok": True, "models": models}


def _task_diff(root: Path, cfg: dict, tid: str, done_commit: str | None) -> tuple[str, bool, list[dict]]:
    """Return read-only (diff_stat, truncated, diff_lines) for a task's commit or active branch."""
    if not (root / ".git").exists():
        return "", False, []
    integ = str(cfg.get("integration_branch") or "dev")
    raw_stat = ""
    raw_diff = ""
    try:
        if done_commit and gitx.try_rev(root, done_commit):
            parent = gitx.try_rev(root, f"{done_commit}^")
            if parent:
                raw_stat = gitx.git(["diff", "--no-ext-diff", "--shortstat", f"{parent}..{done_commit}"], root).strip()
                raw_diff = gitx.git(["diff", "--no-ext-diff", "--unified=3", f"{parent}..{done_commit}"], root)
            else:
                raw_stat = gitx.git(["show", "--no-ext-diff", "--format=", "--shortstat", done_commit], root).strip()
                raw_diff = gitx.git(["show", "--no-ext-diff", "--format=", "--unified=3", done_commit], root)
        else:
            tbranch = f"aistudio/{tid}"
            if gitx.branch_exists(root, tbranch):
                base = gitx.git(["merge-base", integ, tbranch], root).strip() if gitx.branch_exists(root, integ) else ""
                if base:
                    raw_stat = gitx.git(["diff", "--no-ext-diff", "--shortstat", f"{base}..{tbranch}"], root).strip()
                    raw_diff = gitx.git(["diff", "--no-ext-diff", "--unified=3", f"{base}..{tbranch}"], root)
    except Exception:
        return "", False, []
    if not raw_diff:
        return raw_stat, False, []
    max_lines = 350
    all_lines = raw_diff.splitlines()
    truncated = len(all_lines) > max_lines
    parsed = []
    for ln in all_lines[:max_lines]:
        if ln.startswith(("diff --git ", "+++ ", "--- ", "index ", "new file ", "deleted file ")):
            kind = "hdr"
        elif ln.startswith("@@"):
            kind = "hunk"
        elif ln.startswith("+"):
            kind = "add"
        elif ln.startswith("-"):
            kind = "del"
        else:
            kind = "ctx"
        parsed.append({"kind": kind, "text": ln[:400]})
    return raw_stat, truncated, parsed


def _task_detail_payload(root: Path, cfg: dict, tid: str) -> dict:
    """Return sanitized task contract, metadata, owner notes, read-only code diff, and timeline events."""
    if not isinstance(tid, str) or not 1 <= len(tid) <= 32:
        raise _HttpError(400, _INVALID_REQUEST)
    store = open_store(cfg["id"])
    try:
        t = store.task(tid)
        if not t:
            raise _HttpError(404, "Uppgiften finns inte.")
        g = store.goal(t["goal"]) or {}
        ev_rows = store.con.execute(
            "SELECT ts, kind, data FROM events WHERE task=? ORDER BY id DESC LIMIT 15", (tid,)
        ).fetchall()
    finally:
        store.close()

    done_commit = None
    for row in ev_rows:
        if row["kind"] == "task_done" and row["data"]:
            try:
                d = json.loads(row["data"])
                if isinstance(d, dict) and d.get("commit"):
                    done_commit = str(d["commit"])
                    break
            except ValueError:
                pass

    contract = {}
    ref = g.get("trusted_ref")
    if ref and (root / ".git").exists():
        raw = gitx.show(root, ref, f".ai/contracts/{tid}.json")
        if raw:
            try:
                contract = json.loads(raw.decode("utf-8", errors="replace"))
            except ValueError:
                contract = {}
    tdata = t.get("data") or {}
    notes = [
        {"at": str(n.get("at") or "")[:16], "text": str(n.get("text") or "")}
        for n in (tdata.get("owner_notes") or [])
        if isinstance(n, dict) and n.get("text")
    ]
    events = []
    for row in ev_rows:
        kind = str(row["kind"] or "")
        lbl = _EVENT_LABELS.get(kind, kind)
        ts = float(row["ts"] or 0)
        at = datetime.datetime.fromtimestamp(ts).strftime("%H:%M") if ts else ""
        events.append({"at": at, "kind": kind, "label": lbl})
    diff_stat, diff_truncated, diff_lines = _task_diff(root, cfg, tid, done_commit)

    return {
        "ok": True,
        "id": t["id"],
        "goal": str(t.get("goal") or ""),
        "title": str(t.get("title") or ""),
        "status": str(t.get("status") or ""),
        "stage": str(t.get("stage") or ""),
        "tier": str(t.get("tier_final") or t.get("tier") or ""),
        "attempts": int(t.get("attempts") or 0),
        "rounds": int(t.get("rounds") or 0),
        "builders": [str(b) for b in (t.get("builders") or [])],
        "reason": str(t.get("reason") or ""),
        "objective": str(contract.get("objective") or ""),
        "files": [str(f) for f in (contract.get("files") or tdata.get("files") or [])],
        "acceptance": [str(a) for a in (contract.get("acceptance") or [])],
        "notes": notes[-10:],
        "events": events,
        "diff_stat": diff_stat,
        "diff_truncated": diff_truncated,
        "diff_lines": diff_lines,
    }


def _state_signature(cfg: dict) -> str:
    """Tiny content-free signature of project state for SSE change pings (never includes private text)."""
    running = 1 if is_running(cfg["id"]) else 0
    try:
        live_mtime = (state_dir(cfg["id"]) / "live.json").stat().st_mtime_ns
    except OSError:
        live_mtime = 0
    store = open_store(cfg["id"])
    try:
        ev = store.con.execute("SELECT COALESCE(MAX(id), 0) FROM events").fetchone()[0]
        qs = store.con.execute("SELECT COUNT(*) FROM questions WHERE status='open'").fetchone()[0]
        ts = store.con.execute("SELECT COALESCE(MAX(updated), 0) FROM tasks").fetchone()[0]
        return f"{running}:{ev}:{qs}:{int(ts)}:{live_mtime}"
    finally:
        store.close()


_INBOX_HELP = {
    "release": (
        False,
        "Släpper den verifierade versionen till main.",
        "Avvaktar – inget släpps till main ännu.",
    ),
    "ideation": (
        False,
        "Lägger till förslaget som ett nytt mål i kön.",
        "Avfärdar idén (inget mål skapas).",
    ),
    "audit": (
        False,
        "Lägger till en rättningsuppgift som ett nytt mål i kön.",
        "Avfärdar granskningsfyndet (inget ändras).",
    ),
    "plan_approval": (
        False,
        "Godkänner planen så att teamet kan börja bygga.",
        "Pausar målet så att du kan ändra eller formulera om det.",
    ),
    "budget": (
        True,
        "Höjer budgeten för målet/uppgiften och återupptar bygget.",
        "Avbryter utan att höja budgeten.",
    ),
    "replan": (
        True,
        "Ger målet en extra omplanering och återupptar bygget.",
        "Avstår extra omplanering.",
    ),
    "defects": (
        True,
        "Ger målet en extra rättningsrunda för produktfynden.",
        "Stänger frågan utan ny rättningsrunda.",
    ),
}
_INBOX_HELP_DEFAULT = (
    True,
    "Svarar med standardrekommendationen och återupptar arbetet.",
    "Stänger frågan utan eget svar – skriv hellre ett tydligt svar ovan eller fråga Rådgivaren.",
)


def _inbox_details(cfg):
    store = open_store(cfg["id"])
    try:
        questions = store.questions("open")
        goals_by_id = {g["id"]: str(g.get("title") or "") for g in store.goals()}
    finally:
        store.close()
    items = []
    for question in questions:
        body = question.get("body")
        if not isinstance(body, dict):
            body = {}
        kind = str(question.get("kind") or "")
        gid = str(question.get("goal") or "")
        tid = str(question.get("task") or "")
        needs_text, accept_help, dismiss_help = _INBOX_HELP.get(kind, _INBOX_HELP_DEFAULT)
        items.append({
            "id": str(question["id"]),
            "kind": kind,
            "goal": gid,
            "task": tid,
            "goal_title": goals_by_id.get(gid, ""),
            "title": str(body.get("title") or _QUESTION_TITLES.get(kind, "Fråga")),
            "text": str(body.get("description") or body.get("goal_text")
                        or question.get("recommendation") or ""),
            "consequence": str(body.get("consequence") or ""),
            "continues": str(body.get("continues") or ""),
            "recommendation": str(question.get("recommendation") or ""),
            "accept_help": accept_help,
            "dismiss_help": dismiss_help,
            "needs_text": needs_text,
        })
    return {"ok": True, "items": items}


def _inbox(cfg):
    store = open_store(cfg["id"])
    try:
        questions = store.questions("open")
    finally:
        store.close()
    items = []
    for question in questions:
        body = question.get("body")
        if not isinstance(body, dict):
            body = {}
        kind = question["kind"]
        items.append({
            "id": question["id"],
            "kind": kind,
            "title": str(body.get("title") or _QUESTION_TITLES.get(kind, "Fråga")),
            "text": str(body.get("description") or body.get("goal_text")
                        or question.get("recommendation") or ""),
        })
    return {"ok": True, "items": items}


def _spawn_team_run(root: Path, cfg: dict, hours: float = 2.0, negotiate_roles: bool = False) -> bool:
    """Launch `aistudio run` detached in the background for this project."""
    if is_running(cfg["id"]):
        return True
    sdir = state_dir(cfg["id"])
    sdir.mkdir(parents=True, exist_ok=True)
    pkg_parent = Path(__file__).resolve().parent.parent
    if pkg_parent.is_file():  # running inside aistudio.pyz
        cmd = [sys.executable, "-I", str(pkg_parent), "run", "--project", str(root), "--hours", str(hours)]
    else:
        cmd = [sys.executable, "-m", "aistudio", "run", "--project", str(root), "--hours", str(hours)]
    if negotiate_roles:
        cmd.append("--negotiate-roles")
    log_path = sdir / "run.log"
    with log_path.open("a", encoding="utf-8") as logf:
        subprocess.Popen(
            cmd,
            cwd=str(root),
            stdin=subprocess.DEVNULL,
            stdout=logf,
            stderr=subprocess.STDOUT,
            start_new_session=True,
        )
    return True


def _stop_team_run(cfg: dict, immediate: bool = False) -> None:
    sdir = state_dir(cfg["id"])
    sdir.mkdir(parents=True, exist_ok=True)
    (sdir / "STOP").write_text("stop requested from web ui\n", encoding="utf-8")
    if immediate:
        lock = sdir / "lock"
        if lock.exists():
            try:
                pid = int(lock.read_text(encoding="utf-8").strip() or 0)
                if pid > 0:
                    os.kill(pid, signal.SIGTERM)
            except (ValueError, OSError):
                pass


def _answer(server, body):
    qid, accept = body.get("id", body.get("qid")), body.get("accept")
    if "id" in body and "qid" in body and body["id"] != body["qid"]:
        raise _HttpError(400, _INVALID_REQUEST)
    if not isinstance(qid, str) or not 1 <= len(qid) <= 64 or type(accept) is not bool:
        raise _HttpError(400, _INVALID_REQUEST)
    root, _ = _resolve_project(server, body.get("project"))
    try:
        message = project.answer(root, qid, None, accept=accept, apply_release=accept)
    except project.GoalConflictError as exc:
        raise _HttpError(409, str(exc)) from None
    return 200, "/api/answer", {"ok": True, "message": message}


_answer.fail_message = "Frågan kunde inte besvaras."


def _answer_reply(server, body):
    qid = body.get("id", body.get("qid"))
    text = body.get("text")
    if "id" in body and "qid" in body and body["id"] != body["qid"]:
        raise _HttpError(400, _INVALID_REQUEST)
    if not isinstance(qid, str) or not 1 <= len(qid) <= 64:
        raise _HttpError(400, _INVALID_REQUEST)
    if not isinstance(text, str) or not text.strip() or len(text) > 4000:
        raise _HttpError(400, _INVALID_REQUEST)
    root, _ = _resolve_project(server, body.get("project"))
    try:
        message = project.answer(root, qid, text.strip(), accept=False, apply_release=False)
    except project.GoalConflictError as exc:
        raise _HttpError(409, str(exc)) from None
    return 200, "/api/answer/reply", {"ok": True, "message": message}


_answer_reply.fail_message = "Frågan kunde inte besvaras."


def _roles_payload(root):
    lineup = roles.show_roles(root)
    record = lineup.get("negotiation")
    negotiation = None
    if isinstance(record, dict):
        summaries = []
        for round_num in (1, 2):
            pitches = record.get(f"pitches_round_{round_num}")
            if not isinstance(pitches, dict):
                continue
            for agent, pitch in pitches.items():
                summary = pitch.get("summary") if isinstance(pitch, dict) else None
                if isinstance(summary, str) and summary:
                    summaries.append({"agent": agent, "round": round_num, "text": summary})
        negotiation = {**record, "summaries": summaries}
    cfg = load_project(root) or {}
    rev_n = int((cfg.get("review") or {}).get("reviewers", 1) or 1)
    if (root / ".git").exists():
        integ = str(cfg.get("integration_branch") or "dev")
        ref = gitx.try_rev(root, integ) or gitx.try_rev(root, "HEAD")
        raw_cfg = gitx.show(root, ref, ".ai/project.json") if ref else None
        if raw_cfg:
            try:
                parsed = json.loads(raw_cfg.decode("utf-8", errors="replace"))
                rev_n = int((parsed.get("review") or {}).get("reviewers", rev_n) or 1)
            except (ValueError, TypeError):
                pass
    return {
        "ok": True, "mode": lineup["mode"], "reviewers": 2 if rev_n >= 2 else 1,
        "roles": lineup["roles"], "sources": lineup["sources"], "negotiation": negotiation,
    }


def _review_config_post(server, body):
    reviewers = body.get("reviewers")
    if type(reviewers) is not int or reviewers not in (1, 2):
        raise _HttpError(400, _INVALID_REQUEST)
    root, _ = _resolve_project(server, body.get("project"))
    res = project.set_reviewers(root, reviewers)
    return 200, "/api/review/config", res


_review_config_post.fail_message = "Granskningsinställningen kunde inte sparas."


def _roles_mode(server, body):
    mode = body.get("mode")
    if mode not in roles.ROLE_MODES:
        raise _HttpError(400, _INVALID_REQUEST)
    root, _ = _resolve_project(server, body.get("project"))
    roles.set_mode(mode, root)
    return 200, "/api/roles", _roles_payload(root)


def _roles_set(server, body):
    pairs = body.get("pairs")
    if (not isinstance(pairs, list) or not 1 <= len(pairs) <= 10
            or not all(isinstance(pair, str) for pair in pairs)):
        raise _HttpError(400, _INVALID_REQUEST)
    root, _ = _resolve_project(server, body.get("project"))
    try:
        roles.set_roles(pairs, root)
    except common.Fail:
        raise _HttpError(400, "Ogiltig rollfördelning.") from None
    return 200, "/api/roles", _roles_payload(root)


def _roles_negotiate(server, body):
    root, _ = _resolve_project(server, body.get("project"))
    result = roles.negotiate_roles(root)
    payload = _roles_payload(root)
    payload.update(ok=result["status"] == "ok", status=result["status"])
    if "reason" in result:
        payload["reason"] = result["reason"]
    return 200, "/api/roles", payload


def _chat(server, body):
    message, history = body.get("message"), body.get("history")
    agent, goal_mode = body.get("agent"), body.get("goal_mode")
    if (not isinstance(message, str) or not message.strip() or len(message) > 8000
            or not isinstance(history, list) or len(history) > 20
            or agent not in ("auto", "claude", "codex", "gemini")
            or type(goal_mode) is not bool):
        raise _HttpError(400, _INVALID_REQUEST)
    turns = []
    for turn in history:
        if (not isinstance(turn, dict) or turn.get("role") not in ("user", "assistant")
                or not isinstance(turn.get("text"), str)):
            raise _HttpError(400, _INVALID_REQUEST)
        turns.append({"role": turn["role"], "text": turn["text"]})
    project_id = body.get("project")
    root = _resolve_project(server, project_id)[0] if project_id is not None else None
    result = advisor.chat_turn(
        message, root, turns, None if agent == "auto" else agent, goal_mode, read_only=True,
    )
    payload = {
        "ok": result["ok"],
        "agent": result.get("agent", ""),
        "reply": result.get("reply", ""),
        "dirty_files": int(result.get("dirty_files") or 0),
    }
    if not result["ok"]:
        error = result.get("error")
        payload["error"] = error if isinstance(error, str) and error else _CHAT_FAILED
    structured = result.get("structured")
    if goal_mode and isinstance(structured, dict):
        title, text, why = (structured.get(key) for key in ("title", "goal_text", "why"))
        if isinstance(title, str) and title.strip() and isinstance(text, str) and text.strip():
            payload["proposal"] = {
                "title": title, "text": text, "why": why if isinstance(why, str) else "",
            }
    return 200, "/api/chat", payload


_chat.fail_message = _CHAT_FAILED


def _goal(server, body):
    if body.get("confirmed") is not True:
        raise _HttpError(400, "Målet måste bekräftas.")
    text = body.get("text")
    start = body.get("start", False)
    review_plan = body.get("review_plan", False)
    if (not isinstance(text, str) or len(text) > 4000 or not text.strip()
            or type(start) is not bool or type(review_plan) is not bool):
        raise _HttpError(400, _INVALID_REQUEST)
    root, cfg = _resolve_project(server, body.get("project"))
    goal_id = project.add_goal(root, text, review_plan=True) if review_plan else project.add_goal(root, text)
    if start:
        _spawn_team_run(root, cfg)
    return 200, "/api/goal", {"ok": True, "goal_id": goal_id}


_goal.fail_message = "Målet kunde inte sparas."


def _goal_park(server, body):
    gid = body.get("goal_id", body.get("id"))
    reason = body.get("reason", "")
    if not isinstance(gid, str) or not 1 <= len(gid) <= 64 or not isinstance(reason, str) or len(reason) > 400:
        raise _HttpError(400, _INVALID_REQUEST)
    root, _ = _resolve_project(server, body.get("project"))
    try:
        res = project.park_goal(root, gid, reason=reason)
    except project.GoalConflictError as exc:
        raise _HttpError(409, str(exc)) from None
    return 200, "/api/goal/park", res


_goal_park.fail_message = "Målet kunde inte parkeras."


def _goal_unpark(server, body):
    gid = body.get("goal_id", body.get("id"))
    if not isinstance(gid, str) or not 1 <= len(gid) <= 64:
        raise _HttpError(400, _INVALID_REQUEST)
    root, _ = _resolve_project(server, body.get("project"))
    try:
        res = project.unpark_goal(root, gid)
    except project.GoalConflictError as exc:
        raise _HttpError(409, str(exc)) from None
    return 200, "/api/goal/unpark", res


_goal_unpark.fail_message = "Målet kunde inte återaktiveras."


def _spark(server, body):
    path, prompt = body.get("path"), body.get("prompt")
    stack, ui, name = body.get("stack", "auto"), body.get("ui", False), body.get("name", "")
    start = body.get("start", False)
    if (not isinstance(path, str) or "\0" in path or not Path(path).is_absolute()
            or not isinstance(prompt, str) or stack not in ("auto", "web", "python")
            or type(ui) is not bool or type(start) is not bool or not isinstance(name, str) or len(name) > 80):
        raise _HttpError(400, _INVALID_REQUEST)
    created = project.spark(Path(path), prompt, stack=stack, ui=ui, name=name, build_ui_image=False)
    root = Path(created["root"])
    cfg = load_project(root)
    payload = {"ok": True, "id": cfg["id"], "name": cfg["name"], "path": str(root)}
    server.extra_roots.append(root)
    try:
        if root.resolve().is_relative_to(_user_home()):
            service.register(root)
    except Exception:
        pass
    if start:
        _spawn_team_run(root, cfg)
    return 200, "/api/spark", payload


_spark.fail_message = "Projektet kunde inte skapas."


def _workspace_set(server, body):
    raw = body.get("workspace")
    if not isinstance(raw, str) or not raw.strip():
        raise _HttpError(400, _INVALID_REQUEST)
    ws = _home_confined(raw)
    ws.mkdir(parents=True, exist_ok=True)
    ensure_user_config()
    ucfg = load_user()
    ucfg["workspace_dir"] = str(ws)
    common.write_json(user_config_path(), ucfg)
    known = set(_project_index(server).keys())
    return 200, "/api/workspace", {
        "ok": True, "workspace": str(ws), "home": str(_user_home()),
        "discovered": _scan_workspace(ws, known),
    }


def _projects_import(server, body):
    source_kind = body.get("source_kind")
    remote_url = body.get("remote_url", "")
    source_path = body.get("source_path", "")
    name = body.get("name", "")
    dest_path = body.get("dest_path", "")
    prepare = body.get("prepare")
    verify = body.get("verify")
    prepare_network = body.get("prepare_network", False)
    if (source_kind not in ("github", "local")
            or not isinstance(remote_url, str) or not isinstance(source_path, str)
            or not isinstance(name, str) or len(name) > 80
            or not isinstance(dest_path, str)
            or type(prepare_network) is not bool):
        raise _HttpError(400, _INVALID_REQUEST)
    if prepare is not None and (not isinstance(prepare, list) or not all(isinstance(x, str) for x in prepare) or len(prepare) > 8):
        raise _HttpError(400, _INVALID_REQUEST)
    if verify is not None and (not isinstance(verify, list) or not all(isinstance(x, str) for x in verify) or len(verify) > 8):
        raise _HttpError(400, _INVALID_REQUEST)

    src_resolved = None
    if source_kind == "local":
        src_resolved, _ = _import_source_confined(source_path)
    if dest_path.strip():
        dest_resolved = _home_confined(dest_path.strip())
    else:
        raw_slug = name.strip() or (src_resolved.name if src_resolved else remote_url.rstrip("/").split("/")[-1].removesuffix(".git"))
        slug = re.sub(r"[^a-z0-9_-]+", "-", raw_slug.lower()).strip("-") or "projekt"
        dest_resolved = _home_confined(_workspace_dir() / slug)

    try:
        res = project.import_project(
            source_kind=source_kind,
            dest=dest_resolved,
            remote_url=remote_url,
            source_path=src_resolved,
            name=name.strip(),
            prepare=prepare,
            verify=verify,
            prepare_network=prepare_network,
        )
    except common.Fail as e:
        raise _HttpError(400, str(e)) from None
    imported_root = Path(res["path"])
    if imported_root not in server.extra_roots:
        server.extra_roots.append(imported_root)
    return 200, "/api/projects/import", res


def _projects_open(server, body):
    raw = body.get("path")
    if not isinstance(raw, str) or not raw.strip():
        raise _HttpError(400, _INVALID_REQUEST)
    root = _home_confined(raw)
    cfg = load_project(root)
    if not cfg or not cfg.get("id"):
        raise _HttpError(400, "Mappen innehåller inget AI Studio-projekt (.ai/project.json saknas).")
    service.register(root)
    if root not in server.extra_roots:
        server.extra_roots.append(root)
    return 200, "/api/projects/open", {"ok": True, "id": cfg["id"], "name": cfg["name"], "path": str(root)}


def _run_start(server, body):
    root, cfg = _resolve_project(server, body.get("project"))
    hours = body.get("hours", 2)
    negotiate = body.get("negotiate_roles", False)
    if (isinstance(hours, bool) or not isinstance(hours, (int, float))
            or not 0.1 <= float(hours) <= 24.0 or type(negotiate) is not bool):
        raise _HttpError(400, _INVALID_REQUEST)
    already = is_running(cfg["id"])
    _spawn_team_run(root, cfg, hours=float(hours), negotiate_roles=negotiate)
    msg = "Teamet körs redan." if already else "Teamet har startats i bakgrunden."
    return 200, "/api/run/start", {"ok": True, "running": True, "message": msg}


def _run_stop(server, body):
    root, cfg = _resolve_project(server, body.get("project"))
    now_flag = body.get("now", False)
    if type(now_flag) is not bool:
        raise _HttpError(400, _INVALID_REQUEST)
    _stop_team_run(cfg, immediate=now_flag)
    return 200, "/api/run/stop", {
        "ok": True,
        "running": False,
        "message": "Stoppad omedelbart." if now_flag else "Stoppsignal skickad – teamet avslutar aktuellt steg.",
    }


def _task_note(server, body):
    tid, note = body.get("task"), body.get("note")
    unblock = body.get("unblock", False)
    if (not isinstance(tid, str) or not 1 <= len(tid) <= 32
            or not isinstance(note, str) or not note.strip() or len(note) > 1000
            or type(unblock) is not bool):
        raise _HttpError(400, _INVALID_REQUEST)
    root, cfg = _resolve_project(server, body.get("project"))
    project.add_task_note(root, tid, note, unblock=unblock)
    return 200, "/api/task", _task_detail_payload(root, cfg, tid)


_task_note.fail_message = "Vägledningen kunde inte sparas."


def _role_models_payload(root: Path | None) -> dict:
    ucfg = load_user()
    st = None
    if root is not None:
        cfg = load_project(root)
        if cfg and cfg.get("id"):
            st = open_store(cfg["id"])
    try:
        rm = roles.effective_role_models(ucfg, st)
    finally:
        if st:
            st.close()
    items = []
    for rname in roles.ALL_ROLES:
        for ag, prof in sorted((rm.get(rname) or {}).items()):
            items.append({
                "role": rname,
                "agent": ag,
                "model": str(prof.get("model") or ""),
                "effort": str(prof.get("effort") or ""),
            })
    return {"ok": True, "models": items}


def _roles_models_post(server, body):
    role = body.get("role")
    agent = body.get("agent")
    model = body.get("model", "")
    effort = body.get("effort", "")
    clear = body.get("clear", False)
    if (not isinstance(role, str) or not isinstance(agent, str)
            or not isinstance(model, str) or not isinstance(effort, str)
            or type(clear) is not bool):
        raise _HttpError(400, _INVALID_REQUEST)
    proj_id = body.get("project")
    root = _resolve_project(server, proj_id)[0] if proj_id else None
    try:
        roles.set_role_model(role, agent, model=model or None, effort=effort or None,
                             project_path=root, clear=clear)
    except common.Fail as e:
        raise _HttpError(400, str(e)) from None
    return 200, "/api/roles/models", _role_models_payload(root)


def _local_payload(probe: bool = False) -> dict:
    ucfg = load_user()
    lcfg = dict((ucfg.get("agents") or {}).get("local") or {})
    url = str(lcfg.get("url") or "http://127.0.0.1:11434/v1")
    enabled = bool(lcfg.get("enabled"))
    model = str(lcfg.get("model") or "")
    reachable, models, detail = (False, [], "Lokal modell är avstängd.")
    if probe or enabled:
        reachable, models, detail = local_http.probe_endpoint(url, timeout=4.0)
    return {
        "ok": True,
        "enabled": enabled,
        "url": url,
        "model": model,
        "reachable": reachable,
        "models": models[:30],
        "detail": detail,
        "experimental": True,
    }


def _local_post(server, body):
    enabled = body.get("enabled")
    url = body.get("url")
    model = body.get("model", "")
    if (type(enabled) is not bool or not isinstance(url, str) or not isinstance(model, str)
            or len(model) > 120):
        raise _HttpError(400, _INVALID_REQUEST)
    try:
        clean_url = local_http.validate_local_endpoint(url)
    except common.Fail as e:
        raise _HttpError(400, str(e)) from None
    ensure_user_config()
    ucfg = load_user()
    lcfg = dict((ucfg.get("agents") or {}).get("local") or {})
    lcfg["enabled"] = enabled
    lcfg["url"] = clean_url
    lcfg["model"] = model.strip() or None
    ucfg.setdefault("agents", {})["local"] = lcfg
    common.write_json(user_config_path(), ucfg)
    return 200, "/api/local", _local_payload(probe=True)


def _github_connect(server, body):
    root, cfg = _resolve_project(server, body.get("project"))
    remote_url = body.get("remote_url", "")
    create_name = body.get("create_name", "")
    private = body.get("private", True)
    if (not isinstance(remote_url, str) or not isinstance(create_name, str)
            or type(private) is not bool):
        raise _HttpError(400, _INVALID_REQUEST)
    try:
        info = github.connect(root, cfg, remote_url=remote_url, create_name=create_name, private=private)
    except common.Fail as e:
        raise _HttpError(400, str(e)) from None
    return 200, "/api/github", info


def _github_sync(server, body):
    root, cfg = _resolve_project(server, body.get("project"))
    branch = body.get("branch")
    if branch is not None and not isinstance(branch, str):
        raise _HttpError(400, _INVALID_REQUEST)
    try:
        info = github.sync_pull(root, cfg, branch=branch)
    except common.Fail as e:
        raise _HttpError(400, str(e)) from None
    return 200, "/api/github", info


def _github_push(server, body):
    root, cfg = _resolve_project(server, body.get("project"))
    branch = body.get("branch")
    include_tags = body.get("include_tags", False)
    allow_workflows = body.get("allow_workflows", False)
    if ((branch is not None and not isinstance(branch, str))
            or type(include_tags) is not bool or type(allow_workflows) is not bool):
        raise _HttpError(400, _INVALID_REQUEST)
    try:
        info = github.push_branch(root, cfg, branch=branch, include_tags=include_tags,
                                  allow_workflows=allow_workflows)
    except common.Fail as e:
        raise _HttpError(400, str(e)) from None
    return 200, "/api/github", info


def _github_pr(server, body):
    root, cfg = _resolve_project(server, body.get("project"))
    title = body.get("title", "")
    allow_workflows = body.get("allow_workflows", False)
    if not isinstance(title, str) or len(title) > 160 or type(allow_workflows) is not bool:
        raise _HttpError(400, _INVALID_REQUEST)
    try:
        res = github.create_pr(root, cfg, title=title, allow_workflows=allow_workflows)
    except common.Fail as e:
        raise _HttpError(400, str(e)) from None
    return 200, "/api/github/pr", res


def _github_upload(server, body):
    root, cfg = _resolve_project(server, body.get("project"))
    allow_workflows = body.get("allow_workflows", False)
    if type(allow_workflows) is not bool:
        raise _HttpError(400, _INVALID_REQUEST)
    try:
        info = github.initial_upload(root, cfg, allow_workflows=allow_workflows)
    except common.Fail as e:
        raise _HttpError(400, str(e)) from None
    return 200, "/api/github", info


def _github_settings(server, body):
    root, cfg = _resolve_project(server, body.get("project"))
    auto_backup = body.get("auto_backup")
    manual_only = body.get("manual_only")
    if ((auto_backup is not None and type(auto_backup) is not bool)
            or (manual_only is not None and type(manual_only) is not bool)):
        raise _HttpError(400, _INVALID_REQUEST)
    try:
        info = github.set_settings(root, cfg, auto_backup=auto_backup, manual_only=manual_only)
    except common.Fail as e:
        raise _HttpError(400, str(e)) from None
    return 200, "/api/github", info


def _github_disconnect(server, body):
    root, cfg = _resolve_project(server, body.get("project"))
    try:
        info = github.disconnect(root, cfg)
    except common.Fail as e:
        raise _HttpError(400, str(e)) from None
    return 200, "/api/github", info


def _github_auth_start(server, body):
    try:
        res = server._gh_auth.start()
    except common.Fail as e:
        raise _HttpError(400, str(e)) from None
    return 200, "/api/github/auth", res


def _github_auth_cancel(server, body):
    return 200, "/api/github/auth", server._gh_auth.cancel()


def _brief_save(server, body):
    vision = body.get("vision")
    requirements = body.get("requirements")
    critical = body.get("critical")
    if (not isinstance(vision, str) or not isinstance(requirements, str)
            or (critical is not None and (not isinstance(critical, list) or not all(isinstance(x, str) for x in critical)))):
        raise _HttpError(400, _INVALID_REQUEST)
    root, _ = _resolve_project(server, body.get("project"))
    try:
        res = project.save_brief(root, vision, requirements, critical=critical)
    except common.Fail as e:
        raise _HttpError(400, str(e)) from None
    return 200, "/api/brief", res


def _editor_open(server, body):
    root, cfg = _resolve_project(server, body.get("project"))
    distro = os.environ.get("WSL_DISTRO_NAME") or ""
    wsl_path = f"\\\\wsl$\\{distro}{str(root).replace('/', '\\')}" if distro else str(root)
    code_bin = shutil.which("code")
    if not code_bin:
        raise _HttpError(400, f"VS Code ('code') hittades inte i PATH. Öppna mappen manuellt: {wsl_path}")
    try:
        subprocess.Popen(
            [code_bin, str(root)],
            cwd=str(root),
            stdin=subprocess.DEVNULL,
            stdout=subprocess.DEVNULL,
            stderr=subprocess.DEVNULL,
            start_new_session=True,
        )
    except OSError:
        raise _HttpError(500, "Kunde inte starta VS Code.") from None
    return 200, "/api/editor/open", {
        "ok": True,
        "message": f"Öppnar {cfg['name']} i VS Code…",
        "wsl_path": wsl_path,
    }


_TS_HOST_RE = re.compile(
    r"^[a-z0-9](?:[a-z0-9-]{0,61}[a-z0-9])?"
    r"(?:\.[a-z0-9](?:[a-z0-9-]{0,61}[a-z0-9])?)*\.ts\.net(?::([0-9]{1,5}))?$"
)


def _validate_tailscale_host(raw: str) -> str:
    """Accept ONLY a concrete private Tailscale *.ts.net hostname (no wildcards, no schemes, no public domains)."""
    if not isinstance(raw, str):
        raise common.Fail("Ogiltig Tailscale-adress.")
    val = raw.strip().lower().rstrip(".")
    m = _TS_HOST_RE.fullmatch(val)
    if not m:
        raise common.Fail(
            f"Värdnamnet {raw!r} är inte tillåtet. Endast privata Tailscale-adresser (*.ts.net) får läggas till."
        )
    if m.group(1):
        p = int(m.group(1))
        if not 1 <= p <= 65535:
            raise common.Fail(f"Ogiltig port i värdnamnet {raw!r}.")
    return val


def _detect_tailscale() -> tuple[bool, str]:
    """Read-only check for Tailscale CLI and this device's MagicDNS *.ts.net name."""
    ts_bin = shutil.which("tailscale")
    if not ts_bin:
        return False, ""
    try:
        r = common.run([ts_bin, "status", "--json"], timeout=3)
        if r.code != 0 or not r.stdout.strip():
            return True, ""
        data = json.loads(r.stdout)
        dns = str(((data.get("Self") or {}).get("DNSName")) or "").strip().lower().rstrip(".")
        if dns and _TS_HOST_RE.fullmatch(dns):
            return True, dns
    except Exception:
        pass
    return True, ""


def _apply_allowed_hosts(server, cli_hosts=None) -> list[str]:
    """Rebuild server.local_hosts / server.local_origins from loopback + validated *.ts.net hosts."""
    base_hosts = {f"{name}:{server.server_port}" for name in _HOSTS}
    base_origins = {"http://" + name for name in base_hosts}
    valid_remote: list[str] = []
    seen = set()
    # 1. Saved hosts from user config (skip invalid entries silently on startup)
    saved = load_user().get("ui_allowed_hosts") or []
    if isinstance(saved, list):
        for entry in saved[:10]:
            try:
                h = _validate_tailscale_host(entry)
            except common.Fail:
                continue
            if h not in seen:
                seen.add(h)
                valid_remote.append(h)
    # 2. Explicit CLI --allow-host flags (strictly validated; invalid raises Fail)
    for entry in (cli_hosts or ()):
        h = _validate_tailscale_host(entry)
        if h not in seen:
            seen.add(h)
            valid_remote.append(h)
    for h in valid_remote:
        base_hosts.add(h)
        if ":" not in h:
            base_hosts.add(f"{h}:443")
        base_origins.add("https://" + h)
    server.local_hosts = base_hosts
    server.local_origins = base_origins
    server.allowed_remote_hosts = valid_remote
    return valid_remote


def _remote_payload(server, message: str = "") -> dict:
    ucfg = load_user()
    saved = [str(x) for x in (ucfg.get("ui_allowed_hosts") or []) if isinstance(x, str)]
    ts_installed, ts_host = _detect_tailscale()
    return {
        "ok": True,
        "allowed_hosts": saved,
        "active_hosts": list(getattr(server, "allowed_remote_hosts", [])),
        "tailscale_installed": ts_installed,
        "tailscale_host": ts_host,
        "notify": str(ucfg.get("notify") or ""),
        "port": int(getattr(server, "server_port", 8765)),
        "message": message,
    }


def _remote_config_post(server, body):
    hosts_raw = body.get("allowed_hosts")
    notify_raw = body.get("notify")
    if hosts_raw is not None:
        if not isinstance(hosts_raw, list) or len(hosts_raw) > 5 or not all(isinstance(x, str) for x in hosts_raw):
            raise _HttpError(400, _INVALID_REQUEST)
    if notify_raw is not None and (not isinstance(notify_raw, str) or len(notify_raw) > 200):
        raise _HttpError(400, _INVALID_REQUEST)
    ensure_user_config()
    ucfg = load_user()
    if hosts_raw is not None:
        clean_hosts = []
        for item in hosts_raw:
            t = item.strip()
            if not t:
                continue
            try:
                h = _validate_tailscale_host(t)
            except common.Fail as e:
                raise _HttpError(400, str(e)) from None
            if h not in clean_hosts:
                clean_hosts.append(h)
        ucfg["ui_allowed_hosts"] = clean_hosts
    if notify_raw is not None:
        try:
            ucfg["notify"] = common.normalize_ntfy_target(notify_raw)
        except common.Fail as e:
            raise _HttpError(400, str(e)) from None
    common.write_json(user_config_path(), ucfg)
    _apply_allowed_hosts(server, getattr(server, "_cli_allow_hosts", None))
    return 200, "/api/remote", _remote_payload(server, message="Inställningar sparade.")


def _notify_test_post(server, body):
    notify_raw = body.get("notify")
    if notify_raw is not None:
        if not isinstance(notify_raw, str) or len(notify_raw) > 200:
            raise _HttpError(400, _INVALID_REQUEST)
        try:
            target = common.normalize_ntfy_target(notify_raw)
        except common.Fail as e:
            raise _HttpError(400, str(e)) from None
    else:
        target = str(load_user().get("notify") or "").strip()
    if not target:
        raise _HttpError(400, "Ange ett ntfy-ämne innan du skickar en testnotis.")
    ok, msg = common.send_notification(target, "Testnotis från AI Studio – mobilnotiser fungerar!", allow_command=False)
    if not ok:
        raise _HttpError(400, msg)
    return 200, "/api/notify/test", {"ok": True, "message": msg}


def _use_dynamic_preview(root: Path, cfg: dict) -> bool:
    if preview.parse_dynamic_spec(cfg) is None:
        return False
    force_dyn = bool(isinstance((cfg.get("product_check") or {}).get("ui"), dict)
                     and (cfg["product_check"]["ui"].get("mode") == "dynamic"))
    return _preview_web_root(root) is None or force_dyn


def _preview_start(server, body):
    root, cfg = _resolve_project(server, body.get("project"))
    if _use_dynamic_preview(root, cfg):
        try:
            res = server._dyn_previews.start(root, cfg, load_user())
        except common.Fail as e:
            raise _HttpError(400, str(e)) from None
        return 200, "/api/preview/start", res
    url = _start_preview_server(server, root, cfg)
    return 200, "/api/preview/start", {"ok": True, "url": url, "running": True}


_preview_start.fail_message = "Förhandsvisningen kunde inte startas."


def _preview_stop(server, body):
    _, cfg = _resolve_project(server, body.get("project"))
    pid = cfg["id"]
    stopped = False
    if hasattr(server, "_dyn_previews"):
        stopped = server._dyn_previews.stop(pid) or stopped
    with server._preview_lock:
        entry = server._preview_servers.pop(pid, None)
    if entry is not None:
        httpd, thread, _, _ = entry
        try:
            httpd.shutdown()
            httpd.server_close()
        except Exception:
            pass
        thread.join(timeout=1.0)
        stopped = True
    return 200, "/api/preview/stop", {
        "ok": True,
        "running": False,
        "message": "Förhandsvisningen stoppades." if stopped else "Ingen förhandsvisning var igång.",
    }


POST_ROUTES = {
    "/api/answer": _answer,
    "/api/answer/reply": _answer_reply,
    "/api/roles/mode": _roles_mode,
    "/api/roles/set": _roles_set,
    "/api/roles/negotiate": _roles_negotiate,
    "/api/roles/models": _roles_models_post,
    "/api/review/config": _review_config_post,
    "/api/local": _local_post,
    "/api/chat": _chat,
    "/api/goal": _goal,
    "/api/goal/park": _goal_park,
    "/api/goal/unpark": _goal_unpark,
    "/api/spark": _spark,
    "/api/workspace": _workspace_set,
    "/api/projects/open": _projects_open,
    "/api/projects/import": _projects_import,
    "/api/run/start": _run_start,
    "/api/run/stop": _run_stop,
    "/api/task/note": _task_note,
    "/api/preview/start": _preview_start,
    "/api/preview/stop": _preview_stop,
    "/api/brief": _brief_save,
    "/api/editor/open": _editor_open,
    "/api/remote/config": _remote_config_post,
    "/api/notify/test": _notify_test_post,
    "/api/github/connect": _github_connect,
    "/api/github/sync": _github_sync,
    "/api/github/push": _github_push,
    "/api/github/pr": _github_pr,
    "/api/github/upload": _github_upload,
    "/api/github/settings": _github_settings,
    "/api/github/disconnect": _github_disconnect,
    "/api/github/auth/start": _github_auth_start,
    "/api/github/auth/cancel": _github_auth_cancel,
}


def _page(token):
    return f"""<!doctype html>
<html lang="sv">
<head>
<meta charset="utf-8">
<meta name="viewport" content="width=device-width, initial-scale=1">
<meta name="aistudio-token" content="{html.escape(token, quote=True)}">
<title>AI Studio</title>
<link rel="icon" href="data:,">
""" + r"""
<style>
:root {
    --bg: #f6f7f9;
    --surface: #ffffff;
    --surface-2: #f0f2f5;
    --text: #111827;
    --muted: #4b5563;
    --border: #dfe3e8;
    --border-strong: #c4cbd4;
    --accent: #0f766e;
    --accent-soft: #e6f4f1;
    --run-bg: #166534;
    --run-soft: #dcfce7;
    --warn-bg: #fef3c7;
    --warn-text: #92400e;
    --warn-border: #f59e0b;
    --danger: #b91c1c;
    --danger-soft: #fee2e2;
    --info-soft: #e0e7ff;
    --info-text: #3730a3;
    --radius: 10px;
    --radius-sm: 7px;
    --shadow-sm: 0 1px 2px rgba(15, 23, 42, 0.05);
    --shadow: 0 4px 16px rgba(15, 23, 42, 0.06);
    color: var(--text);
    background: var(--bg);
    font: 15px/1.55 -apple-system, BlinkMacSystemFont, "Segoe UI", Inter, system-ui, sans-serif;
    color-scheme: light;
}
:root[data-theme="dark"] {
    --bg: #0d1117;
    --surface: #161b22;
    --surface-2: #1f2630;
    --text: #f0f6fc;
    --muted: #9ca3af;
    --border: #2b333f;
    --border-strong: #424d5c;
    --accent: #0f766e;
    --accent-soft: #132d2b;
    --run-bg: #15803d;
    --run-soft: #122d1f;
    --warn-bg: #2f2310;
    --warn-text: #fcd34d;
    --warn-border: #b45309;
    --danger: #f87171;
    --danger-soft: #331619;
    --info-soft: #1d2342;
    --info-text: #a5b4fc;
    --shadow-sm: 0 1px 2px rgba(0, 0, 0, 0.35);
    --shadow: 0 8px 24px rgba(0, 0, 0, 0.4);
    color-scheme: dark;
}
* { box-sizing: border-box; }
[hidden] { display: none !important; }
html, body { margin: 0; padding: 0; background: var(--bg); color: var(--text); overflow-x: clip; }
body { min-height: 100vh; overflow-wrap: anywhere; }

.shell {
    display: grid;
    grid-template-columns: 270px minmax(0, 1fr);
    min-height: 100vh;
}
.sidebar {
    background: var(--surface);
    border-right: 1px solid var(--border);
    padding: 1.15rem 0.9rem;
    display: flex;
    flex-direction: column;
    gap: 1.1rem;
}
.brand-row {
    display: flex;
    align-items: center;
    justify-content: space-between;
    gap: 0.5rem;
    padding-inline: 0.35rem;
}
.brand {
    display: flex;
    align-items: center;
    gap: 0.55rem;
}
.brand-mark {
    width: 28px;
    height: 28px;
    border-radius: 7px;
    background: var(--accent);
    color: #fff;
    display: grid;
    place-items: center;
    font-weight: 800;
    font-size: 0.9rem;
    flex: 0 0 auto;
}
h1 { font-size: 1.18rem; font-weight: 700; letter-spacing: -0.02em; margin: 0; line-height: 1.2; }
h2 { font-size: 1.38rem; font-weight: 700; letter-spacing: -0.02em; margin: 0 0 0.5rem; line-height: 1.25; }
h3 { font-size: 1rem; font-weight: 650; margin: 0 0 0.55rem; line-height: 1.3; }
p, li { max-width: 68ch; }
p { margin: 0.35rem 0 0.75rem; }

.theme-btn {
    min-width: 44px;
    min-height: 44px;
    padding: 0 0.65rem;
    border-radius: var(--radius-sm);
    border: 1px solid var(--border);
    background: var(--surface-2);
    color: var(--text);
    font-size: 0.85rem;
}
.sidebar-section {
    display: flex;
    flex-direction: column;
    gap: 0.45rem;
}
.sidebar-label {
    font-size: 0.73rem;
    font-weight: 650;
    text-transform: uppercase;
    letter-spacing: 0.06em;
    color: var(--muted);
    padding-inline: 0.4rem;
}
.picker-wrap {
    display: flex;
    flex-direction: column;
    gap: 0.3rem;
}
.sr-only {
    position: absolute;
    width: 1px;
    height: 1px;
    padding: 0;
    margin: -1px;
    overflow: hidden;
    clip-path: inset(50%);
    white-space: nowrap;
    border: 0;
}
#project-picker {
    width: 100%;
    min-height: 44px;
    background: var(--surface-2);
    border: 1px solid var(--border);
    border-radius: var(--radius-sm);
    padding: 0.45rem 0.65rem;
    font-weight: 600;
}
.project-cards {
    display: flex;
    flex-direction: column;
    gap: 0.3rem;
}
.proj-card {
    width: 100%;
    text-align: left;
    min-height: 44px;
    padding: 0.5rem 0.65rem;
    border-radius: var(--radius-sm);
    border: 1px solid transparent;
    background: transparent;
    color: var(--text);
    display: flex;
    align-items: center;
    justify-content: space-between;
    gap: 0.45rem;
    font-size: 0.9rem;
}
.proj-card:hover { background: var(--surface-2); }
.proj-card[aria-pressed="true"] {
    background: var(--accent-soft);
    border-color: var(--border-strong);
    font-weight: 650;
}
.proj-meta { display: flex; align-items: center; gap: 0.4rem; min-width: 0; }
.proj-name { overflow: hidden; text-overflow: ellipsis; white-space: nowrap; }
.dot {
    width: 8px;
    height: 8px;
    border-radius: 50%;
    background: var(--border-strong);
    flex: 0 0 auto;
}
.dot.live { background: #16a34a; box-shadow: 0 0 0 3px rgba(22, 163, 74, 0.22); }
.mini-pill {
    font-size: 0.74rem;
    font-weight: 700;
    font-variant-numeric: tabular-nums;
    padding: 0.1rem 0.42rem;
    border-radius: 999px;
    background: var(--warn-bg);
    color: var(--warn-text);
}
.sidebar-actions {
    display: grid;
    grid-template-columns: 1fr 1fr;
    gap: 0.35rem;
}
.sidebar-actions button {
    font-size: 0.84rem;
    padding: 0.4rem 0.5rem;
}

nav {
    display: flex;
    flex-direction: column;
    gap: 0.25rem;
}
nav button {
    width: 100%;
    text-align: left;
    justify-content: flex-start;
    border: 1px solid transparent;
    background: transparent;
    color: var(--muted);
    font-weight: 550;
    padding: 0.55rem 0.75rem;
    border-radius: var(--radius-sm);
    display: flex;
    align-items: center;
    justify-content: space-between;
}
nav button:hover { background: var(--surface-2); color: var(--text); }
nav button[aria-current="true"] {
    background: var(--accent-soft);
    color: var(--text);
    border-color: var(--border-strong);
    font-weight: 700;
}
nav button[data-badge]:not([data-badge=""])::after {
    content: attr(data-badge);
    font-size: 0.75rem;
    font-weight: 700;
    font-variant-numeric: tabular-nums;
    padding: 0.08rem 0.48rem;
    border-radius: 999px;
    background: var(--warn-bg);
    color: var(--warn-text);
}

.content {
    padding: 1.5rem clamp(1rem, 3vw, 2.4rem) 3rem;
    max-width: 72rem;
    width: 100%;
    margin: 0 auto;
}

.decisions-banner {
    background: var(--warn-bg);
    border: 1px solid var(--warn-border);
    color: var(--warn-text);
    border-radius: var(--radius);
    padding: 0.85rem 1rem;
    margin-bottom: 1.25rem;
    display: flex;
    flex-wrap: wrap;
    align-items: center;
    justify-content: space-between;
    gap: 0.75rem;
}
.decisions-banner strong { font-size: 0.96rem; }
.decisions-banner-actions { display: flex; flex-wrap: wrap; gap: 0.45rem; }

button, select, textarea, input[type="text"] {
    font: inherit;
    color: var(--text);
    background: var(--surface);
    border: 1px solid var(--border-strong);
    border-radius: var(--radius-sm);
    padding: 0.48rem 0.85rem;
    min-height: 44px;
    max-width: 100%;
    transition: background-color 120ms ease, border-color 120ms ease;
}
button, select { min-width: 44px; }
button:not(:disabled) { cursor: pointer; }
button:hover:not(:disabled) { background: var(--surface-2); }
button:disabled { opacity: 0.55; cursor: not-allowed; }
:focus-visible { outline: 3px solid var(--accent); outline-offset: 2px; }

.primary {
    color: #ffffff;
    background: var(--accent);
    border-color: var(--accent);
    font-weight: 600;
}
.primary:hover:not(:disabled) { filter: brightness(1.07); background: var(--accent); }
.primary:disabled { color: var(--muted); background: var(--surface-2); border-color: var(--border); opacity: 1; }

.btn-run {
    color: #ffffff;
    background: var(--run-bg);
    border-color: var(--run-bg);
    font-weight: 600;
}
.btn-run:hover:not(:disabled) { filter: brightness(1.08); background: var(--run-bg); }
.btn-stop {
    color: var(--danger);
    background: var(--danger-soft);
    border-color: var(--danger);
    font-weight: 600;
}
.btn-soft {
    background: var(--surface-2);
    border-color: var(--border);
}
.btn-preview {
    color: var(--info-text);
    background: var(--info-soft);
    border-color: var(--info-text);
    font-weight: 600;
}
.btn-preview:hover:not(:disabled) { filter: brightness(0.96); background: var(--info-soft); }
.sidebar-footer {
    margin-top: auto;
    padding-top: 0.75rem;
    border-top: 1px solid var(--border);
    display: flex;
    flex-wrap: wrap;
    gap: 0.35rem;
    align-items: center;
}
.env-pill {
    display: inline-flex;
    align-items: center;
    gap: 0.3rem;
    font-size: 0.74rem;
    font-weight: 600;
    color: var(--muted);
    background: var(--surface-2);
    border: 1px solid var(--border);
    border-radius: 999px;
    padding: 0.14rem 0.5rem;
}
.env-footer {
    display: flex;
    flex-direction: column;
    gap: 0.55rem;
    margin-top: 0.35rem;
    padding-top: 0.85rem;
    border-top: 1px solid var(--border);
}
.env-inline {
    display: flex;
    flex-wrap: wrap;
    align-items: center;
    gap: 0.25rem 0.55rem;
    font-size: 0.83rem;
    color: var(--muted);
}
.env-inline p { margin: 0; font-size: 0.83rem; }
.env-sep { color: var(--border-strong); }
.subtle-details {
    font-size: 0.86rem;
    color: var(--muted);
}
.subtle-details summary {
    cursor: pointer;
    user-select: none;
    display: inline-flex;
    align-items: center;
    min-height: 44px;
    font-weight: 550;
    color: var(--muted);
}
.subtle-details summary:hover { color: var(--text); }
.details-body {
    margin-top: 0.5rem;
    padding: 0.85rem 1rem;
    background: var(--surface);
    border: 1px solid var(--border);
    border-radius: var(--radius);
    display: flex;
    flex-direction: column;
    gap: 0.75rem;
}
.details-body ul { margin: 0; padding-left: 1.15rem; }
.preview-link {
    font-size: 0.85rem;
    font-weight: 600;
    color: var(--info-text);
    text-decoration: underline;
    text-underline-offset: 2px;
}
.gh-strip {
    display: flex;
    flex-wrap: wrap;
    align-items: center;
    justify-content: space-between;
    gap: 0.5rem;
    margin-top: 0.75rem;
    padding-top: 0.65rem;
    border-top: 1px solid var(--border);
    font-size: 0.86rem;
}
.gh-meta {
    display: flex;
    flex-wrap: wrap;
    align-items: center;
    gap: 0.45rem;
}
.gh-badge {
    display: inline-flex;
    align-items: center;
    gap: 0.3rem;
    font-size: 0.78rem;
    font-weight: 650;
    padding: 0.14rem 0.55rem;
    border-radius: 999px;
    background: var(--surface-2);
    color: var(--muted);
    border: 1px solid var(--border);
}
.gh-badge[data-state="synced"] { background: var(--run-soft); color: var(--run-bg); border-color: transparent; }
.gh-badge[data-state="ahead"], .gh-badge[data-state="behind"], .gh-badge[data-state="local_only"] {
    background: var(--info-soft); color: var(--info-text); border-color: transparent;
}
.gh-badge[data-state="diverged"] { background: var(--warn-bg); color: var(--warn-text); border-color: var(--warn-border); }
.profile-form {
    display: flex;
    flex-wrap: wrap;
    gap: 0.5rem;
    align-items: flex-end;
    margin-bottom: 0.75rem;
}
.profile-form label {
    display: flex;
    flex-direction: column;
    gap: 0.2rem;
    font-size: 0.82rem;
    color: var(--muted);
}
.profile-pills {
    list-style: none;
    padding: 0;
    margin: 0.4rem 0 0;
    display: flex;
    flex-wrap: wrap;
    gap: 0.45rem;
}
.profile-pills li {
    display: inline-flex;
    align-items: center;
    gap: 0.45rem;
    font-size: 0.84rem;
    padding: 0.25rem 0.6rem;
    border-radius: var(--radius-sm);
    background: var(--surface-2);
    border: 1px solid var(--border);
}
.pill-remove {
    min-width: 28px;
    min-height: 28px;
    padding: 0 0.4rem;
    font-size: 0.8rem;
    border: 0;
    background: transparent;
    color: var(--muted);
}
.pill-remove:hover { color: var(--danger); background: var(--danger-soft); }
.warn-box {
    background: var(--warn-bg);
    color: var(--warn-text);
    border: 1px solid var(--warn-border);
    border-radius: var(--radius-sm);
    padding: 0.55rem 0.75rem;
    font-size: 0.86rem;
    margin: 0.6rem 0;
}
.gh-auth-box {
    background: var(--surface-2);
    border: 1px solid var(--border);
    border-radius: var(--radius-sm);
    padding: 0.75rem 0.9rem;
    margin-bottom: 0.85rem;
}
.device-code {
    display: inline-block;
    font-family: ui-monospace, SFMono-Regular, Menlo, Consolas, monospace;
    font-size: 1.55rem;
    font-weight: 800;
    letter-spacing: 0.14em;
    padding: 0.35rem 0.75rem;
    margin: 0.45rem 0 0.6rem;
    border-radius: var(--radius-sm);
    background: var(--surface);
    border: 1px solid var(--border-strong);
    color: var(--text);
}
.diff-box {
    margin-top: 0.45rem;
    max-height: 320px;
    overflow: auto;
    border: 1px solid var(--border);
    border-radius: var(--radius-sm);
    background: var(--surface-2);
    font-family: ui-monospace, SFMono-Regular, Menlo, Consolas, monospace;
    font-size: 0.78rem;
    line-height: 1.45;
}
.diff-line {
    padding: 0.05rem 0.55rem;
    white-space: pre;
}
.diff-add { background: var(--run-soft); color: var(--run-bg); }
.diff-del { background: var(--danger-soft); color: var(--danger); }
.diff-hunk { background: var(--info-soft); color: var(--info-text); font-weight: 600; }
.diff-hdr { background: var(--surface); color: var(--text); font-weight: 700; border-top: 1px solid var(--border); }
dialog.modal-wide { width: min(680px, calc(100vw - 2rem)); }
button[aria-selected="true"] {
    background: var(--accent-soft);
    color: var(--text);
    border-color: var(--accent);
    font-weight: 700;
}

.panel {
    background: var(--surface);
    border: 1px solid var(--border);
    border-radius: var(--radius);
    padding: 1.15rem 1.25rem;
    box-shadow: var(--shadow-sm);
    margin-bottom: 1.1rem;
}

.overview-heading {
    display: flex;
    flex-wrap: wrap;
    justify-content: space-between;
    align-items: center;
    gap: 0.65rem;
    margin-bottom: 1rem;
}
.header-actions {
    display: flex;
    flex-wrap: wrap;
    align-items: center;
    gap: 0.5rem;
}
.status-line {
    display: flex;
    flex-wrap: wrap;
    align-items: center;
    justify-content: space-between;
    gap: 0.6rem;
    margin-bottom: 0.9rem;
}
#project-status {
    margin: 0;
    font-weight: 600;
    font-size: 1rem;
}
.stepper {
    display: grid;
    grid-template-columns: repeat(5, minmax(0, 1fr));
    gap: 0.45rem;
    margin: 0.6rem 0 0.2rem;
}
.step-item {
    border: 1px solid var(--border);
    background: var(--surface-2);
    border-radius: var(--radius-sm);
    padding: 0.45rem 0.6rem;
    font-size: 0.84rem;
    font-weight: 600;
    color: var(--muted);
    display: flex;
    align-items: center;
    gap: 0.4rem;
}
.step-item[data-state="done"] {
    background: var(--run-soft);
    border-color: var(--run-bg);
    color: var(--text);
}
.step-item[data-state="active"], .step-item[data-state="current"] {
    background: var(--info-soft);
    border-color: var(--info-text);
    color: var(--info-text);
}
@keyframes pulse-dot {
    0%, 100% { opacity: 1; box-shadow: 0 0 0 0 rgba(22, 101, 52, 0.45); }
    50% { opacity: 0.65; box-shadow: 0 0 0 5px rgba(22, 101, 52, 0); }
}
@keyframes pulse-step {
    0%, 100% { box-shadow: 0 0 0 0 rgba(55, 48, 163, 0.28); }
    50% { box-shadow: 0 0 0 4px rgba(55, 48, 163, 0); }
}
.dot.live { animation: pulse-dot 2s ease-in-out infinite; }
.step-item[data-state="active"] { animation: pulse-step 2.2s ease-in-out infinite; }
.live-active-strip {
    display: flex;
    flex-direction: column;
    gap: 0.35rem;
    margin: 0.65rem 0 0.25rem;
}
.live-active-item {
    display: flex;
    flex-wrap: wrap;
    align-items: center;
    gap: 0.45rem;
    padding: 0.42rem 0.65rem;
    border-radius: var(--radius-sm);
    background: var(--run-soft);
    border: 1px solid var(--border);
    font-size: 0.86rem;
}
.live-agent-badge {
    font-weight: 700;
    color: var(--run-bg);
}
.live-elapsed {
    margin-left: auto;
    font-variant-numeric: tabular-nums;
    font-size: 0.8rem;
    color: var(--muted);
}
.live-feed-list {
    list-style: none;
    padding: 0;
    margin: 0.35rem 0 0;
    display: flex;
    flex-direction: column;
    gap: 0.32rem;
    max-height: 220px;
    overflow-y: auto;
}
.live-feed-list li {
    display: flex;
    flex-wrap: wrap;
    gap: 0.45rem;
    font-size: 0.84rem;
    color: var(--muted);
    padding: 0.22rem 0;
    border-bottom: 1px solid var(--border);
}
.live-feed-list li:last-child { border-bottom: 0; }
.live-feed-agent {
    font-weight: 650;
    color: var(--text);
}
@media (prefers-reduced-motion: reduce) {
    .dot.live, .step-item[data-state="active"] { animation: none; }
}
.step-num {
    font-variant-numeric: tabular-nums;
    font-size: 0.78rem;
    opacity: 0.8;
}

.counts {
    display: grid;
    grid-template-columns: repeat(auto-fit, minmax(min(100%, 7.8rem), 1fr));
    gap: 0.65rem;
    margin: 0 0 1.1rem;
}
.counts div {
    background: var(--surface);
    border: 1px solid var(--border);
    border-radius: var(--radius-sm);
    padding: 0.65rem 0.8rem;
}
dt, #refresh-status, .muted { color: var(--muted); font-size: 0.86rem; }
dd {
    margin: 0.15rem 0 0;
    font-size: 1.45rem;
    font-weight: 700;
    font-variant-numeric: tabular-nums;
    letter-spacing: -0.02em;
}

.overview-grid {
    display: grid;
    grid-template-columns: repeat(auto-fit, minmax(min(100%, 21rem), 1fr));
    gap: 1.1rem;
    margin-bottom: 1.1rem;
}
table { width: 100%; border-collapse: collapse; table-layout: fixed; }
th, td { padding: 0.6rem 0.5rem; border-bottom: 1px solid var(--border); text-align: left; font-size: 0.93rem; }
th { font-size: 0.78rem; text-transform: uppercase; letter-spacing: 0.04em; color: var(--muted); font-weight: 650; }
th:last-child { width: 32%; }
tbody tr:last-child td { border-bottom: 0; }

.status-chip {
    display: inline-block;
    padding: 0.14rem 0.55rem;
    border-radius: 999px;
    font-size: 0.78rem;
    font-weight: 650;
    background: var(--surface-2);
    color: var(--text);
}
.status-chip[data-status="done"] { background: var(--run-soft); color: var(--run-bg); }
.status-chip[data-status="active"], .status-chip[data-status="doing"] { background: var(--info-soft); color: var(--info-text); }
.status-chip[data-status="verified"], .status-chip[data-status="release_approved"] { background: var(--warn-bg); color: var(--warn-text); }
.status-chip[data-status="blocked"], .status-chip[data-status="budget"] { background: var(--danger-soft); color: var(--danger); }

.preview-bar {
    display: flex;
    flex-wrap: wrap;
    align-items: center;
    justify-content: space-between;
    gap: 0.55rem;
    background: var(--surface-2);
    border: 1px solid var(--border);
    border-radius: var(--radius-sm);
    padding: 0.55rem 0.8rem;
}
.preview-bar code { font-family: ui-monospace, SFMono-Regular, Menlo, Consolas, monospace; font-size: 0.88rem; }

.events-list {
    list-style: none;
    padding: 0;
    margin: 0.4rem 0 0;
    display: flex;
    flex-direction: column;
    gap: 0.35rem;
}
.events-list li {
    display: flex;
    gap: 0.6rem;
    font-size: 0.88rem;
    color: var(--muted);
}
.timing-strip {
    display: flex;
    flex-wrap: wrap;
    gap: 0.45rem;
    margin-top: 0.65rem;
}
.timing-pill {
    font-size: 0.8rem;
    font-variant-numeric: tabular-nums;
    padding: 0.18rem 0.55rem;
    border-radius: 999px;
    background: var(--surface-2);
    border: 1px solid var(--border);
    color: var(--muted);
}
.timing-pill strong { color: var(--text); font-weight: 650; }
.event-time { font-variant-numeric: tabular-nums; font-weight: 650; color: var(--text); min-width: 3rem; }

fieldset { min-width: 0; max-width: 68ch; padding: 0; border: 0; margin: 0; }
fieldset label { display: inline-block; margin-block: 0.3rem; font-weight: 550; font-size: 0.92rem; }
#chat-message, .new-form textarea, .new-form input[type="text"] {
    display: block; width: 100%; margin-block-end: 0.8rem;
}
#chat-message, .new-form textarea { min-height: 6.5rem; resize: vertical; }
.check { display: flex; align-items: center; gap: 0.55rem; min-height: 44px; width: fit-content; }
fieldset label.check { display: flex; }
.check input { width: 1.15rem; height: 1.15rem; margin: 0; accent-color: var(--accent); }
#new-tabs { margin-block-end: 1rem; }

.path-picker-box {
    background: var(--surface-2);
    border: 1px solid var(--border);
    border-radius: var(--radius-sm);
    padding: 0.7rem 0.85rem;
    margin-bottom: 0.85rem;
}
.path-picker-top {
    display: flex;
    flex-wrap: wrap;
    align-items: center;
    justify-content: space-between;
    gap: 0.5rem;
    margin-bottom: 0.45rem;
}
.path-preview {
    font-family: ui-monospace, SFMono-Regular, Menlo, Consolas, monospace;
    font-size: 0.86rem;
    color: var(--muted);
    word-break: break-all;
}

#goal-proposal {
    max-width: 68ch;
    padding: 0.95rem 1.1rem;
    border: 1px solid var(--accent);
    border-radius: var(--radius);
    background: var(--surface);
    margin: 0.75rem 1rem 0;
    box-shadow: var(--shadow-sm);
}
#goal-proposal p, code { white-space: pre-wrap; }
.chat-shell {
    background: var(--surface);
    border: 1px solid var(--border);
    border-radius: var(--radius);
    box-shadow: var(--shadow-sm);
    display: flex;
    flex-direction: column;
    overflow: hidden;
    min-height: min(74vh, 680px);
    max-height: 82vh;
}
.chat-topbar {
    display: flex;
    flex-wrap: wrap;
    align-items: center;
    justify-content: space-between;
    gap: 0.6rem;
    padding: 0.7rem 1rem;
    border-bottom: 1px solid var(--border);
    background: var(--surface-2);
}
.chat-topbar-left {
    display: flex;
    flex-wrap: wrap;
    align-items: center;
    gap: 0.65rem;
}
.chat-select-lbl {
    display: inline-flex;
    align-items: center;
    gap: 0.4rem;
    font-size: 0.85rem;
    font-weight: 600;
    color: var(--muted);
    margin: 0;
}
.chat-select-lbl select {
    min-height: 36px;
    padding: 0.25rem 0.55rem;
    font-size: 0.88rem;
}
.chat-scroll {
    flex: 1 1 auto;
    overflow-y: auto;
    padding: 1.1rem 1.15rem;
    display: flex;
    flex-direction: column;
    gap: 0.85rem;
    background: var(--bg);
}
.chat-welcome {
    margin: auto 0;
    padding: 1.4rem 1rem;
    text-align: center;
    display: flex;
    flex-direction: column;
    align-items: center;
    gap: 0.5rem;
}
.chat-welcome h3 { margin: 0; font-size: 1.12rem; }
.chat-welcome p { margin: 0 0 0.5rem; }
#chat-transcript {
    list-style: none;
    padding: 0;
    margin: 0;
    display: flex;
    flex-direction: column;
    gap: 0.9rem;
}
#chat-transcript li {
    max-width: 68ch;
    padding: 0.8rem 1rem;
    border-radius: 14px;
    border: 1px solid var(--border);
    background: var(--surface);
    box-shadow: var(--shadow-sm);
    align-self: flex-start;
    width: fit-content;
    min-width: 0;
}
#chat-transcript li.turn-user {
    align-self: flex-end;
    background: var(--accent-soft);
    border-color: var(--border-strong);
    border-bottom-right-radius: 4px;
    max-width: min(56ch, 88%);
}
#chat-transcript li.turn-assistant {
    border-bottom-left-radius: 4px;
    width: min(100%, 68ch);
}
.turn-head {
    display: flex;
    align-items: center;
    justify-content: space-between;
    gap: 0.6rem;
    margin-bottom: 0.4rem;
    font-size: 0.78rem;
    color: var(--muted);
}
.turn-who {
    display: inline-flex;
    align-items: center;
    gap: 0.4rem;
    font-weight: 700;
    color: var(--text);
}
.turn-badge {
    display: inline-block;
    padding: 0.08rem 0.45rem;
    border-radius: 999px;
    font-size: 0.72rem;
    font-weight: 700;
    background: var(--surface-2);
    border: 1px solid var(--border);
    color: var(--accent);
    text-transform: capitalize;
}
.turn-copy-btn {
    min-height: 28px;
    padding: 0.12rem 0.5rem;
    font-size: 0.76rem;
    border-radius: 6px;
    background: var(--surface-2);
    border: 1px solid var(--border);
    color: var(--muted);
}
.turn-copy-btn:hover { color: var(--text); border-color: var(--border-strong); }
.turn-body { line-height: 1.58; word-break: break-word; }
.turn-body > :first-child { margin-top: 0; }
.turn-body > :last-child { margin-bottom: 0; }
.turn-body p { margin: 0.45rem 0; }
.turn-body h4 { font-size: 0.98rem; font-weight: 700; margin: 0.85rem 0 0.35rem; line-height: 1.3; }
.turn-body ul, .turn-body ol { margin: 0.4rem 0 0.55rem; padding-left: 1.35rem; display: flex; flex-direction: column; gap: 0.2rem; }
.turn-body li {
    padding: 0;
    border: 0;
    background: transparent;
    box-shadow: none;
    border-radius: 0;
    width: auto;
    max-width: 66ch;
}
.turn-body code {
    font-family: ui-monospace, SFMono-Regular, Menlo, Consolas, monospace;
    font-size: 0.86em;
    background: var(--surface-2);
    padding: 0.08rem 0.32rem;
    border-radius: 4px;
    border: 1px solid var(--border);
}
.md-code-wrap {
    margin: 0.6rem 0;
    border: 1px solid var(--border);
    border-radius: var(--radius-sm);
    background: var(--surface-2);
    overflow: hidden;
}
.md-code-bar {
    display: flex;
    align-items: center;
    justify-content: space-between;
    padding: 0.25rem 0.6rem;
    border-bottom: 1px solid var(--border);
    font-size: 0.75rem;
    color: var(--muted);
}
.md-code-wrap pre {
    margin: 0;
    padding: 0.65rem 0.8rem;
    overflow-x: auto;
    font-family: ui-monospace, SFMono-Regular, Menlo, Consolas, monospace;
    font-size: 0.83rem;
    line-height: 1.48;
}
.md-code-wrap pre code {
    background: transparent;
    border: 0;
    padding: 0;
    white-space: pre;
}
.md-table-wrap {
    margin: 0.6rem 0;
    overflow-x: auto;
    border: 1px solid var(--border);
    border-radius: var(--radius-sm);
    background: var(--surface);
}
.md-table-wrap table {
    width: 100%;
    border-collapse: collapse;
    table-layout: auto;
    font-size: 0.86rem;
}
.md-table-wrap th, .md-table-wrap td {
    padding: 0.42rem 0.6rem;
    border-bottom: 1px solid var(--border);
    text-align: left;
    vertical-align: top;
}
.md-table-wrap th {
    background: var(--surface-2);
    text-transform: none;
    letter-spacing: 0;
    font-size: 0.82rem;
    color: var(--text);
}
.chat-typing {
    display: inline-flex;
    align-items: center;
    gap: 0.6rem;
    padding: 0.55rem 0.9rem;
    border-radius: 14px;
    border: 1px solid var(--border);
    background: var(--surface);
    color: var(--muted);
    font-size: 0.86rem;
    align-self: flex-start;
}
.typing-dots { display: inline-flex; gap: 4px; align-items: center; }
.typing-dots span {
    width: 6px;
    height: 6px;
    border-radius: 50%;
    background: var(--accent);
    animation: chat-bounce 1.2s ease-in-out infinite;
}
.typing-dots span:nth-child(2) { animation-delay: 0.18s; }
.typing-dots span:nth-child(3) { animation-delay: 0.36s; }
@keyframes chat-bounce {
    0%, 80%, 100% { opacity: 0.25; transform: translateY(0); }
    40% { opacity: 1; transform: translateY(-3px); }
}
@media (prefers-reduced-motion: reduce) {
    .typing-dots span { animation: none; opacity: 0.7; }
}
.chat-composer {
    border-top: 1px solid var(--border);
    padding: 0.75rem 1rem 0.65rem;
    background: var(--surface);
}
.chat-composer fieldset { max-width: 72ch; width: 100%; margin: 0 auto; }
.composer-box {
    border: 1px solid var(--border-strong);
    border-radius: var(--radius);
    background: var(--bg);
    padding: 0.5rem 0.65rem;
    display: flex;
    flex-direction: column;
    gap: 0.45rem;
}
.composer-box:focus-within {
    border-color: var(--accent);
    box-shadow: 0 0 0 2px var(--accent-soft);
}
#chat-message {
    border: 0;
    background: transparent;
    padding: 0.25rem 0.2rem;
    margin: 0;
    min-height: 2.8rem;
    max-height: 11rem;
    resize: none;
    outline: none;
    box-shadow: none;
    font: inherit;
    color: var(--text);
}
.composer-footer {
    display: flex;
    flex-wrap: wrap;
    align-items: center;
    justify-content: space-between;
    gap: 0.5rem;
    padding-top: 0.25rem;
    border-top: 1px solid var(--border);
}
.composer-opts {
    display: flex;
    flex-wrap: wrap;
    align-items: center;
    gap: 0.5rem;
}
.chat-goal-check { min-height: 36px; font-size: 0.85rem; color: var(--muted); }
.chat-status-line { margin: 0.35rem auto 0; font-size: 0.82rem; min-height: 1.1em; }
.quick-chips {
    display: flex;
    flex-wrap: wrap;
    justify-content: center;
    gap: 0.45rem;
    margin: 0.25rem 0;
}
.chip-btn {
    min-height: 38px;
    padding: 0.38rem 0.8rem;
    font-size: 0.85rem;
    border-radius: 999px;
    background: var(--surface);
    border: 1px solid var(--border);
    box-shadow: var(--shadow-sm);
}
.chip-btn:hover { border-color: var(--accent); color: var(--accent); }

#inbox-items { list-style: none; padding: 0; margin: 0; display: flex; flex-direction: column; gap: 0.85rem; }
#inbox-items li {
    background: var(--surface);
    border: 1px solid var(--border);
    border-radius: var(--radius);
    padding: 1.05rem 1.15rem;
    box-shadow: var(--shadow-sm);
}
.inbox-head {
    display: flex;
    flex-wrap: wrap;
    align-items: center;
    gap: 0.45rem;
    margin-bottom: 0.4rem;
}
.item-kind {
    display: inline-block;
    font-size: 0.76rem;
    font-weight: 700;
    text-transform: uppercase;
    letter-spacing: 0.04em;
    padding: 0.14rem 0.5rem;
    border-radius: 999px;
    background: var(--surface-2);
    color: var(--muted);
}
.inbox-ref {
    font-size: 0.8rem;
    font-weight: 600;
    color: var(--muted);
    font-variant-numeric: tabular-nums;
}
.item-kind[data-kind="release"] { background: var(--run-soft); color: var(--run-bg); }
.item-kind[data-kind="ideation"] { background: var(--info-soft); color: var(--info-text); }
.item-kind[data-kind="defects"], .item-kind[data-kind="domain"], .item-kind[data-kind="env"] {
    background: var(--warn-bg); color: var(--warn-text);
}
.inbox-text {
    white-space: pre-wrap;
    margin: 0.35rem 0 0.75rem;
    line-height: 1.55;
}
.inbox-meta-box {
    background: var(--surface-2);
    border: 1px solid var(--border);
    border-radius: var(--radius-sm);
    padding: 0.65rem 0.85rem;
    margin: 0 0 0.8rem;
    font-size: 0.88rem;
    display: flex;
    flex-direction: column;
    gap: 0.32rem;
}
.inbox-meta-box p { margin: 0; font-size: 0.88rem; }
.inbox-meta-box strong { color: var(--text); }
.inbox-choices {
    border-top: 1px solid var(--border);
    padding-top: 0.4rem;
    margin-top: 0.2rem;
    color: var(--muted);
    font-size: 0.84rem;
    display: flex;
    flex-direction: column;
    gap: 0.2rem;
}
.inbox-reply-box {
    margin: 0 0 0.85rem;
    display: flex;
    flex-direction: column;
    gap: 0.45rem;
}
.inbox-reply-box label {
    font-size: 0.86rem;
    font-weight: 600;
    color: var(--text);
}
.inbox-reply-input {
    width: 100%;
    min-height: 4.5rem;
    resize: vertical;
    font: inherit;
    padding: 0.5rem 0.65rem;
    border-radius: var(--radius-sm);
    border: 1px solid var(--border-strong);
    background: var(--bg);
    color: var(--text);
}
.inbox-reply-input:focus {
    outline: 2px solid var(--accent);
    outline-offset: 1px;
}

.actions { display: flex; flex-wrap: wrap; gap: 0.5rem; align-items: center; }
.approve { color: var(--accent); border-color: var(--accent); font-weight: 650; }
.approve:disabled { color: var(--muted); border-color: var(--border); }
#role-lineup th:last-child { width: 26%; }
#role-lineup td, #role-lineup th { vertical-align: middle; }
.round { font-variant-numeric: tabular-nums; }

dialog.modal {
    border: 1px solid var(--border);
    border-radius: var(--radius);
    background: var(--surface);
    color: var(--text);
    padding: 1.2rem;
    width: min(540px, calc(100vw - 2rem));
    box-shadow: var(--shadow);
}
dialog.modal::backdrop { background: rgba(15, 23, 42, 0.45); }
.fs-list {
    list-style: none;
    padding: 0;
    margin: 0.75rem 0;
    max-height: 300px;
    overflow-y: auto;
    border: 1px solid var(--border);
    border-radius: var(--radius-sm);
}
.fs-list li { border-bottom: 1px solid var(--border); max-width: none; }
.fs-list li:last-child { border-bottom: 0; }
.fs-item-btn {
    width: 100%;
    border: 0;
    border-radius: 0;
    background: transparent;
    text-align: left;
    display: flex;
    align-items: center;
    justify-content: space-between;
    padding: 0.55rem 0.75rem;
}
.fs-item-btn:hover { background: var(--surface-2); }
.fs-badge {
    font-size: 0.74rem;
    font-weight: 700;
    padding: 0.1rem 0.45rem;
    border-radius: 999px;
    background: var(--accent-soft);
    color: var(--accent);
}
#tasks tr[data-id] { cursor: pointer; }
#tasks tr[data-id]:hover td { background: var(--surface-2); }
dialog.drawer {
    margin: 0 0 0 auto;
    height: 100vh;
    max-height: 100vh;
    width: min(520px, 96vw);
    border-radius: var(--radius) 0 0 var(--radius);
    overflow-y: auto;
}
.drawer-header {
    display: flex;
    justify-content: space-between;
    align-items: flex-start;
    gap: 0.5rem;
    margin-bottom: 0.75rem;
}
.meta-pills {
    display: flex;
    flex-wrap: wrap;
    gap: 0.4rem;
    margin-bottom: 0.85rem;
}
.drawer-section {
    border-top: 1px solid var(--border);
    padding-top: 0.75rem;
    margin-top: 0.75rem;
}
.drawer-list {
    margin: 0.35rem 0 0;
    padding-left: 1.15rem;
    font-size: 0.9rem;
}
#telemetry-table th:last-child { width: auto; }
#telemetry-table td { font-variant-numeric: tabular-nums; }

.toast {
    position: fixed;
    right: 1.25rem;
    bottom: 1.25rem;
    max-width: min(420px, calc(100vw - 2rem));
    background: var(--text);
    color: var(--bg);
    padding: 0.75rem 1rem;
    border-radius: var(--radius-sm);
    box-shadow: var(--shadow);
    font-size: 0.9rem;
    z-index: 99;
}

@media (max-width: 900px) {
    .shell { grid-template-columns: minmax(0, 1fr); }
    .sidebar { border-right: 0; border-bottom: 1px solid var(--border); padding: 0.9rem; gap: 0.75rem; }
    nav { flex-direction: row; flex-wrap: wrap; }
    nav button { width: auto; flex: 1 1 auto; justify-content: center; }
    .project-cards { display: none; }
    .sidebar-footer { display: none; }
    #vscode-open { display: none; }
    .stepper { grid-template-columns: repeat(2, minmax(0, 1fr)); }
}
@media (max-width: 599px) {
    .content { padding: 1rem 0.85rem 2.5rem; }
    .panel { padding: 0.9rem; }
    table, tbody, tr, td { display: block; }
    thead { position: absolute; width: 1px; height: 1px; overflow: hidden; clip-path: inset(50%); }
    tbody tr { background: var(--surface-2); border: 1px solid var(--border); border-radius: var(--radius-sm); margin-block-end: 0.5rem; padding: 0.4rem 0.55rem; }
    td { border: 0; padding-block: 0.25rem; }
    td[data-testid="task-status"]::before { content: "Status · "; color: var(--muted); }
    #role-lineup td:last-child::before { content: "Källa · "; color: var(--muted); }
    .md-table-wrap table { display: table; }
    .md-table-wrap thead { position: static; width: auto; height: auto; overflow: visible; clip-path: none; }
    .md-table-wrap tbody { display: table-row-group; }
    .md-table-wrap tr { display: table-row; background: transparent; border: 0; margin: 0; padding: 0; }
    .md-table-wrap td { display: table-cell; border-bottom: 1px solid var(--border); padding: 0.35rem 0.5rem; }
}
</style>
</head>
<body data-app="aistudio-ui">
<div class="shell">
<aside class="sidebar">
<header>
<div class="brand-row">
<div class="brand">
<span class="brand-mark" aria-hidden="true">A</span>
<h1>AI Studio</h1>
</div>
<button type="button" id="theme-toggle" class="theme-btn" aria-label="Växla ljust eller mörkt tema">Tema</button>
</div>
<div class="sidebar-section" style="margin-top:0.9rem;">
<div class="picker-wrap">
<label for="project-picker" class="sidebar-label">Projekt</label>
<select id="project-picker" data-testid="project-picker" disabled></select>
</div>
<div id="project-cards" class="project-cards" aria-label="Projektlista"></div>
<div class="sidebar-actions">
<button type="button" id="sidebar-new" class="btn-soft">+ Nytt</button>
<button type="button" id="sidebar-open" class="btn-soft">Importera</button>
</div>
<div id="empty" data-testid="empty-state" hidden>
<p class="muted">Inga AI Studio-projekt hittades. Skapa ett projekt med <code>aistudio spark</code> eller gå till vyn Nytt projekt.</p>
<button type="button" id="open-new">Visa Nytt projekt</button>
</div>
</div>
</header>
<div class="sidebar-section">
<span class="sidebar-label">Arbetsyta</span>
<nav aria-label="Vyer">
<button type="button" data-testid="nav-overview" data-view="overview" aria-controls="overview" aria-current="true">Översikt</button>
<button type="button" data-testid="nav-inbox" data-view="inbox" aria-controls="inbox">Inkorg</button>
<button type="button" data-testid="nav-team" data-view="team" aria-controls="team">Team</button>
<button type="button" data-testid="nav-advisor" data-view="advisor" aria-controls="advisor">Rådgivare</button>
<button type="button" data-testid="nav-new" data-view="new" aria-controls="new">Nytt</button>
</nav>
</div>
<div class="sidebar-section">
<button type="button" id="remote-open" class="btn-soft">Mobilåtkomst</button>
</div>
<div class="sidebar-footer" id="sidebar-env" aria-label="Miljöstatus" hidden></div>
</aside>

<div class="content">
<div id="decisions-banner" class="decisions-banner" hidden>
<div>
<strong id="decisions-title"></strong>
<span id="decisions-summary" class="muted" style="display:block;color:inherit;opacity:0.9;"></span>
</div>
<div class="decisions-banner-actions">
<button type="button" id="decisions-open" class="btn-soft">Visa beslut i Inkorgen</button>
</div>
</div>

<p id="refresh-status" role="status"></p>
<main>
<section id="overview" aria-labelledby="overview-heading">
<div class="overview-heading">
<h2 id="overview-heading">Översikt</h2>
<div class="header-actions">
<button type="button" id="brief-open" class="btn-soft" hidden>Projektpärm</button>
<button type="button" id="vscode-open" class="btn-soft" hidden>Öppna i VS Code</button>
<button type="button" id="preview-open" class="btn-preview" hidden>Provkör appen</button>
<button type="button" id="run-start" class="btn-run" hidden>Starta teamet</button>
<button type="button" id="run-stop" class="btn-stop" hidden>Stoppa</button>
<button type="button" class="primary" id="refresh" disabled>Uppdatera status</button>
</div>
</div>
<div id="overview-details" hidden>
<div class="panel">
<div class="status-line">
<p id="project-status"></p>
<div class="actions">
<a id="preview-link" class="preview-link" target="_blank" rel="noopener" hidden>Öppna förhandsvisning ↗</a>
<button type="button" id="preview-stop" class="btn-stop" hidden>Stoppa förhandsvisning</button>
<span id="run-feedback" class="muted" role="status"></span>
</div>
</div>
<div id="stepper" class="stepper" aria-label="Förlopp">
<div class="step-item" data-step="plan"><span class="step-num">1</span>Plan</div>
<div class="step-item" data-step="build"><span class="step-num">2</span>Bygg</div>
<div class="step-item" data-step="test"><span class="step-num">3</span>Test</div>
<div class="step-item" data-step="review"><span class="step-num">4</span>Granskning</div>
<div class="step-item" data-step="release"><span class="step-num">5</span>Release</div>
</div>
<div id="live-active" class="live-active-strip" aria-label="Aktiva agenter just nu" hidden></div>
<details id="live-feed-details" class="subtle-details" style="margin-top:0.45rem;" hidden>
<summary>Live-resonemang (<span id="live-feed-count">0</span>)</summary>
<div class="details-body">
<ul id="live-feed" class="live-feed-list" aria-label="Senaste resonemang och steg"></ul>
</div>
</details>
<ul id="live-events" class="events-list" aria-label="Senaste aktivitet"></ul>
<div id="live-timing" class="timing-strip" aria-label="Tidsfördelning" hidden></div>
<div id="gh-strip" class="gh-strip" aria-label="GitHub-synk" hidden>
<div class="gh-meta">
<span id="gh-badge" class="gh-badge" data-state="unconnected">GitHub · ej kopplad</span>
<span id="gh-detail" class="muted"></span>
<span id="gh-d9-pill" class="gh-badge" hidden>Auto-backup (D9)</span>
<a id="gh-open-link" class="preview-link" target="_blank" rel="noopener" hidden>GitHub ↗</a>
</div>
<div class="actions">
<button type="button" id="gh-action" class="btn-soft">Koppla till GitHub</button>
<button type="button" id="gh-help-btn" class="btn-soft">Så funkar GitHub</button>
<button type="button" id="gh-pr-btn" class="btn-soft" hidden>Skapa PR</button>
<button type="button" id="gh-manage-btn" class="btn-soft" hidden>Hantera</button>
</div>
</div>
</div>

<dl class="counts">
<div><dt>Klara</dt><dd data-testid="count-done"></dd></div>
<div><dt>Aktiva</dt><dd data-testid="count-active"></dd></div>
<div><dt>I kö</dt><dd data-testid="count-queued"></dd></div>
<div><dt>Verifierade</dt><dd data-testid="count-verified"></dd></div>
<div><dt>Godkänd release</dt><dd data-testid="count-release_approved"></dd></div>
<div><dt>Blockerade</dt><dd data-testid="count-blocked"></dd></div>
<div><dt>Öppna frågor</dt><dd data-testid="count-open_questions"></dd></div>
</dl>

<div class="overview-grid">
<div class="panel">
<h3 id="goals-heading">Mål</h3>
<table aria-labelledby="goals-heading">
<thead><tr><th scope="col">Mål</th><th scope="col">Status</th></tr></thead>
<tbody id="goals"></tbody>
</table>
</div>
<div class="panel">
<h3 id="tasks-heading">Uppgifter</h3>
<table aria-labelledby="tasks-heading">
<thead><tr><th scope="col">Uppgift</th><th scope="col">Status</th></tr></thead>
<tbody id="tasks"></tbody>
</table>
</div>
</div>

<div class="env-footer">
<div data-testid="env" class="env-inline">
<span id="sandbox-dot" class="dot" aria-hidden="true"></span>
<p id="sandbox"></p>
<span class="env-sep" aria-hidden="true">·</span>
<p id="approved-agents"></p>
</div>
<details class="subtle-details">
<summary>CLI-tips &amp; kommandon</summary>
<div class="details-body">
<ul id="guidance" data-testid="guidance"></ul>
<div class="preview-bar">
<code id="preview" data-testid="preview"></code>
<button type="button" id="copy-preview" class="btn-soft">Kopiera</button>
</div>
</div>
</details>
</div>
</div>
</section>

<section id="inbox" hidden aria-labelledby="inbox-heading">
<h2 id="inbox-heading">Inkorg</h2>
<p id="inbox-status" role="status"></p>
<p id="inbox-empty">Välj ett projekt för att se inkorgen.</p>
<ul id="inbox-items"></ul>
</section>

<section id="team" hidden aria-labelledby="team-heading">
<h2 id="team-heading">Team</h2>
<p id="team-status" role="status">Välj ett projekt för att se teamet.</p>
<div class="panel">
<fieldset id="team-controls" aria-labelledby="team-heading" hidden disabled>
<label for="role-mode">Rolläge</label>
<select id="role-mode"><option value="static">Statiskt</option><option value="negotiate">Förhandling</option></select>
<label class="check" style="margin:0.65rem 0;"><input type="checkbox" id="parallel-review-toggle"> Parallell 2-modellsgranskning (två oberoende modeller granskar samtidigt)</label>
<table id="role-lineup" aria-label="Rollfördelning">
<thead><tr><th scope="col">Roll</th><th scope="col">Agentordning och förstahandsval</th><th scope="col">Källa</th></tr></thead>
<tbody id="role-rows"></tbody>
</table>
<div class="actions" style="margin-top:0.85rem;">
<button type="button" id="save-roles" disabled>Spara roller</button>
<button type="button" class="primary" id="negotiate-roles">Förhandla</button>
</div>
</fieldset>
</div>
<div id="negotiation" class="panel" hidden aria-labelledby="negotiation-heading">
<h3 id="negotiation-heading">Senaste rollförhandlingen</h3>
<p id="negotiation-empty">Förhandla för att få motiveringar och sammanfattningar.</p>
<ul id="rationales"></ul>
</div>
<div id="telemetry-panel" class="panel" aria-labelledby="telemetry-heading">
<h3 id="telemetry-heading">Modellstatistik (historik)</h3>
<p id="telemetry-empty" class="muted">Statistik visas här så snart agenterna har kört uppgifter.</p>
<table id="telemetry-table" aria-labelledby="telemetry-heading" hidden>
<thead><tr><th scope="col">Modell</th><th scope="col">Byggda</th><th scope="col">1:a försök</th><th scope="col">Anrop</th><th scope="col">Snitt Bygg / Gransk. / Test</th></tr></thead>
<tbody id="telemetry-rows"></tbody>
</table>
</div>
<div id="role-models-panel" class="panel" aria-labelledby="role-models-heading">
<h3 id="role-models-heading">Modellprofiler per roll</h3>
<p class="muted">Välj valfri modell och resonemangsnivå per roll inom dina befintliga abonnemang.</p>
<div class="profile-form">
<label>Roll<select id="rm-role"><option value="plan">Planering</option><option value="plan_review">Plangranskning</option><option value="build">Bygg</option><option value="test">Test</option><option value="review">Granskning</option><option value="product">Produkt</option><option value="arbitrate">Skiljedom</option><option value="ideate">Idéarbete</option><option value="audit">Revision</option><option value="chat">Rådgivning</option></select></label>
<label>Agent<select id="rm-agent"><option value="claude">claude</option><option value="codex">codex</option><option value="gemini">gemini</option><option value="local">local</option></select></label>
<label>Modell<input type="text" id="rm-model" list="rm-presets" placeholder="t.ex. claude-opus-4-1" maxlength="80"></label>
<datalist id="rm-presets"><option value="claude-opus-4-1"></option><option value="claude-sonnet-4"></option><option value="o3"></option><option value="gpt-5.4"></option><option value="gemini-2.5-pro"></option></datalist>
<label>Nivå<select id="rm-effort"><option value="">Standard</option><option value="low">low</option><option value="medium">medium</option><option value="high">high</option></select></label>
<button type="button" id="rm-save" class="btn-soft">Spara profil</button>
</div>
<p id="rm-status" class="muted" role="status"></p>
<ul id="rm-list" class="profile-pills"></ul>
</div>
<details class="subtle-details" id="local-details">
<summary>Lokal modell (Ollama / LM Studio · Experimentell)</summary>
<div class="details-body">
<p class="muted">Endast lokala adresser (127.0.0.1, localhost eller privat WSL/LAN-IP). Inga skalverktyg, ingen molndebitering och uppfyller aldrig ensam kritiska granskningsgrindar.</p>
<div class="profile-form">
<label>Endpoint-URL<input type="text" id="local-url" placeholder="127.0.0.1:11434/v1" maxlength="160"></label>
<label>Modell<input type="text" id="local-model" placeholder="t.ex. qwen2.5-coder:14b" maxlength="120"></label>
</div>
<label class="check"><input type="checkbox" id="local-enabled"> Aktivera lokal modell (kräver mandat D10)</label>
<div class="actions">
<button type="button" id="local-save" class="btn-soft">Testa &amp; spara</button>
</div>
<p id="local-status" class="muted" role="status"></p>
</div>
</details>
</section>

<section id="new" hidden aria-labelledby="new-heading">
<h2 id="new-heading">Nytt</h2>
<div id="new-tabs" class="actions" role="tablist" aria-label="Skapa">
<button type="button" id="goal-tab" role="tab" aria-selected="true" aria-controls="goal-panel">Nytt mål</button>
<button type="button" id="spark-tab" role="tab" aria-selected="false" aria-controls="spark-panel" tabindex="-1">Nytt projekt</button>
</div>
<div id="goal-panel" class="panel" role="tabpanel" aria-labelledby="goal-tab">
<form id="goal-form" class="new-form" data-testid="goal-form">
<p id="goal-project">Välj ett projekt för att lägga till ett mål.</p>
<fieldset id="goal-controls" aria-describedby="goal-project" disabled>
<label for="goal-text">Vad ska projektet uppnå?</label>
<textarea id="goal-text" name="text" maxlength="4000" required placeholder="Beskriv funktionen eller förbättringen du vill att teamet ska bygga…"></textarea>
<label class="check"><input type="checkbox" id="goal-review-plan"> Granska planen innan teamet börjar bygga</label>
<label class="check"><input type="checkbox" id="goal-start-now"> Starta teamet direkt efteråt</label>
<button type="submit" class="primary">Lägg till mål</button>
</fieldset>
<p id="goal-status" role="status"></p>
</form>
</div>
<div id="spark-panel" class="panel" role="tabpanel" aria-labelledby="spark-tab" hidden>
<form id="spark-form" class="new-form" data-testid="spark-form">
<fieldset id="spark-controls" disabled>
<label for="spark-name">Projektnamn</label>
<input type="text" id="spark-name" name="name" maxlength="80" required placeholder="t.ex. Ekonomiassistenten">
<label for="spark-prompt">Vad ska appen göra? (valfritt — används som G-001)</label>
<textarea id="spark-prompt" name="prompt" maxlength="4000" placeholder="Beskriv din idé i vanlig svenska…"></textarea>
<div class="path-picker-box">
<div class="path-picker-top">
<span><strong>Plats på datorn</strong> <span id="spark-ws-hint" class="muted"></span></span>
<button type="button" id="spark-browse" class="btn-soft">Ändra plats…</button>
</div>
<label for="spark-path">Projektmapp (fullständig sökväg)</label>
<input type="text" id="spark-path" name="path" required>
</div>
<label class="check"><input type="checkbox" id="spark-web" name="web"> Webbprojekt</label>
<label class="check"><input type="checkbox" id="spark-start-now"> Starta teamet direkt när projektet skapats</label>
</fieldset>
<button type="submit" class="primary" id="spark-submit" disabled>Skapa projekt</button>
<p id="spark-status" role="status"></p>
</form>
</div>
</section>

<section id="advisor" hidden aria-labelledby="advisor-heading">
<h2 id="advisor-heading">Skrivskyddad rådgivare</h2>
<div class="chat-shell">
<div class="chat-topbar">
<div class="chat-topbar-left">
<label class="chat-select-lbl">Projekt <select id="chat-project"><option value="">Allmän hjälp</option></select></label>
<label class="chat-select-lbl">Agent <select id="chat-agent" data-testid="chat-agent">
<option value="auto">Auto</option><option value="claude">Claude</option><option value="codex">Codex</option><option value="gemini">Gemini</option>
</select></label>
</div>
<button type="button" id="chat-clear" class="btn-soft">Nytt samtal</button>
</div>
<div id="chat-scroll" class="chat-scroll">
<div id="chat-welcome" class="chat-welcome">
<h3>Diskutera projektet med teamets rådgivare</h3>
<p class="muted">Rådgivaren läser kod, mål, projektkonfiguration och senaste loggar skrivskyddat – utan att ändra några filer.</p>
<div class="quick-chips" aria-label="Snabbfrågor">
<button type="button" class="chip-btn" data-prompt="Ge en kort status på projektet och vad som är bäst att göra härnäst.">Vad bör vi göra härnäst?</button>
<button type="button" class="chip-btn" data-prompt="Kolla senaste loggarna och status – finns det något som fastnat eller behöver åtgärdas?">Kolla loggar &amp; hinder</button>
<button type="button" class="chip-btn" data-prompt="Vilka förbättringar i design eller användarupplevelse skulle ge störst lyft nu?">Föreslå UX-lyft</button>
<button type="button" class="chip-btn" data-prompt="Sammanfatta arkitekturen och eventuella risker du ser i koden.">Granska arkitektur</button>
</div>
</div>
<ol id="chat-transcript" aria-label="Samtal" aria-live="polite"></ol>
<div id="chat-typing" class="chat-typing" hidden aria-live="polite">
<span class="typing-dots" aria-hidden="true"><span></span><span></span><span></span></span>
<span id="chat-typing-label">Rådgivaren läser projektet…</span>
</div>
</div>
<article id="goal-proposal" data-testid="proposal" aria-labelledby="proposal-title" hidden>
<h3 id="proposal-title"></h3>
<p id="proposal-text"></p>
<p id="proposal-why" class="muted"></p>
<div class="actions">
<button type="button" id="confirm-goal" data-testid="confirm-goal">Bekräfta</button>
<button type="button" id="confirm-goal-run" class="btn-run">Bekräfta och starta teamet</button>
</div>
</article>
<form id="chat" class="chat-composer">
<fieldset id="chat-controls" disabled>
<label for="chat-message" class="sr-only">Meddelande</label>
<div class="composer-box">
<textarea id="chat-message" rows="2" maxlength="8000" required placeholder="Skriv ett meddelande… (Enter skickar, Shift+Enter ny rad)"></textarea>
<div class="composer-footer">
<div class="composer-opts">
<label class="check chat-goal-check"><input type="checkbox" id="chat-goal-mode" data-testid="chat-goal-mode" disabled> Formulera ett målförslag</label>
<button type="button" id="draft-goal-now" class="btn-soft" hidden>Formulera mål av samtalet</button>
</div>
<button type="submit" class="primary">Skicka</button>
</div>
</div>
</fieldset>
<p id="chat-status" class="muted chat-status-line" role="status"></p>
</form>
</div>
</section>
</main>
</div>
</div>

<dialog id="fs-dialog" class="modal" aria-labelledby="fs-title">
<h3 id="fs-title">Välj mapp</h3>
<div id="fs-drives" class="actions" style="margin-bottom:0.45rem;" hidden></div>
<p id="fs-current" class="path-preview"></p>
<div class="actions">
<button type="button" id="fs-up" class="btn-soft">Upp en nivå</button>
<button type="button" id="fs-select" class="btn-run">Välj denna mapp</button>
<button type="button" id="fs-cancel" class="btn-soft">Avbryt</button>
</div>
<p id="fs-status" class="muted" role="status"></p>
<ul id="fs-list" class="fs-list"></ul>
</dialog>

<dialog id="import-dialog" class="modal" aria-labelledby="import-title">
<h3 id="import-title">Importera eller öppna projekt</h3>
<div class="actions" style="margin-bottom:0.75rem;">
<button type="button" id="imp-tab-local" class="btn-soft" aria-selected="true">Från datorn</button>
<button type="button" id="imp-tab-github" class="btn-soft" aria-selected="false">Från GitHub</button>
</div>

<div id="imp-panel-local">
<p class="muted" style="margin:0 0 0.65rem;">Välj mappen med ditt befintliga projekt. Din originalmapp lämnas helt orörd.</p>
<div class="actions" style="margin-bottom:0.65rem;">
<button type="button" id="imp-browse" class="btn-preview">Välj mapp…</button>
</div>
<label for="imp-local-path">Vald mapp</label>
<input type="text" id="imp-local-path" placeholder="t.ex. D:\Projekt\ekonomiassistent" style="width:100%;margin:0.25rem 0 0.65rem;">
<div id="imp-detected" class="gh-auth-box" hidden>
<p id="imp-detect-summary" style="margin:0 0 0.55rem;font-weight:600;"></p>
<label for="imp-name">Projektnamn</label>
<input type="text" id="imp-name" maxlength="80" style="width:100%;margin:0.2rem 0 0.45rem;">
<details class="subtle-details">
<summary>Avancerade bygg- och testinställningar</summary>
<div class="details-body" style="margin-top:0.35rem;">
<label for="imp-verify">Bygg- eller testkommando</label>
<input type="text" id="imp-verify" placeholder="t.ex. npm run build" style="width:100%;margin:0.2rem 0 0.5rem;">
<label for="imp-prepare">Paketinstallation (valfritt)</label>
<input type="text" id="imp-prepare" placeholder="t.ex. npm ci --ignore-scripts" style="width:100%;margin:0.2rem 0 0.4rem;">
<label class="check"><input type="checkbox" id="imp-prep-net"> Tillåt nedladdning av paket vid installation (tester körs alltid offline)</label>
</div>
</details>
</div>
<p id="imp-local-status" class="muted" role="status"></p>
<div class="actions">
<button type="button" id="imp-local-submit" class="btn-run">Importera projekt</button>
<button type="button" id="imp-close-1" class="btn-soft">Avbryt</button>
</div>
</div>

<div id="imp-panel-github" hidden>
<p class="muted" style="margin:0 0 0.55rem;">Välj ett av dina GitHub-repon eller klistra in en adress. AI Studio klonar repot till din snabba arbetsyta och kopplar allt automatiskt.</p>
<div id="imp-gh-login-note" class="gh-auth-box" hidden>
<p id="imp-gh-hint" class="muted" style="margin:0 0 0.45rem;"></p>
<button type="button" id="imp-gh-login-btn" class="btn-run">Logga in på GitHub</button>
</div>
<input type="text" id="imp-gh-filter" placeholder="Filtrera dina GitHub-repon…" style="width:100%;margin-bottom:0.45rem;" hidden>
<ul id="imp-gh-list" class="fs-list" style="max-height:190px;" hidden></ul>
<label for="imp-gh-url">GitHub-adress (HTTPS eller SSH)</label>
<input type="text" id="imp-gh-url" placeholder="github.com/anvandare/repo" style="width:100%;margin:0.25rem 0 0.6rem;">
<label for="imp-gh-name">Projektnamn (valfritt)</label>
<input type="text" id="imp-gh-name" maxlength="80" placeholder="Hämtas från repots namn" style="width:100%;margin:0.2rem 0 0.6rem;">
<p id="imp-gh-status" class="muted" role="status"></p>
<div class="actions">
<button type="button" id="imp-gh-submit" class="btn-run">Klona &amp; öppna i AI Studio</button>
<button type="button" id="imp-close-2" class="btn-soft">Avbryt</button>
</div>
</div>
</dialog>

<dialog id="release-dialog" class="modal" aria-labelledby="release-title">
<h3 id="release-title">Bekräfta release till main</h3>
<p id="release-desc">Den verifierade koden kommer att publiceras till release-grenen (main).</p>
<div class="actions">
<button type="button" id="release-confirm" class="btn-run">Ja, släpp till main</button>
<button type="button" id="release-cancel" class="btn-soft">Avbryt</button>
</div>
</dialog>

<dialog id="gh-help-dialog" class="modal" aria-labelledby="gh-help-title">
<h3 id="gh-help-title">Så funkar GitHub i AI Studio</h3>
<ol class="drawer-list" style="margin:0.5rem 0 0.85rem;">
<li><strong>Molnbackup &amp; historik:</strong> Din dator är alltid huvudkopian. GitHub sparar en säker kopia och hela versionshistoriken så du aldrig tappar arbete och enkelt kan jobba från fler datorer.</li>
<li><strong>Privat som standard:</strong> När du skapar ett nytt repo här blir det <em>privat</em> så bara du ser koden. Inget laddas upp förrän du har granskat och klickat <em>Ladda upp nu</em>.</li>
<li><strong>Saknar du konto?</strong> Skapa ett gratis konto på <code>github.com</code> först. Sedan loggar du in direkt här med 1 klick via en 8-teckens engångskod.</li>
<li><strong><code>dev</code>, <code>main</code> och Pull Request:</strong> Teamet bygger och testar på <code>dev</code>. Din godkända version släpps till <code>main</code> – eller granskas via en Pull Request med AI Studios verifieringskvitto.</li>
</ol>
<div class="actions">
<button type="button" id="gh-help-connect" class="btn-run">Koppla till GitHub nu</button>
<button type="button" id="gh-help-close" class="btn-soft">Stäng</button>
</div>
</dialog>

<dialog id="gh-dialog" class="modal" aria-labelledby="gh-dialog-title">
<h3 id="gh-dialog-title">Steg 1 av 2 · Koppla till GitHub</h3>
<p class="muted" style="margin:0 0 0.65rem;">Här kopplar du projektet till ett privat repo (eller en befintlig adress). <strong>Inget laddas upp ännu</strong> – i steg 2 får du granska filer, grenar och hemlighetskontroll innan du skickar något.</p>
<div id="gh-auth-box" class="gh-auth-box">
<p id="gh-auth-hint" class="muted" style="margin:0 0 0.5rem;"></p>
<div id="gh-auth-cta" class="actions" hidden>
<button type="button" id="gh-auth-start" class="btn-run">Logga in på GitHub</button>
</div>
<div id="gh-auth-pending" hidden>
<p class="muted" style="margin:0;">1. Kopiera engångskoden nedan och godkänn på GitHub (konfigurerar även git-inloggning lokalt):</p>
<div id="gh-device-code" class="device-code"></div>
<div class="actions">
<button type="button" id="gh-device-open" class="btn-preview">Kopiera kod &amp; öppna GitHub ↗</button>
<button type="button" id="gh-auth-cancel" class="btn-soft">Avbryt inloggning</button>
</div>
<p id="gh-auth-poll-status" class="muted" role="status" style="margin:0.45rem 0 0;"></p>
</div>
</div>
<form id="gh-connect-form">
<label for="gh-create-name">Skapa nytt privat GitHub-repo (rekommenderat)</label>
<input type="text" id="gh-create-name" placeholder="t.ex. breakout-spel" style="width:100%;margin:0.3rem 0 0.75rem;">
<p class="muted" style="margin:0 0 0.35rem;">Eller koppla till en befintlig GitHub-adress (HTTPS eller SSH):</p>
<label for="gh-remote-url" class="sr-only">Befintlig GitHub-adress</label>
<input type="text" id="gh-remote-url" placeholder="github.com/anvandare/repo" style="width:100%;margin:0.2rem 0 0.75rem;">
<p id="gh-connect-status" class="muted" role="status"></p>
<div class="actions">
<button type="submit" id="gh-connect-submit" class="btn-run">Koppla &amp; gå till granskning</button>
<button type="button" id="gh-connect-cancel" class="btn-soft">Avbryt</button>
</div>
</form>
</dialog>

<dialog id="gh-push-dialog" class="modal" aria-labelledby="gh-push-title">
<h3 id="gh-push-title">Granska uppladdning till GitHub</h3>
<p id="gh-push-summary"></p>
<p id="gh-push-meta" class="muted" style="margin:0 0 0.5rem;"></p>
<div id="gh-preflight-ok" class="muted" style="margin:0.35rem 0;" hidden></div>
<div id="gh-preflight-block" class="warn-box" hidden></div>
<ul id="gh-push-commits" class="drawer-list"></ul>
<div id="gh-wf-warn" class="warn-box" hidden>
<strong>Varning:</strong> Dessa commits ändrar filer under <code>.github/</code> (workflows/actions) som körs direkt på GitHub.
<label class="check" style="margin-top:0.35rem;"><input type="checkbox" id="gh-allow-wf"> Jag har granskat diffen och godkänner push av <code>.github/</code></label>
</div>
<div id="gh-d9-offer" class="gh-auth-box" style="margin-top:0.7rem;" hidden>
<p style="margin:0 0 0.45rem;"><strong>Uppladdning klar!</strong> Vill du att AI Studio automatiskt säkerhetskopierar <code>dev</code> till detta repo efter varje verifierad uppgift (mandat D9)? Aldrig <code>main</code>, aldrig force-push.</p>
<div class="actions">
<button type="button" id="gh-d9-accept" class="btn-run">Aktivera auto-backup (D9)</button>
<button type="button" id="gh-d9-skip" class="btn-soft">Inte nu</button>
</div>
</div>
<p id="gh-push-status" class="muted" role="status"></p>
<div id="gh-push-actions" class="actions">
<button type="button" id="gh-push-confirm" class="btn-run">Ladda upp nu</button>
<button type="button" id="gh-push-cancel" class="btn-soft">Senare</button>
</div>
</dialog>

<dialog id="gh-manage-dialog" class="modal" aria-labelledby="gh-manage-title">
<h3 id="gh-manage-title">Hantera GitHub-koppling</h3>
<p id="gh-manage-repo" class="path-preview" style="margin:0 0 0.4rem;"></p>
<p id="gh-manage-sync" class="muted" style="margin:0 0 0.65rem;"></p>
<div id="gh-manage-bk-warn" class="warn-box" hidden></div>
<label class="check"><input type="checkbox" id="gh-opt-d9"> Automatisk backup av <code>dev</code> efter verifierade uppgifter (mandat D9 – bundet till detta repo, aldrig <code>main</code>)</label>
<label class="check"><input type="checkbox" id="gh-opt-manual"> Jag hanterar git själv (behåll statusbrickan, stäng av pushknappar och D9)</label>
<p id="gh-manage-status" class="muted" role="status"></p>
<details class="subtle-details" style="margin:0.5rem 0 0.75rem;">
<summary>Visa git-kommandon</summary>
<div class="details-body">
<ul id="gh-cmd-log" class="events-list"></ul>
</div>
</details>
<div class="drawer-section" style="display:flex;justify-content:space-between;align-items:center;flex-wrap:wrap;gap:0.5rem;">
<button type="button" id="gh-disconnect-btn" class="btn-stop">Koppla bort från projektet</button>
<button type="button" id="gh-manage-close" class="btn-soft">Stäng</button>
</div>
<p class="muted" style="margin:0.45rem 0 0;font-size:0.8rem;">Att koppla bort tar bara bort den lokala fjärrkopplingen och stänger av D9 – ditt repo på GitHub ligger kvar orört.</p>
</dialog>

<dialog id="task-drawer" class="modal drawer" aria-labelledby="drawer-title">
<div class="drawer-header">
<div>
<h3 id="drawer-title">Uppgift</h3>
<p id="drawer-sub" class="muted" style="margin:0;"></p>
</div>
<button type="button" id="drawer-close" class="btn-soft">Stäng</button>
</div>
<div id="drawer-pills" class="meta-pills"></div>
<p id="drawer-reason" class="muted" hidden></p>
<div class="drawer-section">
<strong>Mål &amp; kontrakt</strong>
<p id="drawer-objective"></p>
<strong>Acceptanskriterier</strong>
<ul id="drawer-acceptance" class="drawer-list"></ul>
<strong>Filer</strong>
<p id="drawer-files" class="path-preview"></p>
</div>
<div class="drawer-section">
<strong>Mänsklig vägledning</strong>
<ul id="drawer-notes" class="drawer-list"></ul>
<form id="task-note-form" style="margin-top:0.6rem;">
<label for="task-note-input" class="sr-only">Vägledning till uppgiften</label>
<textarea id="task-note-input" maxlength="1000" placeholder="Skriv vägledning till byggaren inför nästa försök…" style="width:100%;min-height:4.5rem;margin-bottom:0.45rem;"></textarea>
<label class="check"><input type="checkbox" id="task-note-unblock"> Återaktivera uppgiften om den är blockerad</label>
<div class="actions">
<button type="submit" class="btn-run">Spara vägledning</button>
</div>
<p id="task-note-status" class="muted" role="status"></p>
</form>
</div>
<div class="drawer-section">
<strong>Kodändringar (skrivskyddad diff)</strong>
<p id="drawer-diff-stat" class="muted" style="margin:0.2rem 0 0;"></p>
<div id="drawer-diff" class="diff-box" hidden></div>
</div>
<div class="drawer-section">
<strong>Händelselogg</strong>
<ul id="drawer-events" class="events-list"></ul>
</div>
</dialog>

<dialog id="brief-dialog" class="modal modal-wide" aria-labelledby="brief-title">
<h3 id="brief-title">Projektpärm · Vision &amp; krav</h3>
<p class="muted" style="margin:0 0 0.65rem;">Här styr du vad teamet ska bygga och vilka regler de aldrig får bryta mot. Agenterna läser pärmen i varje steg, men kan aldrig själva ändra den.</p>
<div class="actions" style="margin-bottom:0.65rem;">
<label class="btn-soft" style="display:inline-flex;align-items:center;padding:0.45rem 0.85rem;min-height:44px;border:1px solid var(--border);border-radius:var(--radius-sm);cursor:pointer;">
Ladda textfil till Vision (.md/.txt)
<input type="file" id="brief-file-input" accept=".md,.txt,text/markdown,text/plain" hidden>
</label>
<span id="brief-baseline" class="muted"></span>
</div>
<label for="brief-vision"><strong>Vision &amp; produktplan</strong> (<code>.ai/VISION.md</code>)</label>
<textarea id="brief-vision" maxlength="60000" style="width:100%;min-height:9rem;margin:0.25rem 0 0.7rem;" placeholder="Beskriv vad appen ska göra, vem den är till för och vad som räknas som klart…"></textarea>
<label for="brief-reqs"><strong>Fasta krav &amp; regler</strong> (<code>.ai/requirements/REQ.md</code>)</label>
<textarea id="brief-reqs" maxlength="60000" style="width:100%;min-height:7.5rem;margin:0.25rem 0 0.65rem;" placeholder="T.ex. Exakta öresberäkningar (aldrig float), inga riktiga kunddata, svenska i gränssnittet…"></textarea>
<details class="subtle-details" style="margin-bottom:0.75rem;">
<summary>Extra känsliga filer (hårdare granskning)</summary>
<div class="details-body" style="margin-top:0.35rem;">
<label for="brief-critical">En fil eller ett mönster per rad (ändringar här kräver alltid oberoende tester + granskning)</label>
<textarea id="brief-critical" style="width:100%;min-height:4.5rem;margin-top:0.25rem;" placeholder="t.ex. runtime/schema.sql&#10;runtime/product/payment.ts"></textarea>
</div>
</details>
<p id="brief-status" class="muted" role="status"></p>
<div class="actions">
<button type="button" id="brief-save" class="btn-run">Spara &amp; lås för teamet</button>
<button type="button" id="brief-close" class="btn-soft">Stäng</button>
</div>
</dialog>

<dialog id="remote-dialog" class="modal" aria-labelledby="remote-title">
<h3 id="remote-title">Mobilåtkomst (Tailscale) &amp; pushnotiser</h3>
<p class="muted" style="margin:0 0 0.65rem;">Styr AI Studio från mobilen över ditt eget krypterade Tailscale-nätverk utan att öppna någon port mot internet. Servern lyssnar alltid enbart på <code>127.0.0.1</code>.</p>
<div id="remote-ts-detected" class="path-picker-box" hidden>
<div class="path-picker-top">
<strong>Upptäckt Tailscale-adress</strong>
<button type="button" id="remote-use-detected" class="btn-soft">Använd denna</button>
</div>
<div id="remote-ts-host-text" class="path-preview"></div>
</div>
<div class="drawer-section" style="margin-top:0.5rem;">
<label for="remote-host-input"><strong>Tillåten Tailscale-adress (<code>*.ts.net</code>)</strong></label>
<input type="text" id="remote-host-input" placeholder="t.ex. min-dator.tail1234.ts.net" maxlength="140" style="width:100%;margin:0.25rem 0 0.5rem;">
<p class="muted" style="margin:0 0 0.6rem;font-size:0.84rem;">Kör en gång i Ubuntu-terminalen för HTTPS-tunnel till mobilen: <code id="remote-serve-cmd">tailscale serve --bg 8765</code></p>
<p id="remote-open-wrap" style="margin:0 0 0.6rem;" hidden>Mobiladress: <a id="remote-open-url" class="preview-link" target="_blank" rel="noopener"></a></p>
</div>
<div class="drawer-section">
<label for="remote-notify-input"><strong>Pushnotis till mobilen via ntfy (valfritt)</strong></label>
<p class="muted" style="margin:0.15rem 0 0.35rem;font-size:0.84rem;">Installera appen <strong>ntfy</strong> på mobilen, prenumerera på ett eget hemligt ämnesnamn och ange det här så plingar det när teamet vill ha beslut.</p>
<input type="text" id="remote-notify-input" placeholder="t.ex. aistudio-mitt-hemliga-namn" maxlength="160" style="width:100%;margin-bottom:0.5rem;">
</div>
<p id="remote-status" class="muted" role="status"></p>
<div class="actions">
<button type="button" id="remote-save" class="btn-run">Spara</button>
<button type="button" id="remote-notify-test" class="btn-soft">Skicka testnotis</button>
<button type="button" id="remote-close" class="btn-soft">Stäng</button>
</div>
</dialog>

<div id="toast" class="toast" role="status" hidden></div>

<template id="goal-row"><tr data-testid="goal-row" data-id=""><td></td><td data-testid="task-status"></td></tr></template>
<template id="task-row"><tr data-testid="task-row" data-id=""><td></td><td data-testid="task-status"></td></tr></template>
<template id="inbox-item"><li data-testid="inbox-item-">
<div class="inbox-head"><span class="item-kind"></span><span class="inbox-ref"></span></div>
<h3></h3><p class="inbox-text"></p>
<div class="inbox-meta-box" hidden></div>
<div class="inbox-reply-box" hidden></div>
<div class="actions">
<button type="button" class="approve" data-testid="approve-">Godkänn</button>
<button type="button" data-testid="dismiss-">Avfärda</button>
</div>
</li></template>
<template id="role-row"><tr><td data-testid="role-"></td><td><div></div><select></select></td><td></td></tr></template>
<template id="rationale"><li data-testid="rationale"></li></template>
<template id="reply-turn"><li data-testid="chat-reply"></li></template>
<script type="module">
const byId = id => document.getElementById(id);
const tokenHeader = () => ({"X-AIStudio-Token": document.querySelector('meta[name="aistudio-token"]').content});
const picker = byId("project-picker");
const project = byId("chat-project");
const controls = byId("chat-controls");
const message = byId("chat-message");
const transcript = byId("chat-transcript");
const status = byId("chat-status");
const goalMode = byId("chat-goal-mode");
const card = byId("goal-proposal");
const confirmGoal = byId("confirm-goal");
const confirmGoalRun = byId("confirm-goal-run");
const draftGoalNow = byId("draft-goal-now");
let history = [];
let pendingGoal = null;
let chatContext = 0;
let generation = 0;
let activeRefresh = null;
let refreshPending = false;
let refreshTimer;
const resolvedIds = new Map();
const answering = new Set();
const inboxDrafts = new Map();
let inboxItems;
let inboxSignature;
const teamControls = byId("team-controls");
const teamStatus = byId("team-status");
const roleMode = byId("role-mode");
const saveRoles = byId("save-roles");
const roleMutations = new Set();
let teamLoad;
const refreshStatus = byId("refresh-status");
const nav = document.querySelectorAll("nav [data-view]");
const navInbox = document.querySelector('nav [data-view="inbox"]');
const countFields = document.querySelectorAll('[data-testid^="count-"]');
const numberFormat = new Intl.NumberFormat("sv-SE");
const newTabs = [...byId("new-tabs").querySelectorAll('[role="tab"]')];
const goalForm = byId("goal-form");
const goalControls = byId("goal-controls");
const goalStatus = byId("goal-status");
let savingGoal = false;
let workspaceDir = "";
let discoveredProjects = [];
let pathEditedManually = false;
let toastTimer;
let liveAlerts = [];
let currentOpenCount = 0;
let eventSource = null;
let drawerTaskId = "";
let activeCallsSnapshot = [];
let activeCallsCapturedAt = 0;
let activeCallsTimer = null;
let lastPreviewPath = "";
let lastPreviewKind = "";
let lastPreviewRunning = false;

function formatElapsed(sec) {
    const s = Math.max(0, Math.floor(sec));
    const m = Math.floor(s / 60);
    const rem = s % 60;
    return m > 0 ? m + "m " + String(rem).padStart(2, "0") + "s" : rem + "s";
}

function renderActiveCallsStrip() {
    const box = byId("live-active");
    if (!box) return;
    box.replaceChildren();
    if (!activeCallsSnapshot.length) {
        box.hidden = true;
        if (activeCallsTimer) { clearInterval(activeCallsTimer); activeCallsTimer = null; }
        return;
    }
    const delta = Math.max(0, Math.floor((Date.now() - activeCallsCapturedAt) / 1000));
    for (const c of activeCallsSnapshot) {
        const row = document.createElement("div");
        row.className = "live-active-item";
        const dot = document.createElement("span");
        dot.className = "dot live";
        dot.setAttribute("aria-hidden", "true");
        const who = document.createElement("span");
        who.className = "live-agent-badge";
        who.textContent = c.agent + " · " + roleName(c.role) + (c.task ? " (" + c.task + ")" : "");
        const act = document.createElement("span");
        act.textContent = c.activity || "Arbetar…";
        const elap = document.createElement("span");
        elap.className = "live-elapsed";
        elap.textContent = formatElapsed((c.elapsed_s || 0) + delta);
        row.append(dot, who, act, elap);
        box.append(row);
    }
    box.hidden = false;
    if (!activeCallsTimer) {
        activeCallsTimer = setInterval(() => {
            if (!document.hidden && activeCallsSnapshot.length) renderActiveCallsStrip();
        }, 1000);
    }
}

const liveFeedDetails = byId("live-feed-details");
if (liveFeedDetails) {
    try {
        if (localStorage.getItem("aistudio-live-feed") === "open") liveFeedDetails.open = true;
    } catch {}
    liveFeedDetails.addEventListener("toggle", () => {
        try { localStorage.setItem("aistudio-live-feed", liveFeedDetails.open ? "open" : "closed"); } catch {}
    });
}

function showToast(text) {
    const el = byId("toast");
    el.textContent = text;
    el.hidden = false;
    clearTimeout(toastTimer);
    toastTimer = setTimeout(() => { el.hidden = true; }, 3500);
}

// Theme management (respects prefers-color-scheme and remembers toggle in localStorage)
const savedTheme = (() => { try { return localStorage.getItem("aistudio-theme"); } catch { return null; } })();
const prefersDark = window.matchMedia && window.matchMedia("(prefers-color-scheme: dark)").matches;
function applyTheme(theme) {
    document.documentElement.dataset.theme = theme;
    byId("theme-toggle").textContent = theme === "dark" ? "Ljust" : "Mörkt";
    try { localStorage.setItem("aistudio-theme", theme); } catch {}
}
applyTheme(savedTheme || (prefersDark ? "dark" : "light"));
byId("theme-toggle").addEventListener("click", () => {
    applyTheme(document.documentElement.dataset.theme === "dark" ? "light" : "dark");
});

function slugify(name) {
    return name.toLowerCase()
        .replace(/å/g, "a").replace(/ä/g, "a").replace(/ö/g, "o")
        .replace(/[^a-z0-9]+/g, "-").replace(/^-+|-+$/g, "") || "nytt-projekt";
}

function showNewTab(active) {
    for (const tab of newTabs) {
        const selected = tab === active;
        tab.setAttribute("aria-selected", String(selected));
        tab.tabIndex = selected ? 0 : -1;
        byId(tab.getAttribute("aria-controls")).hidden = !selected;
    }
}

function showView(view) {
    const openingTeam = view === "team" && byId("team").hidden;
    for (const button of nav) {
        const selected = button.dataset.view === view;
        byId(button.dataset.view).hidden = !selected;
        if (selected) button.setAttribute("aria-current", "true");
        else button.removeAttribute("aria-current");
    }
    if (openingTeam && !teamLoad && picker.value && !roleMutations.has(picker.value)) loadTeam(picker.value);
    if (openingTeam) {
        loadTelemetry();
        loadRoleModels(picker.value);
        loadLocalConfig();
    }
}

for (const button of nav) {
    button.addEventListener("click", () => showView(button.dataset.view));
}
byId("open-new").addEventListener("click", () => {
    showView("new");
    showNewTab(byId("spark-tab"));
    byId("spark-tab").focus();
});
byId("sidebar-new").addEventListener("click", () => {
    showView("new");
    showNewTab(byId("spark-tab"));
    byId("spark-name").focus();
});
byId("decisions-open").addEventListener("click", () => showView("inbox"));

for (const tab of newTabs) {
    tab.addEventListener("click", () => showNewTab(tab));
    tab.addEventListener("keydown", event => {
        const index = newTabs.indexOf(tab);
        const targets = {ArrowLeft: 1 - index, ArrowRight: 1 - index, Home: 0, End: 1};
        const target = newTabs[targets[event.key]];
        if (!target) return;
        event.preventDefault();
        showNewTab(target);
        target.focus();
    });
}

async function fetchJSON(path, options, fallback, allowNegotiationResult = false) {
    let response, data;
    try {
        response = await fetch(path, options);
        data = await response.json();
    } catch {
        throw new Error(fallback);
    }
    if (!response.ok || !(data?.ok || (allowNegotiationResult && data?.roles && data?.status))) {
        const error = data?.error;
        throw new Error(error === "forbidden" ? "Ladda om sidan och försök igen." : error || fallback);
    }
    return data;
}

function renderSidebarCards(apiProjects) {
    const box = byId("project-cards");
    box.replaceChildren();
    const byIdMap = new Map();
    for (const p of apiProjects) {
        byIdMap.set(p.id, {id: p.id, name: p.name, running: false, open_questions: 0, registered: true, path: ""});
    }
    for (const d of discoveredProjects) {
        const existing = byIdMap.get(d.id);
        if (existing) {
            existing.running = d.running;
            existing.open_questions = d.open_questions;
            existing.path = d.path;
        } else {
            byIdMap.set(d.id, d);
        }
    }
    for (const item of byIdMap.values()) {
        const btn = document.createElement("button");
        btn.type = "button";
        btn.className = "proj-card";
        btn.setAttribute("aria-pressed", String(item.id === picker.value));
        const meta = document.createElement("span");
        meta.className = "proj-meta";
        const dot = document.createElement("span");
        dot.className = item.running ? "dot live" : "dot";
        const name = document.createElement("span");
        name.className = "proj-name";
        name.textContent = item.name;
        meta.append(dot, name);
        btn.append(meta);
        if (item.open_questions > 0) {
            const pill = document.createElement("span");
            pill.className = "mini-pill";
            pill.textContent = numberFormat.format(item.open_questions);
            btn.append(pill);
        }
        btn.addEventListener("click", async () => {
            if (!item.registered && item.path) {
                try {
                    const opened = await postJSON("/api/projects/open", {path: item.path}, "Projektet kunde inte öppnas.");
                    await loadProjects(opened.id);
                    return;
                } catch (err) {
                    showToast(err.message);
                    return;
                }
            }
            if (picker.value !== item.id) {
                picker.value = item.id;
                changeProject();
            }
        });
        box.append(btn);
    }
}

function renderRows(kind, items, emptyText) {
    const body = byId(kind + "s");
    body.replaceChildren();
    if (!items.length) {
        const cell = body.insertRow().insertCell();
        cell.colSpan = 2;
        cell.textContent = emptyText;
    }
    for (const item of items) {
        const row = byId(kind + "-row").content.firstElementChild.cloneNode(true);
        row.dataset.id = item.id;
        row.cells[0].textContent = item.title;
        const chip = document.createElement("span");
        chip.className = "status-chip";
        chip.dataset.status = item.status;
        chip.textContent = item.status;
        row.cells[1].replaceChildren(chip);
        if (kind === "goal" && ["queued", "blocked", "paused"].includes(item.status)) {
            const pbtn = document.createElement("button");
            pbtn.type = "button";
            pbtn.className = "btn-soft goal-action";
            pbtn.dataset.testid = "park-goal-" + item.id;
            pbtn.textContent = "Parkera";
            pbtn.style.marginLeft = "8px";
            pbtn.addEventListener("click", async () => {
                pbtn.disabled = true;
                try {
                    await postJSON("/api/goal/park", {project: picker.value, goal_id: item.id}, "Målet kunde inte parkeras.");
                    showToast("Mål " + item.id + " parkerades.");
                    requestRefresh("mutation");
                } catch (err) {
                    showToast(err.message);
                    pbtn.disabled = false;
                }
            });
            row.cells[1].append(pbtn);
        } else if (kind === "goal" && item.status === "parked") {
            const ubtn = document.createElement("button");
            ubtn.type = "button";
            ubtn.className = "btn-soft goal-action";
            ubtn.dataset.testid = "unpark-goal-" + item.id;
            ubtn.textContent = "Återaktivera";
            ubtn.style.marginLeft = "8px";
            ubtn.addEventListener("click", async () => {
                ubtn.disabled = true;
                try {
                    await postJSON("/api/goal/unpark", {project: picker.value, goal_id: item.id}, "Målet kunde inte återaktiveras.");
                    showToast("Mål " + item.id + " återaktiverades.");
                    requestRefresh("mutation");
                } catch (err) {
                    showToast(err.message);
                    ubtn.disabled = false;
                }
            });
            row.cells[1].append(ubtn);
        }
        if (kind === "task") {
            row.title = "Klicka för att visa kontrakt, händelser och lämna vägledning";
            row.addEventListener("click", () => openTaskDrawer(picker.value, item.id));
        }
        body.append(row);
    }
}

function updateAttentionUI() {
    const total = currentOpenCount + liveAlerts.length;
    const projName = picker.selectedOptions?.[0]?.textContent || "";
    const baseTitle = projName ? "AI Studio · " + projName : "AI Studio";
    document.title = total > 0 ? "(!) (" + numberFormat.format(total) + ") " + baseTitle : baseTitle;

    const banner = byId("decisions-banner");
    navInbox.dataset.badge = currentOpenCount > 0 ? numberFormat.format(currentOpenCount) : "";
    if (total === 0) {
        banner.hidden = true;
        return;
    }
    const parts = [];
    if (currentOpenCount > 0) {
        parts.push(currentOpenCount === 1 ? "1 beslut väntar på dig" : numberFormat.format(currentOpenCount) + " beslut väntar på dig");
    }
    if (liveAlerts.length > 0) {
        parts.push(liveAlerts.length === 1 ? "1 uppmärksamhetspunkt" : numberFormat.format(liveAlerts.length) + " uppmärksamhetspunkter");
    }
    byId("decisions-title").textContent = parts.join(" · ");
    const firstOpen = (inboxItems?.items || []).find(it => !resolvedIds.get(picker.value)?.has(it.id));
    byId("decisions-summary").textContent = firstOpen ? firstOpen.title : (liveAlerts[0]?.label || "");
    banner.hidden = false;
}

function renderLive(data) {
    liveAlerts = data.alerts || [];
    updateAttentionUI();
    const previewBtn = byId("preview-open");
    const previewLink = byId("preview-link");
    const previewStop = byId("preview-stop");
    const vscodeBtn = byId("vscode-open");
    lastPreviewPath = data.preview_path || data.preview_url || "";
    lastPreviewKind = data.preview_kind || "";
    lastPreviewRunning = Boolean(data.preview_running);
    if (previewBtn) {
        previewBtn.hidden = !data.can_preview;
        previewBtn.textContent = (lastPreviewKind === "dynamic" && lastPreviewRunning)
            ? "Öppna appen" : "Provkör appen";
    }
    if (vscodeBtn) vscodeBtn.hidden = !data.can_vscode;
    if (previewStop) previewStop.hidden = !(data.can_preview && lastPreviewKind === "dynamic" && lastPreviewRunning);
    if (previewLink) {
        const showLink = data.can_preview && lastPreviewPath && (lastPreviewKind !== "dynamic" || lastPreviewRunning);
        if (showLink) {
            previewLink.href = lastPreviewPath;
            previewLink.hidden = false;
        } else {
            previewLink.hidden = true;
            previewLink.removeAttribute("href");
        }
    }
    for (const step of data.steps || []) {
        const el = document.querySelector(`#stepper .step-item[data-step="${step.key}"]`);
        if (el) el.dataset.state = step.state;
    }
    activeCallsSnapshot = data.running ? (data.active_calls || []) : [];
    activeCallsCapturedAt = Date.now();
    renderActiveCallsStrip();
    const feed = data.feed || [];
    const feedDetails = byId("live-feed-details");
    const feedList = byId("live-feed");
    const feedCount = byId("live-feed-count");
    if (feedDetails && feedList) {
        feedList.replaceChildren();
        if (feedCount) feedCount.textContent = numberFormat.format(feed.length);
        feedDetails.hidden = feed.length === 0;
        for (const f of feed) {
            const li = document.createElement("li");
            const tm = document.createElement("span");
            tm.className = "event-time";
            tm.textContent = f.at || "";
            const ag = document.createElement("span");
            ag.className = "live-feed-agent";
            ag.textContent = f.agent + (f.task ? " · " + f.task : "");
            const txt = document.createElement("span");
            txt.textContent = f.text;
            li.append(tm, ag, txt);
            feedList.append(li);
        }
    }
    const list = byId("live-events");
    list.replaceChildren();
    for (const ev of (data.events || []).slice(0, 5)) {
        const li = document.createElement("li");
        const time = document.createElement("span");
        time.className = "event-time";
        time.textContent = ev.at;
        const text = document.createElement("span");
        text.textContent = ev.label;
        li.append(time, text);
        list.append(li);
    }
    const timingBox = byId("live-timing");
    timingBox.replaceChildren();
    const timing = data.timing || [];
    timingBox.hidden = timing.length === 0;
    for (const item of timing) {
        const pill = document.createElement("span");
        pill.className = "timing-pill";
        const mins = item.seconds >= 60 ? (item.seconds / 60).toFixed(1).replace(".", ",") + " min" : item.seconds + " s";
        const lbl = document.createElement("strong");
        lbl.textContent = item.label;
        pill.append(lbl, " · " + mins + " (" + numberFormat.format(item.count) + "×)");
        timingBox.append(pill);
    }
}

function renderOverview(data) {
    byId("overview-details").hidden = data.empty;
    byId("brief-open").hidden = data.empty;
    byId("run-start").hidden = data.empty || data.running;
    byId("run-stop").hidden = data.empty || !data.running;
    if (data.empty) {
        byId("brief-open").hidden = true;
        byId("vscode-open").hidden = true;
        byId("preview-open").hidden = true;
        byId("preview-link").hidden = true;
        byId("sidebar-env").hidden = true;
        refreshStatus.textContent = data.message;
        return;
    }
    byId("project-status").textContent = data.name + (data.running ? " · Körning pågår" : " · Ingen körning pågår");
    for (const count of countFields) {
        const value = data.counts[count.dataset.testid.slice("count-".length)];
        count.textContent = Number.isInteger(value) ? numberFormat.format(value) : "–";
    }
    renderRows("goal", data.goals, "Projektet har inga mål ännu.");
    renderRows("task", data.tasks, "Projektet har inga uppgifter ännu.");
    const guidance = byId("guidance");
    guidance.replaceChildren();
    const items = data.items.length ? data.items : [{label: "Inga råd just nu."}];
    for (const item of items) {
        const line = document.createElement("li");
        line.textContent = item.label;
        if (item.command) {
            const command = document.createElement("code");
            command.textContent = item.command;
            line.append(document.createElement("br"), command);
        }
        guidance.append(line);
    }
    byId("preview").textContent = data.preview?.command || "Inget förhandsvisningskommando finns.";
    const sandbox = data.env.sandbox;
    const sandboxLabel = sandbox.ok ? "Sandlådan är tillgänglig." : "Sandlådan är inte tillgänglig.";
    byId("sandbox").textContent = [sandboxLabel, sandbox.detail].filter(Boolean).join(" ");
    const sdot = byId("sandbox-dot");
    if (sdot) sdot.className = sandbox.ok ? "dot live" : "dot";
    const agents = data.env.approved_agents;
    byId("approved-agents").textContent = agents.length
        ? "Godkända agenter · " + agents.join(", ") : "Inga godkända agenter.";
    const sideEnv = byId("sidebar-env");
    if (sideEnv) {
        sideEnv.replaceChildren();
        const mkPill = (label, ok) => {
            const pill = document.createElement("span");
            pill.className = "env-pill";
            const d = document.createElement("span");
            d.className = ok ? "dot live" : "dot";
            pill.append(d, label);
            return pill;
        };
        sideEnv.append(mkPill(sandbox.ok ? "Sandlåda" : "Ingen sandlåda", sandbox.ok));
        for (const ag of agents) sideEnv.append(mkPill(ag, true));
        sideEnv.hidden = false;
    }
}

function updateDecisionsBanner(items) {
    currentOpenCount = (items || []).length;
    updateAttentionUI();
}

function discussInAdvisor(projectId, item) {
    showView("advisor");
    if (projectId && project.value !== projectId) {
        project.value = projectId;
        resetChat();
    }
    const refParts = [item.id, item.goal, item.task].filter(Boolean).join(" · ");
    const lines = [
        "Hjälp mig förstå och besluta kring " + refParts + " (" + item.title + "):",
        "",
        item.text || "(ingen beskrivning)",
    ];
    if (item.consequence) lines.push("", "Konsekvens: " + item.consequence);
    if (item.recommendation) lines.push("Rekommendation i inkorgen: " + item.recommendation);
    lines.push("", "Vad innebär alternativen här, och vad rekommenderar du att jag svarar?");
    message.value = lines.join("\n");
    message.style.height = "auto";
    message.style.height = Math.min(message.scrollHeight, 176) + "px";
    message.focus();
}

function renderInbox(data, projectId) {
    inboxItems = data;
    const items = data.items.filter(item => !resolvedIds.get(projectId).has(item.id));
    updateDecisionsBanner(items);
    const signature = JSON.stringify(items);
    if (signature === inboxSignature) return;
    inboxSignature = signature;
    const empty = byId("inbox-empty");
    empty.hidden = items.length > 0;
    empty.textContent = "Det finns inga öppna frågor. Nya frågor visas här när projektet behöver ett beslut.";
    const list = byId("inbox-items");
    list.replaceChildren();
    const kinds = {
        release: "Release", ideation: "Idéförslag", audit: "Granskningsfynd",
        domain: "Beslut", defects: "Kvalitetsfynd", env: "Miljö",
        budget: "Budget", replan: "Omplanering", plan_approval: "Plangranskning", login: "Inloggning",
    };
    for (const item of items) {
        const entry = byId("inbox-item").content.firstElementChild.cloneNode(true);
        entry.dataset.testid = "inbox-item-" + item.id;
        const kindSpan = entry.querySelector(".item-kind");
        kindSpan.textContent = kinds[item.kind] || item.kind;
        kindSpan.dataset.kind = item.kind;
        const refSpan = entry.querySelector(".inbox-ref");
        const refs = [item.id, item.goal, item.task].filter(Boolean);
        refSpan.textContent = refs.join(" · ");
        if (item.goal_title) refSpan.title = item.goal_title;
        entry.querySelector("h3").textContent = item.title;
        entry.querySelector(".inbox-text").textContent = item.text;

        const metaBox = entry.querySelector(".inbox-meta-box");
        const hasMeta = Boolean(item.consequence || item.recommendation || item.accept_help || item.dismiss_help);
        if (hasMeta) {
            metaBox.hidden = false;
            const addMetaLine = (label, val) => {
                if (!val) return;
                const p = document.createElement("p");
                const b = document.createElement("strong");
                b.textContent = label + ": ";
                p.append(b, document.createTextNode(val));
                metaBox.append(p);
            };
            if (item.goal_title) addMetaLine("Gäller mål", item.goal_title);
            addMetaLine("Vad händer nu", item.consequence);
            addMetaLine("Rekommendation", item.recommendation);
            if (item.accept_help || item.dismiss_help) {
                const choices = document.createElement("div");
                choices.className = "inbox-choices";
                if (item.accept_help) {
                    const p = document.createElement("p");
                    const b = document.createElement("strong");
                    b.textContent = "Godkänn → ";
                    p.append(b, document.createTextNode(item.accept_help));
                    choices.append(p);
                }
                if (item.dismiss_help) {
                    const p = document.createElement("p");
                    const b = document.createElement("strong");
                    b.textContent = "Avfärda → ";
                    p.append(b, document.createTextNode(item.dismiss_help));
                    choices.append(p);
                }
                metaBox.append(choices);
            }
        }

        for (const button of entry.querySelectorAll("button")) {
            const accept = button.dataset.testid === "approve-";
            button.dataset.testid += item.id;
            button.setAttribute("aria-label", button.textContent + " " + item.id + ": " + item.title);
            button.disabled = answering.has(projectId);
            button.addEventListener("click", () => answerItem(projectId, item.id, accept));
        }

        const replyBox = entry.querySelector(".inbox-reply-box");
        if (item.needs_text) {
            replyBox.hidden = false;
            const draftKey = projectId + ":" + item.id;
            const inputId = "inbox-reply-" + item.id;
            const lbl = document.createElement("label");
            lbl.setAttribute("for", inputId);
            lbl.textContent = "Skriv ditt svar eller beslut till teamet";
            const ta = document.createElement("textarea");
            ta.id = inputId;
            ta.className = "inbox-reply-input";
            ta.maxLength = 4000;
            ta.placeholder = "T.ex. hur teamet ska lösa frågan, vilken väg som gäller eller vad som ska hoppas över…";
            ta.value = inboxDrafts.get(draftKey) || "";
            ta.addEventListener("input", () => inboxDrafts.set(draftKey, ta.value));
            const replyActions = document.createElement("div");
            replyActions.className = "actions";
            const sendBtn = document.createElement("button");
            sendBtn.type = "button";
            sendBtn.className = "btn-run";
            sendBtn.dataset.testid = "reply-" + item.id;
            sendBtn.textContent = "Skicka svar";
            sendBtn.disabled = answering.has(projectId);
            sendBtn.addEventListener("click", () => answerItemReply(projectId, item.id, ta.value));
            replyActions.append(sendBtn);
            replyBox.append(lbl, ta, replyActions);
        }

        const discussBtn = document.createElement("button");
        discussBtn.type = "button";
        discussBtn.className = "btn-soft inbox-discuss";
        discussBtn.dataset.testid = "discuss-" + item.id;
        discussBtn.textContent = "Diskutera i Rådgivaren";
        discussBtn.addEventListener("click", () => discussInAdvisor(projectId, item));
        entry.querySelector(".actions").append(discussBtn);

        list.append(entry);
    }
}

function disableInboxButtons(disabled) {
    for (const button of byId("inbox-items").querySelectorAll("button")) button.disabled = disabled;
}

async function answerItemReply(projectId, id, rawText) {
    const text = (rawText || "").trim();
    const notice = byId("inbox-status");
    if (!text) {
        notice.textContent = "Skriv ett svar innan du skickar.";
        return;
    }
    if (projectId !== picker.value || answering.has(projectId) || resolvedIds.get(projectId).has(id)) return;
    answering.add(projectId);
    disableInboxButtons(true);
    notice.textContent = "Skickar ditt svar…";
    try {
        const res = await postJSON("/api/answer/reply", {project: projectId, id, text},
            "Svaret kunde inte sparas. Försök igen.");
        inboxDrafts.delete(projectId + ":" + id);
        resolvedIds.get(projectId).add(id);
        if (projectId === picker.value) {
            if (inboxItems) renderInbox(inboxItems, projectId);
            notice.textContent = "Ditt svar har sparats och teamet kan fortsätta.";
            showToast(res.message || notice.textContent);
        }
        requestRefresh("mutation");
    } catch (error) {
        if (projectId === picker.value) notice.textContent = error.message;
    } finally {
        answering.delete(projectId);
        if (projectId === picker.value) disableInboxButtons(false);
    }
}

async function answerItem(projectId, id, accept) {
    if (projectId !== picker.value || answering.has(projectId) || resolvedIds.get(projectId).has(id)) return;
    answering.add(projectId);
    disableInboxButtons(true);
    const notice = byId("inbox-status");
    notice.textContent = "Sparar svaret…";
    try {
        const res = await postJSON("/api/answer", {project: projectId, id, accept},
            "Svaret kunde inte sparas. Försök igen.");
        resolvedIds.get(projectId).add(id);
        if (projectId === picker.value) {
            if (inboxItems) renderInbox(inboxItems, projectId);
            notice.textContent = accept ? "Frågan godkändes." : "Frågan avfärdades.";
            showToast(res.message || notice.textContent);
        }
        requestRefresh("mutation");
    } catch (error) {
        if (projectId === picker.value) notice.textContent = error.message;
    } finally {
        answering.delete(projectId);
        if (projectId === picker.value) disableInboxButtons(false);
    }
}

byId("brief-open").addEventListener("click", async () => {
    const projectId = picker.value;
    if (!projectId) return;
    byId("brief-status").textContent = "Läser projektpärmen…";
    byId("brief-save").disabled = true;
    byId("brief-dialog").showModal();
    try {
        const data = await fetchJSON("/api/brief?project=" + encodeURIComponent(projectId), undefined, "Projektpärmen kunde inte läsas.");
        byId("brief-vision").value = data.vision || "";
        byId("brief-reqs").value = data.requirements || "";
        byId("brief-critical").value = (data.critical || []).join("\n");
        byId("brief-baseline").textContent = data.baseline ? "Låst baslinje: " + data.baseline : "";
        byId("brief-save").disabled = Boolean(data.running);
        byId("brief-status").textContent = data.running ? "Stoppa teamet först om du vill spara ändringar i pärmen." : "";
    } catch (err) {
        byId("brief-status").textContent = err.message;
    }
});

byId("brief-close").addEventListener("click", () => byId("brief-dialog").close());
byId("brief-file-input").addEventListener("change", event => {
    const file = event.target.files?.[0];
    if (!file) return;
    const reader = new FileReader();
    reader.onload = () => {
        byId("brief-vision").value = String(reader.result || "");
        byId("brief-status").textContent = "Laddade " + file.name + " – klicka på 'Spara & lås för teamet' för att spara.";
    };
    reader.readAsText(file, "utf-8");
    event.target.value = "";
});

byId("brief-save").addEventListener("click", async () => {
    const projectId = picker.value;
    if (!projectId) return;
    const btn = byId("brief-save");
    btn.disabled = true;
    byId("brief-status").textContent = "Sparar och låser ny baslinje för teamet…";
    try {
        const critical = byId("brief-critical").value.split(/\r?\n/).map(s => s.trim()).filter(Boolean);
        const res = await postJSON("/api/brief", {
            project: projectId,
            vision: byId("brief-vision").value,
            requirements: byId("brief-reqs").value,
            critical,
        }, "Projektpärmen kunde inte sparas.");
        byId("brief-baseline").textContent = res.baseline ? "Låst baslinje: " + res.baseline : "";
        byId("brief-status").textContent = "✓ Sparad och låst för teamet!";
        showToast("Projektpärmen sparades och låstes.");
        loadGitHub(projectId, false);
    } catch (err) {
        byId("brief-status").textContent = err.message;
    } finally {
        btn.disabled = false;
    }
});

byId("vscode-open").addEventListener("click", async () => {
    const projectId = picker.value;
    if (!projectId) return;
    const btn = byId("vscode-open");
    btn.disabled = true;
    try {
        const res = await postJSON("/api/editor/open", {project: projectId}, "Kunde inte öppna VS Code.");
        showToast(res.message || "Öppnar projektet i VS Code…");
    } catch (err) {
        showToast(err.message);
    } finally {
        btn.disabled = false;
    }
});

byId("preview-open").addEventListener("click", async () => {
    const projectId = picker.value;
    if (!projectId) return;
    const url = lastPreviewPath || ("/preview/" + encodeURIComponent(projectId) + "/");
    if (lastPreviewKind === "dynamic" && !lastPreviewRunning) {
        const btn = byId("preview-open");
        btn.disabled = true;
        byId("run-feedback").textContent = "Startar appen i isolerad sandlåda… (kan ta 10–25 s första gången)";
        try {
            const res = await postJSON("/api/preview/start", {project: projectId}, "Förhandsvisningen kunde inte startas.");
            const openUrl = res.url || url;
            lastPreviewPath = openUrl;
            lastPreviewRunning = true;
            btn.textContent = "Öppna appen";
            const link = byId("preview-link");
            if (link) { link.href = openUrl; link.hidden = false; }
            const stopBtn = byId("preview-stop");
            if (stopBtn) stopBtn.hidden = false;
            byId("run-feedback").textContent = "Appen kör i sandlådan.";
            const win = window.open(openUrl, "_blank", "noopener");
            showToast(win ? "Appen startad och öppnad i ny flik." : "Appen är igång – klicka på 'Öppna förhandsvisning ↗' för att öppna.");
        } catch (err) {
            byId("run-feedback").textContent = err.message;
            showToast(err.message);
        } finally {
            btn.disabled = false;
        }
        return;
    }
    const link = byId("preview-link");
    if (link) {
        link.href = url;
        link.hidden = false;
    }
    const win = window.open(url, "_blank", "noopener");
    showToast(win ? "Förhandsvisning öppnad i ny flik." : "Förhandsvisning klar – klicka på länken för att öppna.");
});

byId("preview-stop").addEventListener("click", async () => {
    const projectId = picker.value;
    if (!projectId) return;
    const btn = byId("preview-stop");
    btn.disabled = true;
    try {
        const res = await postJSON("/api/preview/stop", {project: projectId}, "Kunde inte stoppa förhandsvisningen.");
        lastPreviewRunning = false;
        btn.hidden = true;
        byId("preview-link").hidden = true;
        byId("preview-open").textContent = "Provkör appen";
        byId("run-feedback").textContent = "";
        showToast(res.message || "Förhandsvisningen stoppades.");
    } catch (err) {
        showToast(err.message);
    } finally {
        btn.disabled = false;
    }
});

let remoteDetectedHost = "";
function renderRemoteDialog(data) {
    remoteDetectedHost = data.tailscale_host || "";
    const detBox = byId("remote-ts-detected");
    if (remoteDetectedHost) {
        byId("remote-ts-host-text").textContent = remoteDetectedHost;
        detBox.hidden = false;
    } else {
        detBox.hidden = true;
    }
    const hosts = data.allowed_hosts || [];
    byId("remote-host-input").value = hosts[0] || "";
    byId("remote-serve-cmd").textContent = "tailscale serve --bg " + (data.port || 8765);
    byId("remote-notify-input").value = data.notify || "";
    const activeHost = (data.active_hosts || [])[0] || "";
    const wrap = byId("remote-open-wrap");
    const link = byId("remote-open-url");
    if (activeHost) {
        const url = "https" + "://" + activeHost + "/";
        link.href = url;
        link.textContent = url;
        wrap.hidden = false;
    } else {
        wrap.hidden = true;
        link.removeAttribute("href");
    }
}

byId("remote-open").addEventListener("click", async () => {
    byId("remote-status").textContent = "Läser inställningar…";
    byId("remote-dialog").showModal();
    try {
        const data = await fetchJSON("/api/remote", {headers: tokenHeader()}, "Kunde inte läsa mobilinställningar.");
        renderRemoteDialog(data);
        byId("remote-status").textContent = "";
    } catch (err) {
        byId("remote-status").textContent = err.message;
    }
});
byId("remote-close").addEventListener("click", () => byId("remote-dialog").close());
byId("remote-use-detected").addEventListener("click", () => {
    if (remoteDetectedHost) byId("remote-host-input").value = remoteDetectedHost;
});
byId("remote-save").addEventListener("click", async () => {
    const hostVal = byId("remote-host-input").value.trim();
    const notifyVal = byId("remote-notify-input").value.trim();
    const btn = byId("remote-save");
    btn.disabled = true;
    byId("remote-status").textContent = "Sparar…";
    try {
        const data = await postJSON("/api/remote/config", {
            allowed_hosts: hostVal ? [hostVal] : [],
            notify: notifyVal,
        }, "Kunde inte spara mobilinställningar.");
        renderRemoteDialog(data);
        byId("remote-status").textContent = "✓ Sparat och aktivt direkt.";
        showToast("Mobilinställningar sparade.");
    } catch (err) {
        byId("remote-status").textContent = err.message;
    } finally {
        btn.disabled = false;
    }
});
byId("remote-notify-test").addEventListener("click", async () => {
    const notifyVal = byId("remote-notify-input").value.trim();
    const btn = byId("remote-notify-test");
    btn.disabled = true;
    byId("remote-status").textContent = "Skickar testnotis…";
    try {
        const data = await postJSON("/api/notify/test", notifyVal ? {notify: notifyVal} : {}, "Kunde inte skicka testnotis.");
        byId("remote-status").textContent = "✓ " + (data.message || "Pushnotis skickad.");
    } catch (err) {
        byId("remote-status").textContent = err.message;
    } finally {
        btn.disabled = false;
    }
});

byId("run-start").addEventListener("click", async () => {
    const projectId = picker.value;
    if (!projectId) return;
    byId("run-start").disabled = true;
    byId("run-feedback").textContent = "Startar teamet…";
    try {
        const res = await postJSON("/api/run/start", {project: projectId, hours: 2}, "Kunde inte starta teamet.");
        byId("run-feedback").textContent = res.message;
        showToast(res.message);
        requestRefresh("mutation");
    } catch (err) {
        byId("run-feedback").textContent = err.message;
    } finally {
        byId("run-start").disabled = false;
    }
});

byId("run-stop").addEventListener("click", async () => {
    const projectId = picker.value;
    if (!projectId) return;
    byId("run-stop").disabled = true;
    byId("run-feedback").textContent = "Skickar stoppsignal…";
    try {
        const res = await postJSON("/api/run/stop", {project: projectId, now: false}, "Kunde inte stoppa teamet.");
        byId("run-feedback").textContent = res.message;
        showToast(res.message);
        requestRefresh("mutation");
    } catch (err) {
        byId("run-feedback").textContent = err.message;
    } finally {
        byId("run-stop").disabled = false;
    }
});

byId("copy-preview").addEventListener("click", async () => {
    const text = byId("preview").textContent;
    if (!text) return;
    try {
        await navigator.clipboard.writeText(text);
        showToast("Kommandot kopierat.");
    } catch {
        showToast("Kunde inte kopiera automatiskt.");
    }
});

const roleLabels = {
    plan: "Planering", plan_review: "Plangranskning", build: "Bygg", test: "Test",
    review: "Granskning", product: "Produkt", arbitrate: "Skiljedom",
    ideate: "Idéarbete", audit: "Revision", chat: "Rådgivning"
};
const sourceLabels = {global: "Standard", negotiated: "Förhandlad", "manual (project)": "Manuell"};
const roleName = role => roleLabels[role] || role;

function renderTeam(data) {
    roleMode.value = data.mode;
    roleMode.dataset.saved = roleMode.value;
    const parToggle = byId("parallel-review-toggle");
    if (parToggle) parToggle.checked = Number(data.reviewers || 1) >= 2;
    const rows = byId("role-rows");
    rows.replaceChildren();
    for (const [role, order] of Object.entries(data.roles)) {
        const row = byId("role-row").content.firstElementChild.cloneNode(true);
        const [name, agents, source] = row.cells;
        name.dataset.testid = "role-" + role;
        name.textContent = roleName(role);
        agents.firstElementChild.textContent = order?.join(", ") || "Ingen agent";
        const select = agents.querySelector("select");
        select.dataset.role = role;
        select.dataset.initial = order?.[0] || "";
        select.setAttribute("aria-label", "Förstahandsval för " + roleName(role));
        for (const agent of new Set([...(order || []), "claude", "codex", "gemini"])) {
            select.add(new Option(agent, agent));
        }
        select.value = select.dataset.initial;
        source.textContent = sourceLabels[data.sources?.[role]] || "–";
        rows.append(row);
    }
    saveRoles.disabled = true;
    teamControls.hidden = false;
    byId("negotiation").hidden = false;
    const rationales = byId("rationales");
    rationales.replaceChildren();
    const record = data.negotiation;
    for (const [role, motivation] of Object.entries(record?.motivations || {})) {
        if (motivation) appendRationale([roleName(role), record.primary?.[role]].filter(Boolean).join(" · "), motivation);
    }
    for (const {agent, round, text} of record?.summaries || []) {
        if (text) appendRationale(agent + " · Omgång " + numberFormat.format(round), text);
    }
    byId("negotiation-empty").hidden = rationales.childElementCount > 0;
}

function appendRationale(label, text) {
    const item = byId("rationale").content.firstElementChild.cloneNode(true);
    const heading = document.createElement("strong");
    heading.className = "round";
    heading.textContent = label;
    const detail = document.createElement("p");
    detail.textContent = text;
    item.append(heading, detail);
    byId("rationales").append(item);
}

async function loadTeam(projectId) {
    teamLoad?.abort();
    teamControls.hidden = true;
    teamControls.disabled = true;
    byId("negotiation").hidden = true;
    teamStatus.textContent = projectId ? "Hämtar teamet…" : "Välj ett projekt för att se teamet.";
    if (!projectId || roleMutations.has(projectId)) return;
    const controller = new AbortController();
    teamLoad = controller;
    try {
        const data = await fetchJSON("/api/roles?project=" + encodeURIComponent(projectId),
            {signal: controller.signal}, "Teamet kunde inte läsas. Försök igen.");
        if (controller.signal.aborted) return;
        renderTeam(data);
        teamControls.disabled = false;
        teamStatus.textContent = "";
    } catch (error) {
        if (!controller.signal.aborted) teamStatus.textContent = error.message;
    } finally {
        if (teamLoad === controller) teamLoad = null;
    }
}

function changedRoles() {
    return [...byId("role-rows").querySelectorAll("select")].filter(select => select.value !== select.dataset.initial);
}

async function updateTeam(action, fields, progress, success, fallback) {
    const projectId = picker.value;
    if (!projectId || teamControls.disabled || roleMutations.has(projectId)) return;
    roleMutations.add(projectId);
    teamControls.disabled = true;
    teamStatus.textContent = progress;
    try {
        const data = await postJSON("/api/roles/" + action, {project: projectId, ...fields}, fallback);
        if (projectId !== picker.value) return;
        renderTeam(data);
        teamStatus.textContent = data.ok ? success : data.status === "skipped"
            ? "Minst två godkända agenter måste vara tillgängliga för att förhandla." : fallback;
    } catch (error) {
        if (projectId !== picker.value) return;
        if (action === "mode") roleMode.value = roleMode.dataset.saved;
        teamStatus.textContent = error.message;
    } finally {
        roleMutations.delete(projectId);
        if (projectId === picker.value) {
            if (teamControls.hidden) {
                const error = teamStatus.textContent;
                await loadTeam(projectId);
                if (projectId === picker.value && !teamControls.hidden && !teamStatus.textContent) {
                    teamStatus.textContent = error;
                }
            } else {
                teamControls.disabled = false;
            }
        }
    }
}

roleMode.addEventListener("change", () => updateTeam("mode", {mode: roleMode.value},
    "Sparar rolläget…", "Rolläget har sparats.", "Rolläget kunde inte sparas. Försök igen."));
const parReviewToggle = byId("parallel-review-toggle");
if (parReviewToggle) {
    parReviewToggle.addEventListener("change", async () => {
        const projectId = picker.value;
        if (!projectId) return;
        const wanted = parReviewToggle.checked ? 2 : 1;
        parReviewToggle.disabled = true;
        teamStatus.textContent = "Sparar granskningsinställning…";
        try {
            const res = await postJSON("/api/review/config", {project: projectId, reviewers: wanted},
                "Granskningsinställningen kunde inte sparas.");
            teamStatus.textContent = wanted === 2
                ? "Parallell 2-modellsgranskning aktiverad (ny baslinje " + (res.baseline || "") + ")."
                : "Standard 1-modellsgranskning aktiverad.";
            showToast(teamStatus.textContent);
        } catch (err) {
            parReviewToggle.checked = wanted !== 2;
            teamStatus.textContent = err.message;
        } finally {
            parReviewToggle.disabled = false;
        }
    });
}
byId("role-rows").addEventListener("change", () => { saveRoles.disabled = !changedRoles().length; });
saveRoles.addEventListener("click", () => {
    const pairs = changedRoles().map(select => {
        const remaining = [...select.options].map(option => option.value).filter(agent => agent !== select.value);
        return select.dataset.role + "=" + [select.value, ...remaining].join(",");
    });
    if (pairs.length) updateTeam("set", {pairs}, "Sparar rollerna…", "Rollerna har sparats.",
        "Rollerna kunde inte sparas. Försök igen.");
});
byId("negotiate-roles").addEventListener("click", () => updateTeam("negotiate", {},
    "Agenterna förhandlar…", "Rollförhandlingen är klar.", "Rollförhandlingen kunde inte slutföras. Försök igen."));

// Graphical folder browser (strictly home-confined, plus WSL Windows drives in import mode)
let fsMode = "spark"; // "spark" | "open" | "import"
let fsCurrentDir = "";
async function openFolderBrowser(mode, startDir = "") {
    fsMode = mode;
    byId("fs-title").textContent =
        mode === "import" ? "Välj projektmapp på datorn" :
        mode === "open" ? "Öppna befintligt projekt" : "Välj plats för nytt projekt";
    byId("fs-select").textContent =
        mode === "import" ? "Välj denna mapp för import" :
        mode === "open" ? "Öppna denna mapp" : "Använd denna mapp";
    byId("fs-dialog").showModal();
    await loadFsDir(startDir);
}

function prettyPath(p) {
    const m = /^\/mnt\/([a-z])(?:\/(.*))?$/i.exec(p || "");
    if (!m) return p || "";
    const drive = m[1].toUpperCase() + ":";
    return m[2] ? drive + "\\" + m[2].replace(/\//g, "\\") : drive + "\\";
}

async function loadFsDir(dir) {
    byId("fs-status").textContent = "Läser mappar…";
    try {
        const params = new URLSearchParams();
        if (dir) params.set("dir", dir);
        if (fsMode === "import") params.set("scope", "import");
        const q = params.toString() ? "?" + params.toString() : "";
        const data = await fetchJSON("/api/fs/list" + q, {headers: tokenHeader()}, "Mapparna kunde inte läsas.");
        fsCurrentDir = data.current;
        byId("fs-current").textContent = prettyPath(data.current);
        const drvBar = byId("fs-drives");
        drvBar.replaceChildren();
        if (fsMode === "import" && data.drives?.length) {
            const mkJump = (label, path) => {
                const b = document.createElement("button");
                b.type = "button";
                b.className = "chip-btn";
                b.textContent = label;
                b.addEventListener("click", () => loadFsDir(path));
                return b;
            };
            drvBar.append(mkJump("Arbetsyta", data.workspace || data.home));
            for (const drv of data.drives) drvBar.append(mkJump("Windows " + drv.name, drv.path));
            drvBar.hidden = false;
        } else {
            drvBar.hidden = true;
        }
        byId("fs-up").disabled = !data.parent;
        byId("fs-up").dataset.parent = data.parent || "";
        const list = byId("fs-list");
        list.replaceChildren();
        if (!data.dirs.length) {
            const li = document.createElement("li");
            li.style.padding = "0.75rem";
            li.textContent = "Inga undermappar här.";
            list.append(li);
        }
        for (const d of data.dirs) {
            const li = document.createElement("li");
            const btn = document.createElement("button");
            btn.type = "button";
            btn.className = "fs-item-btn";
            const label = document.createElement("span");
            label.textContent = d.name;
            btn.append(label);
            if (d.is_project) {
                const badge = document.createElement("span");
                badge.className = "fs-badge";
                badge.textContent = d.project_name || "AI Studio";
                btn.append(badge);
            }
            btn.addEventListener("click", async () => {
                if (fsMode === "open" && d.is_project) {
                    try {
                        const opened = await postJSON("/api/projects/open", {path: d.path}, "Projektet kunde inte öppnas.");
                        byId("fs-dialog").close();
                        await loadProjects(opened.id);
                        showToast("Öppnade " + opened.name);
                    } catch (err) {
                        byId("fs-status").textContent = err.message;
                    }
                } else {
                    loadFsDir(d.path);
                }
            });
            li.append(btn);
            list.append(li);
        }
        byId("fs-status").textContent = "";
    } catch (err) {
        byId("fs-status").textContent = err.message;
    }
}

byId("fs-up").addEventListener("click", () => {
    const p = byId("fs-up").dataset.parent;
    if (p) loadFsDir(p);
});
byId("fs-cancel").addEventListener("click", () => byId("fs-dialog").close());
byId("fs-select").addEventListener("click", async () => {
    if (!fsCurrentDir) return;
    if (fsMode === "import") {
        byId("fs-dialog").close();
        byId("imp-local-path").value = prettyPath(fsCurrentDir);
        await inspectLocalImport(fsCurrentDir);
        return;
    }
    if (fsMode === "open") {
        try {
            const opened = await postJSON("/api/projects/open", {path: fsCurrentDir}, "Ingen .ai/project.json hittades i denna mapp.");
            byId("fs-dialog").close();
            await loadProjects(opened.id);
            showToast("Öppnade " + opened.name);
        } catch (err) {
            byId("fs-status").textContent = err.message;
        }
    } else {
        workspaceDir = fsCurrentDir;
        pathEditedManually = false;
        updateSparkPath();
        byId("fs-dialog").close();
        try {
            await postJSON("/api/workspace", {workspace: workspaceDir}, "Arbetsytan kunde inte sparas.");
        } catch {}
    }
});

// Symmetric Import dialog (From computer <-> From GitHub)
let impGhRepos = [];
function switchImportTab(which) {
    const isLocal = which === "local";
    byId("imp-tab-local").setAttribute("aria-selected", String(isLocal));
    byId("imp-tab-github").setAttribute("aria-selected", String(!isLocal));
    byId("imp-panel-local").hidden = !isLocal;
    byId("imp-panel-github").hidden = isLocal;
    if (!isLocal) loadImportGitHubRepos();
}

function openImportDialog(tab = "local") {
    byId("imp-local-status").textContent = "";
    byId("imp-gh-status").textContent = "";
    switchImportTab(tab);
    byId("import-dialog").showModal();
}

async function inspectLocalImport(rawPath) {
    const p = (rawPath || "").trim();
    if (!p) return;
    byId("imp-local-status").textContent = "Läser projektet…";
    try {
        const info = await fetchJSON(
            "/api/projects/inspect?path=" + encodeURIComponent(p),
            {headers: tokenHeader()}, "Mappen kunde inte läsas."
        );
        byId("imp-name").value = info.name || "";
        byId("imp-verify").value = (info.verify || []).join(" && ");
        byId("imp-prepare").value = (info.prepare || []).join(" && ");
        byId("imp-prep-net").checked = Boolean(info.prepare_network);
        const stackNames = {
            "node-ts": "TypeScript-projekt",
            "node": "Node.js-projekt",
            "python": "Python-projekt",
            "web": "Webbprojekt",
            "other": "Projekt",
        };
        const label = stackNames[info.stack] || "Projekt";
        const extra = info.github_slug ? " · kopplat till " + info.github_slug : "";
        byId("imp-detect-summary").textContent = "✓ Klart att importera · " + label + extra;
        byId("imp-detected").hidden = false;
        byId("imp-local-status").textContent = "";
    } catch (err) {
        byId("imp-detected").hidden = true;
        byId("imp-local-status").textContent = err.message;
    }
}

function renderImportGhList(filter = "") {
    const list = byId("imp-gh-list");
    list.replaceChildren();
    const q = filter.trim().toLowerCase();
    const rows = impGhRepos.filter(r => !q || r.slug.toLowerCase().includes(q) || (r.description || "").toLowerCase().includes(q));
    for (const r of rows.slice(0, 40)) {
        const li = document.createElement("li");
        const btn = document.createElement("button");
        btn.type = "button";
        btn.className = "fs-item-btn";
        const nm = document.createElement("span");
        nm.textContent = r.slug;
        const badge = document.createElement("span");
        badge.className = "fs-badge";
        badge.textContent = r.private ? "Privat" : "Publikt";
        btn.append(nm, badge);
        btn.addEventListener("click", () => {
            byId("imp-gh-url").value = r.url;
            byId("imp-gh-name").value = r.name;
        });
        li.append(btn);
        list.append(li);
    }
    list.hidden = rows.length === 0;
}

async function loadImportGitHubRepos() {
    byId("imp-gh-status").textContent = "Hämtar dina GitHub-repon…";
    try {
        const data = await fetchJSON("/api/github/repos", undefined, "Kunde inte hämta GitHub-repon.");
        impGhRepos = data.repos || [];
        byId("imp-gh-login-note").hidden = Boolean(data.logged_in);
        if (!data.logged_in) {
            byId("imp-gh-hint").textContent = data.hint || "Logga in på GitHub för att välja direkt ur din repolista.";
            byId("imp-gh-login-btn").hidden = !data.installed;
        }
        byId("imp-gh-filter").hidden = impGhRepos.length === 0;
        renderImportGhList(byId("imp-gh-filter").value || "");
        byId("imp-gh-status").textContent = impGhRepos.length ? "" : (data.logged_in ? "Inga repon hittades – klistra in en URL nedan." : "");
    } catch (err) {
        byId("imp-gh-status").textContent = err.message;
    }
}

byId("imp-tab-local").addEventListener("click", () => switchImportTab("local"));
byId("imp-tab-github").addEventListener("click", () => switchImportTab("github"));
byId("imp-close-1").addEventListener("click", () => byId("import-dialog").close());
byId("imp-close-2").addEventListener("click", () => byId("import-dialog").close());
byId("imp-browse").addEventListener("click", () => openFolderBrowser("import", ""));
byId("imp-local-path").addEventListener("change", () => inspectLocalImport(byId("imp-local-path").value));
byId("imp-gh-filter").addEventListener("input", () => renderImportGhList(byId("imp-gh-filter").value));
byId("imp-gh-login-btn").addEventListener("click", () => {
    byId("import-dialog").close();
    openGhConnectDialog();
});

byId("imp-local-submit").addEventListener("click", async () => {
    const srcPath = byId("imp-local-path").value.trim();
    if (!srcPath) {
        byId("imp-local-status").textContent = "Välj eller ange en projektmapp först.";
        return;
    }
    const btn = byId("imp-local-submit");
    btn.disabled = true;
    byId("imp-local-status").textContent = "Klonar och förbereder projektet i arbetsytan…";
    try {
        const verStr = byId("imp-verify").value.trim();
        const prepStr = byId("imp-prepare").value.trim();
        const payload = {
            source_kind: "local",
            source_path: srcPath,
            name: byId("imp-name").value.trim(),
            prepare_network: Boolean(byId("imp-prep-net").checked),
            ...(verStr ? {verify: [verStr]} : {}),
            ...(prepStr ? {prepare: [prepStr]} : {}),
        };
        const res = await postJSON("/api/projects/import", payload, "Projektet kunde inte importeras.");
        byId("import-dialog").close();
        await loadWorkspace();
        await loadProjects(res.id);
        showView("overview");
        showToast("Importerade " + res.name + " till " + res.path);
        if (res.needs_github_connect) {
            await loadGitHub(res.id, false);
            openGhConnectDialog();
        }
    } catch (err) {
        byId("imp-local-status").textContent = err.message;
    } finally {
        btn.disabled = false;
    }
});

byId("imp-gh-submit").addEventListener("click", async () => {
    let url = byId("imp-gh-url").value.trim();
    if (!url) {
        byId("imp-gh-status").textContent = "Välj ett repo eller ange en GitHub-adress.";
        return;
    }
    if (!url.includes("://") && !url.startsWith("git@")) url = "https" + "://" + url;
    const btn = byId("imp-gh-submit");
    btn.disabled = true;
    byId("imp-gh-status").textContent = "Klonar från GitHub och förbereder AI Studio…";
    try {
        const res = await postJSON("/api/projects/import", {
            source_kind: "github",
            remote_url: url,
            name: byId("imp-gh-name").value.trim(),
            prepare_network: true,
        }, "Kunde inte klona från GitHub.");
        byId("import-dialog").close();
        await loadWorkspace();
        await loadProjects(res.id);
        showView("overview");
        showToast("Klonade " + res.name + " från GitHub och kopplade projektet!");
    } catch (err) {
        byId("imp-gh-status").textContent = err.message;
    } finally {
        btn.disabled = false;
    }
});

byId("sidebar-open").addEventListener("click", () => openImportDialog("local"));
byId("spark-browse").addEventListener("click", () => openFolderBrowser("spark", workspaceDir));

function updateSparkPath() {
    if (pathEditedManually || !workspaceDir) return;
    const nm = byId("spark-name").value.trim();
    byId("spark-path").value = nm ? workspaceDir.replace(/\/+$/, "") + "/" + slugify(nm) : workspaceDir;
    byId("spark-ws-hint").textContent = "(" + workspaceDir + ")";
}
byId("spark-name").addEventListener("input", updateSparkPath);
byId("spark-path").addEventListener("input", () => { pathEditedManually = true; });

async function requestRefresh(reason) {
    clearTimeout(refreshTimer);
    if (activeRefresh) {
        refreshPending = true;
        return;
    }
    const projectId = picker.value;
    if (!projectId) return;
    const startedAt = generation;
    const controller = new AbortController();
    const isCurrent = () => startedAt === generation && projectId === picker.value;
    activeRefresh = controller;
    if (reason !== "timer") refreshStatus.textContent = "Hämtar projektstatus…";
    try {
        const query = "?project=" + encodeURIComponent(projectId);
        const options = {signal: controller.signal};
        const [overview, inbox, live, inboxDetails] = await Promise.allSettled([
            fetchJSON("/api/overview" + query, options, "Översikten kunde inte läsas. Försök igen."),
            fetchJSON("/api/inbox" + query, options, "Inkorgen kunde inte läsas. Försök igen."),
            fetchJSON("/api/live" + query, options, "Aktivitetsdata kunde inte läsas."),
            fetchJSON("/api/inbox/details" + query, options, "")
        ]);
        if (!isCurrent()) return;
        refreshStatus.textContent = "";
        if (overview.status === "fulfilled") renderOverview(overview.value);
        if (inbox.status === "fulfilled") {
            const detailMap = new Map(
                (inboxDetails.status === "fulfilled" ? (inboxDetails.value.items || []) : []).map(d => [d.id, d])
            );
            const merged = {
                ...inbox.value,
                items: (inbox.value.items || []).map(it => detailMap.has(it.id) ? {...it, ...detailMap.get(it.id)} : it),
            };
            renderInbox(merged, projectId);
        }
        if (live.status === "fulfilled") renderLive(live.value);
        const failures = [overview, inbox].filter(result => result.status === "rejected");
        if (failures.length) refreshStatus.textContent = failures.map(result => result.reason.message).join(" ");
    } catch {
        if (isCurrent()) refreshStatus.textContent = "Projektstatus kunde inte visas. Försök igen.";
    } finally {
        activeRefresh = null;
        if (refreshPending) {
            refreshPending = false;
            requestRefresh("pending");
        } else if (picker.value) {
            refreshTimer = setTimeout(() => { if (!document.hidden) requestRefresh("timer"); }, 3500);
        }
    }
}

async function loadTelemetry() {
    try {
        const data = await fetchJSON("/api/telemetry", undefined, "Statistiken kunde inte läsas.");
        const models = (data.models || []).filter(m => m.total_calls > 0 || m.tasks_built > 0);
        const tbl = byId("telemetry-table");
        const empty = byId("telemetry-empty");
        const rows = byId("telemetry-rows");
        rows.replaceChildren();
        tbl.hidden = models.length === 0;
        empty.hidden = models.length > 0;
        const fmtS = s => s > 0 ? s + " s" : "–";
        for (const m of models) {
            const tr = rows.insertRow();
            tr.insertCell().textContent = m.agent;
            tr.insertCell().textContent = numberFormat.format(m.tasks_built);
            tr.insertCell().textContent = m.first_pass_pct >= 0 ? numberFormat.format(m.first_pass_pct) + " %" : "–";
            tr.insertCell().textContent = numberFormat.format(m.ok_calls) + " / " + numberFormat.format(m.total_calls);
            tr.insertCell().textContent = fmtS(m.avg_build_seconds) + " / " + fmtS(m.avg_review_seconds) + " / " + fmtS(m.avg_test_seconds);
        }
    } catch {}
}

function renderTaskDrawer(t) {
    drawerTaskId = t.id;
    byId("drawer-title").textContent = t.id + " · " + t.title;
    byId("drawer-sub").textContent = "Mål " + t.goal + " · Steg: " + (t.stage || "–");
    const pills = byId("drawer-pills");
    pills.replaceChildren();
    const addPill = (txt, st = "") => {
        const s = document.createElement("span");
        s.className = "status-chip";
        if (st) s.dataset.status = st;
        s.textContent = txt;
        pills.append(s);
    };
    addPill(t.status, t.status);
    if (t.tier) addPill("Risk: " + t.tier);
    addPill("Försök: " + numberFormat.format(t.attempts));
    addPill("Granskningar: " + numberFormat.format(t.rounds));
    if (t.builders?.length) addPill("Byggare: " + t.builders.join(", "));
    const reasonEl = byId("drawer-reason");
    reasonEl.hidden = !t.reason;
    reasonEl.textContent = t.reason ? "Orsak: " + t.reason : "";
    byId("drawer-objective").textContent = t.objective || "(inget kontrakt hittades för denna uppgift)";
    const acc = byId("drawer-acceptance");
    acc.replaceChildren();
    for (const a of (t.acceptance?.length ? t.acceptance : ["Inga listade kriterier."])) {
        const li = document.createElement("li");
        li.textContent = a;
        acc.append(li);
    }
    byId("drawer-files").textContent = t.files?.length ? t.files.join(", ") : "(inga specifika filer angivna)";
    const notes = byId("drawer-notes");
    notes.replaceChildren();
    for (const n of (t.notes?.length ? t.notes : [{at: "", text: "Ingen vägledning lämnad ännu."}])) {
        const li = document.createElement("li");
        li.textContent = (n.at ? "[" + n.at + "] " : "") + n.text;
        notes.append(li);
    }
    const diffBox = byId("drawer-diff");
    const diffStat = byId("drawer-diff-stat");
    diffBox.replaceChildren();
    const dlines = t.diff_lines || [];
    if (dlines.length) {
        diffStat.textContent = (t.diff_stat || (numberFormat.format(dlines.length) + " rader"))
            + (t.diff_truncated ? " (visar första 350 raderna)" : "");
        for (const dl of dlines) {
            const div = document.createElement("div");
            div.className = "diff-line diff-" + (dl.kind || "ctx");
            div.textContent = dl.text;
            diffBox.append(div);
        }
        diffBox.hidden = false;
    } else {
        diffStat.textContent = "Inga kodändringar committade för denna uppgift ännu.";
        diffBox.hidden = true;
    }
    const evs = byId("drawer-events");
    evs.replaceChildren();
    for (const e of (t.events || [])) {
        const li = document.createElement("li");
        const tm = document.createElement("span");
        tm.className = "event-time";
        tm.textContent = e.at;
        const lb = document.createElement("span");
        lb.textContent = e.label;
        li.append(tm, lb);
        evs.append(li);
    }
    byId("task-note-unblock").checked = t.status === "blocked";
    byId("task-note-status").textContent = "";
}

async function openTaskDrawer(projectId, tid) {
    if (!projectId || !tid) return;
    const dlg = byId("task-drawer");
    if (typeof dlg.showModal !== "function") return;
    byId("drawer-title").textContent = tid + " · Hämtar…";
    dlg.showModal();
    try {
        const data = await fetchJSON(
            "/api/task?project=" + encodeURIComponent(projectId) + "&id=" + encodeURIComponent(tid),
            undefined, "Uppgiftsdetaljer kunde inte hämtas."
        );
        renderTaskDrawer(data);
    } catch (err) {
        byId("drawer-sub").textContent = err.message;
    }
}

byId("drawer-close").addEventListener("click", () => byId("task-drawer").close());
byId("task-note-form").addEventListener("submit", async event => {
    event.preventDefault();
    const projectId = picker.value;
    const note = byId("task-note-input").value.trim();
    if (!projectId || !drawerTaskId || !note) return;
    const unblock = byId("task-note-unblock").checked;
    byId("task-note-status").textContent = "Sparar vägledning…";
    try {
        const updated = await postJSON("/api/task/note", {project: projectId, task: drawerTaskId, note, unblock},
            "Vägledningen kunde inte sparas.");
        byId("task-note-input").value = "";
        renderTaskDrawer(updated);
        byId("task-note-status").textContent = "Vägledning sparad — läses in vid nästa byggförsök.";
        showToast("Vägledning sparad för " + drawerTaskId);
        requestRefresh("mutation");
    } catch (err) {
        byId("task-note-status").textContent = err.message;
    }
});

function connectEvents(projectId) {
    if (eventSource) {
        eventSource.close();
        eventSource = null;
    }
    if (!projectId || typeof EventSource !== "function") return;
    try {
        const es = new EventSource("/api/events?project=" + encodeURIComponent(projectId));
        es.addEventListener("update", () => {
            if (picker.value === projectId && !document.hidden) requestRefresh("sse");
        });
        es.onerror = () => {
            // Silent fallback to background polling — never spam console errors.
        };
        eventSource = es;
    } catch {}
}

let lastApiProjects = [];
function changeProject() {
    const selected = picker.value;
    generation += 1;
    activeRefresh?.abort();
    liveAlerts = [];
    activeCallsSnapshot = [];
    lastPreviewPath = "";
    lastPreviewKind = "";
    lastPreviewRunning = false;
    if (byId("preview-stop")) byId("preview-stop").hidden = true;
    renderActiveCallsStrip();
    if (byId("live-feed-details")) byId("live-feed-details").hidden = true;
    if (selected && !resolvedIds.has(selected)) resolvedIds.set(selected, new Set());
    byId("overview-details").hidden = true;
    byId("brief-open").hidden = true;
    byId("vscode-open").hidden = true;
    byId("preview-open").hidden = true;
    byId("preview-link").hidden = true;
    byId("gh-strip").hidden = true;
    byId("run-start").hidden = true;
    byId("run-stop").hidden = true;
    byId("run-feedback").textContent = "";
    byId("inbox-items").replaceChildren();
    inboxItems = undefined;
    inboxSignature = undefined;
    updateDecisionsBanner([]);
    byId("inbox-status").textContent = answering.has(selected) ? "Sparar svaret…" : "";
    byId("inbox-empty").hidden = false;
    byId("inbox-empty").textContent = selected ? "Hämtar inkorgen…" : "Välj ett projekt för att se inkorgen.";
    byId("refresh").disabled = !selected;
    refreshStatus.textContent = "";
    goalControls.disabled = !selected || savingGoal;
    byId("goal-project").textContent = selected
        ? "Projekt · " + picker.selectedOptions[0].textContent : "Välj ett projekt för att lägga till ett mål.";
    goalStatus.textContent = "";
    project.value = selected;
    renderSidebarCards(lastApiProjects);
    resetChat();
    loadTeam(selected);
    loadRoleModels(selected);
    loadGitHub(selected, false);
    connectEvents(selected);
    requestRefresh("project");
}

let lastGhInfo = null;
let ghConfirmMode = "push";
function renderGitHub(data) {
    lastGhInfo = data;
    const strip = byId("gh-strip");
    if (!strip || !data) return;
    strip.hidden = false;
    const badge = byId("gh-badge");
    const detail = byId("gh-detail");
    const d9Pill = byId("gh-d9-pill");
    const action = byId("gh-action");
    const helpBtn = byId("gh-help-btn");
    const prBtn = byId("gh-pr-btn");
    const manageBtn = byId("gh-manage-btn");
    const link = byId("gh-open-link");
    badge.dataset.state = data.state || "unconnected";
    if (!data.connected) {
        badge.textContent = "GitHub · ej kopplad";
        detail.textContent = "Lokal dator (valfri molnbackup & PR)";
        d9Pill.hidden = true;
        action.textContent = "Koppla till GitHub";
        action.hidden = false;
        helpBtn.hidden = false;
        prBtn.hidden = true;
        manageBtn.hidden = true;
        link.hidden = true;
        return;
    }
    helpBtn.hidden = true;
    manageBtn.hidden = false;
    const labels = {
        synced: "✓ Synkad",
        ahead: "↑ " + numberFormat.format(data.ahead) + " ej säkerhetskopierade",
        behind: "↓ " + numberFormat.format(data.behind) + " nya på GitHub",
        diverged: "⚠ Divergerat (↑" + numberFormat.format(data.ahead) + " ↓" + numberFormat.format(data.behind) + ")",
        local_only: "Lokal gren (" + data.branch + ")",
    };
    badge.textContent = labels[data.state] || data.state;
    const syncNote = data.last_sync_at ? " · synkad " + data.last_sync_at.slice(11, 16) : "";
    detail.textContent = (data.slug || data.remote_url) + " · " + data.branch
        + (data.head_sha ? " (" + data.head_sha + ")" : "") + syncNote;
    if (data.last_backup_error) {
        d9Pill.textContent = "⚠ D9 stoppad";
        d9Pill.dataset.state = "diverged";
        d9Pill.hidden = false;
    } else if (data.manual_only) {
        d9Pill.textContent = "Manuell git";
        d9Pill.dataset.state = "unconnected";
        d9Pill.hidden = false;
    } else if (data.auto_backup) {
        d9Pill.textContent = "Auto-backup (D9)";
        d9Pill.dataset.state = "synced";
        d9Pill.hidden = false;
    } else {
        d9Pill.hidden = true;
    }
    if (data.web_url) {
        link.href = data.web_url;
        link.hidden = false;
    } else {
        link.hidden = true;
    }
    if (data.manual_only) {
        action.textContent = "Kontrollera synk";
        action.hidden = false;
        prBtn.hidden = true;
    } else {
        action.hidden = false;
        prBtn.hidden = data.remote_empty || data.branch === data.release_branch;
        if (data.remote_empty) action.textContent = "Ladda upp till GitHub";
        else if (data.state === "behind") action.textContent = "Hämta";
        else if (data.state === "synced" || data.state === "diverged") action.textContent = "Kontrollera synk";
        else action.textContent = "Säkerhetskopiera";
    }
}

async function loadGitHub(projectId, doFetch = false) {
    if (!projectId) return;
    try {
        const data = await fetchJSON(
            "/api/github?project=" + encodeURIComponent(projectId) + (doFetch ? "&fetch=1" : ""),
            undefined, "GitHub-status kunde inte läsas."
        );
        if (projectId === picker.value) renderGitHub(data);
    } catch {}
}

async function openGhPushDialog(mode) {
    ghConfirmMode = mode;
    const projectId = picker.value;
    const d = lastGhInfo || {};
    byId("gh-d9-offer").hidden = true;
    byId("gh-push-actions").hidden = false;
    byId("gh-push-title").textContent =
        mode === "initial" ? "Steg 2 av 2 · Granska första uppladdningen" :
        mode === "pr" ? "Skapa Pull Request på GitHub" : "Bekräfta push till GitHub";
    byId("gh-push-confirm").textContent =
        mode === "initial" ? "Ladda upp nu" :
        mode === "pr" ? "Pusha & skapa PR" : "Pusha nu";
    byId("gh-push-cancel").textContent = mode === "initial" ? "Senare" : "Avbryt";
    byId("gh-push-summary").textContent = "Granskar historik, hemligheter och filstorlekar…";
    byId("gh-push-meta").textContent = "";
    byId("gh-preflight-ok").hidden = true;
    byId("gh-preflight-block").hidden = true;
    byId("gh-wf-warn").hidden = true;
    byId("gh-allow-wf").checked = false;
    byId("gh-push-commits").replaceChildren();
    byId("gh-push-status").textContent = "";
    byId("gh-push-confirm").disabled = true;
    byId("gh-push-dialog").showModal();

    try {
        const pf = await fetchJSON(
            "/api/github/preflight?project=" + encodeURIComponent(projectId),
            undefined, "Kunde inte granska uppladdningen."
        );
        const brTxt = (pf.branches || [d.branch || "dev"]).join(" → ");
        byId("gh-push-summary").textContent =
            "Mål: " + (pf.slug || pf.remote_url || "origin")
            + (mode === "initial" ? " · grenar: " + brTxt + " (main blir standardgren)" : " · gren " + (d.branch || "dev") + (mode === "pr" ? " → " + (d.release_branch || "main") : ""));
        byId("gh-push-meta").textContent =
            numberFormat.format(pf.commit_count) + " commits · " + numberFormat.format(pf.file_count) + " filer"
            + (pf.large_warnings?.length ? " · OBS: " + pf.large_warnings.length + " stor fil (≥50 MB)" : "");
        const list = byId("gh-push-commits");
        for (const c of (pf.commits || []).slice(0, 8)) {
            const li = document.createElement("li");
            li.textContent = (c.sha ? c.sha + " · " : "") + c.subject;
            list.append(li);
        }
        if (pf.blocked) {
            const box = byId("gh-preflight-block");
            const details = [];
            for (const s of pf.secret_findings || []) details.push(s.file + " (" + s.sha + ", " + s.kind + ")");
            for (const b of pf.large_blockers || []) details.push(b.path + " (" + b.mb + " MB)");
            box.textContent = "Uppladdning blockerad: " + pf.block_reason + (details.length ? " — " + details.slice(0, 3).join(", ") : "");
            box.hidden = false;
            byId("gh-push-confirm").disabled = true;
        } else {
            const okBox = byId("gh-preflight-ok");
            okBox.textContent = "✓ Hela utgående historiken skannad: inga hemligheter eller filer över 100 MB hittades.";
            okBox.hidden = false;
            byId("gh-push-confirm").disabled = false;
        }
        byId("gh-wf-warn").hidden = !pf.touches_workflows;
    } catch (err) {
        byId("gh-push-summary").textContent = err.message;
    }
}

function openGhConnectDialog() {
    const info = lastGhInfo || {};
    renderGhAuthBox({
        status: info.gh_logged_in ? "complete" : "idle",
        installed: info.gh_installed,
        logged_in: info.gh_logged_in,
        message: info.gh_hint || "",
        code: "",
        url: "",
    });
    byId("gh-remote-url").value = "";
    byId("gh-create-name").value = slugify(picker.selectedOptions?.[0]?.textContent || "");
    byId("gh-connect-status").textContent = "";
    byId("gh-dialog").showModal();
    pollGhAuthStatus();
}

function openGhManageDialog() {
    const d = lastGhInfo || {};
    byId("gh-manage-repo").textContent = (d.slug || d.remote_url || "Ej kopplad") + " (" + (d.integration_branch || "dev") + " / " + (d.release_branch || "main") + ")";
    byId("gh-manage-sync").textContent = d.last_sync_at ? "Senaste synk: " + d.last_sync_at : "Inte synkad ännu i denna session.";
    const warn = byId("gh-manage-bk-warn");
    if (d.last_backup_error) {
        warn.textContent = "Senaste D9-backup stoppades: " + d.last_backup_error;
        warn.hidden = false;
    } else {
        warn.hidden = true;
    }
    byId("gh-opt-d9").checked = Boolean(d.auto_backup);
    byId("gh-opt-d9").disabled = Boolean(d.manual_only);
    byId("gh-opt-manual").checked = Boolean(d.manual_only);
    byId("gh-manage-status").textContent = "";
    const log = byId("gh-cmd-log");
    log.replaceChildren();
    const cmds = d.commands || [];
    for (const c of (cmds.length ? cmds : [{at: "", cmd: "Inga git/gh-kommandon körda ännu."}])) {
        const li = document.createElement("li");
        const tm = document.createElement("span");
        tm.className = "event-time";
        tm.textContent = c.at;
        const code = document.createElement("code");
        code.textContent = c.cmd;
        li.append(tm, code);
        log.append(li);
    }
    byId("gh-manage-dialog").showModal();
}

byId("gh-help-btn").addEventListener("click", () => byId("gh-help-dialog").showModal());
byId("gh-help-close").addEventListener("click", () => byId("gh-help-dialog").close());
byId("gh-help-connect").addEventListener("click", () => {
    byId("gh-help-dialog").close();
    openGhConnectDialog();
});
byId("gh-manage-btn").addEventListener("click", openGhManageDialog);
byId("gh-manage-close").addEventListener("click", () => byId("gh-manage-dialog").close());

byId("gh-opt-d9").addEventListener("change", async () => {
    const projectId = picker.value;
    if (!projectId) return;
    byId("gh-manage-status").textContent = "Sparar…";
    try {
        const res = await postJSON("/api/github/settings", {project: projectId, auto_backup: byId("gh-opt-d9").checked}, "Kunde inte spara inställning.");
        renderGitHub(res);
        byId("gh-manage-status").textContent = res.auto_backup ? "Automatisk backup (D9) aktiverad för detta repo." : "Automatisk backup (D9) avstängd.";
    } catch (err) {
        byId("gh-opt-d9").checked = Boolean(lastGhInfo?.auto_backup);
        byId("gh-manage-status").textContent = err.message;
    }
});

byId("gh-opt-manual").addEventListener("change", async () => {
    const projectId = picker.value;
    if (!projectId) return;
    byId("gh-manage-status").textContent = "Sparar…";
    try {
        const res = await postJSON("/api/github/settings", {project: projectId, manual_only: byId("gh-opt-manual").checked}, "Kunde inte spara inställning.");
        renderGitHub(res);
        byId("gh-opt-d9").checked = Boolean(res.auto_backup);
        byId("gh-opt-d9").disabled = Boolean(res.manual_only);
        byId("gh-manage-status").textContent = res.manual_only ? "Manuellt git-läge aktivt (läsläge på statusbrickan)." : "AI Studio kan nu synka och pusha när du väljer det.";
    } catch (err) {
        byId("gh-opt-manual").checked = Boolean(lastGhInfo?.manual_only);
        byId("gh-manage-status").textContent = err.message;
    }
});

byId("gh-disconnect-btn").addEventListener("click", async () => {
    const projectId = picker.value;
    if (!projectId) return;
    byId("gh-manage-status").textContent = "Kopplar bort…";
    try {
        const res = await postJSON("/api/github/disconnect", {project: projectId}, "Kunde inte koppla bort.");
        renderGitHub(res);
        byId("gh-manage-dialog").close();
        showToast("Kopplade bort projektet lokalt (GitHub-repot ligger kvar).");
    } catch (err) {
        byId("gh-manage-status").textContent = err.message;
    }
});

let ghAuthPollTimer = null;
let ghDeviceUrl = "";

function stopGhAuthPoll() {
    if (ghAuthPollTimer) {
        clearInterval(ghAuthPollTimer);
        ghAuthPollTimer = null;
    }
}

function renderGhAuthBox(st) {
    byId("gh-auth-hint").textContent = st.message || st.gh_hint || "";
    const isPending = st.status === "pending" && Boolean(st.code);
    const showLoginBtn = Boolean(st.installed && !st.logged_in && !isPending);
    byId("gh-auth-cta").hidden = !showLoginBtn;
    byId("gh-auth-pending").hidden = !isPending;
    if (isPending) {
        byId("gh-device-code").textContent = st.code;
        ghDeviceUrl = st.url || "";
        byId("gh-auth-poll-status").textContent = "Väntar på att du godkänner på GitHub…";
    }
}

async function pollGhAuthStatus() {
    try {
        const st = await fetchJSON("/api/github/auth/status", undefined, "Kunde inte läsa GitHub-inloggning.");
        renderGhAuthBox(st);
        if (st.logged_in) {
            stopGhAuthPoll();
            showToast(st.message || "Inloggad på GitHub!");
            if (picker.value) await loadGitHub(picker.value, false);
        } else if (st.status !== "pending") {
            stopGhAuthPoll();
        }
    } catch {}
}

byId("gh-auth-start").addEventListener("click", async () => {
    const btn = byId("gh-auth-start");
    btn.disabled = true;
    byId("gh-auth-hint").textContent = "Hämtar engångskod från GitHub…";
    try {
        const st = await postJSON("/api/github/auth/start", {}, "Kunde inte starta GitHub-inloggningen.");
        renderGhAuthBox(st);
        if (st.status === "pending") {
            stopGhAuthPoll();
            ghAuthPollTimer = setInterval(pollGhAuthStatus, 2000);
        } else if (st.logged_in) {
            showToast(st.message || "Inloggad på GitHub!");
            if (picker.value) await loadGitHub(picker.value, false);
        }
    } catch (err) {
        byId("gh-auth-hint").textContent = err.message;
    } finally {
        btn.disabled = false;
    }
});

byId("gh-device-open").addEventListener("click", async () => {
    const code = byId("gh-device-code").textContent.trim();
    if (code) {
        try { await navigator.clipboard.writeText(code); } catch {}
    }
    if (ghDeviceUrl) window.open(ghDeviceUrl, "_blank", "noopener");
    showToast(code ? "Koden " + code + " kopierad – klistra in den på GitHub." : "Öppnade GitHub.");
});

byId("gh-auth-cancel").addEventListener("click", async () => {
    stopGhAuthPoll();
    try {
        const st = await postJSON("/api/github/auth/cancel", {}, "Kunde inte avbryta.");
        renderGhAuthBox(st);
    } catch {}
});

byId("gh-action").addEventListener("click", async () => {
    const projectId = picker.value;
    if (!projectId || !lastGhInfo) return;
    if (!lastGhInfo.connected) {
        openGhConnectDialog();
        return;
    }
    if (lastGhInfo.manual_only || lastGhInfo.state === "synced" || lastGhInfo.state === "diverged") {
        await loadGitHub(projectId, true);
        showToast(lastGhInfo?.fetch_error || "GitHub-status uppdaterad.");
        return;
    }
    if (lastGhInfo.remote_empty) {
        openGhPushDialog("initial");
        return;
    }
    if (lastGhInfo.state === "behind") {
        try {
            const res = await postJSON("/api/github/sync", {project: projectId}, "Kunde inte hämta från GitHub.");
            renderGitHub(res);
            showToast("Hämtade senaste ändringarna från GitHub.");
            requestRefresh("mutation");
        } catch (err) {
            showToast(err.message);
        }
        return;
    }
    openGhPushDialog("push");
});

byId("gh-pr-btn").addEventListener("click", () => openGhPushDialog("pr"));
byId("gh-connect-cancel").addEventListener("click", () => { stopGhAuthPoll(); byId("gh-dialog").close(); });
byId("gh-dialog").addEventListener("close", stopGhAuthPoll);
byId("gh-push-cancel").addEventListener("click", () => byId("gh-push-dialog").close());
byId("gh-d9-skip").addEventListener("click", () => byId("gh-push-dialog").close());
byId("gh-d9-accept").addEventListener("click", async () => {
    const projectId = picker.value;
    if (!projectId) return;
    try {
        const res = await postJSON("/api/github/settings", {project: projectId, auto_backup: true}, "Kunde inte aktivera D9.");
        renderGitHub(res);
        byId("gh-push-dialog").close();
        showToast("Automatisk backup (D9) aktiverad för " + (res.slug || "detta repo") + ".");
    } catch (err) {
        byId("gh-push-status").textContent = err.message;
    }
});

byId("gh-connect-form").addEventListener("submit", async event => {
    event.preventDefault();
    const projectId = picker.value;
    let remoteUrl = byId("gh-remote-url").value.trim();
    const createName = remoteUrl ? "" : byId("gh-create-name").value.trim();
    if (remoteUrl && !remoteUrl.includes("://") && !remoteUrl.startsWith("git@")) {
        remoteUrl = "https" + "://" + remoteUrl;
    }
    byId("gh-connect-status").textContent = "Kopplar till GitHub…";
    try {
        const res = await postJSON("/api/github/connect",
            {project: projectId, remote_url: remoteUrl, create_name: createName, private: true},
            "Kunde inte koppla till GitHub.");
        renderGitHub(res);
        byId("gh-dialog").close();
        showToast("Kopplad till " + (res.slug || res.remote_url) + " (inget uppladdat ännu).");
        if (res.remote_empty || res.state === "local_only" || res.state === "ahead") {
            openGhPushDialog(res.remote_empty ? "initial" : "push");
        }
    } catch (err) {
        byId("gh-connect-status").textContent = err.message;
    }
});

byId("gh-push-confirm").addEventListener("click", async () => {
    const projectId = picker.value;
    if (!projectId) return;
    const allowWf = Boolean(byId("gh-allow-wf").checked);
    const btn = byId("gh-push-confirm");
    btn.disabled = true;
    byId("gh-push-status").textContent =
        ghConfirmMode === "initial" ? "Laddar upp (main först, sedan dev)…" :
        ghConfirmMode === "pr" ? "Pushar och skapar PR…" : "Pushar till GitHub…";
    try {
        if (ghConfirmMode === "initial") {
            const res = await postJSON("/api/github/upload", {project: projectId, allow_workflows: allowWf}, "Uppladdningen misslyckades.");
            renderGitHub(res);
            byId("gh-push-status").textContent = "";
            byId("gh-push-actions").hidden = true;
            if (!res.auto_backup && !res.manual_only) {
                byId("gh-d9-offer").hidden = false;
            } else {
                byId("gh-push-dialog").close();
            }
            showToast("Projektet är uppladdat till GitHub!");
        } else if (ghConfirmMode === "pr") {
            const res = await postJSON("/api/github/pr", {project: projectId, allow_workflows: allowWf}, "Kunde inte skapa PR.");
            byId("gh-push-dialog").close();
            showToast(res.message);
            if (res.url) window.open(res.url, "_blank", "noopener");
            await loadGitHub(projectId, false);
        } else {
            const res = await postJSON("/api/github/push", {project: projectId, allow_workflows: allowWf}, "Kunde inte pusha.");
            renderGitHub(res);
            byId("gh-push-dialog").close();
            showToast("Säkerhetskopierad till GitHub.");
        }
    } catch (err) {
        byId("gh-push-status").textContent = err.message;
        btn.disabled = false;
    }
});

async function loadRoleModels(projectId) {
    try {
        const q = projectId ? "?project=" + encodeURIComponent(projectId) : "";
        const data = await fetchJSON("/api/roles/models" + q, undefined, "Modellprofiler kunde inte läsas.");
        const list = byId("rm-list");
        list.replaceChildren();
        for (const item of data.models || []) {
            const li = document.createElement("li");
            const txt = document.createElement("span");
            txt.textContent = roleName(item.role) + " · " + item.agent + " → " + (item.model || "standard")
                + (item.effort ? " (" + item.effort + ")" : "");
            const rm = document.createElement("button");
            rm.type = "button";
            rm.className = "pill-remove";
            rm.textContent = "×";
            rm.setAttribute("aria-label", "Ta bort profil för " + roleName(item.role) + " " + item.agent);
            rm.addEventListener("click", async () => {
                try {
                    await postJSON("/api/roles/models", {project: picker.value, role: item.role, agent: item.agent, clear: true}, "Kunde inte ta bort profil.");
                    await loadRoleModels(picker.value);
                    showToast("Modellprofil borttagen.");
                } catch (err) { showToast(err.message); }
            });
            li.append(txt, rm);
            list.append(li);
        }
    } catch {}
}

byId("rm-save").addEventListener("click", async () => {
    const role = byId("rm-role").value;
    const agent = byId("rm-agent").value;
    const model = byId("rm-model").value.trim();
    const effort = byId("rm-effort").value;
    byId("rm-status").textContent = "Sparar…";
    try {
        await postJSON("/api/roles/models", {project: picker.value, role, agent, model, effort, clear: !model && !effort},
            "Modellprofilen kunde inte sparas.");
        byId("rm-model").value = "";
        byId("rm-status").textContent = "Profil sparad.";
        await loadRoleModels(picker.value);
    } catch (err) {
        byId("rm-status").textContent = err.message;
    }
});

async function loadLocalConfig() {
    try {
        const data = await fetchJSON("/api/local", undefined, "Lokal modellkonfiguration kunde inte läsas.");
        byId("local-url").value = data.url || "";
        byId("local-model").value = data.model || "";
        byId("local-enabled").checked = Boolean(data.enabled);
        byId("local-status").textContent = data.detail || "";
    } catch {}
}

byId("local-save").addEventListener("click", async () => {
    let url = byId("local-url").value.trim() || ("http" + "://127.0.0.1:11434/v1");
    if (!url.includes("://")) url = "http" + "://" + url;
    const model = byId("local-model").value.trim();
    const enabled = byId("local-enabled").checked;
    byId("local-status").textContent = "Testar lokal endpoint…";
    try {
        const data = await postJSON("/api/local", {enabled, url, model}, "Kunde inte spara lokal modell.");
        byId("local-status").textContent = data.detail + (data.models?.length ? " (" + data.models.slice(0, 4).join(", ") + ")" : "");
        showToast(data.enabled ? "Lokal modell sparad." : "Lokal modell avstängd.");
    } catch (err) {
        byId("local-status").textContent = err.message;
    }
});

picker.addEventListener("change", changeProject);
byId("refresh").addEventListener("click", () => requestRefresh("manual"));

async function postJSON(path, payload, fallback = path === "/api/chat"
    ? "Rådgivaren kunde inte svara." : "Målet kunde inte sparas.") {
    let body = JSON.stringify(payload);
    if (path === "/api/chat") {
        const encoder = new TextEncoder();
        while (payload.history.length && encoder.encode(body).length > 65536) {
            payload.history = payload.history.slice(2);
            body = JSON.stringify(payload);
        }
    }
    return fetchJSON(path, {
        method: "POST",
        headers: {"Content-Type": "application/json", ...tokenHeader()},
        body
    }, fallback, path === "/api/roles/negotiate");
}

let chatTypingTimer = null;
let chatTypingStarted = 0;

function scrollChatBottom() {
    const sc = byId("chat-scroll");
    if (sc) sc.scrollTop = sc.scrollHeight;
}

function appendInlineMd(parent, text) {
    const rx = /(`[^`\n]+`|\*\*[^*\n]+\*\*|\*[^*\n]+\*)/g;
    let last = 0;
    let m;
    while ((m = rx.exec(text)) !== null) {
        if (m.index > last) parent.append(document.createTextNode(text.slice(last, m.index)));
        const tok = m[0];
        if (tok.startsWith("`")) {
            const c = document.createElement("code");
            c.textContent = tok.slice(1, -1);
            parent.append(c);
        } else if (tok.startsWith("**")) {
            const s = document.createElement("strong");
            s.textContent = tok.slice(2, -2);
            parent.append(s);
        } else {
            const e = document.createElement("em");
            e.textContent = tok.slice(1, -1);
            parent.append(e);
        }
        last = m.index + tok.length;
    }
    if (last < text.length) parent.append(document.createTextNode(text.slice(last)));
}

function renderMarkdownSafe(text) {
    const frag = document.createDocumentFragment();
    const lines = String(text || "").replace(/\r\n/g, "\n").split("\n");
    let i = 0;
    while (i < lines.length) {
        const ln = lines[i];
        if (!ln.trim()) { i++; continue; }
        // Fenced code block (3 or 4 backticks)
        const fence = ln.match(/^(`{3,4})(.*)$/);
        if (fence) {
            const delim = fence[1];
            const lang = fence[2].trim();
            const codeLines = [];
            i++;
            while (i < lines.length && !lines[i].startsWith(delim)) {
                codeLines.push(lines[i]);
                i++;
            }
            if (i < lines.length) i++;
            const codeText = codeLines.join("\n");
            const wrap = document.createElement("div");
            wrap.className = "md-code-wrap";
            const bar = document.createElement("div");
            bar.className = "md-code-bar";
            const lbl = document.createElement("span");
            lbl.textContent = lang || "kod";
            const cbtn = document.createElement("button");
            cbtn.type = "button";
            cbtn.className = "turn-copy-btn";
            cbtn.textContent = "Kopiera";
            cbtn.addEventListener("click", async () => {
                try {
                    await navigator.clipboard.writeText(codeText);
                    cbtn.textContent = "Kopierat!";
                    setTimeout(() => { cbtn.textContent = "Kopiera"; }, 1600);
                } catch { showToast("Kunde inte kopiera till urklipp."); }
            });
            bar.append(lbl, cbtn);
            const pre = document.createElement("pre");
            const code = document.createElement("code");
            code.textContent = codeText;
            pre.append(code);
            wrap.append(bar, pre);
            frag.append(wrap);
            continue;
        }
        // Markdown table
        if (ln.trim().startsWith("|") && i + 1 < lines.length && /^\s*\|?[\s:-]+\|[\s|:-]*$/.test(lines[i + 1])) {
            const splitRow = r => r.trim().replace(/^\|/, "").replace(/\|$/, "").split("|").map(s => s.trim());
            const headers = splitRow(ln);
            i += 2;
            const rows = [];
            while (i < lines.length && lines[i].includes("|") && lines[i].trim()) {
                rows.push(splitRow(lines[i]));
                i++;
            }
            const wrap = document.createElement("div");
            wrap.className = "md-table-wrap";
            const tbl = document.createElement("table");
            const thead = tbl.createTHead();
            const htr = thead.insertRow();
            for (const h of headers) {
                const th = document.createElement("th");
                appendInlineMd(th, h);
                htr.append(th);
            }
            const tbody = tbl.createTBody();
            for (const r of rows) {
                const tr = tbody.insertRow();
                for (let c = 0; c < headers.length; c++) {
                    const td = tr.insertCell();
                    appendInlineMd(td, r[c] || "");
                }
            }
            wrap.append(tbl);
            frag.append(wrap);
            continue;
        }
        // Headings (#, ##, ###)
        const hm = ln.match(/^#{1,4}\s+(.+)$/);
        if (hm) {
            const h4 = document.createElement("h4");
            appendInlineMd(h4, hm[1].trim());
            frag.append(h4);
            i++;
            continue;
        }
        // Unordered or ordered list
        if (/^\s*[-*•]\s+/.test(ln) || /^\s*\d+\.\s+/.test(ln)) {
            const ordered = /^\s*\d+\.\s+/.test(ln);
            const listEl = document.createElement(ordered ? "ol" : "ul");
            const itemRx = ordered ? /^\s*\d+\.\s+(.*)$/ : /^\s*[-*•]\s+(.*)$/;
            while (i < lines.length && itemRx.test(lines[i])) {
                const li = document.createElement("li");
                appendInlineMd(li, lines[i].match(itemRx)[1]);
                listEl.append(li);
                i++;
            }
            frag.append(listEl);
            continue;
        }
        // Paragraph
        const pLines = [];
        while (i < lines.length && lines[i].trim()
               && !/^(`{3,4}|#{1,4}\s|\s*[-*•]\s|\s*\d+\.\s|\|)/.test(lines[i])) {
            pLines.push(lines[i]);
            i++;
        }
        if (pLines.length) {
            const p = document.createElement("p");
            pLines.forEach((pl, idx) => {
                if (idx > 0) p.append(document.createElement("br"));
                appendInlineMd(p, pl);
            });
            frag.append(p);
        } else {
            const p = document.createElement("p");
            appendInlineMd(p, lines[i]);
            frag.append(p);
            i++;
        }
    }
    return frag;
}

function showTurn(label, text, reply = false) {
    if (byId("chat-welcome")) byId("chat-welcome").hidden = true;
    let item = document.createElement("li");
    if (reply) {
        transcript.querySelector('[data-testid="chat-reply"]')?.removeAttribute("data-testid");
        item = byId("reply-turn").content.firstElementChild.cloneNode(true);
        item.className = "turn-assistant";
    } else {
        item.className = "turn-user";
    }
    const head = document.createElement("div");
    head.className = "turn-head";
    const who = document.createElement("span");
    who.className = "turn-who";
    if (reply) {
        const badge = document.createElement("span");
        badge.className = "turn-badge";
        badge.textContent = label;
        who.append(badge);
    } else {
        who.textContent = label;
    }
    const tm = document.createElement("span");
    const nowD = new Date();
    tm.textContent = String(nowD.getHours()).padStart(2, "0") + ":" + String(nowD.getMinutes()).padStart(2, "0");
    who.append(" ", tm);
    head.append(who);
    if (reply) {
        const cbtn = document.createElement("button");
        cbtn.type = "button";
        cbtn.className = "turn-copy-btn";
        cbtn.textContent = "Kopiera svar";
        cbtn.addEventListener("click", async () => {
            try {
                await navigator.clipboard.writeText(text);
                cbtn.textContent = "Kopierat!";
                setTimeout(() => { cbtn.textContent = "Kopiera svar"; }, 1600);
            } catch { showToast("Kunde inte kopiera till urklipp."); }
        });
        head.append(cbtn);
    }
    const body = document.createElement("div");
    body.className = "turn-body";
    if (reply) {
        body.append(renderMarkdownSafe(text));
    } else {
        const p = document.createElement("p");
        p.style.whiteSpace = "pre-wrap";
        p.textContent = text;
        body.append(p);
    }
    item.append(head, body);
    transcript.append(item);
    scrollChatBottom();
    return item;
}

function setChatTyping(active, labelText = "Rådgivaren läser projektet…") {
    const box = byId("chat-typing");
    const lbl = byId("chat-typing-label");
    clearInterval(chatTypingTimer);
    chatTypingTimer = null;
    if (!box || !lbl) return;
    if (!active) {
        box.hidden = true;
        return;
    }
    chatTypingStarted = Date.now();
    lbl.textContent = labelText;
    box.hidden = false;
    scrollChatBottom();
    chatTypingTimer = setInterval(() => {
        const sec = Math.max(1, Math.floor((Date.now() - chatTypingStarted) / 1000));
        lbl.textContent = labelText + " (" + sec + " s)";
    }, 1000);
}

function clearProposal() {
    pendingGoal = null;
    card.hidden = true;
}

function resetChat() {
    chatContext += 1;
    history = [];
    transcript.replaceChildren();
    if (byId("chat-welcome")) byId("chat-welcome").hidden = false;
    setChatTyping(false);
    status.textContent = "";
    goalMode.disabled = !project.value;
    goalMode.checked = false;
    draftGoalNow.hidden = true;
    clearProposal();
}

project.addEventListener("change", resetChat);
byId("chat-clear").addEventListener("click", resetChat);

for (const chip of document.querySelectorAll(".chip-btn")) {
    chip.addEventListener("click", () => {
        message.value = chip.dataset.prompt || "";
        message.style.height = "auto";
        message.style.height = Math.min(message.scrollHeight, 176) + "px";
        message.focus();
    });
}

message.addEventListener("input", () => {
    message.style.height = "auto";
    message.style.height = Math.min(message.scrollHeight, 176) + "px";
});
message.addEventListener("keydown", event => {
    if (event.key === "Enter" && !event.shiftKey && !event.isComposing) {
        event.preventDefault();
        byId("chat").requestSubmit();
    }
});

async function sendChat(text, goalModeRequested) {
    const selected = project.value;
    const context = chatContext;
    const cleanText = text.trim();
    if (!cleanText) return;
    controls.disabled = true;
    clearProposal();
    const userBubble = showTurn("Du", cleanText);
    message.value = "";
    message.style.height = "auto";
    const waitLabel = goalModeRequested ? "Formulerar färdigt målförslag…" : "Rådgivaren läser projektet…";
    status.textContent = "";
    setChatTyping(true, waitLabel);
    try {
        const data = await postJSON("/api/chat", {
            ...(selected ? {project: selected} : {}),
            message: cleanText, history, agent: byId("chat-agent").value,
            goal_mode: goalModeRequested
        });
        if (context !== chatContext) return;
        setChatTyping(false);
        showTurn(data.agent || "Rådgivaren", data.reply || "Inget svar kom tillbaka. Försök igen.", true);
        history = [...history, {role: "user", text: cleanText}, {role: "assistant", text: data.reply}].slice(-20);
        draftGoalNow.hidden = !selected || history.length === 0;
        if (data.proposal && goalModeRequested) {
            pendingGoal = {project: selected, text: data.proposal.text, confirmed: true};
            byId("proposal-title").textContent = data.proposal.title;
            byId("proposal-text").textContent = data.proposal.text;
            byId("proposal-why").textContent = data.proposal.why;
            card.hidden = false;
            scrollChatBottom();
        }
        status.textContent = data.dirty_files > 0
            ? "Obs: projektet har " + numberFormat.format(data.dirty_files) + " ocommittad(e) lokal(a) ändring(ar) som rådgivaren inte ser (läser senaste commit)."
            : "";
    } catch {
        if (context === chatContext) {
            setChatTyping(false);
            userBubble?.remove();
            if (!transcript.children.length && byId("chat-welcome")) byId("chat-welcome").hidden = false;
            message.value = cleanText;
            status.textContent = "Rådgivaren kunde inte svara. Försök igen.";
        }
    } finally {
        if (context === chatContext) setChatTyping(false);
        controls.disabled = false;
    }
}

byId("chat").addEventListener("submit", async event => {
    event.preventDefault();
    if (controls.disabled || !message.value.trim()) return;
    await sendChat(message.value, Boolean(project.value && goalMode.checked));
});

draftGoalNow.addEventListener("click", async () => {
    if (controls.disabled || !project.value) return;
    await sendChat("Gör om det vi kom fram till ovan till ett konkret, testbart mål.", true);
});

let startAfterGoalConfirm = false;
confirmGoal.addEventListener("click", async () => {
    if (!pendingGoal || confirmGoal.disabled) return;
    const startNow = startAfterGoalConfirm;
    startAfterGoalConfirm = false;
    const context = chatContext;
    controls.disabled = true;
    confirmGoal.disabled = true;
    confirmGoalRun.disabled = true;
    status.textContent = startNow ? "Sparar målet och startar teamet…" : "Sparar målet…";
    try {
        const payload = startNow ? {...pendingGoal, start: true} : pendingGoal;
        const data = await postJSON("/api/goal", payload);
        requestRefresh("mutation");
        if (context !== chatContext) return;
        clearProposal();
        status.textContent = startNow
            ? "Målet har lagts till och teamet har startats: " + data.goal_id
            : "Målet har lagts till: " + data.goal_id;
        showToast(status.textContent);
    } catch (error) {
        if (context === chatContext) status.textContent = error.message || "Målet kunde inte sparas.";
    } finally {
        controls.disabled = false;
        confirmGoal.disabled = false;
        confirmGoalRun.disabled = false;
    }
});
confirmGoalRun.addEventListener("click", () => {
    startAfterGoalConfirm = true;
    confirmGoal.click();
});

goalForm.addEventListener("submit", async event => {
    event.preventDefault();
    const selected = picker.value;
    const text = byId("goal-text").value.trim();
    const start = byId("goal-start-now").checked;
    const reviewPlan = byId("goal-review-plan").checked;
    if (!selected || savingGoal) return;
    if (!text) {
        goalStatus.textContent = "Beskriv vad projektet ska uppnå.";
        return;
    }
    savingGoal = true;
    goalControls.disabled = true;
    goalStatus.textContent = start ? "Sparar målet och startar teamet…" : "Sparar målet…";
    try {
        const payload = {
            project: selected, text, confirmed: true,
            ...(start ? {start: true} : {}),
            ...(reviewPlan ? {review_plan: true} : {}),
        };
        await postJSON("/api/goal", payload);
        goalForm.reset();
        if (selected === picker.value) goalStatus.textContent = start ? "Målet har lagts till och teamet har startats." : "Målet har lagts till.";
        requestRefresh("mutation");
    } catch (error) {
        if (selected === picker.value) goalStatus.textContent = error.message;
    } finally {
        savingGoal = false;
        goalControls.disabled = !picker.value;
    }
});

const sparkForm = byId("spark-form");
const sparkControls = byId("spark-controls");
const sparkSubmit = byId("spark-submit");
const sparkStatus = byId("spark-status");
let createdProject = null;
sparkForm.addEventListener("submit", async event => {
    event.preventDefault();
    if (sparkSubmit.disabled) return;
    const name = byId("spark-name").value.trim();
    const prompt = byId("spark-prompt").value.trim() || name;
    const path = byId("spark-path").value.trim();
    const ui = byId("spark-web").checked;
    const start = byId("spark-start-now").checked;
    if (!createdProject && (!name || !path)) {
        sparkStatus.textContent = "Ange projektnamn och fullständig sökväg till projektmappen.";
        return;
    }
    sparkControls.disabled = true;
    sparkSubmit.disabled = true;
    try {
        if (!createdProject) {
            sparkStatus.textContent = "Skapar projektet…";
            const payload = {name, path, ui, prompt, stack: ui ? "web" : "python", ...(start ? {start: true} : {})};
            createdProject = await postJSON("/api/spark", payload,
                "Projektet kunde inte skapas. Kontrollera projektmappen och försök igen.");
        }
        await loadProjects(createdProject.id);
        sparkForm.reset();
        pathEditedManually = false;
        updateSparkPath();
        createdProject = null;
        sparkStatus.textContent = "Projektet har skapats och valts.";
        showToast(sparkStatus.textContent);
    } catch (error) {
        sparkStatus.textContent = createdProject
            ? "Projektet har skapats. Försök hämta projektlistan igen." : error.message;
    } finally {
        sparkControls.disabled = Boolean(createdProject);
        sparkSubmit.disabled = false;
        sparkSubmit.textContent = createdProject ? "Hämta projektlistan" : "Skapa projekt";
    }
});

async function loadWorkspace() {
    try {
        const ws = await fetchJSON("/api/workspace", {headers: tokenHeader()}, "Arbetsytan kunde inte läsas.");
        workspaceDir = ws.workspace || "";
        discoveredProjects = ws.discovered || [];
        updateSparkPath();
        renderSidebarCards(lastApiProjects);
    } catch {}
}

async function loadProjects(selected) {
    const data = await fetchJSON("/api/projects", undefined, "Projekten kunde inte läsas. Ladda om sidan.");
    if (selected && !data.projects.some(entry => entry.id === selected)) {
        throw new Error("Projektet finns inte i projektlistan.");
    }
    lastApiProjects = data.projects;
    picker.replaceChildren();
    project.replaceChildren(new Option("Allmän hjälp", ""));
    for (const entry of data.projects) {
        picker.add(new Option(entry.name, entry.id));
        project.add(new Option(entry.name, entry.id));
    }
    byId("empty").hidden = !data.empty;
    picker.disabled = data.empty;
    if (selected) picker.value = selected;
    renderSidebarCards(data.projects);
    if (picker.value) changeProject();
    else showNewTab(byId("spark-tab"));
}

Promise.all([loadProjects(), loadWorkspace()]).catch(error => {
    refreshStatus.textContent = error.message;
}).finally(() => {
    controls.disabled = false;
    sparkControls.disabled = false;
    sparkSubmit.disabled = false;
});
</script>
</body>
</html>"""


class _Handler(http.server.BaseHTTPRequestHandler):
    timeout = 10

    def log_message(self, format, *args):
        # Request targets can contain private values.
        pass

    def _send(self, status, content_type, body):
        self.send_response(status)
        self.send_header("Content-Type", content_type)
        self.send_header("Content-Length", str(len(body)))
        self.send_header("Cache-Control", "no-store")
        self.send_header("X-Content-Type-Options", "nosniff")
        self.send_header("X-Frame-Options", "DENY")
        self.send_header("Referrer-Policy", "no-referrer")
        self.end_headers()
        self.wfile.write(body)

    def _json(self, status, endpoint, payload):
        data = scrub(public(endpoint, payload), self.server.session_token)
        try:
            texts = _observation_texts()
        except _RedactionUnavailable:
            status, body = 503, _REDACTION_FAILURE
        else:
            if texts:
                data = _redact_observations(data, texts)
            if endpoint == "/api/inbox":
                # Redact complete strings before truncation can split a secret.
                for item in data["items"]:
                    item["text"] = item["text"][:280]
            elif endpoint == "/api/inbox/details":
                for item in data["items"]:
                    item["text"] = item["text"][:4000]
            body = json.dumps(data).encode("utf-8")
        self._send(status, "application/json; charset=utf-8", body)

    def _error(self, status, message):
        self._json(status, "error", {"ok": False, "error": message})

    def _local_host(self):
        hosts = self.headers.get_all("Host", [])
        return len(hosts) == 1 and hosts[0] in self.server.local_hosts

    def _authorized_post(self):
        tokens = self.headers.get_all("X-AIStudio-Token", [])
        origins = self.headers.get_all("Origin", [])
        return (
            len(tokens) == 1
            and secrets.compare_digest(tokens[0].encode("latin-1"), self.server.session_token.encode("ascii"))
            and self._local_host()
            and (not origins or (len(origins) == 1 and origins[0] in self.server.local_origins))
        )

    def _get_api(self, endpoint, query):
        if endpoint == "/api/fs/list":
            if not self._authorized_post():
                raise _HttpError(403, "forbidden")
            qs = parse_qs(query)
            raw_dir = qs.get("dir", [None])[0]
            scope = qs.get("scope", [""])[0]
            return 200, endpoint, _fs_list(raw_dir, allow_wsl_drives=(scope == "import"))
        if endpoint == "/api/projects/inspect":
            if not self._authorized_post():
                raise _HttpError(403, "forbidden")
            raw_path = parse_qs(query).get("path", [""])[0]
            resolved, _ = _import_source_confined(raw_path)
            try:
                return 200, endpoint, project.inspect_folder(resolved)
            except common.Fail as e:
                raise _HttpError(400, str(e)) from None
        if endpoint == "/api/github/repos":
            return 200, endpoint, github.list_user_repos()
        if endpoint == "/api/workspace":
            if not self._authorized_post():
                raise _HttpError(403, "forbidden")
            ws = _workspace_dir()
            known = set(_project_index(self.server).keys())
            return 200, endpoint, {
                "ok": True,
                "workspace": str(ws),
                "home": str(_user_home()),
                "discovered": _scan_workspace(ws, known),
            }
        if endpoint == "/api/remote":
            if not self._authorized_post():
                raise _HttpError(403, "forbidden")
            return 200, endpoint, _remote_payload(self.server)
        if endpoint == "/api/brief":
            project_id = parse_qs(query).get("project", [None])[0]
            root, _ = _resolve_project(self.server, project_id)
            try:
                return 200, endpoint, project.read_brief(root)
            except common.Fail as e:
                raise _HttpError(400, str(e)) from None
        if endpoint == "/api/github/auth/status":
            return 200, "/api/github/auth", self.server._gh_auth.status()
        if endpoint == "/api/github/preflight":
            qs = parse_qs(query)
            project_id = qs.get("project", [None])[0]
            branch = qs.get("branch", [None])[0]
            root, cfg = _resolve_project(self.server, project_id)
            try:
                return 200, endpoint, github.preflight_upload(root, cfg, branch=branch)
            except common.Fail as e:
                raise _HttpError(400, str(e)) from None
        if endpoint == "/api/github":
            qs = parse_qs(query)
            project_id = qs.get("project", [None])[0]
            fetch_flag = qs.get("fetch", ["0"])[0] == "1"
            root, cfg = _resolve_project(self.server, project_id)
            return 200, endpoint, github.remote_info(root, cfg, fetch=fetch_flag)
        if endpoint == "/api/roles/models":
            project_id = parse_qs(query).get("project", [None])[0]
            root = _resolve_project(self.server, project_id)[0] if project_id else None
            return 200, endpoint, _role_models_payload(root)
        if endpoint == "/api/local":
            probe_flag = parse_qs(query).get("probe", ["0"])[0] == "1"
            return 200, endpoint, _local_payload(probe=probe_flag)
        if endpoint == "/api/telemetry":
            return 200, endpoint, _telemetry_payload()
        if endpoint == "/api/task":
            qs = parse_qs(query)
            project_id = qs.get("project", [None])[0]
            tid = qs.get("id", [None])[0]
            root, cfg = _resolve_project(self.server, project_id)
            return 200, endpoint, _task_detail_payload(root, cfg, tid)
        if endpoint == "/api/live":
            project_id = parse_qs(query).get("project", [None])[0]
            root, cfg = _resolve_project(self.server, project_id)
            return 200, endpoint, _live_payload(root, cfg, self.server)
        if endpoint == "/api/roles":
            project_id = parse_qs(query).get("project", [None])[0]
            root, _ = _resolve_project(self.server, project_id)
            return 200, endpoint, _roles_payload(root)
        if endpoint == "/api/inbox":
            project_id = parse_qs(query).get("project", [None])[0]
            _, cfg = _resolve_project(self.server, project_id)
            return 200, endpoint, _inbox(cfg)
        if endpoint == "/api/inbox/details":
            project_id = parse_qs(query).get("project", [None])[0]
            _, cfg = _resolve_project(self.server, project_id)
            return 200, endpoint, _inbox_details(cfg)
        if endpoint not in ("/api/projects", "/api/overview"):
            raise _HttpError(404, "Sidan finns inte.")
        projects = _project_index(self.server)
        if endpoint == "/api/projects":
            payload = {
                "ok": True, "projects": [cfg for _, cfg in projects.values()], "empty": not projects,
            }
            if not projects:
                payload["message"] = _EMPTY
            return 200, endpoint, payload
        project_id = parse_qs(query).get("project", [None])[0]
        selected = projects.get(project_id) if project_id else next(iter(projects.values()), None)
        if selected is not None:
            return 200, endpoint, _overview(*selected)
        if project_id:
            raise _HttpError(404, "Projektet finns inte.")
        return 200, endpoint, {"ok": True, "empty": True, "message": _EMPTY}

    def _serve_sse(self, query):
        origins = self.headers.get_all("Origin", [])
        if origins and (len(origins) != 1 or origins[0] not in self.server.local_origins):
            self._error(403, "forbidden")
            return
        project_id = parse_qs(query).get("project", [None])[0]
        try:
            _, cfg = _resolve_project(self.server, project_id)
        except _HttpError as error:
            self._error(error.status, error.message)
            return
        self.send_response(200)
        self.send_header("Content-Type", "text/event-stream; charset=utf-8")
        self.send_header("Cache-Control", "no-store")
        self.send_header("X-Content-Type-Options", "nosniff")
        self.end_headers()
        last_sig = None
        stop_ev = getattr(self.server, "_stop_event", None)
        deadline = time.monotonic() + 25.0
        try:
            while time.monotonic() < deadline and (stop_ev is None or not stop_ev.is_set()):
                sig = _state_signature(cfg)
                if last_sig is None:
                    self.wfile.write(f"event: ready\ndata: {json.dumps({'sig': sig})}\n\n".encode("utf-8"))
                    self.wfile.flush()
                    last_sig = sig
                elif sig != last_sig:
                    self.wfile.write(f"event: update\ndata: {json.dumps({'sig': sig})}\n\n".encode("utf-8"))
                    self.wfile.flush()
                    last_sig = sig
                if stop_ev is not None:
                    stop_ev.wait(1.0)
                else:
                    time.sleep(1.0)
        except (BrokenPipeError, ConnectionResetError, OSError):
            pass

    def _referer_from_preview(self) -> bool:
        for ref in self.headers.get_all("Referer", []):
            if urlsplit(ref).path.startswith("/preview/"):
                return True
        return False

    def _client_origin(self) -> str:
        hosts = self.headers.get_all("Host", [])
        if len(hosts) != 1:
            return ""
        host = hosts[0]
        if host.startswith(("127.0.0.1:", "localhost:")) or host in ("127.0.0.1", "localhost"):
            return "http://" + host
        return "https://" + host

    def _preview_origin_ok(self) -> bool:
        if not self._local_host():
            return False
        origins = self.headers.get_all("Origin", [])
        return not origins or (len(origins) == 1 and origins[0] in self.server.local_origins)

    def _read_preview_body(self) -> bytes:
        lengths = self.headers.get_all("Content-Length", [])
        if not lengths:
            return b""
        if len(lengths) != 1 or not re.fullmatch(r"[0-9]+", lengths[0]) or "Transfer-Encoding" in self.headers:
            raise _HttpError(400, _INVALID_REQUEST)
        length = int(lengths[0].lstrip("0") or "0")
        if length > 2 * 1024 * 1024:
            raise _HttpError(413, "För stor begäran.")
        return self.rfile.read(length) if length else b""

    def _serve_preview(self, raw_url_path: str, query: str = "", method: str = "GET", req_body: bytes = b""):
        """Serve static or isolated dynamic Podman app preview on /preview/<project_id>/..."""
        rest = raw_url_path[len("/preview/"):]
        if not rest or "\0" in rest:
            self._error(400, _INVALID_REQUEST)
            return
        pid_raw, sep, tail_raw = rest.partition("/")
        pid = unquote(pid_raw)
        if not pid or "/" in pid or pid in (".", "..") or pid.startswith("."):
            self._error(403, "forbidden")
            return
        try:
            root, cfg = _resolve_project(self.server, pid)
        except _HttpError as err:
            self._error(err.status, err.message)
            return
        prefix = f"/preview/{pid_raw}"
        if not sep:
            self.send_response(302)
            self.send_header("Location", f"{prefix}/")
            self.send_header("Cache-Control", "no-store")
            self.send_header("Content-Length", "0")
            self.end_headers()
            return
        if method in ("GET", "HEAD") and tail_raw == preview.PROXY_SHIM_NAME:
            data = preview.PROXY_SHIM_JS
            self.send_response(200)
            self.send_header("Content-Type", "application/javascript; charset=utf-8")
            self.send_header("Content-Length", str(len(data)))
            self.send_header("Cache-Control", "no-store")
            self.send_header("X-Content-Type-Options", "nosniff")
            self.end_headers()
            if method != "HEAD":
                self.wfile.write(data)
            return

        # Dynamic preview (isolated Podman/Docker container proxied on same port)
        if _use_dynamic_preview(root, cfg):
            sess = self.server._dyn_previews.get_session(pid) if hasattr(self.server, "_dyn_previews") else None
            if sess is None:
                msg = ("<!doctype html><html lang='sv'><meta charset='utf-8'><title>Förhandsvisning</title>"
                       "<body style='font-family:system-ui,sans-serif;padding:2rem;max-width:36rem;'>"
                       "<h2>Appen kör inte just nu</h2>"
                       "<p>Gå tillbaka till AI Studio och klicka på <strong>Provkör appen</strong> för att starta appen i sandlådan.</p>"
                       "</body></html>").encode("utf-8")
                self._send(503, "text/html; charset=utf-8", msg)
                return
            status, hdrs, body = preview.proxy_http_request(
                sess, prefix, method, tail_raw, query, self.headers, req_body, self._client_origin(),
            )
            self.send_response(status)
            for k, v in hdrs:
                self.send_header(k, v)
            self.end_headers()
            if method != "HEAD":
                self.wfile.write(body)
            return

        # Static preview (GET/HEAD only, strict confinement)
        if method not in ("GET", "HEAD"):
            self._error(405, "Metoden stöds inte.")
            return
        web_root = _preview_web_root(root)
        if web_root is None:
            self._error(404, "Projektet saknar en index.html att förhandsvisa.")
            return
        rel = unquote(tail_raw)
        if "\0" in rel:
            self._error(400, _INVALID_REQUEST)
            return
        parts = [p for p in rel.split("/") if p]
        if any(p in (".", "..") or p.startswith(".") for p in parts):
            self._error(403, "forbidden")
            return
        root_resolved = web_root.resolve()
        target = root_resolved.joinpath(*parts) if parts else (root_resolved / "index.html")
        try:
            resolved = target.resolve()
        except OSError:
            self._error(404, "Sidan finns inte.")
            return
        if not resolved.is_relative_to(root_resolved):
            self._error(403, "forbidden")
            return
        if resolved.is_dir():
            resolved = (resolved / "index.html").resolve()
            if not resolved.is_relative_to(root_resolved):
                self._error(403, "forbidden")
                return
        if not resolved.is_file():
            self._error(404, "Sidan finns inte.")
            return
        ctype = _PREVIEW_MIME_OVERRIDES.get(resolved.suffix.lower())
        if not ctype:
            ctype = mimetypes.guess_type(str(resolved))[0] or "application/octet-stream"
        try:
            data = resolved.read_bytes()
        except OSError:
            self._error(403, "forbidden")
            return
        self.send_response(200)
        self.send_header("Content-Type", ctype)
        self.send_header("Content-Length", str(len(data)))
        self.send_header("Cache-Control", "no-store")
        self.send_header("X-Content-Type-Options", "nosniff")
        self.send_header("X-Frame-Options", "DENY")
        self.send_header("Referrer-Policy", "same-origin")
        origin = self._client_origin()
        if origin:
            self.send_header("Content-Security-Policy", preview.build_preview_csp(origin, prefix))
        self.end_headers()
        if method != "HEAD":
            self.wfile.write(data)

    def _dispatch_preview_write(self, method: str):
        target = urlsplit(self.path)
        if not (target.path.startswith("/preview/") and not target.netloc and not target.scheme):
            self._error(405, "Metoden stöds inte.")
            return
        if not self._preview_origin_ok():
            self._error(403, "forbidden")
            return
        try:
            body = self._read_preview_body()
        except _HttpError as err:
            self._error(err.status, err.message)
            return
        self._serve_preview(target.path, target.query, method=method, req_body=body)

    def do_HEAD(self):
        if not self._local_host():
            self._error(403, "Otillåten värd.")
            return
        target = urlsplit(self.path)
        if target.path.startswith("/preview/") and not target.netloc and not target.scheme:
            self._serve_preview(target.path, target.query, method="HEAD")
            return
        self._error(405, "Metoden stöds inte.")

    def do_GET(self):
        if not self._local_host():
            self._error(403, "Otillåten värd.")
            return
        try:
            target = urlsplit(self.path)
            if target.path.startswith("/preview/") and not target.netloc and not target.scheme:
                self._serve_preview(target.path, target.query, method="GET")
                return
            if self._referer_from_preview():
                self._error(403, "forbidden")
                return
            if target.path == "/api/events" and not target.netloc and not target.scheme:
                self._serve_sse(target.query)
                return
            page = target.path == "/" and not target.netloc and not target.scheme
            if not page:
                response = self._get_api(target.path, target.query)
        except _HttpError as error:
            self._error(error.status, error.message)
            return
        except Exception:
            # Exception messages can carry arbitrary private data. Redact the whole message.
            self._error(500, "Det gick inte att läsa uppgifterna.")
            return
        if page:
            self._send(200, "text/html; charset=utf-8", _page(self.server.session_token).encode("utf-8"))
        else:
            self._json(*response)

    def do_POST(self):
        target = urlsplit(self.path)
        if target.path.startswith("/preview/") and not target.netloc and not target.scheme:
            self._dispatch_preview_write("POST")
            return
        if self._referer_from_preview() or not self._authorized_post():
            self._error(403, "forbidden")
            return
        self._post_api()

    def do_PUT(self):
        self._dispatch_preview_write("PUT")

    def do_PATCH(self):
        self._dispatch_preview_write("PATCH")

    def do_DELETE(self):
        self._dispatch_preview_write("DELETE")

    def _post_api(self):
        handler = POST_ROUTES.get(self.path.partition("?")[0])
        if handler is None:
            self._error(404, "Sidan finns inte.")
            return
        try:
            body = self._read_json_body()
            self._json(*handler(self.server, body))
        except _HttpError as error:
            self._error(error.status, error.message)
        except common.Fail:
            self._error(400, getattr(handler, "fail_message", _ACTION_FAILED))
        except Exception:
            self._error(500, _ACTION_FAILED)

    def _read_json_body(self):
        lengths = self.headers.get_all("Content-Length", [])
        types = self.headers.get_all("Content-Type", [])
        try:
            if (len(lengths) != 1 or not re.fullmatch(r"[0-9]+", lengths[0])
                    or "Transfer-Encoding" in self.headers or len(types) != 1):
                raise ValueError
            # Strip leading zeros before conversion to bound the integer input.
            digits = lengths[0].lstrip("0") or "0"
            if len(digits) > 5 or int(digits) > 65536:
                raise ValueError
            if not re.fullmatch(r"application/json(?:[ \t]*;[ \t]*charset=utf-8)?",
                                types[0], re.IGNORECASE | re.ASCII):
                raise ValueError
            length = int(digits)
            data = self.rfile.read(length)
            if len(data) != length:
                raise ValueError
            body = json.loads(data.decode("utf-8"), parse_constant=_reject_json_constant)
            if not isinstance(body, dict):
                raise ValueError
            return body
        except (ValueError, OSError, RecursionError):
            self.close_connection = True
            raise _HttpError(400, _INVALID_REQUEST) from None


class _ThreadingServer(http.server.ThreadingHTTPServer):
    daemon_threads = True

    def __init__(self, *args, **kwargs):
        self._stop_event = threading.Event()
        self._preview_lock = threading.Lock()
        self._preview_servers = {}
        self._dyn_previews = preview.DynamicPreviewManager()
        self._gh_auth = github.AuthFlow()
        super().__init__(*args, **kwargs)

    def _close_previews(self):
        self._gh_auth.cancel()
        if hasattr(self, "_dyn_previews"):
            self._dyn_previews.close_all()
        with self._preview_lock:
            entries = list(self._preview_servers.values())
            self._preview_servers.clear()
        for httpd, thread, _, _ in entries:
            try:
                httpd.shutdown()
            except Exception:
                pass
            try:
                httpd.server_close()
            except Exception:
                pass
            thread.join(timeout=1.0)

    def shutdown(self):
        self._stop_event.set()
        self._close_previews()
        super().shutdown()

    def server_close(self):
        self._close_previews()
        super().server_close()


def make_server(project=None, host="127.0.0.1", port=8765, allow_hosts=None):
    """Construct a server on an approved loopback host, without starting its loop."""
    if host not in _HOSTS:
        raise common.Fail(f"Adressen {host!r} är inte tillåten. Använd 127.0.0.1 eller localhost.")
    # Validate explicit CLI --allow-host entries BEFORE binding the socket so invalid hosts fail fast.
    cli_hosts = [_validate_tailscale_host(h) for h in (allow_hosts or ())]
    token = secrets.token_urlsafe(24)
    # Bind the literal address even for localhost, independently of local name resolution.
    server = _ThreadingServer(("127.0.0.1", port), _Handler)
    server.project = project
    server.extra_roots = []
    server.session_token = token
    server._cli_allow_hosts = cli_hosts
    _apply_allowed_hosts(server, cli_hosts)
    return server


def serve(project=None, host="127.0.0.1", port=8765, open_browser=True, allow_hosts=None):
    ctx = make_server(project, host, port, allow_hosts=allow_hosts) if allow_hosts else make_server(project, host, port)
    with ctx as server:
        url = f"http://{host}:{server.server_port}/"
        common.out(f"AI Studio UI: {url}")
        if getattr(server, "allowed_remote_hosts", None):
            print("Tillåtna Tailscale-värdar: " + ", ".join(server.allowed_remote_hosts), file=sys.stderr, flush=True)
        if open_browser:
            webbrowser.open(url)
        try:
            server.serve_forever()
        except KeyboardInterrupt:
            pass
