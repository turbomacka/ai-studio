"""The project layer: .ai/ with configuration, vision, requirements, goals and contracts, plus status reports."""
from __future__ import annotations

import json
import re
import shutil
import tempfile
import threading
from pathlib import Path

from . import gitx, sandbox
from .common import Fail, out, run, stamp, write_json
from .config import load_project, new_project_config
from .conductor import is_running, open_ledger, open_store, state_dir

AGENTS_BLOCK = """<!-- aistudio:begin -->
## AI Studio

This project is developed by an AI Studio team. AI Studio runs every check in an isolated sandbox and owns git.

- Product requirements: `.ai/requirements/` (protected). Vision: `.ai/VISION.md`. Decisions: `.ai/adr/`.
- Your task contract arrives in your prompt. Read the files it lists before you change anything.
- Never edit `.ai/`, `tests/golden/`, `AGENTS.md`, `CLAUDE.md` or any agent settings or instruction file.
- Money is integer öre or Decimal, never float. Use synthetic data only, never real personal or financial data.
- Report open questions as `BLOCKED: ...` lines and assumptions as `ASSUMPTION: ...` lines in your reply.
<!-- aistudio:end -->
"""

VISION_TEMPLATE = """# Vision

The product owner's answers from the setup interview go here: purpose, users, the most important flows,
non-goals, the quality level that counts as good enough, and the roadmap.
"""

REQUIREMENTS_TEMPLATE = """# Product requirements

Protected requirements. Agents may not weaken them. Each requirement has an id, a user-visible statement and,
for domain rules, a link to an authoritative source.
"""


def detect_prepare(root: Path) -> list:
    """Commands that install dependencies into the verification tree. They run before the checks."""
    if (root / "package.json").exists():
        if (root / "package-lock.json").exists():
            return ["npm ci --ignore-scripts --no-audit --no-fund"]
        if (root / "pnpm-lock.yaml").exists():
            return ["pnpm install --frozen-lockfile --ignore-scripts"]
        if (root / "yarn.lock").exists():
            return ["yarn install --frozen-lockfile --ignore-scripts"]
        return ["npm install --ignore-scripts --no-audit --no-fund"]
    reqs = [f for f in ("requirements.txt", "requirements-dev.txt") if (root / f).exists()]
    if reqs or (root / "pyproject.toml").exists():
        steps = ["python3 -m venv .venv"]
        steps += [f".venv/bin/python -m pip install -q -r {f}" for f in reqs]
        if not reqs:
            steps.append(".venv/bin/python -m pip install -q -e .")
        return [" && ".join(steps)]
    return []


def detect_verify(root: Path) -> list:
    if (root / "package.json").exists():
        try:
            scripts = json.loads((root / "package.json").read_text(encoding="utf-8")).get("scripts", {})
        except ValueError:
            scripts = {}
        cmds = []
        if "build" in scripts:
            cmds.append("npm run build")
        elif "typecheck" in scripts:
            cmds.append("npm run typecheck")
        if "test" in scripts:
            test_val = str(scripts.get("test") or "")
            if "no test specified" not in test_val.lower():
                cmds.append("npm test --silent")
        return cmds
    if (root / "pyproject.toml").exists() or (root / "setup.py").exists() or list(root.glob("*.py")) \
            or (root / "tests").is_dir():
        text = ""
        for f in ("pyproject.toml", "requirements.txt", "requirements-dev.txt", "setup.cfg"):
            if (root / f).exists():
                text += (root / f).read_text(encoding="utf-8", errors="replace")
        py = ".venv/bin/python" if detect_prepare(root) else "python3"
        if "pytest" in text:
            return [f"{py} -m pytest -q"]
        if (root / "tests").is_dir():
            # -t . needs tests/ to be a package; without __init__.py the start folder is the top level
            return [f"{py} -m unittest discover -q -s tests" + (" -t ." if (root / "tests" / "__init__.py").exists()
                                                                else "")]
        return [f"{py} -m unittest discover -q"]
    if (root / "index.html").is_file():
        return ['python3 -c "from pathlib import Path; assert Path(\'index.html\').is_file()"']
    return []


def inspect_folder(path: Path) -> dict:
    """Inspect a local folder and suggest AI Studio stack, prepare and verify settings."""
    root = Path(path).expanduser().resolve()
    if not root.is_dir():
        raise Fail(f"Mappen finns inte: {root}")
    is_git = (root / ".git").exists()
    existing_cfg = load_project(root)
    origin_url = ""
    if is_git:
        r = run(["git", *gitx.IDENTITY, "remote", "get-url", "origin"], cwd=root, timeout=10, env=gitx._env())
        if r.code == 0:
            origin_url = r.stdout.strip()
    from . import github
    gh_slug, _ = github._parse_github_remote(origin_url)
    prepare = detect_prepare(root)
    verify = detect_verify(root)
    if (root / "package.json").exists():
        stack = "node-ts" if (root / "tsconfig.json").exists() else "node"
    elif (root / "pyproject.toml").exists() or (root / "setup.py").exists() or list(root.glob("*.py")):
        stack = "python"
    elif (root / "index.html").is_file():
        stack = "web"
    else:
        stack = "other"
    has_web_ui = any(
        (root / rel).is_file()
        for rel in ("index.html", "public/index.html", "dist/index.html", "web/index.html", "demo/public/index.html")
    )
    return {
        "ok": True,
        "path": str(root),
        "name": (existing_cfg.get("name") if existing_cfg else "") or root.name,
        "is_git": is_git,
        "has_aistudio": bool(existing_cfg and existing_cfg.get("id")),
        "github_slug": gh_slug,
        "stack": stack,
        "prepare": prepare,
        "verify": verify,
        "prepare_network": bool(prepare),
        "has_web_ui": has_web_ui,
    }


_IMPORT_SKIP_DIRS = {
    ".git", "node_modules", ".venv", "venv", "__pycache__", ".mypy_cache", ".pytest_cache",
    "dist", "build", ".next", ".nuxt", ".aistudio-run",
}
_IMPORT_SKIP_FILES = (
    ".env", "**/.env", ".env.*", "**/.env.*", "*.pem", "**/*.pem", "*.key", "**/*.key",
)


def _copy_clean_tree(src: Path, dst: Path) -> None:
    """Copy a non-git folder into dst while excluding build artifacts, caches, and secret files."""
    from . import policy
    src_res = src.resolve()
    dst.mkdir(parents=True, exist_ok=True)
    for dirpath, dirnames, filenames in __import__("os").walk(src_res):
        dirnames[:] = [d for d in dirnames if d not in _IMPORT_SKIP_DIRS]
        rel_dir = Path(dirpath).relative_to(src_res)
        for fn in filenames:
            fp = Path(dirpath) / fn
            try:
                if fp.is_symlink() or not fp.is_file():
                    continue
                rel_posix = (rel_dir / fn).as_posix() if str(rel_dir) != "." else fn
                if policy.match(rel_posix, _IMPORT_SKIP_FILES):
                    continue
                target = dst / rel_dir / fn
                target.parent.mkdir(parents=True, exist_ok=True)
                shutil.copy2(fp, target)
            except OSError:
                continue


def import_project(*, source_kind: str, dest: Path, remote_url: str = "", source_path: Path | None = None,
                   name: str = "", prepare: list | None = None, verify: list | None = None,
                   prepare_network: bool = False, allow_local_remote: bool = False) -> dict:
    """Import an existing project from GitHub or from a local folder into a clean workspace directory."""
    from . import github, service
    dest = Path(dest).expanduser().resolve()
    if source_kind not in ("github", "local"):
        raise Fail("Ogiltig importkälla (välj 'github' eller 'local').")

    connected_github = False
    if source_kind == "github":
        clean_url = github._validate_remote_url(remote_url, allow_local_remote=allow_local_remote)
        if dest.exists():
            raise Fail(f"Målmappen finns redan: {dest}")
        dest.parent.mkdir(parents=True, exist_ok=True)
        gitx.git(["clone", clean_url, str(dest)], dest.parent, timeout=180)
        connected_github = True
        if not gitx.try_rev(dest, "HEAD"):
            # Empty GitHub repo: seed an initial README commit so AI Studio can lock a baseline.
            (dest / "README.md").write_text(f"# {name or dest.name}\n", encoding="utf-8")
            gitx.git(["add", "README.md"], dest)
            gitx.git(["commit", "-q", "-m", "initial commit"], dest)
    else:
        if source_path is None:
            raise Fail("Ange en lokal källmapp.")
        src = Path(source_path).expanduser().resolve()
        if not src.is_dir():
            raise Fail(f"Källmappen finns inte: {src}")
        # If source is already the target path (in-place inside Linux workspace), just init/open it.
        if src == dest:
            if not (dest / ".git").exists():
                gitx.git(["init", "-b", "main"], dest)
                gitx.git(["add", "-A"], dest)
                if gitx.status_paths(dest):
                    gitx.git(["commit", "-q", "-m", "initial commit"], dest)
            raw_origin = github._origin_url(dest)
            connected_github = bool(github._parse_github_remote(raw_origin)[0])
        else:
            if dest.exists():
                raise Fail(f"Målmappen finns redan: {dest}")
            dest.parent.mkdir(parents=True, exist_ok=True)
            if (src / ".git").exists() and gitx.try_rev(src, "HEAD"):
                # Clean git clone respects .gitignore so personal/ignored folders and node_modules never copy over.
                src_origin = github._origin_url(src)
                src_slug, _ = github._parse_github_remote(src_origin)
                gitx.git(["clone", str(src), str(dest)], dest.parent, timeout=180)
                if src_slug:
                    clean_gh = github._validate_remote_url(src_origin)
                    gitx.git(["remote", "set-url", "origin", clean_gh], dest)
                    connected_github = True
                else:
                    gitx.git_ok(["remote", "remove", "origin"], dest)
            else:
                _copy_clean_tree(src, dest)
                gitx.git(["init", "-b", "main"], dest)
                gitx.git(["add", "-A"], dest)
                if not gitx.status_paths(dest):
                    (dest / "README.md").write_text(f"# {name or dest.name}\n", encoding="utf-8")
                    gitx.git(["add", "README.md"], dest)
                gitx.git(["commit", "-q", "-m", "initial import"], dest)

    existing = load_project(dest)
    if existing is None or not existing.get("id"):
        init(
            dest,
            name=name or dest.name,
            verify=verify if verify is not None else detect_verify(dest),
            prepare=prepare if prepare is not None else detect_prepare(dest),
            prepare_network=bool(prepare_network),
            commit=True,
        )
    cfg = load_project(dest)
    try:
        service.register(dest)
    except Exception:
        pass
    return {
        "ok": True,
        "id": cfg["id"],
        "name": cfg["name"],
        "path": str(dest),
        "connected_github": connected_github,
        "needs_github_connect": not connected_github,
    }


def read_brief(path: Path) -> dict:
    """Read the product owner's project brief (.ai/VISION.md, .ai/requirements/REQ.md, critical patterns)."""
    root = Path(path).expanduser().resolve()
    cfg = load_project(root)
    if not cfg or not cfg.get("id"):
        raise Fail("Projektet saknar .ai/project.json.")
    integ = str(cfg.get("integration_branch") or "dev")
    ref = None
    if (root / ".git").exists():
        ref = gitx.try_rev(root, integ) or gitx.try_rev(root, "HEAD")

    def _read_text(rel: str) -> str:
        if ref:
            raw = gitx.show(root, ref, rel)
            if raw is not None:
                return raw.decode("utf-8", errors="replace")
        p = root / rel
        return p.read_text(encoding="utf-8", errors="replace") if p.is_file() else ""

    vision = _read_text(".ai/VISION.md")
    reqs = _read_text(".ai/requirements/REQ.md")
    if not reqs:
        # Collect any other user-authored requirement files besides the starter README.
        req_dir = root / ".ai" / "requirements"
        if req_dir.is_dir():
            extras = [p for p in sorted(req_dir.glob("*.md")) if p.name != "README.md"]
            if extras:
                reqs = "\n\n".join(p.read_text(encoding="utf-8", errors="replace").strip() for p in extras)
    crit = [str(x) for x in (cfg.get("critical") or []) if str(x).strip()]
    if ref:
        raw_cfg = gitx.show(root, ref, ".ai/project.json")
        if raw_cfg:
            try:
                parsed = json.loads(raw_cfg.decode("utf-8", errors="replace"))
                crit = [str(x) for x in (parsed.get("critical") or []) if str(x).strip()]
            except ValueError:
                pass
    baseline = ""
    st = open_store(cfg["id"])
    try:
        row = st.con.execute("SELECT value FROM meta WHERE key='trusted_baseline'").fetchone()
        baseline = str(row["value"])[:10] if row and row["value"] else ""
    finally:
        st.close()
    return {
        "ok": True,
        "vision": vision,
        "requirements": reqs,
        "critical": crit,
        "baseline": baseline,
        "running": is_running(cfg["id"]),
    }


def save_brief(path: Path, vision: str, requirements: str, critical: list[str] | None = None) -> dict:
    """Product-owner update of .ai/VISION.md, .ai/requirements/REQ.md and critical paths, locking a new trusted baseline."""
    root = Path(path).expanduser().resolve()
    cfg = load_project(root)
    if not cfg or not cfg.get("id"):
        raise Fail("Projektet saknar .ai/project.json.")
    if is_running(cfg["id"]):
        raise Fail("Stoppa teamet först innan du ändrar projektpärmen.")
    if not isinstance(vision, str) or len(vision) > 60000:
        raise Fail("Visionen är för lång (max 60 000 tecken).")
    if not isinstance(requirements, str) or len(requirements) > 60000:
        raise Fail("Kravtexten är för lång (max 60 000 tecken).")
    clean_crit = None
    if critical is not None:
        if not isinstance(critical, list) or len(critical) > 40:
            raise Fail("Ogiltig lista för känsliga filer (max 40 mönster).")
        clean_crit = []
        for item in critical:
            if not isinstance(item, str) or "\0" in item:
                raise Fail("Ogiltigt filmönster.")
            s = item.strip()
            if s and s not in clean_crit:
                clean_crit.append(s)

    integ = str(cfg.get("integration_branch") or "dev")
    if not (root / ".git").exists():
        (root / ".ai").mkdir(parents=True, exist_ok=True)
        (root / ".ai" / "VISION.md").write_text(vision.rstrip() + "\n", encoding="utf-8")
        (root / ".ai" / "requirements").mkdir(parents=True, exist_ok=True)
        if requirements.strip():
            (root / ".ai" / "requirements" / "REQ.md").write_text(requirements.rstrip() + "\n", encoding="utf-8")
        if clean_crit is not None:
            raw_cfg = json.loads((root / ".ai" / "project.json").read_text(encoding="utf-8"))
            raw_cfg["critical"] = clean_crit
            write_json(root / ".ai" / "project.json", raw_cfg)
        return read_brief(root)

    target_branch = integ if gitx.branch_exists(root, integ) else gitx.git(["rev-parse", "--abbrev-ref", "HEAD"], root).strip()
    tip = gitx.rev(root, target_branch)
    sdir = state_dir(cfg["id"])
    work = sdir / "tmp" / "brief-edit"
    if work.exists():
        gitx.remove_worktree(root, work)
    gitx.add_detached(root, work, tip)
    try:
        (work / ".ai").mkdir(parents=True, exist_ok=True)
        (work / ".ai" / "VISION.md").write_text(vision.rstrip() + "\n", encoding="utf-8")
        (work / ".ai" / "requirements").mkdir(parents=True, exist_ok=True)
        req_file = work / ".ai" / "requirements" / "REQ.md"
        if requirements.strip():
            req_file.write_text(requirements.rstrip() + "\n", encoding="utf-8")
        elif req_file.exists():
            req_file.write_text("", encoding="utf-8")
        if clean_crit is not None and (work / ".ai" / "project.json").is_file():
            raw_cfg = json.loads((work / ".ai" / "project.json").read_text(encoding="utf-8"))
            raw_cfg["critical"] = clean_crit
            write_json(work / ".ai" / "project.json", raw_cfg)
        gitx.git(["add", "--", ".ai/VISION.md", ".ai/requirements", ".ai/project.json"], work)
        if not gitx.status_paths(work):
            return read_brief(root)
        gitx.git(["commit", "-q", "-m", "product owner updated vision and requirements"], work)
        new_sha = gitx.rev(work, "HEAD")
    finally:
        gitx.remove_worktree(root, work)

    reason = gitx.advance_branch(root, target_branch, new_sha, tip)
    if reason:
        raise Fail(f"Kunde inte uppdatera {target_branch}: {reason}")

    st = open_store(cfg["id"])
    try:
        st.con.execute("INSERT OR REPLACE INTO meta VALUES('trusted_baseline', ?)", (new_sha,))
        st.event("trust_baseline", commit=new_sha, reason="product owner updated project brief in Web UI")
    finally:
        st.close()
    return read_brief(root)


_CFG_LOCK = threading.Lock()


def set_reviewers(path: Path, reviewers: int) -> dict:
    """Product-owner update of review.reviewers (1 or 2) in .ai/project.json with new trusted baseline."""
    if type(reviewers) is not int or reviewers not in (1, 2):
        raise Fail("reviewers måste vara 1 eller 2.")
    root = Path(path).expanduser().resolve()
    cfg = load_project(root)
    if not cfg or not cfg.get("id"):
        raise Fail("Projektet saknar .ai/project.json.")
    if is_running(cfg["id"]):
        raise Fail("Stoppa teamet först innan du ändrar granskningsinställningen.")

    with _CFG_LOCK:
        integ = str(cfg.get("integration_branch") or "dev")
        if not (root / ".git").exists():
            raw_cfg = json.loads((root / ".ai" / "project.json").read_text(encoding="utf-8"))
            raw_cfg.setdefault("review", {})["reviewers"] = reviewers
            write_json(root / ".ai" / "project.json", raw_cfg)
            return {"ok": True, "reviewers": reviewers, "baseline": ""}

        target_branch = integ if gitx.branch_exists(root, integ) else gitx.git(["rev-parse", "--abbrev-ref", "HEAD"], root).strip()
        tip = gitx.rev(root, target_branch)
        sdir = state_dir(cfg["id"])
        tmp_parent = sdir / "tmp"
        tmp_parent.mkdir(parents=True, exist_ok=True)
        with tempfile.TemporaryDirectory(prefix="review-cfg-", dir=tmp_parent) as td:
            work = Path(td) / "wt"
            gitx.add_detached(root, work, tip)
            try:
                cfg_file = work / ".ai" / "project.json"
                raw_cfg = json.loads(cfg_file.read_text(encoding="utf-8"))
                rev_cfg = raw_cfg.setdefault("review", {})
                if not isinstance(rev_cfg, dict):
                    rev_cfg = {}
                    raw_cfg["review"] = rev_cfg
                rev_cfg["reviewers"] = reviewers
                write_json(cfg_file, raw_cfg)
                gitx.git(["add", "--", ".ai/project.json"], work)
                if not gitx.status_paths(work):
                    return {"ok": True, "reviewers": reviewers, "baseline": tip[:10]}
                gitx.git(["commit", "-q", "-m", f"product owner set review.reviewers={reviewers}"], work)
                new_sha = gitx.rev(work, "HEAD")
            finally:
                gitx.remove_worktree(root, work)

        reason = gitx.advance_branch(root, target_branch, new_sha, tip)
        if reason:
            raise Fail(f"Kunde inte uppdatera {target_branch}: {reason}")
        st = open_store(cfg["id"])
        try:
            st.con.execute("INSERT OR REPLACE INTO meta VALUES('trusted_baseline', ?)", (new_sha,))
            st.event("trust_baseline", commit=new_sha, reason=f"product owner set review.reviewers={reviewers}")
        finally:
            st.close()
        return {"ok": True, "reviewers": reviewers, "baseline": new_sha[:10]}


def init(path: Path, name: str = "", verify=None, critical=None, flows=None, commit: bool = True,
         prepare=None, prepare_network: bool = False) -> dict:
    """Add the project layer. Never overwrites a file; appends a marked block to an existing AGENTS.md."""
    root = gitx.toplevel(path)
    if not gitx.try_rev(root, "HEAD"):
        raise Fail(f"{root} has no commits yet; commit your project first")
    report = []
    ai = root / ".ai"
    cfg = load_project(root)
    if cfg is None:
        cfg = new_project_config(name or root.name, verify if verify is not None else detect_verify(root),
                                 critical or [], flows or [],
                                 prepare=prepare if prepare is not None else detect_prepare(root),
                                 prepare_network=prepare_network)
        write_json(ai / "project.json", cfg)
        report.append("created .ai/project.json")
        if not cfg["verify"]:
            report.append("WARNING: no verification command was found; add one to .ai/project.json, commit, "
                          "then run: aistudio trust")
        if cfg["prepare"] and not cfg["prepare_network"]:
            report.append("NOTE: dependencies are installed by: " + "; ".join(cfg["prepare"]) +
                          ". Without network in that step they must already be reachable offline. "
                          "Allow network for the prepare step with: aistudio init --prepare-network (decision D7)")
    else:
        report.append(".ai/project.json exists, kept")
    for rel, text in ((".ai/VISION.md", VISION_TEMPLATE), (".ai/requirements/README.md", REQUIREMENTS_TEMPLATE),
                      (".ai/goals/.gitkeep", ""), (".ai/contracts/.gitkeep", ""), (".ai/adr/.gitkeep", ""),
                      (".ai/domain/.gitkeep", "")):
        f = root / rel
        if not f.exists():
            f.parent.mkdir(parents=True, exist_ok=True)
            f.write_text(text, encoding="utf-8")
            report.append(f"created {rel}")
    agents = root / "AGENTS.md"
    if not agents.exists():
        agents.write_text(f"# {cfg['name']}\n\n{AGENTS_BLOCK}", encoding="utf-8")
        report.append("created AGENTS.md")
    elif "aistudio:begin" not in agents.read_text(encoding="utf-8", errors="replace"):
        with agents.open("a", encoding="utf-8") as f:
            f.write("\n" + AGENTS_BLOCK)
        report.append("appended the AI Studio block to AGENTS.md")
    claude_md = root / "CLAUDE.md"
    if not claude_md.exists():
        claude_md.write_text("@AGENTS.md\n", encoding="utf-8")
        report.append("created CLAUDE.md")
    elif "@AGENTS.md" not in claude_md.read_text(encoding="utf-8", errors="replace"):
        claude_md.write_text("@AGENTS.md\n\n" + claude_md.read_text(encoding="utf-8"), encoding="utf-8")
        report.append("added @AGENTS.md to the top of CLAUDE.md")
    exclude = Path(gitx.git(["rev-parse", "--git-common-dir"], root).strip())
    exclude = (exclude if exclude.is_absolute() else root / exclude) / "info" / "exclude"
    exclude.parent.mkdir(parents=True, exist_ok=True)
    text = exclude.read_text(encoding="utf-8") if exclude.exists() else ""
    if ".aistudio-run/" not in text:
        exclude.write_text(text + ("\n" if text and not text.endswith("\n") else "") + ".aistudio-run/\n",
                           encoding="utf-8")
    store = open_store(cfg["id"])
    if commit:
        paths = [p for p in (".ai", "AGENTS.md", "CLAUDE.md") if (root / p).exists()]
        gitx.git(["add", "--", *paths], root)
        if gitx.git(["diff", "--cached", "--name-only"], root).strip():
            gitx.git(["commit", "-q", "-m", "Add the AI Studio project layer"], root)
            report.append("committed the project layer")
        head = gitx.rev(root, "HEAD")
        r = store.con.execute("SELECT value FROM meta WHERE key='trusted_baseline'").fetchone()
        if not r:
            store.con.execute("INSERT INTO meta VALUES('trusted_baseline', ?)", (head,))
            store.event("trust_baseline", commit=head, reason="set by aistudio init")
            report.append(f"trusted baseline: {head[:10]}")
        integ = cfg.get("integration_branch", "dev")
        if not gitx.branch_exists(root, integ):
            gitx.git(["branch", integ, head], root)
            report.append(f"created branch {integ}")
    return {"root": str(root), "id": cfg["id"], "report": report}


def add_goal(path: Path, text: str, review_plan: bool = False) -> str:
    root = gitx.toplevel(path)
    cfg = load_project(root)
    if not cfg:
        raise Fail("no project layer (run: aistudio init)")
    data = {"review_plan": True} if review_plan else {}
    return open_store(cfg["id"]).goal_add(text.strip(), data=data)


class GoalConflictError(Fail):
    """Raised when a goal/question state transition conflicts with its current state (HTTP 409)."""


def park_goal(path: Path, gid: str, reason: str = "") -> dict:
    """Atomically park a queued/blocked/paused goal and close its open non-release questions."""
    root = path.expanduser().resolve()
    cfg = load_project(root)
    if not cfg:
        root = gitx.toplevel(root)
        cfg = load_project(root)
    if not cfg:
        raise Fail("no project layer (run: aistudio init)")
    store = open_store(cfg["id"])
    try:
        ok, status_or_reason, closed_qids = store.goal_park(gid, reason=reason)
        if not ok:
            if status_or_reason == "not_found":
                raise Fail(f"no goal {gid}")
            raise GoalConflictError(
                f"Mål {gid} kan inte parkeras i läget '{status_or_reason}' "
                "(endast köade, blockerade eller pausade mål kan parkeras)."
            )
        return {"ok": True, "goal_id": gid, "status": "parked", "closed_questions": closed_qids}
    finally:
        store.close()


def unpark_goal(path: Path, gid: str) -> dict:
    """Atomically unpark a parked goal back to queued/active."""
    root = path.expanduser().resolve()
    cfg = load_project(root)
    if not cfg:
        root = gitx.toplevel(root)
        cfg = load_project(root)
    if not cfg:
        raise Fail("no project layer (run: aistudio init)")
    store = open_store(cfg["id"])
    try:
        ok, status_or_reason = store.goal_unpark(gid)
        if not ok:
            if status_or_reason == "not_found":
                raise Fail(f"no goal {gid}")
            raise GoalConflictError(
                f"Mål {gid} är inte parkerat (aktuellt läge: '{status_or_reason}')."
            )
        return {"ok": True, "goal_id": gid, "status": status_or_reason}
    finally:
        store.close()


def add_task_note(path: Path, tid: str, note: str, unblock: bool = False) -> dict:
    """Attach a product owner guidance note to a task (injected into the builder's next prompt)."""
    clean = (note or "").strip()
    if not clean:
        raise Fail("note cannot be empty")
    root = path.expanduser().resolve()
    cfg = load_project(root)
    if not cfg:
        root = gitx.toplevel(root)
        cfg = load_project(root)
    if not cfg:
        raise Fail("no project layer (run: aistudio init)")
    store = open_store(cfg["id"])
    try:
        t = store.task(tid)
        if not t:
            raise Fail(f"no task {tid}")
        data = dict(t.get("data") or {})
        notes = list(data.get("owner_notes") or [])
        entry = {"at": stamp(), "text": clean[:1000]}
        notes.append(entry)
        data["owner_notes"] = notes[-20:]
        upd = {"data": data}
        if unblock and t["status"] == "blocked":
            upd["status"] = "doing"
            upd["reason"] = ""
            if int(t.get("attempts") or 0) > 0:
                upd["attempts"] = max(0, int(t["attempts"]) - 1)
        store.task_update(tid, **upd)
        store.event("owner_note", t["goal"], tid, note=clean[:200], unblocked=bool(unblock and t["status"] == "blocked"))
        return store.task(tid)
    finally:
        store.close()


def answer(path: Path, qid: str, text: str | None, accept: bool, apply_release: bool = False) -> str:
    root = gitx.toplevel(path)
    cfg = load_project(root)
    if not cfg:
        raise Fail("no project layer (run: aistudio init)")
    store = open_store(cfg["id"])
    q = next((x for x in store.questions(None) if x["id"] == qid), None)
    if not q:
        raise Fail(f"no question {qid}")
    ans = q["recommendation"] if accept else (text or "")
    target_status = "dismissed" if (q["kind"] in ("ideation", "audit", "plan_approval") and not accept) else "answered"
    final_ans = (ans or ("plan rejected" if q["kind"] == "plan_approval" else "dismissed")) if target_status == "dismissed" else ans
    if not store.question_answer_open(qid, final_ans, status=target_status):
        cur_q = next((x for x in store.questions(None) if x["id"] == qid), None)
        raise GoalConflictError(f"{qid} är redan stängd ({(cur_q or q).get('status')}).")
    if q["kind"] == "budget" and accept and q.get("task"):
        store.budget_raise("goal", q["goal"], calls=20)
        store.budget_raise("task", q["task"], calls=10)
        store.event("budget_raised", q["goal"], q["task"], by="product owner", question=qid)
        store.task_update(q["task"], status="doing", reason="")
    elif q["kind"] in ("ideation", "audit"):
        if accept:
            body = q.get("body") or {}
            goal_text = str(body.get("goal_text") or body.get("fix_goal") or q["recommendation"] or "").strip()
            if not goal_text:
                raise Fail(f"{qid} has no goal text to queue")
            gid = store.goal_add(goal_text, {f"from_{q['kind']}": qid})
            store.event(f"{q['kind']}_accepted", gid, question=qid, title=body.get("title"))
            return f"{qid} accepted -> {gid} queued"
        store.event(f"{q['kind']}_dismissed", question=qid, reason="rejected by product owner")
        return f"{qid} dismissed"
    elif q["kind"] == "plan_approval" and q.get("goal"):
        g = store.goal(q["goal"])
        if g and g.get("status") != "parked":
            gdata = dict(g.get("data") or {})
            if accept:
                gdata["plan_approved"] = True
                store.goal_update(q["goal"], status="active", data=gdata)
                store.event("plan_approved", q["goal"], by="product owner", question=qid)
                return f"{qid} accepted -> {q['goal']} plan approved"
            store.goal_update(q["goal"], status="blocked")
            store.event("plan_rejected", q["goal"], by="product owner", question=qid)
            return f"{qid} dismissed -> {q['goal']} paused"
    elif q["kind"] == "release" and accept and q.get("goal"):
        g = store.goal(q["goal"])
        if g and g["status"] == "verified":
            store.goal_update(q["goal"], status="release_approved")
            store.event("release_approved", q["goal"], by="product owner", question=qid)
            if apply_release:
                if is_running(cfg["id"]):
                    return f"{qid} accepted -> {q['goal']} release approved (active run will publish to {cfg.get('release_branch', 'main')})"
                from .conductor import Conductor
                res = Conductor(root).apply_approved_releases()
                done = next((r for r in res if r["goal"] == q["goal"]), None)
                if done and done["status"] == "done":
                    return f"{qid} accepted -> {q['goal']} released to {done['branch']} ({done['commit']})"
                if done:
                    return f"{qid} accepted -> {q['goal']} release status: {done['status']}"
    elif q.get("task") and q["kind"] in ("domain", "replan"):
        if q["kind"] == "replan" and accept and q.get("goal"):
            g = store.goal(q["goal"])
            if g:
                gdata = dict(g.get("data") or {})
                gdata["extra_replans"] = int(gdata.get("extra_replans") or 0) + 1
                store.goal_update(q["goal"], data=gdata)
                store.event("replan_granted", q["goal"], q.get("task"), by="product owner", question=qid,
                            extra_replans=gdata["extra_replans"])
        t = store.task(q["task"])
        if t and t["status"] in ("blocked", "budget"):
            upd = {"status": "doing", "reason": ""}
            if q["kind"] == "domain" and int(t.get("attempts") or 0) > 0:
                upd["attempts"] = max(0, int(t["attempts"]) - 1)
            store.task_update(q["task"], **upd)
    elif q["kind"] == "defects" and accept and q.get("goal"):
        g = store.goal(q["goal"])
        if g:
            gdata = dict(g.get("data") or {})
            gdata["extra_replans"] = int(gdata.get("extra_replans") or 0) + 1
            store.goal_update(q["goal"], data=gdata)
            store.event("replan_granted", q["goal"], by="product owner", question=qid,
                        extra_replans=gdata["extra_replans"])
    if q.get("goal"):
        g = store.goal(q["goal"])
        if g and g["status"] == "blocked":
            store.goal_update(q["goal"], status="active" if g.get("trusted_ref") else "queued")
    return f"{qid} answered"


def status(path: Path, as_json: bool = False) -> dict:
    root = gitx.toplevel(path)
    cfg = load_project(root)
    if not cfg:
        raise Fail("no project layer (run: aistudio init)")
    store, ledger = open_store(cfg["id"]), open_ledger()
    sdir = state_dir(cfg["id"])
    goals = store.goals()
    tasks = store.tasks()
    qs = store.questions("open")
    incidents = store.incidents()
    running = is_running(cfg["id"])
    blocking = []
    backend, detail = sandbox.detect()
    if backend == "none":
        blocking.append(f"no check sandbox: {detail}")
    for a in ("claude", "codex", "gemini"):
        cap = ledger.capability(a)
        if not cap:
            blocking.append(f"{a}: not checked yet (run: aistudio smoke)")
        elif not cap.get("unattended"):
            blocking.append(f"{a}: not cleared for unattended use ({cap.get('auth')})")
    parked_goal_ids = {g["id"] for g in goals if g.get("status") == "parked"}
    blocking += [
        f"{t['id']} {t['status']}: {t['reason']}"
        for t in tasks
        if t["status"] in ("blocked", "budget") and t.get("goal") not in parked_goal_ids
    ]
    blocking += [f"{q['id']} waits for you: {(q['body'] or {}).get('description', '')}" for q in qs]
    data = {"project": cfg["name"], "root": str(root), "running": running,
            "goals": [{k: g[k] for k in ("id", "title", "status", "replans")} for g in goals],
            "tasks": [{k: t[k] for k in ("id", "goal", "title", "status", "stage", "tier", "tier_final", "attempts",
                                         "rounds", "reason")} for t in tasks],
            "questions": [{"id": q["id"], "kind": q["kind"], "description": (q["body"] or {}).get("description"),
                           "recommendation": q["recommendation"]} for q in qs],
            "incidents": len(incidents), "blocking": blocking}
    if as_json:
        out(json.dumps(data, indent=2, ensure_ascii=False))
        return data
    out(f"{cfg['name']}  ({'running' if running else 'not running'})")
    for g in goals:
        out(f"  {g['id']} {g['status']:<8} {g['title'][:70]}")
        for t in [t for t in tasks if t["goal"] == g["id"]]:
            out(f"      {t['id']} {t['status']:<8} {t['stage'] or '':<9} {(t['tier_final'] or t['tier'] or ''):<12} "
                f"{t['title'][:50]}")
    if blocking:
        out("Blocking:")
        for b in blocking:
            out(f"  - {b}")
    out(f"Security incidents recorded: {len(incidents)}")
    return data


WEB_HINT_RX = re.compile(
    r"(?i)\b(web|webb|html|canvas|css|spel|game|ui|frontend|dashboard|hemsida|sida|breakout|tetris|snake|arcade|browser)\b"
)

_SANDBOX_NEGATION_RX = re.compile(
    r"(?i)\b(inte|ej|aldrig|utan|inget|inga|förbjud\w*|undvik\w*|never|no|not|without|don't|do not|avoid|forbid\w*)\b"
)
_SANDBOX_CHECKS = (
    (
        "docker_in_sandbox",
        re.compile(r"(?i)\b(docker\s+compose|docker-compose|docker\s+run|podman\s+run|docker\s+build)\b"),
        "Krav nämner Docker/Podman i körningen",
        "AI Studios byggagenter saknar skal och Docker-socket, och kontrollsandlådan kör inte Docker-in-Docker. Formulera om kravet till lokala tester eller `product_check.ui`.",
    ),
    (
        "live_network_in_tests",
        re.compile(r"(?i)(live[\s-]+(?:api|anrop|nät)|riktiga\s+anrop\s+mot|internetåtkomst\s+i\s+test|kräver\s+nätverk\s+i\s+test|call\s+live\s+api)"),
        "Krav antyder live-nätverk i automatiserade tester",
        "Kontrollsandlådan körs alltid helt offline (`--network none`). Använd deterministiska testdubbletter/fixtures i `verify`.",
    ),
    (
        "committed_runtime_evidence",
        re.compile(r"(?i)(committ\w*\s+(?:skärmdump\w*|bevisfil\w*|körutfall|loggfil\w*)|evidence/[\w/.-]+|körprotokoll\w*.*(?:körutfall|bevis)|checka\s+in\s+(?:skärmdump\w*|bevis))"),
        "Krav antyder handincheckade körbevis/skärmdumpar i git",
        "Sandlådan kastar sin temporära arbetsmapp efter varje körning — byggagenter kan inte själva köra appen och committa körbevis i git. Låt produktkontrollen verifiera körningen i stället.",
    ),
)


def sandbox_compatibility_warnings(root: Path, ref: str | None = None) -> list[dict]:
    """Read-only, negation-aware heuristic check of .ai/VISION.md and .ai/requirements/*.md."""
    sources: list[tuple[str, str]] = []
    if ref and (root / ".git").exists():
        paths = [
            p for p in gitx.ls_tree(root, ref)
            if p == ".ai/VISION.md" or (p.startswith(".ai/requirements/") and p.endswith(".md"))
        ]
        for rel in sorted(paths):
            raw = gitx.show(root, ref, rel)
            if raw is not None:
                sources.append((rel, raw.decode("utf-8", errors="replace")))
    else:
        vis = root / ".ai" / "VISION.md"
        if vis.is_file():
            sources.append((".ai/VISION.md", vis.read_text(encoding="utf-8", errors="replace")))
        rdir = root / ".ai" / "requirements"
        if rdir.is_dir():
            for p in sorted(rdir.glob("*.md")):
                sources.append((f".ai/requirements/{p.name}", p.read_text(encoding="utf-8", errors="replace")))

    warnings: list[dict] = []
    seen_codes: set[tuple[str, str]] = set()
    for rel, text in sources:
        for lineno, line in enumerate(text.splitlines(), start=1):
            stripped = line.strip()
            if not stripped or _SANDBOX_NEGATION_RX.search(stripped):
                continue
            for code, rx, label, detail in _SANDBOX_CHECKS:
                if (code, rel) in seen_codes:
                    continue
                if rx.search(stripped):
                    seen_codes.add((code, rel))
                    warnings.append({
                        "code": code,
                        "file": rel,
                        "line": lineno,
                        "label": f"Sandlådevarning ({rel}:{lineno}): {label}",
                        "detail": detail,
                    })
                    if len(warnings) >= 6:
                        return warnings
    return warnings


def _ui_image_ready(build_if_missing: bool) -> tuple:
    """(ready, detail): checks for localhost/aistudio-check-ui:0.1 and optionally builds it."""
    from .install import engine_folder
    cf = engine_folder() / "containers" / "check-ui.Containerfile"
    for rt in ("podman", "docker"):
        if shutil.which(rt) and run([rt, "info"], timeout=30).code == 0:
            if run([rt, "image", "inspect", sandbox.UI_CONTAINER_IMAGE], timeout=30).code == 0:
                return True, f"{rt}: {sandbox.UI_CONTAINER_IMAGE} present"
            if not build_if_missing:
                return False, f"{rt}: {sandbox.UI_CONTAINER_IMAGE} not built yet"
            if not cf.is_file():
                return False, f"missing {cf}"
            out(f"Building UI check image {sandbox.UI_CONTAINER_IMAGE} via {rt} (first time only)...")
            r = run([rt, "build", "-t", sandbox.UI_CONTAINER_IMAGE, "-f", str(cf), str(cf.parent)], timeout=1800)
            if r.code == 0:
                return True, f"{rt}: built {sandbox.UI_CONTAINER_IMAGE}"
            return False, f"{rt} build failed: {(r.stderr or r.stdout)[-300:]}"
    return False, "no container runtime (podman/docker) available for UI check image"


def spark(path: Path, prompt: str, stack: str = "auto", ui: bool = False, name: str = "",
          prepare_network: bool = False, build_ui_image: bool = True) -> dict:
    """Create a brand-new project repository from a single prompt, lock trusted baseline, and queue G-001."""
    prompt = (prompt or "").strip()
    if not prompt:
        raise Fail("spark requires a non-empty prompt describing what to build")
    root = Path(path).expanduser().resolve()
    if root.exists() and any(root.iterdir()):
        raise Fail(f"{root} already exists and is not empty (use 'aistudio evolve' for an existing project)")
    chosen_stack = stack if stack in ("web", "python") else ("web" if (ui or WEB_HINT_RX.search(prompt)) else "python")
    proj_name = (name or root.name).strip() or "App"
    root.mkdir(parents=True, exist_ok=True)
    report = []

    if chosen_stack == "web":
        (root / "src").mkdir(parents=True, exist_ok=True)
        (root / "tests").mkdir(parents=True, exist_ok=True)
        (root / "index.html").write_text(
            f'<!doctype html>\n<html lang="sv">\n<head>\n  <meta charset="utf-8" />\n'
            f'  <meta name="viewport" content="width=device-width, initial-scale=1" />\n'
            f'  <title>{proj_name}</title>\n  <link rel="stylesheet" href="./src/styles.css" />\n</head>\n'
            f'<body>\n  <main id="app"><h1>{proj_name}</h1></main>\n'
            f'  <script type="module" src="./src/main.js"></script>\n</body>\n</html>\n',
            encoding="utf-8",
        )
        (root / "src" / "styles.css").write_text(
            "*, *::before, *::after { box-sizing: border-box; }\n"
            "body { margin: 0; font-family: system-ui, -apple-system, sans-serif; font-variant-numeric: tabular-nums; }\n",
            encoding="utf-8",
        )
        (root / "src" / "app.js").write_text(
            "export function createAppState() {\n  return { ready: true, version: 1 };\n}\n",
            encoding="utf-8",
        )
        (root / "src" / "main.js").write_text(
            'import { createAppState } from "./app.js";\nwindow.__appState = createAppState();\n',
            encoding="utf-8",
        )
        (root / "tests" / "app.test.mjs").write_text(
            'import test from "node:test";\nimport assert from "node:assert/strict";\n'
            'import { createAppState } from "../src/app.js";\n\n'
            'test("initial app state is ready", () => {\n  assert.equal(createAppState().ready, true);\n});\n',
            encoding="utf-8",
        )
        verify = ["node --test tests/*.test.mjs"]
        req_lines = [
            "# Produktkrav",
            "",
            f"- R1 Leverera huvudfunktionen enligt målet: {prompt}",
            "- R2 All kärnlogik ligger i testbara ES-moduler under `src/` med automatiserade enhetstester i `tests/`.",
            "- R3 Fungerar rent i både datorvy (`1440x900`) och mobilvy (`390x844`) utan horisontell overflow eller konsolfel.",
            "- R4 Inga externa nätverksanrop i runtime; allt fungerar lokalt i webbläsaren.",
        ]
    else:
        (root / "app").mkdir(parents=True, exist_ok=True)
        (root / "tests").mkdir(parents=True, exist_ok=True)
        (root / "app" / "__init__.py").write_text("", encoding="utf-8")
        (root / "app" / "core.py").write_text('def status() -> dict:\n    return {"ready": True}\n', encoding="utf-8")
        (root / "tests" / "__init__.py").write_text("", encoding="utf-8")
        (root / "tests" / "test_core.py").write_text(
            'import unittest\nfrom app.core import status\n\n\nclass CoreTest(unittest.TestCase):\n'
            '    def test_status(self):\n        self.assertTrue(status()["ready"])\n',
            encoding="utf-8",
        )
        verify = ["python3 -m unittest discover -s tests -t . -q"]
        req_lines = [
            "# Produktkrav",
            "",
            f"- R1 Leverera huvudfunktionen enligt målet: {prompt}",
            "- R2 Kärnlogiken ligger under `app/` med automatiserade tester under `tests/`.",
            "- R3 Tydlig felhantering och deterministiskt beteende utan externa hårdkodade hemligheter.",
        ]

    (root / "README.md").write_text(f"# {proj_name}\n\n{prompt}\n", encoding="utf-8")
    gitx.git(["init", "-q", "-b", "main"], root)
    gitx.git(["add", "-A"], root)
    gitx.git(["commit", "-q", "-m", f"Initial {chosen_stack} starter for {proj_name}"], root)
    report.append(f"created {chosen_stack} starter in {root}")

    (root / ".ai" / "requirements").mkdir(parents=True, exist_ok=True)
    (root / ".ai" / "VISION.md").write_text(
        f"# Vision — {proj_name}\n\n{prompt}\n\n"
        "Mål: enkel att komma igång med, stilren och vältestad.\n",
        encoding="utf-8",
    )
    (root / ".ai" / "requirements" / "REQ.md").write_text("\n".join(req_lines) + "\n", encoding="utf-8")

    init_res = init(root, name=proj_name, verify=verify, prepare_network=prepare_network)
    report.extend(init_res["report"])

    ui_enabled = False
    if chosen_stack == "web":
        ready, detail = _ui_image_ready(build_if_missing=ui and build_ui_image)
        if ui or ready:
            ui_enabled = True
            pcfg = load_project(root)
            pcfg["check_image"] = sandbox.UI_CONTAINER_IMAGE
            pcfg["product_check"] = {
                "ui": {
                    "start": "python3 -m http.server 4173 --bind 127.0.0.1",
                    "url": "http://127.0.0.1:4173",
                    "routes": ["/"],
                    "ready_timeout": 15,
                    "wait_ms": 500,
                }
            }
            write_json(root / ".ai" / "project.json", pcfg)
            gitx.git(["add", "--", ".ai/project.json"], root)
            gitx.git(["commit", "-q", "-m", "Enable Playwright UI product verification"], root)
            head = gitx.rev(root, "HEAD")
            gitx.git(["branch", "-f", pcfg.get("integration_branch", "dev"), head], root)
            store = open_store(pcfg["id"])
            store.con.execute("INSERT OR REPLACE INTO meta VALUES('trusted_baseline', ?)", (head,))
            store.event("trust_baseline", commit=head, reason="spark UI verification config")
            report.append(f"enabled Playwright UI verification ({detail})")
        else:
            report.append(f"Playwright UI image not yet built ({detail}); pass --ui to auto-build it")

    gid = add_goal(root, prompt)
    report.append(f"queued {gid}")
    return {"root": str(root), "id": init_res["id"], "stack": chosen_stack, "ui": ui_enabled,
            "goal": gid, "report": report}


def digest(path: Path) -> str:
    root = gitx.toplevel(path)
    cfg = load_project(root)
    store = open_store(cfg["id"])
    goals = store.goals()
    done = [g for g in goals if g["status"] == "done"]
    active = [g for g in goals if g["status"] == "active"]
    lines = [f"{cfg['name']}, {stamp()[:10]}"]
    for g in done[-3:]:
        lines.append(f"{'Klart':<15}{g['id']} {g['title'][:60]}")
    for g in active:
        ts = store.tasks(g["id"])
        lines.append(f"{'Pågår':<15}{g['id']} {g['title'][:50]}, {sum(t['status'] == 'done' for t in ts)} av "
                     f"{len(ts)} uppgifter klara")
    for e in store.events("assumption")[-3:]:
        lines.append(f"{'Antagande':<15}{(e['data'] or {}).get('text') or (e['data'] or {}).get('applied')}")
    qs = store.questions("open")
    lines.append(f"{'Väntar på dig':<15}" + (", ".join(q["id"] for q in qs) if qs else "Inget"))
    pauses = store.events("quota_pause")
    lines.append(f"{'Kvot':<15}{len(pauses)} pauser")
    lines.append(f"{'Incidenter':<15}{len(store.incidents())}")
    text = "\n".join(lines)
    out(text)
    return text
