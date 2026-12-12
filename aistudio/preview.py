"""Isolated dynamic app preview runner (Podman/Docker) and same-port reverse proxy."""
from __future__ import annotations

import http.client
import os
import re
import shutil
import socket
import subprocess
import tarfile
import tempfile
import threading
import time
from dataclasses import dataclass
from pathlib import Path
from urllib.parse import urlsplit

from . import common, gitx, sandbox
from .conductor import state_dir


PROXY_SHIM_NAME = "__aistudio_proxy_shim.js"
IDLE_TIMEOUT_SECONDS = 1800  # auto-stop idle preview containers after 30 min
MAX_PROXY_BODY_BYTES = 16 * 1024 * 1024  # 16 MiB response safety cap

# External same-origin ('self') shim injected into proxied HTML so root-relative
# fetch('/api/...'), XHR and EventSource calls transparently stay inside /preview/<pid>/.
PROXY_SHIM_JS = (
    "(function(){\n"
    "  var cs = document.currentScript;\n"
    "  if (!cs || !cs.src) return;\n"
    "  var p = new URL(cs.src, window.location.href).pathname;\n"
    "  var suffix = '/" + PROXY_SHIM_NAME + "';\n"
    "  if (!p.endsWith(suffix)) return;\n"
    "  var prefix = p.slice(0, -suffix.length);\n"
    "  if (!prefix || prefix === '/') return;\n"
    "  function rw(u){\n"
    "    if (typeof u !== 'string') return u;\n"
    "    if (u.startsWith('/') && !u.startsWith('//') && u !== prefix && !u.startsWith(prefix + '/')) {\n"
    "      return prefix + u;\n"
    "    }\n"
    "    return u;\n"
    "  }\n"
    "  if (typeof window.fetch === 'function') {\n"
    "    var origFetch = window.fetch.bind(window);\n"
    "    window.fetch = function(input, init){\n"
    "      if (typeof input === 'string') return origFetch(rw(input), init);\n"
    "      if (input && typeof input.url === 'string') {\n"
    "        try {\n"
    "          var u = new URL(input.url, window.location.href);\n"
    "          if (u.origin === window.location.origin) {\n"
    "            var np = rw(u.pathname + u.search + u.hash);\n"
    "            if (np !== u.pathname + u.search + u.hash) {\n"
    "              return origFetch(new Request(u.origin + np, input), init);\n"
    "            }\n"
    "          }\n"
    "        } catch (e) {}\n"
    "      }\n"
    "      return origFetch(input, init);\n"
    "    };\n"
    "  }\n"
    "  if (window.XMLHttpRequest && XMLHttpRequest.prototype.open) {\n"
    "    var origOpen = XMLHttpRequest.prototype.open;\n"
    "    XMLHttpRequest.prototype.open = function(method, url){\n"
    "      var args = Array.prototype.slice.call(arguments);\n"
    "      if (typeof url === 'string') args[1] = rw(url);\n"
    "      return origOpen.apply(this, args);\n"
    "    };\n"
    "  }\n"
    "  if (typeof window.EventSource === 'function') {\n"
    "    var OrigES = window.EventSource;\n"
    "    window.EventSource = function(url, cfg){\n"
    "      return new OrigES(typeof url === 'string' ? rw(url) : url, cfg);\n"
    "    };\n"
    "    window.EventSource.prototype = OrigES.prototype;\n"
    "  }\n"
    "})();\n"
).encode("utf-8")


_LOCAL_APP_URL_RE = re.compile(r"^http://(127\.0\.0\.1|localhost):([0-9]{1,5})(/.*)?$", re.I)
_HTML_ATTR_RE = re.compile(r"""(\b(?:href|src|action)\s*=\s*)(["'])/(?!/)([^"']*)(\2)""", re.I)
_HEAD_OPEN_RE = re.compile(r"(<head\b[^>]*>)", re.I)
_COOKIE_PATH_RE = re.compile(r"(;\s*Path\s*=\s*)([^;]*)", re.I)


def parse_dynamic_spec(cfg: dict | None) -> dict | None:
    """Validate and extract product_check.ui dynamic app preview config, or return None."""
    if not isinstance(cfg, dict):
        return None
    ui = (cfg.get("product_check") or {}).get("ui")
    if not isinstance(ui, dict):
        return None
    start = str(ui.get("start") or "").strip()
    raw_url = str(ui.get("url") or "").strip()
    if not start or not raw_url:
        return None
    m = _LOCAL_APP_URL_RE.fullmatch(raw_url)
    if not m:
        return None
    port = int(m.group(2))
    if not 1 <= port <= 65535:
        return None
    routes = ui.get("routes") or []
    ready_path = "/"
    if isinstance(routes, list) and routes and isinstance(routes[0], str) and routes[0].strip():
        r0 = routes[0].strip()
        ready_path = r0 if r0.startswith("/") else "/" + r0
    elif m.group(3):
        ready_path = m.group(3)
    try:
        ready_timeout = max(5, min(90, int(ui.get("ready_timeout") or 25)))
    except (TypeError, ValueError):
        ready_timeout = 25
    image = str(cfg.get("check_image") or sandbox.CONTAINER_IMAGE).strip() or sandbox.CONTAINER_IMAGE
    return {
        "start": start,
        "container_port": port,
        "ready_path": ready_path,
        "ready_timeout": ready_timeout,
        "image": image,
    }


def rewrite_html_for_prefix(data: bytes, prefix: str) -> bytes:
    """Rewrite root-relative HTML links and inject the external same-origin proxy shim."""
    text = data.decode("utf-8", errors="replace")
    clean_prefix = prefix.rstrip("/")
    prefix_no_lead = clean_prefix.lstrip("/")

    def _repl(match):
        attr, quote, tail, _ = match.groups()
        if tail == prefix_no_lead or tail.startswith(prefix_no_lead + "/"):
            return match.group(0)
        return f"{attr}{quote}{clean_prefix}/{tail}{quote}"

    text = _HTML_ATTR_RE.sub(_repl, text)
    shim_tag = f'<script src="{clean_prefix}/{PROXY_SHIM_NAME}"></script>'
    if shim_tag not in text:
        if _HEAD_OPEN_RE.search(text):
            text = _HEAD_OPEN_RE.sub(r"\1" + shim_tag, text, count=1)
        else:
            text = shim_tag + text
    return text.encode("utf-8")


def rewrite_set_cookie(val: str, prefix: str) -> str:
    """Scope Set-Cookie Path strictly to /preview/<pid>/ so app cookies never reach AI Studio's root."""
    clean_prefix = prefix.rstrip("/") + "/"
    if _COOKIE_PATH_RE.search(val):
        return _COOKIE_PATH_RE.sub(lambda m: m.group(1) + clean_prefix, val)
    return val.rstrip("; ") + f"; Path={clean_prefix}"


def rewrite_location(val: str, prefix: str, container_port: int) -> str:
    """Rewrite relative or loopback redirect Location headers into /preview/<pid>/..."""
    clean_prefix = prefix.rstrip("/")
    raw = (val or "").strip()
    if raw.startswith("/") and not raw.startswith("//"):
        if raw == clean_prefix or raw.startswith(clean_prefix + "/"):
            return raw
        return clean_prefix + raw
    for host in ("127.0.0.1", "localhost"):
        base = f"http://{host}:{container_port}"
        if raw == base:
            return clean_prefix + "/"
        if raw.startswith(base + "/"):
            return clean_prefix + raw[len(base):]
    return raw


def build_preview_csp(origin: str, prefix: str) -> str:
    """Path-scoped CSP keeping previewed app scripts strictly inside <origin>/preview/<pid>/."""
    scope = origin.rstrip("/") + prefix.rstrip("/") + "/"
    return (
        f"default-src {scope} data: blob:; "
        f"connect-src {scope}; "
        f"script-src {scope} 'unsafe-inline' 'unsafe-eval'; "
        f"style-src {scope} 'unsafe-inline'; "
        f"img-src {scope} data: blob:; "
        f"font-src {scope} data:; "
        f"media-src {scope} data: blob:; "
        f"form-action {scope}; "
        f"frame-ancestors 'none'; "
        f"base-uri {scope}"
    )


def _free_loopback_port() -> int:
    with socket.socket(socket.AF_INET, socket.SOCK_STREAM) as s:
        s.bind(("127.0.0.1", 0))
        return int(s.getsockname()[1])


def _probe_http(port: int, path: str) -> bool:
    conn = None
    try:
        conn = http.client.HTTPConnection("127.0.0.1", port, timeout=1.5)
        conn.request("GET", path, headers={"Host": f"127.0.0.1:{port}"})
        resp = conn.getresponse()
        resp.read(256)
        return resp.status < 600
    except OSError:
        return False
    finally:
        if conn is not None:
            try:
                conn.close()
            except Exception:
                pass


def _export_commit_tree(root: Path, commit: str, dest: Path) -> None:
    """Clean git-archive export of commit into dest (never includes .git)."""
    if dest.exists():
        shutil.rmtree(dest, ignore_errors=True)
    dest.mkdir(parents=True, exist_ok=True)
    archive_path = dest.parent / f"{dest.name}.tar"
    try:
        r = common.run(["git", *gitx.IDENTITY, "archive", "--format=tar", "-o", str(archive_path), commit],
                       cwd=root, timeout=60, env=gitx._env())
        if r.code != 0:
            raise common.Fail(f"Kunde inte exportera projektets kod: {(r.stderr or r.stdout).strip()[:200]}")
        with tarfile.open(archive_path, "r") as tf:
            # Safe extraction: skip absolute paths, '..' segments, or links escaping dest
            base = dest.resolve()
            members = []
            for m in tf.getmembers():
                if m.name.startswith("/") or ".." in Path(m.name).parts:
                    continue
                if m.issym() or m.islnk():
                    continue
                target = (base / m.name).resolve()
                if not target.is_relative_to(base):
                    continue
                members.append(m)
            tf.extractall(base, members=members)
    finally:
        try:
            archive_path.unlink(missing_ok=True)
        except OSError:
            pass


def _detect_container_backend(user_cfg: dict) -> str:
    pref = str((user_cfg.get("sandbox") or {}).get("backend") or "auto")
    order = [pref] if pref in ("podman", "docker") else ["podman", "docker"]
    for b in order:
        if not shutil.which(b):
            continue
        r = common.run([b, "info"], timeout=15)
        if r.code == 0:
            return b
    raise common.Fail("Dynamisk förhandsvisning kräver Podman eller Docker (ingen aktiv container-motor hittades).")


@dataclass
class _PreviewSession:
    project_id: str
    commit: str
    backend: str
    container_name: str
    host_port: int
    container_port: int
    ready_path: str
    workdir: Path
    proc: subprocess.Popen
    log_path: Path
    started_at: float
    last_used: float


class DynamicPreviewManager:
    """Manages isolated Podman/Docker preview containers (at most one per project) and proxies HTTP."""

    def __init__(self):
        self._lock = threading.Lock()
        self._sessions: dict[str, _PreviewSession] = {}

    def _kill_session(self, sess: _PreviewSession) -> None:
        try:
            if sess.proc.poll() is None:
                sess.proc.terminate()
                try:
                    sess.proc.wait(timeout=3)
                except subprocess.TimeoutExpired:
                    sess.proc.kill()
        except OSError:
            pass
        try:
            common.run([sess.backend, "rm", "-f", sess.container_name], timeout=15)
        except Exception:
            pass

    def _sweep_idle_locked(self) -> None:
        now_t = time.monotonic()
        stale = [
            pid for pid, s in self._sessions.items()
            if s.proc.poll() is not None or (now_t - s.last_used) > IDLE_TIMEOUT_SECONDS
        ]
        for pid in stale:
            sess = self._sessions.pop(pid, None)
            if sess is not None:
                self._kill_session(sess)

    def is_running(self, pid: str) -> bool:
        with self._lock:
            self._sweep_idle_locked()
            sess = self._sessions.get(pid)
            return bool(sess is not None and sess.proc.poll() is None)

    def get_session(self, pid: str) -> _PreviewSession | None:
        with self._lock:
            self._sweep_idle_locked()
            sess = self._sessions.get(pid)
            if sess is not None and sess.proc.poll() is None:
                sess.last_used = time.monotonic()
                return sess
            return None

    def stop(self, pid: str) -> bool:
        with self._lock:
            sess = self._sessions.pop(pid, None)
        if sess is None:
            return False
        self._kill_session(sess)
        return True

    def close_all(self) -> None:
        with self._lock:
            sessions = list(self._sessions.values())
            self._sessions.clear()
        for sess in sessions:
            self._kill_session(sess)

    def start(self, root: Path, cfg: dict, user_cfg: dict) -> dict:
        spec = parse_dynamic_spec(cfg)
        if spec is None:
            raise common.Fail("Projektet har ingen giltig product_check.ui-konfiguration för dynamisk förhandsvisning.")
        pid = cfg["id"]
        integ = str(cfg.get("integration_branch") or "dev")
        if (root / ".git").exists():
            commit = gitx.try_rev(root, integ) or gitx.try_rev(root, "HEAD") or ""
        else:
            commit = ""
        if not commit:
            raise common.Fail("Projektet saknar en git-commit att förhandsvisa.")

        with self._lock:
            self._sweep_idle_locked()
            existing = self._sessions.get(pid)
            if existing is not None and existing.commit == commit and existing.proc.poll() is None:
                if _probe_http(existing.host_port, existing.ready_path):
                    existing.last_used = time.monotonic()
                    return {"ok": True, "url": f"/preview/{pid}/", "running": True}

        backend = _detect_container_backend(user_cfg)
        image = spec["image"]
        insp = common.run([backend, "image", "inspect", image], timeout=20)
        if insp.code != 0:
            raise common.Fail(f"Sandlådebilden {image} saknas (kör aistudio setup eller bygg bilden först).")

        preview_base = state_dir(pid) / "tmp" / "preview"
        preview_base.mkdir(parents=True, exist_ok=True)
        tree = preview_base / f"tree-{commit[:12]}"
        marker = tree / ".aistudio-preview-prepared"

        if not marker.is_file():
            # Clean any older commit exports so temp disk stays bounded
            for old in preview_base.glob("tree-*"):
                if old != tree:
                    shutil.rmtree(old, ignore_errors=True)
            _export_commit_tree(root, commit, tree)
            # Run optional dependency install (D7) inside the container
            for cmd in (cfg.get("prepare") or []):
                r = sandbox.run_in_sandbox(
                    backend, tree, cmd, timeout=300,
                    network=bool(cfg.get("prepare_network")), image=image,
                )
                if r.code != 0:
                    detail = common.redact((r.stderr or r.stdout or "").strip())[-300:]
                    raise common.Fail(f"Förberedelsesteget misslyckades före förhandsvisning: {detail}")
            # Run build step offline if project defines one (e.g. TypeScript -> dist/)
            verify_cmds = [str(c) for c in (cfg.get("verify") or [])]
            build_cmds = [c for c in verify_cmds if "build" in c.lower()]
            if not build_cmds and (tree / "package.json").is_file() and not (tree / "dist").exists():
                try:
                    import json as _json
                    pkg = _json.loads((tree / "package.json").read_text(encoding="utf-8"))
                    if isinstance(pkg.get("scripts"), dict) and "build" in pkg["scripts"]:
                        build_cmds = ["npm run build"]
                except Exception:
                    pass
            for bcmd in build_cmds[:2]:
                r = sandbox.run_in_sandbox(backend, tree, bcmd, timeout=300, network=False, image=image)
                if r.code != 0:
                    detail = common.redact((r.stderr or r.stdout or "").strip())[-300:]
                    raise common.Fail(f"Byggsteget ({bcmd}) misslyckades före förhandsvisning: {detail}")
            marker.write_text(commit + "\n", encoding="utf-8")

        # Stop any previous session for this project before launching the new container
        self.stop(pid)

        host_port = _free_loopback_port()
        cname = f"aistudio-prev-{os.getpid()}-{int(time.time() * 1000) % 10_000_000}"
        argv = [
            backend, "run", "--rm", "--name", cname,
            "--read-only",
            "--tmpfs", "/tmp:rw,exec,size=512m",
            "--cap-drop", "ALL",
            "--security-opt", "no-new-privileges",
            "--pids-limit", "256",
            "--memory", "1g",
            "--cpus", "1",
            "-e", "HOME=/tmp",
            "-e", "CI=1",
            "-e", "npm_config_ignore_scripts=true",
            "-p", f"127.0.0.1:{host_port}:{spec['container_port']}",
            "-v", f"{tree.resolve()}:/work:rw",
            "-w", "/work",
        ]
        if backend == "podman":
            argv += ["--userns", "keep-id"]
        else:
            argv += ["--user", f"{os.getuid()}:{os.getgid()}"]
        argv += [image, "sh", "-c", spec["start"]]

        log_path = preview_base / f"preview-{pid[:8]}.log"
        logf = log_path.open("wb")
        try:
            proc = subprocess.Popen(
                argv,
                stdin=subprocess.DEVNULL,
                stdout=logf,
                stderr=subprocess.STDOUT,
                start_new_session=True,
            )
        except OSError as e:
            logf.close()
            raise common.Fail(f"Kunde inte starta förhandsvisningscontainern: {e}") from None
        logf.close()

        sess = _PreviewSession(
            project_id=pid,
            commit=commit,
            backend=backend,
            container_name=cname,
            host_port=host_port,
            container_port=spec["container_port"],
            ready_path=spec["ready_path"],
            workdir=tree,
            proc=proc,
            log_path=log_path,
            started_at=time.monotonic(),
            last_used=time.monotonic(),
        )

        deadline = time.monotonic() + float(spec["ready_timeout"])
        ready = False
        while time.monotonic() < deadline:
            if proc.poll() is not None:
                break
            if _probe_http(host_port, spec["ready_path"]):
                ready = True
                break
            time.sleep(0.25)

        if not ready:
            self._kill_session(sess)
            tail = ""
            try:
                tail = common.redact(log_path.read_text(encoding="utf-8", errors="replace").strip())[-350:]
            except OSError:
                pass
            raise common.Fail(f"Appen svarade inte inom {spec['ready_timeout']} s." + (f" Logg: {tail}" if tail else ""))

        with self._lock:
            self._sessions[pid] = sess
        return {"ok": True, "url": f"/preview/{pid}/", "running": True}


_DROP_REQ_HEADERS = {
    "host", "connection", "keep-alive", "proxy-authenticate", "proxy-authorization",
    "te", "trailers", "transfer-encoding", "upgrade", "accept-encoding",
    "x-aistudio-token",
}
_DROP_RESP_HEADERS = {
    "connection", "keep-alive", "proxy-authenticate", "proxy-authorization",
    "te", "trailers", "transfer-encoding", "upgrade", "content-length",
    "content-security-policy", "x-frame-options", "referrer-policy",
}


def proxy_http_request(
    sess: _PreviewSession,
    prefix: str,
    method: str,
    rel_path: str,
    query: str,
    req_headers,
    req_body: bytes,
    client_origin: str,
) -> tuple[int, list[tuple[str, str]], bytes]:
    """Forward one HTTP request to the local preview container and rewrite HTML/cookies/CSP safely."""
    clean_path = "/" + rel_path.lstrip("/")
    if query:
        clean_path += "?" + query
    fwd_headers: dict[str, str] = {}
    for k, v in req_headers.items():
        lk = k.lower()
        if lk in _DROP_REQ_HEADERS:
            continue
        if lk == "origin":
            fwd_headers["Origin"] = f"http://127.0.0.1:{sess.container_port}"
        elif lk == "referer":
            fwd_headers["Referer"] = f"http://127.0.0.1:{sess.container_port}/"
        else:
            fwd_headers[k] = v
    fwd_headers["Host"] = f"127.0.0.1:{sess.container_port}"
    if req_body and "Content-Length" not in fwd_headers:
        fwd_headers["Content-Length"] = str(len(req_body))

    conn = http.client.HTTPConnection("127.0.0.1", sess.host_port, timeout=25)
    try:
        conn.request(method, clean_path, body=req_body if req_body else None, headers=fwd_headers)
        resp = conn.getresponse()
        raw_body = resp.read(MAX_PROXY_BODY_BYTES + 1)
        if len(raw_body) > MAX_PROXY_BODY_BYTES:
            return 502, [("Content-Type", "text/plain; charset=utf-8")], b"Preview response too large."
        status = resp.status
        resp_headers_raw = resp.getheaders()
    except OSError:
        return 502, [("Content-Type", "text/plain; charset=utf-8")], b"Preview server did not respond."
    finally:
        try:
            conn.close()
        except Exception:
            pass

    content_type = ""
    out_headers: list[tuple[str, str]] = []
    for k, v in resp_headers_raw:
        lk = k.lower()
        if lk in _DROP_RESP_HEADERS:
            continue
        if lk == "content-type":
            content_type = v
            out_headers.append((k, v))
        elif lk == "set-cookie":
            out_headers.append(("Set-Cookie", rewrite_set_cookie(v, prefix)))
        elif lk == "location":
            out_headers.append(("Location", rewrite_location(v, prefix, sess.container_port)))
        else:
            out_headers.append((k, v))

    body = raw_body
    if method != "HEAD" and "text/html" in content_type.lower():
        body = rewrite_html_for_prefix(body, prefix)

    out_headers.append(("Content-Length", str(len(body))))
    out_headers.append(("Cache-Control", "no-store"))
    out_headers.append(("X-Content-Type-Options", "nosniff"))
    out_headers.append(("X-Frame-Options", "DENY"))
    out_headers.append(("Referrer-Policy", "same-origin"))
    if client_origin:
        out_headers.append(("Content-Security-Policy", build_preview_csp(client_origin, prefix)))
    return status, out_headers, body
