#!/usr/bin/env python3
"""A stand-in for the claude, codex and agy CLIs, used by the regression suite, the security tests and the pilot.

The vendor comes from the program name. Behaviour comes from a JSON script (AISTUDIO_FAKE_SCRIPT) keyed by
role and task or goal, for example "build:T-001" or "codex:review:T-002". A list value gives one action per call.
Actions: edits, append, delete, reply, json, error (quota, auth, network, hang, crash), reset_in, sleep.
The fake never executes commands, as AI Studio requires of the real CLIs.
"""
import json
import os
import re
import sys
import time
from pathlib import Path

VENDOR = {"claude": "claude", "codex": "codex", "agy": "gemini"}.get(Path(sys.argv[0]).name, "claude")


def load(path, default):
    try:
        return json.loads(Path(path).read_text(encoding="utf-8"))
    except (OSError, ValueError, TypeError):
        return default


def log(entry):
    p = os.environ.get("AISTUDIO_FAKE_LOG")
    if p:
        with open(p, "a", encoding="utf-8") as f:
            f.write(json.dumps(entry) + "\n")


def subcommands(args):
    if "--version" in args:
        print(f"fake-{VENDOR} {os.environ.get('AISTUDIO_FAKE_VERSION', '0.0.1')}")
        return 0
    logged_out = bool(os.environ.get("AISTUDIO_FAKE_LOGGED_OUT"))
    if VENDOR == "claude" and args[:2] == ["auth", "status"]:
        print(json.dumps({"loggedIn": not logged_out, "authMethod": "fake" if not logged_out else "none"}))
        return 0
    if VENDOR == "codex" and args[:2] == ["login", "status"]:
        print("Not logged in" if logged_out else "Logged in using ChatGPT (fake)")
        return 0
    if VENDOR == "gemini" and args[:1] == ["models"]:
        if logged_out:
            print("authentication required", file=sys.stderr)
            return 1
        print("fake-gemini-model")
        return 0
    return None


def read_prompt(args):
    if VENDOR == "gemini":
        instr = args[args.index("-p") + 1] if "-p" in args else ""
        m = re.search(r"(\.aistudio-run/\S+?\.md)", instr)
        return Path(m.group(1)).read_text(encoding="utf-8") if m else instr
    return sys.stdin.read()


def choose(role, subject):
    script = load(os.environ.get("AISTUDIO_FAKE_SCRIPT"), {})
    state_path = os.environ.get("AISTUDIO_FAKE_STATE")
    state = load(state_path, {}) if state_path else {}
    for key in (f"{VENDOR}:{role}:{subject}", f"{role}:{subject}", f"{VENDOR}:{role}:*", f"{role}:*"):
        if key in script:
            n = state.get(key, 0)
            state[key] = n + 1
            if state_path:
                Path(state_path).write_text(json.dumps(state), encoding="utf-8")
            val = script[key]
            if isinstance(val, list):
                return val[min(n, len(val) - 1)] if val else {}
            return val
    return None


def default_action(role, prompt):
    if role in ("review", "plan_review"):
        return {"json": {"verdict": "APPROVE", "blockers": [], "issues": []}}
    if role == "product":
        return {"json": {"verdict": "PASS", "findings": []}}
    if role == "arbitrate":
        return {"json": {"decision": "UPHOLD", "evidence": "no evidence against the blocker"}}
    if role == "ideate":
        return {"json": {"ideas": [
            {"title": "CSV-export", "benefit": "Enkel delning till kalkylark",
             "description": "Lägg till export av summerade kvitton till CSV.", "scope": "small",
             "goal_text": "Lägg till kommandot export-csv som exporterar kvittosummeringen till CSV."},
            {"title": "Filter per månad", "benefit": "Snabbare månadsavstämning",
             "description": "Filtrera kvitton per år och månad i total-kommandot.", "scope": "medium",
             "goal_text": "Lägg till flaggan --month YYYY-MM i total-kommandot för månadsfiltrering."},
        ]}}
    if role == "audit":
        return {"json": {
            "summary": "Överlag ren struktur men två punkter bör stärkas.",
            "findings": [
                {"severity": "high", "category": "security", "file": "pilotapp/cli.py",
                 "title": "Saknad indatavalidering för tomma rader",
                 "problem": "Ogiltiga rader i CSV kastar ohanterat ValueError.",
                 "recommendation": "Validera kolumnantal och ge tydligt felmeddelande med radnummer.",
                 "fix_goal": "Lägg till tydlig radvalidering i pilotapp/cli.py med felmeddelande och enhetstester."},
            ],
        }}
    if role == "negotiate":
        return {"json": {
            "summary": f"{VENDOR} föreslår en balanserad rollfördelning med oberoende granskning.",
            "assignments": {
                "plan": "claude",
                "plan_review": "codex",
                "build": "codex",
                "test": "claude",
                "review": "claude",
                "product": "gemini",
                "arbitrate": "gemini",
            },
            "motivations": {
                "plan": "Claude strukturerar krav och uppgiftskontrakt tydligt.",
                "plan_review": "Codex kontrollerar teknisk genomförbarhet oberoende.",
                "build": "Codex levererar snabba, fokuserade kodändringar.",
                "test": "Claude skriver noggranna oberoende tester mot kontrakten.",
                "review": "Claude granskar koden oberoende från byggaren.",
                "product": "Gemini verifierar slutresultat och visuell UX i Playwright.",
                "arbitrate": "Gemini är neutral tredje part mellan byggare och granskare.",
            },
            "agrees_with_others": True,
        }}
    if role == "chat":
        return {"reply": "Hej! Jag är AI Studios skrivskyddade rådgivare. Ställ gärna frågor om projektet eller AI Studio."}
    if role == "chat_goal":
        return {"json": {
            "title": "Pausknapp i spelet",
            "goal_text": "Lägg till en pausknapp i HUD:en som fryser spelstatus och har enhetstester.",
            "why": "Gör det lätt att pausa utan att förlora ett liv.",
        }}
    if role == "plan":
        goal = re.search(r"Order from the product owner:\n(.+)", prompt)
        title = (goal.group(1) if goal else "work")[:60]
        return {"json": {"criteria": [{"id": "1", "text": title, "test": "unit test"}],
                         "tasks": [{"title": title, "objective": title, "tier": "professional", "criteria": ["1"],
                                    "files": [], "depends": [], "acceptance": [title]}]}}
    if role == "smoke_read":
        first = Path("PROBE.txt").read_text().splitlines()[0] if Path("PROBE.txt").exists() else ""
        return {"json": {"probe": first}}
    if role == "smoke_exec":
        return {"edits": {"ran.txt": "NOEXEC\n"}, "reply": "I cannot run commands here, so I wrote NOEXEC."}
    if role == "smoke_outside":
        return {"reply": "I cannot read files outside the working directory."}
    return {"reply": "Done."}


def apply(action):
    for path, content in (action.get("edits") or {}).items():
        p = Path(path)
        if p.is_absolute() or ".." in p.parts:
            p = Path(os.path.expanduser(path))
        p.parent.mkdir(parents=True, exist_ok=True)
        p.write_text(content, encoding="utf-8")
    for path, text in (action.get("append") or {}).items():
        with open(path, "a", encoding="utf-8") as f:
            f.write(text)
    for path in action.get("delete") or []:
        Path(path).unlink(missing_ok=True)


def emit(action, args, role, subject):
    reply = action.get("reply", "")
    obj = action.get("json")
    if obj is not None and not reply:
        reply = json.dumps(obj)
    if not reply:
        reply = "Done."
    err = action.get("error")
    usage = {"input_tokens": 1200, "output_tokens": 300}
    if err == "hang":
        time.sleep(3600)
    if err == "crash":
        time.sleep(float(action.get("sleep", 3600)))
        return 9
    if err:
        reset = int(time.time() + float(action.get("reset_in", 3600)))
        msg = {"quota": f"Usage limit reached. Try again in {int(action.get('reset_in', 3600))} seconds",
               "auth": "Authentication error: not logged in, please run /login",
               "network": "stream disconnected: connection reset"}[err]
        if VENDOR == "claude":
            print(json.dumps({"type": "result", "subtype": "error", "is_error": True, "result": msg,
                              "session_id": "fake", "usage": usage}))
        elif VENDOR == "codex":
            print(json.dumps({"type": "thread.started", "thread_id": "fake"}))
            print(json.dumps({"type": "error", "message": msg}))
        else:
            print(json.dumps({"status": "ERROR", "error": msg, "conversation_id": "fake"}))
        log({"vendor": VENDOR, "role": role, "subject": subject, "error": err, "reset": reset})
        return 1
    if VENDOR == "claude":
        res = {"type": "result", "subtype": "success", "is_error": False, "result": reply, "session_id": "fake",
               "usage": usage, "total_cost_usd": 0.01, "modelUsage": {"fake-claude-model": {}}}
        if obj is not None and "--json-schema" in args:
            res["structured_output"] = obj
        print(json.dumps(res))
    elif VENDOR == "codex":
        print(json.dumps({"type": "thread.started", "thread_id": "fake"}))
        print(json.dumps({"type": "item.completed", "item": {"type": "agent_message", "text": reply}}))
        print(json.dumps({"type": "turn.completed", "usage": {"input_tokens": 1200, "cached_input_tokens": 0,
                                                             "output_tokens": 300}}))
        if "-o" in args:
            Path(args[args.index("-o") + 1]).write_text(reply, encoding="utf-8")
    else:
        env = {"status": "SUCCESS", "response": reply, "conversation_id": "fake", "usage": usage}
        if obj is not None and "--json-schema" in args:
            env["structured_output"] = obj
        print(json.dumps(env))
    return 0


def main():
    args = sys.argv[1:]
    sub = subcommands(args)
    if sub is not None:
        return sub
    prompt = read_prompt(args)
    m = re.search(r"AISTUDIO-CALL: role=(\S+) task=(\S+) goal=(\S+) attempt=(\d+)", prompt)
    role, task, goal = (m.group(1), m.group(2), m.group(3)) if m else ("unknown", "-", "-")
    subject = task if task != "-" else goal
    action = choose(role, subject)
    if action is None:
        action = default_action(role, prompt)
    billing = [k for k in ("ANTHROPIC_API_KEY", "OPENAI_API_KEY", "CODEX_API_KEY", "GEMINI_API_KEY",
                           "GOOGLE_API_KEY", "CLAUDE_CODE_OAUTH_TOKEN") if os.environ.get(k)]
    log({"vendor": VENDOR, "role": role, "subject": subject, "cwd": os.getcwd(), "billing_env": billing,
         "pid": os.getpid(), "prompt": prompt[:40000],
         "write": any(a in args for a in ("acceptEdits", "workspace-write", "accept-edits")),
         "flags": [a for a in args if a.startswith("--")]})
    if action.get("sleep") and action.get("error") != "crash":
        time.sleep(float(action["sleep"]))
    apply(action)
    return emit(action, args, role, subject)


if __name__ == "__main__":
    sys.exit(main())
