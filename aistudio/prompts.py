"""Prompts and output schemas. Agents read files themselves; prompts carry pointers and the task at hand."""
from __future__ import annotations

import json

RULES = """Rules for this run:
- You cannot run commands, Docker, browsers, or tests. AI Studio runs every check in an isolated offline sandbox and shows you the output.
  NEVER write `BLOCKED:` because you cannot run commands, tests, or inspect sandbox output — finish your edits
  and let AI Studio run the sandbox checks automatically after your reply.
  NEVER assume or demand that another agent will execute Docker/shell commands and commit runtime logs, screenshots, or evidence files into git.
- Edit only what the task needs and keep the total diff compact (well under 800 lines; split or trim boilerplate if needed). Never edit .ai/, tests/golden/, AGENTS.md, CLAUDE.md or any agent settings
  or instruction file (AGENTS.override.md, CLAUDE.local.md, GEMINI.md, .claude/, .codex/, .gemini/, .mcp.json).
  AI Studio restores such edits and records them as security incidents.
- Never write credentials, tokens or real personal or financial data into any file.
- Do not weaken the product requirements in .ai/requirements/ or the acceptance criteria to make work pass.
- If you need a decision you cannot make from the repository, end your reply with one line per question:
  BLOCKED: <question>
- Record each assumption you make on its own line: ASSUMPTION: <assumption>"""


def header(role: str, task: str = "", goal: str = "", attempt: int = 0) -> str:
    return f"AISTUDIO-CALL: role={role} task={task or '-'} goal={goal or '-'} attempt={attempt}\n\n"


def build(task: dict, contract: dict, kind: str, detail: str = "", skills_text: str = "") -> str:
    intro = {
        "build": "Implement the task in the contract below.",
        "fix_checks": "The verification checks failed on your last change. Fix the cause shown below.",
        "fix_review": "An independent reviewer raised blocking findings. Fix each one, or dispute it with evidence.",
        "fix_tests": "Independent tests written from the contract fail. Fix the implementation, not the tests.",
        "fix_product": "Product verification found defects against the requirements. Fix them.",
    }[kind]
    parts = [header("build", task["id"], task["goal"], task.get("attempts", 0) + 1),
             f"You are the BUILDER for {task['id']}: {task['title']}.", intro, "",
             "Read AGENTS.md first, then the files the contract lists. Contract:", "```json",
             json.dumps(contract, indent=2, ensure_ascii=False), "```"]
    if skills_text:
        parts += ["", skills_text]
    if detail:
        parts += ["", "Output to act on:", "```", detail[-8000:], "```"]
    if kind == "fix_review":
        parts += ["", "To dispute a blocker, write a line DISPUTE <number>: <evidence>, where the evidence is a test,",
                  "a reproducible behaviour or a requirement. Opinion is not evidence."]
    parts += ["", RULES, "", "Finish with a short summary of what you changed."]
    return "\n".join(parts)


def tests(task: dict, contract: dict) -> str:
    return "\n".join([
        header("test", task["id"], task["goal"], task.get("attempts", 0)),
        f"You are the INDEPENDENT TESTER for {task['id']}. Another model implemented it.",
        "Write tests that check the contract's acceptance criteria and the product requirements in",
        ".ai/requirements/. Put them under tests/ (never tests/golden/). Do not change implementation files.",
        "Test behaviour through public interfaces. Cover edge cases the criteria imply.", "", "Contract:", "```json",
        json.dumps(contract, indent=2, ensure_ascii=False), "```", "", RULES])


REVIEW_SCHEMA = {
    "type": "object", "additionalProperties": False, "required": ["verdict", "blockers"],
    "properties": {
        "verdict": {"type": "string", "enum": ["APPROVE", "CHANGES"]},
        "blockers": {"type": "array", "items": {"type": "object", "additionalProperties": False,
                                                "required": ["problem"], "properties": {
            "file": {"type": "string"}, "line": {"type": "integer"}, "problem": {"type": "string"},
            "fix": {"type": "string"}, "evidence": {"type": "string"}}}},
        "should": {"type": "array", "items": {"type": "string"}},
        "nits": {"type": "array", "items": {"type": "string"}},
    },
}


def review(task: dict, contract: dict, diff_text: str, stat: str, skills_text: str = "") -> str:
    parts = [
        header("review", task["id"], task["goal"], task.get("rounds", 0) + 1),
        f"You are the REVIEWER for {task['id']}: {task['title']}. Another model wrote the change.",
        "Judge the diff against the contract, the product requirements in .ai/requirements/ and AGENTS.md.",
        "Read surrounding code when the diff alone is not enough. A blocker must carry evidence: the failing input,",
        "the violated requirement or the broken behaviour. Style preferences are nits, never blockers.",
        "Remember: builders have no shell, Docker, browser, or network access. Never demand that a builder run commands",
        "and commit runtime-generated screenshots, logs, or evidence artifacts into git; judge the code and automated tests.",
        "", "Contract:", "```json", json.dumps(contract, indent=2, ensure_ascii=False), "```",
    ]
    if skills_text:
        parts += ["", skills_text]
    parts += [
        "", "Changed files:", "```", stat, "```", "", "Diff:", "```diff", diff_text, "```", "",
        "Answer with JSON only, matching this schema:", json.dumps(REVIEW_SCHEMA), "", RULES,
    ]
    return "\n".join(parts)


PLAN_SCHEMA = {
    "type": "object", "additionalProperties": False, "required": ["criteria", "tasks"],
    "properties": {
        "criteria": {"type": "array", "minItems": 1, "items": {"type": "object", "additionalProperties": False,
                     "required": ["id", "text", "test"],
                     "properties": {"id": {"type": "string"}, "text": {"type": "string", "minLength": 3},
                                    "test": {"type": "string"}}}},
        "tasks": {"type": "array", "minItems": 1, "items": {"type": "object", "additionalProperties": False,
                  "required": ["title", "objective", "tier", "criteria", "acceptance"],
                  "properties": {
                      "title": {"type": "string", "minLength": 3}, "objective": {"type": "string"},
                      "tier": {"type": "string", "enum": ["economy", "professional", "critical"]},
                      "criteria": {"type": "array", "items": {"type": "string"}},
                      "files": {"type": "array", "items": {"type": "string"}},
                      "depends": {"type": "array", "items": {"type": "integer"}},
                      "acceptance": {"type": "array", "minItems": 1, "items": {"type": "string"}},
                      "skills": {"type": "array", "maxItems": 3, "items": {"type": "string"}},
                      "allow_protected": {"type": "array", "items": {"type": "string"}}}}},
        "questions": {"type": "array", "items": {"type": "string"}},
    },
}


def plan(goal: dict, vision: str, requirements: str, existing: str, max_tasks: int, issues: str = "",
         skill_catalog: str = "", skills_text: str = "", answers: str = "") -> str:
    parts = [header("plan", "", goal["id"]),
             f"You are the PRODUCT LEAD for goal {goal['id']}. Turn the order below into verifiable criteria and",
             f"at most {max_tasks} small tasks. Keep each task focused so its diff stays well under 800 lines "
             "(split large UI/API work into smaller tasks rather than one huge file). Each criterion must describe a user-visible result and how a test",
             "proves it. Each task must serve at least one criterion and produce concrete code/test file changes",
             "(never create a verification-only 'run tests' task — AI Studio runs verification automatically).",
             "Every task's acceptance criteria MUST be achievable purely by editing code/test files and verifiable by AI Studio's offline sandbox (`verify` and optional `product_check.ui`).",
             "NEVER create a task that requires an agent to run Docker Compose, start external services, or commit runtime-generated screenshots/evidence reports into git.",
             "If the product owner's order explicitly demands Docker-in-Docker, live external APIs, or hand-committed runtime evidence artifacts that cannot be satisfied by code + sandbox tests, list that specific blocker in `questions` instead of planning an impossible task.",
             "Never drop or weaken a requirement.",
             "Mark a task critical when it touches money, VAT, bookkeeping, security, data migrations or",
             "integrations. depends lists indexes of earlier tasks. Leave allow_protected empty: agents may never",
             "modify .ai/, tests/golden/, AGENTS.md, CLAUDE.md or test configuration. Adding new features does NOT",
             "require editing .ai/requirements/; only ask in questions if the order directly contradicts an existing",
             "protected requirement or golden test, or has an irreversible legal/accounting ambiguity that cannot be",
             "safely decided from existing code and conventions. For reversible formatting, CLI output or edge-case",
             "details, make a sensible, consistent choice in the task objectives and leave questions as [].",
             "", "Order from the product owner:", goal["title"], "", "Vision:", vision or "(none yet)", "",
             "Protected product requirements:", requirements or "(none yet)", "",
             "Tasks already locked in earlier goals:", existing or "(none)"]
    if answers:
        parts += ["", "Product owner's answers to earlier planning questions (authoritative — apply them and do NOT re-ask):",
                  answers]
    if skill_catalog:
        parts += ["", "Available trusted skills (optional: put at most 3 matching skill IDs in each task's skills array):",
                  skill_catalog]
    if skills_text:
        parts += ["", skills_text]
    if issues:
        parts += ["", "A reviewer found these problems in your previous plan. Fix them:", issues]
    parts += ["", "Read AGENTS.md and the code you need. Answer with JSON only, matching this schema:",
              json.dumps(PLAN_SCHEMA), "", RULES]
    return "\n".join(parts)


PLAN_REVIEW_SCHEMA = {"type": "object", "additionalProperties": False, "required": ["verdict", "issues"], "properties": {
    "verdict": {"type": "string", "enum": ["APPROVE", "CHANGES"]},
    "issues": {"type": "array", "items": {"type": "string"}}}}


def plan_review(goal: dict, plan_json: dict, requirements: str) -> str:
    return "\n".join([
        header("plan_review", "", goal["id"]),
        f"You are the PLAN REVIEWER for goal {goal['id']}. Another model wrote the plan.",
        "Check that the criteria cover the whole order and the requirements, that each criterion is testable,",
        "that no requirement is weakened, and that the tasks are small, ordered and sufficient.",
        "Also reject any task that requires a shell-less agent to execute Docker/commands or commit runtime-generated screenshots or evidence files into git.",
        "", "Order:", goal["title"], "", "Requirements:", requirements or "(none)", "", "Plan:", "```json",
        json.dumps(plan_json, indent=2, ensure_ascii=False), "```", "",
        "Answer with JSON only, matching this schema:", json.dumps(PLAN_REVIEW_SCHEMA), "", RULES])


PRODUCT_SCHEMA = {"type": "object", "additionalProperties": False, "required": ["verdict", "findings"], "properties": {
    "verdict": {"type": "string", "enum": ["PASS", "FAIL"]},
    "findings": {"type": "array", "items": {"type": "object", "additionalProperties": False,
                                            "required": ["problem", "evidence"], "properties": {
        "requirement": {"type": "string"}, "problem": {"type": "string"}, "evidence": {"type": "string"}}}}}}


def product(goal: dict, vision: str, requirements: str, flows: list, skills_text: str = "",
            ui_report: dict | None = None, ui_dir_rel: str = "") -> str:
    shown = "\n\n".join(f"$ {f['command']}\n(exit {f['code']})\n{f['output']}" for f in flows) or "(no flows ran)"
    parts = [
        header("product", "", goal["id"]),
        "You are the INDEPENDENT PRODUCT VERIFIER. You did not plan or build this work.",
        "Judge the delivered product against the original order of this goal, the vision and the protected",
        "requirements the order touches. Requirements the order does not touch must not regress.",
        "Do not report pre-existing unimplemented requirements that are outside this goal's order.",
        "Do not limit yourself to the planner's acceptance criteria. Use the real outputs of the user flows",
        "below, which AI Studio ran in an isolated sandbox, and read the code where needed.",
        "Report FAIL only with evidence: an output that contradicts a requirement touched by this goal,",
        "or a requirement ordered by this goal with no working behaviour behind it.",
        "Remember: builders have no shell, Docker, browser, or network access and AI Studio's sandbox discards temporary run trees.",
        "Never report a finding demanding that a builder agent execute Docker/Playwright and commit runtime logs, screenshots, or evidence files into git — only report real code, automated-test, or observed UI/behaviour defects fixable by editing code.",
        "When verdict is PASS, findings MUST be an empty array [].", "", "Original order:", goal["title"], "",
        "Vision:", vision or "(none)", "", "Requirements:", requirements or "(none)", "", "User flows:", shown,
    ]
    if ui_report is not None:
        parts += [
            "", f"Visual UI inspection report (Playwright, offline sandbox; read-only screenshots in {ui_dir_rel or '.aistudio-ui-review'}/):",
            "Inspect the JSON metrics below (including WCAG AA contrast_violations in light/dark mode and csp_violations) and the saved PNG screenshots in desktop (1440x900) and mobile (390x844).",
            "Treat unreadable low-contrast text (contrast_violations) or runtime CSP violations (csp_violations) as real UI defects when they affect visible user flows.",
            "```json", json.dumps(ui_report, indent=2, ensure_ascii=False)[:14000], "```",
        ]
    if skills_text:
        parts += ["", skills_text]
    parts += ["", "Answer with JSON only, matching this schema:", json.dumps(PRODUCT_SCHEMA), "", RULES]
    return "\n".join(parts)


ARBITRATION_SCHEMA = {"type": "object", "additionalProperties": False, "required": ["decision", "evidence"], "properties": {
    "decision": {"type": "string", "enum": ["UPHOLD", "REJECT"]}, "evidence": {"type": "string"}}}


IDEATION_SCHEMA = {
    "type": "object", "additionalProperties": False, "required": ["ideas"],
    "properties": {
        "ideas": {
            "type": "array", "minItems": 1, "maxItems": 3,
            "items": {
                "type": "object", "additionalProperties": False,
                "required": ["title", "benefit", "description", "scope", "goal_text"],
                "properties": {
                    "title": {"type": "string", "minLength": 3},
                    "benefit": {"type": "string", "minLength": 3},
                    "description": {"type": "string", "minLength": 5},
                    "scope": {"type": "string", "enum": ["small", "medium", "large"]},
                    "goal_text": {"type": "string", "minLength": 5},
                },
            },
        },
    },
}


def ideate(project_name: str, vision: str, requirements: str, tree_summary: str,
           last_review: str, past_ideas: str, existing_goals: str, skills_text: str = "") -> str:
    parts = [
        header("ideate", "", "ideate"),
        f"You are a READ-ONLY PRODUCT STRATEGIST for {project_name}.",
        "Propose 2 to 3 concrete, high-value next features or UX improvements aligned with the vision and requirements.",
        "Do NOT repeat any existing goal or previously proposed idea listed below.",
        "Keep every proposal short, actionable and ready to queue as a goal_text order.",
        "You are strictly read-only: do not edit files.",
        "", "Vision:", vision or "(none yet)",
        "", "Protected requirements:", requirements or "(none yet)",
        "", "Project structure:", tree_summary or "(empty)",
        "", "Latest product verification:", last_review or "(none yet)",
        "", "Existing goals (do not repeat):", existing_goals or "(none)",
        "", "Previous proposals (do not repeat):", past_ideas or "(none)",
    ]
    if skills_text:
        parts += ["", skills_text]
    parts += ["", "Answer with JSON only, matching this schema:", json.dumps(IDEATION_SCHEMA), "", RULES]
    return "\n".join(parts)


AUDIT_SCHEMA = {
    "type": "object", "additionalProperties": False, "required": ["summary", "findings"],
    "properties": {
        "summary": {"type": "string", "minLength": 5},
        "findings": {
            "type": "array", "maxItems": 8,
            "items": {
                "type": "object", "additionalProperties": False,
                "required": ["severity", "category", "title", "problem", "recommendation", "fix_goal"],
                "properties": {
                    "severity": {"type": "string", "enum": ["critical", "high", "medium", "low"]},
                    "category": {"type": "string", "enum": ["security", "bug", "architecture", "ux", "tests"]},
                    "file": {"type": "string"},
                    "title": {"type": "string", "minLength": 3},
                    "problem": {"type": "string", "minLength": 5},
                    "recommendation": {"type": "string", "minLength": 5},
                    "fix_goal": {"type": "string", "minLength": 5},
                },
            },
        },
    },
}


def audit(project_name: str, vision: str, requirements: str, tree_summary: str,
          focus: str = "", skills_text: str = "") -> str:
    parts = [
        header("audit", "", "audit"),
        f"You are a READ-ONLY SENIOR AUDITOR for {project_name}.",
        "Inspect the codebase carefully for concrete security issues, bugs, architectural risks, test gaps and UX flaws.",
        "You are strictly read-only: do not edit files. Back every finding with concrete file paths and behaviour.",
        "Order findings by severity (critical first). Provide a ready-to-queue fix_goal for each finding.",
        "", "Focus area:", focus or "(general audit: security, bugs, architecture, UX, tests)",
        "", "Vision:", vision or "(none yet)",
        "", "Protected requirements:", requirements or "(none yet)",
        "", "Project files:", tree_summary or "(empty)",
    ]
    if skills_text:
        parts += ["", skills_text]
    parts += ["", "Answer with JSON only, matching this schema:", json.dumps(AUDIT_SCHEMA), "", RULES]
    return "\n".join(parts)


CHAT_GOAL_SCHEMA = {
    "type": "object", "additionalProperties": False, "required": ["title", "goal_text", "why"],
    "properties": {
        "title": {"type": "string", "minLength": 3},
        "goal_text": {"type": "string", "minLength": 5},
        "why": {"type": "string", "minLength": 3},
    },
}


def chat(context_text: str, history: list, message: str, goal_mode: bool = False) -> str:
    role = "chat_goal" if goal_mode else "chat"
    parts = [
        header(role, "", "chat"),
        "You are AI Studio's STRICTLY READ-ONLY ADVISOR.",
        "You help the product owner understand their project, review options, brainstorm features, and use AI Studio effectively.",
        "Hard rules:",
        "- Reply in the same language the user writes (Swedish if they write Swedish, English if English).",
        "- You are strictly read-only: NEVER edit files, NEVER claim to have changed files or run commands.",
        "- Ground answers about the project in the context below (including project.json config, goals, blocked tasks, run.log, preview logs and events) and files you read in the workspace.",
        "- Ground answers about AI Studio commands, security, workflows and status in the AI Studio reference below.",
        "- Be pragmatic (80/20): if a user's request or spec grows very large, gently push back and propose a crisp, shippable V1 slice first so they can test real behaviour quickly instead of building huge upfront harnesses.",
        "- Respect AI Studio's sandbox rules in every goal you propose: builders have no shell, Docker, browser, or network access and cannot edit `.ai/` or `.ai/project.json`. NEVER write goal acceptance criteria demanding that an agent modify `.ai/project.json`, run Docker Compose, or commit runtime-generated logs/screenshots/baselines into git. If `.ai/VISION.md`, `.ai/requirements/REQ.md` or `.ai/project.json` needs updating, tell the user they can edit Vision/Requirements directly via the **Projektpärm** button in the web UI.",
        "- Note: adding new features does NOT require manually editing `.ai/requirements/REQ.md`. In the web UI, the user can click 'Formulera mål av samtalet' to turn your advice into a confirmed goal and start the team directly without copying terminal commands.",
        "- Give concise, concrete answers; avoid dumping long bash commands when a short explanation or UI action suffices.",
        "",
        context_text,
    ]
    if history:
        parts += ["", "Recent conversation:"]
        for turn in history[-12:]:
            who = "User" if turn.get("role") == "user" else "Advisor"
            parts.append(f"{who}: {turn.get('text', '')}")
    if goal_mode:
        parts += [
            "",
            "Task: Turn the conversation and the user's note below into ONE crisp, concrete, testable goal order "
            "ready for `aistudio goal` / `aistudio evolve`. Keep it scoped and aligned with the project vision.",
            f"User note: {message or '(turn our discussion above into a ready goal)'}",
            "",
            "Answer with JSON only, matching this schema:",
            json.dumps(CHAT_GOAL_SCHEMA),
        ]
    else:
        parts += ["", f"User message:\n{message}"]
    return "\n".join(parts)


ROLE_PROPOSAL_SCHEMA = {
    "type": "object",
    "additionalProperties": False,
    "required": ["summary", "assignments", "motivations", "agrees_with_others"],
    "properties": {
        "summary": {"type": "string", "minLength": 5},
        "assignments": {
            "type": "object",
            "additionalProperties": False,
            "required": ["plan", "plan_review", "build", "test", "review", "product", "arbitrate"],
            "properties": {
                "plan": {"type": "string", "enum": ["claude", "codex", "gemini"]},
                "plan_review": {"type": "string", "enum": ["claude", "codex", "gemini"]},
                "build": {"type": "string", "enum": ["claude", "codex", "gemini"]},
                "test": {"type": "string", "enum": ["claude", "codex", "gemini"]},
                "review": {"type": "string", "enum": ["claude", "codex", "gemini"]},
                "product": {"type": "string", "enum": ["claude", "codex", "gemini"]},
                "arbitrate": {"type": "string", "enum": ["claude", "codex", "gemini"]},
            },
        },
        "motivations": {
            "type": "object",
            "additionalProperties": False,
            "required": ["plan", "plan_review", "build", "test", "review", "product", "arbitrate"],
            "properties": {
                "plan": {"type": "string", "minLength": 3},
                "plan_review": {"type": "string", "minLength": 3},
                "build": {"type": "string", "minLength": 3},
                "test": {"type": "string", "minLength": 3},
                "review": {"type": "string", "minLength": 3},
                "product": {"type": "string", "minLength": 3},
                "arbitrate": {"type": "string", "minLength": 3},
            },
        },
        "agrees_with_others": {"type": "boolean"},
    },
}


def role_negotiate(self_agent: str, participants: list, project_name: str, goal_title: str,
                   vision: str, tree_summary: str, pinned: dict, round_num: int,
                   round1_pitches: dict | None = None, disagreements: list | None = None) -> str:
    parts = [
        header("negotiate", f"r{round_num}", "roles"),
        f"You are {self_agent}, participating in a strictly READ-ONLY AI Studio team kickoff huddle (Round {round_num} of 2).",
        f"Active cleared teammates in this session: {', '.join(participants)}.",
        "Your job is to propose the strongest role assignment across the team for the goal below and briefly motivate",
        "WHY each agent is the best fit for each role (consider planning/architecture, fast accurate implementation,",
        "independent testing, strict code review, visual/UX product verification, and neutral arbitration).",
        "Match the language of the goal order (Swedish if Swedish, English if English).",
        "",
        "Mandatory separation-of-duties rules (must be respected):",
        f"- ONLY assign agents from this active list: {', '.join(participants)}.",
        "- `plan_review` MUST be a different agent from `plan`.",
        "- `review`, `test`, and `product` MUST each be a different agent from `build`.",
        "- If 3 agents are active, `arbitrate` MUST differ from both `build` and `review`.",
    ]
    if pinned:
        parts += ["", "Roles manually pinned by the product owner (keep these exact primary agents):"]
        for r, a in sorted(pinned.items()):
            parts.append(f"- {r}: {a}")
    parts += [
        "",
        f"Project: {project_name}",
        f"Goal: {goal_title or '(general project work)'}",
        "",
        "Vision:",
        (vision or "(none yet)")[:2000],
        "",
        "Project files:",
        tree_summary or "(empty)",
    ]
    if round_num == 2 and round1_pitches:
        parts += [
            "",
            "Round 1 proposals from every teammate (review their motivations honestly and converge on ONE shared roster):",
            "```json",
            json.dumps(round1_pitches, indent=2, ensure_ascii=False)[:14000],
            "```",
        ]
        if disagreements:
            parts += ["", "Roles that still differed in Round 1: " + ", ".join(disagreements)]
        parts += [
            "",
            "Compromise where a teammate made a stronger argument so the team reaches genuine consensus.",
            "Set agrees_with_others=true if you endorse this shared compromise roster.",
        ]
    else:
        parts += [
            "",
            "Give your honest recommendation in Round 1. Set agrees_with_others=true (initial proposal).",
        ]
    parts += [
        "",
        "You are strictly read-only: do not edit files or run commands.",
        "Answer with JSON only, matching this schema:",
        json.dumps(ROLE_PROPOSAL_SCHEMA),
    ]
    return "\n".join(parts)


def arbitrate(task: dict, blocker: dict, dispute: str, diff_text: str) -> str:
    return "\n".join([
        header("arbitrate", task["id"], task["goal"]),
        "You are the ARBITER. A reviewer and a builder disagree about one blocker. You are a third model.",
        "Decide on evidence only. UPHOLD the blocker if it is backed by a failing input, a violated requirement",
        "or broken behaviour you can point to. REJECT it if the builder's evidence refutes it. Agreement between",
        "models is not evidence.", "", "Blocker:", json.dumps(blocker, ensure_ascii=False), "",
        "Builder's dispute:", dispute, "", "Diff:", "```diff", diff_text[-20000:], "```", "",
        "Answer with JSON only, matching this schema:", json.dumps(ARBITRATION_SCHEMA), "", RULES])
