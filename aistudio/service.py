"""Keep the team running: one conductor per registered project, restarted after crashes and after an engine change.

Started at Windows sign-in by the scheduled task that bootstrap.ps1 can create, or by hand with: aistudio run-all
"""
from __future__ import annotations

import os
import signal
import subprocess
import sys
import time
from pathlib import Path

from .common import Fail, home, out, read_json, stamp, write_json
from .config import load_project


def autostart_path() -> Path:
    return home() / "autostart.json"


def registered() -> list:
    data = read_json(autostart_path(), None) or {}
    return list(data.get("projects", []))


def register(path: Path) -> str:
    from . import gitx
    root = gitx.toplevel(path)
    if not load_project(root):
        raise Fail(f"{root} has no project layer (run: aistudio init {root})")
    projects = registered()
    if str(root) not in projects:
        projects.append(str(root))
        write_json(autostart_path(), {"projects": projects})
    return str(root)


def unregister(path: Path) -> bool:
    p = str(Path(path).expanduser().resolve())
    projects = registered()
    if p not in projects:
        return False
    write_json(autostart_path(), {"projects": [x for x in projects if x != p]})
    return True


def engine_command() -> list:
    """Always start children from the current engine, so an activated version takes over at the next start."""
    pyz = home() / "engines" / "current" / "aistudio.pyz"
    if pyz.exists():
        return [sys.executable, "-I", str(pyz)]
    return [sys.executable, "-m", "aistudio"]


def current_engine() -> str:
    m = read_json(home() / "engines" / "current" / "MANIFEST.json", None) or {}
    return m.get("source_sha") or m.get("version") or "source"


class Child:
    def __init__(self, project: str):
        self.project = project
        cfg = load_project(Path(project)) or {}
        self.id = cfg.get("id", "")
        self.proc = None
        self.backoff = 60.0
        self.next_start = 0.0
        self.crashes = 0
        self.stopped = False

    def state(self) -> Path:
        return home() / "projects" / self.id

    def start(self) -> None:
        self.state().mkdir(parents=True, exist_ok=True)
        log = open(self.state() / "run.log", "a", encoding="utf-8")
        log.write(f"\n--- {stamp()} started by aistudio run-all\n")
        log.flush()
        env = dict(os.environ)
        if engine_command()[1] == "-m":
            env["PYTHONPATH"] = str(Path(__file__).resolve().parent.parent)
        self.proc = subprocess.Popen(engine_command() + ["run", "--project", self.project, "--forever"],
                                     stdout=log, stderr=subprocess.STDOUT, env=env, start_new_session=True)
        log.close()

    def request_stop(self) -> None:
        (self.state() / "STOP").write_text("engine change or service stop\n", encoding="utf-8")


def run_all(poll: float = 5.0, max_hours: float | None = None) -> int:
    projects = registered()
    if not projects:
        out("no projects registered (add one with: aistudio autostart add PATH)")
        return 0
    children = [Child(p) for p in projects]
    engine = current_engine()
    stopping = {"flag": False}

    def on_signal(_sig, _frm):
        stopping["flag"] = True

    signal.signal(signal.SIGTERM, on_signal)
    signal.signal(signal.SIGINT, on_signal)
    deadline = time.monotonic() + max_hours * 3600 if max_hours else None
    for c in children:
        c.start()
        out(f"[{stamp()}] started the team for {c.project}")
    restarting = False
    while True:
        time.sleep(poll)
        if deadline and time.monotonic() > deadline:
            stopping["flag"] = True
        if stopping["flag"]:
            for c in children:
                if c.proc and c.proc.poll() is None:
                    c.request_stop()
            for c in children:
                if c.proc:
                    try:
                        c.proc.wait(timeout=1800)
                    except subprocess.TimeoutExpired:
                        c.proc.terminate()
            out(f"[{stamp()}] stopped")
            return 0
        now_engine = current_engine()
        if now_engine != engine and not restarting:
            out(f"[{stamp()}] a new engine was activated; each team finishes its current step and restarts")
            for c in children:
                if c.proc and c.proc.poll() is None:
                    c.request_stop()
            restarting = True
        for c in children:
            if c.proc is None or c.proc.poll() is None:
                continue
            code = c.proc.returncode
            c.proc = None
            if restarting:
                c.next_start = 0.0
                continue
            if code == 0:
                c.stopped = True
                out(f"[{stamp()}] the team for {c.project} stopped on request and stays stopped "
                    "until run-all starts again")
                continue
            c.crashes += 1
            c.next_start = time.monotonic() + c.backoff
            out(f"[{stamp()}] the team for {c.project} exited with code {code}; restart in {int(c.backoff)} s "
                f"(see {c.state() / 'run.log'})")
            c.backoff = min(c.backoff * 2, 3600.0)
        if restarting and all(c.proc is None for c in children):
            engine, restarting = now_engine, False
        if all(c.stopped for c in children):
            out(f"[{stamp()}] every team is stopped")
            return 0
        for c in children:
            if c.proc is None and not c.stopped and not restarting and time.monotonic() >= c.next_start:
                c.start()
                out(f"[{stamp()}] started the team for {c.project}")
