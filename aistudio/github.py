"""Host-side GitHub integration for AI Studio.

Security invariants:
- Only the trusted host conductor / local Web UI runs git remote operations and `gh`.
- Agents and the Podman verification sandbox NEVER receive network access, GH_TOKEN, or SSH keys.
- Never force-pushes; never merges automatically on divergence (fail-closed, --ff-only only).
- Pre-push guard inspects every commit to be pushed and blocks secrets and unapproved .github/** changes.
- Pull request bodies include verifiable commit SHAs, engine version/manifest hash, and cross-vendor
  build/review receipts (never raw observations from ledger.db).
"""
from __future__ import annotations

import json
import os
import re
import select
import shutil
import signal
import subprocess
import threading
import time
from pathlib import Path
from urllib.parse import urlsplit

from . import common, gitx, mandate, policy, sandbox
from .common import Fail, run
from .config import load_project
from .conductor import open_store


_SLUG_RE = re.compile(r"^[A-Za-z0-9_.-]+/[A-Za-z0-9_.-]+$")
_REPO_NAME_RE = re.compile(r"^[A-Za-z0-9_.-]{1,100}$")
_BRANCH_RE = re.compile(r"^[A-Za-z0-9._/-]{1,120}$")


def _parse_github_remote(raw_url: str) -> tuple[str, str]:
    """Return (slug 'owner/repo', clean_web_url) for a GitHub SSH or HTTPS URL, else ('', '')."""
    url = (raw_url or "").strip()
    if not url:
        return "", ""
    # SSH form: git@github.com:owner/repo(.git)
    m = re.match(r"^git@github\.com:([A-Za-z0-9_.-]+/[A-Za-z0-9_.-]+?)(?:\.git)?/?$", url)
    if m:
        slug = m.group(1)
        return slug, f"https://github.com/{slug}"
    parsed = urlsplit(url)
    if parsed.scheme in ("https", "ssh") and (parsed.hostname or "").lower() == "github.com":
        path = parsed.path.strip("/")
        if path.endswith(".git"):
            path = path[:-4]
        if _SLUG_RE.match(path):
            return path, f"https://github.com/{path}"
    return "", ""


def _scrub_remote_url(raw_url: str) -> str:
    """Never expose embedded credentials from a remote URL."""
    url = (raw_url or "").strip()
    if not url:
        return ""
    slug, web = _parse_github_remote(url)
    if slug:
        if url.startswith("git@github.com:") or url.startswith("ssh://"):
            return f"git@github.com:{slug}.git"
        return f"{web}.git"
    parsed = urlsplit(url)
    if parsed.username or parsed.password:
        host = parsed.hostname or ""
        port = f":{parsed.port}" if parsed.port else ""
        return f"{parsed.scheme}://{host}{port}{parsed.path}"
    return url


def _validate_remote_url(raw_url: str, *, allow_local_remote: bool = False) -> str:
    """Accept only clean GitHub HTTPS/SSH URLs (no embedded credentials, no ext:: protocol)."""
    url = (raw_url or "").strip()
    if not url or "\0" in url or any(c.isspace() for c in url):
        raise Fail("Ogiltig GitHub-URL.")
    if url.lower().startswith("ext::"):
        raise Fail("Protokollet ext:: är inte tillåtet.")
    if allow_local_remote and (Path(url).exists() or url.startswith("file://")):
        return url
    # Reject embedded userinfo in HTTPS URLs (e.g. https://token@github.com/...)
    parsed = urlsplit(url)
    if parsed.scheme == "https" and (parsed.username or parsed.password):
        raise Fail("Bädda aldrig in token eller lösenord i fjärr-URL:en. Använd gh auth login eller SSH.")
    slug, web = _parse_github_remote(url)
    if not slug:
        raise Fail("Ange en giltig GitHub-adress (t.ex. https://github.com/anvandare/repo eller git@github.com:anvandare/repo.git).")
    if url.startswith("git@github.com:") or parsed.scheme == "ssh":
        return f"git@github.com:{slug}.git"
    return f"{web}.git"


def _validate_branch(branch: str) -> str:
    b = (branch or "").strip()
    if not b or not _BRANCH_RE.match(b) or ".." in b or b.startswith("-") or b.startswith("/"):
        raise Fail(f"Ogiltigt grennamn: {branch!r}")
    return b


def gh_auth_status() -> dict:
    """Inspect host `gh` CLI availability and login state without exposing any tokens."""
    if not shutil.which("gh"):
        return {
            "installed": False,
            "logged_in": False,
            "user": "",
            "hint": "GitHub CLI (gh) saknas – klistra in en befintlig repo-URL nedan eller installera gh (sudo apt install -y gh).",
        }
    r = run(["gh", "auth", "status"], timeout=15)
    txt = (r.stdout + "\n" + r.stderr).strip()
    logged_in = r.code == 0
    user = ""
    m = re.search(r"Logged in to [^\s]+ account ([A-Za-z0-9_.-]+)", txt)
    if not m:
        m = re.search(r"Logged in to [^\s]+ as ([A-Za-z0-9_.-]+)", txt)
    if m:
        user = m.group(1)
    hint = f"Inloggad som {user}" if (logged_in and user) else (
        "Inloggad via gh" if logged_in else "Logga in på GitHub med knappen nedan för 1-klicks backup, nya repon och PR:er."
    )
    return {"installed": True, "logged_in": logged_in, "user": user, "hint": hint}


def list_user_repos(limit: int = 40) -> dict:
    """List the signed-in user's GitHub repos via `gh repo list` for 1-click import."""
    gh = gh_auth_status()
    if not gh["installed"] or not gh["logged_in"]:
        return {"ok": True, "logged_in": False, "installed": gh["installed"], "hint": gh["hint"], "repos": []}
    r = run(
        ["gh", "repo", "list", "--limit", str(max(1, min(int(limit), 100))),
         "--json", "nameWithOwner,name,isPrivate,url,description"],
        timeout=25,
    )
    if r.code != 0 or r.timed_out:
        return {
            "ok": True, "logged_in": True, "installed": True,
            "hint": common.redact((r.stderr or r.stdout or "Kunde inte hämta repolista").strip()[:200]),
            "repos": [],
        }
    repos = []
    try:
        raw = json.loads(r.stdout or "[]")
    except ValueError:
        raw = []
    for item in raw:
        if not isinstance(item, dict):
            continue
        slug = str(item.get("nameWithOwner") or "").strip()
        if not slug or not _SLUG_RE.match(slug):
            continue
        repos.append({
            "slug": slug,
            "name": str(item.get("name") or slug.split("/")[-1]),
            "private": bool(item.get("isPrivate")),
            "url": f"https://github.com/{slug}.git",
            "description": str(item.get("description") or "").strip()[:140],
        })
    return {"ok": True, "logged_in": True, "installed": True, "hint": gh["hint"], "repos": repos}


def _origin_url(root: Path) -> str:
    r = run(["git", *gitx.IDENTITY, "remote", "get-url", "origin"], cwd=root, timeout=15, env=gitx._env())
    return r.stdout.strip() if r.code == 0 else ""


def _branch_head(root: Path, branch: str) -> str:
    return gitx.try_rev(root, f"refs/heads/{branch}") or ""


def _remote_branch_head(root: Path, branch: str) -> str:
    return gitx.try_rev(root, f"refs/remotes/origin/{branch}") or ""


def _ahead_behind(root: Path, local_ref: str, remote_ref: str) -> tuple[int, int]:
    out = gitx.git(["rev-list", "--left-right", "--count", f"{local_ref}...{remote_ref}"], root).strip()
    parts = out.split()
    if len(parts) == 2:
        return int(parts[0]), int(parts[1])
    return 0, 0


_META_D9_REMOTE = "gh_auto_backup_remote"
_META_MANUAL = "gh_manual_only"
_META_LAST_SYNC = "gh_last_sync_at"
_META_LAST_BACKUP = "gh_last_backup"
_META_COMMANDS = "gh_commands"


def _meta_get(cfg: dict | None, key: str, default=None):
    pid = (cfg or {}).get("id")
    if not pid:
        return default
    try:
        st = open_store(pid)
        try:
            row = st.con.execute("SELECT value FROM meta WHERE key=?", (key,)).fetchone()
            if not row:
                return default
            try:
                return json.loads(row["value"])
            except (TypeError, ValueError):
                return row["value"]
        finally:
            st.close()
    except Exception:
        return default


def _meta_set(cfg: dict | None, key: str, value) -> None:
    pid = (cfg or {}).get("id")
    if not pid:
        return
    try:
        st = open_store(pid)
        try:
            raw = json.dumps(value, ensure_ascii=False) if not isinstance(value, str) else value
            st.con.execute("INSERT OR REPLACE INTO meta VALUES(?, ?)", (key, raw))
        finally:
            st.close()
    except Exception:
        pass


def _record_cmd(cfg: dict | None, cmd_text: str) -> None:
    if not (cfg or {}).get("id"):
        return
    cmds = _meta_get(cfg, _META_COMMANDS, [])
    if not isinstance(cmds, list):
        cmds = []
    cmds.append({"at": common.stamp()[11:16], "cmd": common.redact(cmd_text)[:200]})
    _meta_set(cfg, _META_COMMANDS, cmds[-12:])


def _translate_push_error(err_text: str) -> str:
    txt = common.redact(err_text or "")
    if "GH007" in txt or "push declined due to email privacy" in txt.lower():
        return (
            "GitHub blockerade pushen p.g.a. ditt e-postskydd (GH007). "
            "Sätt din GitHub noreply-adress lokalt (`git config user.email <id>+<namn>@users.noreply.github.com`) "
            "eller justera 'Block command line pushes that expose my email' i GitHubs inställningar."
        )
    if "non-fast-forward" in txt.lower() or "fetch first" in txt.lower():
        return "GitHub har nyare commits än din lokala kopia. Hämta ändringarna först (aldrig force-push)."
    return txt[:300]


def _scan_history_secrets(root: Path, local_ref: str, remote_ref: str) -> list[dict]:
    """Scan every outgoing commit (full history on initial upload) for secrets without ever revealing values."""
    rng = f"{remote_ref}..{local_ref}" if remote_ref else local_ref
    shas = [ln.strip() for ln in gitx.git(["rev-list", "--max-count=500", rng], root).splitlines() if ln.strip()]
    findings = []
    seen = set()
    for sha in shas:
        diff_txt = gitx.git(["show", "--no-ext-diff", "--format=", "--unified=0", sha], root)
        cur_file = ""
        for ln in diff_txt.splitlines():
            if ln.startswith("+++ b/"):
                cur_file = ln[6:]
                continue
            if not ln.startswith("+") or ln.startswith("+++"):
                continue
            hits = common.secret_hits(ln[1:])
            for kind in hits:
                key = (sha[:10], cur_file, kind)
                if key not in seen:
                    seen.add(key)
                    findings.append({"sha": sha[:10], "file": cur_file or "(okänd fil)", "kind": kind})
                    if len(findings) >= 15:
                        return findings
    return findings


def _scan_large_files(root: Path, ref: str) -> tuple[list[dict], list[dict]]:
    """Return (warnings >= 50 MB, blockers >= 100 MB) in git tree at ref."""
    out = gitx.git(["ls-tree", "-r", "-l", ref], root)
    warns, blocks = [], []
    for ln in out.splitlines():
        parts = ln.split(None, 4)
        if len(parts) < 5 or not parts[3].isdigit():
            continue
        size_b = int(parts[3])
        if size_b >= 50 * 1024 * 1024:
            entry = {"path": parts[4], "mb": round(size_b / (1024 * 1024), 1)}
            if size_b >= 100 * 1024 * 1024:
                blocks.append(entry)
            else:
                warns.append(entry)
    return warns[:10], blocks[:10]


def _unpushed_details(root: Path, local_ref: str, remote_ref: str) -> tuple[list[dict], bool, int]:
    """Return (commit_summaries[:10], touches_workflows, total_commit_count) for outgoing commits."""
    rng = f"{remote_ref}..{local_ref}" if remote_ref else local_ref
    count_str = gitx.git(["rev-list", "--count", rng], root).strip()
    total_count = int(count_str) if count_str.isdigit() else 0
    log_out = gitx.git(["log", "--format=%H%x1f%s", "-n", "10", rng], root)
    commits = []
    for line in log_out.splitlines():
        if "\x1f" in line:
            sha, subj = line.split("\x1f", 1)
            commits.append({"sha": sha[:10], "subject": subj.strip()[:120]})
    if remote_ref:
        changed = [p for _, p in gitx.changed_files(root, remote_ref, local_ref)]
    else:
        changed = gitx.git(["ls-tree", "-r", "--name-only", local_ref], root).splitlines()
    touches_wf = any(policy.match(p, [".github/**", "**/.github/**"]) for p in changed)
    return commits, touches_wf, total_count


def _pre_push_guard(root: Path, local_ref: str, remote_ref: str, *, allow_workflows: bool = False) -> None:
    """Fail-closed check before any git push: blocks unapproved .github/** edits, secrets in history, and >=100 MB files."""
    _, touches_wf, _ = _unpushed_details(root, local_ref, remote_ref)
    if touches_wf and not allow_workflows:
        raise Fail("Push blockerad: o-pushade commits ändrar .github/ (workflows/actions). Granska diffen och godkänn uttryckligen.")
    findings = _scan_history_secrets(root, local_ref, remote_ref)
    if findings:
        sample = ", ".join(f"{f['file']}@{f['sha']} ({f['kind']})" for f in findings[:3])
        raise Fail(f"Push blockerad: misstänkta hemligheter hittades i historiken ({sample}). "
                   "Ta bort hemligheten ur commit-historiken innan uppladdning.")
    _, big_blocks = _scan_large_files(root, local_ref)
    if big_blocks:
        sample = ", ".join(f"{f['path']} ({f['mb']} MB)" for f in big_blocks[:3])
        raise Fail(f"Push blockerad: filer över GitHubs 100 MB-gräns ({sample}).")


def preflight_upload(root: Path, cfg: dict | None = None, *, branch: str | None = None) -> dict:
    """Inspect everything that will leave the machine before initial upload or regular push."""
    root = Path(root).expanduser().resolve()
    cfg = cfg or load_project(root) or {}
    info = remote_info(root, cfg, fetch=False, branch=branch)
    if not info["connected"]:
        raise Fail("Projektet är inte kopplat till GitHub ännu.")
    dev_b = info["integration_branch"]
    main_b = info["release_branch"]
    branches = []
    if info["remote_empty"]:
        if _branch_head(root, main_b):
            branches.append(main_b)
        if dev_b != main_b and _branch_head(root, dev_b):
            branches.append(dev_b)
    if not branches:
        branches = [info["branch"]]

    commits: list[dict] = []
    total_commits = 0
    secrets_found: list[dict] = []
    large_warns: list[dict] = []
    large_blocks: list[dict] = []
    touches_wf = False
    seen_shas = set()
    for b in branches:
        lref = _branch_head(root, b)
        if not lref:
            continue
        rref = _remote_branch_head(root, b)
        c_list, wf, cnt = _unpushed_details(root, lref, rref)
        touches_wf = touches_wf or wf
        total_commits = max(total_commits, cnt)
        for c in c_list:
            if c["sha"] not in seen_shas:
                seen_shas.add(c["sha"])
                commits.append(c)
        for sf in _scan_history_secrets(root, lref, rref):
            if sf not in secrets_found:
                secrets_found.append(sf)
        lw, lb = _scan_large_files(root, lref)
        for x in lw:
            if x not in large_warns:
                large_warns.append(x)
        for x in lb:
            if x not in large_blocks:
                large_blocks.append(x)

    file_count = len(gitx.git(["ls-tree", "-r", "--name-only", _branch_head(root, branches[-1])], root).splitlines()) if _branch_head(root, branches[-1]) else 0
    blocked = bool(secrets_found or large_blocks)
    reasons = []
    if secrets_found:
        reasons.append(f"{len(secrets_found)} misstänkt(a) hemlighet(er) i commit-historiken")
    if large_blocks:
        reasons.append(f"{len(large_blocks)} fil(er) över GitHubs 100 MB-gräns")
    return {
        "ok": True,
        "slug": info["slug"],
        "remote_url": info["remote_url"],
        "remote_empty": info["remote_empty"],
        "branches": branches,
        "commit_count": total_commits,
        "file_count": file_count,
        "commits": commits[:10],
        "touches_workflows": touches_wf,
        "secret_findings": secrets_found[:10],
        "large_warnings": large_warns[:10],
        "large_blockers": large_blocks[:10],
        "blocked": blocked,
        "block_reason": "; ".join(reasons),
    }


def remote_info(root: Path, cfg: dict | None = None, *, fetch: bool = False, branch: str | None = None) -> dict:
    """Inspect local git <-> GitHub remote sync state cleanly."""
    root = Path(root).expanduser().resolve()
    cfg = cfg or load_project(root) or {}
    gh = gh_auth_status()
    dev_branch = str(cfg.get("integration_branch") or "dev")
    main_branch = str(cfg.get("release_branch") or "main")
    target = _validate_branch(branch) if branch else (
        dev_branch if (root / ".git").exists() and gitx.branch_exists(root, dev_branch) else main_branch
    )
    manual_only = bool(_meta_get(cfg, _META_MANUAL, False))
    d9_bound = str(_meta_get(cfg, _META_D9_REMOTE, "") or "")
    last_sync_at = str(_meta_get(cfg, _META_LAST_SYNC, "") or "")
    last_bk = _meta_get(cfg, _META_LAST_BACKUP, None)
    last_bk_err = ""
    if isinstance(last_bk, dict) and last_bk.get("ok") is False:
        last_bk_err = str(last_bk.get("error") or "")
    cmds = _meta_get(cfg, _META_COMMANDS, [])
    if not isinstance(cmds, list):
        cmds = []

    base_info = {
        "ok": True,
        "connected": False,
        "state": "unconnected",
        "branch": target,
        "integration_branch": dev_branch,
        "release_branch": main_branch,
        "remote_url": "",
        "web_url": "",
        "slug": "",
        "head_sha": "",
        "remote_sha": "",
        "ahead": 0,
        "behind": 0,
        "dirty": False,
        "touches_workflows": False,
        "unpushed": [],
        "gh_installed": gh["installed"],
        "gh_logged_in": gh["logged_in"],
        "gh_user": gh["user"],
        "gh_hint": gh["hint"],
        "fetch_error": "",
        "auto_backup": False,
        "manual_only": manual_only,
        "last_sync_at": last_sync_at,
        "last_backup_error": last_bk_err,
        "remote_empty": False,
        "commands": [{"at": str(c.get("at") or ""), "cmd": str(c.get("cmd") or "")} for c in cmds[-10:] if isinstance(c, dict)],
    }
    if not (root / ".git").exists():
        return base_info
    raw_url = _origin_url(root)
    base_info["head_sha"] = (_branch_head(root, target) or gitx.try_rev(root, "HEAD") or "")[:10]
    base_info["dirty"] = bool(gitx.status_paths(root))
    if not raw_url:
        return base_info

    slug, web_url = _parse_github_remote(raw_url)
    scrubbed_url = _scrub_remote_url(raw_url)
    base_info["connected"] = True
    base_info["remote_url"] = scrubbed_url
    base_info["slug"] = slug
    base_info["web_url"] = web_url
    base_info["auto_backup"] = bool((not manual_only) and d9_bound and d9_bound == scrubbed_url)

    if fetch:
        _record_cmd(cfg, "git fetch origin --prune")
        r = run(["git", *gitx.IDENTITY, "fetch", "origin", "--prune"], cwd=root, timeout=30, env=gitx._env())
        if r.code != 0 or r.timed_out:
            base_info["fetch_error"] = common.redact((r.stderr or r.stdout or "git fetch misslyckades").strip()[:240])
        else:
            ts = common.stamp()
            _meta_set(cfg, _META_LAST_SYNC, ts)
            base_info["last_sync_at"] = ts

    has_any_remote = bool(_remote_branch_head(root, main_branch) or _remote_branch_head(root, dev_branch))
    base_info["remote_empty"] = not has_any_remote

    local_full = _branch_head(root, target)
    remote_full = _remote_branch_head(root, target)
    base_info["head_sha"] = local_full[:10]
    base_info["remote_sha"] = remote_full[:10]
    if not local_full:
        base_info["state"] = "behind" if remote_full else "local_only"
        return base_info
    if not remote_full:
        commits, wf, total_cnt = _unpushed_details(root, local_full, "")
        base_info["state"] = "local_only"
        base_info["ahead"] = total_cnt
        base_info["unpushed"] = commits
        base_info["touches_workflows"] = wf
        return base_info

    ahead, behind = _ahead_behind(root, local_full, remote_full)
    base_info["ahead"] = ahead
    base_info["behind"] = behind
    if ahead == 0 and behind == 0:
        base_info["state"] = "synced"
    elif ahead > 0 and behind == 0:
        commits, wf, _ = _unpushed_details(root, local_full, remote_full)
        base_info["state"] = "ahead"
        base_info["unpushed"] = commits
        base_info["touches_workflows"] = wf
    elif ahead == 0 and behind > 0:
        base_info["state"] = "behind"
    else:
        commits, wf, _ = _unpushed_details(root, local_full, remote_full)
        base_info["state"] = "diverged"
        base_info["unpushed"] = commits
        base_info["touches_workflows"] = wf
    return base_info


def connect(root: Path, cfg: dict, *, remote_url: str = "", create_name: str = "",
            private: bool = True, allow_local_remote: bool = False) -> dict:
    """Attach an existing GitHub remote URL or create a new GitHub repo via `gh`. Never pushes silently."""
    root = Path(root).expanduser().resolve()
    if not (root / ".git").exists():
        raise Fail("Projektet saknar ett lokalt git-arkiv.")
    if remote_url and create_name:
        raise Fail("Ange antingen en befintlig GitHub-URL eller ett nytt reponamn, inte båda.")
    if not remote_url and not create_name:
        raise Fail("Ange en GitHub-URL eller ett reponamn att skapa.")

    # Changing or setting remote always clears any prior D9 auto-backup binding (must be opted in per repo).
    _meta_set(cfg, _META_D9_REMOTE, "")
    _meta_set(cfg, _META_LAST_BACKUP, {})

    if remote_url:
        clean_url = _validate_remote_url(remote_url, allow_local_remote=allow_local_remote)
        if _origin_url(root):
            _record_cmd(cfg, f"git remote set-url origin {clean_url}")
            gitx.git(["remote", "set-url", "origin", clean_url], root)
        else:
            _record_cmd(cfg, f"git remote add origin {clean_url}")
            gitx.git(["remote", "add", "origin", clean_url], root)
        return remote_info(root, cfg, fetch=False)

    name = create_name.strip()
    if not _REPO_NAME_RE.match(name):
        raise Fail("Reponamnet får bara innehålla bokstäver, siffror, punkt, bindestreck och understreck.")
    gh = gh_auth_status()
    if not gh["installed"]:
        raise Fail("GitHub CLI (`gh`) saknas. Installera det (`sudo apt install -y gh`) eller klistra in en befintlig repo-URL.")
    if not gh["logged_in"]:
        raise Fail("Du är inte inloggad på GitHub ännu. Klicka på 'Logga in på GitHub' först.")
    if _origin_url(root):
        raise Fail("Projektet har redan en kopplad origin-remote.")
    vis = "--private" if private else "--public"
    _record_cmd(cfg, f"gh repo create {name} {vis} --source . --remote origin")
    r = run(["gh", "repo", "create", name, vis, "--source", str(root), "--remote", "origin"], cwd=root, timeout=60)
    if r.code != 0 or r.timed_out:
        raise Fail(f"Kunde inte skapa GitHub-repo: {common.redact((r.stderr or r.stdout).strip()[:300])}")
    return remote_info(root, cfg, fetch=False)


def disconnect(root: Path, cfg: dict) -> dict:
    """Remove local origin remote and revoke repo-bound D9 auto-backup. Leaves the GitHub repo untouched."""
    root = Path(root).expanduser().resolve()
    if _origin_url(root):
        _record_cmd(cfg, "git remote remove origin")
        gitx.git(["remote", "remove", "origin"], root)
    _meta_set(cfg, _META_D9_REMOTE, "")
    _meta_set(cfg, _META_LAST_BACKUP, {})
    pid = (cfg or {}).get("id")
    if pid:
        try:
            st = open_store(pid)
            try:
                st.event("github_disconnected", detail="origin removed locally; D9 binding cleared")
            finally:
                st.close()
        except Exception:
            pass
    return remote_info(root, cfg, fetch=False)


def set_settings(root: Path, cfg: dict, *, auto_backup: bool | None = None,
                 manual_only: bool | None = None) -> dict:
    """Update per-project GitHub settings: repo-bound D9 auto-backup and manual-only mode."""
    root = Path(root).expanduser().resolve()
    info = remote_info(root, cfg, fetch=False)
    if manual_only is not None:
        _meta_set(cfg, _META_MANUAL, bool(manual_only))
        if manual_only:
            _meta_set(cfg, _META_D9_REMOTE, "")
    if auto_backup is not None:
        if auto_backup:
            if not info["connected"]:
                raise Fail("Koppla projektet till GitHub innan du slår på automatisk backup (D9).")
            if bool(_meta_get(cfg, _META_MANUAL, False)):
                raise Fail("Stäng av 'Jag hanterar git själv' innan du aktiverar automatisk backup (D9).")
            _meta_set(cfg, _META_D9_REMOTE, info["remote_url"])
            _meta_set(cfg, _META_LAST_BACKUP, {})
        else:
            _meta_set(cfg, _META_D9_REMOTE, "")
    pid = (cfg or {}).get("id")
    if pid:
        try:
            st = open_store(pid)
            try:
                st.event("github_settings", auto_backup=auto_backup, manual_only=manual_only,
                         remote=info["remote_url"])
            finally:
                st.close()
        except Exception:
            pass
    return remote_info(root, cfg, fetch=False)


def initial_upload(root: Path, cfg: dict, *, allow_workflows: bool = False) -> dict:
    """Confirmed first upload: runs full-history preflight, pushes main FIRST (default branch), then dev."""
    root = Path(root).expanduser().resolve()
    info = remote_info(root, cfg, fetch=True)
    if not info["connected"]:
        raise Fail("Projektet är inte kopplat till GitHub ännu.")
    if info["manual_only"]:
        raise Fail("Läget 'Jag hanterar git själv' är påslaget. Stäng av det i Hantera om AI Studio ska pusha.")
    pf = preflight_upload(root, cfg)
    if pf["blocked"]:
        raise Fail(f"Uppladdning blockerad: {pf['block_reason']}.")
    if pf["touches_workflows"] and not allow_workflows:
        raise Fail("Uppladdning blockerad: historiken ändrar .github/ (workflows/actions). Godkänn uttryckligen för att fortsätta.")

    main_b = info["release_branch"]
    dev_b = info["integration_branch"]
    order = []
    if _branch_head(root, main_b):
        order.append(main_b)
    if dev_b != main_b and _branch_head(root, dev_b):
        order.append(dev_b)
    if not order:
        raise Fail("Inga lokala grenar hittades att ladda upp.")

    for b in order:
        push_branch(root, cfg, b, include_tags=False, allow_workflows=allow_workflows)

    # Ensure GitHub marks main as the repository's default branch when gh is logged in.
    if info["gh_installed"] and info["gh_logged_in"] and info["slug"] and _branch_head(root, main_b):
        _record_cmd(cfg, f"gh repo edit {info['slug']} --default-branch {main_b}")
        run(["gh", "repo", "edit", info["slug"], "--default-branch", main_b], cwd=root, timeout=30)

    return remote_info(root, cfg, fetch=False)


def sync_pull(root: Path, cfg: dict, branch: str | None = None) -> dict:
    """Fetch origin and fast-forward a clean local branch when behind. Fail-closed on divergence."""
    root = Path(root).expanduser().resolve()
    info = remote_info(root, cfg, fetch=True, branch=branch)
    if not info["connected"]:
        raise Fail("Projektet är inte kopplat till GitHub ännu.")
    if info["fetch_error"]:
        raise Fail(f"Kunde inte hämta från GitHub: {info['fetch_error']}")
    target = info["branch"]
    if info["state"] == "diverged":
        raise Fail(f"Grenen {target} har divergerat ({info['ahead']} lokala, {info['behind']} på GitHub). "
                   "AI Studio slår aldrig ihop konflikter automatiskt – synka i git eller VS Code och kör verifiering.")
    if info["state"] in ("synced", "ahead", "local_only"):
        return info
    if gitx.status_paths(root):
        raise Fail("Arbetskopian har osparade lokala ändringar. Committa eller stasha dem innan du hämtar från GitHub.")
    cur_branch = gitx.git(["rev-parse", "--abbrev-ref", "HEAD"], root).strip()
    remote_ref = f"refs/remotes/origin/{target}"
    if cur_branch == target:
        _record_cmd(cfg, f"git merge --ff-only origin/{target}")
        gitx.git(["merge", "--ff-only", remote_ref], root)
    else:
        local_sha = _branch_head(root, target)
        remote_sha = _remote_branch_head(root, target)
        if local_sha and not gitx.is_ancestor(root, local_sha, remote_sha):
            raise Fail(f"Grenen {target} kan inte snabbspolas (divergerat).")
        _record_cmd(cfg, f"git update-ref refs/heads/{target} {remote_sha[:10]}")
        gitx.git(["update-ref", f"refs/heads/{target}", remote_sha], root)
    _meta_set(cfg, _META_LAST_SYNC, common.stamp())
    return remote_info(root, cfg, fetch=False, branch=target)


def push_branch(root: Path, cfg: dict, branch: str | None = None, *,
                include_tags: bool = False, allow_workflows: bool = False) -> dict:
    """Safely push a local branch to origin without --force, after pre-push security checks."""
    root = Path(root).expanduser().resolve()
    info = remote_info(root, cfg, fetch=True, branch=branch)
    if not info["connected"]:
        raise Fail("Projektet är inte kopplat till GitHub ännu.")
    if info["manual_only"]:
        raise Fail("Läget 'Jag hanterar git själv' är påslaget. Stäng av det i Hantera för att låta AI Studio pusha.")
    target = info["branch"]
    if info["state"] == "diverged":
        raise Fail(f"Grenen {target} har divergerat mot GitHub. AI Studio använder aldrig force-push.")
    if info["state"] == "behind":
        raise Fail(f"GitHub ligger före ({info['behind']} commits). Hämta ändringarna först.")
    local_full = _branch_head(root, target)
    if not local_full:
        raise Fail(f"Den lokala grenen {target} finns inte.")
    remote_full = _remote_branch_head(root, target)
    _pre_push_guard(root, local_full, remote_full, allow_workflows=allow_workflows)

    args = ["push", "-u", "origin", f"refs/heads/{target}:refs/heads/{target}"]
    _record_cmd(cfg, f"git push -u origin {target}")
    try:
        gitx.git(args, root, timeout=90)
        if include_tags:
            _record_cmd(cfg, "git push origin --tags")
            gitx.git(["push", "origin", "--tags"], root, timeout=90)
    except Fail as e:
        raise Fail(_translate_push_error(str(e))) from None
    _meta_set(cfg, _META_LAST_SYNC, common.stamp())
    return remote_info(root, cfg, fetch=False, branch=target)


def pr_body(root: Path, cfg: dict, head_branch: str, base_branch: str) -> str:
    """Build a verifiable, observation-free Pull Request summary with commit & manifest hashes."""
    head_sha = _branch_head(root, head_branch)
    ok_man, man_detail = sandbox.engine_manifest_ok()
    lines = [
        f"## AI Studio verifieringspaket (`{head_branch}` → `{base_branch}`)",
        "",
        f"- **Verifierad commit:** `{head_sha[:12] or 'okänd'}`",
        f"- **AI Studio-motor:** `{common.VERSION}` ({'manifest OK' if ok_man else 'dev-läge'})",
    ]
    if man_detail and ok_man:
        lines.append(f"- **Integritet:** {man_detail}")
    try:
        st = open_store(cfg["id"])
        try:
            goals = st.goals()
            tasks = st.tasks()
        finally:
            st.close()
        recent_goals = [g for g in goals if g["status"] in ("verified", "release_approved", "done", "active")][-5:]
        if recent_goals:
            lines += ["", "### Mål i denna ändring"]
            for g in recent_goals:
                lines.append(f"- **{g['id']}** [{g['status']}]: {g['title']}")
        done_tasks = [t for t in tasks if t["status"] == "done"][-12:]
        if done_tasks:
            lines += ["", "### Verifierade uppgifter (cross-vendor kvitto)"]
            for t in done_tasks:
                blds = ", ".join(t.get("builders") or []) or "–"
                lines.append(f"- **{t['id']}** ({t.get('tier_final') or t.get('tier') or 'professional'}) · byggd av `{blds}` · {t['title']}")
    except Exception:
        pass
    lines += [
        "",
        "---",
        "*Genererad av AI Studio på värdmaskinen. All verifiering har körts i nätverkslös sandlåda.*",
    ]
    return "\n".join(lines)


def create_pr(root: Path, cfg: dict, *, title: str = "", base: str | None = None,
              head: str | None = None, allow_workflows: bool = False) -> dict:
    """Push the integration branch and create a GitHub PR (or return a 1-click compare URL when gh is absent)."""
    root = Path(root).expanduser().resolve()
    base_b = _validate_branch(base or str(cfg.get("release_branch") or "main"))
    head_b = _validate_branch(head or str(cfg.get("integration_branch") or "dev"))
    if base_b == head_b:
        raise Fail("PR kräver att källgren och målgren är olika (t.ex. dev → main).")

    # Ensure both branches are safely pushed so GitHub can compare them.
    if _branch_head(root, base_b) and not _remote_branch_head(root, base_b):
        push_branch(root, cfg, base_b, allow_workflows=allow_workflows)
    info = push_branch(root, cfg, head_b, allow_workflows=allow_workflows)

    pr_title = (title or f"Release {cfg.get('name') or root.name}: {head_b} → {base_b}").strip()[:140]
    body = pr_body(root, cfg, head_b, base_b)
    compare_url = f"{info['web_url']}/compare/{base_b}...{head_b}?expand=1" if info.get("web_url") else ""

    gh = gh_auth_status()
    if gh["installed"] and gh["logged_in"]:
        # Reuse existing open PR if one already exists for head -> base.
        chk = run(["gh", "pr", "list", "--head", head_b, "--base", base_b, "--state", "open", "--json", "url"],
                  cwd=root, timeout=30)
        if chk.code == 0 and chk.stdout.strip():
            try:
                existing = json.loads(chk.stdout)
                if existing and existing[0].get("url"):
                    return {
                        "ok": True,
                        "url": existing[0]["url"],
                        "created": False,
                        "message": "Öppen Pull Request hittades redan och har uppdaterats via push.",
                        "compare_url": compare_url,
                    }
            except ValueError:
                pass
        r = run(["gh", "pr", "create", "--base", base_b, "--head", head_b, "--title", pr_title, "--body", body],
                cwd=root, timeout=60)
        if r.code == 0 and r.stdout.strip():
            pr_url = r.stdout.strip().splitlines()[-1].strip()
            return {
                "ok": True,
                "url": pr_url,
                "created": True,
                "message": "Pull Request skapad på GitHub.",
                "compare_url": compare_url,
            }
        err_txt = common.redact((r.stderr or r.stdout).strip()[:280])
        if compare_url:
            return {
                "ok": True,
                "url": compare_url,
                "created": False,
                "message": f"Grenen pushades. Kunde inte skapa PR via gh ({err_txt}) – öppna länken för 1-klicks PR.",
                "compare_url": compare_url,
            }
        raise Fail(f"Kunde inte skapa PR: {err_txt}")

    return {
        "ok": True,
        "url": compare_url,
        "created": False,
        "message": "Grenen pushades till GitHub. Öppna länken för att skapa PR (eller installera gh för helautomatisk PR).",
        "compare_url": compare_url,
    }


def auto_backup_if_mandated(root: Path, cfg: dict, ucfg: dict) -> dict | None:
    """Push dev safely when repo-bound D9 or global D9 mandate is active and manual-only mode is off."""
    raw_url = _origin_url(root)
    if not raw_url:
        return None
    if bool(_meta_get(cfg, _META_MANUAL, False)):
        return None
    scrubbed = _scrub_remote_url(raw_url)
    d9_bound = str(_meta_get(cfg, _META_D9_REMOTE, "") or "")
    if d9_bound:
        if d9_bound != scrubbed:
            err_msg = "Automatisk backup (D9) stoppad: projektets GitHub-remote har ändrats. Aktivera på nytt i Hantera."
            _meta_set(cfg, _META_LAST_BACKUP, {"at": common.stamp(), "ok": False, "error": err_msg, "branch": ""})
            return {"ok": False, "error": err_msg}
    elif not mandate.accepted(ucfg, "github_backup"):
        return None
    dev_b = str(cfg.get("integration_branch") or "dev")
    try:
        res = push_branch(root, cfg, dev_b, include_tags=False, allow_workflows=False)
        _meta_set(cfg, _META_LAST_BACKUP, {"at": common.stamp(), "ok": True, "error": "", "branch": dev_b})
        return res
    except Exception as e:
        err_msg = common.redact(str(e))[:240]
        _meta_set(cfg, _META_LAST_BACKUP, {"at": common.stamp(), "ok": False, "error": err_msg, "branch": dev_b})
        return {"ok": False, "error": err_msg}


# ------------------------------------------------------------------ 1-click GitHub OAuth Device Flow (host-side)
_DEVICE_CODE_RE = re.compile(r"\b([A-Z0-9]{4}-[A-Z0-9]{4})\b")
_DEVICE_URL_RE = re.compile(r"(https://github\.com/login/device[^\s]*)")


class AuthFlow:
    """Manages an interactive `gh auth login --web` device-flow session on the host without ever touching tokens."""

    def __init__(self, gh_bin: str = "gh"):
        self._gh_bin = gh_bin
        self._lock = threading.Lock()
        self._proc: subprocess.Popen | None = None
        self._master_fd: int | None = None
        self._state = "idle"  # idle | pending | complete | error
        self._code = ""
        self._url = ""
        self._message = ""
        self._user = ""

    def _kill_locked(self) -> None:
        proc, mfd = self._proc, self._master_fd
        self._proc = None
        self._master_fd = None
        if proc is not None and proc.poll() is None:
            try:
                os.killpg(os.getpgid(proc.pid), signal.SIGTERM)
            except OSError:
                try:
                    proc.terminate()
                except OSError:
                    pass
            try:
                proc.wait(timeout=2)
            except Exception:
                try:
                    proc.kill()
                except OSError:
                    pass
        if mfd is not None:
            try:
                os.close(mfd)
            except OSError:
                pass

    def _which_gh(self) -> str:
        return shutil.which(self._gh_bin) or (self._gh_bin if Path(self._gh_bin).is_file() else "")

    def status(self) -> dict:
        with self._lock:
            state = self._state
            code = self._code
            url = self._url
            message = self._message
            user = self._user
        if state == "pending":
            return {
                "ok": True,
                "status": "pending",
                "installed": True,
                "logged_in": False,
                "user": "",
                "code": code,
                "url": url,
                "message": message or "Kopiera koden, öppna GitHub och godkänn inloggningen.",
            }
        gh = gh_auth_status() if self._gh_bin == "gh" else {
            "installed": bool(self._which_gh()),
            "logged_in": state == "complete",
            "user": user,
            "hint": message,
        }
        if gh["logged_in"]:
            return {
                "ok": True,
                "status": "complete",
                "installed": True,
                "logged_in": True,
                "user": gh["user"] or user,
                "code": "",
                "url": "",
                "message": f"Inloggad på GitHub som {gh['user'] or user}." if (gh["user"] or user) else "Inloggad på GitHub.",
            }
        return {
            "ok": True,
            "status": state if state == "error" else "idle",
            "installed": gh["installed"],
            "logged_in": False,
            "user": "",
            "code": "",
            "url": "",
            "message": message if state == "error" else gh["hint"],
        }

    def cancel(self) -> dict:
        with self._lock:
            self._kill_locked()
            self._state = "idle"
            self._code = ""
            self._url = ""
            self._message = ""
        return self.status()

    def start(self, timeout: float = 15.0) -> dict:
        gh_path = self._which_gh()
        if not gh_path:
            raise Fail(
                "GitHub CLI (gh) saknas på datorn. Kör `sudo apt update && sudo apt install -y gh` "
                "en gång i Ubuntu-terminalen (nya installationer via bootstrap.sh installerar gh automatiskt)."
            )
        if self._gh_bin == "gh":
            gh = gh_auth_status()
            if gh["logged_in"]:
                run([gh_path, "auth", "setup-git"], timeout=15)
                return {
                    "ok": True,
                    "status": "complete",
                    "installed": True,
                    "logged_in": True,
                    "user": gh["user"],
                    "code": "",
                    "url": "",
                    "message": f"Redan inloggad på GitHub som {gh['user']}." if gh["user"] else "Redan inloggad på GitHub.",
                }

        with self._lock:
            self._kill_locked()
            self._state = "idle"
            self._code = ""
            self._url = ""
            self._message = ""
            self._user = ""

        env = dict(os.environ)
        env.update(BROWSER="/bin/true", GH_PROMPT_DISABLED="1", NO_COLOR="1", CLICOLOR="0", TERM="dumb")
        argv = [gh_path, "auth", "login", "--hostname", "github.com", "--git-protocol", "https", "--web"]

        master_fd = None
        slave_fd = None
        try:
            import pty
            master_fd, slave_fd = pty.openpty()
            proc = subprocess.Popen(
                argv,
                stdin=slave_fd,
                stdout=slave_fd,
                stderr=slave_fd,
                env=env,
                start_new_session=True,
                close_fds=True,
            )
            os.close(slave_fd)
            slave_fd = None
        except Exception:
            if slave_fd is not None:
                os.close(slave_fd)
            if master_fd is not None:
                os.close(master_fd)
            raise Fail("Kunde inte starta GitHub-inloggningen (PTY saknas).") from None

        buf = ""
        code = ""
        url = ""
        deadline = time.monotonic() + float(timeout)
        sent_enter = False

        while time.monotonic() < deadline:
            rlist, _, _ = select.select([master_fd], [], [], 0.2)
            if rlist:
                try:
                    chunk = os.read(master_fd, 4096)
                except OSError:
                    break
                if not chunk:
                    break
                buf += common.strip_ansi(chunk.decode("utf-8", errors="replace"))
                m_code = _DEVICE_CODE_RE.search(buf)
                if m_code and not code:
                    code = m_code.group(1)
                m_url = _DEVICE_URL_RE.search(buf)
                if m_url and not url:
                    url = m_url.group(1)
                if code and not sent_enter:
                    sent_enter = True
                    try:
                        os.write(master_fd, b"\n")
                    except OSError:
                        pass
                    break
            elif proc.poll() is not None:
                break

        if not code:
            with self._lock:
                self._proc = proc
                self._master_fd = master_fd
                self._kill_locked()
            detail = common.redact(buf.strip()[:220])
            raise Fail(f"Kunde inte hämta engångskod från GitHub CLI: {detail or 'ingen kod mottagen'}")

        verify_url = url or "https://github.com/login/device"
        with self._lock:
            self._proc = proc
            self._master_fd = master_fd
            self._state = "pending"
            self._code = code
            self._url = verify_url
            self._message = "Kopiera koden, öppna GitHub och klicka Godkänn."

        def _monitor():
            tail = buf
            end_at = time.monotonic() + 600.0
            try:
                while time.monotonic() < end_at:
                    with self._lock:
                        cur_proc, cur_fd = self._proc, self._master_fd
                    if cur_proc is not proc or cur_fd is None:
                        return
                    try:
                        rlist, _, _ = select.select([cur_fd], [], [], 0.5)
                    except (OSError, ValueError):
                        break
                    if rlist:
                        try:
                            chunk = os.read(cur_fd, 4096)
                        except OSError:
                            break
                        if not chunk:
                            break
                        tail = (tail + common.strip_ansi(chunk.decode("utf-8", errors="replace")))[-2000:]
                        # If gh asks a second interactive Enter or confirmation, keep stdin unblocked
                        if "press enter" in tail.lower()[-120:]:
                            try:
                                os.write(cur_fd, b"\n")
                            except OSError:
                                pass
                    if proc.poll() is not None:
                        break
                rc = proc.poll()
                if rc is None:
                    with self._lock:
                        if self._proc is proc:
                            self._kill_locked()
                            self._state = "error"
                            self._message = "Inloggningen tog för lång tid (timeout). Försök igen."
                    return
                if rc == 0:
                    run([gh_path, "auth", "setup-git"], timeout=15)
                    gh_now = gh_auth_status() if self._gh_bin == "gh" else {"logged_in": True, "user": ""}
                    with self._lock:
                        if self._proc is proc:
                            self._kill_locked()
                            self._state = "complete"
                            self._code = ""
                            self._url = ""
                            self._user = gh_now.get("user") or ""
                            self._message = (
                                f"Inloggad på GitHub som {self._user} (git konfigurerat)."
                                if self._user else "Inloggad på GitHub (git konfigurerat)."
                            )
                else:
                    with self._lock:
                        if self._proc is proc:
                            self._kill_locked()
                            self._state = "error"
                            self._code = ""
                            self._url = ""
                            self._message = common.redact(tail.strip().splitlines()[-1][:200]) if tail.strip() else "GitHub-inloggningen avbröts."
            except Exception:
                with self._lock:
                    if self._proc is proc:
                        self._kill_locked()
                        self._state = "error"
                        self._message = "GitHub-inloggningen avbröts oväntat."

        threading.Thread(target=_monitor, daemon=True).start()
        return self.status()

