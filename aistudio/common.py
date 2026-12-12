"""Shared helpers: output, paths, hashing, redaction, environments and commands with hard time limits."""
from __future__ import annotations

import datetime as _dt
import hashlib
import json
import os
import re
import select
import signal
import subprocess
import sys
import time
from dataclasses import dataclass
from pathlib import Path


def _version() -> str:
    try:
        from ._version import VERSION as v  # written into the engine when it is built
        return v
    except ImportError:
        here = Path(__file__).resolve().parent.parent
        f = here / "VERSION"
        if f.exists():
            return f.read_text(encoding="utf-8").strip()
        m = here.parent / "MANIFEST.json"  # an engine built by an older engine
        try:
            return json.loads(m.read_text(encoding="utf-8")).get("version", "0.0.0")
        except (OSError, ValueError):
            return "0.0.0"


VERSION = _version()


def out(msg: str = "") -> None:
    try:
        print(msg, flush=True)
    except BrokenPipeError:  # output piped into head and closed
        try:
            sys.stdout = open(os.devnull, "w")
        except OSError:
            pass


def err(msg: str) -> None:
    print(msg, file=sys.stderr, flush=True)


class Fail(Exception):
    """A user-facing error: the CLI prints the message and exits with code 2."""


def now() -> float:
    return time.time()


def stamp(t: float | None = None) -> str:
    return _dt.datetime.fromtimestamp(t if t is not None else time.time()).strftime("%Y-%m-%d %H:%M:%S")


def home() -> Path:
    """AI Studio's own directory. Outside every project, so agents never get write access to it."""
    return Path(os.environ.get("AISTUDIO_HOME") or (Path.home() / ".aistudio")).expanduser()


def sha256_bytes(data: bytes) -> str:
    return hashlib.sha256(data).hexdigest()


def sha256_file(path: Path) -> str:
    h = hashlib.sha256()
    with open(path, "rb") as f:
        for chunk in iter(lambda: f.read(1 << 20), b""):
            h.update(chunk)
    return h.hexdigest()


def read_json(path: Path, default=None):
    try:
        return json.loads(Path(path).read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return default


def write_json(path: Path, data) -> None:
    path = Path(path)
    path.parent.mkdir(parents=True, exist_ok=True)
    tmp = path.with_suffix(path.suffix + ".tmp")
    tmp.write_text(json.dumps(data, indent=2, ensure_ascii=False) + "\n", encoding="utf-8")
    os.replace(tmp, path)


# --------------------------------------------------------------------------- secrets and redaction
# Credential shapes. Used to redact logs and to stop commits that carry a credential.
SECRET_PATTERNS = {
    "anthropic-key": r"sk-ant-[A-Za-z0-9_\-]{16,}",
    "openai-key": r"sk-(?:proj-)?[A-Za-z0-9_\-]{20,}",
    "jwt": r"eyJ[A-Za-z0-9_\-]{8,}\.eyJ[A-Za-z0-9_\-]{8,}\.[A-Za-z0-9_\-]{8,}",
    "google-access-token": r"ya29\.[A-Za-z0-9_\-]{20,}",
    "google-refresh-token": r"1//0[A-Za-z0-9_\-]{30,}",
    "github-token": r"gh[pousr]_[A-Za-z0-9]{30,}",
    "aws-key": r"AKIA[0-9A-Z]{16}",
    "private-key": r"-----BEGIN [A-Z ]*PRIVATE KEY-----",
    "assignment": r"(?i)\b(?:api[_-]?key|access[_-]?token|refresh[_-]?token|client[_-]?secret|password)\b\s*[:=]\s*[\"']?[A-Za-z0-9_\-/+=]{16,}",
}
_SECRET_RE = {name: re.compile(p) for name, p in SECRET_PATTERNS.items()}


def secret_hits(text: str) -> list:
    return [name for name, rx in _SECRET_RE.items() if rx.search(text or "")]


def redact(text: str) -> str:
    for rx in _SECRET_RE.values():
        text = rx.sub("[REDACTED]", text or "")
    return text


ANSI_RE = re.compile(r"\x1b\[[0-9;?]*[ -/]*[@-~]|\x1b\][^\x07]*\x07|\r")


def strip_ansi(text: str) -> str:
    return ANSI_RE.sub("", text or "")


# --------------------------------------------------------------------------- environments
# Variables an agent CLI may see. Everything else is dropped, so no API key can switch a CLI to billed API use.
SAFE_ENV_KEYS = {
    "PATH", "HOME", "USER", "LOGNAME", "SHELL", "LANG", "LC_ALL", "LC_CTYPE", "TERM", "TZ", "TMPDIR",
    "XDG_RUNTIME_DIR", "XDG_CONFIG_HOME", "XDG_DATA_HOME", "XDG_CACHE_HOME", "XDG_STATE_HOME",
    "DBUS_SESSION_BUS_ADDRESS", "DISPLAY", "WAYLAND_DISPLAY", "BROWSER",
    "HTTPS_PROXY", "HTTP_PROXY", "NO_PROXY", "https_proxy", "http_proxy", "no_proxy",
    "SSL_CERT_FILE", "SSL_CERT_DIR", "NODE_EXTRA_CA_CERTS", "REQUESTS_CA_BUNDLE",
    "CODEX_HOME", "CLAUDE_CONFIG_DIR", "WSL_DISTRO_NAME", "WSLENV", "WSL_INTEROP",
    "AISTUDIO_FAKE_SCRIPT", "AISTUDIO_FAKE_LOG", "AISTUDIO_FAKE_STATE", "AISTUDIO_FAKE_VERSION",
}
BILLING_KEYS = {
    "ANTHROPIC_API_KEY", "ANTHROPIC_AUTH_TOKEN", "ANTHROPIC_BASE_URL", "CLAUDE_CODE_OAUTH_TOKEN",
    "CLAUDE_CODE_USE_BEDROCK", "CLAUDE_CODE_USE_VERTEX", "CLAUDE_CODE_USE_FOUNDRY",
    "OPENAI_API_KEY", "OPENAI_BASE_URL", "CODEX_API_KEY", "CODEX_ACCESS_TOKEN", "AZURE_OPENAI_API_KEY",
    "GEMINI_API_KEY", "GOOGLE_API_KEY", "GOOGLE_APPLICATION_CREDENTIALS", "GOOGLE_GENAI_USE_VERTEXAI",
    "AWS_ACCESS_KEY_ID", "AWS_SECRET_ACCESS_KEY", "AWS_SESSION_TOKEN", "AWS_PROFILE",
}


HOST_CREDENTIAL_KEYS = {
    "GH_TOKEN", "GITHUB_TOKEN", "GITHUB_PAT", "GH_ENTERPRISE_TOKEN",
    "SSH_AUTH_SOCK", "SSH_AGENT_PID",
}


def agent_env(extra: dict | None = None) -> dict:
    env = {k: v for k, v in os.environ.items() if k in SAFE_ENV_KEYS}
    env.update(NO_COLOR="1", FORCE_COLOR="0", CI="1")
    for k, v in (extra or {}).items():
        env[k] = v
    leaked = (BILLING_KEYS | HOST_CREDENTIAL_KEYS) & set(env)
    if leaked:  # defensive: the allowlist never adds them, an extra dict must not either
        raise Fail(f"refusing to start an agent with host or billing credentials in its environment: {sorted(leaked)}")
    return env


def billing_keys_in_environment() -> list:
    return sorted(k for k in BILLING_KEYS if os.environ.get(k))


# --------------------------------------------------------------------------- commands with hard time limits
@dataclass
class Run:
    code: int
    stdout: str
    stderr: str
    timed_out: bool
    secs: float


def _kill_group(proc: subprocess.Popen) -> None:
    try:
        pgid = os.getpgid(proc.pid)
    except OSError:
        return
    for sig, wait in ((signal.SIGTERM, 3.0), (signal.SIGKILL, 2.0)):
        try:
            os.killpg(pgid, sig)
        except OSError:
            return
        end = time.time() + wait
        while time.time() < end and proc.poll() is None:
            time.sleep(0.05)
        if proc.poll() is not None:
            return


def run(argv, cwd=None, timeout: float = 60, env: dict | None = None, input_text: str | None = None,
        on_line=None) -> Run:
    """Run a command in its own process group. Past the time limit the whole group is killed."""
    started = time.monotonic()
    try:
        proc = subprocess.Popen(
            [str(a) for a in argv], cwd=str(cwd) if cwd else None, env=env,
            stdin=subprocess.PIPE if input_text is not None else subprocess.DEVNULL,
            stdout=subprocess.PIPE, stderr=subprocess.PIPE, start_new_session=True,
        )
    except OSError as e:
        return Run(127, "", f"{argv[0]}: {e}", False, 0.0)
    if on_line is None:
        try:
            so, se = proc.communicate(input=input_text.encode("utf-8") if input_text is not None else None,
                                      timeout=timeout)
            timed_out = False
        except subprocess.TimeoutExpired:
            _kill_group(proc)
            try:
                so, se = proc.communicate(timeout=5)
            except (subprocess.TimeoutExpired, ValueError):
                so, se = b"", b""
            timed_out = True
        code = proc.returncode if proc.returncode is not None else -9
        return Run(code if not timed_out else -9, (so or b"").decode("utf-8", "replace"),
                   (se or b"").decode("utf-8", "replace"), timed_out, time.monotonic() - started)

    # Streaming mode: feed stdin on a daemon thread and drain stdout/stderr concurrently via select.
    import threading
    if input_text is not None and proc.stdin is not None:
        def _feed():
            try:
                proc.stdin.write(input_text.encode("utf-8"))
                proc.stdin.flush()
            except OSError:
                pass
            finally:
                try:
                    proc.stdin.close()
                except OSError:
                    pass
        threading.Thread(target=_feed, daemon=True).start()

    out_fd = proc.stdout.fileno() if proc.stdout else None
    err_fd = proc.stderr.fileno() if proc.stderr else None
    watch = [fd for fd in (out_fd, err_fd) if fd is not None]
    out_chunks, err_chunks = [], []
    line_buf = ""
    timed_out = False
    deadline = started + float(timeout)
    try:
        while watch:
            left = deadline - time.monotonic()
            if left <= 0:
                timed_out = True
                break
            ready, _, _ = select.select(watch, [], [], min(left, 0.25))
            for fd in ready:
                try:
                    data = os.read(fd, 65536)
                except OSError:
                    data = b""
                if not data:
                    watch.remove(fd)
                    continue
                if fd == out_fd:
                    out_chunks.append(data)
                    line_buf += data.decode("utf-8", "replace")
                    while "\n" in line_buf:
                        ln, line_buf = line_buf.split("\n", 1)
                        try:
                            on_line(ln)
                        except Exception:
                            pass
                else:
                    err_chunks.append(data)
        if line_buf and not timed_out:
            try:
                on_line(line_buf)
            except Exception:
                pass
        if timed_out:
            _kill_group(proc)
        else:
            rem = max(0.5, deadline - time.monotonic())
            try:
                proc.wait(timeout=rem)
            except subprocess.TimeoutExpired:
                timed_out = True
                _kill_group(proc)
    finally:
        for pipe in (proc.stdout, proc.stderr):
            try:
                if pipe:
                    pipe.close()
            except OSError:
                pass
    code = proc.returncode if proc.returncode is not None else -9
    return Run(code if not timed_out else -9, b"".join(out_chunks).decode("utf-8", "replace"),
               b"".join(err_chunks).decode("utf-8", "replace"), timed_out, time.monotonic() - started)


def run_pty(argv, cwd=None, timeout: float = 60, env: dict | None = None) -> Run:
    """Run a command attached to a pseudo terminal, for CLIs that print nothing when stdout is a pipe."""
    import pty

    started = time.time()
    master, slave = pty.openpty()
    try:
        proc = subprocess.Popen([str(a) for a in argv], cwd=str(cwd) if cwd else None, env=env,
                                stdin=slave, stdout=slave, stderr=subprocess.PIPE, start_new_session=True)
    except OSError as e:
        os.close(master)
        os.close(slave)
        return Run(127, "", f"{argv[0]}: {e}", False, 0.0)
    os.close(slave)
    err_fd = proc.stderr.fileno() if proc.stderr else None
    watch = [master] + ([err_fd] if err_fd is not None else [])
    chunks, err_chunks, timed_out = [], [], False
    deadline = started + timeout
    try:
        while watch:
            left = deadline - time.time()
            if left <= 0:
                timed_out = True
                break
            ready, _, _ = select.select(watch, [], [], min(left, 0.5))
            if ready:
                for fd in ready:
                    try:
                        data = os.read(fd, 65536)
                    except OSError:
                        data = b""
                    if not data:
                        watch.remove(fd)
                    elif fd == master:
                        chunks.append(data)
                    else:
                        err_chunks.append(data)
            elif proc.poll() is not None:
                r2, _, _ = select.select(watch, [], [], 0.05)
                if not r2:
                    break
    finally:
        if timed_out or proc.poll() is None:
            _kill_group(proc)
        os.close(master)
        if proc.stderr:
            proc.stderr.close()
    proc.wait()
    return Run(-9 if timed_out else proc.returncode, strip_ansi(b"".join(chunks).decode("utf-8", "replace")),
               b"".join(err_chunks).decode("utf-8", "replace"), timed_out, time.time() - started)


# --------------------------------------------------------------------------- JSON helpers
def json_objects(text: str) -> list:
    t = strip_ansi(text or "").strip()
    if not t:
        return []
    try:
        v = json.loads(t)
        return [v] if isinstance(v, dict) else [x for x in v if isinstance(x, dict)] if isinstance(v, list) else []
    except ValueError:
        pass
    objs = []
    for line in t.splitlines():
        line = line.strip()
        if line.startswith("{"):
            try:
                v = json.loads(line)
                if isinstance(v, dict):
                    objs.append(v)
            except ValueError:
                continue
    return objs


def extract_json(text: str):
    """The last JSON object in a text: a fenced block, a bare object, or the whole text."""
    t = strip_ansi(text or "").strip()
    try:
        v = json.loads(t)
        if isinstance(v, dict):
            return v
    except ValueError:
        pass
    for m in reversed(list(re.finditer(r"```(?:json)?\s*(\{.*?\})\s*```", t, re.S))):
        try:
            return json.loads(m.group(1))
        except ValueError:
            continue
    depth, start, found = 0, None, None
    for i, ch in enumerate(t):
        if ch == "{":
            if depth == 0:
                start = i
            depth += 1
        elif ch == "}" and depth:
            depth -= 1
            if depth == 0 and start is not None:
                try:
                    found = json.loads(t[start:i + 1])
                except ValueError:
                    pass
    return found if isinstance(found, dict) else None


def schema_errors(schema: dict, value, path: str = "$") -> list:
    """A small JSON Schema subset: type, required, properties, items, enum, minItems, maxItems, minLength."""
    errs = []
    types = schema.get("type")
    if types:
        allowed = types if isinstance(types, list) else [types]
        pytypes = {"object": dict, "array": list, "string": str, "boolean": bool, "null": type(None)}
        ok = False
        for t in allowed:
            if t == "integer":
                ok = ok or (isinstance(value, int) and not isinstance(value, bool))
            elif t == "number":
                ok = ok or (isinstance(value, (int, float)) and not isinstance(value, bool))
            elif t in pytypes:
                ok = ok or isinstance(value, pytypes[t])
        if not ok:
            return [f"{path}: expected {allowed}"]
    if "enum" in schema and value not in schema["enum"]:
        errs.append(f"{path}: {value!r} not in {schema['enum']}")
    if isinstance(value, dict):
        for k in schema.get("required", []):
            if k not in value:
                errs.append(f"{path}: missing {k}")
        for k, sub in schema.get("properties", {}).items():
            if k in value:
                errs += schema_errors(sub, value[k], f"{path}.{k}")
    if isinstance(value, list):
        if "minItems" in schema and len(value) < schema["minItems"]:
            errs.append(f"{path}: fewer than {schema['minItems']} items")
        if "maxItems" in schema and len(value) > schema["maxItems"]:
            errs.append(f"{path}: more than {schema['maxItems']} items")
        if "items" in schema:
            for i, item in enumerate(value):
                errs += schema_errors(schema["items"], item, f"{path}[{i}]")
    if isinstance(value, str) and "minLength" in schema and len(value) < schema["minLength"]:
        errs.append(f"{path}: shorter than {schema['minLength']}")
    return errs


# --------------------------------------------------------------------------- reset times
def parse_reset(text: str, default_minutes: float = 60, now_dt: _dt.datetime | None = None):
    """When a usage limit lifts, from common CLI wordings. Returns an epoch time or None."""
    t = text or ""
    m = re.search(r"\|(\d{10})\b", t)
    if m:
        return float(m.group(1))
    m = re.search(r"(?i)(?:try again|retry|resets?|available again)\s+in\s+(?:about\s+)?(\d+)\s*(h|hours?|m|min|minutes?|s|sec|seconds?)", t)
    if m:
        n, unit = float(m.group(1)), m.group(2).lower()
        mult = 3600 if unit.startswith("h") else 60 if unit.startswith("m") else 1
        base = now_dt.timestamp() if now_dt is not None else time.time()
        return base + n * mult
    m = re.search(
        r"(?i)(?:resets?|try again|available)\s+(?:at\s+)?(\d{1,2})(?::(\d{2}))?\s*(am|pm)?"
        r"(?:\s*\(([A-Za-z0-9_/+.\-]+)\))?",
        t,
    )
    if m:
        hour, minute, ampm = int(m.group(1)), int(m.group(2) or 0), (m.group(3) or "").lower()
        tz_name = m.group(4)
        if ampm == "pm" and hour < 12:
            hour += 12
        if ampm == "am" and hour == 12:
            hour = 0
        if hour < 24 and minute < 60:
            tz = None
            if tz_name:
                try:
                    from zoneinfo import ZoneInfo
                    tz = ZoneInfo(tz_name)
                except Exception:
                    tz = None
            if now_dt is not None:
                n = now_dt.astimezone(tz) if (tz and now_dt.tzinfo) else (
                    now_dt.replace(tzinfo=tz) if tz else now_dt
                )
            else:
                n = _dt.datetime.now(tz) if tz else _dt.datetime.now()
            target = n.replace(hour=hour, minute=minute, second=0, microsecond=0)
            if target <= n:
                target += _dt.timedelta(days=1)
            return target.timestamp()
    return None


# --------------------------------------------------------------------------- notifications
_NTFY_URL_RE = re.compile(r"^https://ntfy\.sh/([A-Za-z0-9._-]{3,80})$")
_NTFY_TOPIC_RE = re.compile(r"^[A-Za-z0-9._-]{3,80}$")


def normalize_ntfy_target(raw: str) -> str:
    """Validate and normalize an ntfy.sh topic or URL. Returns '' when empty, raises Fail if invalid."""
    val = (raw or "").strip()
    if not val:
        return ""
    if _NTFY_URL_RE.fullmatch(val):
        return val
    if _NTFY_TOPIC_RE.fullmatch(val):
        return f"https://ntfy.sh/{val}"
    raise Fail("Ogiltig ntfy-adress. Ange ett ämnesnamn (t.ex. aistudio-mittnamn) eller https://ntfy.sh/<ämne>.")


def send_notification(tmpl: str, message: str, *, allow_command: bool = True) -> tuple[bool, str]:
    """Send a push notification via ntfy.sh HTTPS POST or (if allow_command) a configured CLI template."""
    clean = (tmpl or "").strip()
    if not clean:
        return False, "Ingen notis-kanal är konfigurerad."
    msg = redact(str(message or ""))[:300]
    if _NTFY_URL_RE.fullmatch(clean):
        import urllib.error
        import urllib.request
        req = urllib.request.Request(
            clean,
            data=msg.encode("utf-8"),
            headers={"Title": "AI Studio", "Content-Type": "text/plain; charset=utf-8"},
            method="POST",
        )
        try:
            with urllib.request.urlopen(req, timeout=10) as resp:
                if 200 <= getattr(resp, "status", 200) < 300:
                    return True, "Pushnotis skickad."
                return False, f"ntfy svarade med HTTP {getattr(resp, 'status', '?')}."
        except (urllib.error.URLError, TimeoutError, OSError) as e:
            return False, f"Kunde inte nå ntfy.sh: {e}"
    if not allow_command:
        return False, "Endast ntfy.sh-notiser kan testas direkt från webbgränssnittet."
    import shlex
    try:
        argv = [t.replace("{message}", msg) for t in shlex.split(clean)]
    except ValueError:
        return False, "Ogiltig notis-mall."
    if not argv or not shutil.which(argv[0]):
        return False, "Notis-kommandot hittades inte i PATH."
    r = run(argv, timeout=20)
    return (r.code == 0, "Notis skickad." if r.code == 0 else "Notis-kommandot misslyckades.")
