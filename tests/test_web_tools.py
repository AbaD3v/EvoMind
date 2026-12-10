import json
import os
import tempfile
import unittest
from pathlib import Path
from unittest.mock import patch

from jsonschema import Draft202012Validator

from deploy.zerogpu.space_chat import stream_events
from deploy.zerogpu.space_state import SpaceLibrary
from evomind.agent import Library, list_saved_tools
from evomind.card_design import CODE_SCHEMA, design_card
from evomind.protocol import compact
from evomind.tool_chain import plan_schema
from evomind.web_tools import WebTools, public_url


def step(name, **arguments):
    return {"tool_id": name, "version": 1, "arguments": arguments}


def model_for(operation, *plans):
    replies = iter(plans)

    def generate(messages, schema):
        if "operation" in schema.get("anyOf", [schema])[0]["properties"]:
            return compact({"operation": operation})
        return compact(next(replies))

    return generate


class WebToolsTests(unittest.TestCase):
    def setUp(self):
        # Existing search fixtures model a configured provider. The unavailable case clears this key.
        self.enterContext(patch.dict(os.environ, {"TAVILY_API_KEY": "test-only"}))

    def test_portfolio_from_prompt_renders_three_projects_without_network(self):
        question = ("Сделай портфолио в предпросмотре. Меня зовут Абзал Маметжан. "
                    "Мои проекты: EvoMind, CodeProof и Aq-bota. GitHub: https://github.com/AbaD3v")
        data = {"name": "Абзал Маметжан", "description": "Веб-разработка и AI",
                "projects": [{"title": title, "description": description} for title, description in (
                    ("EvoMind", "Инструменты <AI>"), ("CodeProof", "Платформа"), ("Aq-bota", "Сайт"))]}
        with tempfile.TemporaryDirectory() as folder, patch("evomind.web_tools._json_request") as request:
            library = SpaceLibrary(Path(folder) / "tools.sqlite")
            events = list(stream_events(question, model_for("render_portfolio", data), library))
        request.assert_not_called()
        self.assertTrue(events[-1]["ok"], events[-1])
        result = events[-1]["web_result"]
        self.assertEqual(result["url"], "https://github.com/AbaD3v")
        self.assertEqual(result["link_label"], "GitHub")
        self.assertEqual(result["html"].count("<article>"), 3)
        self.assertIn("Инструменты &lt;AI&gt;", result["html"])

    def test_github_profile_works_without_tavily_and_hides_unavailable_search(self):
        plan = {"status": "planned", "steps": [step("github_profile", username="AbaD3v")]}
        model = model_for("web_task", plan)
        available = []

        def generate(messages, schema):
            if "status" in schema["anyOf"][0]["properties"]:
                request = json.loads(messages[-1]["content"])
                available.extend(card["name"] for card in request["tools"])
                self.assertIn("web_search", request["unavailable_tools"])
            return model(messages, schema)

        response = {"login": "AbaD3v", "name": "Абзал", "bio": "EvoMind", "public_repos": 12, "followers": 3}
        with tempfile.TemporaryDirectory() as folder, patch.dict(os.environ, {"TAVILY_API_KEY": ""}), \
                patch("evomind.web_tools._json_request", return_value=response) as request:
            library = SpaceLibrary(Path(folder) / "tools.sqlite")
            events = list(stream_events("Найди мой профиль AbaD3v в GitHub.", generate, library))
        self.assertNotIn("web_search", available)
        self.assertIn("github_profile", available)
        sent, provider = request.call_args.args
        self.assertEqual((sent.full_url, provider), ("https://api.github.com/users/abad3v", "GitHub API"))
        self.assertTrue(events[-1]["ok"], events[-1])
        result = events[-1]["web_result"]
        self.assertEqual(result["url"], "https://github.com/AbaD3v")
        self.assertIn("Публичные репозитории: 12", result["text"])

    def test_invalid_plan_calls_no_tools(self):
        source = step("web_search", query="EvoMind")
        cases = (
            (step("read_page", url={"$result": 2}), "$result=2"),
            (step("read_page", url={"$result": 1, "path": ["results", 0]}), "ожидает string"),
            (step("read_page", url={"$result": 1, "path": ["results", 0, "missing"]}), "нет пути"),
            (step("read_page", url={"$result": 1, "path": ["results", 0, "url"]}, unexpected=True), "unexpected"),
        )
        for final, reason in cases:
            with self.subTest(reason=reason), tempfile.TemporaryDirectory() as folder, \
                    patch("evomind.web_tools._json_request") as request:
                plan = {"status": "planned", "steps": [source, final]}
                library = SpaceLibrary(Path(folder) / "tools.sqlite")
                answer = list(stream_events("Найди страницу и прочитай её.",
                                            model_for("web_task", plan, plan), library))[-1]
                request.assert_not_called()
                self.assertFalse(answer["ok"], answer)
                self.assertIn(reason, answer["text"])

    def test_independent_web_searches_contribute_to_the_same_answer(self):
        queries = ("AI in medicine", "AI in agriculture")
        plan = {"status": "planned", "steps": [step("web_search", query=query) for query in queries]}

        def search(web, query):
            area = query.split()[-1]
            entries = [{"url": "https://example.org/common", "title": "Shared paper", "description": ""}]
            entries.extend({"url": f"https://example.org/{area}/{index}", "title": area, "description": ""}
                           for index in range(5))
            return {"type": "web_search", "query": query, "results": entries}

        with tempfile.TemporaryDirectory() as folder, patch.object(WebTools, "_search", autospec=True,
                                                                    side_effect=search) as fetch:
            library = SpaceLibrary(Path(folder) / "tools.sqlite")
            events = list(stream_events("Найди статьи об ИИ в медицине и сельском хозяйстве.",
                                        model_for("web_task", plan), library))
        self.assertEqual([call.args[1] for call in fetch.call_args_list], list(queries))
        self.assertTrue(events[-1]["ok"], events[-1])
        urls = [item["url"] for item in events[-1]["web_result"]["results"]]
        self.assertEqual(len(urls), 6)
        self.assertEqual(len(set(urls)), len(urls))
        self.assertEqual(urls[1:3], ["https://example.org/medicine/0", "https://example.org/agriculture/0"])

    def test_chain_retry_reuses_successful_prefix(self):
        first = step("web_search", query="EvoMind")
        reference = {"$result": 1, "path": ["results", 0, "url"]}
        plan = {"status": "planned", "steps": [first, step("read_page", url=reference)]}
        url = "https://example.org/"
        search = {"type": "web_search", "query": "EvoMind",
                  "results": [{"url": url, "title": "EvoMind", "description": ""}]}
        page = {"type": "web_page", "url": url, "title": "EvoMind", "description": "", "text": "Projects"}
        requests = []
        model = model_for("web_task", plan, {"status": "resume", "steps": [step("read_page", url=reference)]})

        def generate(messages, schema):
            if "status" in schema["anyOf"][0]["properties"]:
                requests.append((json.loads(messages[-1]["content"]), schema))
            return model(messages, schema)

        with tempfile.TemporaryDirectory() as folder, patch.object(
                WebTools, "run", side_effect=[search, ValueError("Тайм-аут"), page]) as run:
            library = SpaceLibrary(Path(folder) / "tools.sqlite")
            events = list(stream_events("Найди страницу и прочитай её.", generate, library))
        self.assertTrue(events[-1]["ok"], events[-1])
        self.assertTrue(any(event.get("title") == "Исправляю шаг 2" for event in events))
        retry, schema = requests[1]
        self.assertEqual(retry["failed_step"], 2)
        self.assertEqual(retry["resume_after"], 1)
        self.assertEqual(retry["completed_steps"], [{"step": 1, "name": "web_search", "result": search}])
        retry_plan = schema["anyOf"][0]["properties"]
        self.assertEqual(retry_plan["status"], {"const": "resume"})
        self.assertEqual((retry_plan["steps"]["minItems"], retry_plan["steps"]["maxItems"]), (1, 7))
        self.assertEqual([call.args[0] for call in run.call_args_list], ["web_search", "read_page", "read_page"])

    def test_chain_repair_cannot_replace_completed_steps(self):
        last = step("read_page", url={"$result": 1, "path": ["results", 0, "url"]})
        plan = {"status": "planned", "steps": [step("web_search", query="EvoMind"), last]}
        changed = {"status": "planned", "steps": [step("web_search", query="Другой запрос"), last]}
        search = {"type": "web_search", "query": "EvoMind", "results": [
            {"url": "https://example.org/", "title": "EvoMind", "description": ""}]}
        with tempfile.TemporaryDirectory() as folder, patch.object(
                WebTools, "run", side_effect=[search, ValueError("Страница недоступна")]) as run:
            library = SpaceLibrary(Path(folder) / "tools.sqlite")
            answer = list(stream_events("Найди страницу и прочитай её.",
                                        model_for("web_task", plan, changed), library))[-1]
        self.assertFalse(answer["ok"], answer)
        self.assertIn("изменил уже выполненные шаги", answer["text"])
        self.assertEqual([call.args[0] for call in run.call_args_list], ["web_search", "read_page"])

    def test_public_links_only(self):
        self.assertEqual(public_url("https://docs.python.org/3/#top"), "https://docs.python.org/3/")
        for url in ("javascript:alert(1)", "file:///etc/passwd", "http://localhost/", "http://127.0.0.1/",
                    "http://[::1]/", "http://169.254.169.254/", "https://3.141.127.1.nip.io:1234/",
                    "http://0x7f000001/", "https://user@example.com/", "https://host.lan\\@example.org/"):
            with self.subTest(url=url), self.assertRaises(ValueError):
                public_url(url)

    def test_tavily_reuses_query_and_discards_bad_links(self):
        response = {"results": [
            {"url": "https://qwen.readthedocs.io/", "title": "Qwen &amp; tools", "content": "  Official docs  "},
            {"url": "javascript:alert(1)", "title": "Invalid"},
            {"url": "https://qwen.readthedocs.io/#intro", "title": "Duplicate"},
        ]}
        with patch.dict(os.environ, {"TAVILY_API_KEY": "test-only"}), patch(
            "evomind.web_tools._json_request", return_value=response,
        ) as request:
            web = WebTools()
            found = web.run("web_search", {"query": "Qwen documentation"})
            self.assertEqual(found, web.run("web_search", {"query": "Qwen documentation"}))
            self.assertEqual(found["results"], [{"url": "https://qwen.readthedocs.io/", "title": "Qwen & tools",
                                                 "description": "Official docs"}])
            sent, provider = request.call_args.args
            self.assertEqual(sent.full_url, "https://api.tavily.com/search")
            self.assertEqual(provider, "Tavily")
            self.assertEqual(request.call_count, 1)

    def test_chain_creates_and_reuses_web_tool_with_new_inputs(self):
        steps = [step("web_search", query={"$input": "query"}),
                 step("read_page", url={"$result": 1, "path": ["results", 0, "url"]}),
                 step("site_preview", page={"$result": 2}, layout="wide", accent="blue",
                      show_description=True, show_excerpt=False)]
        plan = {"status": "save_workflow", "name": "find_and_preview", "description": "Поиск и карточка страницы",
                "example": {"query": "Qwen"}, "steps": steps[:-1], "preview": steps[-1]}

        def search(web, query):
            url = f"https://docs.example.org/{query.lower()}"
            return {"type": "web_search", "query": query,
                    "results": [{"url": url, "title": query, "description": "Документация"}]}

        def read(web, url):
            return {"type": "web_page", "url": url, "title": url.rsplit("/", 1)[1].title(),
                    "description": "Документация", "text": "Публичная страница"}

        with tempfile.TemporaryDirectory() as folder, patch.object(WebTools, "_search", search), patch.object(WebTools, "_read", read):
            library = SpaceLibrary(Path(folder) / "tools.sqlite")
            events = list(stream_events("Создай и сохрани веб-инструмент для поиска с предпросмотром.",
                                        model_for("web_preview", plan), library))
            answer = events[-1]
            self.assertTrue(answer["ok"], answer)
            self.assertEqual(answer["web_result"]["url"], "https://docs.example.org/qwen")
            self.assertEqual(answer["web_result"]["accent"], "blue")
            self.assertEqual(answer["web_result"]["layout"], "wide")
            self.assertIn("сохранил веб-инструмент", answer["text"])
            (card,) = list_saved_tools(library.path, with_schemas=True)
            self.assertEqual(card["kind"], "web_workflow")
            self.assertEqual(Library(library.path).search("find_and_preview"), [])
            self.assertEqual([event["status"] for event in events if event.get("phase") == "web"],
                             ["running", "success"] * 3)

            use = {"status": "planned", "steps": [], "preview": step(card["tool_id"], query="Monty")}
            reused = list(stream_events("Покажи Monty карточкой через мой веб-инструмент.",
                                        model_for("web_preview", use), library))[-1]
            self.assertTrue(reused["ok"], reused)
            self.assertEqual(reused["web_result"]["url"], "https://docs.example.org/monty")
            self.assertEqual(len(list_saved_tools(library.path)), 1)

    def test_preview_request_retries_search_only_plan_and_keeps_model_color(self):
        url = "https://example.org/member"
        search_result = {"type": "web_search", "query": "member",
                         "results": [{"url": url, "title": "Member", "description": "Public profile"}]}
        page = {"type": "web_page", "url": url, "title": "Member", "description": "Public profile", "text": "Projects"}
        partial = {"status": "planned", "steps": [step("web_search", query="member")]}
        corrected = {"status": "planned", "steps": [*partial["steps"],
                     step("read_page", url={"$result": 1, "path": ["results", 0, "url"]})],
                     "preview": step("site_preview", page={"$result": 2}, layout="wide", accent="red",
                                     show_description=True, show_excerpt=True)}
        with tempfile.TemporaryDirectory() as folder, patch.object(WebTools, "_search", return_value=search_result) as search, \
                patch.object(WebTools, "_read", return_value=page) as read:
            library = SpaceLibrary(Path(folder) / "tools.sqlite")
            events = list(stream_events("Найди публичный профиль и покажи широкой карточкой с красной рамкой.",
                                        model_for("web_preview", partial, corrected), library))
        search.assert_called_once_with("member")
        read.assert_called_once_with(url)
        self.assertTrue(events[-1]["ok"], events[-1])
        result = events[-1]["web_result"]
        self.assertEqual((result["type"], result["accent"], result["layout"]), ("site_preview", "red", "wide"))
        failed = next(event for event in events if event.get("title") == "Не удалось составить план цепочки")
        self.assertIn("preview", failed["details"][0]["text"])
        done = next(event for event in events if event.get("title") == "Подготовил предпросмотр")
        self.assertIn({"label": "Цвет рамки из плана", "text": "red", "code": False}, done["details"])

    def test_preview_requires_a_verified_page_result(self):
        arguments = {"page": {"type": "web_page", "url": "https://example.org/", "title": "Claim",
                              "description": "", "text": "Invented"}, "layout": "compact", "accent": "neutral",
                     "show_description": False, "show_excerpt": False}
        with self.assertRaisesRegex(ValueError, "read_page"):
            WebTools().run("site_preview", arguments)

    def test_html_card_is_generated_and_saved_chain_uses_new_page(self):
        template = {"status": "save_workflow", "name": "portfolio_card", "description": "Карточка-портфолио",
                    "example": {"url": "https://example.org/nova", "style": "Тёмное портфолио"},
                    "steps": [step("read_page", url={"$input": "url"}), step("web_search", query="Лишний поиск")],
                    "preview": step("design_card", page={"$result": 1}, brief="Тёмное портфолио с плитками")}
        design = {"html": '<article class="profile"><h2>Nova</h2><p>Projects</p></article>',
                  "css": ".profile{display:grid;background:#191d2e;color:#fff}", "height": 330}

        def read(web, url):
            name = url.rsplit("/", 1)[-1].title()
            return {"type": "web_page", "url": url, "title": name, "description": "Public profile", "text": "Projects"}

        with tempfile.TemporaryDirectory() as folder, patch.object(WebTools, "_read", read), \
                patch.object(WebTools, "_search") as search:
            library = SpaceLibrary(Path(folder) / "tools.sqlite")
            events = list(stream_events("Создай и сохрани инструмент для красивой карточки на HTML и CSS.",
                                        model_for("web_design", template, design), library))
            answer = events[-1]
            self.assertTrue(answer["ok"], answer)
            result = answer["web_result"]
            self.assertEqual(result["type"], "html_card")
            self.assertEqual(result["html"], design["html"])
            self.assertEqual(result["css"], design["css"])
            accepted_plan = next(event for event in events if event.get("title") == "Составил план цепочки")
            self.assertEqual(accepted_plan["details"], [
                {"label": "Порядок вызовов", "text": "1. read_page\n2. design_card", "code": False},
                {"label": "Убраны лишние шаги", "text": "[2]", "code": False},
            ])
            finished = next(event for event in events if event.get("title") == "Подготовил HTML и CSS")
            self.assertIn({"label": "CSS", "text": design["css"], "code": True}, finished["details"])

            (saved,) = list_saved_tools(library.path, with_schemas=True)
            self.assertEqual(saved["input_schema"]["required"], ["url"])
            saved_step = next(event for event in events if event.get("title", "").startswith("Инструмент сохранён"))
            self.assertEqual(saved_step["details"][0]["text"], '["url"]')
            plan = {"status": "planned", "steps": [],
                    "preview": step(saved["tool_id"], url="https://example.org/terra")}
            fresh_design = {**design, "html": design["html"].replace("Nova", "Terra")}
            use = model_for("web_design", plan, fresh_design)

            def generate(messages, schema):
                if "html" in schema.get("properties", {}):
                    self.assertIn("https://example.org/terra", messages[-1]["content"])
                    self.assertIn("Тёмное портфолио с плитками", messages[-1]["content"])
                return use(messages, schema)

            reused = list(stream_events("Примени сохранённую карточку-портфолио к новой странице.",
                                        generate, library))[-1]
            self.assertTrue(reused["ok"], reused)
            self.assertEqual(reused["web_result"]["title"], "Terra")
            self.assertEqual(reused["web_result"]["html"], fresh_design["html"])
            self.assertEqual(len(list_saved_tools(library.path)), 1)
        search.assert_not_called()

    def test_card_plan_repairs_incompatible_source_and_renumbers_used_steps(self):
        url = "https://example.org/member"
        prepare = [step("web_search", query="Лишний поиск"), step("read_page", url=url)]
        options = {"layout": "wide", "accent": "red", "show_description": True, "show_excerpt": True}
        bad = {"status": "planned", "steps": prepare,
               "preview": step("site_preview", page={"$result": 1}, **options)}
        good = {**bad, "preview": step("site_preview", page={"$result": 2}, **options)}
        page = {"type": "web_page", "url": url, "title": "Member", "description": "Public profile", "text": "Projects"}
        with tempfile.TemporaryDirectory() as folder, patch.object(WebTools, "_search") as search, \
                patch.object(WebTools, "_read", return_value=page) as read:
            library = SpaceLibrary(Path(folder) / "tools.sqlite")
            events = list(stream_events("Открой страницу и покажи карточку.", model_for("web_preview", bad, good), library))
        search.assert_not_called()
        read.assert_called_once_with(url)
        rejected = next(event for event in events if event.get("title") == "Не удалось составить план цепочки")
        self.assertIn("шаг 1 (web_search)", rejected["details"][0]["text"])
        self.assertIn("read_page", rejected["details"][0]["text"])
        self.assertTrue(events[-1]["ok"], events[-1])
        self.assertEqual(events[-1]["web_result"]["url"], url)

    def test_html_card_requires_bound_source_or_bound_design_brief(self):
        web = WebTools()
        schema = Draft202012Validator(plan_schema(list(web.cards.values()), web=web, final_web_tool="design_card"))
        url = "https://example.org/portfolio"
        brief = "Карточка с красным градиентом"
        literal = {"status": "save_workflow", "name": "portfolio_card", "description": "Карточка-портфолио",
                   "example": {"url": url, "style": brief},
                   "steps": [step("read_page", url=url)],
                   "preview": step("design_card", page={"$result": 1}, brief=brief)}
        self.assertFalse(schema.is_valid(literal))
        source_input = {**literal, "steps": [step("read_page", url={"$input": "url"})]}
        self.assertTrue(schema.is_valid(source_input))
        style_input = {**literal, "preview": step("design_card", page={"$result": 1}, brief={"$input": "style"})}
        self.assertTrue(schema.is_valid(style_input))

        public_page = {"type": "web_page", "url": url, "title": "Portfolio", "description": "Public profile", "text": "Projects"}
        code = {"html": "<article><h2>Portfolio</h2></article>", "css": "article{color:#c00}", "height": 280}
        with tempfile.TemporaryDirectory() as folder, patch.object(WebTools, "_read", return_value=public_page) as read:
            library = SpaceLibrary(Path(folder) / "tools.sqlite")
            events = list(stream_events("Сохрани инструмент оформления этой страницы с переменным стилем.",
                                        model_for("web_design", literal, style_input, code), library))
            self.assertTrue(events[-1]["ok"], events[-1])
            self.assertEqual(events[-1]["web_result"]["type"], "html_card")
            self.assertTrue(any(event.get("title") == "Не удалось составить план цепочки" for event in events))
            (tool,) = list_saved_tools(library.path, with_schemas=True)
            self.assertEqual(tool["input_schema"]["required"], ["style"])
        read.assert_called_once_with(url)

    def test_generated_card_rejects_active_markup_and_external_styles(self):
        base = {"html": "<article>Публичный профиль</article>", "css": "article{color:purple}", "height": 300}
        for invalid in ({"html": '<p onclick="run()">Test</p>'},
                        {"html": '<iframe src="https://example.org/"></iframe>'},
                        {"css": 'article{background:url("https://example.org/")}'},
                        {"css": "</style><p>Injected</p>"}):
            with self.subTest(case=invalid), self.assertRaises(ValueError):
                design_card(lambda *_: compact({**base, **invalid}), {"title": "Profile"}, "Карточка")

    def test_card_validation_retries_only_card_generation_and_saves_after_success(self):
        url = "https://example.org/nova"
        page = {"type": "web_page", "url": url, "title": "Nova", "description": "Profile", "text": "Projects"}
        brief = "Тёмный фон, красный градиент и плитки с проектами"
        plan = {"status": "save_workflow", "name": "portfolio", "description": "Карточка профиля",
                "example": {"url": url}, "steps": [step("read_page", url={"$input": "url"})],
                "preview": step("design_card", page={"$result": 1}, brief=brief)}
        good = {"html": '<article class="profile"><h2>Nova</h2></article>',
                "css": ".profile{background:linear-gradient(#291016,#961333);color:#fff}", "height": 300}
        bad = {**good, "html": '<article><a href="/projects">Nova</a></article>'}

        for repair_succeeds in (True, False):
            with self.subTest(repair_succeeds=repair_succeeds), tempfile.TemporaryDirectory() as folder, \
                    patch.object(WebTools, "_read", return_value=page) as read:
                library = SpaceLibrary(Path(folder) / "tools.sqlite")
                replies = model_for("web_design", plan, bad, good if repair_succeeds else bad)
                model_inputs = []

                class Model:
                    def __call__(self, messages, schema):
                        if schema == CODE_SCHEMA:
                            model_inputs.append(json.loads(messages[-1]["content"]))
                        return replies(messages, schema)

                    def stream_plan(self, messages, schema, emit):
                        emit("Планирую вызовы.")
                        return replies(messages, schema)

                events = list(stream_events("Создай и сохрани инструмент для карточки профиля.", Model(), library))
                read.assert_called_once_with(url)
                self.assertEqual(sum(event.get("streams_text", False) and event.get("status") == "running"
                                     for event in events), 1)
                first, retry = model_inputs
                self.assertEqual(first, {"brief": brief, "page": page})
                self.assertIn("<a>", retry["validation_error"])
                self.assertEqual(json.loads(retry["previous_code"]), bad)
                self.assertEqual(events[-1]["ok"], repair_succeeds)
                if repair_succeeds:
                    self.assertEqual(events[-1]["web_result"]["html"], good["html"])
                    self.assertEqual(len(list_saved_tools(library.path)), 1)
                else:
                    self.assertIn("<a>", events[-1]["text"])
                    self.assertEqual(list_saved_tools(library.path), [])
