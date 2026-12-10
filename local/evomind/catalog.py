import json
import re
from dataclasses import dataclass
from decimal import Decimal
from math import isfinite
from typing import Callable

from jsonschema import Draft202012Validator, ValidationError
from pydantic_monty import Monty

from evomind.agent import TOOL_ERRORS, Contract, Library, answer_direct, list_saved_tools, revise_saved_tool, solve
from evomind.arithmetic import REQUEST as ARITHMETIC_REQUEST
from evomind.arithmetic import exact_binary_formula, exact_chain_formula, fraction_formula, literal_formula, solve_expression
from evomind.card_design import CardDesignError, render_portfolio, revise_card
from evomind.demo import CONTRACT as PURCHASE, SYSTEM, lots
from evomind.library_view import VIEW_CONTRACT, VIEW_INSTRUCTIONS, expected_view, format_cards
from evomind.math_tools import COMPUTE_TOOLS, literal_binary_request, literal_interval_pair, literal_linked_request
from evomind.planner import PlanRejected, normalize_tool_schema, plan_tool
from evomind.protocol import EventLog, compact, parse
from evomind.references import ROMAN_RESULT_REQUEST, integer_references
from evomind.tool_chain import COMPUTE_CARDS, MAX_STEPS, PLAN_RESULT_TYPES, RESULT_PATH, run_chain, run_tool_call
from evomind.tool_details import (
    DETAIL_CONTRACT, DETAIL_FIELDS, DETAIL_INSTRUCTIONS, expected_details, format_details, pick_tool,
)
from evomind.tool_selection import ROUTE_TOOL_LIMIT, select_tool_cards
from evomind.ui_customization import (
    APPEARANCE_INSTRUCTIONS, APPEARANCE_SCHEMA, HISTORY_TRASH_REQUEST, LIBRARY_BUTTON_REQUEST, UIEditRejected, plan_ui_edits,
    new_widget_request, preview_widget_target, revise_widget,
)
from evomind.web_tools import GITHUB_PROFILE


CATALOG_MENTION = re.compile(r"\b(?:библиотек\w*|каталог\w*|list_tools|catalog_view|view_library|tool library)\b")
INVENTORY_REQUEST = re.compile(
    r"\b(?:список|какие|перечисли\w*|все\s+доступн\w*)\b[^.!?;\n]{0,40}\bинструмент\w*\b"
)
CREATE_REQUEST = re.compile(
    r"\b(?:создай|сохрани|сделай|добавь|запомни|напиши)(?:те)?\b"
    r"[^.!?;\n]{0,60}\b(?:инструмент|функци)\w*\b"
    r"|\b(?:create|save|build|write)\b[^.!?;\n]{0,60}\b(?:tool|function)\b",
    re.IGNORECASE,
)
PREVIEW_REVISION = re.compile(
    r"\b(?:сделай|переделай|доработай|переработай|обнови|измени|оформи|перекрась|поменяй)\b"
    r"(?:\s+е[её]\b|[^.!?\n]{0,65}\b(?:эт(?:у|ой|от|ого|о)|предыдущ\w*|прошл\w*|готов\w*)\s+"
    r"(?:карточк\w*|превью|предпросмотр\w*)\b)",
    re.IGNORECASE,
)
SOURCE_REQUEST = re.compile(
    r"\b(?:скинь|покажи|пришли|выведи|дай|приведи|show|send)(?:те)?\b"
    r"[^.!?;\n]{0,30}\b(?:код|исходник\w*|source|code)\b",
    re.IGNORECASE,
)
TOOL_REFERENCE = re.compile(r"\b(?:инструмент\w*|библиотек\w*|каталог\w*|tools?|t_[a-z0-9_]+)\b", re.IGNORECASE)
DETAIL_REQUEST = re.compile(r"\b(?:подробн\w*|детальн\w*|детали)\b", re.IGNORECASE)
APPLY_ARGUMENTS = re.compile(
    r"\b(?:примени(?:те)?(?:\s+его)?\s+к|вызови(?:те)?(?:\s+его)?\s+с\s+аргументами)\s+"
    r"(\{.*\})\s*[.!?]?\s*\Z", re.IGNORECASE | re.DOTALL,
)
NAMED_TOOL_ARGUMENTS = re.compile(
    r"(?:примени|запусти|вызови)(?:те)?\s+инструмент\s+(?P<name>[^\r\n]+?)\s+"
    r"(?:к|с\s+аргументами)\s*(?P<arguments>\{.*\})\s*[.!?]?",
    re.IGNORECASE | re.DOTALL,
)
NAMED_TOOL_VERSION = re.compile(
    r"(?P<name>.+?)(?:\s*,\s*|\s+)(?:v\s*|верси[яи]\s+)(?P<version>[0-9]+)\s*,?", re.IGNORECASE,
)
TURN_CITATION = (
    r"(?:(?P<ordinal>[а-яё]+)\s+(?:ответа|хода)\b|"
    r"(?:ответа|хода)(?:\s*[№#]\s*|\s+(?:номер\s+)?)(?P<number>[1-9][0-9]*)(?!\w))"
)
APPLY_PREVIOUS_RESULT = re.compile(
    r"(?:примени|запусти|вызови)(?:те)?\s+инструмент\s+(?P<name>[^\n]+?)\s+"
    r'к\s+(?:результату|полю\s+(?P<field>«[^«»\r\n]*»|"(?:[^"\\\r\n]|\\.)*"|[^\s"«»]+)'
    r"(?:\s+(?:из\s+)?результата)?)\s+"
    rf"(?:предыдущего\s+(?:ответа|хода)|{TURN_CITATION})\s*[.!?]?",
    re.IGNORECASE,
)
SEQUENCE_TOKENS = re.compile(
    r'«[^»]*»|"(?:[^"\\]|\\.)*"|(?P<connector>[,.;]\s*(?:а\s+)?(?:затем|потом|после\s+(?:этого|чего))\s+)',
    re.IGNORECASE | re.DOTALL,
)
ARITHMETIC_CONJUNCTION = re.compile(
    r"\s+и\s+(?=(?:удвой|утрой|умножь|раздели|возведи|прибавь|прибавьте|вычти)(?:те)?\b)", re.IGNORECASE,
)
REPEAT_COUNT_KIND = r"(?:знаков|символов|букв|повторений(?:\s+строки)?)"
EXPLICIT_TEXT_OUTPUT = re.compile(
    rf"^(?:напечатай|выведи|верни)(?:те)?\s+столько\s+{REPEAT_COUNT_KIND}\b"
    r"|\b(?:в\s+виде\s+строки|римскими\s+цифрами|в\s+римские\s+цифры|число\s+словами)\s*[.!?]?\s*$",
    re.IGNORECASE,
)
REPEAT_RESULT_CHARACTERS = re.compile(
    rf"(?:напечатай|выведи|верни)(?:те)?\s+столько\s+{REPEAT_COUNT_KIND}\s+"
    r'(?:«(?P<angle>[^«»\r\n]+)»|"(?P<quoted>[^"\\\r\n]+)")\s*,\s*сколько\s+(?:получилось|вышло)\s*[.!?]?',
    re.IGNORECASE,
)
SUM_INTERVAL_WIDTHS = re.compile(
    r"(?:сложи(?:те)?\s+(?:их|обе\s+ширины)|найди(?:те)?\s+(?:их\s+сумму|сумму\s+ширин))\s*[.!?]?",
    re.IGNORECASE,
)
RESULT_TURN = re.compile(rf"\b(?P<result>результат[ау]?)\s+{TURN_CITATION}", re.IGNORECASE)
ORDINAL_TURNS = ("перв", "втор", "трет", "четверт", "пят", "шест", "седьм", "восьм", "девят", "десят")
MATH_NAMES = {tool_id: tool["name"] for tool_id, tool in COMPUTE_TOOLS.items()}


LIST_SCHEMA = {
    "type": "object",
    "properties": {"values": {"type": "array", "items": {"type": "integer"}}},
    "required": ["values"], "additionalProperties": False,
}


@dataclass(frozen=True)
class Operation:
    contract: Contract
    description: str
    oracle: Callable
    format_answer: Callable
    explanation: str = ""


def _values(*values):
    return {"values": list(values)}


def _purchase(args):
    batches = args["lots"]
    return sum(lot["price"] * lot["quantity"] for lot in batches) / sum(lot["quantity"] for lot in batches)


SQUARES = Contract("sum_squares", LIST_SCHEMA, {"type": "integer"}, (
    (_values(-3, 4), 25), (_values(1, 2, 3), 14), (_values(), 0), (_values(-6), 36),
))
ABSOLUTE = Contract("sum_absolute", LIST_SCHEMA, {"type": "integer"}, (
    (_values(-3, 4), 7), (_values(1, 2, 3), 6), (_values(), 0), (_values(-6), 6),
))
OPERATIONS = {
    PURCHASE.operation: Operation(PURCHASE, "Средневзвешенная цена единицы по партиям с ценой и количеством.",
                                  _purchase, lambda x: f"Средняя цена — {x:g} ₽ за штуку.",
                                  "Я разделил общую стоимость покупки на количество штук."),
    SQUARES.operation: Operation(SQUARES, "Сумма квадратов чисел из списка. Квадрат каждого числа складывается.",
                                  lambda a: sum(int(x) ** 2 for x in a["values"]),
                                  lambda x: f"Сумма квадратов — {x:g}.",
                                  "Я возвёл каждое число в квадрат и сложил результаты."),
    ABSOLUTE.operation: Operation(ABSOLUTE, "Сумма модулей чисел из списка. Берётся абсолютное значение каждого числа.",
                                   lambda a: sum(abs(int(x)) for x in a["values"]),
                                   lambda x: f"Сумма модулей — {x:g}.",
                                   "Я взял модуль каждого числа и сложил результаты."),
}
CASES = (
    ("weighted_unit_price", "Рассчитай среднюю цену за штуку по партиям. Три штуки по 40 ₽ и одна по 80 ₽.",
     lots((40, 3), (80, 1)), 50),
    ("sum_squares", "Посчитай сумму квадратов чисел -2, 5 и 1.", _values(-2, 5, 1), 30),
    ("sum_absolute", "Найди сумму абсолютных значений чисел -2, 5 и -1.", _values(-2, 5, -1), 8),
    ("sum_squares", "Возведи каждое из чисел -4, 0, 3 в квадрат и сложи результаты.", _values(-4, 0, 3), 25),
    ("sum_absolute", "Возьми модули чисел -7, 0, 2 и сложи их.", _values(-7, 0, 2), 9),
    ("weighted_unit_price", "Сколько в среднем стоила штука при покупке двух по 20 ₽ и трёх по 35 ₽?",
     lots((20, 2), (35, 3)), 29),
)


def _reference_operation(summary, contract):
    answers = {row["n"]: value for row, value in contract.probes}
    return Operation(contract, summary, lambda args: answers[args["n"]], str)


def _route_schema(operation, arguments=None):
    fields = {"operation": {"const": operation}}
    if arguments is not None:
        fields["arguments"] = arguments
    return {"type": "object", "properties": fields, "required": list(fields), "additionalProperties": False}


def _routing_shape(schema):
    if not isinstance(schema, dict):
        return schema
    kind = schema.get("type")
    if schema.keys() == {"type"} and isinstance(kind, str):
        return kind
    properties = schema.get("properties")
    required = schema.get("required", [])
    if (kind == "object" and isinstance(properties, dict) and schema.get("additionalProperties") is False
            and isinstance(required, list)
            and schema.keys() <= {"type", "properties", "required", "additionalProperties"}):
        fields = {name: _routing_shape(field) for name, field in properties.items()}
        optional = [name for name in properties if name not in required]
        return {"properties": fields, "optional": optional} if optional else {"properties": fields}
    return schema


def _routing_card(card):
    fields = {key: card[key] for key in ("tool_id", "version", "name", "description")}
    return {**fields, "arguments": _routing_shape(card["input_schema"]), "result": _routing_shape(card["output_schema"])}


def _tool_call_schema(card):
    schema = _route_schema("tool_call")
    tool_id = card["tool_id"]
    arguments = card["input_schema"]
    if tool_id not in COMPUTE_TOOLS:
        try:
            normalize_tool_schema(arguments)
        except PlanRejected:
            arguments = {"type": "object", "additionalProperties": True}
    fields = {"tool_id": {"const": tool_id}, "version": {"const": card["version"]}, "arguments": arguments}
    schema["properties"].update(fields)
    output = card["output_schema"]
    if not isinstance(output, dict) or output.get("type") not in ("number", "integer", "boolean", "string", "null"):
        schema["properties"]["result_path"] = RESULT_PATH
    schema["required"].extend(fields)
    return schema


def direct_messages(question, previous):
    messages = [{"role": "system", "content": "Ты EvoMind. Ответь на языке пользователя в запрошенном формате."}]
    if previous:
        for turn in [*previous.get("earlier", []), previous]:
            messages.extend([{"role": "user", "content": turn["question"]},
                             {"role": "assistant", "content": turn["answer"]}])
    return [*messages, {"role": "user", "content": question}]


def _with_previous_turn(question, previous_turn):
    if previous_turn is None:
        return question
    return (f"Предыдущий ход для справки {compact(previous_turn)}. "
            "В earlier могут быть более ранние завершённые ходы с номером turn. "
            "Если текущий запрос ссылается на прежний ответ, используй его готовый результат result как вход. "
            "В result хранится точное значение в JSON. "
            f"Действия определяет текущий запрос.\n\nТекущий запрос. {question}")


def _explicit_arguments(question):
    match = APPLY_ARGUMENTS.search(question)
    if match is None:
        return None
    try:
        return parse(match[1])
    except (ValueError, RecursionError):
        return None


def _tools_matching_name(name, cards):
    name = name.strip(' «»"').casefold()
    return [tool for tool in cards if name in (tool["name"].casefold(), tool["tool_id"].casefold())]


def _named_compute_tool(raw_name, cards, library_path):
    matches = _tools_matching_name(raw_name, cards)
    version = None
    if not matches and (specified := NAMED_TOOL_VERSION.fullmatch(raw_name.strip())):
        raw_name = specified["name"]
        version = specified["version"].lstrip("0") or "0"
        if library_path is not None:
            cards = (*cards, *list_saved_tools(library_path, with_schemas=True, archived=True))
        matches = _tools_matching_name(raw_name, cards)
    candidates = [tool for tool in matches if tool.get("kind") != "web_workflow"]
    if matches and not candidates:
        return None, None
    name = raw_name.strip(' «»"')
    if version is not None and candidates:
        matches = [tool for tool in candidates if str(tool["version"]) == version]
        if not matches:
            available = ", ".join(map(str, sorted({tool["version"] for tool in candidates})))
            return None, f"У инструмента «{name}» нет версии {version}. Доступные версии — {available}."
        candidates = matches
    if len(candidates) == 1:
        return candidates[0], None
    if candidates:
        available = ", ".join(f"{tool['tool_id']} v{tool['version']}" for tool in candidates[:6])
        return None, f"Для «{name}» найдено несколько карточек. Укажи ID и версию. Доступны {available}."
    if version is not None or raw_name.lstrip().startswith(("«", '"')) or name.casefold().startswith(("t_", "math:")):
        return None, f"Инструмент «{name}» отсутствует в библиотеке."
    return None, None


def _tool_reference_error(message, events):
    events.append({"actor": "runtime", "action": "ROUTE_TASK", "status": "ok", "operation": "tool_reference_error"})
    return {"operation": "tool_reference_error", "answer": message}


def _route_named_arguments(question, saved_tools, events, library_path):
    match = NAMED_TOOL_ARGUMENTS.fullmatch(question.strip())
    if match is None:
        return None
    tool, error = _named_compute_tool(match["name"], (*saved_tools, *COMPUTE_CARDS), library_path)
    if error:
        return _tool_reference_error(error, events)
    if tool is None:
        return None
    event = {"actor": "runtime", "action": "ROUTE_TASK", "status": "ok"}
    try:
        arguments = parse(match["arguments"])
        compact(arguments)
    except (ValueError, RecursionError) as error:
        if isinstance(error, json.JSONDecodeError) and error.msg == "Extra data":
            return None
        events.append({**event, "operation": "invalid_tool_json"})
        return {"operation": "invalid_tool_json", "name": tool["name"]}
    events.append({**event, "operation": "tool_call"})
    return {"operation": "tool_call", "tool_id": tool["tool_id"], "version": tool["version"], "arguments": arguments}


def _short_route_choice(generate, instructions, question, schema, *, known_choice=None):
    if known_choice is not None and getattr(generate, "tools_only", False):
        return known_choice, None
    messages = [
        {"role": "system", "content": instructions + compact(MATH_NAMES)},
        {"role": "user", "content": question},
    ]
    select = getattr(generate, "route", generate)
    raw = select(messages, schema)
    try:
        choice = parse(raw)
        Draft202012Validator(schema).validate(choice)
    except (ValueError, ValidationError, RecursionError):
        return {}, raw
    return choice, raw


def _route_arithmetic_choice(question, expected_tool, arguments, generate, events, *, reference=None):
    schema = {"type": "object", "properties": {"tool_id": {"enum": [*MATH_NAMES, "unsupported"]}},
              "required": ["tool_id"], "additionalProperties": False}
    instructions = ("Выбери арифметический инструмент по смыслу запроса. "
                    "Если задача требует других действий, выбери unsupported. ")
    if reference is not None:
        instructions += "Выбирай действие по question. referenced_result — готовый аргумент из предыдущего ответа. "
        question = compact({"question": question, **reference})
    choice, raw = _short_route_choice(generate, instructions, question, schema, known_choice={"tool_id": expected_tool})
    if choice.get("tool_id") != expected_tool:
        return None
    events.append({"actor": "runtime" if raw is None else "model", "action": "ROUTE_TASK",
                   "raw": raw, "status": "ok", "operation": "tool_call"})
    return {"operation": "tool_call", "tool_id": expected_tool, "version": COMPUTE_TOOLS[expected_tool]["version"],
            "arguments": arguments}


def _arithmetic_route(events, literal):
    events.append({"actor": "runtime", "action": "ROUTE_TASK", "status": "ok", "operation": "arithmetic"})
    return {"operation": "arithmetic", "literal": literal}


def _numeric_tool_arguments(arguments):
    values = {key: float(value) if isinstance(value, Decimal) else value for key, value in arguments.items()}
    return values if all(type(value) is not float or isfinite(value) for value in values.values()) else None


def _route_literal_arithmetic(question, generate, events):
    literal = literal_binary_request(question, decimal_type=Decimal)
    if literal is None:
        return None
    expected, arguments = literal
    expression = exact_binary_formula(expected, arguments["a"], arguments["b"])
    if expression is not None:
        return _arithmetic_route(events, expression)
    arguments = _numeric_tool_arguments(arguments)
    if arguments is None:
        return None
    if expected == "math:rectangle_perimeter":
        events.append({"actor": "runtime", "action": "ROUTE_TASK", "status": "ok", "operation": "tool_call"})
        return {"operation": "tool_call", "tool_id": expected, "version": COMPUTE_TOOLS[expected]["version"],
                "arguments": arguments}
    return _route_arithmetic_choice(question, expected, arguments, generate, events)


def _cited_turn_number(citation):
    if citation["number"]:
        try:
            return int(citation["number"])
        except ValueError:
            return None
    word = citation["ordinal"].casefold().replace("ё", "е")
    return next((index for index, stem in enumerate(ORDINAL_TURNS, 1) if word.startswith(stem)), None)


def _context_turn(previous, number):
    if number is None or previous.get("turn") == number:
        return previous
    return next((turn for turn in previous.get("earlier", ()) if isinstance(turn, dict)
                 and turn.get("turn") == number), None)


def _missing_previous_result(number, events):
    events.append({"actor": "runtime", "action": "ROUTE_TASK", "status": "ok", "operation": "missing_previous_result"})
    return {"operation": "missing_previous_result", "turn": number}


def _route_previous_calculation(question, previous_turn, generate, events):
    if not isinstance(previous_turn, dict):
        return None
    number = None
    action = question
    citation = RESULT_TURN.search(question)
    if citation is not None:
        number = _cited_turn_number(citation)
        if number is None or previous_turn.get("turn") is None:
            return None
        action = question[:citation.start()] + citation["result"] + question[citation.end():]
    literal = literal_linked_request(action, decimal_type=Decimal)
    if literal is None:
        return None
    previous = _context_turn(previous_turn, number)
    if previous is None:
        return _missing_previous_result(number, events)
    raw_value = previous.get("result")
    if not isinstance(raw_value, str):
        return None
    try:
        value = parse(raw_value)
    except (ValueError, RecursionError):
        return None
    expected, operands = literal
    right = operands["b"]
    if isinstance(value, str):
        expression = fraction_formula(value, expected, right)
        if expression is None:
            return None
        return _arithmetic_route(events, expression)
    if type(value) not in (int, float) or (type(value) is float and not isfinite(value)):
        return None
    left = Decimal(str(value)) if isinstance(value, float) else value
    expression = exact_binary_formula(expected, left, right)
    if expression is not None:
        return _arithmetic_route(events, expression)
    if isinstance(right, Decimal):
        right = float(right)
        if not isfinite(right):
            return None
    reference = {"referenced_result": value, "turn": previous.get("turn")}
    return _route_arithmetic_choice(question, expected, {"a": value, "b": right}, generate, events, reference=reference)


def _route_previous_tool_call(question, previous_turn, saved_tools, events, library_path):
    match = APPLY_PREVIOUS_RESULT.fullmatch(question.strip())
    if match is None or not isinstance(previous_turn, dict):
        return None
    tool, error = _named_compute_tool(match["name"], (*saved_tools, *COMPUTE_CARDS), library_path)
    if error:
        return _tool_reference_error(error, events)
    if tool is None:
        return None
    number = None
    if match["number"] or match["ordinal"]:
        number = _cited_turn_number(match)
        if number is None or previous_turn.get("turn") is None:
            return None
    previous = _context_turn(previous_turn, number)
    if previous is None:
        return _missing_previous_result(number, events)
    raw_value = previous.get("result")
    if not isinstance(raw_value, str):
        return None
    schema = tool["input_schema"]
    try:
        value = parse(raw_value)
        compact(value)
        field = match["field"]
        if field is not None:
            if field.startswith('"'):
                field = parse(field)
            elif field.startswith("«"):
                field = field[1:-1]
        normalize_tool_schema(schema)
        Draft202012Validator.check_schema(schema)
    except (ValueError, SchemaError, RecursionError):
        return None
    if field is not None:
        if not isinstance(value, dict) or field not in value:
            fields = [key for key in value if len(key) <= 40][:6] if isinstance(value, dict) else []
            events.append({"actor": "runtime", "action": "ROUTE_TASK", "status": "ok",
                           "operation": "missing_result_field"})
            return {"operation": "missing_result_field", "field": field, "available": fields, "turn": previous.get("turn")}
        value = value[field]
    validator = Draft202012Validator(schema)
    arguments = value if isinstance(value, dict) and validator.is_valid(value) else None
    fields = schema.get("properties", {})
    if arguments is None and len(fields) == 1:
        arguments = {next(iter(fields)): value}
    if arguments is None or not validator.is_valid(arguments):
        events.append({"actor": "runtime", "action": "ROUTE_TASK", "status": "ok",
                       "operation": "incompatible_previous_result"})
        return {"operation": "incompatible_previous_result", "name": tool["name"]}
    events.append({"actor": "runtime", "action": "ROUTE_TASK", "status": "ok", "operation": "tool_call"})
    return {"operation": "tool_call", "tool_id": tool["tool_id"], "version": tool["version"], "arguments": arguments}


def _sequence_parts(question):
    parts = []
    start = 0
    for token in SEQUENCE_TOKENS.finditer(question):
        if token["connector"] is not None:
            parts.append(question[start:token.start()].strip())
            start = token.end()
    parts.append(question[start:].strip())
    return parts


def _steps_for_literal_operations(operations):
    steps = []
    for tool_id, arguments in operations:
        arguments = _numeric_tool_arguments(arguments)
        if arguments is None:
            return None
        steps.append({"tool_id": tool_id, "version": COMPUTE_TOOLS[tool_id]["version"], "arguments": arguments})
    return steps


def _route_explicit_pair(parts, generate, events):
    if len(parts) != 2:
        return None
    first, second = parts
    if not second:
        return None
    if SUM_INTERVAL_WIDTHS.fullmatch(second) and (intervals := literal_interval_pair(first, decimal_type=Decimal)) is not None:
        operations = [("math:distance", args) for args in intervals]
        operations.append(("math:add", {"a": {"$result": 1}, "b": {"$result": 2}}))
        if (expression := exact_chain_formula(operations)) is not None:
            return _arithmetic_route(events, expression)
        steps = _steps_for_literal_operations(operations)
        if steps is None:
            return None
        events.append({"actor": "runtime", "action": "ROUTE_TASK", "status": "ok", "operation": "tool_chain",
                       "actions": parts, "arithmetic": [MATH_NAMES[step["tool_id"]] for step in steps]})
        return {"operation": "tool_chain", "literal_steps": steps}
    literal = literal_binary_request(first, decimal_type=Decimal)
    if literal is None:
        return None
    expected, first_arguments = literal
    linked = literal_linked_request(second, previous_tool=expected, decimal_type=Decimal)
    if linked and (expression := exact_chain_formula((literal, linked))) is not None:
        return _arithmetic_route(events, expression)
    first_arguments = _numeric_tool_arguments(first_arguments)
    if first_arguments is None:
        return None
    linked_arguments = _numeric_tool_arguments(linked[1]) if linked else None
    if linked is not None and linked_arguments is None:
        return None

    operations = [*MATH_NAMES, "other"]
    custom_results = {f"custom:{kind}": kind for kind in sorted(PLAN_RESULT_TYPES)}
    instructions = "Выбери инструменты для first и second по смыслу каждого действия. "
    if linked:
        second_choices = operations
        instructions += ("Ширина интервала — расстояние между числами. Удвоение и утроение — умножение. "
                         "Квадрат и куб — возведение в степень. ")
    else:
        second_choices = (["custom:string", "other"] if EXPLICIT_TEXT_OUTPUT.search(second)
                          else [*operations, *custom_results, "custom"])
        instructions += ("Для локального действия вне списка укажи тип результата, например custom:string для "
                         "повторения символов и custom:number для числа. Если тип неясен, выбери custom, когда доступно. "
                         "Для поиска в сети укажи other. ")
    instructions += ("Если часть содержит несколько операций или действия не связаны, укажи other. ")
    schema = {"type": "object", "properties": {"first": {"enum": operations},
                                               "second": {"enum": second_choices}},
              "required": ["first", "second"], "additionalProperties": False}
    explicit = {"first": expected, "second": linked[0]} if linked else None
    choice, raw = _short_route_choice(generate, instructions, compact({"first": first, "second": second}), schema,
                                      known_choice=explicit)
    corrected = False
    if linked:
        corrected = choice != explicit
        choice = explicit
    elif choice.get("first") != expected or choice.get("second") == "other":
        return None
    output_type = custom_results.get(choice["second"])
    second_action = {"description": second, "operation": "custom" if output_type else choice["second"]}
    if output_type:
        second_action["output_type"] = output_type
    first_action = {"description": first, "operation": choice["first"], "confirmed_builtin": True}
    repetition = REPEAT_RESULT_CHARACTERS.fullmatch(second) if output_type == "string" else None
    if linked:
        first_action["arguments"] = first_arguments
        second_action.update(confirmed_builtin=True, arguments=linked_arguments)
    elif repetition:
        first_action["arguments"] = first_arguments
        second_action["repeat_character"] = repetition["angle"] or repetition["quoted"]
    elif output_type == "string" and ROMAN_RESULT_REQUEST.fullmatch(second):
        first_action["arguments"] = first_arguments
        second_action["roman_numeral"] = True
    actions = [first_action, second_action]
    events.append({"actor": "runtime" if corrected or raw is None else "model", "action": "ROUTE_TASK",
                   "raw": raw, "status": "ok",
                   "operation": "tool_chain_pair", "corrected_literal_route": corrected,
                   "actions": [action["description"] for action in actions],
                   "arithmetic": [f"Шаг {index}. {MATH_NAMES[action['operation']]}" for index, action in enumerate(actions, 1)
                                  if action["operation"] in MATH_NAMES]})
    return {"operation": "tool_chain_pair", "actions": actions}


def _route_literal_sequence(parts, generate, events, *, can_create=False):
    parts = [*parts[:1], *(piece for part in parts[1:] for piece in ARITHMETIC_CONJUNCTION.split(part))]
    if not 3 <= len(parts) <= MAX_STEPS:
        return None
    repetition = REPEAT_RESULT_CHARACTERS.fullmatch(parts[-1]) if can_create else None
    following = parts[1:-1] if repetition else parts[1:]
    first = literal_binary_request(parts[0], decimal_type=Decimal)
    if first is None:
        return None
    operations = [first]
    for index, part in enumerate(following, 1):
        next_operation = literal_linked_request(part, previous_step=index, previous_tool=operations[-1][0], decimal_type=Decimal)
        if next_operation is None:
            return None
        operations.append(next_operation)
    if not repetition and (expression := exact_chain_formula(operations)) is not None:
        return _arithmetic_route(events, expression)
    steps = _steps_for_literal_operations(operations)
    if steps is None:
        return None
    choices = [*MATH_NAMES, "other"]
    if repetition:
        choices.append("custom:string")
    schema = {"type": "object", "additionalProperties": False, "required": ["tools"],
              "properties": {"tools": {"type": "array", "minItems": len(parts), "maxItems": len(parts),
                                       "items": {"enum": choices}}}}
    instructions = ("Для каждого действия выбери инструмент по смыслу. "
                    "Обрабатывай действия слева направо. Со второго действия входом служит предыдущий результат. "
                    "Используй other для действий вне списка. ")
    if repetition:
        instructions += "Для вывода указанного числа повторений символа выбери custom:string. "
    selected = [tool_id for tool_id, _ in operations]
    expected = [*selected, "custom:string"] if repetition else selected
    choice, raw = _short_route_choice(generate, instructions, compact(parts), schema,
                                      known_choice=None if repetition else {"tools": expected})
    corrected = choice.get("tools") != expected
    if corrected and repetition:
        return None
    events.append({"actor": "runtime" if corrected or raw is None else "model", "action": "ROUTE_TASK",
                   "raw": raw, "status": "ok",
                   "operation": "tool_chain", "corrected_literal_route": corrected,
                   "actions": parts, "arithmetic": [f"Шаг {index}. {MATH_NAMES[tool_id]}"
                                                    for index, tool_id in enumerate(selected, 1)]})
    selection = {"operation": "tool_chain", "literal_steps": steps}
    if repetition:
        steps.append({"create": parts[-1], "arguments": {"value": {"$result": len(steps)}},
                      "output_schema": {"type": "string"}})
        selection["literal_repeat"] = repetition["angle"] or repetition["quoted"]
    return selection


def route(question, generate, operations, events, *, saved_tools=(), can_create=False, web=None, interactive=False,
          previous_turn=None, workspace=None, library_path=None, use_shortcuts=True):
    if interactive and workspace and workspace.get("ui_auto") and "ui_buttons" in workspace:
        events.append({"actor": "runtime", "action": "ROUTE_TASK", "status": "ok", "operation": "edit_ui"})
        return {"operation": "edit_ui"}
    if (interactive and use_shortcuts and workspace and "ui_buttons" in workspace
            and (HISTORY_TRASH_REQUEST.fullmatch(question) or new_widget_request(question) is not None)):
        events.append({"actor": "runtime", "action": "ROUTE_TASK", "status": "ok", "operation": "edit_ui"})
        return {"operation": "edit_ui"}
    if workspace and workspace.get("widget_preview") and not workspace.get("revise_preview"):
        target = preview_widget_target(generate, question, workspace["widget_preview"]["changes"])
        if target != "other":
            events.append({"actor": "model", "action": "ROUTE_TASK", "status": "ok", "operation": "revise_widget"})
            return {"operation": "revise_widget", "target": target}
    if workspace and workspace.get("preview") and (
        workspace.get("revise_preview") or (PREVIEW_REVISION.search(question) and not re.search(r"https?://", question, re.I))
    ):
        events.append({"actor": "runtime", "action": "ROUTE_TASK", "status": "ok", "operation": "revise_preview"})
        return {"operation": "revise_preview"}
    if (interactive and use_shortcuts and workspace and "ui_buttons" in workspace
            and LIBRARY_BUTTON_REQUEST.fullmatch(question)):
        events.append({"actor": "runtime", "action": "ROUTE_TASK", "status": "ok", "operation": "edit_ui"})
        return {"operation": "edit_ui"}
    create_requested = CREATE_REQUEST.search(question) is not None
    if use_shortcuts:
        literal = literal_formula(question)
        if literal is not None or (ARITHMETIC_REQUEST.search(question) and not TOOL_REFERENCE.search(question)
                                   and not create_requested):
            return _arithmetic_route(events, literal)
    parts = ()
    if interactive and use_shortcuts:
        selection = _route_named_arguments(question, saved_tools, events, library_path)
        if selection is not None:
            return selection
        selection = _route_literal_arithmetic(question, generate, events)
        if selection is not None:
            return selection
        selection = _route_previous_calculation(question, previous_turn, generate, events)
        if selection is not None:
            return selection
        selection = _route_previous_tool_call(question, previous_turn, saved_tools, events, library_path)
        if selection is not None:
            return selection
        if not create_requested and not TOOL_REFERENCE.search(question):
            parts = _sequence_parts(question)
            selection = _route_literal_sequence(parts, generate, events, can_create=can_create)
            if selection is not None:
                return selection
            selection = _route_explicit_pair(parts, generate, events)
            if selection is not None:
                return selection
    choices = [_route_schema(key, op.contract.input_schema) for key, op in operations.items()]
    descriptions = {key: {"задача": op.description, "arguments": _routing_shape(op.contract.input_schema)}
                    for key, op in operations.items()}
    instructions = (
        "Прочитай запрос целиком и определи искомый результат и все нужные действия. "
        "Выбирай готовую операцию, только если она одна выполняет весь запрос. "
        "Если подходящей операции нет, выбери unsupported, чтобы передать задачу планировщику. "
        "Извлеки аргументы в исходном порядке. Если пользователь разрешает выбрать числа, выбери сам."
    )
    if interactive and not create_requested:
        choices.append(_route_schema("direct_answer"))
        descriptions["direct_answer"] = {"задача": "Обычный разговор, приветствие, объяснение понятия или перевод текста."}
        instructions += (" Для обычного разговора без расчётов, новых инструментов и внешних данных "
                         "выбирай direct_answer.")
    normalized = question.casefold().replace("ё", "е")
    catalog_requested = CATALOG_MENTION.search(normalized) or INVENTORY_REQUEST.search(normalized)
    if catalog_requested:
        choices.extend((_route_schema("list_tools"), _route_schema("catalog_view")))
        descriptions["list_tools"] = {"задача": "Показать список инструментов в библиотеке EvoMind."}
        descriptions["catalog_view"] = {"задача": "Создать или вызвать сохранённый просмотрщик библиотеки."}
        instructions += (" Для простой просьбы перечислить инструменты выбери list_tools. "
                         "Для создания или вызова инструмента просмотра библиотеки выбери catalog_view.")
    detail_requested = ((SOURCE_REQUEST.search(question) or DETAIL_REQUEST.search(question))
                        and TOOL_REFERENCE.search(question) and not create_requested)
    if detail_requested:
        choices.append(_route_schema(DETAIL_CONTRACT.operation))
        descriptions[DETAIL_CONTRACT.operation] = {"задача": "Показать код или подробности одного "
                                                           "уже сохранённого инструмента."}
        instructions += " Для кода или подробностей сохранённого инструмента выбери tool_details."
    previous = previous_turn if isinstance(previous_turn, dict) else {}
    earlier = previous.get("earlier", [])
    references = [previous, *earlier] if isinstance(earlier, list) else [previous]
    context = " ".join(turn[field] for turn in references if isinstance(turn, dict)
                       for field in ("question", "answer") if isinstance(turn.get(field), str))
    all_compute = [tool for tool in saved_tools if tool.get("kind") != "web_workflow"]
    compute_cards = select_tool_cards(all_compute, question, ROUTE_TOOL_LIMIT, context=context, narrow_named=True)
    if interactive and TOOL_REFERENCE.search(question) and re.search(
        r"\b(?:измени|доработай|перепиши|исправь|обнови|оптимизируй|refactor|rewrite|update|modify)\b", question, re.I
    ):
        editable = [card for card in compute_cards if card.get("kind") != "compute_workflow"]
        for card in editable:
            ref = {"type": "object", "additionalProperties": False, "required": ["tool_id", "version"],
                   "properties": {k: {"const": card[k]} for k in ("tool_id", "version")}}
            choices.append(_route_schema("revise_tool", ref))
        if editable:
            descriptions["revise_tool"] = {"задача": "Доработать реализацию сохранённого инструмента с проверками.",
                                           "tools": [_routing_card(card) for card in editable]}
            instructions += " При явной просьбе изменить код существующей функции выбери revise_tool с её идентификатором."
    if interactive and not (create_requested or catalog_requested or detail_requested):
        callable_tools = [*compute_cards, *COMPUTE_CARDS]
        choices.extend(_tool_call_schema(card) for card in callable_tools)
        descriptions["tool_call"] = {"задача": "Один вызов готового вычислительного инструмента.",
                                     "tools": [_routing_card(card) for card in callable_tools]}
        instructions += (" Для одного готового инструмента выбирай tool_call при полном совпадении его операции "
                         "с запросом. Заполни tool_id, version и arguments по карточке. Если ответ — отдельное поле "
                         "результата, укажи путь result_path. В карточке тип простого значения записан строкой. "
                         "Поля объекта указаны в properties, необязательные имена в optional.")
        instructions += (" Для базовых арифметических действий при одинаковых возможностях выбирай встроенную карточку "
                         "с tool_id math:. Явно названный сохранённый инструмент используй по его карточке.")
        if len(all_compute) > len(compute_cards):
            lookup = _route_schema("find_tool_candidates")
            lookup["properties"]["query"] = {"type": "string", "minLength": 1, "maxLength": 200}
            lookup["required"].append("query")
            choices.append(lookup)
            descriptions["find_tool_candidates"] = {"задача": "Уточнить поиск подходящего вычислительного инструмента."}
            instructions += (" Если показанные карточки не подходят для нужного вычисления, для поиска по всей "
                             "библиотеке выбери find_tool_candidates и опиши операцию в query короткими терминами "
                             "по-русски и по-английски.")
    if interactive or saved_tools or can_create:
        choices.append(_route_schema("tool_chain"))
        descriptions["tool_chain"] = {
            "задача": "Связать несколько локальных вычислений, передавая результат одного в другое.",
            "библиотека": [tool["name"] for tool in compute_cards],
        }
        if interactive and not create_requested:
            pair = _route_schema("tool_chain_pair")
            action = {"type": "object", "additionalProperties": False, "required": ["description", "operation"],
                      "properties": {"description": {"type": "string", "minLength": 1, "maxLength": 180},
                                     "operation": {"enum": ["custom", *COMPUTE_TOOLS]}}}
            pair["properties"]["actions"] = {"type": "array", "minItems": 2, "maxItems": 2,
                                             "items": action}
            pair["required"].append("actions")
            choices.append(pair)
            descriptions["tool_chain_pair"] = {"задача": "Два вычисления. Второе получает результат первого."}
            instructions += (" Для двух последовательных вычислений выбирай tool_chain_pair. В actions запиши "
                             "два действия по порядку. В description опиши вычисление своими словами и укажи "
                             "данные из запроса. Для второго действия назови результат первого входом. В operation "
                             "выбери встроенное math:... по смыслу действия. Для вычислений вне встроенной арифметики "
                             "и явно названных сохранённых инструментов укажи custom. Для нескольких действий с "
                             "более сложными связями выбирай tool_chain.")
        else:
            instructions += " Для связанных вычислений выбери tool_chain. Аргументы определит планировщик."
        if can_create:
            instructions += (" Используй эти маршруты и тогда, когда один из нужных инструментов предстоит создать. "
                             "Просьбу создать один самостоятельный инструмент направляй в unsupported, "
                             "если для неё нет точной известной операции.")
    if web:
        workflows = select_tool_cards([tool for tool in saved_tools if tool.get("kind") == "web_workflow"],
                                      question, ROUTE_TOOL_LIMIT)
        choices.append(_route_schema("web_task"))
        descriptions["web_task"] = {
            "задача": "Найти данные в интернете, прочитать публичную страницу или выполнить сохранённую веб-цепочку.",
            "библиотека": [tool["name"] for tool in workflows],
        }
        instructions += (" Обычный поиск, чтение URL и применение веб-инструментов направляй в web_task. "
                         "Запрос на предпросмотр сайта, страницы или публичного профиля в карточке направляй "
                         "в web_preview, даже когда сначала нужно найти ссылку. "
                         "Для авторского дизайна карточки публичной страницы, HTML и CSS или нестандартной "
                         "компоновки выбирай web_design. Обычную карточку с заданными цветом и размером "
                         "направляй в web_preview.")
        choices.append(_route_schema("web_preview"))
        descriptions["web_preview"] = {"задача": "Открыть публичную страницу и показать её в карточке предпросмотра."}
        choices.append(_route_schema("web_design"))
        descriptions["web_design"] = {"задача": "Создать собственный макет карточки публичной страницы на HTML и CSS."}
        choices.append(_route_schema("render_portfolio"))
        descriptions["render_portfolio"] = {
            "задача": "Создать готовую страницу портфолио из имени, описания и проектов в сообщении.",
            "пример": "Оформи в предпросмотре моё портфолио. Меня зовут Алия, мои проекты: Atlas и Nova. GitHub: …",
        }
        instructions += (" Если пользователь просит портфолио и уже дал содержимое, выбирай render_portfolio. "
                         "Ссылку GitHub в таком запросе используй как кнопку. "
                         "Если просят прочитать или оформить внешний источник, выбирай веб-маршрут.")
    context = {"question": question}
    if previous_turn is not None:
        instructions += (" Поле question содержит единственный текущий запрос. Ход из previous_turn уже выполнен. "
                         "Список earlier содержит более ранние выполненные ходы. Поле turn — номер хода в чате. "
                         "Из прежнего хода возьми готовый результат result в JSON. В строковом аргументе используй "
                         "текст значения без JSON-кавычек. Если result отсутствует, обратись к answer. Сами операции "
                         "и остальные аргументы определи только по текущему question. Для одного нового вычисления "
                         "выбирай tool_call. Для «утрой результат первого ответа» возьми результат хода turn=1 "
                         "как аргумент a инструмента умножения и передай b=3. Для tool_chain нужны несколько новых действий.")
        if interactive and not create_requested:
            instructions += " Если запрошенного результата в предыдущих ходах нет, выбери direct_answer для уточнения."
        context = {"previous_turn": previous_turn, **context}
    if workspace and "appearance" in workspace:
        choices.append(_route_schema("edit_interface", {**APPEARANCE_SCHEMA, "minProperties": 1}))
        descriptions["edit_interface"] = {"задача": "Изменить оформление интерфейса самого EvoMind."}
        instructions += " " + APPEARANCE_INSTRUCTIONS
        context["appearance"] = workspace["appearance"]
    if workspace and "ui_buttons" in workspace:
        choices.append(_route_schema("edit_ui"))
        descriptions["edit_ui"] = {"задача": "Менять интерфейс EvoMind, создавать интерактивные виджеты с HTML, CSS и логикой."}
        instructions += (" При просьбе изменить кнопки или расположение блоков самого EvoMind выбирай edit_ui. "
                         "Запрос подтверждения при нажатии существующей кнопки удаления чата — edit_ui. "
                         "Перенос сайдбара в другую сторону или поля ввода наверх — правка раскладки edit_ui. "
                         "Новый интерактивный блок в самом чате или сайдбаре, в том числе с предпросмотром, — edit_ui. "
                         "Для ширины, цвета и размера текста выбирай edit_interface, для внешней веб-карточки — правку карточки.")
    if workspace and "preview" in workspace:
        choices.append(_route_schema("revise_preview"))
        descriptions["revise_preview"] = {"задача": "Переделать недавнюю веб-карточку в чате."}
        instructions += (" Если пользователь явно просит изменить недавнюю карточку или говорит «сделай её "
                         "компактнее», выбери revise_preview. Для новой страницы или отдельной задачи выбери другой маршрут.")
        context["recent_preview"] = {key: workspace["preview"][key] for key in ("title", "url", "type")}
    schema = {"anyOf": [*choices, _route_schema("unsupported")]}
    user_content = compact(context) if len(context) > 1 else question
    prompt = [
        {"role": "system", "content": f"{instructions} Поддерживаемые операции {compact(descriptions)}."},
        {"role": "user", "content": user_content},
    ]
    select = getattr(generate, "route", generate) if interactive else generate
    raw = select(prompt, schema)
    event = {"actor": "model", "action": "ROUTE_TASK", "raw": raw, "status": "rejected"}
    try:
        selected = parse(raw)
        Draft202012Validator(schema).validate(selected)
        event.update(status="ok", operation=selected["operation"])
        if selected["operation"] == "tool_chain_pair":
            actions = selected["actions"]
            if len(parts) == 2 and (linked := literal_linked_request(parts[1])):
                tool_id, arguments = linked
                event["corrected_literal_route"] = actions[1]["operation"] != tool_id
                actions[1].update(operation=tool_id, description=parts[1], confirmed_builtin=True, arguments=arguments)
            event["actions"] = [action["description"] for action in actions]
            event["arithmetic"] = [f"Шаг {index}. {COMPUTE_TOOLS[action['operation']]['name']}"
                                   for index, action in enumerate(actions, 1)
                                   if action["operation"] in COMPUTE_TOOLS]
    finally:
        events.append(event)
    return selected


def _show_library(item, library_path):
    saved = list_saved_tools(library_path)
    item["events"].append({"actor": "runtime", "action": "LIST_TOOLS", "status": "ok",
                           "saved": saved, "builtin": ["LIST_TOOLS"]})
    item.update(status="passed", answer=format_cards(saved) + "\nВстроенный LIST_TOOLS показал этот список.")


def run_catalog(generate, directory, library_path, questions=None, metadata=None, operations=None, verify=None, *,
                on_event=None, quiet=False, web=None, previous_turn=None, workspace=None, validate_ui_changes=None):
    def output(message):
        if not quiet:
            print(message, flush=True)

    if operations is None:
        operations = OPERATIONS
        if questions is not None:
            discovered = {key: _reference_operation(summary, contract)
                          for key, (summary, contract) in integer_references().items()}
            operations = {**operations, **discovered}
    if questions is None:
        examples = [(question, (name, args, value)) for name, question, args, value in CASES]
    else:
        if not isinstance(questions, list) or not questions or any(not isinstance(q, str) or not q.strip() for q in questions):
            raise ValueError("QUESTIONS должен быть непустым списком текстовых запросов")
        examples = [(question, None) for question in questions]
    system = SYSTEM.read_text(encoding="utf-8").strip()
    trace_path = directory / "trace.json"
    report = {"status": "running", "model": metadata, "library": str(library_path), "requests": []}
    refs = {}
    try:
        with Monty(max_processes=1, request_timeout=5) as pool:
            for question, benchmark in examples:
                item = {"question": question, "events": EventLog(on_event)}
                report["requests"].append(item)
                output(question)
                cards = list_saved_tools(library_path, with_schemas=True) if benchmark is None else []
                if web is None:
                    cards = [card for card in cards if card.get("kind") != "web_workflow"]
                selection = route(question, generate, operations, item["events"], saved_tools=cards,
                                  can_create=benchmark is None and verify is not None, web=web,
                                  interactive=benchmark is None, previous_turn=previous_turn, workspace=workspace,
                                  library_path=library_path)
                preferred = ()
                if selection["operation"] == "find_tool_candidates":
                    focused = select_tool_cards(cards, selection["query"], ROUTE_TOOL_LIMIT, context=question)
                    preferred = [(tool["tool_id"], tool["version"]) for tool in focused]
                    selection = route(question, generate, operations, item["events"], saved_tools=focused,
                                      can_create=verify is not None, web=web, interactive=True,
                                      previous_turn=previous_turn, workspace=workspace, library_path=library_path)
                model_question = _with_previous_turn(question, previous_turn)
                name = selection["operation"]
                pair_actions = selection["actions"] if name == "tool_chain_pair" else ()
                if pair_actions:
                    name = "tool_chain"
                item["operation"] = name
                if name in ("edit_ui", "revise_widget"):
                    event = {"actor": "runtime", "action": "PLAN_UI_EDIT"}
                    if name == "revise_widget":
                        event["action"] = "REVISE_WIDGET"
                    item["events"].append({**event, "status": "running"})
                    try:
                        if name == "revise_widget":
                            draft = workspace["widget_preview"]
                            if draft["revision"] != workspace.get("ui_revision"):
                                raise UIEditRejected("Раскладка изменилась с момента предпросмотра. Открой актуальную версию блока.")
                            if selection["target"] == "ambiguous":
                                raise UIEditRejected("В предпросмотре несколько блоков. Укажи название блока для доработки.")
                            mode, slot = selection["target"].split(":")
                            index = int(slot)
                            changes = revise_widget(generate, question, draft["changes"], index, mode)
                            answer = f"Доработал блок «{changes[index]['block']['title']}» в предпросмотре."
                        else:
                            changes = plan_ui_edits(generate, question, workspace["ui_buttons"], workspace.get("ui_layout"),
                                                    validate=validate_ui_changes, improve=workspace.get("ui_auto", False),
                                                    appearance=workspace.get("appearance"))
                            answer = "Подготовил правку кода интерфейса."
                    except UIEditRejected as error:
                        item["events"].append({**event, "status": "failed"})
                        item.update(status="verification_rejected", answer=str(error))
                    else:
                        item["events"].append({**event, "status": "ok"})
                        item.update(status="answered_directly", answer=answer, ui_button_changes=changes)
                    output(item["answer"])
                    continue
                if name == "edit_interface":
                    patch = {key: value for key, value in selection["arguments"].items()
                             if workspace["appearance"].get(key) != value}
                    answer = "Подготовил правки интерфейса." if patch else "Эти настройки уже применены."
                    item.update(status="answered_directly", answer=answer, appearance_patch=patch)
                    output(answer)
                    continue
                if name == "revise_preview":
                    event = {"actor": "runtime", "action": "REVISE_PREVIEW"}
                    item["events"].append({**event, "status": "running"})
                    try:
                        preview = revise_card(generate, workspace["preview"], question)
                    except CardDesignError as error:
                        item["events"].append({**event, "status": "failed"})
                        item.update(status="verification_rejected", answer=str(error))
                    else:
                        item["events"].append({**event, "status": "ok"})
                        item.update(status="passed", answer="Доработал карточку.", web_result=preview)
                    output(item["answer"])
                    continue
                if name == "arithmetic":
                    item.update(solve_expression(question, generate, verify, item["events"], previous_turn=previous_turn,
                                                 literal=selection.get("literal")))
                    output(item["answer"])
                    continue
                if name == "missing_previous_result":
                    answer = f"У ответа №{selection['turn']} нет доступного результата. Какие данные использовать?"
                    item.update(status="answered_directly", answer=answer)
                    output(item["answer"])
                    continue
                if name == "incompatible_previous_result":
                    answer = f"Для инструмента «{selection['name']}» нужен другой тип или набор входных данных."
                    item.update(status="verification_rejected", answer=answer)
                    output(answer)
                    continue
                if name == "invalid_tool_json":
                    answer = f"Аргументы инструмента «{selection['name']}» должны быть корректным объектом JSON."
                    item.update(status="verification_rejected", answer=answer)
                    output(answer)
                    continue
                if name == "tool_reference_error":
                    item.update(status="verification_rejected", answer=selection["answer"])
                    output(item["answer"])
                    continue
                if name == "missing_result_field":
                    source = f"ответа №{selection['turn']}" if selection.get("turn") else "предыдущего ответа"
                    answer = f"В результате {source} отсутствует поле «{selection['field']}»."
                    if selection["available"]:
                        choices = ", ".join(f"«{field}»" for field in selection["available"])
                        answer += f" Доступные поля — {choices}."
                    item.update(status="verification_rejected", answer=answer)
                    output(answer)
                    continue
                if name == "list_tools":
                    if benchmark:
                        raise ValueError("Распознано чтение каталога вместо вычисления")
                    _show_library(item, library_path)
                    output(item["answer"])
                    continue
                if name == "render_portfolio":
                    profile = GITHUB_PROFILE.search(question)
                    profile_url = f"https://github.com/{profile[1]}" if profile else None
                    try:
                        preview = render_portfolio(generate, question, profile_url)
                    except CardDesignError as error:
                        item.update(status="verification_rejected", answer=str(error))
                    else:
                        item.update(status="passed", web_result=preview, answer="Подготовил портфолио.")
                    output(item["answer"])
                    continue
                if name == "revise_tool":
                    try:
                        tool = revise_saved_tool(generate, system, model_question, Library(library_path),
                                                 selection["arguments"], pool, item["events"])
                    except TOOL_ERRORS as error:
                        item.update(status="verification_rejected", answer=str(error)[:300])
                    else:
                        item.update(status="passed", inspected_tool=tool,
                                    answer=f"Обновил {tool['name']} до v{tool['version']}. "
                                           f"Пройдено проверок: {len(tool['checks'])}.")
                    output(item["answer"])
                    continue
                if name == "tool_call":
                    try:
                        item.update(run_tool_call(selection, Library(library_path), pool, item["events"]))
                    except TOOL_ERRORS as error:
                        detail = error.message if hasattr(error, "message") else str(error)
                        item.update(status="verification_rejected", answer=f"Вызов инструмента отклонён. {detail[:250]}")
                    output(item["answer"])
                    continue
                if name in ("tool_chain", "web_task", "web_preview", "web_design"):
                    final_web_tool = {"web_preview": "site_preview", "web_design": "design_card"}.get(name)
                    chain_web = web if name != "tool_chain" else None
                    chain_cards = cards if chain_web else [card for card in cards if card.get("kind") != "web_workflow"]
                    chain_question = question if chain_web else model_question
                    item.update(run_chain(chain_question, chain_cards, Library(library_path), pool, generate, item["events"],
                                          verify=verify, system=system, web=chain_web, final_web_tool=final_web_tool,
                                          preferred=preferred, pair_actions=pair_actions,
                                          literal_steps=selection.get("literal_steps"),
                                          literal_repeat=selection.get("literal_repeat")))
                    output(item["answer"])
                    continue
                plan = None
                if name in ("unsupported", "direct_answer"):
                    if benchmark:
                        raise ValueError("Распознавание задачи завершилось unsupported")
                    required = CREATE_REQUEST.search(question) is not None
                    if name == "unsupported" and verify is not None:
                        try:
                            plan = plan_tool(model_question, Library(library_path), pool, generate, verify, item["events"],
                                             required=required, fixed_arguments=_explicit_arguments(question))
                        except PlanRejected as error:
                            item.update(status="verification_rejected", answer=str(error))
                            output(item["answer"])
                            continue
                    if plan is None:
                        if required:
                            item.update(status="verification_rejected",
                                        answer="Создание остановлено до сохранения. Нужен проверенный план.")
                            output(item["answer"])
                            continue
                        if hasattr(generate, "reply") and name == "direct_answer":
                            text = generate.reply(direct_messages(question, previous_turn))
                            if not text.strip():
                                raise ValueError("Модель вернула пустой ответ.")
                            item.update(status="answered_directly", answer=text)
                            output(text)
                            continue
                        reply = answer_direct(model_question, generate=generate, system=system, events=item["events"])
                        if reply["action"] == "ANSWER":
                            item.update(status="answered_directly", answer=reply["text"])
                        else:
                            item.update(status="unsupported", answer=reply["reason"])
                        output(item["answer"])
                        continue
                prompt = system
                tool_request = model_question
                library = Library(library_path)
                if plan is not None:
                    contract = plan.contract
                    name = contract.operation
                    arguments, expected = plan.arguments, plan.expected
                    prompt += (f"\n\nСпецификация инструмента {compact(plan.specification)}. "
                               "Реализуй эту операцию для всех допустимых входов в Python run(arguments). "
                               "EvoMind передаст согласованные аргументы при вызове.")
                    formatter = lambda value: f"Вход инструмента — {compact(arguments)}. Результат — {compact(value)}."
                    item.update(operation=name, verification=contract.verification, arguments=arguments,
                                answer_hint=plan.answer_hint, explanation=plan.specification)
                elif name == VIEW_CONTRACT.operation:
                    contract = VIEW_CONTRACT
                    arguments = {"tools": list_saved_tools(library_path)}
                    expected = expected_view(arguments)
                    formatter = format_cards
                    prompt += f"\n\n{VIEW_INSTRUCTIONS}"
                elif name == DETAIL_CONTRACT.operation:
                    target = pick_tool(question, library=library, pool=pool, generate=generate, system=system,
                                       item=item)
                    if target is None:
                        item.update(status="tool_not_found", answer="В библиотеке не найден запрошенный инструмент.")
                        output(item["answer"])
                        continue
                    viewer = item["viewer"]
                    output(f"Список получен через {viewer['tool_id']} v{viewer['version']}.")
                    contract = DETAIL_CONTRACT
                    arguments = {"tool": {key: target[key] for key in DETAIL_FIELDS}}
                    expected = expected_details(arguments)
                    formatter = format_details
                    prompt += f"\n\n{DETAIL_INSTRUCTIONS}"
                    tool_request = "Покажи код и схемы инструмента по переданной записи из библиотеки."
                    item["inspected_tool"] = {key: target[key] for key in ("tool_id", "version", "name")}
                else:
                    operation = operations[name]
                    contract = operation.contract
                    arguments = selection["arguments"]
                    expected = operation.oracle(arguments)
                    formatter = operation.format_answer
                    if operation.explanation:
                        item["explanation"] = operation.explanation
                if benchmark and (name, arguments, expected) != benchmark:
                    raise ValueError(f"Неверно распознана операция или её данные: {compact(selection)}")
                if contract.reference:
                    item["reference"] = contract.reference
                    function = name.removeprefix("sympy:")
                    call = f"{function}({arguments['n']})"
                    prompt += (f"\n\nОперация {function}. Для текущего запроса выбран вход "
                               f"{compact(arguments)}. При вызове используй это значение n. "
                               "Если нужен новый инструмент, реализуй его на обычном Python без импортов.")
                    formatter = lambda value, call=call: f"{call} = {value}."
                include_source = name != DETAIL_CONTRACT.operation and SOURCE_REQUEST.search(question) is not None
                outcome = solve(tool_request, arguments, expected, contract=contract,
                                library=library, pool=pool, generate=generate, system=prompt,
                                events=item["events"], format_answer=formatter,
                                include_source=include_source)
                item.update(outcome, status="passed", arguments=arguments)
                ref = (outcome["tool_id"], outcome["version"])
                if benchmark and name in refs and (outcome["created"] or refs[name] != ref):
                    raise ValueError(f"В повторном запросе выбран другой инструмент для {name}")
                refs[name] = ref
                status = "Создан и сохранён" if outcome["created"] else "Использован из библиотеки"
                test_note = (f" Сверено {len(contract.probes)} значений с SymPy." if contract.reference else "")
                if contract.verification:
                    test_note = f" Пройдено {len(contract.probes)}/{len(contract.probes)} тестов по эталону базовой Qwen."
                separator = " "
                if name in (VIEW_CONTRACT.operation, DETAIL_CONTRACT.operation):
                    separator = "\n"
                    test_note = f" Проверки каталога — {len(contract.probes)}/{len(contract.probes)}."
                output(f"{outcome['answer']}{separator}{status} {ref[0]} v{ref[1]}.{test_note}")
                if "source" in outcome:
                    output(f"\nКод инструмента {ref[0]} v{ref[1]}\n{outcome['source']}")
        statuses = {item["status"] for item in report["requests"]}
        status = next((status for status in ("verification_rejected", "chain_rejected", "chain_unavailable")
                       if status in statuses), "passed")
        report.update(status=status, tools_by_operation=refs)
    except Exception as error:
        report.update(status="failed", error=f"{type(error).__name__}: {error}")
        raise
    finally:
        trace_path.write_text(json.dumps(report, ensure_ascii=False, indent=2, allow_nan=False), encoding="utf-8")
        output(f"Трассировка {trace_path}\nБиблиотека {library_path}")
    return report
