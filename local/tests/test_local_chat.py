import json
import os
import re
import sqlite3
import tempfile
import unittest
from contextlib import closing, contextmanager, redirect_stderr
from fractions import Fraction
from io import StringIO
from pathlib import Path
from threading import Event, Thread
from time import monotonic, sleep
from unittest.mock import patch
from urllib.error import HTTPError
from urllib.parse import urlencode
from urllib.request import Request, urlopen

from deploy.local import LocalChatHandler, create_server, main, tailscale_hostname
from deploy.local_ui import DEFAULT_LAYOUT, FILENAME, LocalUIButtons
from deploy.zerogpu.space_state import SpaceLibrary
from evomind.agent import Library
from evomind.catalog import route
from evomind.protocol import GenerationCancelled
from evomind.ui_customization import plan_ui_edits


@contextmanager
def running_server(model, library, *, ui_directory=None, tailscale_host=None, tools_only=False):
    with patch.object(LocalChatHandler, "log_message"), create_server(
        model, library, port=0, ui_directory=ui_directory, tailscale_host=tailscale_host, tools_only=tools_only
    ) as server:
        worker = Thread(target=server.serve_forever, daemon=True)
        worker.start()
        try:
            yield f"http://127.0.0.1:{server.server_port}"
        finally:
            server.shutdown()
            worker.join()


class LocalChatTests(unittest.TestCase):
    def test_second_instance_reports_the_port_before_loading_the_model(self):
        with tempfile.TemporaryDirectory() as directory:
            library = SpaceLibrary(Path(directory) / "tools.sqlite")
            with create_server(None, library, port=0) as first:
                port = str(first.server_port)
                argv = ["deploy.local", "--port", port, "--no-browser"]
                with (patch("sys.argv", argv), patch("deploy.local.active_local_adapter", return_value=Path(directory)),
                      patch("deploy.local.local_weight_index", return_value={}),
                      patch("deploy.local.load_library", return_value=library),
                      patch("deploy.local.load_generator") as load, redirect_stderr(StringIO()) as stderr):
                    with self.assertRaises(SystemExit) as caught:
                        main()
                self.assertEqual(caught.exception.code, 1)
                self.assertIn(f"Не удалось открыть порт {port}", stderr.getvalue())
                load.assert_not_called()

    def test_tools_only_serves_formulas_and_existing_tools_without_generation(self):
        with tempfile.TemporaryDirectory() as directory:
            library = SpaceLibrary(Path(directory) / "tools.sqlite")
            with running_server(None, library, tools_only=True) as base:
                with urlopen(base, timeout=6) as response:
                    self.assertIn(b'<meta name="evomind-tools-only" content="true">', response.read())

                def answer(message):
                    request = Request(base + "/api/chat", json.dumps({"message": message}).encode(),
                                      {"Content-Type": "application/json"})
                    with urlopen(request, timeout=6) as response:
                        return [json.loads(line) for line in response][-1]

                self.assertEqual(answer("2^3 + 1")["numeric_result"], "9")
                self.assertEqual(answer("Сложи 10 и 4.")["numeric_result"], "14")
                chain = answer("Вычисли разность 9 и 4, затем утрой её и прибавь 2.")
                self.assertEqual(chain["numeric_result"], "17")
                self.assertIn("workflow_draft", chain)
                remainder = answer("Найди периметр прямоугольника со сторонами 0,4 и 0,35, после чего "
                                   "найди остаток от деления полученного результата на 0,1.")
                self.assertEqual(remainder["numeric_result"], "0")
                self.assertEqual(answer('Вызови инструмент «math:multiply» v1 с аргументами {"a":3,"b":7}.')
                                 ["numeric_result"], "21")
                unsupported = answer("Напиши короткое стихотворение о степи.")
                self.assertFalse(unsupported["ok"])
                self.assertIn("Для этого запроса нужна Qwen", unsupported["text"])

    def test_private_proxy_allows_only_the_configured_site_and_keeps_loopback_working(self):
        host = tailscale_hostname("Workstation.Example.ts.net.")
        with tempfile.TemporaryDirectory() as directory:
            library = SpaceLibrary(Path(directory) / "tools.sqlite")
            Library(library.path)
            for configured in (None, host):
                with running_server(None, library, tailscale_host=configured) as base:
                    local = base.removeprefix("http://")
                    for seen_host, origin, allowed in (
                        (local, base, True),
                        (host, None, bool(configured)),
                        (host, f"https://{host}", bool(configured)),
                        (local, f"https://{host}", bool(configured)),
                        (host, "https://other.example.ts.net", False),
                        ("other.example.ts.net", None, False),
                        (local, "null", False),
                    ):
                        with self.subTest(configured=configured, host=seen_host, origin=origin):
                            headers = {"Host": seen_host, "X-Forwarded-Host": host}
                            if origin is not None:
                                headers["Origin"] = origin
                            request = Request(base + "/api/tools", headers=headers)
                            if allowed:
                                with urlopen(request, timeout=5) as response:
                                    self.assertIsInstance(json.load(response), list)
                            else:
                                with self.assertRaises(HTTPError) as caught:
                                    urlopen(request, timeout=5)
                                self.assertEqual(caught.exception.code, 403)

    def test_local_page_pins_a_consistent_version_of_its_static_modules(self):
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            web = root / "web"
            web.mkdir()
            (web / "index.html").write_text('<head><link rel="stylesheet" href="./styles.css">'
                                            '<script type="module" src="./app.js"></script></head>', encoding="utf-8")
            (web / "styles.css").write_text("body { color: white; }", encoding="utf-8")
            (web / "app.js").write_text('import { oldName } from "./helper.mjs"; oldName();', encoding="utf-8")
            module = web / "helper.mjs"
            module.write_text("export function oldName() { return 1; }", encoding="utf-8")
            initial_stat = module.stat()
            library = SpaceLibrary(root / "tools.sqlite")

            with patch("deploy.local.WEB", web), running_server(None, library) as base:
                def index_urls():
                    with urlopen(base + "/", timeout=6) as response:
                        self.assertEqual(response.headers["Cache-Control"], "no-store")
                        html = response.read().decode()
                    entry = re.search(r'src="(/app\.js\?v=[a-f0-9]+)"', html).group(1)
                    imports = re.search(r'<script type="importmap">(.*?)</script>', html).group(1)
                    self.assertIn(f'href="/styles.css?{entry.split("?", 1)[1]}"', html)
                    return entry, json.loads(imports)["imports"]["/helper.mjs"]

                old_entry, old_module = index_urls()
                with urlopen(base + old_module, timeout=6) as response:
                    self.assertIn("immutable", response.headers["Cache-Control"])
                    self.assertIn(b"return 1", response.read())
                module.write_text("export function oldName() { return 2; }", encoding="utf-8")
                os.utime(module, ns=(initial_stat.st_atime_ns, initial_stat.st_mtime_ns))
                new_entry, new_module = index_urls()
                self.assertNotEqual(new_entry, old_entry)
                self.assertNotEqual(new_module, old_module)
                with urlopen(base + new_module, timeout=6) as response:
                    self.assertIn(b"return 2", response.read())
                with urlopen(base + old_module, timeout=6) as response:
                    self.assertIn(b"return 1", response.read())
                with urlopen(base + "/helper.mjs", timeout=6) as response:
                    self.assertEqual(response.headers["Cache-Control"], "no-cache")

    def test_stop_only_cancels_the_matching_request_and_releases_the_model(self):
        started = Event()
        release = Event()
        long_message = "Проведи длинный расчёт."

        class Model:
            def with_cancellation(self, cancel_event):
                def generate(messages, schema):
                    if messages[-1]["content"] == long_message:
                        started.set()
                        if not release.wait(5):
                            raise AssertionError("The cancelled model was not released.")
                        if cancel_event.is_set():
                            raise GenerationCancelled()
                    if "operation" in schema["anyOf"][0]["properties"]:
                        return '{"operation":"direct_answer"}'
                    return '{"action":"ANSWER","text":"Короткий ответ."}'
                return generate

        with tempfile.TemporaryDirectory() as directory:
            library = SpaceLibrary(Path(directory) / "tools.sqlite")
            with running_server(Model(), library) as base:
                def post(path, **data):
                    request = Request(f"{base}/api/{path}", json.dumps(data).encode(),
                                      {"Content-Type": "application/json"})
                    return urlopen(request, timeout=6)

                resume = f"{base}/api/chat/resume?request_id=first"
                cancelled = {"type": "answer", "text": "Запрос остановлен.", "ok": False, "cancelled": True}
                try:
                    with post("chat", message=long_message, request_id="first") as response:
                        self.assertTrue(started.wait(3))
                        first = json.loads(response.readline())
                        self.assertEqual(first["status"], "running")
                        with self.assertRaises(HTTPError) as busy:
                            post("chat", message="Привет.", request_id="another")
                        self.assertEqual(busy.exception.code, 409)
                        busy.exception.close()
                        with self.assertRaises(HTTPError) as unmatched:
                            post("cancel", request_id="another")
                        self.assertEqual(unmatched.exception.code, 404)
                        unmatched.exception.close()
                        with post("cancel", request_id="first") as stopped:
                            self.assertEqual(stopped.status, 202)
                        self.assertEqual([json.loads(line) for line in response], [cancelled])
                    with urlopen(resume, timeout=2) as response:
                        self.assertEqual([json.loads(line) for line in response], [first, cancelled])
                    with self.assertRaises(HTTPError) as draining:
                        post("chat", message="Привет.", request_id="another")
                    with draining.exception as response:
                        self.assertEqual(response.code, 409)
                        payload = json.load(response)
                        self.assertEqual(payload["code"], "model_stopping")
                        self.assertIn("завершает отменённый запрос", payload["error"])
                finally:
                    release.set()

                deadline = monotonic() + 3
                while True:
                    try:
                        with post("chat", message="Привет.") as response:
                            self.assertEqual([json.loads(line) for line in response][-1], {
                                "type": "answer", "text": "Короткий ответ.", "ok": True,
                            })
                        break
                    except HTTPError as error:
                        with error:
                            if error.code != 409 or monotonic() >= deadline:
                                raise
                        sleep(0.02)
                with urlopen(resume, timeout=2) as response:
                    self.assertEqual([json.loads(line) for line in response], [first, cancelled])

    def test_local_chat_replays_the_same_request_after_disconnect_and_after_completion(self):
        started = Event()
        release = Event()
        generated = []

        def model(messages, schema):
            if "operation" in schema["anyOf"][0]["properties"]:
                generated.append(messages[-1]["content"])
                started.set()
                if not release.wait(5):
                    raise AssertionError("The resumed client did not connect.")
                return '{"operation":"direct_answer"}'
            return '{"action":"ANSWER","text":"Расчёт завершён."}'

        with tempfile.TemporaryDirectory() as directory:
            library = SpaceLibrary(Path(directory) / "tools.sqlite")
            with running_server(model, library) as base:
                message = "Выполни длинный расчёт."
                post = Request(f"{base}/api/chat", json.dumps({"message": message, "request_id": "run-1"}).encode(),
                               {"Content-Type": "application/json"})
                with urlopen(post, timeout=6) as response:
                    first = json.loads(response.readline())
                    self.assertEqual(first["status"], "running")
                    self.assertTrue(started.wait(3))

                resume_url = f"{base}/api/chat/resume?request_id=run-1"
                with urlopen(resume_url, timeout=6) as response:
                    self.assertEqual(json.loads(response.readline()), first)
                    release.set()
                    replay = [first, *(json.loads(line) for line in response)]
                self.assertEqual(replay[-1], {"type": "answer", "text": "Расчёт завершён.", "ok": True})
                with urlopen(resume_url, timeout=6) as response:
                    self.assertEqual([json.loads(line) for line in response], replay)
                self.assertEqual(generated, [message])

                with self.assertRaises(HTTPError) as unknown:
                    urlopen(f"{base}/api/chat/resume?request_id=unknown", timeout=6)
                self.assertEqual(unknown.exception.code, 404)
                unknown.exception.close()

    def test_a_stream_error_replays_a_terminal_answer_and_releases_the_model(self):
        def events(message, _model, _library, *, cancel_event, **_kwargs):
            if message == "Прерванный поток":
                yield {"type": "step", "id": 1, "status": "running"}
                cancel_event.set()
                raise ValueError("Unexpected render error")
            yield {"type": "answer", "text": "Готово.", "ok": True}

        with tempfile.TemporaryDirectory() as directory:
            library = SpaceLibrary(Path(directory) / "tools.sqlite")
            with patch("deploy.local.stream_events", events), running_server(None, library) as base:
                def send(message, request_id):
                    body = json.dumps({"message": message, "request_id": request_id}).encode()
                    request = Request(base + "/api/chat", body, {"Content-Type": "application/json"})
                    with urlopen(request, timeout=6) as response:
                        return [json.loads(line) for line in response]

                with self.assertLogs("deploy.local", level="ERROR"):
                    failure = send("Прерванный поток", "broken")
                self.assertEqual([frame["type"] for frame in failure], ["step", "answer"])
                self.assertFalse(failure[-1]["ok"])
                self.assertIn("Не удалось завершить запрос EvoMind", failure[-1]["text"])
                with urlopen(base + "/api/chat/resume?request_id=broken", timeout=6) as response:
                    self.assertEqual([json.loads(line) for line in response], failure)
                self.assertTrue(send("Новый запрос", "next")[-1]["ok"])

    def test_tool_details_read_the_exact_version_without_changing_the_library(self):
        with tempfile.TemporaryDirectory() as directory:
            library = SpaceLibrary(Path(directory) / "tools.sqlite")
            record = {"tool_id": "t_saved", "version": 2, "name": "double", "description": "Удвоение",
                      "input_schema": {"type": "object"}, "output_schema": {"type": "integer"},
                      "source": "def run(arguments):\n    return arguments['value'] * 2"}
            Library(library.path).save("double", record)
            before = library.path.read_bytes()

            with running_server(None, library) as base:
                def read(path):
                    with urlopen(base + path, timeout=6) as response:
                        return json.load(response)

                self.assertEqual([tool["tool_id"] for tool in read("/api/tools")], ["t_saved"])
                cards = read("/api/tools?include=builtin")
                self.assertTrue(any(tool.get("builtin") and tool["tool_id"] == "math:multiply" for tool in cards))
                self.assertEqual(read("/api/tool?id=t_saved&version=2"), record)
                builtin = read("/api/tool?id=math%3Amultiply&version=1")
                self.assertIn("decimal_number(left * right", builtin["source"])
                self.assertEqual(json.loads(builtin["example"]), {"a": 2, "b": 3})
                with self.assertRaises(HTTPError) as missing:
                    read("/api/tool?id=t_saved&version=1")
                self.assertEqual(missing.exception.code, 404)
                missing.exception.close()
            self.assertEqual(library.path.read_bytes(), before)

    def test_unreadable_rows_do_not_hide_a_working_tool(self):
        with tempfile.TemporaryDirectory() as directory:
            library = SpaceLibrary(Path(directory) / "tools.sqlite")
            tools = Library(library.path)
            with closing(sqlite3.connect(library.path)) as connection, connection:
                connection.executemany("INSERT INTO tools VALUES (?, ?)", [("bad_json", "{"), ("bad_record", "false")])
            record = {"tool_id": "t_valid", "version": 1, "name": "Удвоение", "description": "Удваивает число.",
                      "input_schema": {"type": "object"}, "output_schema": {"type": "integer"},
                      "source": "def run(arguments):\n    return 2 * arguments['value']"}
            tools.save("double", record)
            before = library.path.read_bytes()
            self.assertEqual(tools.search("удвоение"), [record])

            with running_server(None, library) as base:
                with urlopen(base + "/api/tools?diagnostics=1", timeout=6) as response:
                    inventory = json.load(response)
                self.assertEqual(inventory["unreadable"], 2)
                self.assertEqual([tool["tool_id"] for tool in inventory["tools"]], ["t_valid"])
                with urlopen(base + "/api/tool?id=t_valid&version=1", timeout=6) as response:
                    self.assertEqual(json.load(response), record)
                run = Request(base + "/api/tool/run?id=t_valid&version=1", b'{"value":7}',
                              {"Content-Type": "application/json"})
                with urlopen(run, timeout=6) as response:
                    self.assertEqual(response.read(), b"14")
            self.assertEqual(library.path.read_bytes(), before)

    def test_copied_tool_call_reopens_an_archived_implementation_in_chat(self):
        def model(*args):
            self.fail("An explicit tool ID, version and arguments do not require generation")

        with tempfile.TemporaryDirectory() as directory:
            library = SpaceLibrary(Path(directory) / "tools.sqlite")
            tools = Library(library.path)
            first = {"tool_id": "t_scale", "version": 1, "name": "Масштабирование", "description": "Умножает число.",
                     "input_schema": {"type": "object", "properties": {"value": {"type": "integer"}},
                                      "required": ["value"], "additionalProperties": False},
                     "output_schema": {"type": "integer"}, "source": "def run(arguments):\n    return 2 * arguments['value']"}
            tools.save("scale", first)
            tools.save_revision(first, {**first, "version": 2, "source": first["source"].replace("2 *", "3 *")})

            with running_server(model, library) as base:
                def answer(message, **context):
                    payload = json.dumps({"message": message, **context}).encode()
                    request = Request(base + "/api/chat", payload, {"Content-Type": "application/json"})
                    with urlopen(request, timeout=6) as response:
                        return [json.loads(line) for line in response][-1]

                for version in (1, 2):
                    with urlopen(f"{base}/api/tool?id=t_scale&version={version}", timeout=6) as response:
                        details = json.load(response)
                    self.assertEqual(details["version"], version)
                    self.assertEqual(details["versions"], [2, 1])

                old = answer('Вызови инструмент «t_scale» v1 с аргументами {"value":7}.')
                self.assertTrue(old["ok"], old["text"])
                self.assertEqual(old["numeric_result"], "14")
                self.assertEqual(old["tool_refs"][0]["version"], 1)
                current = answer('Вызови инструмент «t_scale» с аргументами {"value":7}.')
                self.assertEqual(current["numeric_result"], "21")
                earlier = {"question": "Первый расчёт", "answer": "Результат — 14.", "result": "14"}
                follow_up = answer("Примени инструмент «Масштабирование» v1 к результату предыдущего ответа.",
                                   previous_turn=earlier)
                self.assertEqual(follow_up["numeric_result"], "28")
                missing = answer('Вызови инструмент «t_scale» v5 с аргументами {"value":7}.')
                self.assertFalse(missing["ok"])
                self.assertIn("Доступные версии — 1, 2.", missing["text"])

    def test_manual_run_uses_the_exact_version_and_preserves_json_integers(self):
        with tempfile.TemporaryDirectory() as directory:
            library = SpaceLibrary(Path(directory) / "tools.sqlite")
            record = {
                "tool_id": "t_saved", "version": 2, "name": "double", "description": "Удвоение",
                "input_schema": {"type": "object", "properties": {"value": {"type": "integer"}},
                                 "required": ["value"], "additionalProperties": False},
                "output_schema": {"type": "integer"},
                "source": "def run(arguments):\n    return arguments['value'] * 2",
                "checks": [{"passed": True, "arguments": {"value": 9007199254740993},
                            "expected": 18014398509481986, "actual": 18014398509481986},
                           {"passed": 1, "arguments": {"value": 1}}],
            }
            Library(library.path).save("double", record)
            before = library.path.read_bytes()

            with running_server(None, library) as base:
                def run(arguments, version=2, tool_id="t_saved"):
                    request = Request(f"{base}/api/tool/run?id={tool_id}&version={version}", arguments,
                                      {"Content-Type": "application/json"})
                    with urlopen(request, timeout=6) as response:
                        return response.read()

                with urlopen(f"{base}/api/tool?id=t_saved&version=2", timeout=6) as response:
                    detail = json.load(response)
                    case, = detail["checks"]
                    self.assertIn("9007199254740993", case["arguments"])
                    self.assertEqual(detail["example"], case["arguments"])
                    self.assertEqual(case["expected"], "18014398509481986")
                    self.assertEqual(case["actual"], case["expected"])
                    self.assertIs(case["passed"], True)
                self.assertEqual(run(b'{"value":9007199254740993}'), b"18014398509481986")
                self.assertEqual(run(b'{"a":0.1,"b":0.2}', 1, "math%3Aadd"), b"0.3")
                for arguments, version, status in ((b'{"value":1}', 1, 404), (b'{"value":"1"}', 2, 422),
                                                   (b'{"value":1,"value":2}', 2, 400)):
                    with self.subTest(arguments=arguments, status=status):
                        with self.assertRaises(HTTPError) as failure:
                            run(arguments, version)
                        with failure.exception as response:
                            self.assertEqual(response.code, status)
                            self.assertTrue(json.load(response)["error"])
            self.assertEqual(library.path.read_bytes(), before)

    def test_backup_is_a_readable_sqlite_snapshot_with_the_committed_library(self):
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            library = SpaceLibrary(root / "tools.sqlite")
            tools = Library(library.path)
            record = {"tool_id": "t_saved", "version": 2, "name": "double", "description": "Удвоение",
                      "input_schema": {"type": "object"}, "output_schema": {"type": "integer"},
                      "source": "def run(arguments):\n    return arguments['value'] * 2"}
            with closing(sqlite3.connect(library.path)) as connection:
                self.assertEqual(connection.execute("PRAGMA journal_mode=WAL").fetchone(), ("wal",))
                tools.save("double", record)
                connection.execute("INSERT INTO tools VALUES (?, ?)", ("uncommitted", "{}"))
                before = library.path.read_bytes()
                with running_server(None, library) as base:
                    with urlopen(base + "/api/tools/backup", timeout=6) as response:
                        self.assertEqual(response.headers.get_content_type(), "application/vnd.sqlite3")
                        self.assertRegex(response.headers["Content-Disposition"], r'attachment; filename="evomind-tools-\d{8}-\d{6}\.sqlite"')
                        snapshot = root / "downloaded.sqlite"
                        snapshot.write_bytes(response.read())
                self.assertEqual(library.path.read_bytes(), before)
                restored = Library(snapshot)
                self.assertEqual(restored.find("double"), record)
                self.assertIsNone(restored.find("uncommitted"))

    def test_verified_computation_can_be_saved_and_replayed_with_new_arguments(self):
        question = "Ширина интервала 2–9, затем удвоение."
        replay_question = "Примени сохранённую цепочку к интервалу 1–5."
        calls = []

        class Model:
            saved_id = None

            def route(self, messages, schema):
                if "first" in schema.get("properties", {}):
                    calls.append("pair")
                    return '{"first":"math:distance","second":"math:multiply"}'
                user = messages[-1]["content"]
                calls.append(user)
                if user == replay_question:
                    return json.dumps({"operation": "tool_call", "tool_id": self.saved_id, "version": 1,
                                       "arguments": {"a": 1, "b": 5}})
                return '{"operation":"tool_chain"}'

            def __call__(self, messages, schema):
                raise AssertionError("The explicit chain should already have exact arguments.")

        with tempfile.TemporaryDirectory() as directory:
            library = SpaceLibrary(Path(directory) / "tools.sqlite")
            model = Model()
            with running_server(model, library) as base:
                def post(path, text):
                    request = Request(base + path, text.encode(), {"Content-Type": "application/json"})
                    return urlopen(request, timeout=6)

                with post("/api/chat", json.dumps({"message": question})) as response:
                    answer = [json.loads(line) for line in response][-1]
                self.assertEqual(answer["numeric_result"], "14")
                self.assertEqual(answer["tool_refs"], [
                    {"tool_id": "math:distance", "version": 1, "name": "Расстояние между числами",
                     "step": 1, "arguments_json": '{"a":2,"b":9}'},
                    {"tool_id": "math:multiply", "version": 1, "name": "Умножение",
                     "step": 2, "arguments_json": '{"a":7,"b":2}'},
                ])
                draft = answer["workflow_draft"]
                save = "/api/workflow?" + urlencode({"name": "Двойная ширина интервала"})
                with post(save, draft) as response:
                    saved = json.load(response)
                model.saved_id = saved["tool_id"]
                reference = "?" + urlencode({"id": model.saved_id, "version": 1})
                with urlopen(base + "/api/tool" + reference, timeout=6) as response:
                    detail = json.load(response)
                self.assertEqual(detail["kind"], "compute_workflow")
                self.assertEqual(json.loads(detail["example"]), {"a": 2, "b": 9, "b_2": 2})
                self.assertEqual(detail["checks"][0]["actual"], "14")
                self.assertEqual(detail["workflow_steps"], [
                    {"tool_id": "math:distance", "version": 1, "name": "Расстояние между числами", "available": True},
                    {"tool_id": "math:multiply", "version": 1, "name": "Умножение", "available": True},
                ])
                with post(save, draft) as response:
                    self.assertEqual(json.load(response), saved)
                with post("/api/tool/run" + reference, '{"a":0.1,"b":0.3}') as response:
                    self.assertEqual(response.read(), b"0.4")
                with self.assertRaises(HTTPError) as mismatch:
                    post("/api/workflow?name=wrong", json.dumps({**json.loads(draft), "result": 13}))
                with mismatch.exception as response:
                    self.assertEqual(response.code, 422)
                with urlopen(base + "/api/tools", timeout=6) as response:
                    self.assertEqual(json.load(response), [saved])
                self.assertEqual(calls, ["pair"])
                with post("/api/chat", json.dumps({"message": replay_question})) as response:
                    replay = [json.loads(line) for line in response][-1]
                self.assertEqual(replay["numeric_result"], "8")
                self.assertIn(saved["name"], replay["presentation"]["tool_note"])
                self.assertEqual(replay["tool_refs"], [
                    {**{field: saved[field] for field in ("tool_id", "version", "name")}, "arguments_json": '{"a":1,"b":5}'},
                ])

                stored = Library(library.path)
                broken = stored.find_version(model.saved_id, 1)
                recipe = json.loads(broken["source"])
                recipe["steps"][0]["version"] = 2
                stored.save("missing_pinned_version", {**broken, "tool_id": "t_missing_pin", "source": json.dumps(recipe)})
                missing = "?" + urlencode({"id": "t_missing_pin", "version": 1})
                with urlopen(base + "/api/tool" + missing, timeout=6) as response:
                    steps = json.load(response)["workflow_steps"]
                self.assertEqual(steps[0], {"tool_id": "math:distance", "version": 2,
                                            "name": "math:distance", "available": False})
                self.assertTrue(steps[1]["available"])
            self.assertEqual(calls, ["pair", replay_question])

    def test_restore_adds_missing_tools_and_skips_conflicts_atomically(self):
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            library = SpaceLibrary(root / "tools.sqlite")
            current = Library(library.path)
            incoming = Library(root / "backup.sqlite")
            double = {"tool_id": "t_double", "version": 1, "name": "double", "description": "Удвоение"}
            triple = {"tool_id": "t_triple", "version": 1, "name": "triple", "description": "Утроение"}
            current.save("double", double)
            current.save("triple", triple)
            with closing(sqlite3.connect(library.path)) as connection, connection:
                connection.execute("INSERT INTO tools VALUES (?, ?)", ("damaged", "{"))
            incoming.save("double", {**double, "tool_id": "t_another_double"})
            incoming.save("alias", {**double, "name": "other"})
            incoming.save("triple", triple)
            incoming.save("damaged", {**double, "tool_id": "t_other"})
            square = {**double, "tool_id": "t_square", "name": "square"}
            incoming.save("square", square)

            with running_server(None, library) as base:
                def restore(source):
                    request = Request(base + "/api/tools/restore", source.read_bytes(),
                                      {"Content-Type": "application/vnd.sqlite3"})
                    with urlopen(request, timeout=6) as response:
                        return json.load(response)

                self.assertEqual(restore(incoming.path), {"added": 1, "present": 1, "conflicts": 3})
                self.assertEqual(restore(incoming.path), {"added": 0, "present": 2, "conflicts": 3})
                self.assertEqual(current.find("square"), square)
                self.assertEqual(current.find("double"), double)
                self.assertIsNone(current.find("alias"))
                with closing(sqlite3.connect(library.path)) as connection:
                    self.assertEqual(connection.execute("SELECT record FROM tools WHERE operation = 'damaged'").fetchone(), ("{",))
                before = library.path.read_bytes()
                incoming.save("a_valid", {**square, "tool_id": "t_valid"})
                incoming.save("z_invalid", {**square, "version": True})
                with self.assertRaises(HTTPError) as failure:
                    restore(incoming.path)
                with failure.exception as response:
                    self.assertEqual(response.code, 400)
                    self.assertIn("версия", json.load(response)["error"])
                self.assertEqual(library.path.read_bytes(), before)
                self.assertIsNone(current.find("a_valid"))

    def test_local_follow_up_can_use_the_previous_turn_and_keeps_it_request_scoped(self):
        calls = []
        first_question = "Удвой число 7."
        follow_up = "Теперь утрой."

        def model(messages, schema):
            prompt = messages[-1]["content"]
            calls.append(prompt)
            if prompt == first_question:
                arguments = {"a": 7, "b": 2}
            elif prompt.startswith("{") and json.loads(prompt)["question"] == follow_up:
                self.assertEqual(json.loads(prompt)["referenced_result"], 14)
                self.assertEqual(list(schema["properties"]), ["tool_id"])
                return '{"tool_id":"math:multiply"}'
            else:
                return '{"operation":"direct_answer"}' if "operation" in schema["anyOf"][0]["properties"] else (
                    '{"action":"ANSWER","text":"Какое число утроить?"}')
            return json.dumps({"operation": "tool_call", "tool_id": "math:multiply", "version": 1,
                               "arguments": arguments})

        with tempfile.TemporaryDirectory() as directory:
            library = SpaceLibrary(Path(directory) / "tools.sqlite")
            with running_server(model, library) as base:
                def chat(**data):
                    request = Request(f"{base}/api/chat", json.dumps(data).encode(), {"Content-Type": "application/json"})
                    with urlopen(request, timeout=6) as response:
                        return [json.loads(line) for line in response][-1]

                first = chat(message=first_question)
                previous_turn = {"question": first_question, "answer": first["presentation"]["lead"],
                                 "result": first["numeric_result"]}
                second = chat(message=follow_up, previous_turn=previous_turn)
                self.assertEqual(second["presentation"]["lead"], "Результат — 42.")
                self.assertEqual(chat(message=follow_up)["text"], "Какое число утроить?")
                with self.assertRaises(HTTPError) as invalid:
                    chat(message=follow_up, previous_turn={"answer": "14"})
                self.assertEqual(invalid.exception.code, 400)
                invalid.exception.close()
        self.assertEqual(calls[2:], [follow_up, follow_up])

    def test_follow_up_preserves_a_fraction_result_across_chat_turns(self):
        def model(*args):
            self.fail("Known operations on exact fractions do not require a model call")

        with tempfile.TemporaryDirectory() as directory:
            library = SpaceLibrary(Path(directory) / "tools.sqlite")
            with running_server(model, library) as base:
                def chat(**data):
                    request = Request(base + "/api/chat", json.dumps(data).encode(), {"Content-Type": "application/json"})
                    with urlopen(request, timeout=6) as response:
                        return [json.loads(line) for line in response][-1]

                question = "Вычисли выражение 1/3."
                first = chat(message=question)
                self.assertTrue(first["ok"])
                self.assertEqual(json.loads(first["result_json"]), "1/3")
                previous = {"question": question, "answer": first["presentation"]["lead"],
                            "turn": 1, "result": first["result_json"]}
                triple = chat(message="Теперь утрой.", previous_turn=previous)
                self.assertEqual(triple["numeric_result"], "1")
                latest = {"question": "Теперь утрой.", "answer": triple["presentation"]["lead"],
                          "turn": 2, "result": triple["numeric_result"], "earlier": [previous]}
                digit_text = "0.1234567890123456789"
                product = chat(message=f"Умножь результат ответа №1 на {digit_text.replace('.', ',')}.", previous_turn=latest)
                self.assertEqual(json.loads(product["result_json"]), str(Fraction(digit_text) / 3))

    def test_local_preview_revision_uses_previous_code_and_retains_source(self):
        preview = {"type": "html_card", "url": "https://example.org/", "title": "Sample",
                   "html": "<p>Sample</p>", "css": "p { color: blue; }", "height": 300}
        revised = {"html": "<p>Sample</p>", "css": "p { color: red; }", "height": 300}
        calls = []

        def model(messages, schema):
            context = json.loads(messages[-1]["content"])
            calls.append(context)
            if "recent_preview" in context:
                self.assertEqual(set(context["recent_preview"]), {"type", "url", "title"})
                return json.dumps({"operation": "revise_preview"})
            self.assertEqual(context["current_card"], preview)
            self.assertIn(context["brief"], ("Сделай текст красным.", "Сделай эту карточку красной."))
            return json.dumps(revised)

        with tempfile.TemporaryDirectory() as directory:
            library = SpaceLibrary(Path(directory) / "tools.sqlite")
            with running_server(model, library) as base:
                for explicit, message in ((False, "Сделай текст красным."), (True, "Сделай текст красным."),
                                          (False, "Сделай эту карточку красной.")):
                    data = {"message": message,
                            "workspace": {"preview": preview, "revise_preview": explicit}}
                    request = Request(f"{base}/api/chat", json.dumps(data).encode(), {"Content-Type": "application/json"})
                    with urlopen(request, timeout=6) as response:
                        events = [json.loads(line) for line in response]
                    self.assertTrue(events[-1]["ok"], events[-1])
                    self.assertEqual(events[-1]["web_result"], {**preview, **revised})
                    self.assertTrue(any(event.get("title") == "Доработал карточку" for event in events))
        self.assertEqual(len(calls), 4)

    def test_local_interface_edits_return_only_a_proposed_patch(self):
        def model(messages, schema):
            prompt = json.loads(messages[-1]["content"])
            self.assertEqual(prompt["appearance"], {"accent": "blue", "spacing": "normal"})
            return json.dumps({"operation": "edit_interface", "arguments": {"accent": "purple", "spacing": "normal"}})

        with tempfile.TemporaryDirectory() as directory:
            library = SpaceLibrary(Path(directory) / "tools.sqlite")
            with running_server(model, library) as base:
                data = {"message": "Поменяй акцент EvoMind на фиолетовый.",
                        "workspace": {"appearance": {"accent": "blue", "spacing": "normal"}}}
                request = Request(f"{base}/api/chat", json.dumps(data).encode(), {"Content-Type": "application/json"})
                with urlopen(request, timeout=6) as response:
                    answer = [json.loads(line) for line in response][-1]
                self.assertTrue(answer["ok"], answer)
                self.assertEqual(answer["appearance_patch"], {"accent": "purple"})
                data["workspace"]["appearance"]["accent"] = "<script>"
                request = Request(f"{base}/api/chat", json.dumps(data).encode(), {"Content-Type": "application/json"})
                with self.assertRaises(HTTPError) as invalid:
                    urlopen(request, timeout=6)
                self.assertEqual(invalid.exception.code, 400)
                invalid.exception.close()

    def test_local_button_code_is_written_only_for_the_reviewed_revision_and_can_be_undone(self):
        button = {"label": "Мои инструменты", "placement": "header", "action": "open_library"}

        def model(messages, schema):
            if "operation" in schema["anyOf"][0]["properties"]:
                return json.dumps({"operation": "edit_ui"})
            self.assertTrue(all(row["builtin"] for row in json.loads(messages[-1]["content"])["ui_buttons"]))
            return json.dumps({"changes": [{"op": "add", "button": button}]})

        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            source = root / FILENAME
            library = SpaceLibrary(root / "tools.sqlite")
            with running_server(model, library, ui_directory=root) as base:
                def post(path, data):
                    request = Request(f"{base}{path}", json.dumps(data).encode(), {"Content-Type": "application/json"})
                    return urlopen(request, timeout=6)

                with post("/api/chat", {"message": "Добавь кнопку «Мои инструменты».",
                                        "workspace": {"ui_editor": True}}) as response:
                    draft = [json.loads(line) for line in response][-1]["ui_code_proposal"]
                self.assertFalse(source.exists())
                self.assertIn('"action": "open_library"', draft["diff"])
                approval = {key: draft[key] for key in ("revision", "changes", "diff")}
                with self.assertRaises(HTTPError) as mismatch:
                    post("/api/ui-buttons/apply", {**approval, "diff": "fake"})
                self.assertEqual(mismatch.exception.code, 409)
                mismatch.exception.close()
                self.assertFalse(source.exists())
                with post("/api/ui-buttons/apply", approval) as response:
                    state = json.load(response)
                self.assertEqual(state["buttons"], [button])
                self.assertTrue(state["can_undo"])
                self.assertIn('"action": "open_library"', source.read_text(encoding="utf-8"))
                with self.assertRaises(HTTPError) as stale:
                    post("/api/ui-buttons/apply", approval)
                self.assertEqual(stale.exception.code, 409)
                stale.exception.close()
                with post("/api/ui-buttons/undo", {"revision": state["revision"]}) as response:
                    undone = json.load(response)
                self.assertEqual(undone["buttons"], [])
                self.assertFalse(undone["can_undo"])
                with urlopen(f"{base}/api/ui-buttons", timeout=6) as response:
                    self.assertEqual(json.load(response), undone)

    def test_local_library_replacement_proposes_an_icon_and_updates_the_existing_button(self):
        button = {"label": "Мои инструменты", "placement": "header", "action": "open_library"}
        replacement = {**button, "icon": "widgets"}
        changes = [{"op": "update", "id": "custom:1", "patch": {"icon": "widgets"}},
                   {"op": "remove", "id": "open-library"}]

        def model(messages, schema):
            if "operation" in schema["anyOf"][0]["properties"]:
                return json.dumps({"operation": "edit_ui"})
            workspace = json.loads(messages[-1]["content"])
            self.assertIn({**button, "id": "custom:1", "builtin": False}, workspace["ui_buttons"])
            if "review_issue" not in workspace:
                return json.dumps({"changes": [
                    {"op": "update", "id": "custom:1", "patch": {"icon": "widgets", "confirmation": False}}, changes[1],
                ]})
            self.assertIn("Убери поле confirmation", workspace["review_issue"])
            return json.dumps({"changes": changes})

        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            source = root / FILENAME
            before = f'export default {json.dumps({"buttons": [button], "previous": []})};\n'
            source.write_text(before, encoding="utf-8")
            library = SpaceLibrary(root / "tools.sqlite")
            with running_server(model, library, ui_directory=root) as base:
                def post(path, data):
                    request = Request(f"{base}{path}", json.dumps(data).encode(), {"Content-Type": "application/json"})
                    return urlopen(request, timeout=6)

                with post("/api/chat", {"message": "Убери кнопку Инструменты и перенеси иконку в Мои инструменты",
                                        "workspace": {"ui_editor": True, "appearance": {"accent": "blue"}}}) as response:
                    draft = [json.loads(line) for line in response][-1]["ui_code_proposal"]
                self.assertEqual(draft["changes"], changes)
                with post("/api/ui-buttons/preview", {"revision": draft["revision"], "changes": changes}) as response:
                    self.assertEqual(json.load(response)["screen"], {
                        "buttons": [replacement], "overrides": {"open-library": {"hidden": True}}, "layout": DEFAULT_LAYOUT,
                    })
                self.assertEqual(source.read_text(encoding="utf-8"), before)
                with post("/api/ui-buttons/apply", {key: draft[key] for key in ("revision", "changes", "diff")}) as response:
                    state = json.load(response)
                self.assertEqual(state["buttons"], [replacement])
                self.assertEqual(state["overrides"], {"open-library": {"hidden": True}})
                with post("/api/ui-buttons/undo", {"revision": state["revision"]}) as response:
                    undone = json.load(response)
                self.assertEqual(undone["buttons"], [button])
                self.assertEqual(undone["overrides"], {})

    def test_generic_editor_renames_a_builtin_and_removes_a_custom_button_in_one_patch(self):
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            editor = LocalUIButtons(root)
            source = root / FILENAME
            button = {"label": "К началу ввода", "placement": "composer", "action": "focus_composer"}
            initial = {"buttons": [button], "previous": None, "overrides": {"export-chat": {"hidden": True}}}
            source.write_text(f"export default {json.dumps(initial)};\n", encoding="utf-8")
            before = editor.read()
            changes = [{"op": "update", "id": "new-chat", "patch": {"label": "Новый диалог", "icon": "chat_bubble"}},
                       {"op": "remove", "id": "custom:1"}]
            draft = editor.propose_changes(before["revision"], changes)
            self.assertEqual(editor.read(), before)
            after = editor.apply(before["revision"], None, draft["diff"], changes=changes)
            self.assertEqual(after["buttons"], [])
            self.assertEqual(after["overrides"], {
                "export-chat": {"hidden": True}, "new-chat": {"label": "Новый диалог", "icon": "chat_bubble"},
            })
            undone = editor.undo(after["revision"])
            self.assertEqual(undone["buttons"], before["buttons"])
            self.assertEqual(undone["overrides"], before["overrides"])

    def test_history_folder_labels_are_editable_without_changing_row_actions(self):
        with tempfile.TemporaryDirectory() as directory:
            editor = LocalUIButtons(Path(directory))
            row_action = {"label": "Удалить чат", "placement": "history", "action": "trash_chat", "icon": "delete"}
            add = [{"op": "add", "button": row_action}]
            proposal = editor.propose_changes(editor.read()["revision"], add)
            before = editor.apply(proposal["revision"], None, proposal["diff"], changes=add)
            folders = {button["id"]: button["label"] for button in before["inventory"] if button["placement"] == "history_filters"}
            self.assertEqual(folders, {"history-archive": "Архив", "history-trash": "Корзина"})
            changes = [{"op": "update", "id": "history-trash", "patch": {"label": "Удалённые"}}]
            proposal = editor.propose_changes(before["revision"], changes)
            self.assertEqual(proposal["screen"]["overrides"], {"history-trash": {"label": "Удалённые"}})
            self.assertEqual(editor.read(), before)
            after = editor.apply(proposal["revision"], None, proposal["diff"], changes=changes)
            self.assertEqual(after["buttons"], [row_action])
            self.assertEqual(next(button["label"] for button in after["inventory"] if button["id"] == "history-trash"), "Удалённые")
            reverted = editor.undo(after["revision"])
            self.assertEqual(reverted["overrides"], {})

    def test_explicit_library_button_request_goes_to_the_editor_directly(self):
        question = ('Добавь в шапку кнопку «Библиотека расчётов» с иконкой из четырёх плиток. '
                    'Пусть она открывает библиотеку инструментов.')
        workspace = {"ui_buttons": []}

        def unexpected_route(*_):
            self.fail("The explicit button request does not need general routing")

        self.assertEqual(route(question, unexpected_route, {}, [], interactive=True, workspace=workspace),
                         {"operation": "edit_ui"})

        def regular_route(*_):
            return '{"operation":"direct_answer"}'

        combined = question + " Потом перенеси поле ввода наверх."
        self.assertEqual(route(combined, regular_route, {}, [], interactive=True, workspace=workspace),
                         {"operation": "direct_answer"})
        self.assertEqual(route(question, regular_route, {}, [], interactive=True), {"operation": "direct_answer"})

    def test_explicit_add_library_preview_keeps_an_existing_library_button(self):
        question = ('Добавь в шапку кнопку «Библиотека расчётов» с иконкой из четырёх плиток. '
                    'Пусть она открывает библиотеку инструментов.')
        existing = {"label": "Мои инструменты", "placement": "header", "action": "open_library",
                    "icon": "widgets", "replaces": "open-library"}
        addition = {"label": "Библиотека расчётов", "placement": "header", "action": "open_library", "icon": "widgets"}
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            editor = LocalUIButtons(root)
            source = root / FILENAME
            before = f'export default {json.dumps({"buttons": [existing], "previous": []})};\n'
            source.write_text(before, encoding="utf-8")
            library = SpaceLibrary(root / "tools.sqlite")
            with running_server(None, library, ui_directory=root, tools_only=True) as base:
                data = {"message": question, "workspace": {"ui_editor": True}}
                request = Request(base + "/api/chat", json.dumps(data).encode(), {"Content-Type": "application/json"})
                with urlopen(request, timeout=6) as response:
                    answer = [json.loads(line) for line in response][-1]
                self.assertTrue(answer["ok"], answer)
                proposal = answer["ui_code_proposal"]
                self.assertEqual(proposal["changes"], [{"op": "add", "button": addition}])
                self.assertEqual(proposal["screen"]["buttons"], [existing, addition])
                self.assertEqual(editor.read()["buttons"], [existing])
                self.assertEqual(source.read_text(encoding="utf-8"), before)

    def test_history_trash_button_request_previews_a_row_action_before_applying(self):
        question = "в левом сайдбаре добавь кнопку удалить чат в иконку каждого чата"
        button = {"label": "Удалить чат", "placement": "history", "action": "trash_chat", "icon": "delete"}
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            source = root / FILENAME
            library = SpaceLibrary(root / "tools.sqlite")
            with running_server(None, library, ui_directory=root, tools_only=True) as base:
                def post(path, data):
                    request = Request(f"{base}{path}", json.dumps(data).encode(), {"Content-Type": "application/json"})
                    return urlopen(request, timeout=6)

                with post("/api/chat", {"message": question, "workspace": {"ui_editor": True}}) as response:
                    answer = [json.loads(line) for line in response][-1]
                self.assertTrue(answer["ok"], answer)
                draft = answer["ui_code_proposal"]
                self.assertEqual(draft["changes"], [{"op": "add", "button": button}])
                edit = {key: draft[key] for key in ("revision", "changes")}
                with post("/api/ui-buttons/preview", edit) as response:
                    self.assertEqual(json.load(response)["screen"]["buttons"], [button])
                self.assertFalse(source.exists())
                with post("/api/ui-buttons/apply", {**edit, "diff": draft["diff"]}) as response:
                    self.assertEqual(json.load(response)["buttons"], [button])
                self.assertIn('"action": "trash_chat"', source.read_text(encoding="utf-8"))
                with post("/api/chat", {"message": question, "workspace": {"ui_editor": True}}) as response:
                    repeated = [json.loads(line) for line in response][-1]
                self.assertIn("уже есть", repeated["text"])
                self.assertNotIn("ui_code_proposal", repeated)

    def test_editor_replans_a_no_op_and_updates_existing_chat_trash_confirmation(self):
        button = {"label": "Удалить чат", "placement": "history", "action": "trash_chat", "icon": "delete"}
        confirmation = {"title": "Переместить «{chat}»?", "confirm_label": "Да, в корзину", "accent": "purple"}
        changes = [{"op": "update", "id": "custom:1", "patch": {"confirmation": confirmation}}]
        question = "Перед удалением чата спроси «Переместить его в корзину?» и сделай подтверждение фиолетовым."
        attempts = []

        class Model:
            def __call__(self, messages, schema):
                return '{"operation":"edit_ui"}'

            def plan_ui(self, messages, schema):
                context = json.loads(messages[-1]["content"])
                attempts.append(context)
                if len(attempts) == 1:
                    return json.dumps({"changes": [{"op": "update", "id": "custom:1", "patch": {"label": button["label"]}}]})
                return json.dumps({"changes": changes})

        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            source = root / FILENAME
            before = f'export default {json.dumps({"buttons": [button], "previous": []})};\n'
            source.write_text(before, encoding="utf-8")
            library = SpaceLibrary(root / "tools.sqlite")
            with running_server(Model(), library, ui_directory=root) as base:
                def post(path, data):
                    request = Request(f"{base}{path}", json.dumps(data).encode(), {"Content-Type": "application/json"})
                    return urlopen(request, timeout=6)

                with post("/api/chat", {"message": question, "workspace": {"ui_editor": True}}) as response:
                    answer = [json.loads(line) for line in response][-1]
                self.assertTrue(answer["ok"], answer)
                self.assertEqual(len(attempts), 2)
                self.assertIn("Эта правка уже применена.", attempts[1]["review_issue"])
                draft = answer["ui_code_proposal"]
                self.assertEqual(draft["changes"], changes)
                edit = {key: draft[key] for key in ("revision", "changes")}
                with post("/api/ui-buttons/preview", edit) as response:
                    self.assertEqual(json.load(response)["screen"]["buttons"], [{**button, "confirmation": confirmation}])
                self.assertEqual(source.read_text(encoding="utf-8"), before)
                with post("/api/ui-buttons/apply", {**edit, "diff": draft["diff"]}) as response:
                    state = json.load(response)
                with post("/api/ui-buttons/undo", {"revision": state["revision"]}) as response:
                    self.assertEqual(json.load(response)["buttons"], [button])

    def test_incomplete_button_plan_is_replanned_before_preview(self):
        inventory = [{"id": "new-chat", "builtin": True, "label": "Новый чат"},
                     {"id": "export-chat", "builtin": True, "label": "Скачать чат"}]
        changes = [{"op": "update", "id": "new-chat", "patch": {"label": "Новый диалог"}},
                   {"op": "remove", "id": "export-chat"}]

        attempts = []

        class Model:
            def __call__(self, messages, schema):
                attempts.append(json.loads(messages[-1]["content"]))
                return json.dumps({"changes": changes if len(attempts) == 5 else changes[:1]})

            def review_chain(self, messages, schema):
                return json.dumps({"requested_count": 2, "verdict": "complete"})

        self.assertEqual(plan_ui_edits(Model(), "Переименуй Новый чат и убери Скачать чат", inventory), changes)
        self.assertEqual(len(attempts), 5)
        self.assertTrue(all("review_issue" in attempt for attempt in attempts[1:]))

    def test_editor_previews_mixed_layout_moves_and_new_blocks_with_undo(self):
        block = {"type": "quick_prompts", "title": "Быстрые запросы", "placement": "sidebar_top",
                 "prompts": [{"label": "Мои инструменты", "prompt": "Покажи мои инструменты"}]}
        changes = [{"op": "move_block", "id": "sidebar", "placement": "right"}, {"op": "add_block", "block": block}]

        def model(messages, schema):
            if "operation" in schema["anyOf"][0]["properties"]:
                return json.dumps({"operation": "edit_ui"})
            prompt = json.loads(messages[-1]["content"])
            self.assertIn({"id": "sidebar", "label": "Сайдбар с историей чатов", "builtin": True, "placement": "left"},
                          prompt["ui_layout"])
            return json.dumps({"changes": changes})

        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            library = SpaceLibrary(root / "tools.sqlite")
            with running_server(model, library, ui_directory=root) as base:
                def post(path, data):
                    request = Request(f"{base}{path}", json.dumps(data).encode(), {"Content-Type": "application/json"})
                    return urlopen(request, timeout=6)

                with post("/api/chat", {"message": "Перенеси сайдбар вправо и добавь быстрые запросы над историей.",
                                        "workspace": {"ui_editor": True}}) as response:
                    draft = [json.loads(line) for line in response][-1]["ui_code_proposal"]
                self.assertEqual(draft["changes"], changes)
                self.assertEqual(draft["screen"]["layout"], {"sidebar": "right", "composer": "bottom", "blocks": [block]})
                self.assertFalse((root / FILENAME).exists())
                with post("/api/ui-buttons/apply", {key: draft[key] for key in ("revision", "changes", "diff")}) as response:
                    saved = json.load(response)
                moved = [{"op": "move_block", "id": "composer", "placement": "top"},
                         {"op": "move_block", "id": "block:1", "placement": "chat_top"}]
                with post("/api/ui-buttons/preview", {"revision": saved["revision"], "changes": moved}) as response:
                    preview = json.load(response)
                self.assertEqual(preview["screen"]["layout"], {
                    "sidebar": "right", "composer": "top", "blocks": [{**block, "placement": "chat_top"}],
                })
                with post("/api/ui-buttons/undo", {"revision": saved["revision"]}) as response:
                    self.assertEqual(json.load(response)["layout"], DEFAULT_LAYOUT)

    def test_widget_code_is_generated_checked_and_only_written_after_preview(self):
        block = {"type": "widget", "title": "Счётчик", "placement": "chat_top"}
        code = {"html": "<button data-action='next'>+1</button><output data-bind='n'></output>",
                "css": "button { color: dodgerblue }",
                "js": "function update(action, values, state) { return {n: (state.n || 0) + (action === 'next')}; }"}
        attempts = []

        class Model:
            def __call__(self, messages, schema):
                return json.dumps({"changes": [{"op": "add_block", "block": block}]})

            def write_widget(self, messages, schema):
                attempts.append(messages[-1]["content"])
                source = code if len(attempts) == 5 else {**code, "js": ""}
                return json.dumps(source)

        changes = plan_ui_edits(Model(), "Сделай счётчик", [], [])
        self.assertEqual(changes[0]["block"], {**block, **code})
        self.assertEqual(len(attempts), 5)
        self.assertTrue(all("Исправь исходники" in attempt for attempt in attempts[1:]))
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            editor = LocalUIButtons(root)
            before = editor.read()
            proposal = editor.propose_changes(before["revision"], changes)
            self.assertFalse((root / FILENAME).exists())
            saved = editor.apply(before["revision"], None, proposal["diff"], changes=changes)
            self.assertEqual(LocalUIButtons(root).read()["layout"]["blocks"], [{**block, **code}])
            self.assertEqual(editor.undo(saved["revision"])["layout"], before["layout"])

    def test_explicit_widget_request_repairs_a_plan_that_only_adds_a_button(self):
        question = "Добавь над перепиской виджет «Цель». Сделай зелёную шкалу."
        block = {"type": "widget", "title": "Цель", "placement": "chat_top"}
        source = {"html": '<progress max="100" data-bind="amount"></progress>', "css": "progress { width: 100%; }",
                  "js": "function update() { return { amount: 0 }; }"}
        attempts = []

        class Model:
            def __call__(self, messages, schema):
                request = json.loads(messages[-1]["content"])
                attempts.append(request)
                if len(attempts) == 1:
                    return json.dumps({"changes": [{"op": "add", "button": {
                        "label": "Цель", "placement": "answer", "action": "focus_composer"}}]})
                return json.dumps({"changes": [{"op": "add_block", "block": block}]})

            def write_widget(self, messages, schema):
                return json.dumps({**source, "js": "return { amount: 0 };"})

            def review_chain(self, messages, schema):
                assert "js" in json.loads(messages[-1]["content"])["changes"][0]["block"]
                return '{"verdict":"missing","requested_count":1}'

        built = {**block, **source, "js": "function update(action, values, state) {\nreturn { amount: 0 };\n}"}
        self.assertEqual(plan_ui_edits(Model(), question, [], []), [{"op": "add_block", "block": built}])
        self.assertIn("Запрошен новый виджет", attempts[1]["review_issue"])

    def test_local_ui_cycle_repairs_a_browser_failure_before_preview_or_commit(self):
        original = "Добавь над перепиской виджет “Цель — 20\u202f000 ₸"
        block = {"type": "widget", "title": "Цель — 20\u202f000 ₸", "placement": "chat_top"}
        source = {"html": '<button data-action="start">Начать</button>', "css": "button { color: white; }",
                  "js": "function update(action, values, state) { return {}; }"}
        failure = "Действие start. Обработчик вернул некорректное число."

        class Model:
            def __init__(self, success_at):
                self.success_at = success_at
                self.repairs = []

            def __call__(self, messages, schema):
                return '{"operation":"edit_ui"}'

            def plan_ui(self, messages, schema):
                return json.dumps({"changes": [{"op": "add_block", "block": block}]})

            def review_chain(self, messages, schema):
                changes = json.loads(messages[-1]["content"])["changes"]
                assert "js" in changes[0]["block"]
                return '{"verdict":"missing","requested_count":1}'

            def write_widget(self, messages, schema):
                context = json.loads(messages[1]["content"])
                if "browser_error" in context:
                    self.repairs.append(context["browser_error"])
                attempt = len(self.repairs) + 1
                if attempt == self.success_at:
                    return json.dumps(source)
                broken = "function update(action) { return { count: action === 'start' ? NaN : 0 }; }"
                return json.dumps({**source, "js": f"{broken} // candidate {attempt}"})

        for autonomous, success_at in ((False, 2), (True, 5), (True, None)):
            with self.subTest(autonomous=autonomous, success_at=success_at), tempfile.TemporaryDirectory() as directory:
                root = Path(directory)
                output = root / FILENAME
                library = SpaceLibrary(root / "tools.sqlite")
                model = Model(success_at)
                with running_server(model, library, ui_directory=root) as base:
                    def post(path, payload):
                        request = Request(f"{base}{path}", json.dumps(payload).encode(), {"Content-Type": "application/json"})
                        return urlopen(request, timeout=6)

                    feedback_path = "/api/chat/ui-check"
                    request_id = "ui-cycle"
                    request = {"message": original, "request_id": request_id,
                               "workspace": {"ui_editor": True, "ui_checks": True, "ui_auto": autonomous}}
                    with post("/api/chat", request) as response:
                        events = []
                        for line in response:
                            frame = json.loads(line)
                            events.append(frame)
                            if frame["type"] != "ui_check":
                                continue
                            self.assertFalse(output.exists())
                            if frame["number"] == success_at:
                                self.assertEqual(frame["widgets"][0]["block"]["js"], source["js"])
                                observed = None
                            else:
                                self.assertIn("NaN", frame["widgets"][0]["block"]["js"])
                                observed = {"index": 0, "reason": failure}
                            with post(feedback_path, {"request_id": request_id, "number": frame["number"],
                                                      "failure": observed}) as accepted:
                                self.assertEqual(accepted.status, 202)
                    check_count = success_at or 5
                    self.assertEqual([event["number"] for event in events if event["type"] == "ui_check"],
                                     list(range(1, check_count + 1)))
                    self.assertEqual(model.repairs, [failure] * (check_count - 1))
                    if success_at is None:
                        self.assertFalse(events[-1]["ok"], events[-1])
                        self.assertIn("После 5 проверок", events[-1]["text"])
                        self.assertIn(failure, events[-1]["text"])
                        self.assertFalse(output.exists())
                        continue
                    self.assertTrue(events[-1]["ok"], events[-1])
                    self.assertEqual(output.exists(), autonomous)
                    self.assertEqual(events[-1].get("ui_applied", False), autonomous)
                    if autonomous:
                        editor = LocalUIButtons(root)
                        state = editor.read()
                        self.assertEqual(state["layout"]["blocks"], [{**block, **source}])
                        self.assertEqual(editor.undo(state["revision"])["layout"]["blocks"], [])
                    else:
                        self.assertEqual(events[-1]["ui_code_proposal"]["changes"], [{"op": "add_block", "block": {**block, **source}}])

    def test_followup_revises_latest_preview_in_place_and_preserves_sibling_edits(self):
        block = {"type": "widget", "placement": "chat_bottom", "title": "Конвертер",
                 "html": "<input name='input'><output data-bind='answer'></output>",
                 "css": "output {color: white}", "js": "function update() { return {answer: 0} }"}
        note = {"op": "add_block", "block": {"type": "note", "placement": "sidebar_top", "title": "План", "text": "A"}}
        addition = {"html": "<input name='extra' data-action='reverse'><output data-bind='back'></output>",
                    "css": "[name=extra] {width: 6em}",
                    "js": "function update(a, v, s) {return {back:Number(v.extra)/60}}"}
        inputs = []

        class Model:
            def __call__(self, messages, schema):
                raise AssertionError("Revisions must not fall back to creating an additional widget")

            def route(self, messages, schema):
                request = json.loads(messages[-1]["content"])
                card, = request["widgets"]
                mode = "extend" if request["question"] == "Добавь обратный перевод" else "edit"
                return json.dumps({"target": mode + ":" + card["id"]})

            def write_widget(self, messages, schema):
                current = json.loads(messages[-1]["content"])["block"]
                inputs.append(current)
                if json.loads(messages[-1]["content"])["question"] == "Добавь обратный перевод":
                    return json.dumps(addition)
                return json.dumps({key: current[key] + (" /* edited */" if key == "css" else "")
                                   for key in ("html", "css", "js")})

        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            revision = LocalUIButtons(root).read()["revision"]
            changes = [note, {"op": "add_block", "block": block}]
            with running_server(Model(), SpaceLibrary(root / "tools.sqlite"), ui_directory=root) as base:
                def post(path, body):
                    req = Request(base + path, json.dumps(body).encode(), {"Content-Type": "application/json"})
                    return urlopen(req, timeout=8)

                def revise(message):
                    workspace = {"ui_editor": True, "widget_preview": {"revision": revision, "changes": changes}}
                    with post("/api/chat", {"message": message, "workspace": workspace}) as response:
                        return [json.loads(line) for line in response][-1]

                for message in ("Добавь обратный перевод", "Сделай вывод крупнее"):
                    old_block = changes[1]["block"]
                    result = revise(message)
                    self.assertTrue(result["ok"], result["text"])
                    proposal = result["ui_code_proposal"]
                    changes = proposal["changes"]
                    self.assertEqual(inputs[-1], old_block)
                    self.assertEqual(changes[0], note)
                    revised = changes[1]["block"]
                    if len(inputs) == 1:
                        self.assertEqual(revised, {**block, "extensions": [addition]})
                    else:
                        self.assertEqual(revised, {**old_block, "css": old_block["css"] + " /* edited */"})
                    self.assertEqual(len(proposal["screen"]["layout"]["blocks"]), 2)
                    self.assertFalse((root / FILENAME).exists())
                with post("/api/ui-buttons/apply", {key: proposal[key] for key in ("revision", "changes", "diff")}) as response:
                    saved = json.load(response)
                self.assertEqual(saved["layout"]["blocks"], [note["block"], changes[1]["block"]])
                self.assertFalse(revise("Измени цвет")["ok"])
                self.assertEqual(len(inputs), 2)

    def test_an_open_widget_allows_normal_routing_for_an_unrelated_message(self):
        widget = {"type": "widget", "title": "Черновик", "placement": "chat_top", "html": "<div>A</div>"}
        workspace = {"widget_preview": {"changes": [{"op": "add_block", "block": widget}]}}
        class Model:
            def route(self, messages, schema):
                return '{"target":"other"}'

            def __call__(self, messages, schema):
                return '{"operation":"unsupported"}'

        selected = route("Объясни, чем отличаются списки и словари", Model(), {}, [], workspace=workspace)
        self.assertEqual(selected, {"operation": "unsupported"})

    def test_named_tool_binds_the_typed_previous_result_without_rewriting_it(self):
        literal = "  XII\n "
        first_question = "Верни текст с пробелами."
        text = {"type": "string"}
        integer = {"type": "integer"}
        text_input = {"type": "object", "properties": {"text": text}, "required": ["text"],
                      "additionalProperties": False}
        record_input = {"type": "object", "properties": {"text": text, "count": integer},
                        "required": ["text", "count"], "additionalProperties": False}

        def model(messages, schema):
            self.assertEqual(messages[-1]["content"], first_question)
            return json.dumps({"operation": "tool_call", "tool_id": "t_echo", "version": 1,
                               "arguments": {"text": literal}})

        with tempfile.TemporaryDirectory() as directory:
            library = SpaceLibrary(Path(directory) / "tools.sqlite")
            saved = Library(library.path)
            for name, inputs, output, expression in (
                ("echo", text_input, text, "arguments['text']"),
                ("inspect", text_input, record_input, "{'text': arguments['text'], 'count': len(arguments['text'])}"),
                ("read_count", record_input, integer, "arguments['count']"),
            ):
                saved.save(name, {"tool_id": f"t_{name}", "version": 1, "name": name, "description": name,
                                  "input_schema": inputs, "output_schema": output,
                                  "source": f"def run(arguments):\n    return {expression}"})

            with running_server(model, library) as base:
                def chat(message, previous=None):
                    data = {"message": message}
                    if previous is not None:
                        data["previous_turn"] = previous
                    request = Request(f"{base}/api/chat", json.dumps(data).encode(), {"Content-Type": "application/json"})
                    with urlopen(request, timeout=6) as response:
                        return [json.loads(line) for line in response][-1]

                first = chat(first_question)
                self.assertEqual(json.loads(first["result_json"]), literal)
                question = "Примени инструмент «inspect» к результату предыдущего ответа."
                second = chat(question, {"question": first_question, "answer": first["text"], "result": first["result_json"]})
                self.assertEqual(json.loads(second["result_json"]), {"text": literal, "count": len(literal)})
                previous = {"question": question, "answer": second["text"], "result": second["result_json"]}
                third = chat("Примени инструмент read_count к результату предыдущего хода.", previous)
                self.assertEqual(third["numeric_result"], str(len(literal)))
                invalid = chat(question, previous)
                self.assertFalse(invalid["ok"])
                self.assertIn("другой тип или набор", invalid["text"])

                earlier = {**previous, "turn": 2, "earlier": [
                    {"turn": 1, "question": first_question, "answer": first["text"], "result": first["result_json"]},
                ]}
                for reference in ("ответа №1", "первого хода"):
                    selected = chat(f"Примени инструмент inspect к результату {reference}.", earlier)
                    self.assertEqual(selected["result_json"], second["result_json"])
                missing = chat("Примени инструмент inspect к результату ответа №9.", earlier)
                self.assertIn("ответа №9", missing["text"])
                self.assertNotIn("result_json", missing)
                after_number = {"turn": 3, "question": "Верни размер.", "answer": third["text"],
                                "result": third["numeric_result"], "earlier": [{"turn": 2, **previous}]}
                for field in ('«text» из результата', '"text" результата', "text"):
                    projection = chat(f"Примени инструмент echo к полю {field} ответа №2.", after_number)
                    self.assertEqual(json.loads(projection["result_json"]), literal)
                absent = chat("Примени инструмент echo к полю letters предыдущего ответа.", earlier)
                self.assertFalse(absent["ok"])
                self.assertIn("letters", absent["text"])
                self.assertIn("«text», «count»", absent["text"])

    def test_explicit_named_tool_runs_the_original_json_without_model_rewriting(self):
        def model(*_):
            self.fail("An exact tool name and explicit JSON identify the operation and its arguments.")

        with tempfile.TemporaryDirectory() as directory:
            library = SpaceLibrary(Path(directory) / "tools.sqlite")
            text = {"type": "string"}
            save = Library(library.path).save
            echo = {
                "tool_id": "t_echo", "version": 2, "name": "echo", "description": "Вернуть текст",
                "input_schema": {"type": "object", "properties": {"text": text}, "required": ["text"],
                                 "additionalProperties": False},
                "output_schema": text, "source": "def run(arguments):\n    return arguments['text']",
            }
            save("echo", echo)
            save("echo_v1", {**echo, "version": 1, "source": "def run(arguments):\n    return arguments['text'].upper()"})

            with running_server(model, library) as base:
                def chat(message, **context):
                    request = Request(f"{base}/api/chat", json.dumps({"message": message, **context}).encode(),
                                      {"Content-Type": "application/json"})
                    with urlopen(request, timeout=6) as response:
                        return [json.loads(line) for line in response][-1]

                literal = '  один\nдва  '
                arguments = json.dumps({"text": literal}, ensure_ascii=False)
                result = chat(f"Примени инструмент «echo», версия 2, к {arguments}.")
                self.assertEqual(json.loads(result["result_json"]), literal)
                self.assertEqual(result["tool_refs"][0]["version"], 2)
                earlier = chat('Вызови инструмент t_echo v1 с аргументами {"text":"ab"}.')
                self.assertEqual(json.loads(earlier["result_json"]), "AB")
                direct = chat("Примени инструмент echo v2 к результату предыдущего ответа.",
                              previous_turn={"question": "Верни текст.", "answer": earlier["text"], "result": '"AB"'})
                self.assertEqual(direct["tool_refs"][0]["version"], 2)
                product = chat('Вызови инструмент math:multiply с аргументами {"a":9007199254740993,"b":2}.')
                self.assertEqual(product["numeric_result"], "18014398509481986")
                ambiguous = chat(f"Примени инструмент echo к {arguments}.")
                self.assertIn("Укажи ID и версию", ambiguous["text"])
                absent = chat(f"Примени инструмент echo v9 к {arguments}.")
                self.assertIn("Доступные версии — 1, 2", absent["text"])
                self.assertFalse(chat('Примени инструмент echo v2 к {"text":"a","text":"b"}.')["ok"])
                self.assertFalse(chat('Примени инструмент echo v2 к {"text":4}.')["ok"])

    def test_local_context_can_reference_a_number_in_an_earlier_answer(self):
        question = "Утрой результат первого ответа."
        numbered = "Утрой результат ответа №1."
        previous = {"turn": 2, "question": "Ответь одним словом.", "answer": "готово",
                    "earlier": [{"turn": 1, "question": "Умножь 13 на 4.", "answer": "Результат — 52.",
                                 "result": "52"}]}

        def model(messages, schema):
            prompt = messages[-1]["content"]
            if prompt == question:
                if "operation" in schema["anyOf"][0]["properties"]:
                    return '{"operation":"direct_answer"}'
                return '{"action":"ANSWER","text":"Какое число утроить?"}'
            selected = json.loads(prompt)
            self.assertIn(selected["question"], (question, numbered))
            self.assertEqual(set(selected), {"question", "referenced_result", "turn"})
            self.assertEqual(selected["turn"], 1)
            self.assertEqual(selected["referenced_result"], 52)
            self.assertEqual(list(schema["properties"]), ["tool_id"])
            return '{"tool_id":"math:multiply"}'

        with tempfile.TemporaryDirectory() as directory:
            library = SpaceLibrary(Path(directory) / "tools.sqlite")
            with running_server(model, library) as base:
                def send(**data):
                    request = Request(base + "/api/chat", json.dumps(data).encode(), {"Content-Type": "application/json"})
                    with urlopen(request, timeout=6) as response:
                        return [json.loads(line) for line in response][-1]

                self.assertEqual(send(message=question, previous_turn=previous)["numeric_result"], "156")
                self.assertEqual(send(message=numbered, previous_turn=previous)["numeric_result"], "156")
                missing = send(message="Утрой результат ответа №9.", previous_turn=previous)
                self.assertIn("ответа №9", missing["text"])
                self.assertNotIn("numeric_result", missing)
                self.assertEqual(send(message=question)["text"], "Какое число утроить?")
                with self.assertRaises(HTTPError) as invalid:
                    send(message=question, previous_turn={**previous, "earlier": previous["earlier"] * 3})
                with invalid.exception as response:
                    self.assertEqual(response.code, 400)
