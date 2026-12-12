"""Experimental local OpenAI-compatible HTTP adapter (Ollama / LM Studio).

Security invariants:
- Pure Python stdlib (`urllib.request`), zero third-party dependencies.
- Accepts ONLY loopback (`127.0.0.1`, `localhost`, `::1`) or explicit RFC1918 private LAN/WSL host IPs.
  Public internet hosts and HTTP 3xx redirects are strictly refused (fail-closed).
- Never reads or transmits cloud API keys.
- Owns its own minimal workspace-confined file tool loop (`read_file`, `list_files`, `grep_files`,
  and `write_file` only when `write=True`). No shell or command-execution tool exists.
- Marked experimental: in the conductor, a local model may NEVER satisfy a Critical review/test/product
  cross-vendor gate on its own.
"""
from __future__ import annotations

import ipaddress
import json
import os
import time
import urllib.error
import urllib.request
from pathlib import Path
from urllib.parse import urlsplit

from . import policy
from .common import Fail, extract_json, redact, schema_errors


class _NoRedirectHandler(urllib.request.HTTPRedirectHandler):
    def redirect_request(self, req, fp, code, msg, headers, newurl):
        raise urllib.error.HTTPError(req.full_url, code, "HTTP redirects are disabled for local HTTP models", headers, fp)


_OPENER = urllib.request.build_opener(_NoRedirectHandler())
_MAX_READ_BYTES = 128 * 1024
_MAX_WRITE_BYTES = policy.MAX_FILE_KB * 1024


def validate_local_endpoint(raw_url: str) -> str:
    """Validate and normalize a local/private OpenAI-compatible base URL (no public hosts, no credentials)."""
    url = (raw_url or "").strip().rstrip("/")
    if not url or "\0" in url or any(c.isspace() for c in url):
        raise Fail("Ogiltig lokal endpoint-URL.")
    p = urlsplit(url)
    if p.scheme not in ("http", "https"):
        raise Fail("Lokal modell-endpoint måste använda http:// (eller https:// på lokalt nät).")
    if p.username or p.password:
        raise Fail("Endpoint-URL får inte innehålla inbäddade inloggningsuppgifter.")
    host = (p.hostname or "").strip().lower()
    if not host:
        raise Fail("Endpoint-URL saknar värdnamn.")
    allowed = host in ("localhost", "127.0.0.1", "::1")
    if not allowed:
        try:
            ip = ipaddress.ip_address(host)
            allowed = ip.is_loopback or ip.is_private
        except ValueError:
            allowed = False
    if not allowed:
        raise Fail(
            f"Endast lokala adresser (127.0.0.1, localhost eller privat WSL/LAN-IP) är tillåtna för local-adaptern, inte {host!r}."
        )
    return url


def _http_json(url: str, payload: dict | None, timeout: float) -> dict:
    validate_local_endpoint(url)
    data = json.dumps(payload).encode("utf-8") if payload is not None else None
    headers = {"Accept": "application/json"}
    if data is not None:
        headers["Content-Type"] = "application/json"
    req = urllib.request.Request(url, data=data, headers=headers, method="POST" if data is not None else "GET")
    with _OPENER.open(req, timeout=max(1.0, float(timeout))) as resp:
        raw = resp.read(4 * 1024 * 1024)
    return json.loads(raw.decode("utf-8", errors="replace"))


def probe_endpoint(base_url: str, timeout: float = 5.0) -> tuple[bool, list[str], str]:
    """Check GET <base_url>/models and return (reachable, model_ids, detail)."""
    try:
        base = validate_local_endpoint(base_url)
    except Fail as e:
        return False, [], str(e)
    try:
        data = _http_json(f"{base}/models", None, timeout=timeout)
        models = []
        for item in (data.get("data") or data.get("models") or []):
            if isinstance(item, dict):
                mid = str(item.get("id") or item.get("name") or "").strip()
                if mid:
                    models.append(mid)
            elif isinstance(item, str) and item.strip():
                models.append(item.strip())
        return True, models, f"{len(models)} lokala modeller tillgängliga på {base}"
    except urllib.error.HTTPError as e:
        return False, [], f"HTTP {e.code} från {base}/models"
    except Exception as e:
        return False, [], f"Kunde inte nå {base}: {redact(str(e))[:160]}"


# ------------------------------------------------------------------ workspace-confined tool loop
_LOCAL_DENIED_SECRETS = (
    ".env", "**/.env", ".env.*", "**/.env.*",
    "*.pem", "**/*.pem", "*.key", "**/*.key",
    "*id_rsa*", "**/*id_rsa*", "*id_ed25519*", "**/*id_ed25519*",
)


def _safe_path(root: Path, rel_path: str, *, for_write: bool = False) -> tuple[Path, str]:
    if not isinstance(rel_path, str) or "\0" in rel_path or not rel_path.strip():
        raise ValueError("invalid path")
    root_res = root.resolve()
    raw = Path(rel_path)
    if raw.is_absolute():
        raise ValueError("absolute paths are not allowed")
    candidate = (root_res / raw).resolve()
    if not candidate.is_relative_to(root_res):
        raise ValueError("path escapes working directory")
    rel_norm = candidate.relative_to(root_res).as_posix()
    if rel_norm == ".":
        if for_write:
            raise ValueError("cannot write workspace root")
        return candidate, "."
    if any(part == ".git" for part in Path(rel_norm).parts):
        raise ValueError("access to .git is denied")
    if policy.is_denied(rel_norm) or policy.match(rel_norm, _LOCAL_DENIED_SECRETS):
        raise ValueError(f"access to denied path {rel_norm!r} is blocked")
    if for_write and policy.match(rel_norm, policy.HARD_PROTECTED):
        raise ValueError(f"writing hard-protected path {rel_norm!r} is blocked")
    return candidate, rel_norm


def _tool_read_file(root: Path, args: dict) -> str:
    p, rel = _safe_path(root, str(args.get("path") or ""))
    if not p.is_file():
        return f"ERROR: file not found: {rel}"
    raw = p.read_bytes()
    if len(raw) > _MAX_READ_BYTES:
        raw = raw[:_MAX_READ_BYTES]
    lines = raw.decode("utf-8", errors="replace").splitlines()
    start = max(1, int(args.get("start_line") or 1))
    max_lines = min(400, max(1, int(args.get("max_lines") or 400)))
    chunk = lines[start - 1:start - 1 + max_lines]
    return "\n".join(f"{i}: {ln}" for i, ln in enumerate(chunk, start=start))


def _tool_list_files(root: Path, args: dict) -> str:
    base, _ = _safe_path(root, str(args.get("path") or "."))
    if not base.is_dir():
        return "ERROR: directory not found"
    root_res = root.resolve()
    max_entries = min(200, max(1, int(args.get("max_entries") or 200)))
    found = []
    for dirpath, dirnames, filenames in os.walk(base):
        dirnames[:] = sorted(d for d in dirnames if d not in policy.SKIP_DIRS and d != ".git")
        for fn in sorted(filenames):
            fp = Path(dirpath) / fn
            try:
                res = fp.resolve()
            except OSError:
                continue
            if not res.is_relative_to(root_res):
                continue
            rel = res.relative_to(root_res).as_posix()
            if policy.is_denied(rel) or policy.match(rel, _LOCAL_DENIED_SECRETS):
                continue
            found.append(rel)
            if len(found) >= max_entries:
                return "\n".join(found)
    return "\n".join(found) if found else "(empty)"


def _tool_grep_files(root: Path, args: dict) -> str:
    query = str(args.get("query") or "")
    if not query:
        return "ERROR: query is required"
    base, _ = _safe_path(root, str(args.get("path") or "."))
    if not base.exists():
        return "ERROR: path not found"
    root_res = root.resolve()
    max_matches = min(100, max(1, int(args.get("max_matches") or 100)))
    hits = []
    targets = [base] if base.is_file() else []
    if base.is_dir():
        for dirpath, dirnames, filenames in os.walk(base):
            dirnames[:] = sorted(d for d in dirnames if d not in policy.SKIP_DIRS and d != ".git")
            for fn in sorted(filenames):
                targets.append(Path(dirpath) / fn)
    for fp in targets:
        try:
            res = fp.resolve()
            if not res.is_relative_to(root_res) or not res.is_file():
                continue
            rel = res.relative_to(root_res).as_posix()
            if policy.is_denied(rel) or policy.match(rel, _LOCAL_DENIED_SECRETS) or res.stat().st_size > _MAX_READ_BYTES:
                continue
            text = res.read_text(encoding="utf-8", errors="replace")
        except OSError:
            continue
        for idx, line in enumerate(text.splitlines(), start=1):
            if query in line:
                hits.append(f"{rel}:{idx}: {line[:200]}")
                if len(hits) >= max_matches:
                    return "\n".join(hits)
    return "\n".join(hits) if hits else "(no matches)"


def _tool_write_file(root: Path, args: dict) -> str:
    content = args.get("content")
    if not isinstance(content, str):
        return "ERROR: content must be a string"
    raw = content.encode("utf-8")
    if len(raw) > _MAX_WRITE_BYTES:
        return f"ERROR: content exceeds {_MAX_WRITE_BYTES} bytes"
    p, rel = _safe_path(root, str(args.get("path") or ""), for_write=True)
    p.parent.mkdir(parents=True, exist_ok=True)
    # Re-verify parent resolution after mkdir to guard against symlinked intermediate dirs.
    if not p.parent.resolve().is_relative_to(root.resolve()):
        raise ValueError("parent escapes working directory")
    p.write_bytes(raw)
    return f"OK: wrote {len(raw)} bytes to {rel}"


def _tool_definitions(write: bool) -> list[dict]:
    defs = [
        {
            "type": "function",
            "function": {
                "name": "read_file",
                "description": "Read a text file inside the workspace.",
                "parameters": {
                    "type": "object",
                    "properties": {
                        "path": {"type": "string"},
                        "start_line": {"type": "integer"},
                        "max_lines": {"type": "integer"},
                    },
                    "required": ["path"],
                },
            },
        },
        {
            "type": "function",
            "function": {
                "name": "list_files",
                "description": "List files inside the workspace.",
                "parameters": {
                    "type": "object",
                    "properties": {
                        "path": {"type": "string"},
                        "max_entries": {"type": "integer"},
                    },
                },
            },
        },
        {
            "type": "function",
            "function": {
                "name": "grep_files",
                "description": "Search for a literal substring in workspace files.",
                "parameters": {
                    "type": "object",
                    "properties": {
                        "query": {"type": "string"},
                        "path": {"type": "string"},
                        "max_matches": {"type": "integer"},
                    },
                    "required": ["query"],
                },
            },
        },
    ]
    if write:
        defs.append({
            "type": "function",
            "function": {
                "name": "write_file",
                "description": "Create or overwrite a file inside the workspace.",
                "parameters": {
                    "type": "object",
                    "properties": {
                        "path": {"type": "string"},
                        "content": {"type": "string"},
                    },
                    "required": ["path", "content"],
                },
            },
        })
    return defs


def execute_tool(root: Path, name: str, args: dict, *, write: bool) -> str:
    """Execute one workspace-confined file tool. Never exposes shell or command execution."""
    try:
        if name == "read_file":
            return _tool_read_file(root, args)
        if name == "list_files":
            return _tool_list_files(root, args)
        if name == "grep_files":
            return _tool_grep_files(root, args)
        if name == "write_file":
            if not write:
                return "ERROR: write_file is disabled in read-only mode"
            return _tool_write_file(root, args)
        return f"ERROR: unknown or disallowed tool: {name}"
    except Exception as e:
        return f"ERROR: {redact(str(e))[:200]}"


def run_chat_loop(base_url: str, model: str, prompt: str, cwd: Path, *,
                  write: bool, timeout: float, schema: dict | None = None,
                  max_turns: int = 12, strict_schema_fn=None, on_event=None) -> dict:
    """Run a bounded OpenAI-compatible chat/tools loop against a strictly local endpoint."""
    base = validate_local_endpoint(base_url)
    if not model:
        raise Fail("Ingen modell angiven för den lokala HTTP-adaptern.")
    deadline = time.monotonic() + float(timeout)
    max_turns = max(1, min(int(max_turns), 20))
    tools = _tool_definitions(write)
    sys_msg = (
        "You are running inside AI Studio's local workspace-confined file loop. "
        "No shell or command execution tools exist. Use ONLY the provided file tools inside the working directory."
    )
    messages = [
        {"role": "system", "content": sys_msg},
        {"role": "user", "content": prompt},
    ]
    total_in, total_out = 0, 0
    reported_model = model
    schema_retried = False

    for _turn in range(max_turns):
        rem = deadline - time.monotonic()
        if rem <= 0:
            return {"ok": False, "kind": "timeout", "detail": f"no answer within {timeout:.0f} s",
                    "text": "", "structured": None, "usage": {}, "model": reported_model}
        body: dict = {
            "model": model,
            "messages": messages,
            "tools": tools,
            "temperature": 0.2,
        }
        if schema is not None:
            norm_schema = strict_schema_fn(schema) if strict_schema_fn else schema
            body["response_format"] = {
                "type": "json_schema",
                "json_schema": {"name": "aistudio_output", "strict": True, "schema": norm_schema},
            }
        try:
            resp = _http_json(f"{base}/chat/completions", body, timeout=min(rem, 180.0))
        except urllib.error.HTTPError as e:
            return {"ok": False, "kind": "error", "detail": f"HTTP {e.code} from local model endpoint",
                    "text": "", "structured": None, "usage": {}, "model": reported_model}
        except TimeoutError:
            return {"ok": False, "kind": "timeout", "detail": f"no answer within {timeout:.0f} s",
                    "text": "", "structured": None, "usage": {}, "model": reported_model}
        except Exception as e:
            return {"ok": False, "kind": "network", "detail": redact(str(e))[:300],
                    "text": "", "structured": None, "usage": {}, "model": reported_model}

        if isinstance(resp.get("model"), str) and resp["model"]:
            reported_model = resp["model"]
        u = resp.get("usage") or {}
        if isinstance(u, dict):
            total_in += int(u.get("prompt_tokens") or 0)
            total_out += int(u.get("completion_tokens") or 0)

        choices = resp.get("choices") or []
        if not choices or not isinstance(choices[0], dict):
            return {"ok": False, "kind": "invalid", "detail": "empty choices from local model",
                    "text": "", "structured": None, "usage": {}, "model": reported_model}
        msg = choices[0].get("message") or {}
        tcalls = msg.get("tool_calls") or []
        if tcalls:
            messages.append({
                "role": "assistant",
                "content": msg.get("content") or "",
                "tool_calls": tcalls,
            })
            for tc in tcalls:
                fn = tc.get("function") or {}
                tname = str(fn.get("name") or "")
                raw_args = fn.get("arguments")
                try:
                    parsed_args = json.loads(raw_args) if isinstance(raw_args, str) else (raw_args or {})
                    if not isinstance(parsed_args, dict):
                        parsed_args = {}
                except ValueError:
                    parsed_args = {}
                out_txt = execute_tool(cwd, tname, parsed_args, write=write)
                if on_event:
                    try:
                        p_arg = str(parsed_args.get("path") or parsed_args.get("query") or "")[:80]
                        on_event({"kind": "tool", "text": redact(f"{tname} {p_arg}".strip())[:200]})
                    except Exception:
                        pass
                messages.append({
                    "role": "tool",
                    "tool_call_id": str(tc.get("id") or "call_0"),
                    "content": out_txt,
                })
            continue

        text = str(msg.get("content") or "").strip()
        usage = {
            "input_tokens": total_in,
            "output_tokens": total_out,
            "reported": bool(total_in or total_out),
            "model": reported_model,
            "requested_model": model,
            "experimental": True,
        }
        if schema is not None:
            obj = extract_json(text)
            errs = schema_errors(schema, obj) if obj is not None else ["no JSON object in reply"]
            if errs and not schema_retried:
                schema_retried = True
                messages.append({"role": "assistant", "content": text})
                messages.append({
                    "role": "user",
                    "content": "Your previous reply did not match the required JSON schema: "
                               + "; ".join(errs[:5])
                               + ". Reply with ONLY a valid JSON object matching the schema.",
                })
                continue
            if errs:
                return {"ok": False, "kind": "invalid", "detail": "; ".join(errs[:5]),
                        "text": text, "structured": None, "usage": usage, "model": reported_model}
            return {"ok": True, "kind": None, "detail": "", "text": text,
                    "structured": obj, "usage": usage, "model": reported_model}
        return {"ok": True, "kind": None, "detail": "", "text": text,
                "structured": None, "usage": usage, "model": reported_model}

    return {"ok": False, "kind": "invalid", "detail": f"exceeded max tool turns ({max_turns})",
            "text": "", "structured": None, "usage": {}, "model": reported_model}
