from evomind.agent import Contract


CARD_SCHEMA = {
    "type": "object",
    "properties": {"tool_id": {"type": "string"}, "version": {"type": "integer"},
                   "name": {"type": "string"}, "description": {"type": "string"}},
    "required": ["tool_id", "version", "name", "description"],
    "additionalProperties": False,
}
CARDS_SCHEMA = {"type": "array", "items": CARD_SCHEMA}
VIEW_INSTRUCTIONS = (
    "Python-функция run(arguments) получает список словарей в arguments['tools']. "
    "Верни список исходных карточек, отсортированный по имени name. При одинаковом name "
    "сравнивай именно tool_id. Поле version переноси вместе с остальными полями. "
    "Результат пустого входа — пустой список. Оставь все поля карточек и их значения. "
    "Используй встроенную sorted с ключом. Чтение SQLite и вывод пользователю делает EvoMind."
)


_ZETA = {"tool_id": "test_a", "version": 2, "name": "zeta", "description": "Последний по названию"}
_ALPHA_B = {"tool_id": "test_b", "version": 1, "name": "alpha", "description": "Второй при совпадении"}
_ALPHA_A = {"tool_id": "test_a", "version": 1, "name": "alpha", "description": "Первый при совпадении"}
VIEW_CONTRACT = Contract(
    "catalog_view",
    {"type": "object", "properties": {"tools": CARDS_SCHEMA}, "required": ["tools"],
     "additionalProperties": False},
    CARDS_SCHEMA,
    (
        ({"tools": []}, []),
        ({"tools": [_ZETA]}, [_ZETA]),
        ({"tools": [_ZETA, _ALPHA_B]}, [_ALPHA_B, _ZETA]),
        ({"tools": [_ALPHA_B, _ALPHA_A]}, [_ALPHA_A, _ALPHA_B]),
    ),
    runtime_arguments=True,
)


def expected_view(arguments):
    return sorted(arguments["tools"], key=lambda tool: (tool["name"], tool["tool_id"]))


def format_cards(cards):
    lines = [f"Сохранённых инструментов в библиотеке — {len(cards)}."]
    lines.extend(f"• {tool['name']} ({tool['tool_id']} v{tool['version']}) — {tool['description']}"
                 for tool in cards)
    return "\n".join(lines)
