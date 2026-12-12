"""Browser coverage for the loopback UI, backed by synthetic project databases."""

import re
import threading
import time
import unittest
from collections import Counter
from contextlib import ExitStack, closing
from pathlib import Path
from tempfile import TemporaryDirectory
from types import SimpleNamespace
from unittest.mock import Mock, call, patch, sentinel
from urllib.parse import parse_qs, urlsplit

from aistudio import adapters, advisor, gitx, project, roles, webui
from aistudio.common import write_json
from aistudio.conductor import open_store

try:
    from playwright.sync_api import expect, sync_playwright
except ImportError as error:
    raise unittest.SkipTest(f"Playwright Python sync_api could not be imported: {error}") from error


class WebUIBrowserTests(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        stack = ExitStack()
        cls.addClassCleanup(stack.close)
        playwright = stack.enter_context(sync_playwright())
        cls.browser = playwright.chromium.launch()
        stack.callback(cls.browser.close)

    def setUp(self):
        stack = ExitStack()
        self.addCleanup(stack.close)
        folder = Path(stack.enter_context(TemporaryDirectory())).resolve()
        stack.enter_context(patch.dict("os.environ", {"AISTUDIO_HOME": str(folder / "home")}))
        stack.enter_context(patch.object(webui.Path, "cwd", return_value=folder))
        self.a, self.b = folder / "Alfa", folder / "Beta"
        self.a_id, self.a_task, self.a_items = self.seed(self.a, ("Förslag Alfa", "Fynd Alfa"))
        self.b_id, beta_task, _ = self.seed(self.b, ("Förslag Beta",))
        with closing(open_store(self.b_id)) as store:
            store.task_update(beta_task, status="blocked")

        stack.enter_context(patch.object(advisor, "guide_project", side_effect=self.guide))
        stack.enter_context(patch.object(advisor, "preview_hints", side_effect=self.preview))
        stack.enter_context(patch.object(adapters, "make", return_value=sentinel.browser_adapter))
        self.negotiate = stack.enter_context(
            patch.object(roles, "negotiate_roles", side_effect=self.negotiate_stub)
        )
        self.answer = stack.enter_context(patch.object(project, "answer", wraps=project.answer))

        server = stack.enter_context(webui.make_server(project=self.a, port=0))
        server.extra_roots.append(self.b)
        thread = threading.Thread(target=server.serve_forever)
        thread.start()
        stack.callback(thread.join)
        stack.callback(server.shutdown)
        self.url = f"http://127.0.0.1:{server.server_port}/"

        context = self.browser.new_context(viewport={"width": 1440, "height": 900})
        stack.callback(context.close)
        self.page = context.new_page()
        self.picker = self.page.get_by_role("combobox", name="Projekt", exact=True)
        self.posts, self.errors = [], []
        self.token = None
        self.page.on("request", self.record_request)
        self.page.on("console", self.record_console)
        self.page.on("pageerror", lambda error: self.errors.append(str(error)))
        self.addCleanup(self.assert_network_and_console)

    @staticmethod
    def seed(root, titles):
        root.mkdir()
        gitx.git(["init", "-b", "main"], root)
        gitx.git(["commit", "--allow-empty", "-m", "Start synthetic browser fixture"], root)
        project_id = project.init(root, name=f"Projekt {root.name}", verify=[])["id"]
        with closing(open_store(project_id)) as store:
            goal = store.goal_add(f"Mål {root.name}")
            task = store.task_add(goal, f"Uppgift {root.name}", "professional", "", {})
            items = {
                title: store.question_add(
                    kind, {"title": title, "description": f"Beskrivning för {title}"},
                    f"Nytt testmål för {title}", False, True, None, goal=goal,
                )
                for kind, title in zip(("ideation", "audit"), titles)
            }
        return project_id, task, items

    def guide(self, root):
        return {
            "running": root == self.b,
            "items": [{"priority": 1, "label": f"Vägledningsprov {root.name}"}],
            "env": {
                "sandbox_backend": "unshare",
                "sandbox_detail": f"Sandlådeprov {root.name}",
                "cleared_agents": ["codex", "gemini"] if root == self.a else ["claude"],
            },
        }

    @staticmethod
    def preview(root, _cfg):
        return {"command": f"preview-fixture {root.name}"}

    def negotiate_stub(self, root):
        record = {
            "status": "ok",
            "assignments": {"review": ["codex", "claude", "gemini"]},
            "primary": {"review": "codex"},
            "motivations": {"review": "Syntetisk motivering för granskningsrollen"},
        }
        with closing(open_store(self.a_id if root == self.a else self.b_id)) as store:
            roles._meta_set(store, roles.META_NEGOTIATION, record)
        return record

    def record_request(self, request):
        if request.method == "POST":
            self.posts.append(request)

    def record_console(self, message):
        if message.type == "error":
            self.errors.append(message.text)

    def assert_network_and_console(self):
        for request in self.posts:
            path = urlsplit(request.url).path
            self.assertTrue(
                self.token and request.header_value("X-AIStudio-Token") == self.token,
                f"POST {path} did not carry the session token from the page",
            )
        self.assertEqual(self.errors, [])

    def assert_posts(self, *paths):
        self.assertEqual([urlsplit(request.url).path for request in self.posts], list(paths))

    def open_page(self):
        self.page.goto(self.url)
        self.token = self.page.locator('meta[name="aistudio-token"]').get_attribute("content")
        self.assertTrue(self.token)
        expect(self.picker).to_have_value(self.a_id)

    def show(self, name, region_name=None):
        self.page.get_by_role("button", name=name, exact=True).click()
        return self.page.get_by_role("region", name=region_name or name, exact=True)

    def set_alfa_status(self, status):
        with closing(open_store(self.a_id)) as store:
            store.task_update(self.a_task, status=status)

    def task_status(self, title):
        row = self.page.get_by_test_id("task-row").filter(has_text=title)
        return row.get_by_test_id("task-status")

    def inbox_action(self, title, action):
        item_id = self.a_items[title]
        item = self.page.get_by_test_id(f"inbox-item-{item_id}")
        return item.get_by_role("button", name=f"{action} {item_id}: {title}", exact=True)

    def test_picker_and_overview(self):
        self.open_page()
        overview = self.page.get_by_role("region", name="Översikt")
        expect(overview.get_by_text("Mål Alfa", exact=True)).to_be_visible()
        expect(self.task_status("Uppgift Alfa")).to_have_text("todo")
        expect(overview.get_by_text("Projekt Alfa · Ingen körning pågår", exact=True)).to_be_visible()
        expect(overview.get_by_test_id("task-row")).to_have_count(1)

        self.picker.select_option(label="Projekt Beta")
        expect(overview.get_by_text("Projekt Beta · Körning pågår", exact=True)).to_be_visible()
        expect(self.task_status("Uppgift Beta")).to_have_text("blocked")
        expect(overview.get_by_test_id("task-row")).to_have_count(1)
        expect(self.task_status("Uppgift Alfa")).to_have_count(0)
        expect(overview.get_by_text("Mål Beta", exact=True)).to_be_visible()
        expect(overview.get_by_text("Mål Alfa", exact=True)).to_have_count(0)
        expect(overview.get_by_test_id("guidance")).to_have_text("Vägledningsprov Beta")
        expect(overview.get_by_test_id("preview")).to_have_text("preview-fixture Beta")
        env = overview.get_by_test_id("env")
        expect(env.get_by_text("Sandlådan är tillgänglig. Sandlådeprov Beta", exact=True)).to_be_visible()
        expect(env.get_by_text("Godkända agenter · claude", exact=True)).to_be_visible()

    def test_live_status_updates_without_navigation(self):
        self.open_page()
        status = self.task_status("Uppgift Alfa")
        expect(status).to_have_text("todo")
        self.page.evaluate("window.browserTestMarker = 'live-status'")
        self.set_alfa_status("doing")
        expect(status).to_have_text("doing", timeout=10_000)
        self.assertEqual(self.page.evaluate("window.browserTestMarker"), "live-status")

    def test_switch_race_keeps_latest_project_and_resolved_inbox(self):
        overview, inbox = "/api/overview", "/api/inbox"
        counts = Counter()
        delayed = {}
        return_to_alfa = False

        def intercept(route):
            url = urlsplit(route.request.url)
            project_id = parse_qs(url.query)["project"][0]
            counts[project_id, url.path] += 1
            if project_id == self.a_id and not return_to_alfa and url.path not in delayed:
                # Read real A responses now so their snapshots predate the switch and answer.
                delayed[url.path] = (route, route.fetch(), time.monotonic() + 2)
            else:
                route.continue_()

        self.page.route("**/api/overview?*", intercept)
        self.page.route("**/api/inbox?*", intercept)
        self.open_page()
        deadline = time.monotonic() + 5
        while len(delayed) < 2 and time.monotonic() < deadline:
            self.page.wait_for_timeout(20)
        alfa_pair = Counter({(self.a_id, overview): 1, (self.a_id, inbox): 1})
        beta_pair = Counter({(self.b_id, overview): 1, (self.b_id, inbox): 1})
        self.assertEqual(counts, alfa_pair)
        self.assertEqual(set(delayed), {overview, inbox})
        self.assertEqual(delayed[overview][1].json()["tasks"][0]["status"], "todo")
        title = "Förslag Alfa"
        item_id = self.a_items[title]
        self.assertIn(item_id, [item["id"] for item in delayed[inbox][1].json()["items"]])

        self.picker.select_option(label="Projekt Beta")
        expect(self.task_status("Uppgift Beta")).to_have_text("blocked")
        inbox_view = self.show("Inkorg")
        expect(inbox_view.get_by_role("heading", name="Förslag Beta", exact=True)).to_be_visible()
        self.assertEqual(counts, alfa_pair + beta_pair)

        self.set_alfa_status("doing")
        return_to_alfa = True
        self.picker.select_option(label="Projekt Alfa")
        approve = self.inbox_action(title, "Godkänn")
        expect(approve).to_be_visible()
        expect(self.task_status("Uppgift Alfa")).to_have_text("doing")
        expect(inbox_view.get_by_role("heading", name="Förslag Beta", exact=True)).to_have_count(0)
        self.assertEqual(counts, alfa_pair + beta_pair + alfa_pair)
        approve.click()
        item = self.page.get_by_test_id(f"inbox-item-{item_id}")
        expect(item).to_have_count(0)
        self.answer.assert_called_once_with(self.a, item_id, None, accept=True, apply_release=True)

        # Watch added nodes as well as current DOM state to catch transient reappearance.
        self.page.evaluate(
            """testId => {
                const selector = '[data-testid="' + testId + '"]';
                window.staleRenderings = [];
                const observer = new MutationObserver(records => {
                    for (const record of records) {
                        for (const node of record.addedNodes) {
                            if (node.nodeType !== Node.ELEMENT_NODE) continue;
                            if (record.target.id === 'inbox-items' &&
                                (node.matches(selector) || node.textContent.includes('Förslag Beta'))) {
                                window.staleRenderings.push(node.textContent);
                            }
                            if (record.target.id === 'tasks' &&
                                (node.cells[0].textContent !== 'Uppgift Alfa' ||
                                 node.cells[1].textContent !== 'doing')) {
                                window.staleRenderings.push(node.textContent);
                            }
                        }
                    }
                });
                observer.observe(document.querySelector('#inbox-items'), {childList: true});
                observer.observe(document.querySelector('#tasks'), {childList: true});
            }""",
            f"inbox-item-{item_id}",
        )
        for route, response, ready_at in delayed.values():
            remaining_ms = (ready_at - time.monotonic()) * 1000
            if remaining_ms > 0:
                self.page.wait_for_timeout(remaining_ms)
            route.fulfill(response=response)
        counts_at_release = counts.copy()
        self.page.wait_for_timeout(5_000)
        self.assertGreater(counts[self.a_id, overview], counts_at_release[self.a_id, overview])
        self.assertGreater(counts[self.a_id, inbox], counts_at_release[self.a_id, inbox])
        self.assertEqual(self.page.evaluate("window.staleRenderings"), [])
        expect(item).to_have_count(0)
        expect(inbox_view.get_by_role("heading", name="Fynd Alfa", exact=True)).to_be_visible()
        expect(inbox_view.get_by_role("heading", name="Förslag Beta", exact=True)).to_have_count(0)
        self.show("Översikt")
        expect(self.picker).to_have_value(self.a_id)
        expect(self.task_status("Uppgift Alfa")).to_have_text("doing")
        expect(self.page.get_by_text("Uppgift Beta", exact=True)).to_have_count(0)
        self.assert_posts("/api/answer")

    def test_inbox_approves_and_dismisses_named_items(self):
        self.open_page()
        self.show("Inkorg")
        actions = (("Förslag Alfa", "Godkänn", True), ("Fynd Alfa", "Avfärda", False))
        expected = []
        for title, action, accept in actions:
            item_id = self.a_items[title]
            button = self.inbox_action(title, action)
            expect(button).to_have_accessible_name(f"{action} {item_id}: {title}")
            button.click()
            expect(self.page.get_by_test_id(f"inbox-item-{item_id}")).to_have_count(0)
            expected.append(call(self.a, item_id, None, accept=accept, apply_release=accept))
        expect(self.page.get_by_text("Det finns inga öppna frågor.", exact=False)).to_be_visible()
        self.assertEqual(self.answer.call_args_list, expected)
        self.assert_posts("/api/answer", "/api/answer")

    def test_role_mode_manual_assignment_and_negotiation(self):
        self.open_page()
        team = self.show("Team")
        mode = team.get_by_label("Rolläge")
        expect(mode).to_have_value("static")
        mode.select_option("negotiate")
        expect(team.get_by_role("status")).to_have_text("Rolläget har sparats.")
        expect(mode).to_have_value("negotiate")

        build = team.get_by_role("combobox", name="Förstahandsval för Bygg")
        original = build.input_value()
        chosen = "gemini" if original != "gemini" else "claude"
        build.select_option(chosen)
        team.get_by_role("button", name="Spara roller").click()
        expect(team.get_by_role("status")).to_have_text("Rollerna har sparats.")
        expect(build).to_have_value(chosen)
        build_row = team.get_by_role("row").filter(has=self.page.get_by_role("cell", name="Bygg", exact=True))
        expect(build_row.get_by_text("Manuell", exact=True)).to_be_visible()

        team.get_by_role("button", name="Förhandla", exact=True).click()
        expect(team.get_by_role("status")).to_have_text("Rollförhandlingen är klar.")
        review = team.get_by_role("combobox", name="Förstahandsval för Granskning")
        expect(review).to_have_value("codex")
        review_row = team.get_by_role("row").filter(
            has=self.page.get_by_role("cell", name="Granskning", exact=True)
        )
        expect(review_row.get_by_text("codex, claude, gemini", exact=True)).to_be_visible()
        expect(review_row.get_by_text("Förhandlad", exact=True)).to_be_visible()
        expect(build).to_have_value(chosen)
        expect(team.get_by_test_id("rationale")).to_contain_text(
            "Syntetisk motivering för granskningsrollen"
        )
        self.negotiate.assert_called_once_with(self.a)
        self.assert_posts("/api/roles/mode", "/api/roles/set", "/api/roles/negotiate")

    def goal_titles(self):
        with closing(open_store(self.a_id)) as store:
            return {goal["id"]: goal["title"] for goal in store.goals()}

    def test_chat_proposal_creates_goal_only_after_confirmation(self):
        write_json(self.a.parent / "home" / "config.json", {
            "mandate": {"claude": True},
            "security_exceptions": {"claude": "Syntetiskt testgodkännande"},
        })
        title = "Dokumentation för Alfa"
        goal_text = "Beskriv hur demoprojektet används."
        adapter = Mock()
        adapter.installed.return_value = True
        adapter.invoke.return_value = adapters.AgentResult(
            "claude", "chat_goal", True, text="Här är ett förslag.",
            structured={"title": title, "goal_text": goal_text, "why": "Hjälp läsaren."},
        )
        before = self.goal_titles()
        self.open_page()
        chat = self.show("Rådgivare", "Skrivskyddad rådgivare")
        chat.get_by_test_id("chat-agent").select_option("claude")
        chat.get_by_role("checkbox", name="Formulera ett målförslag").check()
        message = "Föreslå ett dokumentationsmål."
        chat.get_by_role("textbox", name="Meddelande").fill(message)
        proposal = chat.get_by_test_id("proposal")

        with (
            patch.object(adapters, "make", return_value=adapter),
            patch.object(advisor, "chat_turn", wraps=advisor.chat_turn) as turn,
        ):
            chat.get_by_role("button", name="Skicka", exact=True).click()
            expect(proposal.get_by_role("heading", name=title, exact=True)).to_be_visible()
            expect(proposal.get_by_text(goal_text, exact=True)).to_be_visible()
            adapter.invoke.assert_called_once()
            turn.assert_called_once_with(message, self.a, [], "claude", True, read_only=True)
            self.assertEqual(self.goal_titles(), before)
            self.assert_posts("/api/chat")

            proposal.get_by_role("button", name="Bekräfta", exact=True).click()
            expect(proposal).to_be_hidden()

        overview = self.show("Översikt")
        expect(overview.get_by_test_id("goal-row").get_by_text(goal_text, exact=True)).to_be_visible()
        after = self.goal_titles()
        self.assertEqual({key: after[key] for key in before}, before)
        self.assertEqual([after[key] for key in after.keys() - before.keys()], [goal_text])
        self.assert_posts("/api/chat", "/api/goal")

    def test_new_goal_and_web_project_forms(self):
        self.open_page()
        new = self.show("Nytt")
        new.get_by_role("tab", name="Nytt mål", exact=True).click()
        goal_text = "Beskriv arbetsflödet för demoprojektet."
        goal_form = new.get_by_test_id("goal-form")
        goal_form.get_by_role("textbox", name="Vad ska projektet uppnå?").fill(goal_text)
        goal_form.get_by_role("button", name="Lägg till mål", exact=True).click()
        expect(goal_form.get_by_role("status")).to_have_text("Målet har lagts till.")
        overview = self.show("Översikt")
        expect(overview.get_by_test_id("goal-row").get_by_text(goal_text, exact=True)).to_be_visible()

        self.show("Nytt").get_by_role("tab", name="Nytt projekt", exact=True).click()
        spark_form = new.get_by_test_id("spark-form")
        name, root = "Syntetiskt webbprojekt", self.a.parent / "Webb"
        spark_form.get_by_label("Projektnamn").fill(name)
        spark_form.get_by_label("Projektmapp (fullständig sökväg)").fill(str(root))
        spark_form.get_by_role("checkbox", name="Webbprojekt").check()
        run, which = project.run, project.shutil.which
        build_image = Mock(side_effect=AssertionError("Unexpected container image build"))

        def run_with_missing_image(argv, *args, **kwargs):
            if argv[0] in ("podman", "docker"):
                if argv[1] == "build":
                    return build_image(argv, *args, **kwargs)
                if argv[1:] == ["info"]:
                    return SimpleNamespace(code=0)
                if argv[1:3] == ["image", "inspect"]:
                    return SimpleNamespace(code=1)
            return run(argv, *args, **kwargs)

        def find_runtime(executable):
            return "/synthetic/bin/podman" if executable == "podman" else which(executable)

        with (
            patch.object(project.shutil, "which", side_effect=find_runtime),
            patch.object(project, "run", side_effect=run_with_missing_image),
            patch.object(project, "_ui_image_ready", wraps=project._ui_image_ready) as image_ready,
        ):
            spark_form.get_by_role("button", name="Skapa projekt", exact=True).click()
            expect(spark_form.get_by_role("status")).to_have_text("Projektet har skapats och valts.")
            image_ready.assert_called_once_with(build_if_missing=False)
            build_image.assert_not_called()
        expect(self.picker.locator("option:checked")).to_have_text(name)
        self.assertTrue((root / "index.html").is_file())
        self.assert_posts("/api/goal", "/api/spark")

    def test_dashboard_design_at_desktop_and_mobile_sizes(self):
        views = (
            ("Översikt", None, None),
            ("Inkorg", None, None),
            ("Team", None, None),
            ("Rådgivare", "Skrivskyddad rådgivare", None),
            ("Nytt", None, "Nytt mål"),
            ("Nytt", None, "Nytt projekt"),
        )
        for width, height in ((1440, 900), (390, 844)):
            self.page.set_viewport_size({"width": width, "height": height})
            self.open_page()
            expect(self.page.locator("html")).to_have_attribute("lang", "sv")
            expect(self.task_status("Uppgift Alfa")).to_have_text("todo")
            for name, region_name, tab in views:
                with self.subTest(view=tab or name, viewport=(width, height)):
                    view = self.show(name, region_name)
                    if tab:
                        view.get_by_role("tab", name=tab, exact=True).click()
                    expect(view).to_be_visible()
                    dimensions = self.page.locator("html").evaluate(
                        "root => [root.scrollWidth, root.clientWidth]"
                    )
                    self.assertLessEqual(*dimensions)
                    numeric_cells = view.locator("dd:visible, td:visible").filter(
                        has_text=re.compile(r"^\s*-?\d[\d\s.,%–-]*(?:kr)?$")
                    )
                    if name == "Översikt":
                        self.assertGreater(numeric_cells.count(), 0)
                    for cell in numeric_cells.all():
                        self.assertIn("tabular-nums", cell.evaluate(
                            "cell => getComputedStyle(cell).fontVariantNumeric.split(' ')"
                        ))
                    self.assertEqual(self.errors, [])
                    expect(view.locator(".primary:visible")).to_have_count(1)
