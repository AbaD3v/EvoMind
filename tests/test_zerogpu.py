import shutil
import tempfile
import unittest
from pathlib import Path
from threading import Event
from types import SimpleNamespace
from unittest.mock import patch
from zipfile import ZipFile

from jsonschema import Draft202012Validator

from deploy.zerogpu.space_chat import stream_events, stream_reply
from deploy.zerogpu.space_state import SpaceLibrary
from evomind.agent import Library
from evomind.catalog import SQUARES, _sequence_parts
from evomind.math_tools import literal_linked_request
from evomind.protocol import GenerationTimeExceeded, compact, parse
from evomind.tool_selection import FULL_CHAIN_TOOL_LIMIT, QUICK_CHAIN_TOOL_LIMIT, ROUTE_TOOL_LIMIT, select_tool_cards


class SpaceTests(unittest.TestCase):
    def test_sequence_does_not_split_inside_escaped_double_quotes(self):
        middle = r'передай текст "первый \"ответ\", затем второй"'
        question = f"Сложи 2 и 3, а затем {middle}; потом сохрани результат."
        self.assertEqual(_sequence_parts(question), ["Сложи 2 и 3", middle, "сохрани результат."])

    def test_small_library_narrows_an_explicit_tool_name_without_reordering_other_queries(self):
        older = {"tool_id": "t_old", "version": 1, "name": "Длина строки", "description": "Считает символы."}
        wanted = {"tool_id": "t_new", "version": 1, "name": "Разные буквы", "description": "Считает уникальные буквы."}
        cards = [older, wanted]
        explicit = select_tool_cards(cards, "Используй инструмент «Разные буквы».", ROUTE_TOOL_LIMIT, narrow_named=True)
        general = select_tool_cards(cards, "Посчитай уникальные буквы.", ROUTE_TOOL_LIMIT, narrow_named=True)
        self.assertEqual(explicit, [wanted])
        self.assertEqual(general, cards)

    def test_limited_generation_returns_a_clear_answer_when_budget_expires(self):
        def generate(messages, schema):
            raise GenerationTimeExceeded()

        with tempfile.TemporaryDirectory() as directory:
            library = SpaceLibrary(Path(directory) / "tools.sqlite")
            events = list(stream_events("Посчитай сумму квадратов 3 и 4.", generate, library))
        self.assertEqual(events[-1], {
            "type": "answer", "text": "Задача не успела завершиться за оставшееся время ZeroGPU.", "ok": False,
        })
        self.assertEqual(events[-2]["status"], "error")

    def test_arithmetic_stream_uses_thinking_for_first_parse_and_checks_json(self):
        calls = []

        class Model:
            expression = "(2+3)**2"

            def __call__(self, *_):
                raise AssertionError("Арифметический запрос передаётся планировщику.")

            def plan(self, messages, schema):
                calls.append("thinking")
                return compact({"expression": self.expression})

            def stream_plan(self, messages, schema, emit):
                emit("Сначала сложу 2 и 3. ")
                emit("Потом возведу сумму в квадрат.")
                return self.plan(messages, schema)

            def without_adapter(self, messages, schema):
                calls.append("verify")
                return '{"expression":"(2+3)*(2+3)"}'

        with tempfile.TemporaryDirectory() as directory:
            library = SpaceLibrary(Path(directory) / "tools.sqlite")
            question = "Найди значение выражения: возведи сумму 2 и 3 в квадрат."
            model = Model()
            chunks = list(stream_events(question, model, library))
            self.assertEqual(calls, ["thinking", "verify"])
            model.expression = "(2+3"
            rejected = list(stream_events(question, model, library))
        route_start, route_done = [step for step in chunks if step.get("phase") == "route"]
        self.assertEqual((route_start["title"], route_done["title"]), ("Разбираю запрос", "Разобрал запрос"))
        self.assertEqual(route_start["id"], route_done["id"])
        self.assertEqual((route_start["status"], route_done["status"]), ("running", "success"))
        start, finish = [step for step in chunks if step.get("phase") == "thinking"]
        self.assertEqual((start["title"], finish["title"]), ("Анализирую задачу", "Проанализировал задачу"))
        self.assertEqual(start["id"], finish["id"])
        self.assertEqual((start["status"], finish["status"]), ("running", "success"))
        self.assertTrue(start["streams_text"])
        self.assertEqual(chunks[chunks.index(start) + 1:chunks.index(finish)], [
            {"type": "thinking", "id": start["id"], "delta": "Сначала сложу 2 и 3. "},
            {"type": "thinking", "id": start["id"], "delta": "Потом возведу сумму в квадрат."},
        ])
        primary = next(step for step in chunks if step.get("title") == "Перевёл условие в формулу")
        reference = next(step for step in chunks if step.get("title") == "Получил формулу для сверки")
        for title, finished in (("Перевожу условие в формулу", primary), ("Сверяю формулу с базовой Qwen", reference)):
            started = next(step for step in chunks if step.get("title") == title)
            self.assertEqual(started["id"], finished["id"])
            self.assertEqual((started["status"], finished["status"]), ("running", "success"))
        self.assertEqual([detail["text"] for detail in primary["details"]], ["(2+3)**2", "25"])
        self.assertEqual([detail["text"] for detail in reference["details"]], ["(2+3)*(2+3)", "25"])
        failure = next(step for step in rejected if step.get("title") == "Формула отклонена")
        self.assertEqual(failure["status"], "error")
        self.assertEqual(failure["details"][1]["text"], '{"expression":"(2+3"}')
        self.assertTrue(chunks[-1]["ok"])
        self.assertIn("Результат — 25.", chunks[-1]["text"])
        self.assertEqual(chunks[-1]["presentation"], {
            "lead": "Результат — 25.", "explanation": "Я вычислил выражение по формуле (2+3)**2.",
        })

    def test_explicit_formulas_run_exactly_without_a_model_request(self):
        def model(*args):
            self.fail("An explicit formula does not require generation")

        with tempfile.TemporaryDirectory() as directory:
            library = SpaceLibrary(Path(directory) / "tools.sqlite")
            for question, expected in (
                ("Вычисли выражение: (2 + 3) × 7 − 6 ÷ 2.", "32"),
                ("Посчитай: 0,1 + 0,2", "3/10"),
                ("(5 + 7) * 3", "36"),
                ("Вычисли 0.1234567890123456789 + 0.8765432109876543211", "1"),
                ("Сколько будет √(81) + 2^3?", "17"),
            ):
                with self.subTest(question=question):
                    events = list(stream_events(question, model, library))
                    self.assertTrue(events[-1]["ok"])
                    self.assertEqual(events[-1]["presentation"]["lead"], f"Результат — {expected}.")
                    self.assertEqual(events[-2]["title"], "Вычислил значение по формуле")
            events = list(stream_events("Вычисли выражение: 10 ÷ (5 - 5).", model, library))
            self.assertFalse(events[-1]["ok"])
            self.assertEqual(events[-1]["text"], "Деление на ноль невозможно.")
            self.assertEqual(events[-2]["status"], "error")

    def test_literal_arithmetic_preserves_decimals_when_a_float_would_round(self):
        def model(*args):
            self.fail("The high-precision operands must be used as entered")

        with tempfile.TemporaryDirectory() as directory:
            library = SpaceLibrary(Path(directory) / "tools.sqlite")
            product = list(stream_events("Умножь 0,1234567890123456789 на 10000000000000000000.", model, library))[-1]
            self.assertEqual(product["numeric_result"], "1234567890123456789")
            result = list(stream_events("Умножь 0,1 на 99999999999999999999.", model, library))[-1]
            self.assertEqual(parse(result["result_json"]), "99999999999999999999/10")
            previous = {"question": "Посчитай 1 + 2.", "answer": "Результат — 3.", "result": "3"}
            follow_up = list(stream_events("Теперь умножь результат на 0,1234567890123456789.", model, library,
                                           previous_turn=previous))[-1]
            self.assertEqual(parse(follow_up["result_json"]), "3703703670370370367/10000000000000000000")

    def test_literal_chains_use_exact_intermediate_values(self):
        def model(*_):
            self.fail("Every operation in the chain is explicit")

        with tempfile.TemporaryDirectory() as directory:
            library = SpaceLibrary(Path(directory) / "tools.sqlite")
            for question, expected in (
                ("Раздели 1 на 3, затем умножь результат на 3.", "1"),
                ("Раздели 1 на 3, затем удвой и прибавь 1.", "5/3"),
                ("Возведи 3 в степень -1, затем утрой.", "1"),
                ("Умножь 0,1234567890123456789 на 10000000000000000000, затем удвой.", "2469135780246913578"),
                ("Сложи 1000000000000000000 и 0,01, затем вычти 1000000000000000000.", "1/100"),
                ("Найди ширины двух интервалов от 1000000000000000 до 1000000000000000,01 и 0–1, "
                 "затем сложи их.", "101/100"),
            ):
                with self.subTest(question=question):
                    reply = list(stream_events(question, model, library))[-1]
                    self.assertTrue(reply["ok"], reply["text"])
                    self.assertEqual(reply["presentation"]["lead"], f"Результат — {expected}.")

            division = "Раздели 1 на 3."
            reply = list(stream_events(division, model, library))[-1]
            self.assertEqual(parse(reply["result_json"]), "1/3")
            previous = {"question": division, "answer": reply["text"], "result": reply["result_json"]}
            follow_up = list(stream_events("Теперь утрой.", model, library, previous_turn=previous))[-1]
            self.assertEqual(follow_up["numeric_result"], "1")

            invalid = list(stream_events("Раздели 1 на 3, затем раздели результат на 0.", model, library))[-1]
            self.assertFalse(invalid["ok"])
            self.assertIn("Деление на ноль", invalid["text"])

    def test_bad_route_updates_the_existing_row_with_an_error(self):
        with tempfile.TemporaryDirectory() as directory:
            library = SpaceLibrary(Path(directory) / "tools.sqlite")
            start, failure, answer = stream_events("Что ты умеешь?", lambda *_: "{}", library)
        self.assertEqual((start["title"], failure["title"]), ("Разбираю запрос", "Не удалось разобрать запрос"))
        self.assertEqual((start["status"], failure["status"]), ("running", "error"))
        self.assertEqual(start["id"], failure["id"])
        self.assertFalse(answer["ok"])

    def test_chat_routes_all_operations_and_binds_the_interval_width_for_doubling(self):
        question = "Ширина интервала 2–9, затем увеличь её ровно в два раза."
        calls = []

        class Model:
            def route(self, messages, schema):
                if "first" in schema.get("properties", {}):
                    calls.append(("pair", parse(messages[-1]["content"])))
                    return '{"first":"math:distance","second":"other"}'
                calls.append(("route", messages[-1]["content"]))
                return '{"operation":"tool_chain"}'

            def __call__(self, messages, schema):
                calls.append(("plan", parse(messages[-1]["content"])["question"]))
                return compact({"status": "planned", "steps": [
                    {"tool_id": "t_interval_width", "version": 1, "arguments": {"left": 2, "right": 9}},
                    {"tool_id": "t_double", "version": 1, "arguments": {"value": {"$result": 1}}},
                ], "result_path": ["result"]})

            def quick_plan(self, messages, schema):
                calls.append(("quick", parse(messages[-1]["content"])["question"]))
                return '{"status":"unavailable"}'

        with tempfile.TemporaryDirectory() as directory:
            library = SpaceLibrary(Path(directory) / "tools.sqlite")
            saved = Library(library.path)
            integer = {"type": "integer"}
            result_object = {"type": "object", "properties": {"result": integer}, "required": ["result"]}
            for name, fields, description, output_schema, expression in (
                ("interval_width", ("left", "right"), "Возвращает правую границу минус левую", integer,
                 "arguments['right'] - arguments['left']"),
                ("double", ("value",), "Удваивает число", result_object, "{'result': arguments['value'] * 2}"),
                ("square", ("value",), "Возводит число в квадрат", result_object, "{'result': arguments['value'] ** 2}"),
            ):
                saved.save(name, {"tool_id": f"t_{name}", "version": 1, "name": name, "description": description,
                                  "input_schema": {"type": "object", "properties": dict.fromkeys(fields, integer),
                                                   "required": list(fields), "additionalProperties": False},
                                  "output_schema": output_schema, "source": f"def run(arguments):\n    return {expression}"})
            events = list(stream_events(question, Model(), library))

        self.assertEqual(calls, [("pair", {"first": "Ширина интервала 2–9", "second": "увеличь её ровно в два раза."}),
                                 ("route", question), ("quick", question), ("plan", question)])
        self.assertTrue(events[-1]["ok"])
        self.assertEqual(events[-1]["presentation"]["lead"], "Результат — 14.")
        call = next(event for event in events if event.get("title") == "Запускаю double")
        self.assertEqual(call["details"][0]["text"], '{"value":7}')

    def test_chat_checks_links_to_declared_outputs_before_building_tools(self):
        question = "Найди ширину интервала 2–9 и удвой её."
        reviews = []

        def generate(messages, schema):
            if messages[-1]["content"] == question:
                return '{"operation":"tool_chain"}'
            request = parse(messages[-1]["content"])
            if "error" in request:
                reviews.append(request["error"])
                return '{"status":"unavailable"}'
            integer = {"type": "integer"}
            return compact({"status": "planned", "steps": [
                {"create": "Найди ширину", "arguments": {"left": 2, "right": 9}, "output_schema": integer},
                {"create": "Удвой число", "arguments": {"value": {"$result": 1, "path": ["width"]}},
                 "output_schema": integer},
            ]})

        with tempfile.TemporaryDirectory() as directory:
            library = SpaceLibrary(Path(directory) / "tools.sqlite")
            events = list(stream_events(question, generate, library))
        self.assertEqual(reviews, ['Шаг 2: в результате шага 1 нет пути ["width"].'])
        self.assertFalse(any(event.get("title") == "Подбираю схему и тестовые входы" for event in events))
        self.assertFalse(events[-1]["ok"])

    def test_arithmetic_chain_on_empty_library_only_offers_local_computations(self):
        probes = [("Ширина интервала 2–9, затем удвоение.", "14"),
                  ("Ширина интервала от 0,1 до 0,3, затем удвоение.", "0.4")]
        for question, expected in probes:
            with self.subTest(question=question), tempfile.TemporaryDirectory() as directory:
                def generate(messages, schema):
                    self.assertEqual(parse(messages[-1]["content"]),
                                     dict(zip(("first", "second"), question.split(", затем "))))
                    self.assertNotIn("web_task", schema["properties"]["second"]["enum"])
                    return '{"first":"math:distance","second":"math:multiply"}'

                library = SpaceLibrary(Path(directory) / "tools.sqlite")
                events = list(stream_events(question, generate, library))
                self.assertTrue(events[-1]["ok"])
                self.assertEqual(events[-1]["numeric_result"], expected)
                self.assertIn("Расстояние между числами → Умножение", events[-1]["presentation"]["explanation"])

    def test_explicit_width_keeps_the_builtin_with_a_similarly_named_saved_workflow(self):
        class Model:
            def route(self, messages, schema):
                return '{"first":"math:distance","second":"math:multiply"}'

            def quick_plan(self, *_):
                raise AssertionError("The literal pair should not require a plan from the model.")

            def linked_plan(self, messages, schema):
                raise AssertionError("The literal pair should not require a plan from the model.")

            def __call__(self, *_):
                raise AssertionError("Expected the existing built-ins to be used.")

        with tempfile.TemporaryDirectory() as directory:
            library = SpaceLibrary(Path(directory) / "tools.sqlite")
            Library(library.path).save("double_width", {
                "tool_id": "t_workflow", "version": 1, "name": "Двойная ширина интервала",
                "description": "Вычисляет и удваивает ширину интервала.", "kind": "compute_workflow",
                "input_schema": {"type": "object", "properties": {"a": {"type": "number"}, "b": {"type": "number"}},
                                 "required": ["a", "b"], "additionalProperties": False},
                "output_schema": {"type": "number"}, "source": "{}",
            })
            events = list(stream_events("Ширина интервала 2–9, затем удвоение.", Model(), library))
        self.assertEqual(events[-1]["numeric_result"], "14")

    def test_clear_arithmetic_pair_rejects_a_conflicting_model_operation(self):
        routes = []

        def model(messages, schema):
            routes.append(parse(messages[-1]["content"]))
            self.assertNotIn("custom:number", schema["properties"]["second"]["enum"])
            self.assertIn("Удвоение и утроение", messages[0]["content"])
            return '{"first":"math:distance","second":"math:power"}'

        with tempfile.TemporaryDirectory() as directory:
            library = SpaceLibrary(Path(directory) / "tools.sqlite")
            events = list(stream_events("Ширина интервала 2–9, затем удвоение.", model, library))

        self.assertEqual(routes, [{"first": "Ширина интервала 2–9", "second": "удвоение."}])
        self.assertEqual(events[-1]["numeric_result"], "14")
        route = next(step for step in events if step.get("title") == "Разобрал запрос")
        self.assertIn("Сверка операций", [detail["label"] for detail in route["details"]])

    def test_literal_pair_preserves_signed_arguments_and_reports_division_by_zero(self):
        questions = ["Вычти −2 из 9, затем раздели результат на 2.",
                     "Вычти −2 из 9, затем раздели результат на 0.",
                     "Вычти 9 из 2, затем удвой разность."]
        calls = []

        def generate(messages, schema):
            calls.append(parse(messages[-1]["content"]))
            return '{"first":"math:subtract","second":"math:divide"}'

        with tempfile.TemporaryDirectory() as directory:
            library = SpaceLibrary(Path(directory) / "tools.sqlite")
            first, second, difference = [list(stream_events(question, generate, library))[-1] for question in questions]
        self.assertEqual(len(calls), 3)
        self.assertEqual(first["numeric_result"], "5.5")
        self.assertFalse(second["ok"])
        self.assertIn("Деление на ноль невозможно.", second["text"])
        self.assertEqual(difference["numeric_result"], "-14")
        self.assertIsNone(literal_linked_request("удвой сумму", previous_tool="math:subtract"))

    def test_geometry_chains_use_the_perimeter_and_sum_both_interval_widths(self):
        def model(messages, schema):
            self.assertEqual(list(schema["properties"]), ["first", "second"])
            return '{"first":"math:add","second":"math:remainder"}'

        with tempfile.TemporaryDirectory() as directory:
            library = SpaceLibrary(Path(directory) / "tools.sqlite")
            for question, expected, started in (
                ("Вычисли периметр прямоугольника со сторонами 7 и 5, затем раздели периметр на 3.", "8",
                 ["Периметр прямоугольника", "Деление"]),
                ("Найди периметр прямоугольника со сторонами 0,4 и 0,35, затем найди остаток от деления периметра на 0,1.",
                 "0", ["Периметр прямоугольника", "Остаток от деления"]),
                ("Найди ширины двух интервалов от 1 до 6 и от −4 до 8, затем сложи их.", "17",
                 ["Расстояние между числами", "Расстояние между числами", "Сложение"]),
            ):
                with self.subTest(question=question):
                    events = list(stream_events(question, model, library))
                    self.assertEqual(events[-1]["numeric_result"], expected)
                    self.assertEqual([step["tool_name"] for step in events
                                      if step.get("tool_name") and step["status"] == "running"], started)

    def test_literal_second_action_cannot_replace_the_users_multiplier(self):
        class Model:
            def route(self, *_):
                return compact({"operation": "tool_chain_pair", "actions": [
                    {"description": "Посчитать слова", "operation": "custom"},
                    {"description": "Увеличить количество", "operation": "math:add"},
                ]})

            def plan_with_factor(self, factor):
                return compact({"status": "planned", "steps": [
                    {"tool_id": "t_words", "version": 1, "arguments": {"text": "один два три"}},
                    {"tool_id": "math:multiply", "version": 1, "arguments": {"a": {"$result": 1}, "b": factor}},
                ]})

            def quick_plan(self, *_):
                return self.plan_with_factor(2)

            def __call__(self, messages, _schema):
                data = parse(messages[-1]["content"])
                if "error" not in data or "число 4 в b" not in data["error"]:
                    raise AssertionError("Expected a repair anchored to the explicit operand")
                return self.plan_with_factor(4)

        with tempfile.TemporaryDirectory() as directory:
            library = SpaceLibrary(Path(directory) / "tools.sqlite")
            Library(library.path).save("words", {
                "tool_id": "t_words", "version": 1, "name": "Подсчёт слов", "description": "Считает слова в строке.",
                "input_schema": {"type": "object", "properties": {"text": {"type": "string"}},
                                 "required": ["text"], "additionalProperties": False},
                "output_schema": {"type": "integer"}, "source": "def run(arguments):\n    return len(arguments['text'].split())",
            })
            question = "Посчитай слова в строке «один два три», затем умножь полученное количество на 4."
            events = list(stream_events(question, Model(), library))
        self.assertEqual(events[-1]["numeric_result"], "12")
        self.assertEqual([step["tool_name"] for step in events if step.get("tool_name") and step["status"] == "running"],
                         ["Подсчёт слов", "Умножение"])

    def test_literal_sequence_keeps_the_last_operation_joined_by_and(self):
        def model(_messages, schema):
            self.assertIn("tools", schema["properties"])
            return '{"tools":["math:subtract","math:multiply","math:remainder"]}'

        with tempfile.TemporaryDirectory() as directory:
            library = SpaceLibrary(Path(directory) / "tools.sqlite")
            events = list(stream_events("Вычисли разность 9 и 4, затем утрой её и прибавь 2.", model, library))
        self.assertEqual(events[-1]["numeric_result"], "17")
        self.assertEqual([step["tool_name"] for step in events if step.get("tool_name") and step["status"] == "running"],
                         ["Вычитание", "Умножение", "Сложение"])

    def test_builtin_power_handles_exact_decimals_and_linked_results(self):
        def model(messages, schema):
            if "first" in schema["properties"]:
                return '{"first":"math:distance","second":"math:power"}'
            return '{"tool_id":"math:power"}'

        with tempfile.TemporaryDirectory() as directory:
            library = SpaceLibrary(Path(directory) / "tools.sqlite")
            for question, expected in (
                ("Возведи 2 в степень −3.", "0.125"),
                ("Возведи −2 в куб.", "-8"),
                ("Ширина интервала от 0,1 до 0,3, затем возведи результат в квадрат.", "0.04"),
            ):
                with self.subTest(question=question):
                    answer = list(stream_events(question, model, library))[-1]
                    self.assertEqual(answer["numeric_result"], expected)
            invalid = list(stream_events("Возведи 0 в степень -1.", model, library))[-1]
            self.assertFalse(invalid["ok"])
            self.assertIn("Ноль нельзя возвести в отрицательную степень", invalid["text"])

    def test_literal_sequence_uses_the_previous_result_at_every_step(self):
        question = "Вычти 2 из 9, затем удвой результат, затем прибавь 3, затем вычти -2 из результата."
        tools = ["math:subtract", "math:multiply", "math:add", "math:subtract"]
        routed = []

        class Model:
            def route(self, messages, schema):
                clauses = parse(messages[-1]["content"])
                routed.append(clauses)
                return compact({"tools": tools})

            def quick_plan(self, *_):
                raise AssertionError("The chosen operations are already bound.")

            def __call__(self, *_):
                raise AssertionError("The chosen operations are already bound.")

        with tempfile.TemporaryDirectory() as directory:
            library = SpaceLibrary(Path(directory) / "tools.sqlite")
            events = list(stream_events(question, Model(), library, cancel_event=Event()))

        self.assertEqual(routed, [question.split(", затем ")])
        self.assertEqual(events[-1]["numeric_result"], "19")
        self.assertEqual([entry["arguments_json"] for entry in events[-1]["tool_refs"]],
                         ['{"a":9,"b":2}', '{"a":7,"b":2}', '{"a":14,"b":3}', '{"a":17,"b":-2}'])
        steps = parse(events[-1]["workflow_draft"])["steps"]
        self.assertEqual([step["arguments"]["a"] for step in steps], [9, {"$result": 1}, {"$result": 2}, {"$result": 3}])

    def test_literal_sequence_checks_the_last_result_before_repeating_a_symbol(self):
        input_schema = {"type": "object", "properties": {"value": {"type": "integer", "minimum": 0}},
                        "required": ["value"], "additionalProperties": False}
        output_schema = {"type": "string"}
        created = []

        class Model:
            def route(self, *_):
                return '{"tools":["math:subtract","math:multiply","custom:string"]}'

            def without_adapter(self, *_):
                raise AssertionError("The exact character repetition has a deterministic reference.")

            def __call__(self, messages, schema):
                fields = schema["properties"]
                if fields["action"]["const"] != "CREATE_TOOL":
                    raise AssertionError("Only creation should require another model call.")
                if fields["input_schema"]["const"] != input_schema:
                    raise AssertionError("Repetition requires a non-negative integer count.")
                created.append("exclamations")
                return compact({"action": "CREATE_TOOL", "name": "exclamations", "description": "Печать !",
                                "input_schema": input_schema, "output_schema": output_schema,
                                "source": "def run(arguments):\n    return '!' * arguments['value']"})

        with tempfile.TemporaryDirectory() as directory:
            library = SpaceLibrary(Path(directory) / "tools.sqlite")
            saved = Library(library.path)
            plus = {"tool_id": "t_plus", "version": 1, "name": "plus", "description": "Печать +",
                    "input_schema": input_schema, "output_schema": output_schema,
                    "source": "def run(arguments):\n    return '+' * arguments['value']",
                    "checks": [{"arguments": {"value": 0}, "actual": "", "expected": "", "passed": True}]}
            saved.save("plus", plus)
            saved.save("known_plus", {**plus, "tool_id": "t_known_plus",
                                     "checks": [{"arguments": {"value": 1}, "actual": "+", "expected": "+", "passed": True}]})

            def run(amount):
                question = f"Вычти 2 из {amount}, затем удвой результат, затем напечатай столько знаков «!», сколько получилось."
                return list(stream_events(question, Model(), library, cancel_event=Event()))

            runs = [run(amount) for amount in (9, 4, 1)]

        first, second, invalid = [events[-1] for events in runs]
        offered = "\n".join(detail["text"] for event in runs[0] for detail in event.get("details", [])
                            if detail["label"] == "Найденные инструменты")

        self.assertEqual(created, ["exclamations"])
        self.assertIn("t_plus", offered)
        self.assertNotIn("t_known_plus", offered)
        self.assertEqual(parse(first["result_json"]), "!" * 14)
        self.assertEqual(parse(second["result_json"]), "!!!!")
        self.assertEqual(first["tool_refs"][-1]["tool_id"], second["tool_refs"][-1]["tool_id"])
        self.assertEqual(parse(first["workflow_draft"])["steps"][-1]["arguments"], {"value": {"$result": 2}})
        self.assertFalse(invalid["ok"])
        self.assertIn("Шаг 3 отклонён. Получилось -2.", invalid["text"])

    def test_repeat_uses_the_entire_quoted_unicode_value_with_a_connector(self):
        symbol = "🇰🇿, затем 🇰🇿"
        repairs = []

        class Model:
            def route(self, *_):
                return '{"first":"math:subtract","second":"custom:string"}'

            def quick_plan(self, *_):
                raise AssertionError("A literal two-step repetition is bound before planning.")

            def without_adapter(self, *_):
                raise AssertionError("The reference preserves every code point in the quoted unit.")

            def __call__(self, messages, schema):
                fields = schema["properties"]
                action = fields["action"]["const"]
                if action == "SEARCH_TOOL":
                    return '{"action":"SEARCH_TOOL","query":"repeat flag"}'
                if action == "REPAIR_TOOL":
                    repairs.append(parse(messages[-1]["content"])["tests"]["counterexample"])
                    return compact({"action": action, "tool_id": fields["tool_id"]["const"],
                                    "version": fields["version"]["const"],
                                    "source": f"def run(arguments):\n    return {symbol!r} * arguments['value']"})
                return compact({"action": action, "name": "flag", "description": "Повтор флага",
                                "input_schema": fields["input_schema"]["const"],
                                "output_schema": fields["output_schema"]["const"],
                                "source": f"def run(arguments):\n    return {symbol[0]!r} * arguments['value']"})

        with tempfile.TemporaryDirectory() as directory:
            library = SpaceLibrary(Path(directory) / "tools.sqlite")
            question = f"Вычти 2 из 5, затем верни столько повторений строки «{symbol}», сколько получилось."
            answer = list(stream_events(question, Model(), library, cancel_event=Event()))[-1]

        self.assertEqual(parse(answer["result_json"]), symbol * 3)
        self.assertEqual(answer["tool_refs"][-1]["version"], 2)
        self.assertEqual([(case["expected"], case["actual"]) for case in repairs], [(symbol, symbol[0])])

    def test_roman_chain_uses_a_trusted_reference_and_reuses_the_verified_tool(self):
        calls = []
        source = (
            "def run(arguments):\n"
            "    value, result = arguments['value'], ''\n"
            "    for amount, symbols in [(1000,'M'), (900,'CM'), (500,'D'), (400,'CD'), (100,'C'),\n"
            "                            (90,'XC'), (50,'L'), (40,'XL'), (10,'X'), (9,'IX'),\n"
            "                            (5,'V'), (4,'IV'), (1,'I')]:\n"
            "        count, value = divmod(value, amount)\n"
            "        result += symbols * count\n"
            "    return result"
        )

        class Model:
            def route(self, *_):
                return '{"first":"math:subtract","second":"custom:string"}'

            def quick_plan(self, *_):
                raise AssertionError("The exact input and output are already bound.")

            def without_adapter(self, *_):
                raise AssertionError("The reference is computed independently by the runtime.")

            def __call__(self, messages, schema):
                fields = schema["properties"]
                if fields["action"]["const"] != "CREATE_TOOL":
                    raise AssertionError("Trusted conversion finds and reuses existing code in the runtime.")
                calls.append("create")
                return compact({"action": "CREATE_TOOL", "name": "roman", "description": "Римские цифры",
                                "input_schema": fields["input_schema"]["const"],
                                "output_schema": fields["output_schema"]["const"], "source": source})

        with tempfile.TemporaryDirectory() as directory:
            library = SpaceLibrary(Path(directory) / "tools.sqlite")

            def run(amount):
                question = f"Вычти 2 из {amount}, затем запиши результат римскими цифрами."
                return list(stream_events(question, Model(), library, cancel_event=Event()))[-1]

            first, second, invalid = [run(amount) for amount in (9, 1000, 2)]
            record = Library(library.path).find_version(first["tool_refs"][-1]["tool_id"], 1)
            older_schema = {**record["input_schema"], "properties": {"value": {"type": "integer", "minimum": 0}}}
            with tempfile.TemporaryDirectory() as older_directory:
                library = SpaceLibrary(Path(older_directory) / "tools.sqlite")
                Library(library.path).save("legacy_roman", {**record, "tool_id": "t_legacy_roman", "input_schema": older_schema})
                reused = run(1996)

        self.assertEqual(calls, ["create"])
        self.assertEqual(first["presentation"]["lead"], "Результат — «VII».")
        self.assertEqual(second["presentation"]["lead"], "Результат — «CMXCVIII».")
        self.assertEqual(second["tool_refs"][-1]["tool_id"], record["tool_id"])
        self.assertIn({"arguments": {"value": 3999}, "expected": "MMMCMXCIX", "actual": "MMMCMXCIX", "passed": True},
                      record["checks"])
        self.assertFalse(invalid["ok"])
        self.assertIn("целое число от 1 до 3999", invalid["text"])
        self.assertEqual(reused["tool_refs"][-1]["tool_id"], "t_legacy_roman")
        self.assertEqual(reused["presentation"]["lead"], "Результат — «MCMXCIV».")

    def test_chat_repairs_a_result_path_without_running_any_tool_twice(self):
        question = "Удвой ширину интервала 2–9."

        def generate(messages, schema):
            if messages[-1]["content"] == question:
                return '{"operation":"tool_chain"}'
            if "resume_after" in parse(messages[-1]["content"]):
                self.assertEqual(schema["anyOf"][0]["properties"]["steps"]["minItems"], 0)
                return '{"status":"resume","steps":[],"result_path":["value"]}'
            return compact({"status": "planned", "steps": [
                {"tool_id": "math:distance", "version": 1, "arguments": {"a": 2, "b": 9}},
                {"tool_id": "t_double", "version": 1, "arguments": {"value": {"$result": 1}}},
            ], "result_path": ["wrong_key"]})

        with tempfile.TemporaryDirectory() as directory:
            library = SpaceLibrary(Path(directory) / "tools.sqlite")
            Library(library.path).save("double", {
                "tool_id": "t_double", "version": 1, "name": "double", "description": "Удваивает число.",
                "input_schema": {"type": "object", "properties": {"value": {"type": "integer"}},
                                 "required": ["value"]},
                "output_schema": {"type": "object"}, "source": "def run(arguments):\n    return {'value': arguments['value'] * 2}",
            })
            events = list(stream_events(question, generate, library))
        self.assertTrue(events[-1]["ok"])
        self.assertEqual(events[-1]["presentation"]["lead"], "Результат — 14.")
        self.assertEqual(sum(event.get("title", "").startswith("Запускаю ") for event in events), 2)

    def test_chat_uses_one_model_call_to_select_and_invoke_an_existing_tool(self):
        probes = [
            ("Удвой число 7.", "math:multiply", {"a": 7, "b": 2}, "Результат — 14.", "Умножение"),
            ("Утрой число 7.", "t_triple", {"value": 7}, "Результат — 21.", "tripler"),
            ("Сложи 2 и 5.", "math:add", {"a": 2, "b": 5}, "Результат — 7.", "Сложение"),
            ("Вычти −2 из 9.", "math:subtract", {"a": 9, "b": -2}, "Результат — 11.", "Вычитание"),
            ("Раздели 24 на 3.", "math:divide", {"a": 24, "b": 3}, "Результат — 8.", "Деление"),
            ("Раздели 15 на 2.", "math:divide", {"a": 15, "b": 2}, "Результат — 7.5.", "Деление"),
            ("Раздели 0,3 на 0,1.", "math:divide", {"a": 0.3, "b": 0.1}, "Результат — 3.", "Деление"),
            ("Раздели 18014398509481986 на 2.", "math:divide", {"a": 18014398509481986, "b": 2},
             "Результат — 9007199254740993.", "Деление"),
            ("Найди остаток 1,5 на 0,1.", "math:remainder", {"a": 1.5, "b": 0.1},
             "Результат — 0.", "Остаток от деления"),
            ("Найди остаток -1,5 на 0,4.", "math:remainder", {"a": -1.5, "b": 0.4},
             "Результат — 0.1.", "Остаток от деления"),
            ("Найди остаток 24 на 7.", "math:remainder", {"a": 24, "b": 7},
             "Результат — 3.", "Остаток от деления"),
            ("Найди остаток 2,7 на 0,4.", "math:remainder", {"a": 2.7, "b": 0.4},
             "Результат — 0.3.", "Остаток от деления"),
        ]
        with tempfile.TemporaryDirectory() as directory:
            library = SpaceLibrary(Path(directory) / "tools.sqlite")
            Library(library.path).save("tripler", {
                "tool_id": "t_triple", "version": 1, "name": "tripler", "description": "Умножает число на три.",
                "input_schema": {"type": "object", "properties": {"value": {"type": "integer"}},
                                 "required": ["value"]},
                "output_schema": {"type": "integer"}, "source": "def run(arguments):\n    return arguments['value'] * 3",
            })
            for question, tool_id, arguments, expected, name in probes:
                with self.subTest(question=question):
                    calls = []

                    def generate(messages, schema):
                        calls.append(messages[-1]["content"])
                        if "properties" in schema:
                            self.assertEqual(list(schema["properties"]), ["tool_id"])
                            self.assertNotIn("Умножает число на три.", messages[0]["content"])
                            return compact({"tool_id": tool_id})
                        self.assertIn("Умножает число на три.", messages[0]["content"])
                        call = {"operation": "tool_call", "tool_id": tool_id, "version": 1, "arguments": arguments}
                        validator = Draft202012Validator(schema)
                        self.assertTrue(validator.is_valid(call))
                        self.assertFalse(validator.is_valid({**call, "result_path": ["value"]}))
                        return compact(call)

                    events = list(stream_events(question, generate, library))
                    self.assertEqual(calls, [question])
                    self.assertEqual(events[-1]["presentation"]["lead"], expected)
                    self.assertEqual(events[-1]["presentation"]["tool_note"], f"Я использовал инструмент «{name}».")

    def test_one_tool_call_can_select_a_field_of_an_object_result(self):
        def generate(messages, schema):
            call = {"operation": "tool_call", "tool_id": "t_stats", "version": 1,
                    "arguments": {"text": "яблоко"}, "result_path": ["characters"]}
            Draft202012Validator(schema).validate(call)
            return compact(call)

        with tempfile.TemporaryDirectory() as directory:
            library = SpaceLibrary(Path(directory) / "tools.sqlite")
            Library(library.path).save("text_stats", {
                "tool_id": "t_stats", "version": 1, "name": "text_stats", "description": "Считает символы.",
                "input_schema": {"type": "object", "properties": {"text": {"type": "string", "title": "Исходная строка"}},
                                 "required": ["text"], "additionalProperties": False},
                "output_schema": {"type": "object", "properties": {"characters": {"type": "integer"}},
                                  "required": ["characters"], "additionalProperties": False},
                "source": "def run(arguments):\n    return {'characters': len(arguments['text'])}",
            })
            events = list(stream_events('Возьми characters из результата text_stats для «яблоко».', generate, library))
        self.assertTrue(events[-1]["ok"])
        self.assertEqual(events[-1]["numeric_result"], "6")

    def test_dividing_by_zero_returns_a_failed_answer(self):
        with tempfile.TemporaryDirectory() as directory:
            library = SpaceLibrary(Path(directory) / "tools.sqlite")
            for operation, question in [("divide", "Раздели 24 на 0."), ("remainder", "Найди остаток 24 на 0.")]:
                with self.subTest(operation=operation):
                    def generate(messages, schema):
                        if "properties" in schema:
                            return compact({"tool_id": f"math:{operation}"})
                        return compact({"operation": "tool_call", "tool_id": f"math:{operation}", "version": 1,
                                        "arguments": {"a": 24, "b": 0}})

                    events = list(stream_events(question, generate, library))
                    self.assertFalse(events[-1]["ok"])
                    self.assertIn("Деление на ноль невозможно.", events[-1]["text"])

    def test_literal_route_falls_back_if_the_model_nominates_the_wrong_tool(self):
        previous = {"turn": 1, "question": "Вычисли прошлое.", "answer": "Результат — 52.", "result": "52"}
        attempts = []

        def generate(messages, schema):
            if "properties" in schema:
                self.assertEqual(messages[-1]["content"], "Сложи 2 и 5.")
                attempts.append("short")
                return '{"tool_id":"math:multiply"}'
            self.assertEqual(parse(messages[-1]["content"])["previous_turn"], previous)
            attempts.append("full")
            return '{"operation":"tool_call","tool_id":"math:add","version":1,"arguments":{"a":2,"b":5}}'

        with tempfile.TemporaryDirectory() as directory:
            library = SpaceLibrary(Path(directory) / "tools.sqlite")
            events = list(stream_events("Сложи 2 и 5.", generate, library, previous_turn=previous))
        self.assertEqual(attempts, ["short", "full"])
        self.assertEqual(events[-1]["numeric_result"], "7")

    def test_saved_perimeter_can_feed_builtin_division(self):
        class Model:
            def route(self, *_):
                return '{"operation":"tool_chain"}'

            def quick_plan(self, messages, schema):
                tools = {card["tool_id"]: card for card in parse(messages[-1]["content"])["tools"]}
                return compact({"status": "planned", "steps": [
                    {"tool_id": "t_perimeter", "version": tools["t_perimeter"]["version"],
                     "arguments": {"length": 7, "width": 5}},
                    {"tool_id": "math:divide", "version": tools["math:divide"]["version"],
                     "arguments": {"a": {"$result": 1}, "b": 3}},
                ]})

            def __call__(self, *_):
                raise AssertionError("Ожидалась готовая цепочка из двух инструментов.")

        with tempfile.TemporaryDirectory() as directory:
            library = SpaceLibrary(Path(directory) / "tools.sqlite")
            number = {"type": "number"}
            Library(library.path).save("perimeter", {
                "tool_id": "t_perimeter", "version": 2, "name": "perimeter_rectangle", "description": "Периметр.",
                "input_schema": {"type": "object", "properties": {"length": number, "width": number},
                                 "required": ["length", "width"], "additionalProperties": False},
                "output_schema": number,
                "source": "def run(arguments):\n    return 2 * (arguments['length'] + arguments['width'])",
            })
            events = list(stream_events("Найди периметр прямоугольника 7 на 5 и раздели на 3.", Model(), library))
        self.assertEqual(events[-1]["numeric_result"], "8")
        self.assertIn("perimeter_rectangle → Деление", events[-1]["presentation"]["explanation"])

    def test_quick_chain_attempt_can_fall_back_to_full_planning(self):
        attempts = []
        schemas = []
        actions = [{"description": "Найди ширину интервала 2–9", "operation": "math:distance"},
                   {"description": "Удваивает полученное число", "operation": "math:multiply"}]

        class Model:
            def route(self, messages, schema):
                return compact({"operation": "tool_chain_pair", "actions": actions})

            def quick_plan(self, messages, schema):
                if parse(messages[-1]["content"])["actions"] != actions:
                    raise AssertionError("Действия из маршрута должны быть переданы планировщику.")
                attempts.append("quick")
                schemas.append(schema)
                return '{"status":"unavailable"}'

            def plan(self, messages, schema):
                attempts.append("full")
                schemas.append(schema)
                return compact({"status": "planned", "steps": [
                    {"tool_id": "math:distance", "version": 1, "arguments": {"a": 2, "b": 9}},
                    {"tool_id": "math:multiply", "version": 1, "arguments": {"a": {"$result": 1}, "b": 2}},
                ]})

            def __call__(self, *_):
                raise AssertionError("Ожидалось планирование после короткой попытки.")

        with tempfile.TemporaryDirectory() as directory:
            library = SpaceLibrary(Path(directory) / "tools.sqlite")
            events = list(stream_events("Найди ширину интервала 2–9 и увеличь результат ровно вдвое.", Model(), library))
        self.assertEqual(attempts, ["quick", "full"])
        short, full = (schema["anyOf"][0]["properties"] for schema in schemas)
        self.assertNotIn("result_path", short)
        self.assertNotIn("result_path", full)
        short_plan = Draft202012Validator(schemas[0])
        first = {"tool_id": "math:distance", "version": 1, "arguments": {"a": 2, "b": 9}}
        linked = {"tool_id": "math:multiply", "version": 1, "arguments": {"a": {"$result": 1}, "b": 2}}
        literal = {**linked, "arguments": {"a": 7, "b": 2}}
        later = {**linked, "arguments": {"a": {"$result": 1}, "b": {"$result": 2}}}
        self.assertTrue(short_plan.is_valid({"status": "planned", "steps": [first, linked]}))
        self.assertFalse(short_plan.is_valid({"status": "planned", "steps": [first, literal]}))
        self.assertFalse(short_plan.is_valid({"status": "planned", "steps": [first, later]}))
        self.assertFalse(short_plan.is_valid({"status": "planned", "steps": [
            {**first, "arguments": {"a": 2, "b": 9, "unused": 42}}, linked,
        ]}))
        self.assertFalse(short_plan.is_valid({"status": "planned", "steps": [first, literal, later]}))
        full_plan = Draft202012Validator(schemas[1])
        self.assertTrue(full_plan.is_valid({"status": "planned", "steps": [first, literal, later]}))
        self.assertFalse(full_plan.is_valid({"status": "planned", "steps": [first, linked], "result_path": ["$result"]}))
        route = next(event for event in events if event.get("title") == "Разобрал запрос")
        self.assertEqual(route["details"][0]["text"], "1. Найди ширину интервала 2–9\n2. Удваивает полученное число")
        self.assertEqual(events[-1]["presentation"]["lead"], "Результат — 14.")

    def test_short_chain_selects_native_decimal_remainder_and_can_honor_a_named_saved_tool(self):
        class Model:
            def __init__(self, explicit):
                self.explicit = explicit

            def route(self, messages, schema):
                second = {"description": "Вычисли остаток от деления результата на 0,1", "operation": "math:remainder"}
                if self.explicit:
                    second = {"description": "Используй инструмент remainder", "operation": "custom"}
                return compact({"operation": "tool_chain_pair", "actions": [
                    {"description": "Вычисли периметр прямоугольника", "operation": "math:distance"}, second,
                ]})

            def linked_plan(self, messages, schema):
                if self.explicit:
                    raise AssertionError("Для явно названного инструмента оставляем обычный план.")
                if parse(messages[-1]["content"])["actions"][0]["operation"] != "custom":
                    raise AssertionError("Периметр нельзя ограничивать вычислением расстояния.")
                return self.make_plan(schema)

            def quick_plan(self, messages, schema):
                if not self.explicit:
                    raise AssertionError("Готовую арифметическую операцию можно связать напрямую.")
                return self.make_plan(schema)

            def make_plan(self, schema):
                tool = "t_old_remainder" if self.explicit else "math:remainder"
                first = {"tool_id": "t_perimeter", "version": 1, "arguments": {"length": 0.4, "width": 0.35}}
                second = {"tool_id": tool, "version": 1, "arguments": {"a": {"$result": 1}, "b": 0.1}}
                plan = {"status": "planned", "steps": [first, second]}
                validator = Draft202012Validator(schema)
                if not validator.is_valid(plan):
                    raise AssertionError("Выбранная операция должна быть в короткой цепочке.")
                if not self.explicit:
                    legacy = {"status": "planned", "steps": [first, {**second, "tool_id": "t_old_remainder"}]}
                    if validator.is_valid(legacy):
                        raise AssertionError("Готовая операция math:remainder уже выбрана в маршруте.")
                return compact(plan)

            def __call__(self, *_):
                raise AssertionError("Обе карточки должны быть доступны короткому планировщику.")

        with tempfile.TemporaryDirectory() as directory:
            library = SpaceLibrary(Path(directory) / "tools.sqlite")
            stored = Library(library.path)
            number = {"type": "number"}
            for name, tool_id, description, parameters, expression in (
                ("perimeter", "t_perimeter", "Считает периметр прямоугольника.", ("length", "width"),
                 "2 * (arguments['length'] + arguments['width'])"),
                ("remainder", "t_old_remainder", "Остаток от деления a на b.", ("a", "b"),
                 "arguments['a'] % arguments['b']"),
            ):
                stored.save(name, {"tool_id": tool_id, "name": name, "description": description, "version": 1,
                                   "input_schema": {"type": "object", "properties": dict.fromkeys(parameters, number),
                                                    "required": list(parameters), "additionalProperties": False},
                                   "output_schema": number, "source": f"def run(arguments):\n    return {expression}"})
            for explicit, query, expected in (
                (False, "Найди остаток от деления периметра прямоугольника 0,4 на 0,35 на 0,1.", "0"),
                (True, "Вычисли периметр 0,4 на 0,35, затем примени инструмент remainder с b=0,1.",
                 compact(1.5 % 0.1)),
            ):
                with self.subTest(explicit=explicit):
                    events = list(stream_events(query, Model(explicit), library))
                    self.assertEqual(events[-1]["numeric_result"], expected)

    def test_pair_review_rejects_counting_all_characters_instead_of_distinct_letters(self):
        question = "Посчитай количество разных букв в слове «банан», затем удвой полученное число."
        letters = "Вычислить количество разных букв в слове «банан»"
        reviews = []

        class Model:
            def route(self, *_):
                return compact({"operation": "tool_chain_pair", "actions": [
                    {"description": letters, "operation": "custom"},
                    {"description": "Удваивает полученное число", "operation": "math:multiply"},
                ]})

            @staticmethod
            def make_plan(tool_id, result):
                return compact({"status": "planned", "steps": [
                    {"tool_id": tool_id, "version": 1, "arguments": {"word": "банан"}},
                    {"tool_id": "math:multiply", "version": 1, "arguments": {"a": result, "b": 2}},
                ]})

            def linked_plan(self, messages, schema):
                created = {"status": "planned", "steps": [
                    {"create": letters, "arguments": {"word": "банан"},
                     "output_schema": {"type": "integer"}},
                    {"tool_id": "math:multiply", "version": 1, "arguments": {"a": {"$result": 1}, "b": 2}},
                ]}
                if not Draft202012Validator(schema).is_valid(created):
                    raise AssertionError("Короткий план должен разрешать новый числовой инструмент первого шага.")
                if "Если для первого действия нет точной карточки" not in messages[0]["content"]:
                    raise AssertionError("Модель должна знать о возможности создать первый инструмент.")
                return self.make_plan("t_stats", {"$result": 1, "path": ["characters"]})

            def quick_plan(self, *_):
                raise AssertionError("Подтверждённое умножение использует короткий связанный план.")

            def plan(self, messages, schema):
                if letters not in parse(messages[-1]["content"]).get("error", ""):
                    raise AssertionError("В повторном плане нужно объяснить требуемое вычисление.")
                return self.make_plan("t_distinct", {"$result": 1})

            def review_chain(self, messages, schema):
                [check] = parse(messages[-1]["content"])["checks"]
                reviews.append(check)
                return compact({"unmatched_step": 1 if check["tool"] == "text_stats" else 0})

            def __call__(self, *_):
                raise AssertionError("Ожидался план с отдельной сверкой назначения.")

        with tempfile.TemporaryDirectory() as directory:
            library = SpaceLibrary(Path(directory) / "tools.sqlite")
            stored = Library(library.path)
            integer = {"type": "integer"}
            inputs = {"type": "object", "properties": {"word": {"type": "string"}},
                      "required": ["word"], "additionalProperties": False}
            stats = {"type": "object", "properties": {"characters": integer}, "additionalProperties": False}
            for name, tool_id, description, output, expression in (
                ("text_stats", "t_stats", "Считает количество символов.", stats,
                 "{'characters': len(arguments['word'])}"),
                ("distinct_letters", "t_distinct", "Считает количество разных букв.", integer,
                 "len({letter: True for letter in arguments['word']})"),
            ):
                stored.save(name, {"tool_id": tool_id, "name": name, "description": description, "version": 1,
                                   "input_schema": inputs, "output_schema": output,
                                   "source": f"def run(arguments):\n    return {expression}"})
            events = list(stream_events(question, Model(), library, cancel_event=Event()))
        self.assertEqual(reviews[0]["result_paths"], [["characters"]])
        self.assertEqual(reviews[1]["result_paths"], [[]])
        self.assertEqual([event["title"] for event in events if event.get("title", "").startswith("Запускаю ")],
                         ["Запускаю distinct_letters", "Запускаю Умножение"])
        self.assertEqual(events[-1]["numeric_result"], "6")

    def test_quick_chain_can_use_known_object_fields_in_a_mixed_library(self):
        routes = {
            "Ширина интервала 2–9, затем удвоение.": (
                "math:distance", {"a": 2, "b": 9}, {"$result": 1}, "14"),
            "Посчитай слова и символы в строке «один два», затем удвой только words.": (
                "t_text_stats", {"text": "один два"}, {"$result": 1, "path": ["words"]}, "4"),
        }

        class Model:
            def route(self, *_):
                return '{"operation":"tool_chain"}'

            def quick_plan(self, messages, schema):
                request = parse(messages[-1]["content"])
                tool_id, arguments, reference, _ = routes[request["question"]]
                first = {"tool_id": tool_id, "version": 1, "arguments": arguments}
                second = {"tool_id": "math:multiply", "version": 1, "arguments": {"a": reference, "b": 2}}
                if tool_id == "t_text_stats":
                    bare = {**second, "arguments": {"a": {"$result": 1}, "b": 2}}
                    if Draft202012Validator(schema).is_valid({"status": "planned", "steps": [first, bare]}):
                        raise AssertionError("Числовой вход должен получать поле объекта.")
                return compact({"status": "planned", "steps": [first, second]})

            def __call__(self, *_):
                raise AssertionError("Короткий план должен работать с этой библиотекой.")

        with tempfile.TemporaryDirectory() as directory:
            library = SpaceLibrary(Path(directory) / "tools.sqlite")
            integer = {"type": "integer"}
            Library(library.path).save("text_stats", {
                "tool_id": "t_text_stats", "version": 1, "name": "text_stats", "description": "Считает слова и символы.",
                "input_schema": {"type": "object", "properties": {"text": {"type": "string"}},
                                 "required": ["text"], "additionalProperties": False},
                "output_schema": {"type": "object", "properties": {"words": integer, "characters": integer},
                                  "required": ["words", "characters"], "additionalProperties": False},
                "source": "def run(arguments):\n    text = arguments['text']\n"
                          "    return {'words': len(text.split()), 'characters': len(text)}",
            })
            for question, (_, _, _, expected) in routes.items():
                with self.subTest(question=question):
                    events = list(stream_events(question, Model(), library))
                    self.assertEqual(events[-1]["numeric_result"], expected)

    def test_local_division_review_repairs_a_wrong_plan_before_execution(self):
        question = "Найди ширину интервала 2–10 и раздели её на 2."
        reviews = []

        class Model:
            def route(self, *_):
                return '{"operation":"tool_chain"}'

            @staticmethod
            def make_plan(second_tool):
                return compact({"status": "planned", "steps": [
                    {"tool_id": "math:distance", "version": 1, "arguments": {"a": 2, "b": 10}},
                    {"tool_id": second_tool, "version": 1, "arguments": {"a": {"$result": 1}, "b": 2}},
                ]})

            def quick_plan(self, *_):
                return self.make_plan("math:subtract")

            def plan(self, messages, schema):
                retry_request = parse(messages[-1]["content"])
                if "Используй инструмент «Деление»." not in retry_request.get("error", ""):
                    raise AssertionError("Смысловая ошибка не передана при повторном планировании.")
                return self.make_plan("math:divide")

            def review_chain(self, messages, schema):
                reviews.append(messages[-1]["content"])
                return '{"operation":"quotient"}'

            def __call__(self, *_):
                raise AssertionError("Ожидались отдельные вызовы планировщика и проверяющей модели.")

        with tempfile.TemporaryDirectory() as directory:
            library = SpaceLibrary(Path(directory) / "tools.sqlite")
            events = list(stream_events(question, Model(), library, cancel_event=Event()))
        self.assertEqual(reviews, [question, question])
        self.assertTrue(any(event.get("title") == "Нужно исправить план" for event in events))
        self.assertTrue(any(event.get("title") == "Уточнил последнее вычисление" for event in events))
        self.assertEqual([event["title"] for event in events if event.get("title", "").startswith("Запускаю ")],
                         ["Запускаю Расстояние между числами", "Запускаю Деление"])
        self.assertEqual(events[-1]["numeric_result"], "4")

    def test_local_review_distinguishes_the_first_computation_from_a_remainder(self):
        class Model:
            def __init__(self, repeated):
                self.repeated = repeated

            def route(self, *_):
                return '{"operation":"tool_chain"}'

            def quick_plan(self, *_):
                return self.make_plan("math:remainder")

            def plan(self, messages, schema):
                error = parse(messages[-1]["content"])["error"]
                if "Сначала вычисли величину из первого действия" not in error:
                    raise AssertionError(error)
                return self.make_plan("math:distance")

            def make_plan(self, first_tool):
                first = {"a": 17, "b": 7} if self.repeated else {"a": 7, "b": 31}
                return compact({"status": "planned", "steps": [
                    {"tool_id": first_tool, "version": 1, "arguments": first},
                    {"tool_id": "math:remainder", "version": 1,
                     "arguments": {"a": {"$result": 1}, "b": 2 if self.repeated else 7}},
                ]})

            def review_chain(self, messages, schema):
                outcome = {"operation": "remainder"}
                if "repeat_remainder" in schema["properties"]:
                    outcome["repeat_remainder"] = self.repeated
                return compact(outcome)

            def __call__(self, *_):
                raise AssertionError("Ожидался короткий план со смысловой проверкой.")

        cases = [
            ("Найди ширину интервала 7–31, потом возьми остаток по модулю 7.", False,
             "Запускаю Расстояние между числами", "3"),
            ("Возьми остаток 17 по модулю 7, затем остаток от него по модулю 2.", True,
             "Запускаю Остаток от деления", "1"),
        ]
        with tempfile.TemporaryDirectory() as directory:
            library = SpaceLibrary(Path(directory) / "tools.sqlite")
            for question, repeated, first_tool, result in cases:
                with self.subTest(question=question):
                    events = list(stream_events(question, Model(repeated), library, cancel_event=Event()))
                    launched = [event["title"] for event in events if event.get("title", "").startswith("Запускаю ")]
                    self.assertEqual(launched, [first_tool, "Запускаю Остаток от деления"])
                    self.assertEqual(events[-1]["numeric_result"], result)

    def test_large_library_uses_bounded_candidates_and_supports_rephrased_search(self):
        relevant = "t_foreign_fraction"
        phases = []

        def candidates(schema):
            return [choice["properties"]["tool_id"]["const"] for choice in schema["anyOf"]
                    if "tool_id" in choice["properties"] and not choice["properties"]["tool_id"]["const"].startswith("math:")]

        class Model:
            def route(self, messages, schema):
                supplied = candidates(schema)
                phases.append("route")
                if len(phases) == 1:
                    if len(supplied) != ROUTE_TOOL_LIMIT or relevant in supplied:
                        raise AssertionError("Ожидался ограниченный первый набор без совпадения по словам.")
                    return '{"operation":"find_tool_candidates","query":"quarter fraction of a number"}'
                if len(supplied) != ROUTE_TOOL_LIMIT or relevant not in supplied:
                    raise AssertionError("Повторный поиск должен добавить подходящую карточку.")
                return '{"operation":"tool_chain"}'

            def quick_plan(self, messages, schema):
                phases.append("quick")
                supplied = [card["tool_id"] for card in parse(messages[-1]["content"])["tools"]
                            if not card["tool_id"].startswith("math:")]
                if len(supplied) != QUICK_CHAIN_TOOL_LIMIT or relevant not in supplied:
                    raise AssertionError("Подходящий инструмент должен остаться в коротком плане.")
                return '{"status":"unavailable"}'

            def __call__(self, messages, schema):
                phases.append("full")
                supplied = [card["tool_id"] for card in parse(messages[-1]["content"])["tools"]
                            if not card["tool_id"].startswith("math:")]
                if len(supplied) != FULL_CHAIN_TOOL_LIMIT or relevant not in supplied:
                    raise AssertionError("У полного плана должен быть более широкий набор карточек.")
                return compact({"status": "planned", "steps": [
                    {"tool_id": relevant, "version": 1, "arguments": {"x": 8}},
                    {"tool_id": "math:multiply", "version": 1, "arguments": {"a": {"$result": 1}, "b": 3}},
                ]})

        class NamedModel:
            def route(self, messages, schema):
                if candidates(schema) != [relevant]:
                    raise AssertionError("Явное название должно сужать список до найденной карточки.")
                choice = {"operation": "tool_call", "tool_id": relevant, "version": 1, "arguments": {"x": "eight"}}
                if Draft202012Validator(schema).is_valid(choice):
                    raise AssertionError("Схема выбора должна сохранять тип аргумента известного инструмента.")
                return compact({**choice, "arguments": {"x": 8}})

            def __call__(self, *_):
                raise AssertionError("Ожидался один прямой вызов указанного инструмента.")

        with tempfile.TemporaryDirectory() as directory:
            library = SpaceLibrary(Path(directory) / "tools.sqlite")
            tools = Library(library.path)
            integer = {"type": "integer"}
            fields = {"version": 1, "input_schema": {"type": "object", "properties": {"x": integer},
                                                     "required": ["x"], "additionalProperties": False},
                      "output_schema": integer}
            for index in range(FULL_CHAIN_TOOL_LIMIT + 4):
                tools.save(f"decoy_{index:02}", {**fields, "tool_id": f"t_decoy_{index:02}", "name": f"Сводка {index}",
                                                   "description": "Обрабатывает сведения пакета.",
                                                   "source": "def run(arguments):\n    return arguments['x']"})
            tools.save("target", {**fields, "tool_id": relevant, "name": "Quarter fraction",
                                  "description": "Returns one fourth of a value.",
                                  "source": "def run(arguments):\n    return arguments['x'] // 4"})
            question = "Сначала возьми четверть числа 8, затем утрой этот результат."
            events = list(stream_events(question, Model(), library))
            named = list(stream_events('Вызови «Quarter fraction» с аргументами {"x":8}.', NamedModel(), library))
        self.assertEqual(phases, ["route", "route", "quick", "full"])
        self.assertEqual(events[-1]["numeric_result"], "6")
        self.assertEqual(named[-1]["numeric_result"], "2")

    def test_stream_updates_expanded_steps_with_first_failure_and_repair(self):
        bad = "def run(arguments):\n    return 0"
        corrected = "def run(arguments):\n    return sum(n*n for n in arguments['values'])"

        class Model:
            repair_source = corrected

            def __call__(self, messages, schema):
                fields = schema.get("anyOf", [schema])[0]["properties"]
                if "operation" in fields:
                    return '{"operation":"sum_squares","arguments":{"values":[3,4]}}'
                action = fields["action"]["const"]
                if action == "SEARCH_TOOL":
                    return '{"action":"SEARCH_TOOL","query":"sum squares"}'
                if action == "CREATE_TOOL":
                    return compact({"action": action, "name": "sum_squares", "description": "Сумма квадратов",
                                    "input_schema": SQUARES.input_schema, "output_schema": SQUARES.output_schema,
                                    "source": bad})
                ref = {"action": action, "tool_id": fields["tool_id"]["const"],
                       "version": fields["version"]["const"]}
                if action == "REPAIR_TOOL":
                    return compact({**ref, "source": self.repair_source})
                return compact({**ref, "arguments": {"values": [3, 4]}})

        with tempfile.TemporaryDirectory() as directory:
            library = SpaceLibrary(Path(directory) / "tools.sqlite")
            chunks = list(stream_events("Посчитай сумму квадратов 3 и 4.", Model(), library))
            search_started, search_running, search_done = [chunk for chunk in chunks
                                                            if chunk.get("title") in ("Ищу инструменты", "Подходящих инструментов нет")]
            self.assertEqual([search_started["status"], search_running["status"], search_done["status"]],
                             ["running", "running", "success"])
            self.assertEqual(search_started["id"], search_done["id"])
            self.assertNotIn("parent_id", search_done)
            group_started, group_done = [chunk for chunk in chunks if chunk.get("group")]
            self.assertEqual((group_started["status"], group_done["status"]), ("running", "success"))
            self.assertEqual((group_started["title"], group_done["title"]),
                             ("Создаю новый инструмент", "Создал и сохранил инструмент"))
            self.assertEqual(group_started["id"], group_done["id"])
            draft = next(chunk for chunk in chunks if chunk.get("title", "").startswith("Подготовил код"))
            self.assertEqual(draft["details"][0]["text"], bad)
            failed = next(chunk for chunk in chunks if chunk.get("status") == "error")
            started = next(chunk for chunk in chunks if chunk.get("id") == failed["id"])
            self.assertEqual(started["status"], "running")
            details = {detail["label"]: detail["text"] for detail in failed["details"]}
            self.assertEqual(details["Код инструмента"], bad)
            self.assertEqual(details["Вход"], '{"values":[-3,4]}')
            self.assertEqual((details["Ожидалось"], details["Получено"]), ("25", "0"))
            repair_start, repair = [chunk for chunk in chunks
                                    if chunk.get("title") in ("Исправляю функцию", "Исправил функцию")]
            self.assertEqual(repair_start["id"], repair["id"])
            self.assertEqual(repair["details"][0]["text"], corrected)
            run_start, run_done = [chunk for chunk in chunks
                                   if chunk.get("title") in ("Запускаю sum_squares", "Получил результат инструмента")]
            self.assertEqual(run_start["id"], run_done["id"])
            self.assertEqual((run_start["tool_name"], run_done["tool_name"]), ("sum_squares", "sum_squares"))
            self.assertEqual(run_done["details"][-1]["text"], "25")
            saved = next(chunk for chunk in chunks if chunk.get("title", "").startswith("Инструмент сохранён"))
            for child in (draft, started, failed, repair, saved):
                self.assertEqual(child["parent_id"], group_started["id"])
                self.assertLess(chunks.index(group_started), chunks.index(child))
                self.assertLess(chunks.index(child), chunks.index(group_done))
            self.assertTrue(chunks[-1]["ok"])
            self.assertIn("Сумма квадратов — 25", chunks[-1]["text"])
            reused = list(stream_events("Снова посчитай сумму квадратов 3 и 4.", Model(), library))
            match = next(chunk for chunk in reused if chunk.get("title") == "Нашёл инструменты · 1")
            self.assertEqual(match["details"][-1]["text"], corrected)
            self.assertTrue(reused[-1]["ok"])
            self.assertFalse(any(chunk.get("group") or "parent_id" in chunk for chunk in reused))

            broken = Model()
            broken.repair_source = bad
            empty = SpaceLibrary(Path(directory) / "empty.sqlite")
            rejected = list(stream_events("Посчитай сумму квадратов 3 и 4.", broken, empty))
            group = rejected[-2]
            self.assertTrue(group["group"])
            self.assertEqual(group["status"], "error")
            self.assertFalse(rejected[-1]["ok"])
            failures = [chunk for chunk in rejected if chunk.get("title") == "Тест не прошёл"]
            self.assertEqual([step["parent_id"] for step in failures], [group["id"], group["id"]])

    def test_export_seeds_live_chat_and_verified_tools_survive_reload(self):
        class Model:
            def __call__(self, messages, schema):
                fields = schema.get("anyOf", [schema])[0]["properties"]
                if "operation" in fields:
                    return '{"operation":"sum_squares","arguments":{"values":[3,4]}}'
                action = fields["action"]["const"]
                if action == "SEARCH_TOOL":
                    return '{"action":"SEARCH_TOOL","query":"sum squares"}'
                if action == "CREATE_TOOL":
                    return compact({
                        "action": action, "name": "sum_squares", "description": "Сумма квадратов",
                        "input_schema": SQUARES.input_schema, "output_schema": SQUARES.output_schema,
                        "source": "def run(arguments):\n    return sum(n*n for n in arguments['values'])",
                    })
                return compact({"action": action, "tool_id": fields["tool_id"]["const"],
                                "version": fields["version"]["const"], "arguments": {"values": [3, 4]}})

            def without_adapter(self, *_):
                raise AssertionError("У суммы квадратов уже есть эталон.")

        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            seed_path = root / "seed.sqlite"
            Library(seed_path).save("seed", {"tool_id": "t_seed", "version": 1, "name": "saved_example",
                                            "description": "Пример", "input_schema": {"type": "object"},
                                            "output_schema": {"type": "integer"},
                                            "source": "def run(arguments):\n    return 1"})
            with ZipFile(root / "MoonAI8b-qwen3.zip", "w") as archive:
                archive.write(seed_path, "tools.sqlite")

            snapshots = root / "snapshot.sqlite"
            api = SimpleNamespace(repo_info=lambda *args, **kwargs: SimpleNamespace(private=True, sha="latest"),
                                  upload_file=lambda **kwargs: shutil.copyfile(kwargs["path_or_fileobj"], snapshots))
            with patch("deploy.zerogpu.space_state.HfApi", return_value=api), patch(
                "deploy.zerogpu.space_state.hf_hub_download",
                return_value=str(snapshots),
            ):
                seeded = SpaceLibrary.load(root / "first", root)
                self.assertEqual(Library(seeded.path).find("seed")["tool_id"], "t_seed")
                connected = SpaceLibrary(seeded.path, "owner/private-state", "test-token")
                chunks = list(stream_reply("Посчитай сумму квадратов трёх и четырёх.", Model(), connected))
                final = chunks[-1]
                labels = ("Разобрал запрос", "Подходящих инструментов нет", "Создал и сохранил инструмент",
                          "Проверки пройдены · 4/4",
                          "Получил результат инструмента", "Инструмент сохранён",
                          "Обновил копию библиотеки", "Сумма квадратов — 25")
                positions = [final.index(label) for label in labels]
                self.assertEqual(positions, sorted(positions))
                self.assertTrue(any("Запускаю sum_squares" in chunk and "Инструмент сохранён" not in chunk
                                    for chunk in chunks[:-1]))
                self.assertNotIn("Разбираю запрос", final)
                self.assertNotIn("Запускаю sum_squares", final)
                restored = SpaceLibrary.load(root / "second", root, state_repo="owner/private-state", token="test-token")
                (tool,) = Library(restored.path).search("sum squares", SQUARES)
                self.assertTrue(all(check["passed"] for check in tool["checks"]))
                again = list(stream_reply("Теперь найди сумму квадратов 3 и 4.", Model(), restored))[-1]
                self.assertIn("Получил результат инструмента", again)
                self.assertIn("Сумма квадратов — 25", again)
                self.assertNotIn("Создаю новый инструмент", again)
