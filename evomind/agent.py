import ast
import json
import re
import sqlite3
from contextlib import closing
from dataclasses import dataclass
from uuid import uuid4

from jsonschema import Draft202012Validator, ValidationError
from pydantic_monty import MontyConversionError, MontyRuntimeError, MontySyntaxError, MontyTypingError

from evomind.protocol import ModelResponseError, action_schema, compact, parse


LIMITS = {"max_feed_duration_secs": 0.5, "max_memory": 2_000_000,
          "max_recursion_depth": 64, "max_suspensions": 32, "max_total_sleep_secs": 0.0}
TOOL_ERRORS = (ValidationError, ValueError, MontyConversionError,
               MontyRuntimeError, MontySyntaxError, MontyTypingError)
PUBLIC_INFO_FIELDS = ("tool_id", "version", "name", "description")
CATALOG_FIELDS = (*PUBLIC_INFO_FIELDS, "input_schema", "output_schema")
COMPUTE_WORKFLOW_KIND = "compute_workflow"


class ToolVerificationError(RuntimeError):
    """A generated implementation still fails its contract after repair."""


@dataclass(frozen=True)
class Contract:
    operation: str
    input_schema: dict
    output_schema: dict
    probes: tuple
    reference: str | None = None
    runtime_arguments: bool = False
    verification: str | None = None
    accepts_wider_integer_range: bool = False
    search_query: str | None = None


def _accepts_wider_integer_range(available, expected):
    field, = expected["required"]
    wanted = expected["properties"][field]
    fields = available.get("properties")
    offered = fields.get(field) if isinstance(fields, dict) else None
    if not isinstance(offered, dict) or offered.get("type") != "integer":
        return False
    if {**expected, "properties": {field: offered}} != available or offered.keys() - {"type", "minimum", "maximum"}:
        return False
    minimum, maximum = offered.get("minimum", float("-inf")), offered.get("maximum", float("inf"))
    return (type(minimum) in (int, float) and type(maximum) in (int, float)
            and minimum <= wanted["minimum"] <= wanted["maximum"] <= maximum)


def parse_tool_record(raw):
    if not isinstance(raw, str):
        raise ValueError("Запись инструмента должна содержать JSON.")
    tool = parse(raw)
    if not isinstance(tool, dict):
        raise ValueError("Запись инструмента должна быть объектом JSON.")
    for field in ("tool_id", "name", "description"):
        if not isinstance(tool.get(field), str):
            raise ValueError(f"У инструмента отсутствует поле {field}.")
    if type(tool.get("version")) is not int or tool["version"] < 1:
        raise ValueError("В записи указана неверная версия инструмента.")
    compact(tool).encode("utf-8")
    return tool


def readable_tool_record(raw):
    try:
        return parse_tool_record(raw)
    except (ValueError, RecursionError):
        return None


def generated_python(source):
    """Recover doubly escaped line separators only when the result parses as Python."""
    if r"\n" not in source:
        return source
    lines = source.splitlines(keepends=True)
    candidate = source
    for _ in range(min(len(source), 256)):
        try:
            ast.parse(candidate)
            return candidate
        except SyntaxError as error:
            if error.msg != "unexpected character after line continuation character" or not error.offset:
                break
            row, col = error.lineno - 1, error.offset - 2
            escape = next((key for key in (r"\r\n", r"\n", r"\t") if col >= 0 and lines[row].startswith(key, col)), None)
            if escape is None:
                break
            value = "\t" if escape == r"\t" else "\n"
            lines[row] = lines[row][:col] + value + lines[row][col + len(escape):]
            candidate = "".join(lines)
            lines = candidate.splitlines(keepends=True)
        except (ValueError, RecursionError):
            break
    # Some generators escape every quote as well as every newline a second time.
    try:
        candidate = json.loads('"' + source + '"')
        if json.dumps(candidate, ensure_ascii=False)[1:-1] == source:
            ast.parse(candidate)
            return candidate
    except (SyntaxError, ValueError, RecursionError):
        pass
    return source


def _has_tool_source(tool):
    return (isinstance(tool.get("source"), str)
            and all(isinstance(tool.get(field), dict) for field in ("input_schema", "output_schema")))


class Library:
    def __init__(self, path):
        self.path = path
        with closing(sqlite3.connect(path)) as db, db:
            db.execute("CREATE TABLE IF NOT EXISTS tools (operation TEXT PRIMARY KEY, record TEXT NOT NULL)")

    def find(self, operation):
        with closing(sqlite3.connect(self.path)) as db:
            row = db.execute("SELECT record FROM tools WHERE operation = ?", (operation,)).fetchone()
        return parse(row[0]) if row else None

    def iter_versions(self, tool_id):
        uri = self.path.resolve().as_uri() + "?mode=ro"
        with closing(sqlite3.connect(uri, uri=True)) as db:
            for (raw,) in db.execute("SELECT record FROM tools"):
                tool = readable_tool_record(raw)
                if tool is not None and tool["tool_id"] == tool_id:
                    yield tool

    def find_version(self, tool_id, version):
        with closing(self.iter_versions(tool_id)) as records:
            return next((tool for tool in records if tool["version"] == version), None)

    def save(self, operation, tool):
        with closing(sqlite3.connect(self.path)) as db, db:
            db.execute("INSERT INTO tools VALUES (?, ?)", (operation, compact(tool)))

    def save_revision(self, original, updated):
        with closing(sqlite3.connect(self.path)) as db, db:
            db.execute("BEGIN IMMEDIATE")
            for operation, raw in db.execute("SELECT operation, record FROM tools WHERE operation NOT LIKE '@revision:%'"):
                current = readable_tool_record(raw)
                if current is None or current["tool_id"] != original["tool_id"]:
                    continue
                if current != original:
                    break
                archive = f"@revision:{current['tool_id']}:{current['version']}"
                db.execute("INSERT INTO tools VALUES (?, ?)", (archive, raw))
                db.execute("UPDATE tools SET record=? WHERE operation=?", (compact(updated), operation))
                return
            raise ValueError("Инструмент уже изменился. Открой актуальную версию.")

    def seed(self, previous):
        uri = previous.resolve().as_uri() + "?mode=ro"
        with closing(sqlite3.connect(uri, uri=True)) as source:
            rows = source.execute("SELECT operation, record FROM tools").fetchall()
        with closing(sqlite3.connect(self.path)) as db, db:
            db.execute("BEGIN IMMEDIATE")
            if db.execute("SELECT 1 FROM tools LIMIT 1").fetchone() is None:
                db.executemany("INSERT INTO tools VALUES (?, ?)", rows)

    def search(self, query, contract=None, limit=5, *, exclude_candidate=None):
        with closing(sqlite3.connect(self.path)) as db:
            rows = db.execute("SELECT operation, record FROM tools WHERE operation NOT LIKE '@revision:%' ORDER BY operation").fetchall()
        words = _words(query)
        matches = []
        for key, raw in rows:
            tool = readable_tool_record(raw)
            if (tool is None or tool.get("kind") in ("web_workflow", COMPUTE_WORKFLOW_KIND)
                    or not _has_tool_source(tool)):
                continue
            if contract:
                if tool["output_schema"] != contract.output_schema:
                    continue
                inputs = tool["input_schema"]
                if inputs != contract.input_schema and not (contract.accepts_wider_integer_range and
                                                            _accepts_wider_integer_range(inputs, contract.input_schema)):
                    continue
            if exclude_candidate is not None and exclude_candidate(tool):
                continue
            descriptions = (key, tool["name"], tool["description"], tool.get("search_query"))
            text = " ".join(part for part in descriptions if isinstance(part, str))
            matches.append((len(words & _words(text)), tool))
        matches.sort(key=lambda match: -match[0])
        return [tool for _, tool in matches[:limit]]


def _words(text):
    return set(re.findall(r"[^\W_]{3,}", text.casefold()))


def read_tool_inventory(path, *, with_schemas=False, archived=False):
    if not path.is_file():
        return [], 0
    cards = []
    unreadable = 0
    fields = (*CATALOG_FIELDS, "kind") if with_schemas else PUBLIC_INFO_FIELDS
    uri = path.resolve().as_uri() + "?mode=ro"
    condition = "operation LIKE '@revision:%'" if archived else "operation NOT LIKE '@revision:%'"
    with closing(sqlite3.connect(uri, uri=True)) as db:
        for (raw,) in db.execute(f"SELECT record FROM tools WHERE {condition} ORDER BY operation"):
            tool = readable_tool_record(raw)
            if tool is None:
                unreadable += 1
            elif not with_schemas or _has_tool_source(tool):
                cards.append({key: tool[key] for key in fields if key in tool})
    return cards, unreadable


def list_saved_tools(path, *, with_schemas=False, archived=False):
    cards, _ = read_tool_inventory(path, with_schemas=with_schemas, archived=archived)
    return cards


def _reference(tool):
    return {field: tool[field] for field in ("tool_id", "version")}


def _bound_reference(tool):
    return {field: {"const": value} for field, value in _reference(tool).items()}


def run_tool(pool, tool, arguments):
    Draft202012Validator(tool["input_schema"]).validate(arguments)

    def discard_output(*_):
        pass

    with pool.checkout(limits=LIMITS) as session:
        session.feed_run(tool["source"], print_callback=discard_output)
        result = session.feed_run("run(arguments)", inputs={"arguments": arguments}, print_callback=discard_output)
    Draft202012Validator(tool["output_schema"]).validate(result)
    compact(result)
    return result


def same_json_value(expected, actual):
    return Draft202012Validator({"const": expected}).is_valid(actual)


def _check(pool, tool, probes, *, stop_on_failure):
    for arguments, expected in probes:
        result = {"arguments": arguments, "expected": expected, "passed": False}
        try:
            actual = run_tool(pool, tool, arguments)
            result.update(actual=actual, passed=same_json_value(expected, actual))
        except TOOL_ERRORS as error:
            result["error"] = str(error)[:500]
        yield result
        if stop_on_failure and not result["passed"]:
            break


class _Turn:
    def __init__(self, generate, system, question, events):
        self.generate = generate
        self.messages = [{"role": "system", "content": system}, {"role": "user", "content": question}]
        self.events = events

    def ask(self, action, note="", **constraints):
        return self.choose((action_schema(action, **constraints),), note)

    def choose(self, choices, note):
        names = list(dict.fromkeys(schema["properties"]["action"]["const"] for schema in choices))
        schema = choices[0] if len(choices) == 1 else {"anyOf": list(choices)}
        instruction = f"\n\nДопустимые действия — {', '.join(names)}. {note}"
        prompt = [{"role": "system", "content": self.messages[0]["content"] + instruction},
                  *self.messages[1:]]
        show_progress = len(names) == 1 and names[0] in ("SEARCH_TOOL", "CREATE_TOOL", "REPAIR_TOOL")
        validator = Draft202012Validator(schema)
        for attempt in (1, 2):
            if show_progress:
                self.events.append({"actor": "runtime", "action": "MODEL_STEP_STARTED", "step_action": names[0]})
            raw = self.generate(prompt, schema)
            event = {"actor": "model", "allowed_actions": names, "raw": raw}
            try:
                decision = parse(raw)
                validator.validate(decision)
                if decision["action"] in ("CREATE_TOOL", "REPAIR_TOOL"):
                    decision["source"] = generated_python(decision["source"])
                formatted = compact(decision)
            except (ValueError, ValidationError, RecursionError) as error:
                detail = error.message if isinstance(error, ValidationError) else str(error)
                self.events.append({**event, "action": "MODEL_RESPONSE_REJECTED", "error": detail[:250],
                                    "retrying": attempt == 1})
                if attempt == 2:
                    raise ModelResponseError(f"Модель дважды вернула неверный формат для действия "
                                             f"{', '.join(names)}. {detail[:250]}") from error
                prompt += [{"role": "assistant", "content": raw[:2000]},
                           {"role": "tool", "content": compact({"error": detail[:250],
                             "instruction": "Верни исправленный JSON целиком по той же схеме."})}]
                continue
            self.events.append({**event, "action": decision["action"]})
            self.messages.append({"role": "assistant", "content": formatted})
            return decision

    def observe(self, action, *, trace=None, **data):
        observation = {"action": action, **data}
        self.events.append({"actor": "runtime", **observation, **(trace or {})})
        self.messages.append({"role": "tool", "content": compact(observation)})


def answer_direct(question, *, generate, system, events):
    turn = _Turn(generate, system, question, events)
    return turn.choose((action_schema("ANSWER"), action_schema("ABORT")),
                       "Ответь на разовый вопрос обычным текстом в ANSWER. "
                       "Начни с прямого ответа в одном предложении. Добавь короткое пояснение по необходимости. "
                       "Если пользователь разрешил выбрать числа для расчёта, назови выбранные исходные данные "
                       "и правило вычисления, затем выведи искомый результат. Если для расчёта нужны исходные "
                       "данные и выбор не разрешён, спроси их у пользователя. "
                       "Для этой операции проверенного инструмента нет. Если пользователь просит "
                       "создать или сохранить инструмент, объясни в ABORT, что для сохранения "
                       "нужны независимые примеры с ожидаемыми результатами.")


def _create_schema(contract):
    return action_schema(
        "CREATE_TOOL",
        input_schema={"const": contract.input_schema},
        output_schema={"const": contract.output_schema},
    )


def _execute_schema(tool, contract):
    arguments_schema = {"const": {}} if contract.runtime_arguments else contract.input_schema
    return action_schema("EXECUTE_TOOL", **_bound_reference(tool), arguments=arguments_schema)


def _test_tool(turn, action, tool, contract, pool, *, request_case=None):
    turn.events.append({"actor": "runtime", "action": "TOOL_CHECKING", "test_action": action,
                        **_reference(tool), "name": tool["name"], "source": tool["source"]})
    checks = list(_check(pool, tool, contract.probes, stop_on_failure=contract.reference is not None))
    failed = [check for check in checks if not check["passed"]]
    tests = {"passed": len(checks) - len(failed), "failed": len(failed), "total": len(contract.probes),
             "counterexample": failed[0] if failed else None}
    if not failed and request_case is not None:
        request_check, = _check(pool, tool, (request_case,), stop_on_failure=True)
        if not request_check["passed"]:
            failed.append({**request_check, "request_input": True})
            tests.update(request_failed=True, counterexample=failed[0])
    if action in ("CREATE_TOOL", "REPAIR_TOOL") and len(failed) > 1:
        tests["additional_counterexamples"] = failed[1:2]
    turn.observe(action, **_reference(tool), status="tests_failed" if failed else "tests_passed",
                 tests=tests)
    return checks, failed


def revise_saved_tool(generate, system, question, library, ref, pool, events):
    original = library.find_version(ref["tool_id"], ref["version"])
    if not original or original.get("kind") in ("compute_workflow", "web_workflow", "builtin_web"):
        raise ValueError("Редактировать можно сохранённую вычислительную функцию.")
    probes = [(case["arguments"], case["expected"]) for case in original.get("checks", [])
              if case.get("passed") and isinstance(case.get("arguments"), dict) and "expected" in case]
    if not probes:
        raise ValueError("Для этой версии нет сохранённых эталонных проверок.")
    context = {field: original[field] for field in (*CATALOG_FIELDS, "source")}
    turn = _Turn(generate, system, question + "\nТекущая реализация: " + compact(context), events)
    edit = turn.ask("REPAIR_TOOL", "Выполни запрошенную правку Python-функции run(arguments). Сохрани схемы и "
                    "поведение на прежних тестах. Верни полный исходный код.", **_bound_reference(original))
    if edit["source"].strip() == original["source"].strip():
        raise ValueError("Модель вернула прежний код. Новая версия не создана.")
    candidate = {**original, "source": edit["source"], "version": original["version"] + 1}
    contract = Contract(original["name"], original["input_schema"], original["output_schema"], probes)
    checks, failed = _test_tool(turn, "REPAIR_TOOL", candidate, contract, pool)
    if failed:
        raise ValueError(f"Правка не прошла проверки ({len(checks) - len(failed)}/{len(probes)}).")
    candidate["checks"] = checks
    library.save_revision(original, candidate)
    turn.observe("SAVE_TOOL", **_reference(candidate), status="saved")
    return candidate


def _create_verified(turn, draft, contract, pool, *, request_case=None):
    tool = {k: v for k, v in draft.items() if k != "action"}
    tool.update(tool_id=f"t_{uuid4().hex[:12]}", version=1)
    turn.events.append({"actor": "runtime", "action": "TOOL_DRAFT", "name": tool["name"],
                        "source": tool["source"], "tests": len(contract.probes)})
    for action in ("CREATE_TOOL", "REPAIR_TOOL"):
        checks, failed = _test_tool(turn, action, tool, contract, pool, request_case=request_case)
        if not failed:
            return {**tool, "checks": checks}
        if action == "CREATE_TOOL":
            repair = turn.ask("REPAIR_TOOL", "Исправь все показанные контрпримеры с учётом требований задачи "
                              "и верни полный исходник. Входная и выходная схемы сохранены.",
                              **_bound_reference(tool))
            tool = {**tool, "version": tool["version"] + 1, "source": repair["source"]}
    first = failed[0]
    detail = first.get("error", "")
    if "actual" in first:
        detail = f"ожидалось {compact(first['expected'])[:400]}, получено {compact(first['actual'])[:400]}"
    if first.get("request_input"):
        raise ToolVerificationError(f"После ремонта инструмент ошибся на данных запроса {compact(first['arguments'])[:400]}. "
                                    f"{detail}")
    raise ToolVerificationError(
        f"После ремонта прошло {len(checks) - len(failed)}/{len(contract.probes)} проверок. "
        f"Первый сбой для {compact(first['arguments'])[:400]}. {detail}"
    )


def _resolve_tool(turn, candidates, contract, pool, *, request_case=None):
    create = _create_schema(contract)
    publish = (f"Для нового инструмента входная схема {compact(contract.input_schema)}, "
               f"выходная схема {compact(contract.output_schema)}. "
               "Реализуй общий расчёт для любых допустимых данных в run(arguments).")
    invoke_note = ("В JSON действия EXECUTE_TOOL укажи arguments={}. Перед вызовом Python-функции "
                   "EvoMind подставит объект по входной схеме в run(arguments)."
                   if contract.runtime_arguments else
                   "Извлеки данные из текущего запроса в arguments. Сохрани порядок элементов.")
    choice = selected = None
    ranked = candidates
    if not (contract.search_query is not None and contract.reference and contract.runtime_arguments):
        note = ("Если в результатах поиска есть инструмент для этой операции, выбери его. "
                f"{invoke_note} Если подходящего инструмента нет, создай новый. {publish}"
                if candidates else publish)
        choice = turn.choose((*(_execute_schema(tool, contract) for tool in candidates), create), note)
        if choice["action"] == "EXECUTE_TOOL":
            selected = _reference(choice)
            ranked = sorted(candidates, key=lambda tool: _reference(tool) != selected)
    for tool in ranked:
        _, failed = _test_tool(turn, "EXECUTE_TOOL", tool, contract, pool, request_case=request_case)
        if failed:
            continue
        if not contract.runtime_arguments and _reference(tool) != selected:
            choice = turn.choose((_execute_schema(tool, contract),),
                                 "Инструмент прошёл проверку для этой операции. " + invoke_note)
        return tool, choice, False

    if choice is None or selected:
        note = "Найденные инструменты не прошли проверку для задачи. " + publish if candidates else publish
        choice = turn.choose((create,), note)
    tool = _create_verified(turn, choice, contract, pool, request_case=request_case)
    invoke = None if contract.runtime_arguments else turn.choose((_execute_schema(tool, contract),), invoke_note)
    return tool, invoke, True


def solve(question, arguments, expected, *, contract, library, pool, generate, system, events,
          format_answer=None, include_source=False, exclude_candidate=None):
    if not contract.probes:
        raise ValueError("Для операции нужны независимые проверки")
    turn = _Turn(generate, system, question, events)
    query = contract.search_query
    if query is None:
        search = turn.ask("SEARCH_TOOL", "Назови операцию короткими ключевыми словами по-русски и по-английски. "
                          "Числа и данные конкретного запроса в поиск не включай.",
                          query={"type": "string", "minLength": 1, "maxLength": 180})
        query = search["query"]
    else:
        turn.messages.append({"role": "assistant", "content": compact({"action": "SEARCH_TOOL", "query": query})})
    candidates = library.search(query, contract, exclude_candidate=exclude_candidate)
    cards = [{**{key: tool[key] for key in CATALOG_FIELDS}, "status": "saved"} for tool in candidates]
    sources = [{"name": tool["name"], "source": tool["source"]} for tool in candidates]
    turn.observe("SEARCH_TOOL", trace={"sources": sources}, query=query, matches=cards)
    request_case = None
    if (contract.runtime_arguments and (contract.reference or contract.verification)
            and all(not same_json_value(probe, arguments) for probe, _ in contract.probes)):
        request_case = (arguments, expected)
    tool, decision, created = _resolve_tool(turn, candidates, contract, pool, request_case=request_case)

    ref = _reference(tool)
    runtime_arguments = arguments if contract.runtime_arguments else decision["arguments"]
    if not same_json_value(arguments, runtime_arguments):
        turn.observe("EXECUTE_TOOL", **ref, status="wrong_arguments", arguments=decision["arguments"])
        raise ValueError("Модель передала данные, отличающиеся от запроса")
    events.append({"actor": "runtime", "action": "TOOL_STARTED", **ref, "name": tool["name"],
                   "source": tool["source"], "arguments": runtime_arguments})
    try:
        result = run_tool(pool, tool, runtime_arguments)
    except TOOL_ERRORS as error:
        turn.observe("EXECUTE_TOOL", **ref, status="failed", error=str(error)[:500])
        raise
    turn.observe("EXECUTE_TOOL", **ref, status="ok", arguments=runtime_arguments, result=result)
    if not same_json_value(expected, result):
        raise ValueError(f"Контроль результата не пройден: получено {result!r}, ожидалось {expected!r}")
    if created:
        record = {**tool, "search_query": query}
        if contract.reference:
            record["reference"] = contract.reference
        if contract.verification:
            record["verification"] = contract.verification
        library.save(tool["tool_id"], record)
        turn.observe("SAVE_TOOL", **ref, status="saved")
    answer = format_answer(result) if format_answer else f"Результат — {compact(result)}."
    turn.observe("ANSWER", text=answer)
    outcome = {**ref, "created": created, "result": result, "answer": answer,
               "tool_name": tool["name"], "test_count": len(contract.probes)}
    if include_source:
        outcome["source"] = tool["source"]
    return outcome
