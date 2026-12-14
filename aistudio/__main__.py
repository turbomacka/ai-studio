"""aistudio: an autonomous development team of Claude, Codex and Gemini under a deterministic conductor."""
from __future__ import annotations

import argparse
import os
import sys
from pathlib import Path

from .common import VERSION, Fail, err, out


def _project(args) -> Path:
    return Path(args.project or os.getcwd()).expanduser().resolve()


def cmd_doctor(a):
    from .install import doctor
    return doctor(Path(a.project).expanduser() if a.project else None, binding=a.binding, as_json=a.json)


def cmd_setup(a):
    from .install import setup
    return setup(Path(a.kit).expanduser() if a.kit else None, build_image=not a.no_image)


def cmd_smoke(a):
    from .smoke import smoke
    return smoke(a.agents.split(",") if a.agents else None, as_json=a.json)


def cmd_preflight(a):
    from .preflight import preflight
    return preflight(Path(a.orkestra).expanduser() if a.orkestra else None, Path(a.out) if a.out else None,
                     run_suite=not a.no_suite)


def cmd_pilot(a):
    from .pilot import run_pilot
    return run_pilot("real" if a.real else "fake", Path(a.out) if a.out else None, keep=a.keep)


def cmd_security(a):
    import contextlib
    import io
    from .pilot import run_security_suite
    if a.quiet:
        with contextlib.redirect_stdout(io.StringIO()):
            res = run_security_suite(quiet=True)
        for r in res:
            out(f"{'PASS' if r['passed'] else 'FAIL'}  {r['name']}: {r['detail']}")
    else:
        res = run_security_suite(quiet=False)
    out(f"\n{sum(r['passed'] for r in res)} of {len(res)} security tests passed")
    return 0 if all(r["passed"] for r in res) else 1


def cmd_selftest(a):
    import unittest
    from .install import engine_folder
    tests = engine_folder() / "tests"
    if not tests.is_dir():
        raise Fail("no tests folder found next to the engine")
    os.environ.setdefault("AISTUDIO_FAKEAGENT", str(tests / "fakeagent.py"))
    suite = unittest.defaultTestLoader.discover(str(tests), pattern="test_*.py", top_level_dir=str(tests))
    res = unittest.TextTestRunner(verbosity=0 if a.quiet else 2).run(suite)
    return 0 if res.wasSuccessful() else 1


def cmd_init(a):
    from .project import init
    r = init(Path(a.path).expanduser(), name=a.name or "", verify=a.verify or None, critical=a.critical or None,
             flows=a.flow or None, commit=not a.no_commit, prepare=a.prepare or None,
             prepare_network=a.prepare_network)
    for line in r["report"]:
        out(line)
    out(f"project id {r['id']}")
    return 0


def cmd_goal(a):
    from .project import add_goal
    out(f"{add_goal(_project(a), a.text, review_plan=getattr(a, 'review_plan', False))} queued")
    return 0


def cmd_park(a):
    from .project import park_goal
    res = park_goal(_project(a), a.goal_id, reason=a.reason or "")
    extra = f" (closed {', '.join(res['closed_questions'])})" if res.get("closed_questions") else ""
    out(f"{res['goal_id']} parked{extra}")
    return 0


def cmd_unpark(a):
    from .project import unpark_goal
    res = unpark_goal(_project(a), a.goal_id)
    out(f"{res['goal_id']} unparked -> {res['status']}")
    return 0


def cmd_run(a):
    from .conductor import Conductor
    return Conductor(_project(a)).run(max_hours=a.hours, forever=a.forever,
                                      negotiate_roles=getattr(a, "negotiate_roles", False),
                                      parallel=getattr(a, "parallel", None))


def cmd_autostart(a):
    from . import service
    if a.action == "add":
        out(f"registered {service.register(Path(a.path))}")
    elif a.action == "remove":
        out("removed" if service.unregister(Path(a.path)) else "was not registered")
    for p in service.registered():
        out(p)
    return 0


def cmd_mandate(a):
    from . import mandate
    if a.action == "show":
        mandate.show()
    elif a.action == "accept":
        done = mandate.accept(a.items or [])
        out("accepted: " + (", ".join(done) or "nothing new"))
    elif a.action == "revoke":
        done = mandate.revoke(a.items or [])
        out("revoked: " + (", ".join(done) or "nothing"))
    elif a.action == "exception":
        if not a.items:
            raise Fail("name the agent: aistudio mandate exception codex --reason ...")
        out(mandate.exception(a.items[0], a.reason, a.remove))
    return 0


def cmd_memory(a):
    from .memory import command
    return command(a.action, as_json=a.json, limit=a.limit)


def cmd_run_all(a):
    from .service import run_all
    return run_all(max_hours=a.hours)


def cmd_status(a):
    from .project import digest, status
    if a.digest:
        digest(_project(a))
        return 0
    status(_project(a), as_json=a.json)
    return 0


def cmd_stop(a):
    from . import gitx
    from .conductor import state_dir
    from .config import load_project
    cfg = load_project(gitx.toplevel(_project(a)))
    stop = state_dir(cfg["id"]) / "STOP"
    stop.parent.mkdir(parents=True, exist_ok=True)
    stop.write_text("stop requested\n")
    if a.now:
        lock = state_dir(cfg["id"]) / "lock"
        if lock.exists():
            import signal
            try:
                os.kill(int(lock.read_text().strip()), signal.SIGTERM)
            except (ValueError, OSError):
                pass
    out("Stop requested. The run finishes its current step and stops." if not a.now else "Stopped.")
    return 0


def cmd_answer(a):
    from . import advisor, gitx
    from .conductor import is_running
    from .config import load_project
    from .project import answer
    proj = _project(a)
    msg = answer(proj, a.question, a.text, a.accept, apply_release=not a.no_apply)
    out(msg)
    try:
        root = gitx.toplevel(proj)
        cfg = load_project(root)
    except Fail:
        root, cfg = None, None
    if root and cfg:
        if "released to " in msg:
            pv = advisor.preview_hints(root, cfg)
            if pv:
                out(f"Nästa steg: {pv['note']}")
                out(f"  {pv['command']}")
        elif "queued" in msg and not is_running(cfg["id"]):
            out(f"Nästa steg: starta teamet med: aistudio run --project {root} --hours 2")
    return 0


def cmd_next(a):
    import json
    from . import advisor
    proj = Path(a.project).expanduser().resolve() if a.project else Path.cwd()
    data = advisor.guide_project(proj)
    if a.json:
        out(json.dumps(data, indent=2, ensure_ascii=False))
    else:
        out(advisor.format_guide(data))
    return 0


def cmd_chat(a):
    import json
    from . import advisor
    proj = Path(a.project).expanduser().resolve() if a.project else (Path.cwd() if not a.general else None)
    raw_parts = list(getattr(a, "message", None) or [])
    use_stdin = bool(getattr(a, "stdin", False)) or raw_parts == ["-"]
    if use_stdin:
        message = sys.stdin.read().strip()
        if not message:
            raise Fail("empty prompt on stdin")
    else:
        message = " ".join(raw_parts).strip()
    if message:
        res = advisor.chat_turn(message, project_path=proj, history=[], agent=a.agent, goal_mode=a.goal)
        if a.json:
            out(json.dumps(res, indent=2, ensure_ascii=False))
            return 0 if res["ok"] else 1
        if not res["ok"]:
            raise Fail(res.get("error") or "chat failed")
        if a.goal and res.get("structured"):
            st = res["structured"]
            out(f"[{res['agent']}] {st['title']}")
            out(f"  Mål:    {st['goal_text']}")
            out(f"  Varför: {st['why']}")
        else:
            out(f"[{res['agent']}] {res['reply']}")
        return 0
    return advisor.chat_repl(project_path=proj, agent=a.agent)


def cmd_rollback(a):
    from .install import rollback
    out(f"engine {rollback(a.to)} is current")
    return 0


def cmd_activate(a):
    import shutil
    import tempfile
    from .install import install_from, release_source
    kit = Path(a.kit).expanduser()
    if (kit / ".git").exists():
        tmp = Path(tempfile.mkdtemp(prefix="aistudio-activate-"))
        try:
            src, commit, tag = release_source(kit, tmp / "kit")
            out(f"activating release {tag} ({commit[:10]})")
            out(f"engine {install_from(src, approve_policy=a.approve_policy)} is current")
        finally:
            shutil.rmtree(tmp, ignore_errors=True)
    else:
        out(f"engine {install_from(kit, approve_policy=a.approve_policy)} is current")
    return 0


def cmd_trust(a):
    from . import gitx
    from .conductor import Conductor
    c = Conductor(_project(a))
    commit = gitx.rev(c.root, a.ref)
    c.set_baseline(commit, a.reason or "set by the product owner")
    out(f"trusted baseline is now {commit[:10]}")
    return 0


def cmd_handover(a):
    """Give the team its own repository of AI Studio. Creates it from the kit when it does not exist yet."""
    import shutil
    from . import gitx
    from .install import source_root
    from .project import add_goal, init
    target = Path(a.repo).expanduser().resolve()
    if not (target / ".git").exists():
        kit = Path(a.source).expanduser().resolve() if a.source else (source_root() or Path.home() / "ai-studio-kit")
        if not (kit / "VERSION").exists() or not (kit / "aistudio").is_dir():
            raise Fail(f"{kit} is not an AI Studio kit folder (give it with --from)")
        if target.exists() and any(target.iterdir()):
            raise Fail(f"{target} exists and is not empty; give an empty or new folder")
        shutil.copytree(kit, target, dirs_exist_ok=True,
                        ignore=shutil.ignore_patterns(".git", "__pycache__", "*.pyc", "pilot-results"))
        (target / ".gitignore").write_text("__pycache__/\n*.pyc\npilot-results/\n", encoding="utf-8")
        gitx.git(["init", "-q", "-b", "main"], target)
        gitx.git(["add", "-A"], target)
        gitx.git(["commit", "-q", "-m", f"AI Studio {(kit / 'VERSION').read_text().strip()} from the kit"], target)
        out(f"created the team's repository at {target}")
    r = init(target, name="AI Studio", critical=["aistudio/policy.py", "aistudio/sandbox.py", "aistudio/conductor.py",
                                                 "aistudio/gitx.py", "aistudio/adapters.py", "aistudio/install.py",
                                                 "aistudio/mandate.py"],
             verify=["python3 -m unittest discover -s tests -t tests -q"])
    for line in r["report"]:
        out(line)
    from . import service
    service.register(target)
    for g in a.goal or []:
        out(f"{add_goal(target, g)} queued: {g[:70]}")
    out("Handover ready. aistudio run-all now also runs the team on its own repository.")
    out("A released version becomes the running engine only through: aistudio activate " + str(target))
    return 0


def cmd_roles(a):
    import json
    from . import roles
    proj = Path(a.project).expanduser().resolve() if a.project else None
    if a.action == "show":
        data = roles.show_roles(proj)
        out(json.dumps(data, indent=2, ensure_ascii=False) if a.json else roles.format_roles(data))
        return 0
    if a.action == "set":
        res = roles.set_roles(a.items or [], proj)
        if a.json:
            out(json.dumps(res, indent=2, ensure_ascii=False))
        else:
            pairs = ", ".join(f"{r}={' > '.join(v)}" for r, v in res["updated"].items())
            scope = f"projektet {res['project']}" if res["scope"] == "project" else "globalt"
            out(f"Roller uppdaterade ({scope}): {pairs}")
        return 0
    if a.action == "mode":
        if not a.items:
            raise Fail("specify mode: aistudio roles mode static  or  aistudio roles mode negotiate")
        res = roles.set_mode(a.items[0], proj)
        if a.json:
            out(json.dumps(res, indent=2, ensure_ascii=False))
        else:
            scope = f"projektet {res['project']}" if res["scope"] == "project" else "globalt"
            out(f"Rollläge satt till '{res['mode']}' ({scope}).")
        return 0
    if a.action == "reset":
        res = roles.reset_roles(proj)
        if a.json:
            out(json.dumps(res, indent=2, ensure_ascii=False))
        else:
            scope = f"projektet {res['project']}" if res["scope"] == "project" else "globalt"
            out(f"Rollfördelning återställd till standard ({scope}).")
        return 0
    if a.action == "model":
        items = list(a.items or [])
        if not items:
            from .config import load_user
            _, _, st = roles.project_store(proj, allow_configured_root=True)
            try:
                rm = roles.effective_role_models(load_user(), st)
            finally:
                if st:
                    st.close()
            if a.json:
                out(json.dumps(rm, indent=2, ensure_ascii=False))
            elif not rm:
                out("Inga rollspecifika modellprofiler satta (alla roller använder agentens standardmodell).")
            else:
                for rname, amap in sorted(rm.items()):
                    for ag, prof in sorted(amap.items()):
                        ef = f" (effort={prof['effort']})" if prof.get("effort") else ""
                        out(f"  {rname:<12} {ag:<7} -> {prof.get('model') or 'standard'}{ef}")
            return 0
        if len(items) < 2:
            raise Fail("ange: aistudio roles model <roll> <agent> [modell] [--effort low|medium|high] [--clear]")
        rname, ag = items[0], items[1]
        model_val = items[2] if len(items) >= 3 else None
        rm = roles.set_role_model(rname, ag, model=model_val, effort=a.effort, project_path=proj, clear=a.clear)
        if a.json:
            out(json.dumps(rm, indent=2, ensure_ascii=False))
        else:
            out(f"Modellprofil uppdaterad för {rname}/{ag}.")
        return 0
    if a.action == "negotiate":
        target = proj or Path.cwd()
        goal_title = a.goal or " ".join(a.items or []).strip()
        if not goal_title:
            from .conductor import open_store
            from .config import load_project
            from . import gitx
            root = gitx.toplevel(target)
            cfg = load_project(root)
            if cfg:
                st = open_store(cfg["id"])
                gs = st.goals("queued") or st.goals("active") or st.goals()
                if gs:
                    goal_title = gs[-1]["title"]
        res = roles.negotiate_roles(
            target, goal_title=goal_title,
            say_fn=(None if a.json else (lambda msg: out(f"  ... {msg}"))),
        )
        if a.json:
            out(json.dumps(res, indent=2, ensure_ascii=False))
            return 0 if res.get("status") == "ok" else 1
        if res.get("status") != "ok":
            out(f"Rollförhandling {res.get('status')}: {res.get('reason', '')}")
            return 1
        out(roles.format_roles(roles.show_roles(target)))
        return 0
    raise Fail(f"unknown roles action: {a.action}")


def cmd_spark(a):
    import json
    from .conductor import Conductor
    from .project import spark
    res = spark(Path(a.path), a.prompt, stack=a.stack, ui=a.ui, name=a.name or "",
                prepare_network=a.prepare_network, build_ui_image=not a.no_image)
    if a.negotiate_roles:
        from . import roles
        roles.set_mode("negotiate", Path(res["root"]))
        res["role_mode"] = "negotiate"
    if a.json:
        out(json.dumps(res, indent=2, ensure_ascii=False))
    else:
        for line in res["report"]:
            out(line)
        out(f"project ready at {res['root']} (stack={res['stack']}, ui={'on' if res['ui'] else 'off'}, goal={res['goal']})")
        if not a.run:
            out(f"Start the team with: aistudio run --project {res['root']} --hours {a.hours:g}")
            out(f"Need guidance or want to discuss? Run: aistudio next --project {res['root']}  or  aistudio chat --project {res['root']}")
    if a.run:
        return Conductor(Path(res["root"])).run(max_hours=a.hours, negotiate_roles=a.negotiate_roles,
                                                parallel=getattr(a, "parallel", None))
    return 0


def cmd_audit(a):
    import json
    import tempfile
    from . import adapters, gitx, memory, prompts
    from .conductor import Conductor, open_ledger
    from .config import load_project, load_user
    root = gitx.toplevel(_project(a))
    if load_project(root):
        res = Conductor(root).audit(focus=a.focus or "", save_questions=not a.no_inbox)
    else:
        # Standalone read-only audit on a git repo without .ai/ — never modifies the repository.
        ucfg = load_user()
        if not any((ucfg.get("mandate") or {}).get(x) for x in ("claude", "codex", "gemini")):
            raise Fail("no agent has an accepted mandate yet; read and decide D1 to D3 with: aistudio mandate show")
        ledger = open_ledger()
        agent = None
        for cand in ucfg["roles"].get("audit", ["claude", "codex", "gemini"]):
            if not (ucfg.get("mandate") or {}).get(cand):
                continue
            ad = adapters.make(cand, ucfg["agents"])
            cap = ledger.capability(cand)
            if ad.installed() and ((cap and cap.get("unattended")) or cand in (ucfg.get("security_exceptions") or {})):
                agent = cand
                break
        if not agent:
            raise Fail("no cleared agent available for read-only audit (run: aistudio doctor)")
        tip = gitx.rev(root, "HEAD")
        tree_files = gitx.ls_tree(root, tip)
        tree_summary = "\n".join(tree_files[:150]) + (f"\n... ({len(tree_files) - 150} more)" if len(tree_files) > 150 else "")
        skills, _ = memory.load_skills()
        sel, _ = memory.select_skills(skills, "audit", paths=tree_files)
        with tempfile.TemporaryDirectory(prefix="aistudio-audit-") as tmp:
            work = Path(tmp) / "wt"
            gitx.add_detached(root, work, tip)
            try:
                p_text = prompts.audit(root.name, "", "", tree_summary, focus=a.focus or "",
                                       skills_text=memory.format_skills_section(sel))
                r = adapters.make(agent, ucfg["agents"]).invoke(
                    "audit", False, p_text, work, float(ucfg["timeouts"]["agent"]), prompts.AUDIT_SCHEMA
                )
                ledger.record_usage(f"audit:{root.name}", agent, "audit", r.secs, r.usage, r.ok)
            finally:
                gitx.remove_worktree(root, work)
        if not r.ok:
            res = {"status": "failed", "reason": f"{agent} {r.kind}: {r.detail[:200]}", "summary": "",
                   "findings": [], "questions": []}
        else:
            st = r.structured or {}
            res = {"status": "ok", "agent": agent, "summary": st.get("summary", ""),
                   "findings": list(st.get("findings") or [])[:8], "questions": []}
    if a.json:
        out(json.dumps(res, indent=2, ensure_ascii=False))
    elif res["status"] != "ok":
        out(f"audit failed: {res.get('reason', '')}")
    else:
        out(f"Audit by {res.get('agent', '?')}: {res.get('summary', '')}")
        for i, f in enumerate(res.get("findings") or [], start=1):
            loc = f" ({f['file']})" if f.get("file") else ""
            out(f"  {i}. [{str(f.get('severity', '')).upper()}/{f.get('category', '')}] {f.get('title', '')}{loc}")
            out(f"     Problem: {f.get('problem', '')}")
            out(f"     Fix:     {f.get('recommendation', '')}")
        if res.get("questions"):
            out("Actionable fixes added to INBOX.md: " + ", ".join(res["questions"]))
            out("Accept one with: aistudio answer <Q-id> --accept --project " + str(root))
    return 0 if res["status"] == "ok" else 1


def cmd_evolve(a):
    from . import gitx
    from .conductor import Conductor
    from .config import load_project
    from .project import add_goal, init
    root = gitx.toplevel(_project(a))
    if not load_project(root):
        r = init(root, prepare_network=a.prepare_network)
        for line in r["report"]:
            out(line)
    if a.prompt:
        gid = add_goal(root, a.prompt)
        out(f"{gid} queued")
    if a.no_run:
        return 0
    return Conductor(root).run(max_hours=a.hours, negotiate_roles=getattr(a, "negotiate_roles", False),
                               parallel=getattr(a, "parallel", None))


def cmd_ideate(a):
    import json
    from .conductor import Conductor
    res = Conductor(_project(a)).ideate(force=a.force, automatic=False)
    if a.json:
        out(json.dumps(res, indent=2, ensure_ascii=False))
    elif res["status"] == "cooldown":
        hrs = round(res.get("remaining_seconds", 0) / 3600, 1)
        out(f"ideation cooldown active ({hrs} h left); pass --force to run manually now")
    elif res["status"] != "ok":
        out(f"ideation {res['status']}: {res.get('reason', '')}")
    else:
        out(f"created {len(res['questions'])} proposal(s): {', '.join(res['questions']) or 'none (all duplicates)'}")
    return 0 if res["status"] in ("ok", "cooldown") else 1


def cmd_github(a):
    import json
    from . import github, gitx
    from .config import load_project
    root = gitx.toplevel(_project(a))
    cfg = load_project(root) or {"id": "", "name": root.name}
    if a.action == "status":
        res = github.remote_info(root, cfg, fetch=a.fetch, branch=a.branch)
        if a.json:
            out(json.dumps(res, indent=2, ensure_ascii=False))
        else:
            if not res["connected"]:
                out(f"GitHub: ej kopplad ({res['gh_hint']})")
            else:
                out(f"GitHub: {res['slug'] or res['remote_url']} · gren {res['branch']} · {res['state']} "
                    f"(↑{res['ahead']} ↓{res['behind']})")
                if res["touches_workflows"]:
                    out("  VARNING: o-pushade commits ändrar .github/ (workflows/actions)")
        return 0
    if a.action == "connect":
        res = github.connect(root, cfg, remote_url=a.url or "", create_name=a.create or "", private=not a.public)
        out(json.dumps(res, indent=2, ensure_ascii=False) if a.json else f"Kopplad till {res['remote_url']}")
        return 0
    if a.action == "sync":
        res = github.sync_pull(root, cfg, branch=a.branch)
        out(json.dumps(res, indent=2, ensure_ascii=False) if a.json else f"Synkad: {res['branch']} ({res['state']})")
        return 0
    if a.action == "push":
        res = github.push_branch(root, cfg, branch=a.branch, include_tags=a.tags, allow_workflows=a.allow_workflows)
        out(json.dumps(res, indent=2, ensure_ascii=False) if a.json else f"Pushad: {res['branch']} -> {res['remote_url']}")
        return 0
    if a.action == "pr":
        res = github.create_pr(root, cfg, title=a.title or "", base=a.base, head=a.head, allow_workflows=a.allow_workflows)
        if a.json:
            out(json.dumps(res, indent=2, ensure_ascii=False))
        else:
            out(res["message"])
            if res.get("url"):
                out(f"  {res['url']}")
        return 0
    raise Fail(f"unknown github action: {a.action}")


def cmd_local(a):
    import json
    from . import local_http
    from .common import write_json
    from .config import ensure_user_config, load_user, user_config_path
    ensure_user_config()
    ucfg = load_user()
    lcfg = dict((ucfg.get("agents") or {}).get("local") or {})
    if a.action == "probe" or a.action == "status":
        url = a.url or lcfg.get("url") or "http://127.0.0.1:11434/v1"
        ok, models, detail = local_http.probe_endpoint(url)
        res = {"enabled": bool(lcfg.get("enabled")), "url": url, "model": lcfg.get("model") or "",
               "reachable": ok, "models": models, "detail": detail, "experimental": True}
        if a.json:
            out(json.dumps(res, indent=2, ensure_ascii=False))
        else:
            st = "aktiverad" if res["enabled"] else "avstängd"
            out(f"Lokal modell (experimentell): {st} · {url} · vald modell: {res['model'] or '(auto)'}")
            out(f"  Status: {detail}")
            if models:
                out("  Modeller: " + ", ".join(models[:10]))
        return 0 if ok or a.action == "status" else 1
    if a.action == "enable":
        url = local_http.validate_local_endpoint(a.url or lcfg.get("url") or "http://127.0.0.1:11434/v1")
        lcfg["enabled"] = True
        lcfg["url"] = url
        if a.model:
            lcfg["model"] = a.model.strip()
        ucfg.setdefault("agents", {})["local"] = lcfg
        write_json(user_config_path(), ucfg)
        out(f"Lokal HTTP-adapter aktiverad (experimentell): {url} (modell: {lcfg.get('model') or 'auto'}).")
        out("Kom ihåg: acceptera mandat D10 (`aistudio mandate accept local`) och kör `aistudio smoke --agents local`.")
        return 0
    if a.action == "disable":
        lcfg["enabled"] = False
        ucfg.setdefault("agents", {})["local"] = lcfg
        write_json(user_config_path(), ucfg)
        out("Lokal HTTP-adapter avstängd.")
        return 0
    raise Fail(f"unknown local action: {a.action}")


def cmd_mcp_ro(a):
    from .mcp_ro import serve
    return serve(a.root)


def cmd_ui(a):
    from .webui import serve
    kw = {"project": a.project, "host": a.host, "port": a.port, "open_browser": not a.no_browser}
    if getattr(a, "allow_host", None):
        kw["allow_hosts"] = a.allow_host
    serve(**kw)
    return 0


def main(argv=None) -> int:
    p = argparse.ArgumentParser(prog="aistudio", description=__doc__)
    p.add_argument("--version", action="version", version=f"aistudio {VERSION}")
    sub = p.add_subparsers(dest="cmd", required=True)

    def add(name, fn, help_text):
        sp = sub.add_parser(name, help=help_text)
        sp.set_defaults(fn=fn)
        return sp

    s = add("ui", cmd_ui, "open the local AI Studio web interface")
    s.add_argument("--project")
    s.add_argument("--port", type=int, default=8765)
    s.add_argument("--host", default="127.0.0.1")
    s.add_argument("--no-browser", action="store_true")
    s.add_argument("--allow-host", action="append",
                   help="allow a private Tailscale *.ts.net host header when proxied via tailscale serve")
    s = add("doctor", cmd_doctor, "diagnose the environment and the project")
    s.add_argument("--project")
    s.add_argument("--binding", action="store_true", help="also prove the verify gate reads the tree")
    s.add_argument("--json", action="store_true")
    s = add("setup", cmd_setup, "install or update the engine from the kit folder")
    s.add_argument("--kit")
    s.add_argument("--no-image", action="store_true")
    s = add("smoke", cmd_smoke, "smoke-test the real agent CLIs and clear them for unattended use")
    s.add_argument("--agents")
    s.add_argument("--json", action="store_true")
    s = add("preflight", cmd_preflight, "qualify the execution engines")
    s.add_argument("--orkestra", help="path to an Orkestra checkout (cloned when left out)")
    s.add_argument("--out")
    s.add_argument("--no-suite", action="store_true")
    s = add("pilot", cmd_pilot, "run the five pilot scenarios and write DECISION.md")
    s.add_argument("--real", action="store_true", help="use the signed-in CLIs instead of the stand-ins")
    s.add_argument("--fake", action="store_true")
    s.add_argument("--out")
    s.add_argument("--keep", action="store_true")
    s = add("security-tests", cmd_security, "run the negative security tests")
    s.add_argument("--quiet", action="store_true", help="print only the results")
    s = add("selftest", cmd_selftest, "run the regression suite")
    s.add_argument("--quiet", action="store_true")
    s = add("init", cmd_init, "add the AI Studio layer to a project")
    s.add_argument("path")
    s.add_argument("--name")
    s.add_argument("--verify", action="append")
    s.add_argument("--critical", action="append")
    s.add_argument("--flow", action="append")
    s.add_argument("--prepare", action="append", help="dependency install command, run before the checks")
    s.add_argument("--prepare-network", action="store_true",
                   help="let the prepare step reach package registries (the checks never get network)")
    s.add_argument("--no-commit", action="store_true")
    s = add("goal", cmd_goal, "queue a goal for the team")
    s.add_argument("text")
    s.add_argument("--project")
    s.add_argument("--review-plan", action="store_true",
                   help="pause after planning so you can approve the task list before coding starts")
    s = add("park", cmd_park, "park a queued, blocked or paused goal and close its non-release questions")
    s.add_argument("goal_id")
    s.add_argument("--reason", help="optional reason for parking the goal")
    s.add_argument("--project")
    s = add("unpark", cmd_unpark, "re-activate a parked goal")
    s.add_argument("goal_id")
    s.add_argument("--project")
    for name, fn, h in (("run", cmd_run, "run the team"), ("resume", cmd_run, "resume after an interruption")):
        s = add(name, fn, h)
        s.add_argument("--project")
        s.add_argument("--hours", type=float)
        s.add_argument("--forever", action="store_true")
        s.add_argument("--negotiate-roles", action="store_true",
                       help="let cleared agents motivate and agree on role assignments before planning")
        s.add_argument("--parallel", type=int, help="max independent tasks to run concurrently (1-4)")
    s = add("status", cmd_status, "show progress and what blocks it")
    s.add_argument("--project")
    s.add_argument("--json", action="store_true")
    s.add_argument("--digest", action="store_true")
    s = add("stop", cmd_stop, "stop the team after its current step")
    s.add_argument("--project")
    s.add_argument("--now", action="store_true")
    s = add("answer", cmd_answer, "answer a question from the team")
    s.add_argument("question")
    s.add_argument("text", nargs="?")
    s.add_argument("--accept", action="store_true")
    s.add_argument("--no-apply", action="store_true",
                   help="mark a release question approved without publishing immediately")
    s.add_argument("--project")
    for name in ("next", "guide"):
        s = add(name, cmd_next, "show plain-language status and exact next steps (alias: guide)")
        s.add_argument("--project")
        s.add_argument("--json", action="store_true")
    for name in ("chat", "ask"):
        s = add(name, cmd_chat, "strictly read-only advisor chat about your project and AI Studio")
        s.add_argument("message", nargs="*", help="optional one-shot question (use '-' or --stdin to read from stdin)")
        s.add_argument("--stdin", action="store_true", help="read the question from stdin (safe for flags, -> and code)")
        s.add_argument("--project")
        s.add_argument("--agent", choices=["claude", "codex", "gemini"], help="choose a specific advisor model")
        s.add_argument("--general", action="store_true", help="ignore any project in the current directory")
        s.add_argument("--goal", action="store_true", help="draft a structured goal from the message")
        s.add_argument("--json", action="store_true")
    s = add("rollback", cmd_rollback, "return to the previous engine version")
    s.add_argument("--to")
    s = add("activate", cmd_activate, "test and activate an engine version from a kit folder")
    s.add_argument("kit")
    s.add_argument("--approve-policy", action="store_true")
    s = add("autostart", cmd_autostart, "projects that run-all keeps running")
    s.add_argument("action", choices=["add", "remove", "list"])
    s.add_argument("path", nargs="?", default=".")
    s = add("run-all", cmd_run_all, "keep every registered project's team running (used at sign-in)")
    s.add_argument("--hours", type=float)
    s = add("mandate", cmd_mandate, "the product owner's decisions D1 to D6 (silence grants nothing)")
    s.add_argument("action", choices=["show", "accept", "revoke", "exception"])
    s.add_argument("items", nargs="*")
    s.add_argument("--reason")
    s.add_argument("--remove", action="store_true")
    s = add("roles", cmd_roles, "assign team roles manually or let the agents motivate and negotiate them")
    s.add_argument("action", choices=["show", "set", "mode", "negotiate", "reset", "model"])
    s.add_argument("items", nargs="*", help="ROLE=AGENT pairs for set, static|negotiate for mode, or ROLE AGENT [MODEL] for model")
    s.add_argument("--project", help="apply to a specific project (omit for global config)")
    s.add_argument("--goal", help="optional goal description when running `roles negotiate`")
    s.add_argument("--effort", choices=["low", "medium", "high"], help="reasoning effort for `roles model`")
    s.add_argument("--clear", action="store_true", help="clear a per-role model profile")
    s.add_argument("--json", action="store_true")
    s = add("github", cmd_github, "connect, sync, safely push, or open a verified Pull Request on GitHub")
    s.add_argument("action", choices=["status", "connect", "sync", "push", "pr"])
    s.add_argument("--project")
    s.add_argument("--url", help="existing GitHub repo URL (HTTPS or SSH) for connect")
    s.add_argument("--create", help="new GitHub repo name to create via gh CLI for connect")
    s.add_argument("--public", action="store_true", help="make newly created GitHub repo public (default: private)")
    s.add_argument("--branch", help="target branch (defaults to integration branch dev)")
    s.add_argument("--base", help="PR base branch (defaults to release branch main)")
    s.add_argument("--head", help="PR head branch (defaults to integration branch dev)")
    s.add_argument("--title", help="PR title")
    s.add_argument("--fetch", action="store_true", help="fetch origin before reporting status")
    s.add_argument("--tags", action="store_true", help="also push tags on push")
    s.add_argument("--allow-workflows", action="store_true", help="explicitly approve pushing .github/ changes")
    s.add_argument("--json", action="store_true")
    s = add("local", cmd_local, "configure or probe an experimental local OpenAI-compatible model (Ollama / LM Studio)")
    s.add_argument("action", choices=["status", "enable", "disable", "probe"])
    s.add_argument("--url", help="local/private OpenAI-compatible base URL (e.g. http://127.0.0.1:11434/v1)")
    s.add_argument("--model", help="model name served by Ollama or LM Studio")
    s.add_argument("--json", action="store_true")
    s = add("memory", cmd_memory, "the organisational memory: observations, run data, patterns, rules")
    s.add_argument("action", choices=["stats", "observations", "patterns", "rules"])
    s.add_argument("--json", action="store_true")
    s.add_argument("--limit", type=int, default=30)
    s = add("trust", cmd_trust, "move the trusted baseline (product owner only)")
    s.add_argument("ref")
    s.add_argument("--reason")
    s.add_argument("--project")
    s = add("handover", cmd_handover, "let AI Studio develop its own next version")
    s.add_argument("repo", help="the team's own repository of AI Studio (created from the kit when missing)")
    s.add_argument("--from", dest="source", help="kit folder to copy from (default: this kit or ~/ai-studio-kit)")
    s.add_argument("--goal", action="append")
    s = add("ideate", cmd_ideate, "propose 2-3 concrete next goals (strictly read-only)")
    s.add_argument("--project")
    s.add_argument("--force", action="store_true", help="bypass the 7-day automatic cooldown")
    s.add_argument("--json", action="store_true")
    for name in ("spark", "new"):
        s = add(name, cmd_spark, "create a new project from a single prompt (alias: new)")
        s.add_argument("path", help="target directory for the new project")
        s.add_argument("prompt", help="what to build (also queued as G-001)")
        s.add_argument("--name", help="display name for the project")
        s.add_argument("--stack", choices=["auto", "web", "python"], default="auto")
        s.add_argument("--ui", action="store_true", help="enable Playwright visual UI verification")
        s.add_argument("--prepare-network", action="store_true")
        s.add_argument("--no-image", action="store_true", help="do not auto-build the Playwright UI container image")
        s.add_argument("--run", action="store_true", help="immediately start the team after scaffolding")
        s.add_argument("--negotiate-roles", action="store_true",
                       help="set project role mode to negotiate so agents agree on roles before planning")
        s.add_argument("--parallel", type=int, help="max independent tasks to run concurrently (1-4)")
        s.add_argument("--hours", type=float, default=2.0)
        s.add_argument("--json", action="store_true")
    for name in ("audit", "inspect"):
        s = add(name, cmd_audit, "run a strictly read-only audit of an existing repository (alias: inspect)")
        s.add_argument("--project")
        s.add_argument("--focus", help="optional focus area (e.g. 'security', 'ux', 'performance')")
        s.add_argument("--no-inbox", action="store_true", help="do not save high/critical findings into INBOX.md")
        s.add_argument("--json", action="store_true")
    for name in ("evolve", "grow"):
        s = add(name, cmd_evolve, "queue a new goal on an existing project and start building right away (alias: grow)")
        s.add_argument("prompt", nargs="?", help="optional next feature/change to build")
        s.add_argument("--project")
        s.add_argument("--hours", type=float, default=2.0)
        s.add_argument("--prepare-network", action="store_true")
        s.add_argument("--negotiate-roles", action="store_true",
                       help="let cleared agents negotiate roles before planning the goal")
        s.add_argument("--parallel", type=int, help="max independent tasks to run concurrently (1-4)")
        s.add_argument("--no-run", action="store_true", help="queue only without starting the run immediately")
    s = add("_mcp-ro", cmd_mcp_ro, argparse.SUPPRESS)
    s.add_argument("root", help="workspace root directory")
    a = p.parse_args(argv)
    try:
        return int(a.fn(a) or 0)
    except Fail as e:
        err(f"aistudio: {e}")
        return 2
    except KeyboardInterrupt:
        err("aistudio: interrupted")
        return 130


if __name__ == "__main__":
    sys.exit(main())
