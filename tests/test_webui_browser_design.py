"""Browser checks for chat, creation forms and the responsive dashboard."""

import unittest
from contextlib import closing
from pathlib import Path
from tempfile import mkdtemp
from types import SimpleNamespace
from unittest.mock import Mock, patch

# Import the module so unittest only discovers this file's test case here.
# The fixture module also supplies the Playwright import/skip rule.
import test_webui_browser as browser_fixture
from aistudio import adapters, advisor, project
from aistudio.common import write_json
from aistudio.conductor import open_store

expect = browser_fixture.expect
ADVISOR_REGION = "Skrivskyddad rådgivare"


class WebUIBrowserDesignTests(unittest.TestCase):
    setUpClass = classmethod(browser_fixture.WebUIBrowserTests.setUpClass.__func__)
    setUp = browser_fixture.WebUIBrowserTests.setUp
    seed = staticmethod(browser_fixture.WebUIBrowserTests.seed)
    guide = browser_fixture.WebUIBrowserTests.guide
    preview = staticmethod(browser_fixture.WebUIBrowserTests.preview)
    negotiate_stub = browser_fixture.WebUIBrowserTests.negotiate_stub
    record_request = browser_fixture.WebUIBrowserTests.record_request
    record_console = browser_fixture.WebUIBrowserTests.record_console
    assert_network_and_console = browser_fixture.WebUIBrowserTests.assert_network_and_console
    assert_posts = browser_fixture.WebUIBrowserTests.assert_posts
    open_page = browser_fixture.WebUIBrowserTests.open_page

    def show(self, nav_name, region_name=None):
        nav = self.page.get_by_role("navigation", name="Vyer")
        nav.get_by_role("button", name=nav_name, exact=True).click()
        return self.page.get_by_role("region", name=region_name or nav_name, exact=True)

    def goal_titles(self):
        with closing(open_store(self.a_id)) as store:
            return {goal["id"]: goal["title"] for goal in store.goals()}

    def test_chat_proposes_a_goal_for_each_agent_and_waits_for_confirmation(self):
        agents = ("claude", "codex", "gemini")
        write_json(self.a.parent / "home" / "config.json", {
            "mandate": dict.fromkeys(agents, True),
            "security_exceptions": dict.fromkeys(agents, "Syntetiskt testgodkännande"),
        })
        adapter = Mock()
        adapter.installed.return_value = True
        self.open_page()
        chat = self.show("Rådgivare", ADVISOR_REGION)
        agent_picker = chat.get_by_test_id("chat-agent")
        self.assertEqual(agent_picker.locator("option").evaluate_all(
            "(options) => options.map(option => option.value)"
        ), ["auto", *agents])
        goal_mode = chat.get_by_test_id("chat-goal-mode")
        goal_mode.check()
        proposal = chat.get_by_test_id("proposal")
        history = []
        with (
            patch.object(adapters, "make", return_value=adapter),
            patch.object(advisor, "chat_turn", wraps=advisor.chat_turn) as turn,
        ):
            for option in ("auto", *agents):
                with self.subTest(agent=option):
                    agent = None if option == "auto" else option
                    message = f"Föreslå ett mål för {option}."
                    title = f"Dokumentation med {option}"
                    goal_text = f"Beskriv demoprojektet för {option}."
                    reply = "Här är ett förslag."
                    adapter.invoke.return_value = adapters.AgentResult(
                        agent or "claude", "chat_goal", True, text=reply,
                        structured={"title": title, "goal_text": goal_text, "why": "Hjälp läsaren."},
                    )
                    before = self.goal_titles()
                    turn.reset_mock()
                    agent_picker.select_option(option)
                    chat.get_by_role("textbox", name="Meddelande").fill(message)
                    chat.get_by_role("button", name="Skicka", exact=True).click()
                    expect(proposal.get_by_role("heading", name=title, exact=True)).to_be_visible()
                    expect(proposal.get_by_text(goal_text, exact=True)).to_be_visible()
                    turn.assert_called_once_with(message, self.a, history, agent, True, read_only=True)
                    self.assertEqual(self.goal_titles(), before)

                    proposal.get_by_role("button", name="Bekräfta", exact=True).click()
                    expect(proposal).to_be_hidden()
                    overview = self.show("Översikt")
                    expect(overview.get_by_test_id("goal-row").get_by_text(
                        goal_text, exact=True
                    )).to_be_visible()
                    after = self.goal_titles()
                    self.assertEqual({key: after[key] for key in before}, before)
                    self.assertEqual([after[key] for key in after.keys() - before.keys()], [goal_text])
                    self.show("Rådgivare", ADVISOR_REGION)
                    history.extend([{"role": "user", "text": message}, {"role": "assistant", "text": reply}])
        self.assert_posts(*(["/api/chat", "/api/goal"] * 4))

    def test_new_goal_and_web_project_forms(self):
        self.open_page()
        new = self.show("Nytt")
        new.get_by_role("tab", name="Nytt mål", exact=True).click()
        goal_text = "Beskriv hur demoprojektet används."
        goal_form = new.get_by_test_id("goal-form")
        goal_form.get_by_role("textbox", name="Vad ska projektet uppnå?").fill(goal_text)
        goal_form.get_by_role("button", name="Lägg till mål", exact=True).click()
        expect(goal_form.get_by_role("status")).to_have_text("Målet har lagts till.")
        overview = self.show("Översikt")
        expect(overview.get_by_test_id("goal-row").get_by_text(goal_text, exact=True)).to_be_visible()

        self.show("Nytt").get_by_role("tab", name="Nytt projekt", exact=True).click()
        form = new.get_by_test_id("spark-form")
        name = "Syntetiskt webbprojekt"
        root = self.a.parent / "Webb"
        form.get_by_label("Projektnamn").fill(name)
        form.get_by_label("Projektmapp (fullständig sökväg)").fill(str(root))
        form.get_by_role("checkbox", name="Webbprojekt").check()
        run = project.run
        which = project.shutil.which
        builder = Mock(side_effect=AssertionError("The UI must not build the check image"))

        def guarded_run(argv, *args, **kwargs):
            if tuple(argv[:2]) in (("podman", "build"), ("docker", "build")):
                return builder(argv, *args, **kwargs)
            if argv == ["podman", "info"]:
                return SimpleNamespace(code=0)
            if argv[:3] == ["podman", "image", "inspect"]:
                return SimpleNamespace(code=1)
            return run(argv, *args, **kwargs)

        def fake_which(executable):
            return "/synthetic/bin/podman" if executable == "podman" else which(executable)

        with (
            patch.object(project, "_ui_image_ready", wraps=project._ui_image_ready) as ready,
            patch.object(project.shutil, "which", side_effect=fake_which),
            patch.object(project, "run", side_effect=guarded_run),
        ):
            form.get_by_role("button", name="Skapa projekt", exact=True).click()
            expect(form.get_by_role("status")).to_have_text("Projektet har skapats och valts.")
            ready.assert_called_once_with(build_if_missing=False)
            builder.assert_not_called()
        expect(self.picker.locator("option:checked")).to_have_text(name)
        self.assert_posts("/api/goal", "/api/spark")

    def test_view_design_at_desktop_and_mobile_sizes(self):
        artifacts = Path(mkdtemp(prefix="aistudio-browser-design-")).resolve()
        views = (
            ("Översikt", "Översikt", "overview", None, "Uppdatera status"),
            ("Inkorg", "Inkorg", "inbox", None, None),
            ("Team", "Team", "team", None, "Förhandla"),
            ("Rådgivare", ADVISOR_REGION, "advisor", None, "Skicka"),
            ("Nytt", "Nytt", "new-goal", "Nytt mål", "Lägg till mål"),
            ("Nytt", "Nytt", "new-project", "Nytt projekt", "Skapa projekt"),
        )
        for width, height in ((1440, 900), (390, 844)):
            self.page.set_viewport_size({"width": width, "height": height})
            self.open_page()
            expect(self.page.get_by_test_id("goal-row").get_by_text("Mål Alfa", exact=True)).to_be_visible()
            nav = self.page.get_by_role("navigation", name="Vyer")
            expect(nav.get_by_role("button")).to_have_text(list(dict.fromkeys(view[0] for view in views)))
            for name, region_name, slug, tab, action in views:
                with self.subTest(view=slug, viewport=f"{width}x{height}"):
                    view = self.show(name, region_name)
                    expect(view).to_be_visible()
                    if name == "Inkorg":
                        expect(view.get_by_role("heading", name="Förslag Alfa", exact=True)).to_be_visible()
                    if tab:
                        view.get_by_role("tab", name=tab, exact=True).click()
                    if action:
                        expect(view.get_by_role("button", name=action, exact=True)).to_be_enabled()
                    path = artifacts / f"{slug}-{width}x{height}.png"
                    self.page.screenshot(path=str(path), full_page=True)
                    print(path, flush=True)
                    self.assert_view_design(view, action, numeric=name == "Översikt")

    def assert_view_design(self, view, action, *, numeric):
        expect(self.page.locator("html")).to_have_attribute("lang", "sv")
        expect(self.page.locator("button").filter(has_text="Godkänn första")).to_have_count(0)
        expect(self.page.get_by_role("button", name="Godkänn första", exact=True)).to_have_count(0)
        primaries = self.page.locator(".primary:visible")
        expect(primaries).to_have_count(1 if action else 0)
        if action:
            expect(view.get_by_role("button", name=action, exact=True).and_(primaries)).to_be_visible()
        metrics = view.evaluate(r"""view => {
            const root = document.documentElement;
            const style = element => getComputedStyle(element);
            const visible = element => element.getClientRects().length > 0 &&
                element.checkVisibility({visibilityProperty: true, opacityProperty: true});
            const identify = element => element.id || element.dataset.testid || element.tagName;
            const overflow = [...document.body.querySelectorAll("*")].filter(element => {
                if (!visible(element) || style(element).clipPath !== "none") return false;
                const {left, right} = element.getBoundingClientRect();
                return left + window.scrollX < 0 || right + window.scrollX > root.clientWidth;
            }).map(identify);

            const probe = document.createElement("span");
            probe.style.backgroundColor = "var(--accent)";
            document.body.append(probe);
            const accent = style(probe).backgroundColor;
            probe.remove();
            const wrongButtonColors = [...document.querySelectorAll("button")].filter(button =>
                visible(button) && (style(button).backgroundColor === accent) !==
                    button.classList.contains("primary")
            ).map(button => button.textContent.trim());

            // Composite the computed backgrounds and body text into opaque RGB samples.
            const canvas = document.createElement("canvas");
            canvas.width = canvas.height = 1;
            const paint = canvas.getContext("2d", {willReadFrequently: true});
            const fill = color => {
                paint.fillStyle = color;
                paint.fillRect(0, 0, 1, 1);
            };
            const luminance = () => {
                const channels = [...paint.getImageData(0, 0, 1, 1).data].slice(0, 3).map(byte => {
                    const srgb = byte / 255;
                    return srgb <= 0.04045 ? srgb / 12.92 : ((srgb + 0.055) / 1.055) ** 2.4;
                });
                return channels[0] * 0.2126 + channels[1] * 0.7152 + channels[2] * 0.0722;
            };
            fill("white");
            fill(style(root).backgroundColor);
            fill(style(document.body).backgroundColor);
            const background = luminance();
            fill(style(document.body).color);
            const foreground = luminance();

            // Measure the reading column in each element's own font, including on mobile.
            const wideReadingBlocks = [...view.querySelectorAll("p, li, fieldset")]
                .filter(element => visible(element) && (element.textContent.trim() || element.matches("fieldset")))
                .filter(element => {
                    const computed = style(element);
                    probe.style.cssText = "position:absolute; width:75ch; padding:0; border:0;";
                    probe.style.font = computed.font;
                    document.body.append(probe);
                    const limit = probe.getBoundingClientRect().width;
                    probe.remove();
                    return !computed.maxWidth.endsWith("px") || parseFloat(computed.maxWidth) > limit;
                }).map(identify);
            const numericCells = [...view.querySelectorAll("dd, td")].filter(element =>
                visible(element) && /^-?\d[\d\s.,%–-]*(?:kr)?$/u.test(element.textContent.trim())
            );
            return {
                scrollWidth: root.scrollWidth,
                clientWidth: root.clientWidth,
                overflow,
                wrongButtonColors,
                contrast: (Math.max(background, foreground) + 0.05) /
                          (Math.min(background, foreground) + 0.05),
                bodySize: parseFloat(style(document.body).fontSize),
                headingSizes: [...document.querySelectorAll("h1, h2")].filter(visible)
                    .map(element => parseFloat(style(element).fontSize)),
                wideReadingBlocks,
                numericCount: numericCells.length,
                nonTabular: numericCells.filter(element =>
                    !style(element).fontVariantNumeric.split(" ").includes("tabular-nums")
                ).map(identify),
            };
        }""")
        self.assertEqual(self.errors, [])
        self.assertLessEqual(metrics["scrollWidth"], metrics["clientWidth"])
        self.assertEqual(metrics["overflow"], [])
        self.assertEqual(metrics["wrongButtonColors"], [])
        self.assertGreaterEqual(metrics["contrast"], 4.5)
        self.assertEqual(len(metrics["headingSizes"]), 2)
        for size in metrics["headingSizes"]:
            self.assertGreater(size, metrics["bodySize"])
        self.assertEqual(metrics["wideReadingBlocks"], [])
        if numeric:
            self.assertGreater(metrics["numericCount"], 0)
        self.assertEqual(metrics["nonTabular"], [])
