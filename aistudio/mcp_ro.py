"""Minimal read-only stdio MCP server for agents with shell tools disabled (e.g. Codex).

Speaks JSON-RPC 2.0 over stdio (supporting both newline-delimited JSON and Content-Length framing)
and exposes three strictly read-only workspace tools confined to the given root directory.
"""
from __future__ import annotations

import json
import os
import re
import sys
from pathlib import Path

from . import policy
from .common import VERSION

MAX_READ_LINES = 400
MAX_READ_BYTES = 64 * 1024
MAX_FILE_BYTES = 2 * 1024 * 1024
MAX_LIST_ENTRIES = 500
MAX_GREP_MATCHES = 200
MAX_GREP_FILE_BYTES = 1024 * 1024

SECRET_FILE_PATTERNS = [
    "**/.env", "**/.env.*", "**/*.pem", "**/*.key", "**/*.p12", "**/*.pfx",
    "**/*.jks", "**/*.keystore", "**/id_rsa", "**/id_rsa.*", "**/id_ed25519", "**/id_ed25519.*",
    "**/.netrc", "**/.npmrc", "**/.pypirc", "**/credentials.json", "**/secrets.json",
    "**/*secret*.json", "**/*token*.json",
]

READONLY_ANNOTATIONS = {
    "readOnlyHint": True,
    "destructiveHint": False,
    "openWorldHint": False,
}

TOOLS = [
    {
        "name": "read_file",
        "description": "Read text lines from a file inside the workspace (read-only). Use this to inspect workspace files when shell tools are disabled.",
        "annotations": READONLY_ANNOTATIONS,
        "inputSchema": {
            "type": "object",
            "additionalProperties": False,
            "required": ["path"],
            "properties": {
                "path": {"type": "string", "description": "Path to the file relative to the workspace root."},
                "start_line": {"type": "integer", "minimum": 1, "default": 1, "description": "1-based first line to read."},
                "max_lines": {"type": "integer", "minimum": 1, "maximum": MAX_READ_LINES, "default": MAX_READ_LINES,
                              "description": "Maximum number of lines to return."},
            },
        },
    },
    {
        "name": "list_files",
        "description": "List files inside the workspace (read-only), excluding VCS/cache directories and forbidden files.",
        "annotations": READONLY_ANNOTATIONS,
        "inputSchema": {
            "type": "object",
            "additionalProperties": False,
            "properties": {
                "path": {"type": "string", "default": ".", "description": "Subdirectory relative to workspace root."},
                "pattern": {"type": "string", "default": "**/*", "description": "Glob pattern relative to path."},
                "max_entries": {"type": "integer", "minimum": 1, "maximum": MAX_LIST_ENTRIES, "default": 200,
                                "description": "Maximum number of file paths to return."},
            },
        },
    },
    {
        "name": "grep_files",
        "description": "Search for a text or regex pattern across text files inside the workspace (read-only).",
        "annotations": READONLY_ANNOTATIONS,
        "inputSchema": {
            "type": "object",
            "additionalProperties": False,
            "required": ["query"],
            "properties": {
                "query": {"type": "string", "minLength": 1, "description": "Regular expression or literal text to search for."},
                "path": {"type": "string", "default": ".", "description": "Subdirectory or file relative to workspace root."},
                "max_matches": {"type": "integer", "minimum": 1, "maximum": MAX_GREP_MATCHES, "default": 100,
                                "description": "Maximum number of matching lines to return."},
            },
        },
    },
]


def _is_forbidden(rel_posix: str) -> bool:
    p = rel_posix.strip("/")
    if not p or p == ".":
        return False
    return policy.is_denied(p) or policy.match(p, SECRET_FILE_PATTERNS)


def _resolve_safe(root_resolved: Path, raw_path: str, allow_dir: bool = False) -> tuple[Path, str]:
    """Resolve raw_path strictly within root_resolved and reject forbidden files or escapes."""
    if not isinstance(raw_path, str) or not raw_path.strip() or "\0" in raw_path:
        raise PermissionError("invalid path")
    p = Path(raw_path)
    cand = p if p.is_absolute() else (root_resolved / p)
    # Check logical relative path before resolving symlinks (catches denied symlinks pointing at allowed files)
    try:
        logical_abs = Path(os.path.normpath(str(cand)))
        if logical_abs.is_relative_to(root_resolved):
            logical_rel = logical_abs.relative_to(root_resolved).as_posix()
            if _is_forbidden(logical_rel):
                raise PermissionError(f"access denied: {logical_rel}")
    except PermissionError:
        raise
    except Exception:
        pass
    resolved = cand.resolve()
    if not resolved.is_relative_to(root_resolved):
        raise PermissionError(f"path escapes workspace root: {raw_path}")
    rel = resolved.relative_to(root_resolved).as_posix()
    if _is_forbidden(rel):
        raise PermissionError(f"access denied: {rel}")
    if not resolved.exists():
        raise FileNotFoundError(f"not found: {raw_path}")
    if resolved.is_dir():
        if not allow_dir:
            raise IsADirectoryError(f"is a directory: {raw_path}")
    elif not resolved.is_file():
        raise PermissionError(f"not a regular file: {raw_path}")
    return resolved, rel


def _iter_safe_files(root_resolved: Path, base: Path):
    """Yield (resolved_path, rel_to_root, rel_to_base) for every readable non-forbidden file under base."""
    if base.is_file():
        rel_root = base.relative_to(root_resolved).as_posix()
        if not _is_forbidden(rel_root):
            yield base, rel_root, base.name
        return
    for cur_dir, dirs, files in os.walk(base, followlinks=False):
        cur_path = Path(cur_dir)
        kept = []
        for d in sorted(dirs):
            if d in policy.SKIP_DIRS:
                continue
            dp = cur_path / d
            if dp.is_symlink():
                continue  # never traverse symlinked directories
            d_rel = dp.relative_to(root_resolved).as_posix()
            if _is_forbidden(d_rel) or _is_forbidden(d_rel + "/x"):
                continue
            kept.append(d)
        dirs[:] = kept
        for name in sorted(files):
            fp = cur_path / name
            entry_rel = fp.relative_to(root_resolved).as_posix()
            if _is_forbidden(entry_rel):
                continue
            try:
                resolved = fp.resolve()
            except OSError:
                continue
            if not resolved.is_relative_to(root_resolved) or not resolved.is_file():
                continue
            res_rel = resolved.relative_to(root_resolved).as_posix()
            if _is_forbidden(res_rel):
                continue
            rel_base = fp.relative_to(base).as_posix()
            yield resolved, entry_rel, rel_base


def tool_read_file(root_resolved: Path, args: dict) -> str:
    raw_path = args.get("path")
    start_line = max(1, int(args.get("start_line") or 1))
    max_lines = max(1, min(MAX_READ_LINES, int(args.get("max_lines") or MAX_READ_LINES)))
    resolved, _rel = _resolve_safe(root_resolved, raw_path, allow_dir=False)
    size = resolved.stat().st_size
    if size > MAX_FILE_BYTES:
        raise ValueError(f"file exceeds read size limit ({size} > {MAX_FILE_BYTES} bytes)")
    with open(resolved, "rb") as f:
        sample = f.read(4096)
        if b"\0" in sample:
            raise ValueError("binary file cannot be read as text")
    out_lines = []
    total_bytes = 0
    truncated = False
    line_no = 0
    with open(resolved, "r", encoding="utf-8", errors="replace") as f:
        for line_no, line in enumerate(f, start=1):
            if line_no < start_line:
                continue
            if len(out_lines) >= max_lines:
                truncated = True
                break
            encoded = line.encode("utf-8", errors="replace")
            if total_bytes + len(encoded) > MAX_READ_BYTES:
                rem = MAX_READ_BYTES - total_bytes
                if rem > 0:
                    out_lines.append(encoded[:rem].decode("utf-8", errors="ignore"))
                truncated = True
                break
            out_lines.append(line)
            total_bytes += len(encoded)
    text = "".join(out_lines)
    if truncated:
        if text and not text.endswith("\n"):
            text += "\n"
        text += f"[truncated at line {start_line + len(out_lines) - 1}]\n"
    return text


def tool_list_files(root_resolved: Path, args: dict) -> str:
    raw_path = args.get("path") or "."
    pattern = args.get("pattern") or "**/*"
    max_entries = max(1, min(MAX_LIST_ENTRIES, int(args.get("max_entries") or 200)))
    base, _rel = _resolve_safe(root_resolved, raw_path, allow_dir=True)
    results = []
    more = False
    for _resolved, entry_rel, rel_base in _iter_safe_files(root_resolved, base):
        if pattern in ("*", "**/*", "**") or policy.match(rel_base, [pattern]):
            if len(results) >= max_entries:
                more = True
                break
            results.append(entry_rel)
    if not results:
        return "(no matching files)"
    text = "\n".join(results)
    if more:
        text += f"\n[truncated at {max_entries} entries]"
    return text


def tool_grep_files(root_resolved: Path, args: dict) -> str:
    query = args.get("query")
    if not isinstance(query, str) or not query:
        raise ValueError("query must be a non-empty string")
    raw_path = args.get("path") or "."
    max_matches = max(1, min(MAX_GREP_MATCHES, int(args.get("max_matches") or 100)))
    base, _rel = _resolve_safe(root_resolved, raw_path, allow_dir=True)
    try:
        rx = re.compile(query)
    except re.error:
        rx = re.compile(re.escape(query))
    matches = []
    more = False
    for resolved, entry_rel, _rel_base in _iter_safe_files(root_resolved, base):
        try:
            if resolved.stat().st_size > MAX_GREP_FILE_BYTES:
                continue
            with open(resolved, "rb") as fb:
                if b"\0" in fb.read(4096):
                    continue
            with open(resolved, "r", encoding="utf-8", errors="replace") as f:
                for lineno, line in enumerate(f, start=1):
                    if rx.search(line):
                        if len(matches) >= max_matches:
                            more = True
                            break
                        matches.append(f"{entry_rel}:{lineno}: {line.rstrip()[:300]}")
        except OSError:
            continue
        if more:
            break
    if not matches:
        return "(no matches)"
    text = "\n".join(matches)
    if more:
        text += f"\n[truncated at {max_matches} matches]"
    return text


DISPATCH = {
    "read_file": tool_read_file,
    "list_files": tool_list_files,
    "grep_files": tool_grep_files,
}


def _read_message(stream) -> tuple[dict | None, bool | None]:
    """Read one JSON-RPC message. Returns (msg_dict_or_error, use_content_length) or (None, None) on EOF."""
    while True:
        line = stream.readline()
        if not line:
            return None, None
        stripped = line.strip()
        if not stripped:
            continue
        if stripped.startswith(b"{"):
            try:
                return json.loads(stripped.decode("utf-8")), False
            except (UnicodeDecodeError, ValueError):
                return {"_parse_error": True}, False
        if stripped.lower().startswith(b"content-length:"):
            try:
                length = int(stripped.split(b":", 1)[1].strip())
            except ValueError:
                return {"_parse_error": True}, True
            while True:
                hdr = stream.readline()
                if not hdr or hdr in (b"\r\n", b"\n"):
                    break
            payload = stream.read(length)
            if not payload:
                return None, None
            try:
                return json.loads(payload.decode("utf-8")), True
            except (UnicodeDecodeError, ValueError):
                return {"_parse_error": True}, True
        return {"_parse_error": True}, False


def _write_message(stream, msg: dict, use_content_length: bool) -> None:
    body = json.dumps(msg, ensure_ascii=False).encode("utf-8")
    if use_content_length:
        header = f"Content-Length: {len(body)}\r\n\r\n".encode("ascii")
        stream.write(header + body)
    else:
        stream.write(body + b"\n")
    stream.flush()


def handle_request(root_resolved: Path, req: dict) -> dict | None:
    if req.get("_parse_error"):
        return {"jsonrpc": "2.0", "id": None, "error": {"code": -32700, "message": "Parse error"}}
    method = req.get("method")
    req_id = req.get("id")
    is_notification = "id" not in req
    params = req.get("params") if isinstance(req.get("params"), dict) else {}

    if method == "initialize":
        client_ver = params.get("protocolVersion")
        ver = client_ver if isinstance(client_ver, str) and client_ver[:4] in ("2024", "2025", "2026") else "2024-11-05"
        return {
            "jsonrpc": "2.0",
            "id": req_id,
            "result": {
                "protocolVersion": ver,
                "capabilities": {"tools": {"listChanged": False}},
                "serverInfo": {"name": "aistudio-ro", "version": VERSION},
            },
        }
    if method == "notifications/initialized" or (is_notification and isinstance(method, str) and method.startswith("notifications/")):
        return None
    if method == "ping":
        return {"jsonrpc": "2.0", "id": req_id, "result": {}}
    if method == "tools/list":
        return {"jsonrpc": "2.0", "id": req_id, "result": {"tools": TOOLS}}
    if method == "tools/call":
        name = params.get("name")
        arguments = params.get("arguments") if isinstance(params.get("arguments"), dict) else {}
        fn = DISPATCH.get(name)
        if fn is None:
            return {"jsonrpc": "2.0", "id": req_id,
                    "result": {"content": [{"type": "text", "text": f"unknown tool: {name}"}], "isError": True}}
        try:
            text = fn(root_resolved, arguments)
            return {"jsonrpc": "2.0", "id": req_id,
                    "result": {"content": [{"type": "text", "text": text}], "isError": False}}
        except Exception as e:
            return {"jsonrpc": "2.0", "id": req_id,
                    "result": {"content": [{"type": "text", "text": str(e)}], "isError": True}}
    if is_notification:
        return None
    return {"jsonrpc": "2.0", "id": req_id, "error": {"code": -32601, "message": f"Method not found: {method}"}}


def serve(root: str | Path) -> int:
    root_resolved = Path(root).expanduser().resolve()
    if not root_resolved.is_dir():
        print(f"_mcp-ro: root directory does not exist: {root_resolved}", file=sys.stderr, flush=True)
        return 2
    stdin = sys.stdin.buffer
    stdout = sys.stdout.buffer
    while True:
        req, framed = _read_message(stdin)
        if req is None:
            return 0
        resp = handle_request(root_resolved, req)
        if resp is not None:
            _write_message(stdout, resp, bool(framed))
