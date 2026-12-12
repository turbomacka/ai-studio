"""Engine installation, activation and rollback, and the environment diagnosis (doctor)."""
from __future__ import annotations

import json
import os
import platform
import re
import shutil
import sys
import tempfile
import zipapp
from pathlib import Path

from . import adapters, sandbox
from .common import Fail, billing_keys_in_environment, home, out, read_json, run, sha256_file, stamp, write_json
from .config import ensure_user_config, load_project, load_user

PACKAGE_DIR = Path(__file__).resolve().parent


def source_root() -> Path | None:
    """The kit folder when running from source (it holds VERSION, tests/ and containers/)."""
    root = PACKAGE_DIR.parent
    return root if (root / "VERSION").exists() and (root / "tests").is_dir() else None


def engine_folder() -> Path:
    """The folder that holds tests/ and containers/: the kit when running from source, else the engine folder."""
    src = source_root()
    if src:
        return src
    if PACKAGE_DIR.parent.is_file():  # inside aistudio.pyz
        return PACKAGE_DIR.parent.parent
    return home() / "engines" / "current"


def source_digest(src: Path) -> str:
    """A content hash of the kit's engine sources, so setup can tell an unchanged kit from a changed one."""
    import hashlib
    h = hashlib.sha256()
    files = [src / "VERSION"] + sorted((src / "aistudio").rglob("*.py")) + sorted((src / "tests").rglob("*.py")) + \
        sorted((src / "memory").rglob("*.md")) + sorted((src / "containers").rglob("*"))
    for f in files:
        if f.is_file() and "__pycache__" not in f.parts:
            h.update(str(f.relative_to(src)).encode() + b"\0" + f.read_bytes() + b"\0")
    return h.hexdigest()


def policy_digest(pkg_dir: Path) -> str:
    return sha256_file(pkg_dir / "policy.py")


def build_engine(src: Path, dest: Path) -> dict:
    """Build aistudio.pyz plus the support files into dest and write MANIFEST.json."""
    if dest.exists():
        shutil.rmtree(dest)
    dest.mkdir(parents=True)
    with tempfile.TemporaryDirectory() as tmp:
        stage = Path(tmp) / "app"
        shutil.copytree(src / "aistudio", stage / "aistudio", ignore=shutil.ignore_patterns("__pycache__", "*.pyc"))
        (stage / "__main__.py").write_text("from aistudio.__main__ import main\nraise SystemExit(main())\n",
                                           encoding="utf-8")
        version = (src / "VERSION").read_text().strip()
        (stage / "aistudio" / "_version.py").write_text(f'VERSION = "{version}"\n', encoding="utf-8")
        zipapp.create_archive(stage, dest / "aistudio.pyz", interpreter="/usr/bin/env python3")
    for sub in ("tests", "containers", "memory"):
        if (src / sub).is_dir():
            shutil.copytree(src / sub, dest / sub, ignore=shutil.ignore_patterns("__pycache__", "*.pyc"))
    files = {}
    for f in sorted(dest.rglob("*")):
        if f.is_file():
            files[str(f.relative_to(dest))] = sha256_file(f)
    manifest = {"version": version, "built": stamp(), "files": files,
                "policy_sha": policy_digest(src / "aistudio"), "source_sha": source_digest(src)}
    write_json(dest / "MANIFEST.json", manifest)
    return manifest


def engines_dir() -> Path:
    return home() / "engines"


def current_version() -> str | None:
    cur = engines_dir() / "current"
    m = read_json(cur / "MANIFEST.json", None) if cur.exists() else None
    return m.get("version") if m else None


def _switch(version: str) -> None:
    cur = engines_dir() / "current"
    prev = current_version()
    tmp = engines_dir() / ".current.tmp"
    if tmp.is_symlink() or tmp.exists():
        tmp.unlink()
    tmp.symlink_to(version)
    os.replace(tmp, cur)
    if prev and prev != version:
        (engines_dir() / "previous").write_text(prev + "\n", encoding="utf-8")
    history = read_json(engines_dir() / "history.json", []) or []
    history.append({"at": stamp(), "from": prev, "to": version})
    write_json(engines_dir() / "history.json", history)


def wrapper_path() -> Path:
    return Path(os.environ.get("AISTUDIO_BIN") or Path.home() / ".local" / "bin") / "aistudio"


def write_wrapper() -> Path:
    w = wrapper_path()
    w.parent.mkdir(parents=True, exist_ok=True)
    h = home()
    text = ("#!/bin/sh\n# AI Studio launcher. -I keeps project folders out of Python's import path.\n"
            f'AISTUDIO_HOME="${{AISTUDIO_HOME:-{h}}}"\nexport AISTUDIO_HOME\n'
            'exec python3 -I "$AISTUDIO_HOME/engines/current/aistudio.pyz" "$@"\n')
    if not w.exists() or w.read_text(encoding="utf-8", errors="replace") != text:
        if w.exists() and "AI Studio launcher" not in w.read_text(encoding="utf-8", errors="replace"):
            raise Fail(f"{w} exists and is not AI Studio's launcher; not overwriting it")
        w.write_text(text, encoding="utf-8")
        w.chmod(0o755)
    return w


def install_from(src: Path, approve_policy: bool = False, selftest: bool = True) -> str:
    """Install an engine version from a kit folder, test it, then make it current. Old versions stay."""
    version = (src / "VERSION").read_text().strip()
    dest = engines_dir() / version
    staging = engines_dir() / f".staging-{version}"
    manifest = build_engine(src, staging)
    cur = engines_dir() / "current"
    old = read_json(cur / "MANIFEST.json", None) if cur.exists() else None
    if old and old.get("policy_sha") != manifest["policy_sha"] and not approve_policy:
        shutil.rmtree(staging, ignore_errors=True)
        raise Fail("this version changes the security policy; the product owner must approve it "
                   "(aistudio activate PATH --approve-policy)")
    if selftest:
        with tempfile.TemporaryDirectory(prefix="aistudio-selftest-") as st_home:
            st_env = dict(os.environ, AISTUDIO_HOME=st_home, AISTUDIO_IN_SELFTEST="1", PYTHONDONTWRITEBYTECODE="1")
            r = run([sys.executable, "-I", str(staging / "aistudio.pyz"), "selftest", "--quiet"],
                    timeout=1800, env=st_env)
        if r.code != 0:
            shutil.rmtree(staging, ignore_errors=True)
            raise Fail("the new engine failed its regression suite:\n" + (r.stdout + r.stderr)[-2000:])
    if dest.exists():
        shutil.rmtree(dest)
    os.replace(staging, dest)
    _switch(version)
    write_wrapper()
    return version


def release_source(kit: Path, dest: Path) -> tuple:
    """Export the kit's latest verified release into dest. Returns (dest, commit, tag).

    The team builds the next engine in its own repository. Only a commit that AI Studio released (verified on the
    integration branch, product-checked, tagged aistudio/G-...) can become the running engine.
    """
    from . import gitx
    root = gitx.toplevel(kit)
    pcfg = load_project(root) or {}
    branch = pcfg.get("release_branch", "main")
    commit = gitx.rev(root, branch)
    tags = [t for t in gitx.git(["tag", "--points-at", commit], root).split() if t.startswith("aistudio/")]
    if not tags:
        raise Fail(f"{branch} at {commit[:10]} is not a verified AI Studio release (no aistudio/ tag); "
                   "only released versions can be activated")
    gitx.archive_to(root, commit, dest)
    return dest, commit, tags[-1]


def rollback(to: str | None = None) -> str:
    target = to or ((engines_dir() / "previous").read_text().strip() if (engines_dir() / "previous").exists() else "")
    if not target or not (engines_dir() / target / "MANIFEST.json").exists():
        raise Fail("no earlier engine version to return to")
    _switch(target)
    return target


# --------------------------------------------------------------------------- doctor
def _ver(cmd, rx=r"(\d+)\.(\d+)(?:\.(\d+))?"):
    r = run(cmd, timeout=30)
    m = re.search(rx, r.stdout + r.stderr) if r.code == 0 else None
    return tuple(int(x or 0) for x in m.groups()) if m else None


def environment() -> dict:
    info = {"system": platform.system(), "release": platform.release(), "python": platform.python_version()}
    try:
        info["wsl"] = "microsoft" in Path("/proc/version").read_text().lower()
    except OSError:
        info["wsl"] = False
    osr = {}
    try:
        for line in Path("/etc/os-release").read_text().splitlines():
            k, _, v = line.partition("=")
            osr[k] = v.strip('"')
    except OSError:
        pass
    info["distro"] = osr.get("PRETTY_NAME", "")
    return info


def doctor(project: Path | None = None, binding: bool = False, as_json: bool = False) -> int:
    checks, manual = [], []

    def add(level, what, detail=""):
        checks.append({"level": level, "check": what, "detail": detail})

    env = environment()
    add("OK", "system", f"{env['distro'] or env['system']} {'(WSL2)' if env['wsl'] else ''}".strip())
    add("OK" if sys.version_info >= (3, 10) else "FAIL", "python", env["python"] + " (3.10 or later needed)")
    gv = _ver(["git", "--version"])
    add("OK" if gv and gv >= (2, 30) else "FAIL", "git", ".".join(map(str, gv)) if gv else "missing")
    nv = _ver(["node", "--version"])
    add("OK" if nv and nv >= (18, 0) else "WARN", "node", ".".join(map(str, nv)) if nv else
        "missing (needed by the codex CLI from npm)")
    backend, detail = sandbox.detect(load_user()["sandbox"].get("backend") or "auto")
    add("OK" if backend != "none" else "FAIL", "check sandbox", f"{backend}: {detail}")
    if backend == "none":
        manual.append("No check sandbox: install podman (sudo apt-get install -y podman) or enable user namespaces.")
    ok, mdetail = sandbox.engine_manifest_ok()
    add("OK" if ok else "FAIL", "engine integrity", mdetail)
    keys = billing_keys_in_environment()
    add("WARN" if keys else "OK", "billing variables", ", ".join(keys) + " set (AI Studio never passes them on)"
        if keys else "none set")
    cfg_path, _ = ensure_user_config()
    add("OK", "configuration", str(cfg_path))
    ucfg = load_user()
    from .store import Ledger
    ledger = Ledger(home() / "ledger.db")
    for name in adapters.ADAPTERS:
        if name == "local" and not (ucfg["agents"].get("local") or {}).get("enabled"):
            continue
        ad = adapters.make(name, ucfg["agents"])
        if not ad.installed():
            add("WARN", f"agent {name}", f"{ad.bin} not installed")
            manual.append(f"Install {name}: see MANUAL.md.")
            continue
        auth, adetail = ad.auth_status()
        cap = ledger.capability(name)
        clear = "cleared for unattended use" if cap and cap.get("unattended") else \
            ("not cleared: " + str((cap or {}).get("details", {}).get("summary", "run aistudio smoke")))
        exc = name in (ucfg.get("security_exceptions") or {})
        mand = bool((ucfg.get("mandate") or {}).get(name))
        code = {"claude": "D1", "codex": "D2", "gemini": "D3", "local": "D10"}.get(name, "D?")
        add("OK" if auth and mand and (cap and cap.get("unattended") or exc) else "WARN", f"agent {name}",
            f"{ad.version()}; {'signed in' if auth else adetail}; {clear}{'; security exception' if exc else ''}; "
            f"mandate {'accepted' if mand else 'open (' + code + ')'}")
        if not mand:
            manual.append(f"Decide {code} for {name}: aistudio mandate show")
        if auth is False:
            manual.append(f"Sign in to {name}: see MANUAL.md.")
    add("OK" if (ucfg.get("mandate") or {}).get("release") else "WARN", "automatic release (D6)",
        "accepted" if (ucfg.get("mandate") or {}).get("release") else "open: each release waits for your answer")
    if project:
        from . import gitx
        try:
            root = gitx.toplevel(project)
            pcfg = load_project(root)
        except Fail as e:
            root, pcfg = None, None
            add("FAIL", "project", str(e))
        if root and not pcfg:
            add("FAIL", "project", f"{root} has no .ai/project.json (run: aistudio init {root})")
        elif pcfg:
            add("OK" if pcfg.get("verify") else "FAIL", "verify commands",
                ", ".join(pcfg.get("verify") or []) or "none: unattended runs need at least one")
            if binding and backend != "none" and pcfg.get("verify"):
                from .conductor import open_store
                st = open_store(pcfg["id"])
                r = st.con.execute("SELECT value FROM meta WHERE key='trusted_baseline'").fetchone()
                if r:
                    wd = sandbox.new_workdir(pcfg["id"])
                    b = sandbox.binding_check(root, r["value"], backend, wd)
                    shutil.rmtree(wd, ignore_errors=True)
                    add("OK" if b["verdict"] == "BOUND" else "FAIL", "verify gate reads the tree",
                        f"{b['verdict']}: {b['detail']}")
    worst = "FAIL" if any(c["level"] == "FAIL" for c in checks) else "WARN" if any(
        c["level"] == "WARN" for c in checks) else "OK"
    if as_json:
        out(json.dumps({"result": worst, "checks": checks, "manual": manual}, indent=2, ensure_ascii=False))
    else:
        for c in checks:
            out(f"{c['level']:<5} {c['check']:<26} {c['detail']}")
        if manual:
            out("\nManual steps left:")
            for m in dict.fromkeys(manual):
                out(f"  - {m}")
        out(f"\nResult: {worst}")
    return 1 if worst == "FAIL" else 0


def setup(src: Path | None, build_image: bool = True) -> int:
    """Install or update the engine from the kit, create config, and build the check image when possible."""
    src = src or source_root()
    if not src:
        raise Fail("run setup from the kit folder (it holds VERSION, aistudio/ and tests/)")
    path, changed = ensure_user_config()
    out(f"configuration: {path} ({'created or extended' if changed else 'kept'})")
    cur = read_json(engines_dir() / "current" / "MANIFEST.json", None) if (engines_dir() / "current").exists() else None
    fresh = False
    if cur and cur.get("source_sha") == source_digest(src):
        out(f"engine {cur['version']} already installed and identical to the kit")
        write_wrapper()
    else:
        v = install_from(src, approve_policy=current_version() is None)
        out(f"engine {v} installed at {engines_dir() / v}")
        fresh = True
    out(f"launcher: {wrapper_path()}")
    if build_image:
        for rt in ("podman", "docker"):
            if shutil.which(rt) and run([rt, "info"], timeout=30).code == 0:
                if not fresh and run([rt, "image", "inspect", sandbox.CONTAINER_IMAGE], timeout=30).code == 0:
                    out(f"check image via {rt}: present")
                    break
                cf = src / "containers" / "check.Containerfile"
                r = run([rt, "build", "-t", sandbox.CONTAINER_IMAGE, "-f", str(cf), str(src / "containers")],
                        timeout=1800)
                out(f"check image via {rt}: {'built' if r.code == 0 else 'failed: ' + (r.stderr or r.stdout)[-300:]}")
                break
    return 0
