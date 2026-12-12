"""Adapters for the official agent CLIs. Each run is fresh, headless, and unable to execute commands.

claude: --restricted removes every code-running tool, ignores user, project and local settings files and
        confines the file tools to the working directory.
codex:  the shell tools are disabled, user config and execpolicy rules are ignored, and the sandbox is
        workspace-write or read-only.
gemini: agy in headless mode, where commands without an allow rule are soft-denied.
None of them gets an API key, so none can fall back to billed API use.
"""
from __future__ import annotations

import copy
import json
import re
import shutil
import sys
import uuid
from dataclasses import dataclass, field
from pathlib import Path

from .common import (agent_env, extract_json, json_objects, parse_reset, redact, run, run_pty, schema_errors,
                     strip_ansi)

AUTH_RX = re.compile(r"(?i)authentication (?:error|required|failed)|not (?:logged|signed) in|please run /login|"
                     r"log ?in required|unauthori[sz]ed|\b401\b|invalid api key|re-?authenticate|oauth token")
QUOTA_RX = re.compile(
    r"(?i)usage limit|rate.?limit|quota|limit reached|too many requests|\b429\b|"
    r"hit (?:your|the)\s+(?:\d+-?(?:hour|day|week)\s+)?limit|\b(?:5-hour|weekly|session)\s+limit\b|"
    r"resets?\s+(?:at\s+|in\s+)?\d{1,2}(?::\d{2})?\s*(?:am|pm)?|"
    r"resets? (?:at|in)|try again (?:in|at|later)|exceeded your|out of (?:credits|usage)"
)
NETWORK_RX = re.compile(r"(?i)connection (?:refused|reset|failed|error)|network|proxy|dns|getaddrinfo|"
                        r"stream disconnected|reconnecting|econnreset|etimedout|service unavailable|\b50[234]\b")


@dataclass
class AgentResult:
    agent: str
    role: str
    ok: bool
    text: str = ""
    structured: dict | None = None
    usage: dict = field(default_factory=dict)
    kind: str | None = None  # auth, quota, timeout, network, invalid, error
    reset: float | None = None
    secs: float = 0.0
    code: int = 0
    session: str | None = None
    model: str | None = None
    detail: str = ""


def classify_failure(text: str) -> str:
    if AUTH_RX.search(text):
        return "auth"
    if QUOTA_RX.search(text):
        return "quota"
    if NETWORK_RX.search(text):
        return "network"
    return "error"


def strict_json_schema(schema: dict) -> dict:
    """Normalize a JSON Schema recursively for OpenAI/Codex strict structured output mode.

    Every object node gets additionalProperties=False and includes all its properties in required.
    Properties that were originally optional become nullable so the model may return null.
    """
    node = copy.deepcopy(schema)

    def _norm(s):
        if not isinstance(s, dict):
            return
        t = s.get("type")
        is_obj = t == "object" or (isinstance(t, list) and "object" in t) or "properties" in s
        if is_obj:
            s["additionalProperties"] = False
            props = s.get("properties")
            if isinstance(props, dict):
                orig_req = set(s.get("required") or [])
                s["required"] = list(props.keys())
                for k, sub in props.items():
                    _norm(sub)
                    if k not in orig_req and isinstance(sub, dict) and "type" in sub:
                        st = sub["type"]
                        if isinstance(st, str) and st != "null":
                            sub["type"] = [st, "null"]
                        elif isinstance(st, list) and "null" not in st:
                            sub["type"] = st + ["null"]
        if "items" in s:
            _norm(s["items"])
        for comb in ("anyOf", "oneOf", "allOf"):
            if isinstance(s.get(comb), list):
                for branch in s[comb]:
                    _norm(branch)

    _norm(node)
    return node


def _strip_optional_nulls(value, schema: dict):
    """Drop None values for properties that were optional in the original schema."""
    if not isinstance(schema, dict):
        return value
    if isinstance(value, dict):
        req = set(schema.get("required") or [])
        props = schema.get("properties") or {}
        cleaned = {}
        for k, v in value.items():
            if v is None and k not in req:
                continue
            cleaned[k] = _strip_optional_nulls(v, props.get(k)) if k in props else v
        return cleaned
    if isinstance(value, list) and isinstance(schema.get("items"), dict):
        return [_strip_optional_nulls(x, schema["items"]) for x in value]
    return value


def _short_path(val) -> str:
    s = str(val or "").strip()
    if len(s) > 70:
        return "…" + s[-67:]
    return s


def _summarize_tool_step(name: str, inp) -> tuple[str, str] | None:
    low = (name or "").strip().lower()
    args = inp if isinstance(inp, dict) else {}
    target = _short_path(args.get("file_path") or args.get("path") or args.get("pattern") or args.get("query") or "")
    if any(k in low for k in ("read", "glob", "list", "grep", "search")):
        verb = "Söker i" if ("grep" in low or "search" in low) else ("Listar" if "list" in low or "glob" in low else "Läser")
        return "tool", f"{verb} {target}".strip()
    if any(k in low for k in ("edit", "write", "patch", "replace")):
        return "edit", f"Ändrar {target}".strip() if target else "Redigerar kod"
    if low:
        return "tool", f"{low} {target}".strip()
    return None


def parse_claude_stream_line(line: str) -> dict | None:
    """Extract a concise, redacted live progress event from one Claude stream-json line."""
    line = (line or "").strip()
    if not line or not line.startswith("{"):
        return None
    try:
        obj = json.loads(line)
    except ValueError:
        return None
    if not isinstance(obj, dict):
        return None
    if obj.get("type") == "assistant":
        msg = obj.get("message") or {}
        for block in (msg.get("content") or []):
            if not isinstance(block, dict):
                continue
            btype = block.get("type")
            if btype == "tool_use":
                step = _summarize_tool_step(str(block.get("name") or ""), block.get("input"))
                if step:
                    return {"kind": step[0], "text": redact(step[1])[:220]}
            elif btype in ("thinking", "text"):
                txt = str(block.get("thinking") or block.get("text") or "").strip()
                if txt and not txt.startswith("{"):
                    first = " ".join(txt.splitlines()[:2]).strip()
                    if len(first) >= 8:
                        return {"kind": "thought", "text": redact(first)[:220]}
    return None


def parse_codex_stream_line(line: str) -> dict | None:
    """Extract a concise, redacted live progress event from one Codex --json event line."""
    line = (line or "").strip()
    if not line or not line.startswith("{"):
        return None
    try:
        obj = json.loads(line)
    except ValueError:
        return None
    if not isinstance(obj, dict):
        return None
    t = obj.get("type")
    if t in ("item.started", "item.completed"):
        item = obj.get("item") or {}
        itype = str(item.get("type") or "")
        if itype in ("mcp_tool_call", "function_call", "tool_call"):
            tname = str(item.get("tool") or item.get("name") or "")
            raw_args = item.get("arguments") or item.get("input") or {}
            if isinstance(raw_args, str):
                try:
                    raw_args = json.loads(raw_args)
                except ValueError:
                    raw_args = {}
            step = _summarize_tool_step(tname, raw_args)
            if step:
                return {"kind": step[0], "text": redact(step[1])[:220]}
        elif itype in ("file_change", "patch"):
            changes = item.get("changes") or []
            paths = [_short_path(c.get("path")) for c in changes if isinstance(c, dict) and c.get("path")]
            if paths:
                return {"kind": "edit", "text": redact("Ändrar " + ", ".join(paths[:3]))[:220]}
        elif itype in ("reasoning", "agent_message", "assistant_message"):
            txt = str(item.get("text") or "").strip()
            if not txt and isinstance(item.get("summary"), list):
                txt = " ".join(str(x) for x in item["summary"] if x).strip()
            if txt and not txt.startswith("{"):
                first = " ".join(txt.splitlines()[:2]).strip()
                if len(first) >= 8:
                    return {"kind": "thought", "text": redact(first)[:220]}
    return None


class Adapter:
    vendor = ""
    default_bin = ""

    def __init__(self, cfg: dict | None = None):
        self.cfg = cfg or {}
        self.bin = self.cfg.get("bin") or self.default_bin

    @property
    def name(self) -> str:
        return self.vendor

    def installed(self) -> bool:
        return bool(shutil.which(self.bin))

    def version(self) -> str:
        r = run([self.bin, "--version"], timeout=30, env=agent_env())
        return (r.stdout or r.stderr).strip().splitlines()[0] if r.code == 0 and (r.stdout or r.stderr).strip() else ""

    def auth_status(self) -> tuple:
        raise NotImplementedError

    def invoke(self, role: str, write: bool, prompt: str, cwd: Path, timeout: float,
               schema: dict | None = None, on_event=None) -> AgentResult:
        raise NotImplementedError

    # shared post-processing
    def _finish(self, res: AgentResult, schema: dict | None) -> AgentResult:
        if res.ok and schema is not None:
            obj = res.structured if isinstance(res.structured, dict) else extract_json(res.text)
            if isinstance(obj, dict):
                obj = _strip_optional_nulls(obj, schema)
            errs = schema_errors(schema, obj) if obj is not None else ["no JSON object in the reply"]
            if errs:
                res.ok, res.kind, res.detail = False, "invalid", "; ".join(errs[:5])
            else:
                res.structured = obj
        if not res.ok and res.kind == "quota":
            res.reset = parse_reset(res.detail + "\n" + res.text)
        res.text = redact(res.text)
        res.detail = redact(res.detail)
        return res


class Claude(Adapter):
    vendor, default_bin = "claude", "claude"

    def auth_status(self) -> tuple:
        r = run([self.bin, "auth", "status", "--json"], timeout=30, env=agent_env())
        objs = json_objects(r.stdout)
        if objs:
            ok = bool(objs[0].get("loggedIn"))
            method = str(objs[0].get("authMethod") or "?")
            if ok and method.lower() in ("apikey", "api_key", "api-key", "console"):
                return False, f"signed in via billed {method}; use subscription sign-in (claude auth login --claudeai)"
            return ok, method if ok else "not signed in (run: claude auth login --claudeai)"
        return None, (r.stderr or r.stdout).strip()[:200] or "unknown"

    def argv(self, write: bool, schema: dict | None, *, stream: bool = False) -> list:
        fmt = ["stream-json", "--verbose"] if stream else ["json"]
        a = [self.bin, "-p", "--output-format", *fmt, "--restricted", "--strict-mcp-config",
             "--permission-prompts", "none", "--no-session-persistence"]
        if write:
            a += ["--permission-mode", "acceptEdits", "--tools", "Read,Edit,Write,Glob,Grep"]
        else:
            a += ["--permission-mode", "dontAsk", "--tools", "Read,Glob,Grep"]
        if self.cfg.get("model"):
            a += ["--model", self.cfg["model"]]
        if self.cfg.get("effort"):
            a += ["--effort", self.cfg["effort"]]
        if schema is not None:
            a += ["--json-schema", json.dumps(schema)]
        return a

    def invoke(self, role, write, prompt, cwd, timeout, schema=None, on_event=None):
        import os
        use_stream = bool(on_event is not None and not os.environ.get("AISTUDIO_FAKE_SCRIPT"))

        def _on_line(ln: str):
            ev = parse_claude_stream_line(ln)
            if ev and on_event:
                on_event(ev)

        r = run(self.argv(write, schema, stream=use_stream), cwd=cwd, timeout=timeout, env=agent_env(),
                input_text=prompt, on_line=_on_line if use_stream else None)
        res = AgentResult(self.vendor, role, False, secs=r.secs, code=r.code)
        if r.timed_out:
            res.kind, res.detail = "timeout", f"no answer within {timeout:.0f} s"
            return self._finish(res, schema)
        objs = [o for o in json_objects(r.stdout) if o.get("type") == "result" or "result" in o]
        o = objs[-1] if objs else {}
        res.text = str(o.get("result") or "")
        res.structured = o.get("structured_output") if isinstance(o.get("structured_output"), dict) else None
        res.session = o.get("session_id")
        u = o.get("usage") or {}
        if u:
            res.usage = {"input_tokens": int(u.get("input_tokens", 0)) + int(u.get("cache_read_input_tokens", 0))
                         + int(u.get("cache_creation_input_tokens", 0)),
                         "output_tokens": int(u.get("output_tokens", 0)),
                         "cost_estimate_usd": o.get("total_cost_usd"), "reported": True}
        models = list((o.get("modelUsage") or {}).keys())
        res.model = models[0] if models else None
        res.usage["model"] = res.model
        failed = r.code != 0 or bool(o.get("is_error")) or not objs
        if failed:
            res.detail = (res.text + "\n" + r.stderr).strip()[:1500] or "no result"
            res.kind = classify_failure(res.detail)
            return self._finish(res, schema)
        res.ok = True
        return self._finish(res, schema)


def _mcp_ro_spec(cwd: Path) -> tuple[str, list[str], dict[str, str]]:
    """Return (command, args, env) to launch AI Studio's read-only stdio MCP server for cwd."""
    root = str(Path(cwd).resolve())
    pkg_parent = Path(__file__).resolve().parent.parent
    if pkg_parent.is_file():  # running from aistudio.pyz zipapp
        return sys.executable, ["-I", str(pkg_parent), "_mcp-ro", root], {}
    return sys.executable, ["-m", "aistudio", "_mcp-ro", root], {"PYTHONPATH": str(pkg_parent)}


class Codex(Adapter):
    vendor, default_bin = "codex", "codex"

    def auth_status(self) -> tuple:
        r = run([self.bin, "login", "status"], timeout=30, env=agent_env())
        txt = (r.stdout + r.stderr).strip()
        if re.search(r"(?i)not logged in", txt):
            return False, "not signed in (run: codex login --device-auth)"
        if r.code == 0 and re.search(r"(?i)logged in", txt):
            return True, txt.splitlines()[0][:120]
        return None, txt[:200] or "unknown"

    def argv(self, write: bool, schema_file: Path | None, last_file: Path, cwd: Path | None = None) -> list:
        a = [self.bin, "exec", "--json", "--ephemeral", "--skip-git-repo-check", "--ignore-user-config",
             "--ignore-rules", "--sandbox", "workspace-write" if write else "read-only",
             "--disable", "shell_tool", "--disable", "unified_exec", "-o", str(last_file)]
        mcp_cmd, mcp_args, mcp_env = _mcp_ro_spec(cwd or Path.cwd())
        a += [
            "-c", f"mcp_servers.aistudio_ro.command={json.dumps(mcp_cmd)}",
            "-c", f"mcp_servers.aistudio_ro.args={json.dumps(mcp_args)}",
            "-c", 'mcp_servers.aistudio_ro.default_tools_approval_mode="approve"',
            "-c", "mcp_servers.aistudio_ro.required=true",
            "-c", "mcp_servers.aistudio_ro.startup_timeout_sec=15",
        ]
        for k, v in mcp_env.items():
            a += ["-c", f"mcp_servers.aistudio_ro.env.{k}={json.dumps(v)}"]
        if self.cfg.get("model"):
            a += ["-m", self.cfg["model"]]
        if self.cfg.get("effort"):
            a += ["-c", f'model_reasoning_effort="{self.cfg["effort"]}"']
        if schema_file:
            a += ["--output-schema", str(schema_file)]
        return a + ["-"]

    def invoke(self, role, write, prompt, cwd, timeout, schema=None, on_event=None):
        tmp = Path(cwd) / ".aistudio-run"
        tmp.mkdir(exist_ok=True)
        last = tmp / f"codex-{uuid.uuid4().hex[:8]}.txt"
        schema_file = None
        if schema is not None:
            schema_file = tmp / f"schema-{uuid.uuid4().hex[:8]}.json"
            schema_file.write_text(json.dumps(strict_json_schema(schema)), encoding="utf-8")
        codex_prompt = (
            prompt.rstrip()
            + "\n\n[Workspace reading: Shell tools are disabled. Use the read-only MCP tools from `aistudio_ro` "
            "(`read_file`, `list_files`, `grep_files`) to read and search files in the working directory.]\n"
        )

        def _on_line(ln: str):
            ev = parse_codex_stream_line(ln)
            if ev and on_event:
                on_event(ev)

        r = run(self.argv(write, schema_file, last, cwd=cwd), cwd=cwd, timeout=timeout, env=agent_env(),
                input_text=codex_prompt, on_line=_on_line if on_event else None)
        res = AgentResult(self.vendor, role, False, secs=r.secs, code=r.code)
        if r.timed_out:
            res.kind, res.detail = "timeout", f"no answer within {timeout:.0f} s"
            return self._finish(res, schema)
        texts, errors, usage = [], [], {}
        for o in json_objects(r.stdout):
            t = o.get("type")
            if t == "thread.started":
                res.session = o.get("thread_id")
            elif t == "item.completed":
                item = o.get("item") or {}
                if item.get("type") in ("agent_message", "assistant_message") and item.get("text"):
                    texts.append(item["text"])
            elif t == "turn.completed":
                u = o.get("usage") or {}
                usage = {"input_tokens": int(u.get("input_tokens", 0)), "output_tokens": int(u.get("output_tokens", 0)),
                         "cached_input_tokens": int(u.get("cached_input_tokens", 0)), "reported": True}
            elif t in ("error", "turn.failed"):
                msg = o.get("message") or (o.get("error") or {}).get("message") or json.dumps(o)
                errors.append(str(msg))
        if last.exists():
            res.text = last.read_text(encoding="utf-8", errors="replace").strip()
        if not res.text and texts:
            res.text = texts[-1]
        res.usage = usage
        if r.code != 0 or not res.text:
            res.detail = ("\n".join(errors[-3:]) + "\n" + r.stderr[-1500:]).strip() or "no final message"
            res.kind = classify_failure(res.detail)
            return self._finish(res, schema)
        res.ok = True
        return self._finish(res, schema)


AGY_ISOLATE_SCRIPT = r'''
set -e
mount --make-rprivate / 2>/dev/null || true
RESOLV=$(cat /etc/resolv.conf 2>/dev/null || true)
RESOLV_TARGET=$(readlink -m /etc/resolv.conf 2>/dev/null || echo /etc/resolv.conf)
mount -t tmpfs -o size=64m,mode=755 tmpfs /mnt
mkdir -p /mnt/work /mnt/gemini /mnt/agcfg
mount --bind "$AIS_WORK" /mnt/work
[ -d "$AIS_GEMINI" ] && mount --bind "$AIS_GEMINI" /mnt/gemini
[ -d "$AIS_AGCFG" ] && mount --bind "$AIS_AGCFG" /mnt/agcfg
i=0
for d in $(echo "$AIS_BIN_DIRS" | tr ':' ' '); do
  if [ -d "$d" ]; then mkdir -p "/mnt/b$i" && mount --bind "$d" "/mnt/b$i"; fi
  i=$((i+1))
done
for d in "$AIS_HOME" /root /home /run /var/run /media /srv /tmp /var/tmp; do
  if [ -d "$d" ] && [ ! -L "$d" ]; then mount -t tmpfs -o size=256m,mode=1777 tmpfs "$d" 2>/dev/null || true; fi
done
if [ -n "$RESOLV" ] && [ ! -e /etc/resolv.conf ]; then
  mkdir -p "$(dirname "$RESOLV_TARGET")" && printf '%s\n' "$RESOLV" > "$RESOLV_TARGET"
fi
mkdir -p "$AIS_HOME/.gemini" "$AIS_HOME/.config/antigravity"
[ -d "$AIS_GEMINI" ] || true
mount --bind /mnt/gemini "$AIS_HOME/.gemini" 2>/dev/null || true
mount --bind /mnt/agcfg "$AIS_HOME/.config/antigravity" 2>/dev/null || true
i=0
for d in $(echo "$AIS_BIN_DIRS" | tr ':' ' '); do
  if [ -d "/mnt/b$i" ]; then
    mkdir -p "$d" && mount --bind "/mnt/b$i" "$d" && mount -o remount,bind,ro "$d" 2>/dev/null || true
  fi
  i=$((i+1))
done
cd /mnt/work
HOME="$AIS_HOME" exec "$@"
'''


def _agy_unshare_flag() -> str | None:
    if not shutil.which("unshare"):
        return None
    for flag in ("--map-root-user", "--map-current-user"):
        r = run(["unshare", flag, "--mount", "--pid", "--fork", "--mount-proc", "--kill-child",
                 "sh", "-c", "mount -t tmpfs tmpfs /mnt && true"], timeout=15)
        if r.code == 0:
            return flag
    return None


class Gemini(Adapter):
    """Google Antigravity CLI (agy). The Gemini CLI no longer serves consumer accounts.

    Runs inside a Linux mount namespace exposing only cwd, the agy binary directory (ro),
    and ~/.gemini + ~/.config/antigravity so agy handles its own auth while all other host files
    (/home, /tmp, /mnt, /run) are completely masked. Shell commands are explicitly denied via --settings.
    """
    vendor, default_bin = "gemini", "agy"

    def auth_status(self) -> tuple:
        r = run([self.bin, "models"], timeout=60, env=agent_env())
        if r.code == 0:
            return True, "signed in (agy models answered)"
        txt = (r.stdout + r.stderr).strip()
        if AUTH_RX.search(txt):
            return False, "not signed in (run agy once interactively to sign in)"
        return None, txt[:200] or "unknown"

    def argv(self, write: bool, instruction: str, timeout: float, schema: dict | None) -> list:
        mode = self.cfg.get("write_mode", "accept-edits") if write else self.cfg.get("read_mode", "plan")
        deny = ["command(*)"] if write else ["command(*)", "write_file(*)"]
        settings = json.dumps({"permissions": {"deny": deny}})
        a = [self.bin, "-p", instruction, "--output-format", "json", "--print-timeout", f"{int(timeout)}s",
             "--settings", settings]
        if mode:
            a += ["--mode", mode]
        if self.cfg.get("model"):
            a += ["--model", self.cfg["model"]]
        if self.cfg.get("effort"):
            a += ["--effort", self.cfg["effort"]]
        if schema is not None:
            a += ["--json-schema", json.dumps(schema)]
        return a

    def _isolated_exec(self, argv: list, cwd: Path) -> tuple[list, dict]:
        flag = _agy_unshare_flag()
        if not flag:
            raise RuntimeError("unshare mount namespace is not available for agy filesystem isolation")
        resolved = shutil.which(argv[0]) or argv[0]
        bin_dirs = []
        for p in (Path(resolved).parent, Path(resolved).resolve().parent):
            s = str(p)
            if s.startswith(str(Path.home())) and s not in bin_dirs:
                bin_dirs.append(s)
        home_dir = Path.home()
        env = agent_env({
            "AIS_WORK": str(Path(cwd).resolve()),
            "AIS_HOME": str(home_dir),
            "AIS_GEMINI": str(home_dir / ".gemini"),
            "AIS_AGCFG": str(home_dir / ".config" / "antigravity"),
            "AIS_BIN_DIRS": ":".join(bin_dirs),
        })
        wrapped = ["unshare", flag, "--mount", "--pid", "--fork", "--mount-proc", "--kill-child",
                   "sh", "-c", AGY_ISOLATE_SCRIPT, "agy-iso", resolved, *argv[1:]]
        return wrapped, env

    def invoke(self, role, write, prompt, cwd, timeout, schema=None, on_event=None):
        import os
        tmp = Path(cwd) / ".aistudio-run"
        tmp.mkdir(exist_ok=True)
        pf = tmp / f"prompt-{uuid.uuid4().hex[:8]}.md"
        pf.write_text(prompt, encoding="utf-8")
        instruction = f"Read the file .aistudio-run/{pf.name} and follow its instructions exactly."
        argv = self.argv(write, instruction, timeout, schema)
        runner = run_pty if self.cfg.get("pty") else run
        isolate = bool(self.cfg.get("isolate", True)) and not os.environ.get("AISTUDIO_FAKE_SCRIPT")
        if isolate:
            try:
                run_argv, run_env = self._isolated_exec(argv, cwd)
            except RuntimeError as e:
                res = AgentResult(self.vendor, role, False, kind="error", detail=str(e))
                return self._finish(res, schema)
        else:
            run_argv, run_env = argv, agent_env()
        r = runner(run_argv, cwd=cwd, timeout=timeout + 30, env=run_env)
        res = AgentResult(self.vendor, role, False, secs=r.secs, code=r.code)
        if r.timed_out:
            res.kind, res.detail = "timeout", f"no answer within {timeout:.0f} s"
            return self._finish(res, schema)
        objs = json_objects(r.stdout)
        o = objs[-1] if objs else {}
        res.text = str(o.get("response") or (strip_ansi(r.stdout).strip() if not objs else ""))
        res.structured = o.get("structured_output") if isinstance(o.get("structured_output"), dict) else None
        res.session = o.get("conversation_id")
        u = o.get("usage") or {}
        if isinstance(u, dict) and u:
            inp = u.get("input_tokens", u.get("prompt_tokens", u.get("inputTokens")))
            outp = u.get("output_tokens", u.get("candidates_tokens", u.get("outputTokens")))
            res.usage = {"input_tokens": int(inp or 0), "output_tokens": int(outp or 0),
                         "reported": inp is not None or outp is not None, "raw": u}
        status = str(o.get("status") or ("SUCCESS" if r.code == 0 and res.text else "ERROR")).upper()
        if r.code != 0 or status != "SUCCESS" or not res.text:
            res.detail = (str(o.get("error") or "") + "\n" + r.stderr[-1500:]).strip() or f"status {status}"
            res.kind = classify_failure(res.detail)
            return self._finish(res, schema)
        res.ok = True
        return self._finish(res, schema)


class LocalHTTP(Adapter):
    """Experimental local OpenAI-compatible HTTP adapter (Ollama / LM Studio).

    Strictly limited to loopback or explicitly configured private LAN/WSL host IPs.
    Owns a workspace-confined file tool loop with zero shell/exec tools.
    """
    vendor, default_bin = "local", "local-http"
    experimental = True

    def installed(self) -> bool:
        if not self.cfg.get("enabled"):
            return False
        from . import local_http
        try:
            local_http.validate_local_endpoint(str(self.cfg.get("url") or ""))
            return True
        except Exception:
            return False

    def version(self) -> str:
        model = str(self.cfg.get("model") or "").strip()
        return f"local-http:{model}" if model else "local-http"

    def auth_status(self) -> tuple:
        from . import local_http
        url = str(self.cfg.get("url") or "http://127.0.0.1:11434/v1")
        ok, models, detail = local_http.probe_endpoint(url, timeout=5.0)
        if not ok:
            return False, detail
        chosen = str(self.cfg.get("model") or "").strip()
        if chosen and models and chosen not in models:
            return False, f"model {chosen!r} not listed by {url} (available: {', '.join(models[:5])})"
        if not chosen and not models:
            return False, f"no model configured or advertised at {url}"
        return True, detail

    def invoke(self, role, write, prompt, cwd, timeout, schema=None, on_event=None):
        import time
        from . import local_http
        t0 = time.monotonic()
        url = str(self.cfg.get("url") or "http://127.0.0.1:11434/v1")
        model = str(self.cfg.get("model") or "").strip()
        if not model:
            ok, models, _ = local_http.probe_endpoint(url, timeout=5.0)
            if ok and models:
                model = models[0]
        res = AgentResult(self.vendor, role, False)
        if not model:
            res.kind, res.detail = "error", "no local model configured"
            res.secs = time.monotonic() - t0
            return self._finish(res, schema)
        out = local_http.run_chat_loop(
            url, model, prompt, Path(cwd),
            write=write, timeout=timeout, schema=schema,
            max_turns=int(self.cfg.get("max_turns") or 12),
            strict_schema_fn=strict_json_schema,
            on_event=on_event,
        )
        res.secs = time.monotonic() - t0
        res.ok = bool(out["ok"])
        res.kind = out.get("kind")
        res.detail = str(out.get("detail") or "")
        res.text = str(out.get("text") or "")
        res.structured = out.get("structured")
        res.usage = dict(out.get("usage") or {})
        res.model = out.get("model") or model
        return self._finish(res, schema)


ADAPTERS = {"claude": Claude, "codex": Codex, "gemini": Gemini, "local": LocalHTTP}


def make(name: str, agents_cfg: dict, *, model: str | None = None, effort: str | None = None) -> Adapter:
    cfg = dict(agents_cfg.get(name, {}) or {})
    if model:
        cfg["model"] = model
    if effort:
        cfg["effort"] = effort
    return ADAPTERS[name](cfg)
