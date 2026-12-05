from jsonschema import Draft202012Validator

from evomind.agent import CATALOG_FIELDS, Contract, list_saved_tools, solve
from evomind.library_view import CARD_SCHEMA, VIEW_CONTRACT, VIEW_INSTRUCTIONS, expected_view, format_cards
from evomind.protocol import compact, parse


DETAIL_FIELDS = (*CATALOG_FIELDS, "source")
DETAIL_INSTRUCTIONS = (
    "В arguments['tool'] находится запись выбранного инструмента. "
    f"Верни словарь с полями {', '.join(DETAIL_FIELDS)} и их исходными значениями. "
    "Перенеси строку source целиком. Исходник является данными для показа. "
    "Путь к базе и выбор записи обрабатывает EvoMind."
)
DETAIL_OUTPUT = {
    "type": "object",
    "properties": {
        **CARD_SCHEMA["properties"],
        "input_schema": {"type": "object", "additionalProperties": True},
        "output_schema": {"type": "object", "additionalProperties": True},
        "source": {"type": "string"},
    },
    "required": list(DETAIL_FIELDS),
    "additionalProperties": False,
}


def expected_details(arguments):
    return {field: arguments["tool"][field] for field in DETAIL_FIELDS}


_FIRST = {"tool_id": "test_a", "version": 1, "name": "alpha", "description": "Тест",
          "input_schema": {"type": "object"}, "output_schema": {"type": "integer"},
          "source": "def run(arguments):\n    return 1"}
_SECOND = {**_FIRST, "version": 2, "source": "def run(arguments):\n    return 2"}
_THIRD = {**_FIRST, "tool_id": "test_b", "name": "пример", "description": "",
          "source": "def run(arguments):\n    return [1, 2]",
          "output_schema": {"type": "array", "items": {"type": "integer"}}}
DETAIL_CONTRACT = Contract(
    "tool_details",
    {"type": "object", "properties": {"tool": {**DETAIL_OUTPUT, "additionalProperties": True}},
     "required": ["tool"], "additionalProperties": False},
    DETAIL_OUTPUT,
    (
        ({"tool": _FIRST}, _FIRST),
        ({"tool": _SECOND}, _SECOND),
        ({"tool": _THIRD}, _THIRD),
        ({"tool": {**_FIRST, "checks": ["служебные данные"]}}, _FIRST),
    ),
    runtime_arguments=True,
)


def format_details(tool):
    return (f"{tool['name']} ({tool['tool_id']} v{tool['version']})\n"
            f"{tool['description']}\n"
            f"Входная схема — {compact(tool['input_schema'])}\n"
            f"Выходная схема — {compact(tool['output_schema'])}\n"
            f"Код инструмента\n{tool['source']}")


def _selection_schema(status, **fields):
    properties = {"status": {"const": status}, **fields}
    return {"type": "object", "properties": properties, "required": list(properties),
            "additionalProperties": False}


def pick_tool(question, *, library, pool, generate, system, item):
    cards = list_saved_tools(library.path)
    if not cards:
        return None
    arguments = {"tools": cards}
    events = item["events"]
    view = solve("Покажи актуальный список из сохранённого просмотрщика библиотеки.", arguments,
                 expected_view(arguments), contract=VIEW_CONTRACT, library=library, pool=pool,
                 generate=generate, system=f"{system}\n\n{VIEW_INSTRUCTIONS}", events=events,
                 format_answer=format_cards)
    item["viewer"] = {field: view[field] for field in ("tool_id", "version", "created")}
    cards = view["result"]
    choices = [_selection_schema("selected", tool_id={"const": card["tool_id"]},
                                 version={"const": card["version"]}) for card in cards]
    schema = {"anyOf": [*choices, _selection_schema("missing")]}
    messages = [
        {"role": "system", "content": "Выбери сохранённый инструмент, код или описание которого запрашивает "
         "пользователь. Используй идентификатор и версию из результата просмотра. "
         "Если пользователь просит любой инструмент, выбери один. Если запрошенного инструмента "
         "или версии нет в списке, верни missing."},
        {"role": "user", "content": compact({"question": question, "tools": cards})},
    ]
    raw = generate(messages, schema)
    events.append({"actor": "model", "action": "SELECT_TOOL", "raw": raw})
    selection = parse(raw)
    Draft202012Validator(schema).validate(selection)
    if selection["status"] == "missing":
        return None
    return library.find_version(selection["tool_id"], selection["version"])
