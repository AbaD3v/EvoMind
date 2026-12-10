import ast
import base64
import gzip
import io
import json
import tempfile
import unittest
from contextlib import redirect_stdout
from pathlib import Path

from jsonschema import Draft202012Validator
from pydantic_monty import Monty

from evomind.agent import Contract, Library, same_json_value, solve
from evomind.answer import chat_answer
from evomind.catalog import ABSOLUTE, CASES, OPERATIONS, SQUARES, run_catalog
from evomind.demo import CONTRACT, REQUESTS, run_demo
from evomind.library_view import VIEW_CONTRACT, VIEW_INSTRUCTIONS
from evomind.planner import VERIFICATION, plan_tool
from evomind.protocol import compact
from evomind.references import integer_references


WRONG = "def run(arguments):\n    return 0"
WEIGHTED = """def run(arguments):
    lots = arguments["lots"]
    return sum(lot["price"] * lot["quantity"] for lot in lots) / sum(lot["quantity"] for lot in lots)
"""
SQUARES_CODE = "def run(arguments):\n    return sum(n * n for n in arguments['values'])"
ABSOLUTE_CODE = "def run(arguments):\n    return sum(abs(n) for n in arguments['values'])"
FIBONACCI_CODE = """def run(arguments):
    a, b = 0, 1
    for _ in range(arguments["n"]):
        a, b = b, a + b
    return a
"""
LONGEST_WORD_CODE = """def run(arguments):
    words = arguments["text"].split()
    return max(words, key=len) if words else ""
"""
LONGEST_WORD_REFERENCE = """def run(arguments):
    best = ""
    for word in arguments["text"].split():
        if len(word) > len(best):
            best = word
    return best
"""


class CycleTests(unittest.TestCase):
    def test_kaggle_cell_contains_current_runtime_sources(self):
        root = Path(__file__).resolve().parents[1]
        cell = root / "notebooks" / "kaggle_evomind_cycle_cell.py"
        assignments = ast.parse(cell.read_text(encoding="utf-8")).body
        bundle = next(node.value for node in assignments if isinstance(node, ast.Assign)
                      and isinstance(node.targets[0], ast.Name) and node.targets[0].id == "bundle")
        packed = gzip.decompress(base64.b64decode(ast.literal_eval(bundle)))
        sources = json.loads(packed)
        expected = [*sorted((root / "evomind").glob("*.py")), root / "data" / "pilot" / "system.txt"]
        self.assertEqual(sources, {p.relative_to(root).as_posix(): p.read_text(encoding="utf-8") for p in expected})

    def generator(self, repairs, *, wrong_arguments=False):
        def decide(messages, schema):
            props = schema.get("anyOf", [schema])[0]["properties"]
            action = props["action"]["const"]
            decision = {"action": action}
            if action == "SEARCH_TOOL":
                decision["query"] = "средневзвешенная цена по партиям"
            elif action == "CREATE_TOOL":
                decision.update(name="test_weighted_mean", description="Считает цену по партиям", source=WRONG)
                for field in ("input_schema", "output_schema"):
                    decision[field] = props[field]["const"]
            elif action in ("REPAIR_TOOL", "EXECUTE_TOOL"):
                for field in ("tool_id", "version"):
                    decision[field] = props[field]["const"]
                if action == "REPAIR_TOOL":
                    feedback = json.loads(messages[-1]["content"])
                    self.assertEqual(feedback["status"], "tests_failed")
                    self.assertTrue(feedback["tests"]["counterexample"])
                    decision["source"] = repairs
                else:
                    index = 0 if messages[1]["content"] == REQUESTS[0][0] else 1
                    decision["arguments"] = REQUESTS[1 - index if wrong_arguments else index][1]
            return compact(decision)
        return decide

    def test_repair_then_reuse_same_record_from_sqlite(self):
        with tempfile.TemporaryDirectory() as directory, redirect_stdout(io.StringIO()):
            path = Path(directory)
            trace = run_demo(self.generator(WEIGHTED), path)
            self.assertEqual(trace["status"], "passed")
            self.assertTrue(trace["reused"])
            first, second = trace["requests"]
            record = Library(path / "tools.sqlite").find(first["tool_id"])
            self.assertEqual([first["result"], second["result"]], [80, 49])
            self.assertEqual({first["tool_id"], second["tool_id"]}, {record["tool_id"]})
            self.assertEqual([first["version"], second["version"], record["version"]], [2, 2, 2])
            actions = [e["action"] for e in second["events"] if e["actor"] == "model"]
            self.assertEqual(actions, ["SEARCH_TOOL", "EXECUTE_TOOL"])
            self.assertTrue(all(c["passed"] for c in record["checks"]))

    def test_failed_tool_or_wrong_request_data_cannot_be_saved(self):
        for source, bad_args in ((WRONG, False), (WEIGHTED, True)):
            with self.subTest(bad_args=bad_args):
                with tempfile.TemporaryDirectory() as tmp, redirect_stdout(io.StringIO()):
                    path = Path(tmp)
                    with self.assertRaises((RuntimeError, ValueError)):
                        run_demo(self.generator(source, wrong_arguments=bad_args), path)
                    self.assertFalse(Library(path / "tools.sqlite").search("средняя цена", CONTRACT))
                    trace = json.loads((path / "trace.json").read_text(encoding="utf-8"))
                    self.assertEqual(trace["status"], "failed")
                    if not bad_args:
                        self.assertIn("После ремонта прошло 0/4", trace["error"])
                        self.assertIn("ожидалось 25, получено 0", trace["error"])

    def test_json_boolean_results_are_repaired_before_saving_a_tool(self):
        input_schema = {"type": "object", "properties": {"value": {"type": "integer"}}, "required": ["value"]}
        output_schema = {"type": "object"}
        contract = Contract("json_parity", input_schema, output_schema,
                            (({"value": 2}, {"success": True}), ({"value": 3}, {"success": False})),
                            runtime_arguments=True)
        wrong = "def run(arguments):\n    return {'success': int(arguments['value'] % 2 == 0)}"
        correct = "def run(arguments):\n    return {'success': arguments['value'] % 2 == 0}"

        def generate(messages, schema):
            fields = schema["properties"]
            action = fields["action"]["const"]
            if action == "SEARCH_TOOL":
                return '{"action":"SEARCH_TOOL","query":"чётность в JSON"}'
            if action == "CREATE_TOOL":
                return compact({"action": action, "name": "parity", "description": "Чётность числа",
                                "input_schema": input_schema, "output_schema": output_schema, "source": wrong})
            self.assertEqual(action, "REPAIR_TOOL")
            failure = json.loads(messages[-1]["content"])["tests"]["counterexample"]
            self.assertIs(failure["expected"]["success"], True)
            self.assertIs(type(failure["actual"]["success"]), int)
            return compact({"action": action, "tool_id": fields["tool_id"]["const"],
                            "version": fields["version"]["const"], "source": correct})

        with tempfile.TemporaryDirectory() as directory, Monty(max_processes=1, request_timeout=5) as pool:
            library = Library(Path(directory) / "tools.sqlite")
            outcome = solve("Верни JSON-отчёт о чётности 4.", {"value": 4}, {"success": True}, contract=contract,
                            library=library, pool=pool, generate=generate, system="", events=[])
            record = library.find_version(outcome["tool_id"], outcome["version"])
        self.assertEqual(outcome["version"], 2)
        self.assertIs(outcome["result"]["success"], True)
        self.assertTrue(all(type(case["actual"]["success"]) is bool for case in record["checks"]))
        self.assertTrue(same_json_value({"value": 1}, {"value": 1.0}))

    def test_catalog_reuses_legacy_tool_and_distinguishes_identical_schemas(self):
        requests = {question: (operation, args) for operation, question, args, _ in CASES}
        searches = {"weighted_unit_price": "weighted average price",
                    "sum_squares": "sum squares сумма квадратов",
                    "sum_absolute": "sum absolute values сумма модулей"}
        sources = {"sum_squares": SQUARES_CODE, "sum_absolute": ABSOLUTE_CODE}

        def decide(messages, schema):
            operation, args = requests[messages[1]["content"]]
            choices = {branch["properties"].get("action", {}).get("const"): branch["properties"]
                       for branch in schema.get("anyOf", [schema])}
            if None in choices:
                return compact({"operation": operation, "arguments": args})
            if "SEARCH_TOOL" in choices:
                return compact({"action": "SEARCH_TOOL", "query": searches[operation]})
            if "EXECUTE_TOOL" in choices:
                # At the first request for absolute values the only compatible shape
                # belongs to squares. Offer it deliberately to exercise the protection.
                branches = schema.get("anyOf", [schema])
                invoke = next(b["properties"] for b in branches
                              if b["properties"]["action"]["const"] == "EXECUTE_TOOL")
                return compact({"action": "EXECUTE_TOOL", "tool_id": invoke["tool_id"]["const"],
                                "version": invoke["version"]["const"], "arguments": args})
            create = choices["CREATE_TOOL"]
            return compact({"action": "CREATE_TOOL", "name": operation, "description": searches[operation],
                            "input_schema": create["input_schema"]["const"],
                            "output_schema": create["output_schema"]["const"], "source": sources[operation]})

        with tempfile.TemporaryDirectory() as directory, redirect_stdout(io.StringIO()):
            path = Path(directory)
            legacy = path / "legacy.sqlite"
            Library(legacy).save(CONTRACT.operation, {
                "tool_id": "t_previous", "version": 1, "name": "weighted_average_price",
                "description": searches["weighted_unit_price"], "input_schema": CONTRACT.input_schema,
                "output_schema": CONTRACT.output_schema, "source": WEIGHTED,
            })
            active = path / "tools.sqlite"
            library = Library(active)
            library.seed(legacy)
            report = run_catalog(decide, path, active)
            self.assertEqual(report["status"], "passed")
            requests = report["requests"]
            self.assertEqual([r["result"] for r in requests], [50, 30, 8, 25, 9, 29])
            self.assertEqual([r["created"] for r in requests], [False, True, True, False, False, False])
            self.assertEqual(requests[0]["tool_id"], "t_previous")
            self.assertEqual(requests[1]["tool_id"], requests[3]["tool_id"])
            self.assertEqual(requests[2]["tool_id"], requests[4]["tool_id"])
            self.assertTrue(any(e.get("status") == "tests_failed" for e in requests[2]["events"]))
            self.assertEqual(library.search(searches["sum_absolute"], ABSOLUTE)[0]["name"], "sum_absolute")
            self.assertEqual(library.search(searches["sum_squares"], SQUARES)[0]["name"], "sum_squares")

    def test_unregistered_question_can_receive_a_direct_answer_without_using_the_library(self):
        with tempfile.TemporaryDirectory() as directory, redirect_stdout(io.StringIO()):
            path = Path(directory)
            db = path / "tools.sqlite"
            replies = iter(['{"operation":"unsupported"}', '{"action":"ANSWER","text":"Яблоко — apple."}',
                            '{"operation":"unsupported"}'])
            report = run_catalog(lambda *_: next(replies), path, db, [
                "Выбери слово по-русски и переведи его", "Создай и сохрани инструмент для перевода слов",
            ])
            first, second = report["requests"]
            self.assertEqual(first["status"], "answered_directly")
            self.assertIn("apple", first["answer"])
            self.assertEqual([event["action"] for event in first["events"]], ["ROUTE_TASK", "ANSWER"])
            self.assertEqual(second["status"], "verification_rejected")
            self.assertEqual([event["action"] for event in second["events"]], ["ROUTE_TASK"])
            self.assertFalse(db.exists())

    def test_conversation_route_skips_tool_planning_and_verification(self):
        replies = iter(['{"operation":"direct_answer"}', '{"action":"ANSWER","text":"Привет!"}'])

        def verify(*_):
            self.fail("Разговор не требует проверки инструмента")

        with tempfile.TemporaryDirectory() as directory:
            path = Path(directory)
            (item,) = run_catalog(lambda *_: next(replies), path, path / "tools.sqlite", ["Привет!"],
                                  verify=verify, quiet=True)["requests"]
        self.assertEqual(item["status"], "answered_directly")
        self.assertEqual([event["action"] for event in item["events"]], ["ROUTE_TASK", "ANSWER"])

    def test_arithmetic_request_rejects_misread_number_and_evaluates_checked_formula(self):
        question = (
            "Найдите значение выражения: к квадрату разности пяти шестых и одной третьей, умноженному "
            "на восемнадцать, прибавьте частное от деления суммы квадратного корня из ста сорока четырёх "
            "и трёх в кубе на тринадцать, а затем из полученного результата вычтите три целых пять десятых."
        )
        formula = "18*(5/6-1/3)**2+(sqrt(144)+3**3)/13-3.5"

        def generate(messages, schema):
            task = json.loads(messages[-1]["content"])
            self.assertEqual(task["numbers"], [144])
            self.assertIn("квадратного корня из 144", task["question"])
            return compact({"expression": "(5/6-1/3)**2*18-(sqrt(1144)+3**3)/13"})

        def verify(messages, schema):
            task = json.loads(messages[-1]["content"])
            if "candidates" in task:
                self.assertEqual(task["candidates"], [formula])
            return compact({"expression": formula})

        with tempfile.TemporaryDirectory() as directory, redirect_stdout(io.StringIO()):
            path = Path(directory)
            db = path / "tools.sqlite"
            (request,) = run_catalog(generate, path, db, [question], verify=verify)["requests"]
            self.assertEqual(request["operation"], "arithmetic")
            self.assertEqual(request["result"], 4)
            self.assertEqual(request["expression"], formula)
            trace = json.loads((path / "trace.json").read_text(encoding="utf-8"))["requests"][0]
            self.assertEqual([event["status"] for event in trace["events"][1:]],
                             ["running", "rejected", "running", "ok", "running", "ok", "ok"])
            self.assertIn("[144]", trace["events"][2]["error"])
            self.assertEqual(trace["events"][-1]["action"], "EVALUATE_EXPRESSION")
            self.assertFalse(db.exists())

    def test_expression_preserves_exact_fractions_and_only_accepts_arithmetic(self):
        from evomind.arithmetic import evaluate, normalize_numbers

        text = "Корень из двухсот шестидесяти семи, а не из тысячи ста сорока четырёх."
        normalized, numbers = normalize_numbers(text)
        self.assertEqual(numbers, [267])
        self.assertEqual(normalized, "Корень из 267, а не из тысячи ста сорока четырёх.")
        self.assertEqual(str(evaluate("sqrt(16/81)+0.1").value), "49/90")
        self.assertTrue(evaluate("sqrt(2)").approximate)
        with self.assertRaises(ValueError):
            evaluate("abs(-4)")

    def test_list_tools_reports_saved_metadata_without_modifying_sqlite(self):
        question = "Какие инструменты у тебя есть?"

        def decide(messages, schema):
            self.assertEqual(messages[-1]["content"], question)
            self.assertTrue(any(branch["properties"]["operation"]["const"] == "list_tools"
                                for branch in schema["anyOf"]))
            return '{"operation":"list_tools"}'

        with tempfile.TemporaryDirectory() as directory, redirect_stdout(io.StringIO()):
            path = Path(directory)
            db = path / "tools.sqlite"
            empty = run_catalog(decide, path, db, [question])["requests"][0]
            self.assertIn("библиотеке — 0", empty["answer"])
            self.assertFalse(db.exists())

            Library(db).save("t_fib", {"tool_id": "t_fib", "version": 2, "name": "fibonacci",
                                       "description": "Число Фибоначчи", "source": FIBONACCI_CODE})
            before = db.read_bytes()
            result = run_catalog(decide, path, db, [question])["requests"][0]
            self.assertEqual(result["status"], "passed")
            self.assertEqual([event["action"] for event in result["events"]], ["ROUTE_TASK", "LIST_TOOLS"])
            self.assertEqual(result["events"][-1]["builtin"], ["LIST_TOOLS"])
            self.assertEqual(result["events"][-1]["saved"], [
                {"tool_id": "t_fib", "version": 2, "name": "fibonacci", "description": "Число Фибоначчи"},
            ])
            self.assertIn("fibonacci (t_fib v2)", result["answer"])
            self.assertEqual(db.read_bytes(), before)

    def test_generated_catalog_tool_reuses_the_saved_version_with_live_metadata(self):
        create = "Создай и сохрани инструмент для просмотра своей библиотеки. Покажи инструменты."
        reuse = "Покажи библиотеку сохранённым инструментом просмотра."
        source = """def run(arguments):
    return sorted(arguments["tools"], key=lambda tool: (tool["name"], tool["tool_id"]))
"""
        draft = "def run(arguments):\n    return arguments['tools']"

        def decide(messages, schema):
            options = [branch["properties"] for branch in schema.get("anyOf", [schema])]
            self.assertNotIn("Поздняя запись", compact(messages))
            if "operation" in options[0]:
                self.assertTrue(any(fields["operation"]["const"] == "catalog_view" for fields in options))
                return '{"operation":"catalog_view"}'
            choices = {fields["action"]["const"]: fields for fields in options}
            if "SEARCH_TOOL" in choices:
                return '{"action":"SEARCH_TOOL","query":"catalog viewer просмотр библиотеки"}'
            if "EXECUTE_TOOL" in choices:
                fields = choices["EXECUTE_TOOL"]
                self.assertEqual(fields["arguments"], {"const": {}})
                return compact({"action": "EXECUTE_TOOL", "tool_id": fields["tool_id"]["const"],
                                "version": fields["version"]["const"], "arguments": {}})
            if "REPAIR_TOOL" in choices:
                fields = choices["REPAIR_TOOL"]
                feedback = json.loads(messages[-1]["content"])["tests"]
                primary = feedback["counterexample"]["arguments"]["tools"]
                (extra,) = feedback["additional_counterexamples"]
                tied = extra["arguments"]["tools"]
                self.assertEqual([card["name"] for card in primary], ["zeta", "alpha"])
                self.assertEqual([card["name"] for card in tied], ["alpha", "alpha"])
                self.assertEqual([card["tool_id"] for card in extra["expected"]], ["test_a", "test_b"])
                return compact({"action": "REPAIR_TOOL", "tool_id": fields["tool_id"]["const"],
                                "version": fields["version"]["const"], "source": source})
            fields = choices["CREATE_TOOL"]
            return compact({"action": "CREATE_TOOL", "name": "catalog_viewer", "description": "Каталог",
                            "input_schema": fields["input_schema"]["const"],
                            "output_schema": fields["output_schema"]["const"], "source": draft})

        with tempfile.TemporaryDirectory() as directory, redirect_stdout(io.StringIO()):
            path = Path(directory)
            db = path / "tools.sqlite"
            first = run_catalog(decide, path, db, [create])["requests"][0]
            self.assertTrue(first["created"])
            self.assertEqual(first["version"], 2)
            self.assertEqual(first["result"], [])
            library = Library(db)
            viewer = library.find(first["tool_id"])
            self.assertEqual(viewer["source"], source)
            self.assertEqual(len(viewer["checks"]), 4)
            self.assertTrue(all(case["passed"] for case in viewer["checks"]))
            library.save("t_fib", {"tool_id": "t_fib", "version": 2, "name": "fibonacci",
                                   "description": "Поздняя запись", "source": FIBONACCI_CODE,
                                   "input_schema": {}, "output_schema": {}})
            before = db.read_bytes()
            second = run_catalog(decide, path, db, [reuse])["requests"][0]
            self.assertFalse(second["created"])
            self.assertEqual((first["tool_id"], first["version"]), (second["tool_id"], second["version"]))
            self.assertEqual([tool["name"] for tool in second["result"]], ["catalog_viewer", "fibonacci"])
            self.assertTrue(all("source" not in tool for tool in second["result"]))
            self.assertIn("fibonacci (t_fib v2)", second["answer"])
            self.assertEqual(db.read_bytes(), before)

    def test_saved_viewer_drives_detail_tool_creation_and_reuse(self):
        question = "Скинь код сохранённого инструмента fibonacci."
        missing = "Покажи код сохранённого инструмента lucas."
        viewer_source = "def run(arguments):\n    return sorted(arguments['tools'], key=lambda t: (t['name'], t['tool_id']))"
        detail_source = """def run(arguments):
    tool = arguments['tool']
    return {key: tool[key] for key in ('tool_id', 'version', 'name', 'description',
                                      'input_schema', 'output_schema', 'source')}
"""

        def generate(messages, schema):
            choices = [branch["properties"] for branch in schema.get("anyOf", [schema])]
            self.assertNotIn(FIBONACCI_CODE, "\n".join(msg["content"] for msg in messages))
            if "operation" in choices[0]:
                self.assertIn("tool_details", {fields["operation"]["const"] for fields in choices})
                return '{"operation":"tool_details"}'
            if "status" in choices[0]:
                data = json.loads(messages[-1]["content"])
                self.assertEqual(data["tools"][0], {"tool_id": "t_fib", "version": 2, "name": "fibonacci",
                                                     "description": "Число Фибоначчи"})
                if data["question"] == missing:
                    return '{"status":"missing"}'
                return '{"status":"selected","tool_id":"t_fib","version":2}'
            fields = choices[0]
            action = fields["action"]["const"]
            if action == "SEARCH_TOOL":
                query = "view_library" if VIEW_INSTRUCTIONS in messages[0]["content"] else "show_saved_tool"
                return compact({"action": action, "query": query})
            if action == "EXECUTE_TOOL":
                self.assertEqual(fields["arguments"], {"const": {}})
                return compact({"action": action, "tool_id": fields["tool_id"]["const"],
                                "version": fields["version"]["const"], "arguments": {}})
            self.assertEqual(action, "CREATE_TOOL")
            return compact({"action": action, "name": "show_saved_tool", "description": "Код и схемы инструмента",
                            "input_schema": fields["input_schema"]["const"],
                            "output_schema": fields["output_schema"]["const"], "source": detail_source})

        with tempfile.TemporaryDirectory() as directory, redirect_stdout(io.StringIO()):
            path = Path(directory)
            db = path / "tools.sqlite"
            library = Library(db)
            library.save("saved_viewer", {"tool_id": "t_viewer", "version": 1, "name": "view_library",
                                          "description": "Список", "source": viewer_source,
                                          "input_schema": VIEW_CONTRACT.input_schema,
                                          "output_schema": VIEW_CONTRACT.output_schema})
            fibonacci = {"tool_id": "t_fib", "version": 2, "name": "fibonacci", "description": "Число Фибоначчи",
                         "source": FIBONACCI_CODE, "input_schema": {"type": "object"},
                         "output_schema": {"type": "integer"}}
            library.save("legacy_fibonacci", {**fibonacci, "checks": []})
            first, second, absent = run_catalog(generate, path, db, [question, question, missing])["requests"]
            self.assertTrue(first["created"])
            self.assertFalse(second["created"])
            self.assertEqual((first["tool_id"], first["version"]), (second["tool_id"], second["version"]))
            for result in (first, second):
                self.assertEqual(result["result"], fibonacci)
                self.assertIn(FIBONACCI_CODE, result["answer"])
                self.assertNotIn(detail_source, result["answer"])
                self.assertEqual(result["viewer"], {"tool_id": "t_viewer", "version": 1, "created": False})
                self.assertEqual(result["inspected_tool"], {"tool_id": "t_fib", "version": 2, "name": "fibonacci"})
                flow = [(e["action"], e.get("tool_id")) for e in result["events"]
                        if e["action"] == "SELECT_TOOL" or (e["action"] == "EXECUTE_TOOL" and e.get("status") == "ok")]
                self.assertEqual(flow, [("EXECUTE_TOOL", "t_viewer"), ("SELECT_TOOL", None),
                                        ("EXECUTE_TOOL", result["tool_id"])])
            record = library.find(first["tool_id"])
            self.assertEqual(len(record["checks"]), 4)
            self.assertTrue(all(test["passed"] for test in record["checks"]))
            self.assertEqual(absent["status"], "tool_not_found")
            self.assertEqual(absent["events"][-1]["action"], "SELECT_TOOL")

    def test_auto_discovers_fibonacci_and_reuses_the_verified_tool(self):
        reference_id = "sympy:fibonacci"
        self.assertNotIn(reference_id, OPERATIONS)
        self.assertIn("sympy:lucas", integer_references())
        _, reference = integer_references()[reference_id]
        self.assertEqual(len(reference.probes), 76)
        self.assertEqual(reference.probes[75], ({"n": 75}, 2111485077978050))

        def decide(messages, schema):
            n = 12 if "12" in messages[1]["content"] else 10
            choices = [branch["properties"] for branch in schema.get("anyOf", [schema])]
            if "operation" in choices[0]:
                self.assertTrue(any(props["operation"]["const"] == reference_id for props in choices))
                return compact({"operation": reference_id, "arguments": {"n": n}})
            choices = {props["action"]["const"]: props for props in choices}
            if "SEARCH_TOOL" in choices:
                return '{"action":"SEARCH_TOOL","query":"fibonacci number число Фибоначчи"}'
            if "EXECUTE_TOOL" in choices:
                fields = choices["EXECUTE_TOOL"]
                return compact({"action": "EXECUTE_TOOL", "tool_id": fields["tool_id"]["const"],
                                "version": fields["version"]["const"], "arguments": {"n": n}})
            fields = choices["CREATE_TOOL"]
            return compact({"action": "CREATE_TOOL", "name": "fibonacci", "description": "n-th Fibonacci number",
                            "input_schema": fields["input_schema"]["const"],
                            "output_schema": fields["output_schema"]["const"], "source": FIBONACCI_CODE})

        with tempfile.TemporaryDirectory() as directory, redirect_stdout(io.StringIO()):
            path = Path(directory)
            db = path / "tools.sqlite"
            report = run_catalog(decide, path, db, [
                "Выбери индекс и сохрани инструмент расчёта числа Фибоначчи",
                "Найди число Фибоначчи с индексом 12",
            ])
            first, second = report["requests"]
            self.assertEqual([first["result"], second["result"]], [55, 144])
            self.assertTrue(first["created"])
            self.assertFalse(second["created"])
            self.assertEqual(first["tool_id"], second["tool_id"])
            self.assertEqual(first["version"], second["version"])
            record = Library(db).find(first["tool_id"])
            self.assertEqual(record["reference"], reference.reference)
            self.assertEqual(len(record["checks"]), 76)
            self.assertTrue(all(check["passed"] for check in record["checks"]))

    def test_compound_request_connects_outputs_from_two_calls_to_saved_tool(self):
        question = "Найди F(10) и F(12), затем передай оба числа инструменту суммы квадратов."
        plan = [
            {"tool_id": "t_fib", "version": 2, "arguments": {"n": 10}},
            {"tool_id": "t_fib", "version": 2, "arguments": {"n": 12}},
            {"tool_id": "t_squares", "version": 1, "arguments": {"values": [{"$result": 1}, {"$result": 2}]}},
        ]

        def generate(messages, schema):
            if messages[-1]["content"] == question:
                choices = {branch["properties"]["operation"]["const"] for branch in schema["anyOf"]}
                self.assertIn("tool_chain", choices)
                return '{"operation":"tool_chain"}'
            task = json.loads(messages[-1]["content"])
            self.assertEqual(task["question"], question)
            self.assertEqual({card["name"] for card in task["tools"] if not card["tool_id"].startswith("math:")},
                             {"fibonacci", "sum_of_squares", "sum_absolute"})
            self.assertTrue(all("source" not in card and "input_schema" in card and "output_schema" in card
                                for card in task["tools"]))
            return compact({"status": "planned", "steps": plan})

        with tempfile.TemporaryDirectory() as directory, redirect_stdout(io.StringIO()):
            path = Path(directory)
            db = path / "tools.sqlite"
            library = Library(db)
            fib = integer_references()["sympy:fibonacci"][1]
            for name, ref, description, contract, code in (
                ("fibonacci", ("t_fib", 2), "Число Фибоначчи по индексу", fib, FIBONACCI_CODE),
                ("sum_of_squares", ("t_squares", 1), "Сумма квадратов массива", SQUARES, SQUARES_CODE),
                ("sum_absolute", ("t_abs", 1), "Сумма модулей массива", ABSOLUTE, ABSOLUTE_CODE),
            ):
                library.save(name, {"tool_id": ref[0], "version": ref[1], "name": name, "description": description,
                                    "input_schema": contract.input_schema, "output_schema": contract.output_schema,
                                    "source": code})
            before = db.read_bytes()
            report = run_catalog(generate, path, db, [question])
            self.assertEqual(report["status"], "passed")
            (request,) = report["requests"]
            self.assertEqual(request["plan"], plan)
            self.assertEqual(request["result"], 23761)
            calls = [event for event in request["events"] if event["action"] == "EXECUTE_TOOL"]
            self.assertEqual([event["result"] for event in calls], [55, 144, 23761])
            self.assertEqual([event["tool_id"] for event in calls], ["t_fib", "t_fib", "t_squares"])
            self.assertEqual(calls[-1]["arguments"], {"values": [55, 144]})
            self.assertEqual(db.read_bytes(), before)

    def test_chain_repairs_invalid_link_and_selects_nested_result(self):
        question = "Возьми длину первого слова в «dog elephant» и удвой её."

        def generate(messages, schema):
            if messages[-1]["content"] == question:
                return '{"operation":"tool_chain"}'
            task = json.loads(messages[-1]["content"])
            if "unlinked_steps" in task:
                self.assertEqual(task["unlinked_steps"], [1])
                value = {"$result": 1, "path": ["lengths", 0]}
            elif "error" in task:
                self.assertIn("предыдущих шагов", task["error"])
                value = 3
            else:
                value = {"$result": 2, "path": ["lengths", 0]}
            return compact({"status": "planned", "steps": [
                {"tool_id": "t_lengths", "version": 1, "arguments": {"text": "dog elephant"}},
                {"tool_id": "t_double", "version": 3, "arguments": {"value": value}},
            ]})

        with tempfile.TemporaryDirectory() as directory, redirect_stdout(io.StringIO()):
            path = Path(directory)
            db = path / "tools.sqlite"
            library = Library(db)
            integer = {"type": "integer"}
            library.save("word_lengths", {
                "tool_id": "t_lengths", "version": 1, "name": "word_lengths", "description": "Длины слов.",
                "input_schema": {"type": "object", "properties": {"text": {"type": "string"}}, "required": ["text"]},
                "output_schema": {"type": "object", "properties": {"lengths": {"type": "array", "items": integer}},
                                  "required": ["lengths"]},
                "source": "def run(arguments):\n    return {'lengths': [len(w) for w in arguments['text'].split()]}",
            })
            library.save("double", {
                "tool_id": "t_double", "version": 3, "name": "double", "description": "Удваивает значение.",
                "input_schema": {"type": "object", "properties": {"value": integer}, "required": ["value"]},
                "output_schema": integer, "source": "def run(arguments):\n    return arguments['value'] * 2",
            })
            (request,) = run_catalog(generate, path, db, [question])["requests"]
            self.assertEqual(request["result"], 6)
            events = request["events"]
            self.assertEqual([event["status"] for event in events if event["action"] == "PLAN_CHAIN"],
                             ["rejected", "rejected", "ok"])
            calls = [event for event in events if event["action"] == "EXECUTE_TOOL"]
            self.assertEqual([event["attempt"] for event in calls], [3, 3])
            self.assertEqual(calls[-1]["arguments"], {"value": 3})

    def test_chain_builds_missing_tool_on_resolved_inputs_and_reuses_it(self):
        questions = {
            f"Найди F(10) и F({n}), вычисли их НОД и передай НОД и F(10) в сохранённую сумму квадратов.": n
            for n in (12, 15)
        }
        gcd_source = """def run(arguments):
    a, b = abs(arguments['a']), abs(arguments['b'])
    while b:
        a, b = b, a % b
    return a
"""
        reference_source = """def run(arguments):
    a, b = abs(arguments['a']), abs(arguments['b'])
    for d in range(min(a, b), 0, -1):
        if a % d == 0 and b % d == 0:
            return d
    return max(a, b)
"""
        verification_inputs = []

        def verify(messages, schema):
            data = json.loads(messages[-1]["content"])
            self.assertEqual(data["question"], "Подзадача текущего шага — Верни НОД целых a и b как целое число.")
            self.assertIn("Предыдущие шаги уже вычислили эти аргументы", messages[0]["content"])
            verification_inputs.append(data["request_arguments"])
            return compact({"status": "ready", "source": reference_source})

        def generate(messages, schema):
            user = messages[-1]["content"]
            branches = [choice["properties"] for choice in schema.get("anyOf", [schema])]
            fields = branches[0]
            if "operation" in fields:
                self.assertIn("tool_chain", {branch["operation"]["const"] for branch in branches})
                self.assertIn("предстоит создать", messages[0]["content"])
                return '{"operation":"tool_chain"}'
            if "steps" in fields:
                task = json.loads(user)
                n = questions[task["question"]]
                gcd_card = next((card for card in task["tools"] if card["name"] == "gcd"), None)
                call = ({"tool_id": gcd_card["tool_id"], "version": gcd_card["version"]} if gcd_card else
                        {"create": "Верни НОД целых a и b как целое число.",
                         "output_schema": {"type": "integer"}})
                return compact({"status": "planned", "steps": [
                    {"tool_id": "t_fib", "version": 1, "arguments": {"n": 10}},
                    {"tool_id": "t_fib", "version": 1, "arguments": {"n": n}},
                    {**call, "arguments": {"a": {"$result": 1}, "b": {"$result": 2}}},
                    {"tool_id": "t_squares", "version": 1,
                     "arguments": {"values": [{"$result": 3}, {"$result": 1}]}},
                ]})
            if "probes" in fields:
                self.assertNotIn("arguments", fields)
                self.assertEqual(fields["output_schema"], {"const": {"type": "integer"}})
                self.assertIn(next(iter(questions)), user)
                self.assertIn('Фактические аргументы шага {"a":55,"b":144}', user)
                integer = {"type": "integer"}
                return compact({
                    "status": "planned", "name": "gcd", "specification": "Наибольший общий делитель целых a и b.",
                    "input_schema": {"type": "object", "properties": {"a": integer, "b": integer}},
                    "output_schema": integer,
                    "probes": [{"arguments": {"a": a, "b": b}} for a, b in ((42, 30), (0, 3), (-6, 9), (2, 3))],
                })
            action = fields["action"]["const"]
            if action == "SEARCH_TOOL":
                return '{"action":"SEARCH_TOOL","query":"gcd наибольший общий делитель"}'
            if action == "CREATE_TOOL":
                return compact({"action": action, "name": "gcd", "description": "Наибольший общий делитель",
                                "input_schema": fields["input_schema"]["const"],
                                "output_schema": fields["output_schema"]["const"], "source": WRONG})
            ref = {"tool_id": fields["tool_id"]["const"], "version": fields["version"]["const"]}
            if action == "REPAIR_TOOL":
                return compact({"action": action, **ref, "source": gcd_source})
            self.assertEqual(action, "EXECUTE_TOOL")
            return compact({"action": action, **ref, "arguments": {}})

        with tempfile.TemporaryDirectory() as directory, redirect_stdout(io.StringIO()):
            path = Path(directory)
            db = path / "tools.sqlite"
            library = Library(db)
            for name, ref, contract, code in (
                ("fibonacci", "t_fib", integer_references()["sympy:fibonacci"][1], FIBONACCI_CODE),
                ("sum_of_squares", "t_squares", SQUARES, SQUARES_CODE),
            ):
                library.save(name, {"tool_id": ref, "version": 1, "name": name, "description": name,
                                    "input_schema": contract.input_schema, "output_schema": contract.output_schema,
                                    "source": code})
            before = db.read_bytes()

            def reject(*_):
                return '{"status":"unsupported","reason":"Не подтверждена подзадача."}'

            rejected = run_catalog(generate, path, db, [next(iter(questions))], verify=reject)["requests"][0]
            self.assertEqual(rejected["status"], "chain_rejected")
            self.assertTrue(all(event.get("step", 0) < 4 for event in rejected["events"]))
            self.assertEqual(db.read_bytes(), before)

            first, second = run_catalog(generate, path, db, list(questions), verify=verify)["requests"]
            self.assertEqual(verification_inputs, [{"a": 55, "b": 144}])
            self.assertEqual([first["result"], second["result"]], [3026, 3050])
            (saved,) = [event for event in first["events"] if event["action"] == "SAVE_TOOL" and event["actor"] == "runtime"]
            self.assertEqual((saved["step"], saved["version"]), (3, 2))
            self.assertTrue(all(check["passed"] for check in library.find(saved["tool_id"])["checks"]))
            for request, values in ((first, [1, 55]), (second, [5, 55])):
                calls = [event for event in request["events"]
                         if event["action"] == "EXECUTE_TOOL" and event.get("status") == "ok"]
                self.assertEqual([event["step"] for event in calls], [1, 2, 3, 4])
                self.assertEqual(calls[2]["tool_id"], saved["tool_id"])
                self.assertEqual(calls[3]["arguments"], {"values": values})
            self.assertFalse(any(event["action"] == "PLAN_TOOL" for event in second["events"]))

    def test_linked_plan_creates_and_reuses_a_verified_numeric_first_tool(self):
        integer = {"type": "integer"}
        inputs = {"type": "object", "properties": {"word": {"type": "string"}}}
        action = "Вычисли количество разных букв"
        source = "def run(arguments):\n    return len({letter: True for letter in arguments['word']})"
        reference = ("def run(arguments):\n    seen = []\n    for letter in arguments['word']:\n"
                     "        if letter not in seen:\n            seen.append(letter)\n    return len(seen)")
        questions = {
            "Посчитай разные буквы в слове банан, затем удвой число.": "банан",
            "Посчитай разные буквы в слове ёлка, затем удвой число.": "ёлка",
        }
        verified = []

        def verify(messages, _):
            verified.append(json.loads(messages[-1]["content"])["request_arguments"])
            return compact({"status": "ready", "source": reference})

        class Model:
            def route(self, *_):
                return compact({"operation": "tool_chain_pair", "actions": [
                    {"description": action, "operation": "custom"},
                    {"description": "Удваивает полученное число", "operation": "math:multiply"},
                ]})

            def choose_pair_tool(self, messages, _):
                candidates = json.loads(messages[-1]["content"])["candidates"]
                for card in candidates:
                    if card["name"] == "distinct_letters":
                        return compact({"status": "existing", "tool_id": card["tool_id"], "version": card["version"]})
                return '{"status":"create"}'

            def linked_plan(self, messages, schema):
                request = json.loads(messages[-1]["content"])
                first = {"create": action, "output_schema": integer}
                for card in request["tools"]:
                    if card["name"] == "distinct_letters":
                        first = {"tool_id": card["tool_id"], "version": card["version"]}
                plan = {"status": "planned", "steps": [
                    {**first, "arguments": {"word": questions[request["question"]]}},
                    {"tool_id": "math:multiply", "version": 1, "arguments": {"a": {"$result": 1}, "b": 2}},
                ]}
                Draft202012Validator(schema).validate(plan)
                return compact(plan)

            def quick_plan(self, *_):
                raise AssertionError("Ожидался короткий план запрошенных действий.")

            def __call__(self, messages, schema):
                fields = schema.get("anyOf", [schema])[0]["properties"]
                if "probes" in fields:
                    return compact({"status": "planned", "name": "distinct_letters", "specification": action,
                                    "input_schema": inputs, "output_schema": integer,
                                    "probes": [{"arguments": {"word": word}} for word in ("", "а", "абв", "ссс")]})
                operation = fields["action"]["const"]
                if operation == "SEARCH_TOOL":
                    return '{"action":"SEARCH_TOOL","query":"distinct letters разные буквы"}'
                if operation == "CREATE_TOOL":
                    return compact({"action": operation, "name": "distinct_letters", "description": action,
                                    "input_schema": fields["input_schema"]["const"], "output_schema": integer,
                                    "source": source})
                return compact({"action": operation, "tool_id": fields["tool_id"]["const"],
                                "version": fields["version"]["const"], "arguments": {}})

        with tempfile.TemporaryDirectory() as directory, redirect_stdout(io.StringIO()):
            root = Path(directory)
            db = root / "tools.sqlite"
            results = run_catalog(Model(), root, db, list(questions), verify=verify)["requests"]
        self.assertEqual([item["result"] for item in results], [6, 8])
        self.assertEqual(verified, [{"word": "банан"}])
        self.assertEqual(results[0]["executed"][0]["name"], "distinct_letters")
        self.assertTrue(results[0]["executed"][0]["created"])
        self.assertFalse(results[1]["executed"][0]["created"])

    def test_numeric_chain_filters_candidates_by_input_and_requested_result(self):
        offered = []
        retried = []

        class Model:
            def route(self, messages, schema):
                if schema["properties"]["second"]["enum"] != ["custom:string", "other"]:
                    raise AssertionError("An explicit request to print symbols should require a text result.")
                return '{"first":"math:subtract","second":"custom:string"}'

            def choose_pair_tool(self, messages, schema):
                offered.extend(card["tool_id"] for card in json.loads(messages[-1]["content"])["candidates"])
                return '{"status":"existing","tool_id":"t_repeat_plus","version":1}'

            def linked_plan(self, messages, schema):
                raise AssertionError("One numeric argument can be bound without another model plan.")

            def review_chain(self, messages, schema):
                raise AssertionError("The explicitly requested character and count can be checked on the actual result.")

            def quick_plan(self, *_):
                raise AssertionError("Expected one linked plan.")

            def __call__(self, messages, schema):
                retried.append(json.loads(messages[-1]["content"]))
                return '{"status":"unavailable"}'

        def run(character):
            with tempfile.TemporaryDirectory() as directory, redirect_stdout(io.StringIO()):
                root = Path(directory)
                library = Library(root / "tools.sqlite")
                for name, argument_type, result_type, expression in (
                    ("repeat_plus", "integer", "string", f"{character!r} * arguments['value']"),
                    ("text_mirror", "string", "string", "arguments['value']"),
                    ("numeric_mirror", "integer", "integer", "arguments['value']"),
                ):
                    library.save(name, {"tool_id": f"t_{name}", "version": 1, "name": name,
                                        "description": "Печать знаков по результату вычисления.",
                                        "input_schema": {"type": "object", "properties": {"value": {"type": argument_type}},
                                                         "required": ["value"], "additionalProperties": False},
                                        "output_schema": {"type": result_type},
                                        "source": f"def run(arguments):\n    return {expression}"})
                question = "Вычти 2 из 9, затем напечатай столько знаков «+», сколько получилось."
                return run_catalog(Model(), root, library.path, [question], verify=lambda *_: None)["requests"][0]

        item = run("+")
        rejected = run("-")
        self.assertEqual(offered, ["t_repeat_plus", "t_repeat_plus"])
        self.assertEqual(item["executed"][0]["result"], 7)
        self.assertEqual(item["executed"][1]["arguments"], {"value": 7})
        self.assertEqual(item["result"], "+++++++")
        self.assertEqual(rejected["status"], "chain_unavailable")
        self.assertEqual([attempt["resume_after"] for attempt in retried], [1])
        self.assertIn('символа "+"', retried[0]["error"])

    def test_chain_answer_retains_different_arguments_for_each_use_of_one_tool(self):
        common = {"tool_id": "math:add", "name": "Сложение", "version": 1, "created": False}
        item = {"status": "passed", "operation": "tool_chain", "answer": "Итог — 6.", "result": 6,
                "executed": [
                    {**common, "step": 1, "arguments": {"a": 2, "b": 3}},
                    {**common, "step": 2, "arguments": {"a": 5, "b": 1}},
                ]}
        refs = chat_answer(item, include_tool_refs=True)["tool_refs"]
        self.assertEqual([ref["step"] for ref in refs], [1, 2])
        self.assertEqual([ref["arguments_json"] for ref in refs], ['{"a":2,"b":3}', '{"a":5,"b":1}'])

    def test_repeat_shortlist_uses_examples_to_exclude_a_different_symbol(self):
        offered = []

        class Model:
            def route(self, messages, schema):
                return '{"first":"math:subtract","second":"custom:string"}'

            def choose_pair_tool(self, messages, schema):
                offered.extend(card["tool_id"] for card in json.loads(messages[-1]["content"])["candidates"])
                return '{"status":"existing","tool_id":"t_bang","version":1}'

            def quick_plan(self, *_):
                raise AssertionError("The numeric argument is already bound.")

            def __call__(self, *_):
                raise AssertionError("Expected a tool with matching examples.")

        with tempfile.TemporaryDirectory() as directory, redirect_stdout(io.StringIO()):
            root = Path(directory)
            library = Library(root / "tools.sqlite")
            for name, symbol in (("plus", "+"), ("bang", "!")):
                library.save(name, {"tool_id": f"t_{name}", "version": 1, "name": name,
                                    "description": "Возвращает строку из повторяющихся знаков.",
                                    "input_schema": {"type": "object", "properties": {"value": {"type": "integer"}},
                                                     "required": ["value"], "additionalProperties": False},
                                    "output_schema": {"type": "string"},
                                    "source": f"def run(arguments):\n    return {symbol!r} * arguments['value']",
                                    "checks": [{"arguments": {"value": 2}, "actual": symbol * 2,
                                                "expected": symbol * 2, "passed": True}]})
            questions = [f"{first}, затем напечатай столько знаков «!», сколько получилось."
                         for first in ("Вычти 3 из 9", "Вычти 9 из 3", "Вычти 0,5 из 2", "Вычти 3 из 3")]
            item, negative, fractional, zero = run_catalog(
                Model(), root, library.path, questions, verify=lambda *_: None,
            )["requests"]
        self.assertEqual(offered, ["t_bang"] * 4)
        self.assertEqual(item["result"], "!!!!!!")
        self.assertIn(["plus"], [event["excluded"] for event in item["events"] if event["action"] == "FILTER_REPEAT_TOOLS"])
        for rejected, count in ((negative, -6), (fractional, 1.5)):
            self.assertEqual(rejected["status"], "chain_rejected")
            self.assertIn(f"Получилось {count}.", rejected["answer"])
            self.assertFalse(any(event.get("step") == 2 and event["action"] in {"EXECUTE_TOOL", "TOOL_STARTED"}
                                 for event in rejected["events"]))
        self.assertEqual(zero["result"], "")

    def test_open_task_calculates_expected_values_before_the_model_writes_the_tool(self):
        probes = [{"arguments": {"text": text}} for text in (
            "apple banana cherry",
            "a b c d e f g h i j k l m n o p q r s t u v w x y z",
            "short long longer longestest",
            "",
        )]
        repeated_probes = [{"arguments": {"text": text}} for text in (
            "cat elephant giraffe", "a b c d", "hello world", "short long longer longest",
        )]
        samples = ("cat elephant giraffe", "cat duck")
        questions = {
            "Создай и сохрани инструмент, который возвращает первое самое длинное слово в строке. "
            'Для пустой строки верни пустую строку. Примени к "cat elephant giraffe" '
            "и скинь код инструмента которую ты создал": "cat elephant giraffe",
            "Верни первое самое длинное слово из строки «cat duck». Для пустой строки верни пустую.": "cat duck",
        }
        calls = []

        def generate(messages, schema):
            first_branch = schema.get("anyOf", [schema])[0]["properties"]
            original = messages[1]["content"].split("\n\n")[0]
            text = questions[original]
            if "operation" in first_branch:
                choices = {branch["properties"]["operation"]["const"] for branch in schema["anyOf"]}
                self.assertTrue({"list_tools", "catalog_view", "tool_details"}.isdisjoint(choices))
                return '{"operation":"unsupported"}'
            if "status" in first_branch:
                calls.append("plan")
                if text == "cat elephant giraffe":
                    self.assertEqual(schema["properties"]["status"], {"const": "planned"})
                return compact({
                    "status": "planned", "name": "first_longest_word",
                    "specification": "Вернуть первое слово максимальной длины. Пустой ввод даёт пустую строку.",
                    "answer_hint": {"subject": "Самое длинное слово",
                                    "method": "Я выбрал последнее из самых длинных слов."},
                    "input_schema": {"type": "object", "properties": {"text": {"type": "string"}}},
                    "output_schema": {"type": "string"}, "arguments": {"text": text},
                    "probes": repeated_probes if text == "cat elephant giraffe" else probes,
                })
            fields = first_branch
            action = fields["action"]["const"]
            if action == "SEARCH_TOOL":
                return '{"action":"SEARCH_TOOL","query":"first longest word первое самое длинное слово"}'
            if action == "EXECUTE_TOOL":
                return compact({"action": action, "tool_id": fields["tool_id"]["const"],
                                "version": fields["version"]["const"], "arguments": {}})
            calls.append("create")
            self.assertNotIn("expected", compact(messages))
            self.assertNotIn("for word in arguments", compact(messages))
            return compact({"action": "CREATE_TOOL", "name": "first_longest_word", "description": "Longest word",
                            "input_schema": fields["input_schema"]["const"],
                            "output_schema": fields["output_schema"]["const"], "source": LONGEST_WORD_CODE})

        def verify(messages, schema):
            if calls == ["plan"]:
                calls.append("broken reference")
                return '{"status":"ready","source":'
            if calls == ["plan", "broken reference"]:
                original, repair = messages[-1]["content"].split("\n\n", 1)
                self.assertIn("validation_error", repair)
                data = json.loads(original)
            else:
                data = json.loads(messages[-1]["content"])
            self.assertEqual(set(data), {"question", "specification", "request_arguments", "input_schema",
                                        "output_schema"})
            self.assertEqual(data["request_arguments"], {"text": questions[data["question"]]})
            calls.append("check")
            return compact({"status": "ready", "source": LONGEST_WORD_REFERENCE})

        with tempfile.TemporaryDirectory() as directory, redirect_stdout(io.StringIO()) as stdout:
            path = Path(directory)
            db = path / "tools.sqlite"
            report = run_catalog(generate, path, db, list(questions), verify=verify)
            first, second = report["requests"]
            self.assertEqual(report["status"], "passed")
            self.assertEqual(calls, ["plan", "broken reference", "check", "create", "plan", "check"])
            self.assertEqual([first["result"], second["result"]], ["elephant", "duck"])
            self.assertEqual([first["created"], second["created"]], [True, False])
            self.assertEqual(first["tool_id"], second["tool_id"])
            self.assertEqual(first["verification"], VERIFICATION)
            formatted = chat_answer(first)
            self.assertEqual(formatted["presentation"]["lead"], "Самое длинное слово — «elephant».")
            self.assertEqual(formatted["presentation"]["explanation"],
                             "Вернуть первое слово максимальной длины. Пустой ввод даёт пустую строку.")
            self.assertIn("прошёл 4 из 4 тестов и сохранён", formatted["presentation"]["tool_note"])
            self.assertIn(LONGEST_WORD_CODE, formatted["text"])
            self.assertIn("из библиотеки", chat_answer(second)["presentation"]["tool_note"])
            prepared = next(event for event in first["events"] if event["action"] == "PREPARE_TEST_INPUTS")
            self.assertEqual(prepared["duplicates_removed"], 1)
            self.assertEqual(prepared["added_inputs"], [{"text": ""}])
            record = Library(db).find(first["tool_id"])
            self.assertEqual(record["verification"], VERIFICATION)
            self.assertEqual(len(record["checks"]), 4)
            self.assertTrue(all(test["passed"] for test in record["checks"]))
            self.assertEqual([test["expected"] for test in record["checks"]], ["a", "hello", "longest", ""])
            self.assertEqual(first["source"], record["source"])
            self.assertIn(f"Код инструмента {first['tool_id']} v1\n{record['source']}", stdout.getvalue())
            self.assertNotIn("source", second)

    def test_open_task_cannot_create_a_tool_when_reference_execution_fails(self):
        proposal = {
            "status": "planned", "name": "increment",
            "specification": "Прибавить единицу к числу n.",
            "input_schema": {"type": "object", "properties": {"n": {"type": "integer"}}},
            "output_schema": {"type": "integer"}, "arguments": {"n": 0},
            "probes": [{"arguments": {"n": n}} for n in range(1, 5)],
        }
        with tempfile.TemporaryDirectory() as directory, redirect_stdout(io.StringIO()):
            path = Path(directory)
            db = path / "tools.sqlite"
            replies = iter(['{"operation":"unsupported"}', compact(proposal)])
            bad_reference = compact({"status": "ready", "source": "def run(arguments):\n    return 'wrong type'"})
            report = run_catalog(lambda *_: next(replies), path, db, ["Прибавь единицу к нулю"],
                                 verify=lambda *_: bad_reference)
            item = report["requests"][0]
            self.assertEqual(report["status"], "verification_rejected")
            self.assertEqual(item["status"], "verification_rejected")
            self.assertEqual([event["status"] for event in item["events"] if event["action"] == "REFERENCE_TOOL"],
                             ["rejected", "rejected"])
            self.assertFalse(any(event["action"] == "COMPUTE_EXPECTED" for event in item["events"]))
            self.assertIn("Эталонная функция завершилась ошибкой", item["answer"])
            self.assertFalse(Library(db).search("increment"))

    def test_reference_execution_error_is_repaired_before_creating_the_tool(self):
        integer = {"type": "integer"}
        proposal = {
            "status": "planned", "name": "increment", "specification": "Прибавить единицу к числу n.",
            "input_schema": {"type": "object", "properties": {"n": integer}},
            "output_schema": integer, "arguments": {"n": 6},
            "probes": [{"arguments": {"n": n}} for n in (-2, 0, 3, 9)],
        }
        source = "def run(arguments):\n    return arguments['n'] + 1"
        reference_prompts = []

        def verify(messages, schema):
            reference_prompts.append(messages[-1]["content"])
            if len(reference_prompts) == 1:
                return compact({"status": "ready", "source": "def run(arguments):\n    return 'invalid'"})
            self.assertIn("Эталонная функция завершилась ошибкой", reference_prompts[-1])
            self.assertIn('"n":6', reference_prompts[-1])
            return compact({"status": "ready", "source": source})

        def generate(messages, schema):
            fields = schema.get("anyOf", [schema])[0]["properties"]
            if "operation" in fields:
                return '{"operation":"unsupported"}'
            if "probes" in fields:
                return compact(proposal)
            action = fields["action"]["const"]
            if action == "SEARCH_TOOL":
                return '{"action":"SEARCH_TOOL","query":"прибавление единицы"}'
            self.assertEqual(action, "CREATE_TOOL")
            return compact({"action": action, "name": "increment", "description": "Прибавляет единицу",
                            "input_schema": fields["input_schema"]["const"], "output_schema": integer, "source": source})

        with tempfile.TemporaryDirectory() as directory, redirect_stdout(io.StringIO()):
            path = Path(directory)
            (item,) = run_catalog(generate, path, path / "tools.sqlite", ["Прибавь единицу к 6."],
                                  verify=verify)["requests"]
        self.assertEqual((item["status"], item["result"], item["created"]), ("passed", 7, True))
        self.assertEqual(len(reference_prompts), 2)
        self.assertEqual(sum(event["action"] == "PLAN_TOOL" for event in item["events"]), 1)
        self.assertEqual([event["status"] for event in item["events"] if event["action"] == "REFERENCE_TOOL"],
                         ["rejected", "ready"])

    def test_generated_tool_repairs_the_request_case_without_saving_it_as_a_probe(self):
        question = 'Создай инструмент для десятичной записи числа. Примени к {"value":100}.'
        proposal = {
            "status": "planned", "name": "decimal_text", "specification": "Запиши число в десятичном виде.",
            "input_schema": {"type": "object", "properties": {"value": {"type": "integer"}}},
            "output_schema": {"type": "string"},
            "probes": [{"arguments": {"value": value}} for value in (0, 1, 12, 42)],
        }
        correct = "def run(arguments):\n    return str(arguments['value'])"
        truncated = "def run(arguments):\n    return str(arguments['value'] % 100)"
        repairs = []

        def generate(messages, schema):
            fields = schema.get("anyOf", [schema])[0]["properties"]
            if "operation" in fields:
                return '{"operation":"unsupported"}'
            if "probes" in fields:
                return compact(proposal)
            action = fields["action"]["const"]
            if action == "SEARCH_TOOL":
                return '{"action":"SEARCH_TOOL","query":"decimal representation"}'
            if action == "REPAIR_TOOL":
                repairs.append(json.loads(messages[-1]["content"])["tests"])
                return compact({"action": action, "tool_id": fields["tool_id"]["const"],
                                "version": fields["version"]["const"], "source": correct})
            self.assertEqual(action, "CREATE_TOOL")
            return compact({"action": action, "name": "decimal_text", "description": "Десятичная запись",
                            "input_schema": fields["input_schema"]["const"], "output_schema": proposal["output_schema"],
                            "source": truncated})

        with tempfile.TemporaryDirectory() as directory, redirect_stdout(io.StringIO()):
            root = Path(directory)
            db = root / "tools.sqlite"
            (item,) = run_catalog(generate, root, db, [question],
                                  verify=lambda *_: compact({"status": "ready", "source": correct}))["requests"]
            record = Library(db).find_version(item["tool_id"], item["version"])

        self.assertEqual((item["result"], item["version"]), ("100", 2))
        (repair,) = repairs
        self.assertEqual(repair["passed"], 4)
        self.assertTrue(repair["request_failed"])
        self.assertEqual(repair["counterexample"]["arguments"], {"value": 100})
        self.assertEqual(repair["counterexample"]["expected"], "100")
        self.assertEqual(repair["counterexample"]["actual"], "0")
        self.assertEqual([test["arguments"]["value"] for test in record["checks"]], [0, 1, 12, 42])

    def test_failed_bound_plan_repairs_its_schema_before_verifying_the_same_arguments(self):
        integer = {"type": "integer"}
        proposal = {
            "status": "planned", "name": "double", "specification": "Удвоить значение value.",
            "input_schema": {"type": "object", "properties": {"value": integer}}, "output_schema": integer,
            "probes": [{"arguments": {"value": value}} for value in (-3, 0, 4, 10)],
        }

        def generate(messages, schema):
            return compact({**proposal, "input_schema": {"type": "object", "properties": {"wrong": integer}}})

        def think(messages, schema):
            self.assertIn("'wrong' is a required property", messages[-1]["content"])
            self.assertIn('Фактические аргументы шага {"value":7}', messages[-1]["content"])
            return compact(proposal)

        def verify(messages, schema):
            self.assertEqual(json.loads(messages[-1]["content"])["request_arguments"], {"value": 7})
            return compact({"status": "ready", "source": "def run(arguments):\n    return arguments['value'] * 2"})

        generate.plan = think
        events = []
        with tempfile.TemporaryDirectory() as directory, Monty(max_processes=1, request_timeout=5) as pool:
            plan = plan_tool("Удвой значение", Library(Path(directory) / "tools.sqlite"), pool, generate, verify, events,
                             fixed_arguments={"value": 7}, fixed_output_schema=integer)
        self.assertEqual((plan.arguments, plan.expected), ({"value": 7}, 14))
        self.assertEqual([event["status"] for event in events if event["action"] == "PLAN_TOOL"],
                         ["rejected", "planned"])
        self.assertEqual([event["status"] for event in events if event["action"] == "THINKING"], ["running", "ok"])

    def test_bound_text_tool_uses_the_structured_planner_before_reference_execution(self):
        text = {"type": "string"}
        inputs = {"type": "object", "properties": {"value": {"type": "integer", "minimum": 0}},
                  "required": ["value"], "additionalProperties": False}
        calls = []

        def generate(*_):
            self.fail("The specialized planner should prepare this bound text transformation.")

        def plan_bound_tool(messages, schema):
            self.assertIn('Фактические аргументы шага {"value":7}', messages[-1]["content"])
            self.assertIn("Предыдущие вычисления уже выполнены.", messages[0]["content"])
            self.assertEqual(schema["anyOf"][0]["properties"]["output_schema"], {"const": text})
            self.assertEqual(schema["anyOf"][0]["properties"]["input_schema"], {"const": inputs})
            self.assertEqual(len(schema["anyOf"]), 1)
            calls.append("plan")
            proposal = {"status": "planned", "name": "decimal_text", "specification": "Записать число строкой.",
                        "input_schema": inputs, "output_schema": text,
                        "probes": [{"arguments": {"value": value}} for value in (0, 2, 5, 16)]}
            validator = Draft202012Validator(schema)
            self.assertTrue(validator.is_valid(proposal))
            self.assertFalse(validator.is_valid({**proposal, "probes": [{"arguments": {"value": True}}] * 4}))
            self.assertFalse(validator.is_valid({**proposal, "input_schema": {"type": "object",
                                                                             "properties": {"value": {"type": "boolean"}}}}))
            return compact(proposal)

        def verify(messages, schema):
            request = json.loads(messages[-1]["content"])
            self.assertEqual(request["request_arguments"], {"value": 7})
            self.assertEqual(request["input_schema"], inputs)
            self.assertEqual(request["output_schema"], text)
            calls.append("reference")
            return compact({"status": "ready", "source": "def run(arguments):\n    return str(arguments['value'])"})

        generate.plan_bound_tool = plan_bound_tool
        with tempfile.TemporaryDirectory() as directory, Monty(max_processes=1, request_timeout=5) as pool:
            plan = plan_tool("Записать полученное число строкой", Library(Path(directory) / "tools.sqlite"),
                             pool, generate, verify, [], required=True, fixed_arguments={"value": 7},
                             fixed_input_schema=inputs, fixed_output_schema=text,
                             chain_context="Вычти 2 из 9 и запиши результат строкой.")
        self.assertEqual(plan.expected, "7")
        self.assertEqual(calls, ["plan", "reference"])

    def test_small_finite_schemas_are_checked_exhaustively(self):
        boolean = {"type": "boolean"}
        integer = {"type": "integer"}
        examples = (
            (boolean, {"value": True}, boolean, "not arguments['value']", False, (({"value": False}, True),)),
            ({**integer, "minimum": 2, "maximum": 4}, {"value": 3}, integer, "arguments['value'] * 2", 6,
             (({"value": 2}, 4), ({"value": 4}, 8))),
            ({"type": "array", "minItems": 1, "maxItems": 1, "items": boolean}, {"value": [True]}, boolean,
             "not arguments['value'][0]", False, (({"value": [False]}, True),)),
            (None, {}, integer, "9", 9, (({}, 9),)),
        )
        with tempfile.TemporaryDirectory() as directory, Monty(max_processes=1, request_timeout=5) as pool:
            library = Library(Path(directory) / "tools.sqlite")
            for field, arguments, output, expression, expected, cases in examples:
                with self.subTest(arguments=arguments):
                    proposal = {"status": "planned", "name": "finite", "specification": "Вычисление над заданным входом.",
                                "input_schema": {"type": "object", "properties": {"value": field} if field else {}},
                                "output_schema": output, "arguments": arguments,
                                "probes": [{"arguments": arguments} for _ in range(4)]}
                    reference = {"status": "ready", "source": f"def run(arguments):\n    return {expression}"}
                    events = []
                    plan = plan_tool("Проверь все допустимые входы.", library, pool, lambda *_: compact(proposal),
                                     lambda *_: compact(reference), events)
                    self.assertEqual((plan.arguments, plan.expected), (arguments, expected))
                    self.assertEqual(plan.contract.probes, cases)
                    self.assertTrue(any(event.get("exhaustive") for event in events))

    def test_creation_uses_literal_json_and_derives_all_finite_inputs_from_the_schema(self):
        question = 'Создай инструмент для логического отрицания. Примени к {"value":true}.'
        boolean = {"type": "boolean"}
        source = "def run(arguments):\n    return not arguments['value']"

        def generate(messages, schema):
            fields = schema.get("anyOf", [schema])[0]["properties"]
            if "operation" in fields:
                return '{"operation":"unsupported"}'
            if "probes" in fields:
                self.assertNotIn("arguments", fields)
                return compact({"status": "planned", "name": "boolean_not", "specification": "Логическое отрицание.",
                                "input_schema": {"type": "object", "properties": {"value": boolean}},
                                "output_schema": boolean, "probes": [{"arguments": {}} for _ in range(4)]})
            action = fields["action"]["const"]
            if action == "SEARCH_TOOL":
                return '{"action":"SEARCH_TOOL","query":"логическое отрицание boolean not"}'
            self.assertEqual(action, "CREATE_TOOL")
            return compact({"action": action, "name": "boolean_not", "description": "Логическое отрицание",
                            "input_schema": fields["input_schema"]["const"], "output_schema": boolean, "source": source})

        def verify(messages, schema):
            self.assertIs(json.loads(messages[-1]["content"])["request_arguments"]["value"], True)
            return compact({"status": "ready", "source": source})

        with tempfile.TemporaryDirectory() as directory, redirect_stdout(io.StringIO()):
            path = Path(directory)
            db = path / "tools.sqlite"
            (item,) = run_catalog(generate, path, db, [question], verify=verify)["requests"]
            record = Library(db).find_version(item["tool_id"], item["version"])
        self.assertIs(item["result"], False)
        self.assertEqual(record["checks"], [{"arguments": {"value": False}, "expected": True,
                                             "passed": True, "actual": True}])

    def test_failed_explicit_tool_request_has_no_free_text_success_fallback(self):
        question = ("Создай и сохрани инструмент, который возвращает первое самое длинное слово в строке. "
                    "Для пустой строки верни пустую строку. Примени к «cat elephant giraffe")
        replies = iter(['{"operation":"unsupported"}', '{"status":"unsupported"}', '{"status":"unsupported"}'])

        def verify(*args):
            self.fail("План должен пройти проверку структуры перед сверкой")

        with tempfile.TemporaryDirectory() as directory, redirect_stdout(io.StringIO()):
            path = Path(directory)
            db = path / "tools.sqlite"
            report = run_catalog(lambda *_: next(replies), path, db, [question], verify=verify)
            item = report["requests"][0]
            self.assertEqual(report["status"], "verification_rejected")
            self.assertEqual([event["action"] for event in item["events"]],
                             ["ROUTE_TASK", "MODEL_STEP_STARTED", "PLAN_TOOL", "MODEL_STEP_STARTED", "PLAN_TOOL"])
            self.assertFalse(Library(db).search("longest word"))

    def test_delegated_inputs_are_checked_and_shown_with_the_result(self):
        question = "Вычисли радиус круга, числа выбери сам"
        proposal = {
            "status": "planned", "name": "circle_radius",
            "specification": "Вычислить радиус как половину диаметра.",
            "input_schema": {"type": "object", "properties": {"diameter": {"type": "number", "minimum": 0}}},
            "output_schema": {"type": "number"}, "arguments": {"diameter": 10},
            "probes": [{"arguments": {"diameter": d}} for d in (0, 2, 8, 9)],
        }

        def generate(messages, schema):
            fields = schema.get("anyOf", [schema])[0]["properties"]
            if "operation" in fields:
                return '{"operation":"unsupported"}'
            if "status" in fields:
                self.assertIn("разрешает выбрать числа или исходные величины", messages[0]["content"])
                return compact(proposal)
            action = fields["action"]["const"]
            if action == "SEARCH_TOOL":
                return '{"action":"SEARCH_TOOL","query":"circle radius from diameter"}'
            if action == "EXECUTE_TOOL":
                return compact({"action": action, "tool_id": fields["tool_id"]["const"],
                                "version": fields["version"]["const"], "arguments": {}})
            return compact({"action": "CREATE_TOOL", "name": "circle_radius", "description": "Радиус по диаметру",
                            "input_schema": fields["input_schema"]["const"],
                            "output_schema": fields["output_schema"]["const"],
                            "source": "def run(arguments):\n    return arguments['diameter'] / 2"})

        def verify(messages, schema):
            data = json.loads(messages[-1]["content"])
            self.assertEqual(data["question"], question)
            self.assertEqual(data["request_arguments"], {"diameter": 10})
            self.assertIn("соответствует ли предложенный вход", messages[0]["content"])
            return compact({"status": "ready",
                            "source": "def run(arguments):\n    return arguments['diameter'] * 0.5"})

        with tempfile.TemporaryDirectory() as directory, redirect_stdout(io.StringIO()):
            path = Path(directory)
            db = path / "tools.sqlite"
            report = run_catalog(generate, path, db, [question], verify=verify)
            item = report["requests"][0]
            self.assertTrue(item["created"])
            self.assertEqual(item["result"], 5)
            self.assertIn('{"diameter":10}', item["answer"])
            self.assertIn("Результат — 5", item["answer"])
