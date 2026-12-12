"""Git operations for the conductor. Every call has a time limit, runs without hooks and never prompts."""
from __future__ import annotations

import io
import os
import shutil
import tarfile
from pathlib import Path

from .common import Fail, run

GIT_TIMEOUT = 120
IDENTITY = ["-c", "user.name=AI Studio", "-c", "user.email=aistudio@localhost", "-c", "commit.gpgsign=false",
            "-c", "tag.gpgsign=false", "-c", "core.hooksPath=/dev/null", "-c", "core.fsmonitor=false",
            "-c", "diff.external=", "-c", "core.pager=cat"]


def _env() -> dict:
    env = dict(os.environ)
    env.update(GIT_TERMINAL_PROMPT="0", GIT_ASKPASS="", SSH_ASKPASS="", GCM_INTERACTIVE="never", LC_ALL="C",
               GIT_OPTIONAL_LOCKS="0")
    return env


def git(args, cwd, timeout: float = GIT_TIMEOUT, check: bool = True, input_text: str | None = None) -> str:
    r = run(["git", *IDENTITY, *args], cwd=cwd, timeout=timeout, env=_env(), input_text=input_text)
    if r.timed_out:
        raise Fail(f"git {' '.join(args[:2])} timed out after {timeout:.0f} s in {cwd}")
    if check and r.code != 0:
        raise Fail(f"git {' '.join(args)} failed in {cwd}: {(r.stderr or r.stdout).strip()[:400]}")
    return r.stdout


def git_ok(args, cwd, timeout: float = GIT_TIMEOUT) -> bool:
    r = run(["git", *IDENTITY, *args], cwd=cwd, timeout=timeout, env=_env())
    return r.code == 0 and not r.timed_out


def git_bytes(args, cwd, timeout: float = GIT_TIMEOUT) -> bytes:
    import subprocess
    try:
        p = subprocess.run(["git", *IDENTITY, *args], cwd=str(cwd), env=_env(), timeout=timeout,
                           stdout=subprocess.PIPE, stderr=subprocess.PIPE)
    except subprocess.TimeoutExpired:
        raise Fail(f"git {' '.join(args[:2])} timed out after {timeout:.0f} s")
    if p.returncode != 0:
        raise Fail(f"git {' '.join(args)} failed: {p.stderr.decode('utf-8', 'replace')[:400]}")
    return p.stdout


def toplevel(path: Path) -> Path:
    return Path(git(["rev-parse", "--show-toplevel"], path).strip()).resolve()


def rev(cwd, ref: str) -> str:
    return git(["rev-parse", "--verify", "--quiet", f"{ref}^{{commit}}"], cwd).strip()


def try_rev(cwd, ref: str) -> str | None:
    try:
        return rev(cwd, ref) or None
    except Fail:
        return None


def tree_sha(cwd, commit: str) -> str:
    """Return the exact git tree SHA for a commit."""
    return git(["rev-parse", "--verify", "--quiet", f"{commit}^{{tree}}"], cwd).strip()


def is_ancestor(cwd, a: str, b: str) -> bool:
    return git_ok(["merge-base", "--is-ancestor", a, b], cwd)


def branch_exists(cwd, branch: str) -> bool:
    return git_ok(["rev-parse", "--verify", "--quiet", f"refs/heads/{branch}"], cwd)


def worktrees(root) -> dict:
    """{branch name: worktree path} for every worktree that has a branch checked out."""
    out, cur = {}, None
    for line in git(["worktree", "list", "--porcelain"], root).splitlines():
        if line.startswith("worktree "):
            cur = line[9:]
        elif line.startswith("branch refs/heads/") and cur:
            out[line[len("branch refs/heads/"):]] = cur
    return out


def add_worktree(root, path: Path, branch: str, base: str) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    if branch_exists(root, branch):
        git(["worktree", "add", str(path), branch], root)
    else:
        git(["worktree", "add", "-b", branch, str(path), base], root)


def add_detached(root, path: Path, commit: str) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    git(["worktree", "add", "--detach", str(path), commit], root)


def remove_worktree(root, path: Path) -> None:
    git_ok(["worktree", "remove", "--force", str(path)], root)
    if path.exists():
        shutil.rmtree(path, ignore_errors=True)
    git_ok(["worktree", "prune"], root)


def changed_files(cwd, base: str, head: str) -> list:
    """[(status, path)] between two commits, renames split into delete and add."""
    res = []
    for line in git(["diff", "--name-status", "--no-renames", f"{base}..{head}"], cwd).splitlines():
        parts = line.split("\t")
        if len(parts) >= 2:
            res.append((parts[0][:1], parts[-1]))
    return res


def diff(cwd, base: str, head: str, excludes=()) -> str:
    spec = ["--", "."] + [f":(exclude,glob){e}" for e in excludes]
    return git(["diff", "--no-color", "--no-ext-diff", "--no-textconv", "-U3", f"{base}..{head}", *spec], cwd)


def status_paths(cwd) -> list:
    """[(code, path)] for changed and untracked files in a worktree."""
    res = []
    for line in git(["status", "--porcelain=v1", "-uall", "-z"], cwd).split("\0"):
        if len(line) > 3:
            res.append((line[:2], line[3:]))
    return res


def safe_extract(tar_bytes: bytes, dest: Path) -> None:
    dest.mkdir(parents=True, exist_ok=True)
    root = dest.resolve()
    with tarfile.open(fileobj=io.BytesIO(tar_bytes)) as tf:
        for m in tf.getmembers():
            name = Path(m.name)
            if name.is_absolute() or ".." in name.parts or m.isdev() or m.islnk():
                continue
            cur = root
            escaped = False
            for part in name.parts[:-1]:
                cur = cur / part
                if cur.is_symlink():
                    escaped = True
                    break
            if escaped:
                continue
            target = root / name
            if not target.parent.resolve().is_relative_to(root):
                continue
            if m.issym():
                link = Path(m.linkname)
                if link.is_absolute() or not (target.parent / link).resolve().is_relative_to(root):
                    continue  # a symlink must stay inside the tree
            tf.extract(m, dest)


def archive_to(cwd, commit: str, dest: Path, paths=None) -> None:
    """The exact content of a commit, nothing else from the working tree."""
    args = ["archive", "--format=tar", commit]
    if paths:
        args += ["--", *paths]
    safe_extract(git_bytes(args, cwd, timeout=300), dest)


def ls_tree(cwd, commit: str) -> list:
    return [p for p in git(["ls-tree", "-r", "--name-only", "-z", commit], cwd).split("\0") if p]


def show(cwd, commit: str, path: str) -> bytes | None:
    try:
        return git_bytes(["show", f"{commit}:{path}"], cwd)
    except Fail:
        return None


def merge_in_temp(root, base_commit: str, branch: str, message: str, tmp: Path):
    """Merge a branch onto a commit in a throwaway worktree. Returns (merge commit or None, conflict text)."""
    if tmp.exists():
        remove_worktree(root, tmp)
    add_detached(root, tmp, base_commit)
    try:
        r = run(["git", *IDENTITY, "merge", "--no-ff", "--no-edit", "-m", message, branch], cwd=tmp,
                timeout=GIT_TIMEOUT, env=_env())
        if r.code != 0:
            run(["git", *IDENTITY, "merge", "--abort"], cwd=tmp, timeout=GIT_TIMEOUT, env=_env())
            return None, (r.stdout + r.stderr).strip()[:600]
        return rev(tmp, "HEAD"), ""
    finally:
        remove_worktree(root, tmp)


def advance_branch(root, branch: str, new: str, expected_old: str | None) -> str:
    """Move a branch to an already verified commit, fast-forward only. Returns "" or the reason it did not move."""
    old = try_rev(root, f"refs/heads/{branch}")
    if expected_old and old != expected_old:
        return f"{branch} moved from {expected_old[:10]} to {(old or 'nothing')[:10]} during verification"
    if old and not is_ancestor(root, old, new):
        return f"{new[:10]} is not a fast-forward of {branch}"
    wt = worktrees(root).get(branch)
    if wt:
        if git(["status", "--porcelain", "--untracked-files=no"], wt).strip():
            return f"{branch} is checked out with uncommitted changes in {wt}"
        r = run(["git", *IDENTITY, "merge", "--ff-only", new], cwd=wt, timeout=GIT_TIMEOUT, env=_env())
        return "" if r.code == 0 else f"fast-forward of {branch} failed: {(r.stderr or r.stdout).strip()[:300]}"
    args = ["update-ref", f"refs/heads/{branch}", new] + ([old] if old else [""])
    return "" if git_ok(args, root) else f"update of {branch} failed"
