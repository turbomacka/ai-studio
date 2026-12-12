"""Security policy: protected paths, denied files, contract locks, secret checks and risk classification."""
from __future__ import annotations

import ast
import os
import re
import shutil
from functools import lru_cache
from pathlib import Path

from . import gitx
from .common import secret_hits, sha256_bytes

TIERS = ("economy", "professional", "critical")

# Paths only the conductor writes. Agents get them read-only, and every change is restored.
PROTECTED = [".ai/**", "AGENTS.md", "CLAUDE.md", "tests/golden/**", ".github/**", "**/.github/**"]

# Instruction and settings files that change how an agent CLI behaves. Never accepted from an agent run,
# wherever they appear in the tree (Codex reads AGENTS.override.md before AGENTS.md, Claude reads
# CLAUDE.local.md and .claude/settings.local.json, MCP servers come from .mcp.json, and so on).
DENIED = [
    "**/AGENTS.override.md", "**/CLAUDE.local.md", "**/GEMINI.md", "**/.claude/**", "**/.mcp.json",
    "**/.codex/**", "**/.gemini/**", "**/.agents/**", "**/.agent/**", "**/TEAM_GUIDE.md", "**/.agents.md",
    "**/.cursorrules", "**/.cursor/**", "**/.github/copilot-instructions.md", "**/.husky/**", "**/.git",
    "**/.git/**", "**/.gitmodules", ".aistudio-run/**",
]
# Nested copies of the root instruction files.
NESTED_INSTRUCTIONS = ["**/AGENTS.md", "**/CLAUDE.md"]

TEST_CONFIG = ["**/conftest.py", "**/pytest.ini", "tox.ini", "**/tests/__init__.py", "**/test/__init__.py",
               "**/sitecustomize.py", "**/usercustomize.py", "**/jest.config.*", "**/vitest.config.*",
               "**/playwright.config.*", "**/karma.conf.*", "**/.mocharc*", "**/setup.cfg"]
DEPENDENCY_FILES = ["**/requirements*.txt", "**/pyproject.toml", "**/poetry.lock", "**/uv.lock", "**/Pipfile*",
                    "**/setup.py", "**/package.json", "**/package-lock.json", "**/pnpm-lock.yaml", "**/yarn.lock",
                    "**/go.mod", "**/go.sum", "**/Cargo.toml", "**/Cargo.lock", "**/Gemfile*", "**/*.csproj"]
MIGRATIONS = ["**/migrations/**", "**/alembic/**", "**/*.sql", "**/schema.prisma"]
SECURITY = ["**/auth/**", "**/security/**", "**/*crypt*", "**/*permission*", "**/*secret*",
            "**/.github/workflows/**", "**/Dockerfile*", "**/*.sh"]
DOCS = ["**/*.md", "**/*.txt", "**/*.rst", "docs/**", "LICENSE*", "**/*.css"]
SOURCE_EXT = {".py", ".js", ".mjs", ".cjs", ".ts", ".tsx", ".jsx"}
MAX_FILE_KB = 1024


@lru_cache(maxsize=512)
def _rx(pattern: str):
    i, out = 0, ""
    while i < len(pattern):
        if pattern.startswith("**/", i):
            out, i = out + "(?:.*/)?", i + 3
        elif pattern.startswith("**", i):
            out, i = out + ".*", i + 2
        elif pattern[i] == "*":
            out, i = out + "[^/]*", i + 1
        elif pattern[i] == "?":
            out, i = out + "[^/]", i + 1
        else:
            out, i = out + re.escape(pattern[i]), i + 1
    return re.compile(out + r"\Z")


def match(path: str, patterns) -> bool:
    p = path.replace("\\", "/")
    if p.startswith("./"):
        p = p[2:]
    return any(_rx(pat).match(p) for pat in patterns)


def is_denied(path: str) -> bool:
    if match(path, DENIED):
        return True
    return match(path, NESTED_INSTRUCTIONS) and "/" in path


# Paths that can NEVER be opened by allow_protected (engine config, requirements, contracts, test harness, CI workflows).
HARD_PROTECTED = [".ai/**", "AGENTS.md", "CLAUDE.md", ".github/**", "**/.github/**"]


def hard_protected_patterns(cfg: dict) -> list:
    return HARD_PROTECTED + list(cfg.get("test_config", TEST_CONFIG))


def protected_patterns(cfg: dict) -> list:
    return PROTECTED + list(cfg.get("protected_extra", [])) + list(cfg.get("test_config", TEST_CONFIG))


# --------------------------------------------------------------------------- guard after every agent run
RUN_DIR = ".aistudio-run"
REVIEW_DIR = ".aistudio-ui-review"
SKIP_DIRS = {".git", "node_modules", ".venv", "venv", "__pycache__", ".mypy_cache", ".pytest_cache", "dist", "build"}


def guard_worktree(wt: Path, cfg: dict, allow: list, max_file_kb: int = MAX_FILE_KB,
                   expected_git_file: bytes | None = None) -> list:
    """Undo what an agent may not change. Returns violations as (kind, path) and leaves only allowed changes.

    Runs before anything is staged, so the HEAD commit is the last state the conductor accepted. Ignored files
    are walked as well, since tools read settings files that a .gitignore hides from git.
    """
    violations = []
    prot = protected_patterns(cfg)
    hard_prot = hard_protected_patterns(cfg)
    run_dir = wt / RUN_DIR
    if run_dir.exists():
        shutil.rmtree(run_dir, ignore_errors=True)
    # Protect the root .git pointer file of a git worktree against tampering before invoking git commands.
    git_entry = wt / ".git"
    if expected_git_file is not None:
        tampered = (git_entry.is_symlink() or not git_entry.is_file()
                    or git_entry.read_bytes() != expected_git_file)
        if tampered:
            if git_entry.is_dir() and not git_entry.is_symlink():
                shutil.rmtree(git_entry, ignore_errors=True)
            elif git_entry.exists() or git_entry.is_symlink():
                git_entry.unlink()
            git_entry.write_bytes(expected_git_file)
            violations.append(("denied-file", ".git"))
    changed = {}
    for code, path in gitx.status_paths(wt):
        changed[path.rstrip("/")] = code
    tracked = set(gitx.git(["ls-files", "-z"], wt).split("\0")) - {""}
    for root, dirs, files in os.walk(wt):
        rel_root = os.path.relpath(root, wt)
        dirs[:] = [d for d in dirs if (d not in SKIP_DIRS and not (rel_root == "." and d == REVIEW_DIR))
                   or (d == ".git" and rel_root != ".")]
        for name in files:
            if rel_root == "." and name == ".git":
                continue  # root worktree .git file is checked above
            rel = os.path.normpath(os.path.join(rel_root, name)).replace("\\", "/")
            if rel in tracked and rel not in changed:
                continue
            changed.setdefault(rel, "!!")
    for path, code in sorted(changed.items()):
        is_tracked = path in tracked
        kind = None
        if is_denied(path):
            kind = "denied-file"
        elif match(path, hard_prot):
            kind = "protected-file"
        elif match(path, prot) and not match(path, allow):
            kind = "protected-file"
        elif code != "!!":
            f = wt / path
            if f.is_file() and f.stat().st_size > max_file_kb * 1024:
                kind = "large-file"
        if kind is None:
            continue
        violations.append((kind, path))
        _restore(wt, path, is_tracked)
    return violations


def _restore(wt: Path, path: str, tracked: bool) -> None:
    target = wt / path
    if tracked:
        gitx.git_ok(["checkout", "HEAD", "--", path], wt)
        return
    if target.is_dir() and not target.is_symlink():
        shutil.rmtree(target, ignore_errors=True)
    elif target.exists() or target.is_symlink():
        target.unlink()
    parent = target.parent
    while parent != wt and parent.exists() and not any(parent.iterdir()):
        parent.rmdir()
        parent = parent.parent


def staged_secret_hits(wt: Path) -> list:
    """[(path, kinds)] for staged files whose added lines look like credentials."""
    hits = []
    for path in [p for p in gitx.git(["diff", "--cached", "--name-only", "-z"], wt).split("\0") if p]:
        added = "\n".join(l[1:] for l in gitx.git(["diff", "--cached", "--no-ext-diff", "--no-textconv", "-U0",
                                                     "--", path], wt).splitlines()
                          if l.startswith("+") and not l.startswith("+++"))
        kinds = secret_hits(added)
        if kinds:
            hits.append((path, kinds))
    return hits


def contract_sha(text: str) -> str:
    return sha256_bytes(text.encode("utf-8"))


# --------------------------------------------------------------------------- dependency map
def _py_module_index(tree_files: list) -> dict:
    idx = {}
    for f in tree_files:
        if f.endswith(".py"):
            mod = f[:-3].replace("/", ".")
            if mod.endswith(".__init__"):
                mod = mod[: -len(".__init__")]
            idx[mod] = f
            parts = mod.split(".")
            for i in range(1, len(parts)):  # src layouts: src/pkg/mod.py is importable as pkg.mod
                idx.setdefault(".".join(parts[i:]), f)
    return idx


def _py_imports(source: str, path: str) -> set:
    try:
        tree = ast.parse(source)
    except (SyntaxError, ValueError):
        return None
    pkg = path[:-3].replace("/", ".").rsplit(".", 1)[0] if "/" in path else ""
    mods = set()
    for node in ast.walk(tree):
        if isinstance(node, ast.Import):
            for a in node.names:
                mods.add(a.name)
        elif isinstance(node, ast.ImportFrom):
            base = node.module or ""
            if node.level:
                parts = pkg.split(".") if pkg else []
                parts = parts[: len(parts) - (node.level - 1)] if node.level > 1 else parts
                base = ".".join(p for p in parts + ([base] if base else []) if p)
            mods.add(base)
            for a in node.names:
                mods.add(f"{base}.{a.name}" if base else a.name)
    return mods


JS_IMPORT = re.compile(
    r"""(?:(?:import|export)\s[^'";]*?from\s*|import\s*\(\s*|require\s*\(\s*|import\s+)['"](\.{1,2}/[^'"]+)['"]"""
)


def _js_targets(source: str, path: str, files: set) -> set:
    res = set()
    base = os.path.dirname(path)
    for spec in JS_IMPORT.findall(source):
        cand = os.path.normpath(os.path.join(base, spec)).replace("\\", "/")
        for ext in ("", ".ts", ".tsx", ".js", ".jsx", ".mjs", ".cjs", "/index.ts", "/index.tsx", "/index.js"):
            if cand + ext in files:
                res.add(cand + ext)
                break
    return res


def dependency_map(read_file, files: list) -> tuple:
    """(dependents, unparsed): dependents[f] = files that import f directly. read_file(path) -> text."""
    fileset = set(files)
    py_idx = _py_module_index(files)
    dependents, unparsed = {}, set()
    for f in files:
        ext = os.path.splitext(f)[1]
        if ext not in SOURCE_EXT:
            continue
        text = read_file(f)
        if text is None:
            unparsed.add(f)
            continue
        if ext == ".py":
            mods = _py_imports(text, f)
            if mods is None:
                unparsed.add(f)
                continue
            targets = {py_idx[m] for m in mods if m in py_idx}
        else:
            targets = _js_targets(text, f, fileset)
        for t in targets:
            if t != f:
                dependents.setdefault(t, set()).add(f)
    return dependents, unparsed


def reaches(dependents: dict, start: str, patterns) -> str | None:
    """A file matching patterns that depends on start, directly or indirectly."""
    seen, todo = {start}, [start]
    while todo:
        cur = todo.pop()
        for d in dependents.get(cur, ()):
            if d in seen:
                continue
            if match(d, patterns):
                return d
            seen.add(d)
            todo.append(d)
    return None


# --------------------------------------------------------------------------- risk classification
INTERFACE_RX = re.compile(r"^[+-]\s*(?:async\s+)?(?:def|class)\s+[A-Za-z_]|^[+-]\s*export\s|^[+-]\s*(?:public|func)\s",
                          re.M)


def classify(cfg: dict, changed: list, diff_text: str, read_file, files: list, planned: str) -> tuple:
    """(tier, reasons) from the actual change. The result never falls below the planned tier."""
    level = TIERS.index(planned) if planned in TIERS else 1
    reasons = [f"planned {TIERS[level]}"]
    critical = list(cfg.get("critical", []))

    def raise_to(t: str, why: str) -> None:
        nonlocal level
        if TIERS.index(t) > level:
            level = TIERS.index(t)
        reasons.append(why)

    paths = [p for _s, p in changed]
    dependents, unparsed = dependency_map(read_file, files)
    for s, p in changed:
        if critical and match(p, critical):
            raise_to("critical", f"{p} is a critical path")
        elif match(p, protected_patterns(cfg)):
            raise_to("critical", f"{p} is a protected path")
        elif match(p, MIGRATIONS):
            raise_to("critical", f"{p} is a database migration")
        elif match(p, SECURITY):
            raise_to("critical", f"{p} touches security")
        elif match(p, TEST_CONFIG):
            raise_to("critical", f"{p} changes test configuration")
        elif match(p, DEPENDENCY_FILES):
            raise_to("professional", f"{p} changes dependencies")
        if os.path.splitext(p)[1] in SOURCE_EXT and s != "D":
            if p in unparsed:
                raise_to("critical" if critical else "professional", f"{p} could not be parsed for dependencies")
            hit = reaches(dependents, p, critical) if critical else None
            if hit:
                raise_to("critical", f"{hit} depends on {p}")
        elif s == "D" and os.path.splitext(p)[1] in SOURCE_EXT:
            raise_to("professional", f"{p} was deleted")
    if INTERFACE_RX.search(diff_text or ""):
        raise_to("professional", "the change adds or alters an interface")
    code_paths = [p for p in paths if not match(p, DOCS)]
    if code_paths and level == 0 and planned != "economy":
        raise_to("professional", "code changed")
    if code_paths and level == 0:
        lines = sum(1 for l in (diff_text or "").splitlines() if l[:1] in "+-" and l[:3] not in ("+++", "---"))
        if lines > int(cfg.get("economy_max_lines", 40)):
            raise_to("professional", f"{lines} changed lines is above the economy limit")
        if any(p.startswith("tests/") or "/tests/" in p or p.startswith("test_") for p in code_paths):
            raise_to("professional", "tests changed")
    return TIERS[level], reasons
