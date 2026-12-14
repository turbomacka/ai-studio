"""The check sandbox: agent-written code runs here, with no network, no credentials and no view of the home folder.

Backends, in order of preference: podman (rootless), docker, unshare (Linux namespaces, no install needed).
Without a backend, unattended runs are refused.
"""
from __future__ import annotations

import os
import shutil
import tempfile
import time
from pathlib import Path

from . import gitx, policy
from .common import Fail, Run, home, redact, run, sha256_file

UNSHARE_SCRIPT = r'''
set -e
mount --make-rprivate / 2>/dev/null || true
if [ -n "$AIS_NET" ]; then
  AIS_RESOLV=$(cat /etc/resolv.conf 2>/dev/null || true)
  AIS_RESOLV_TARGET=$(readlink -m /etc/resolv.conf 2>/dev/null || echo /etc/resolv.conf)
fi
mount -t tmpfs -o size=64m,mode=755 tmpfs /mnt
mkdir -p /mnt/aiswork
mount --bind "$AIS_TREE" /mnt/aiswork
i=0
for d in $(echo "$AIS_TOOL_DIRS" | tr ':' ' '); do
  if [ -d "$d" ]; then mkdir -p "/mnt/aistools/$i" && mount --bind "$d" "/mnt/aistools/$i"; fi
  i=$((i+1))
done
for d in "$AIS_REAL_HOME" /root /home /run /var/run /media /srv /tmp /var/tmp; do
  if [ -d "$d" ] && [ ! -L "$d" ]; then mount -t tmpfs -o size=512m,mode=1777 tmpfs "$d" 2>/dev/null || true; fi
done
if [ -n "$AIS_NET" ] && [ -n "$AIS_RESOLV" ] && [ ! -e /etc/resolv.conf ]; then
  mkdir -p "$(dirname "$AIS_RESOLV_TARGET")" && printf '%s\n' "$AIS_RESOLV" > "$AIS_RESOLV_TARGET" || true
fi
i=0
for d in $(echo "$AIS_TOOL_DIRS" | tr ':' ' '); do
  if [ -d "/mnt/aistools/$i" ]; then
    mkdir -p "$d" && mount --bind "/mnt/aistools/$i" "$d" && mount -o remount,bind,ro "$d" 2>/dev/null || true
  fi
  i=$((i+1))
done
mkdir -p /tmp/home
cd /mnt/aiswork
set -- PATH="$AIS_PATH" HOME=/tmp/home LANG=C.UTF-8 LC_ALL=C.UTF-8 TMPDIR=/tmp PYTHONDONTWRITEBYTECODE=1 NO_COLOR=1 CI=1 npm_config_ignore_scripts=true
if [ -n "$AIS_NET" ]; then
  for v in HTTPS_PROXY HTTP_PROXY NO_PROXY; do
    eval "val=\${AIS_$v:-}"
    if [ -n "$val" ]; then
      lower=$(echo "$v" | tr 'A-Z' 'a-z')
      set -- "$@" "$v=$val" "$lower=$val"
    fi
  done
fi
exec env -i "$@" sh -c "$AIS_CMD"
'''

CONTAINER_IMAGE = "localhost/aistudio-check:0.1"
UI_CONTAINER_IMAGE = "localhost/aistudio-check-ui:0.1"

UI_INSPECT_SCRIPT = r'''
import { spawn } from "node:child_process";
import fs from "node:fs";
import path from "node:path";
import { pathToFileURL } from "node:url";

const [cfgPath, outDir] = process.argv.slice(2);
const cfg = JSON.parse(fs.readFileSync(cfgPath, "utf-8"));
fs.mkdirSync(outDir, { recursive: true });

function writeReport(obj) {
  fs.writeFileSync(path.join(outDir, "report.json"), JSON.stringify(obj, null, 2) + "\n", "utf-8");
}

async function loadPlaywright() {
  const candidates = [
    "playwright",
    "playwright-core",
    "/opt/playwright/node_modules/playwright/index.mjs",
    "/opt/playwright/node_modules/playwright/index.js",
    path.resolve("node_modules/playwright/index.mjs"),
    path.resolve("node_modules/playwright/index.js"),
  ];
  for (const c of candidates) {
    try {
      const spec = c.startsWith("/") ? pathToFileURL(c).href : c;
      const mod = await import(spec);
      const pw = mod.default || mod;
      if (pw && pw.chromium) return pw;
    } catch {
      // try next candidate
    }
  }
  return null;
}

function compactA11y(node, depth = 0, budget = { left: 80 }) {
  if (!node || depth > 4 || budget.left <= 0) return null;
  budget.left -= 1;
  const out = { role: node.role };
  if (node.name) out.name = String(node.name).slice(0, 120);
  if (node.level) out.level = node.level;
  if (Array.isArray(node.children) && node.children.length && depth < 4) {
    const kids = [];
    for (const ch of node.children) {
      const c = compactA11y(ch, depth + 1, budget);
      if (c) kids.push(c);
      if (budget.left <= 0) break;
    }
    if (kids.length) out.children = kids;
  }
  return out;
}

async function waitForUrl(url, timeoutSec) {
  const end = Date.now() + timeoutSec * 1000;
  let lastErr = "";
  while (Date.now() < end) {
    try {
      const res = await fetch(url, { redirect: "manual" });
      if (res.status < 600) return true;
    } catch (e) {
      lastErr = String(e);
    }
    await new Promise((r) => setTimeout(r, 250));
  }
  throw new Error(`app did not respond at ${url} within ${timeoutSec}s (${lastErr})`);
}

function killGroup(child) {
  if (!child || child.exitCode !== null) return;
  try { process.kill(-child.pid, "SIGTERM"); } catch {}
  setTimeout(() => {
    try { process.kill(-child.pid, "SIGKILL"); } catch {}
  }, 1500).unref();
}

const pw = await loadPlaywright();
if (!pw) {
  writeReport({
    ok: false,
    error_kind: "missing_playwright",
    error: "Playwright is not installed in the check image. Build containers/check-ui.Containerfile and set check_image to localhost/aistudio-check-ui:0.1 in .ai/project.json.",
    views: [],
  });
  process.exit(3);
}

const baseUrl = String(cfg.url || "").replace(/\/$/, "");
const routes = Array.isArray(cfg.routes) && cfg.routes.length ? cfg.routes : ["/"];
const readyTimeout = Number(cfg.ready_timeout || 30);
const waitMs = Number(cfg.wait_ms || 400);
const contrastCheck = cfg.contrast_check !== false;
const strictContrast = Boolean(cfg.strict_contrast);
const rawSchemes = Array.isArray(cfg.color_schemes) && cfg.color_schemes.length
  ? cfg.color_schemes.filter((s) => s === "light" || s === "dark")
  : ["light", "dark"];
const colorSchemes = rawSchemes.length ? rawSchemes : ["light"];
const viewports = [
  { name: "desktop", width: 1440, height: 900, isMobile: false, hasTouch: false },
  { name: "mobile", width: 390, height: 844, isMobile: true, hasTouch: true },
];

function sanitizeText(val, maxLen = 80) {
  return String(val || "").replace(/[\u0000-\u001f\u007f]+/g, " ").replace(/\s+/g, " ").trim().slice(0, maxLen);
}

let serverLogs = "";
const child = spawn("sh", ["-c", cfg.start], { detached: true, stdio: ["ignore", "pipe", "pipe"] });
child.stdout?.on("data", (d) => { serverLogs = (serverLogs + d.toString()).slice(-4000); });
child.stderr?.on("data", (d) => { serverLogs = (serverLogs + d.toString()).slice(-4000); });

let browser = null;
try {
  await waitForUrl(baseUrl + (routes[0].startsWith("/") ? routes[0] : "/" + routes[0]), readyTimeout);
  browser = await pw.chromium.launch({ headless: true, args: ["--no-sandbox", "--disable-dev-shm-usage"] });
  const views = [];
  let idx = 0;
  for (const route of routes) {
    const rpath = route.startsWith("/") ? route : "/" + route;
    const slug = (rpath === "/" ? "home" : rpath.replace(/[^a-zA-Z0-9]+/g, "-").replace(/^-|-$/g, "")) || "route";
    for (const scheme of colorSchemes) {
      for (const vp of viewports) {
        idx += 1;
        const context = await browser.newContext({
          viewport: { width: vp.width, height: vp.height },
          isMobile: vp.isMobile,
          hasTouch: vp.hasTouch,
          colorScheme: scheme,
        });
        const page = await context.newPage();
        await page.addInitScript(() => {
          window.__aistudioCspViolations = [];
          document.addEventListener("securitypolicyviolation", (ev) => {
            if (window.__aistudioCspViolations.length >= 20) return;
            window.__aistudioCspViolations.push({
              directive: String(ev.effectiveDirective || ev.violatedDirective || "").slice(0, 80),
              blocked_uri: String(ev.blockedURI || "").slice(0, 120),
              source_file: String(ev.sourceFile || "").slice(0, 120),
              line: Number(ev.lineNumber || 0),
            });
          });
        });
        const consoleErrors = [];
        const failedRequests = [];
        page.on("console", (m) => { if (m.type() === "error") consoleErrors.push(sanitizeText(m.text(), 300)); });
        page.on("pageerror", (e) => { consoleErrors.push(`pageerror: ${sanitizeText(e, 300)}`); });
        page.on("requestfailed", (req) => {
          failedRequests.push(sanitizeText(`${req.method()} ${req.url()} (${req.failure()?.errorText || "failed"})`, 300));
        });
        page.on("response", (res) => {
          if (res.status() >= 400) failedRequests.push(sanitizeText(`${res.status()} ${res.url()}`, 300));
        });
        let status = null;
        let responseCsp = "";
        try {
          const resp = await page.goto(baseUrl + rpath, { waitUntil: "networkidle", timeout: 30000 });
          status = resp ? resp.status() : null;
          responseCsp = resp ? sanitizeText(resp.headers()["content-security-policy"] || "", 240) : "";
        } catch {
          const resp = await page.goto(baseUrl + rpath, { waitUntil: "load", timeout: 30000 });
          status = resp ? resp.status() : null;
          responseCsp = resp ? sanitizeText(resp.headers()["content-security-policy"] || "", 240) : "";
        }
        if (waitMs > 0) await page.waitForTimeout(waitMs);
        const shotName = `${String(idx).padStart(2, "0")}-${slug}-${vp.name}-${scheme}.png`;
        await page.screenshot({ path: path.join(outDir, shotName), fullPage: true });
        const title = sanitizeText(await page.title(), 120);
        const layout = await page.evaluate(({ isMobile, doContrast, curScheme }) => {
          const clean = (s, n = 50) => String(s || "").replace(/[\u0000-\u001f\u007f]+/g, " ").replace(/\s+/g, " ").trim().slice(0, n);
          const overflowPx = Math.max(0, Math.round(document.documentElement.scrollWidth - window.innerWidth));
          const clipped = [];
          const smallTouch = [];
          const boxes = [];
          const els = document.querySelectorAll("h1,h2,h3,a,button,input,select,textarea,[role=button]");
          for (const el of els) {
            const st = getComputedStyle(el);
            if (st.display === "none" || st.visibility === "hidden" || Number(st.opacity) === 0) continue;
            const r = el.getBoundingClientRect();
            if (r.width === 0 || r.height === 0) continue;
            const label = clean(el.textContent || el.getAttribute("aria-label") || el.tagName, 50);
            if ((st.overflowX === "hidden" || st.overflow === "hidden") && el.scrollWidth > el.clientWidth + 2 && clipped.length < 15) {
              clipped.push({ kind: "clipped", tag: el.tagName.toLowerCase(), label, scrollW: el.scrollWidth, clientW: el.clientWidth });
            }
            if (isMobile && ["A", "BUTTON", "INPUT", "SELECT", "TEXTAREA"].includes(el.tagName) && (r.width < 44 || r.height < 44) && smallTouch.length < 15) {
              smallTouch.push({ tag: el.tagName.toLowerCase(), label, w: Math.round(r.width), h: Math.round(r.height) });
            }
            boxes.push({ el, tag: el.tagName.toLowerCase(), label, r });
          }
          for (let i = 0; i < boxes.length && clipped.length < 15; i += 1) {
            for (let j = i + 1; j < boxes.length && clipped.length < 15; j += 1) {
              const a = boxes[i], b = boxes[j];
              if (a.el.contains(b.el) || b.el.contains(a.el)) continue;
              const ox = Math.min(a.r.right, b.r.right) - Math.max(a.r.left, b.r.left);
              const oy = Math.min(a.r.bottom, b.r.bottom) - Math.max(a.r.top, b.r.top);
              if (ox > 4 && oy > 4) {
                clipped.push({ kind: "overlap", a: `${a.tag}:${a.label}`, b: `${b.tag}:${b.label}`, px: [Math.round(ox), Math.round(oy)] });
              }
            }
          }
          const contrastViolations = [];
          if (doContrast) {
            const parseRgba = (s) => {
              const m = String(s || "").match(/rgba?\(\s*([\d.]+)\s*,\s*([\d.]+)\s*,\s*([\d.]+)(?:\s*,\s*([\d.]+))?\s*\)/i);
              if (!m) return null;
              return [Number(m[1]), Number(m[2]), Number(m[3]), m[4] === undefined ? 1 : Number(m[4])];
            };
            const blend = (fg, bg) => {
              const a = fg[3];
              return [fg[0] * a + bg[0] * (1 - a), fg[1] * a + bg[1] * (1 - a), fg[2] * a + bg[2] * (1 - a), 1];
            };
            const lum = (c) => {
              const ch = [c[0], c[1], c[2]].map((v) => {
                const x = v / 255;
                return x <= 0.03928 ? x / 12.92 : Math.pow((x + 0.055) / 1.055, 2.4);
              });
              return 0.2126 * ch[0] + 0.7152 * ch[1] + 0.0722 * ch[2];
            };
            const ratio = (c1, c2) => {
              const l1 = lum(c1), l2 = lum(c2);
              return (Math.max(l1, l2) + 0.05) / (Math.min(l1, l2) + 0.05);
            };
            const baseBg = curScheme === "dark" ? [15, 23, 42, 1] : [255, 255, 255, 1];
            const textEls = document.querySelectorAll("h1,h2,h3,h4,p,a,button,label,span,li,td,th,input,select,textarea,[role=button]");
            for (const el of textEls) {
              if (contrastViolations.length >= 15) break;
              if (el.disabled || el.getAttribute("aria-disabled") === "true" || el.getAttribute("aria-hidden") === "true") continue;
              if (el.classList && (el.classList.contains("sr-only") || el.classList.contains("visually-hidden"))) continue;
              const st = getComputedStyle(el);
              if (st.display === "none" || st.visibility === "hidden" || Number(st.opacity) < 0.05) continue;
              const r = el.getBoundingClientRect();
              if (r.width <= 1 || r.height <= 1) continue;
              const hasOwnText = Array.from(el.childNodes).some((n) => n.nodeType === 3 && n.textContent.trim().length > 0)
                || (["INPUT", "TEXTAREA", "SELECT"].includes(el.tagName) && String(el.value || "").trim().length > 0);
              if (!hasOwnText) continue;
              const fgRaw = parseRgba(st.color);
              if (!fgRaw || fgRaw[3] === 0) continue;
              const chain = [];
              let hasGradientOrImg = false;
              let cur = el;
              while (cur && cur.nodeType === 1) {
                const cst = getComputedStyle(cur);
                if (cst.backgroundImage && cst.backgroundImage !== "none") { hasGradientOrImg = true; break; }
                const bg = parseRgba(cst.backgroundColor);
                if (bg && bg[3] > 0) {
                  chain.push(bg);
                  if (bg[3] >= 0.999) break;
                }
                cur = cur.parentElement;
              }
              if (hasGradientOrImg) continue;
              let effBg = baseBg;
              for (let k = chain.length - 1; k >= 0; k -= 1) effBg = blend(chain[k], effBg);
              const effFg = fgRaw[3] < 0.999 ? blend(fgRaw, effBg) : fgRaw;
              const cr = ratio(effFg, effBg);
              const fontSize = parseFloat(st.fontSize) || 14;
              const fontWeight = parseInt(st.fontWeight, 10) || 400;
              const isLarge = fontSize >= 24 || (fontSize >= 18.66 && fontWeight >= 700);
              const minReq = isLarge ? 3.0 : 4.5;
              if (cr < minReq) {
                contrastViolations.push({
                  tag: el.tagName.toLowerCase(),
                  text: clean(el.textContent || el.value || "", 48),
                  ratio: Math.round(cr * 100) / 100,
                  required: minReq,
                  color: st.color,
                  bg: `rgb(${Math.round(effBg[0])}, ${Math.round(effBg[1])}, ${Math.round(effBg[2])})`,
                });
              }
            }
          }
          const rawCsp = Array.isArray(window.__aistudioCspViolations) ? window.__aistudioCspViolations : [];
          const cspViolations = rawCsp.slice(0, 15).map((v) => ({
            directive: clean(v.directive, 80),
            blocked_uri: clean(v.blocked_uri, 120),
            source_file: clean(v.source_file, 120),
            line: Number(v.line || 0),
          }));
          return {
            horizontal_overflow: overflowPx > 1,
            overflow_px: overflowPx,
            clipped_or_overlapping: clipped,
            small_touch_targets: smallTouch,
            contrast_violations: contrastViolations,
            csp_violations: cspViolations,
          };
        }, { isMobile: vp.isMobile, doContrast: contrastCheck, curScheme: scheme });
        let a11y = null;
        try {
          const snap = await page.accessibility.snapshot({ interestingOnly: true });
          a11y = compactA11y(snap);
        } catch {}
        views.push({
          route: rpath,
          color_scheme: scheme,
          viewport: `${vp.width}x${vp.height}`,
          viewport_name: vp.name,
          status,
          title,
          csp_header: responseCsp,
          screenshot: shotName,
          console_errors: consoleErrors.slice(0, 20),
          failed_requests: failedRequests.slice(0, 20),
          ...layout,
          accessibility_tree: a11y,
        });
        await context.close();
      }
    }
  }
  const summary = {
    views: views.length,
    color_schemes: colorSchemes,
    console_errors: views.reduce((n, v) => n + v.console_errors.length, 0),
    failed_requests: views.reduce((n, v) => n + v.failed_requests.length, 0),
    overflow_views: views.filter((v) => v.horizontal_overflow).length,
    clipped_views: views.filter((v) => v.clipped_or_overlapping.length > 0).length,
    small_touch_views: views.filter((v) => v.small_touch_targets.length > 0).length,
    contrast_violations: views.reduce((n, v) => n + (v.contrast_violations ? v.contrast_violations.length : 0), 0),
    csp_violations: views.reduce((n, v) => n + (v.csp_violations ? v.csp_violations.length : 0), 0),
  };
  const strictFailed = strictContrast && summary.contrast_violations > 0;
  writeReport({
    ok: !strictFailed,
    ...(strictFailed ? { error_kind: "ui_check", error: `WCAG AA contrast violations detected (${summary.contrast_violations}) with strict_contrast=true` } : {}),
    summary,
    views,
  });
  if (strictFailed) process.exitCode = 1;
} catch (err) {
  writeReport({ ok: false, error_kind: "ui_check", error: String(err), server_logs: serverLogs.slice(-1500), views: [] });
  process.exitCode = 1;
} finally {
  if (browser) { try { await browser.close(); } catch {} }
  killGroup(child);
}
'''


def _unshare_works(map_flag: str) -> bool:
    r = run(["unshare", map_flag, "--net", "--mount", "--pid", "--fork", "--mount-proc", "--kill-child",
             "sh", "-c", "mount -t tmpfs tmpfs /mnt && true"], timeout=20)
    return r.code == 0


def detect(preference: str = "auto") -> tuple:
    """(backend, detail). backend is 'podman', 'docker', 'unshare' or 'none'."""
    tried = []
    order = [preference] if preference not in ("", "auto") else ["podman", "docker", "unshare"]
    for b in order:
        if b in ("podman", "docker"):
            if not shutil.which(b):
                tried.append(f"{b}: not installed")
                continue
            r = run([b, "info"], timeout=30)
            if r.code == 0:
                img = run([b, "image", "inspect", CONTAINER_IMAGE], timeout=30)
                if img.code == 0:
                    return b, f"{b} with image {CONTAINER_IMAGE}"
                tried.append(f"{b}: image {CONTAINER_IMAGE} is missing (run: aistudio setup)")
            else:
                tried.append(f"{b}: not running ({(r.stderr or r.stdout).strip()[:120]})")
        elif b == "unshare":
            if not shutil.which("unshare"):
                tried.append("unshare: not installed")
                continue
            for flag in ("--map-current-user", "--map-root-user"):
                if _unshare_works(flag):
                    return "unshare", f"Linux namespaces ({flag})"
            tried.append("unshare: user namespaces are not available")
        elif b == "none":
            return "none", "no sandbox (attended use only)"
    return "none", "; ".join(tried)


def _unshare_flag() -> str:
    return "--map-current-user" if _unshare_works("--map-current-user") else "--map-root-user"


def run_in_sandbox(backend: str, tree: Path, command: str, timeout: float, network: bool = False,
                   image: str | None = None, tool_dirs=()) -> Run:
    tree = tree.resolve()
    if backend == "unshare":
        argv = ["unshare", _unshare_flag(), "--mount", "--pid", "--fork", "--mount-proc", "--kill-child"]
        if not network:
            argv.append("--net")
        env = {"AIS_TREE": str(tree), "AIS_CMD": command, "AIS_REAL_HOME": str(Path.home()),
               "AIS_TOOL_DIRS": ":".join(str(Path(d).expanduser()) for d in tool_dirs),
               "AIS_PATH": os.environ.get("PATH", "/usr/bin:/bin"), "PATH": os.environ.get("PATH", "/usr/bin:/bin")}
        if network:
            env["AIS_NET"] = "1"
            for v in ("HTTPS_PROXY", "HTTP_PROXY", "NO_PROXY"):
                val = os.environ.get(v) or os.environ.get(v.lower())
                if val:
                    env[f"AIS_{v}"] = val
        return run(argv + ["sh", "-c", UNSHARE_SCRIPT], cwd=tree, timeout=timeout, env=env)
    if backend in ("podman", "docker"):
        name = f"aistudio-chk-{os.getpid()}-{int(time.time() * 1000) % 10_000_000}"
        argv = [backend, "run", "--rm", "--name", name, "--read-only",
                "--tmpfs", "/tmp:rw,exec,size=512m", "--cap-drop", "ALL", "--security-opt", "no-new-privileges",
                "--pids-limit", "512", "--memory", "2g", "--cpus", "2", "-e", "HOME=/tmp", "-e", "CI=1",
                "-e", "npm_config_ignore_scripts=true",
                "-v", f"{tree}:/work:rw", "-w", "/work"]
        argv += [] if network else ["--network", "none"]
        if backend == "podman":
            argv += ["--userns", "keep-id"]
        else:
            argv += ["--user", f"{os.getuid()}:{os.getgid()}"]
        argv += [image or CONTAINER_IMAGE, "sh", "-c", command]
        r = run(argv, timeout=timeout)
        if r.timed_out:
            run([backend, "rm", "-f", name], timeout=30)
        return r
    raise Fail("no check sandbox is available, so agent-written code cannot be run safely")


# --------------------------------------------------------------------------- trusted verification trees
def overlay_patterns(cfg: dict) -> list:
    return policy.protected_patterns(cfg)


def _safe_write_trusted(dest: Path, rel: str, data: bytes) -> None:
    """Write a trusted file into dest without following any symlinks along the path."""
    cur = dest
    parts = Path(rel).parts
    for part in parts[:-1]:
        cur = cur / part
        if cur.is_symlink():
            cur.unlink()
        elif cur.exists() and not cur.is_dir():
            cur.unlink()
        cur.mkdir(exist_ok=True)
    target = cur / parts[-1]
    if target.is_symlink():
        target.unlink()
    elif target.is_dir():
        shutil.rmtree(target)
    target.write_bytes(data)


def _walk_protected(dest: Path, pats: list) -> list:
    found = []
    for r, dirs, files in os.walk(dest, followlinks=False):
        dirs[:] = [d for d in dirs if d not in policy.SKIP_DIRS and not (Path(r) / d).is_symlink()]
        rel_root = os.path.relpath(r, dest)
        for name in files:
            rel = os.path.normpath(os.path.join(rel_root, name)).replace("\\", "/")
            if policy.match(rel, pats):
                found.append(rel)
    return found


def apply_protected_overlay(root: Path, trusted_ref: str, cfg: dict, allow: list, dest: Path,
                            candidate_files: list | None = None) -> list:
    """Ensure every protected path in dest matches trusted_ref. Hard-protected paths ignore allow."""
    pats = overlay_patterns(cfg)
    hard_pats = policy.hard_protected_patterns(cfg)
    trusted_files = [p for p in gitx.ls_tree(root, trusted_ref) if policy.match(p, pats)]
    existing_files = candidate_files if candidate_files is not None else _walk_protected(dest, pats)
    changes = []
    for p in trusted_files:
        if allow and policy.match(p, allow) and not policy.match(p, hard_pats):
            continue
        data = gitx.show(root, trusted_ref, p)
        if data is None:
            continue
        target = dest / p
        need = target.is_symlink() or not target.is_file() or any(
            (dest / Path(*Path(p).parts[:i])).is_symlink() for i in range(1, len(Path(p).parts))
        )
        if not need:
            need = target.read_bytes() != data
        if need:
            _safe_write_trusted(dest, p, data)
            changes.append(f"restored {p} from the trusted reference")
    tset = set(trusted_files)
    for p in existing_files:
        if p not in tset and (policy.match(p, hard_pats) or not (allow and policy.match(p, allow))):
            target = dest / p
            if target.is_symlink() or target.exists():
                if target.is_dir() and not target.is_symlink():
                    shutil.rmtree(target)
                else:
                    target.unlink(missing_ok=True)
                changes.append(f"removed {p}, which the trusted reference does not have")
    return changes


def build_tree(root: Path, candidate: str, trusted_ref: str, cfg: dict, allow: list, dest: Path) -> list:
    """The candidate's exact commit, with every protected path taken from the trusted reference.

    Returns what the overlay changed, so a report can show it.
    """
    if dest.exists():
        shutil.rmtree(dest)
    gitx.archive_to(root, candidate, dest)
    pats = overlay_patterns(cfg)
    candidate_files = [p for p in gitx.ls_tree(root, candidate) if policy.match(p, pats)]
    return apply_protected_overlay(root, trusted_ref, cfg, allow, dest, candidate_files)


def trusted_config(root: Path, trusted_ref: str) -> dict:
    import json
    raw = gitx.show(root, trusted_ref, ".ai/project.json")
    if raw is None:
        raise Fail(f"the trusted reference {trusted_ref[:10]} has no .ai/project.json")
    return json.loads(raw.decode("utf-8"))


def _run_ui_inspection(backend: str, tree: Path, cfg: dict, ui_cfg: dict, timeout: float,
                       image: str | None, ui_artifacts_dir: Path | None) -> dict:
    """Run offline Playwright visual inspection inside the sandbox and collect read-only artifacts."""
    import json
    start_cmd = str(ui_cfg.get("start") or "").strip()
    url = str(ui_cfg.get("url") or (f"http://127.0.0.1:{ui_cfg['port']}" if ui_cfg.get("port") else "")).strip()
    if not start_cmd or not url:
        return {"ok": False, "error_kind": "ui_check",
                "error": "product_check.ui requires both 'start' and 'url' (or 'port')"}
    script_dir = tree / ".aistudio-ui-check"
    art_dir = tree / ".aistudio-ui-artifacts"
    script_dir.mkdir(parents=True, exist_ok=True)
    art_dir.mkdir(parents=True, exist_ok=True)
    (script_dir / "inspect.mjs").write_text(UI_INSPECT_SCRIPT, encoding="utf-8")
    color_schemes = [s for s in (ui_cfg.get("color_schemes") or ["light", "dark"]) if s in ("light", "dark")] or ["light"]
    contrast_check = ui_cfg.get("contrast_check", True) is not False
    strict_contrast = bool(ui_cfg.get("strict_contrast", False))
    routes = list(ui_cfg.get("routes") or ["/"])
    eff_timeout = max(float(timeout), 120.0) if (len(color_schemes) * len(routes) >= 2) else float(timeout)
    (script_dir / "config.json").write_text(json.dumps({
        "start": start_cmd,
        "url": url,
        "routes": routes,
        "ready_timeout": int(ui_cfg.get("ready_timeout") or 30),
        "wait_ms": int(ui_cfg.get("wait_ms") or 400),
        "color_schemes": color_schemes,
        "contrast_check": contrast_check,
        "strict_contrast": strict_contrast,
    }), encoding="utf-8")
    cmd = "node .aistudio-ui-check/inspect.mjs .aistudio-ui-check/config.json .aistudio-ui-artifacts"
    r = run_in_sandbox(backend, tree, cmd, eff_timeout, network=False, image=image or cfg.get("check_image"),
                       tool_dirs=cfg.get("sandbox_tool_dirs", ()))
    rep_file = art_dir / "report.json"
    report = None
    if rep_file.is_file():
        try:
            report = json.loads(rep_file.read_text(encoding="utf-8", errors="replace"))
        except ValueError:
            report = None
    if ui_artifacts_dir is not None and art_dir.is_dir():
        if ui_artifacts_dir.exists():
            for p in ui_artifacts_dir.rglob("*"):
                try:
                    p.chmod(0o700 if p.is_dir() else 0o600)
                except OSError:
                    pass
            shutil.rmtree(ui_artifacts_dir, ignore_errors=True)
        ui_artifacts_dir.mkdir(parents=True, exist_ok=True)
        for item in sorted(art_dir.iterdir()):
            if item.is_file() and (item.suffix.lower() in (".png", ".json")):
                dest_file = ui_artifacts_dir / item.name
                shutil.copy2(item, dest_file)
                dest_file.chmod(0o444)
    if report is None:
        tail = redact((r.stdout + "\n" + r.stderr).strip()[-1000:])
        missing_node = r.code == 127 or "node: not found" in tail.lower() or "playwright" in tail.lower()
        return {
            "ok": False,
            "error_kind": "missing_playwright" if missing_node else "ui_check",
            "error": (f"UI verification failed (exit {r.code}): {tail or 'no report.json produced'}"),
            "views": [],
        }
    if r.code != 0 or not report.get("ok"):
        report["ok"] = False
        report.setdefault("error_kind", "ui_check")
        report.setdefault("error", redact((r.stdout + "\n" + r.stderr).strip()[-1000:]) or f"exit {r.code}")
    return report


def verify(root: Path, candidate: str, trusted_ref: str, allow: list, backend: str, workdir: Path,
           flows: bool = False, image: str | None = None, ui_artifacts_dir: Path | None = None) -> dict:
    """Run the trusted verification commands on the exact candidate commit. Fails closed."""
    cfg = trusted_config(root, trusted_ref)
    tree = workdir / "tree"
    started = time.time()
    result = {"candidate": candidate, "trusted_ref": trusted_ref, "backend": backend, "ok": False,
              "commands": [], "overlay": [], "flows": [], "ui": None}
    if backend == "none":
        result["error"] = "no check sandbox"
        return result
    commands = list(cfg.get("verify") or [])
    if not commands:
        result["error"] = "the trusted project configuration has no verify commands"
        return result
    try:
        result["overlay"] = build_tree(root, candidate, trusted_ref, cfg, allow, tree)
        timeout = float(cfg.get("verify_timeout", 600))
        ok = True
        result["prepare"] = []
        for cmd in cfg.get("prepare") or []:
            # Dependencies are installed into the tree first. Network only when the trusted config allows it;
            # the verification commands below always run without network.
            r = run_in_sandbox(backend, tree, cmd, timeout, network=bool(cfg.get("prepare_network")),
                               image=image or cfg.get("check_image"), tool_dirs=cfg.get("sandbox_tool_dirs", ()))
            tail = redact("\n".join((r.stdout + "\n" + r.stderr).strip().splitlines()[-40:]))
            result["prepare"].append({"command": cmd, "code": r.code, "timed_out": r.timed_out,
                                      "secs": round(r.secs, 1), "tail": tail,
                                      "network": bool(cfg.get("prepare_network"))})
            if r.code != 0:
                result["commands"].append({"command": "prepare: " + cmd, "code": r.code, "timed_out": r.timed_out,
                                           "secs": round(r.secs, 1), "tail": tail})
                result["error_kind"] = "prepare"
                ok = False
                break
        if ok and result["prepare"]:
            # Re-apply protected overlay after prepare so build/install scripts cannot tamper with golden tests.
            result["overlay"].extend(apply_protected_overlay(root, trusted_ref, cfg, allow, tree))
        for cmd in commands if ok else []:
            r = run_in_sandbox(backend, tree, cmd, timeout, image=image or cfg.get("check_image"),
                               tool_dirs=cfg.get("sandbox_tool_dirs", ()))
            tail = redact("\n".join((r.stdout + "\n" + r.stderr).strip().splitlines()[-40:]))
            result["commands"].append({"command": cmd, "code": r.code, "timed_out": r.timed_out,
                                       "secs": round(r.secs, 1), "tail": tail})
            if r.code != 0:
                ok = False
                break
        if ok and flows:
            for cmd in cfg.get("product_flows") or []:
                r = run_in_sandbox(backend, tree, cmd, timeout, image=image or cfg.get("check_image"),
                                   tool_dirs=cfg.get("sandbox_tool_dirs", ()))
                result["flows"].append({"command": cmd, "code": r.code,
                                        "output": redact((r.stdout + r.stderr)[-6000:])})
            ui_cfg = (cfg.get("product_check") or {}).get("ui")
            if isinstance(ui_cfg, dict) and ui_cfg:
                ui_rep = _run_ui_inspection(backend, tree, cfg, ui_cfg, timeout, image, ui_artifacts_dir)
                result["ui"] = ui_rep
                if not ui_rep.get("ok"):
                    ok = False
                    result["error_kind"] = ui_rep.get("error_kind") or "ui_check"
                    result["error"] = ui_rep.get("error") or "UI visual verification failed"
        result["ok"] = ok
    finally:
        shutil.rmtree(tree, ignore_errors=True)
        result["secs"] = round(time.time() - started, 1)
    return result


def binding_check(root: Path, ref: str, backend: str, workdir: Path, image: str | None = None) -> dict:
    """Does the verify gate read this tree? Break one source file and require the gate to fail.

    The idea comes from Orkestra (Apache-2.0): a gate that ignores a broken source file proves nothing.
    """
    cfg = trusted_config(root, ref)
    commands = list(cfg.get("verify") or [])
    if backend == "none" or not commands:
        return {"verdict": "CANNOT-CHECK", "detail": "no sandbox or no verify command"}
    tree = workdir / "bind"
    gitx.archive_to(root, ref, tree)
    try:
        timeout = float(cfg.get("verify_timeout", 600))
        tools = cfg.get("sandbox_tool_dirs", ())
        eff_image = image or cfg.get("check_image")
        for c in cfg.get("prepare") or []:
            r = run_in_sandbox(backend, tree, c, timeout, network=bool(cfg.get("prepare_network")), image=eff_image,
                               tool_dirs=tools)
            if r.code != 0:
                return {"verdict": "CANNOT-CHECK", "detail": f"the prepare step fails: {c}"}
        clean = [run_in_sandbox(backend, tree, c, timeout, image=eff_image, tool_dirs=tools) for c in commands]
        bad = next((r for r in clean if r.code != 0), None)
        if bad is not None:
            tail = redact(" | ".join((bad.stdout + "\n" + bad.stderr).strip().splitlines()[-3:]))[:300]
            return {"verdict": "CANNOT-CHECK", "detail": f"the gate fails on the clean tree: {tail}"}
        sources = [p for p in gitx.ls_tree(root, ref)
                   if os.path.splitext(p)[1] in policy.SOURCE_EXT and "test" not in p.lower()
                   and not policy.match(p, overlay_patterns(cfg)) and not (tree / p).is_symlink()]
        if not sources:
            return {"verdict": "CANNOT-CHECK", "detail": "no source file to break"}
        victim = tree / sources[0]
        victim.write_text(victim.read_text(encoding="utf-8", errors="replace") + "\n)]}>( broken by aistudio\n")
        broken = [run_in_sandbox(backend, tree, c, timeout, image=eff_image, tool_dirs=tools) for c in commands]
        if all(r.code == 0 for r in broken):
            return {"verdict": "UNBOUND", "detail": f"the gate still passes with {sources[0]} broken"}
        return {"verdict": "BOUND", "detail": f"breaking {sources[0]} makes the gate fail"}
    finally:
        shutil.rmtree(tree, ignore_errors=True)


def new_workdir(project_id: str) -> Path:
    base = Path(tempfile.gettempdir()) / f"aistudio-{os.getuid()}" / project_id
    base.mkdir(parents=True, exist_ok=True)
    return Path(tempfile.mkdtemp(dir=base))


def _verify_manifest_dir(eng_dir: Path) -> tuple:
    import json
    manifest = eng_dir / "MANIFEST.json"
    if not manifest.exists():
        return False, "the engine manifest is missing"
    try:
        data = json.loads(manifest.read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return False, "the engine manifest is unreadable"
    for rel, digest in data.get("files", {}).items():
        f = eng_dir / rel
        if not f.exists() or sha256_file(f) != digest:
            return False, f"engine file {rel} differs from its manifest"
    return True, f"engine {data.get('version')} matches its manifest"


def engine_manifest_ok() -> tuple:
    """(ok, detail): the installed engine (and the running zipapp, if any) still matches its manifest."""
    cur = home() / "engines" / "current"
    checked = []
    if (cur / "MANIFEST.json").exists() or (cur / "aistudio.pyz").exists():
        ok, detail = _verify_manifest_dir(cur)
        if not ok:
            return False, detail
        checked.append((cur.resolve(), detail))
    pyz = Path(__file__).resolve().parent.parent
    if pyz.is_file():
        pyz_dir = pyz.parent.resolve()
        if not any(d == pyz_dir for d, _ in checked):
            ok, detail = _verify_manifest_dir(pyz_dir)
            if not ok:
                return False, detail
            checked.append((pyz_dir, detail))
    if checked:
        return True, checked[-1][1]
    return True, "no installed engine manifest (running from source)"
