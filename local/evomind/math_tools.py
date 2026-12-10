import re
from math import isfinite
from textwrap import indent


MAX_EXPONENT = 100

DECIMAL_PARTS = """def decimal_parts(value):
    if isinstance(value, int):
        return value, 0
    mantissa, _, exponent = str(value).partition('e')
    whole, _, decimals = mantissa.partition('.')
    power = int(exponent) if exponent else 0
    return int(whole + decimals), power - len(decimals)"""

ALIGN_DECIMALS = """def align_decimals(a, b):
    left, left_power = decimal_parts(a)
    right, right_power = decimal_parts(b)
    power = min(left_power, right_power)
    return left * 10 ** (left_power - power), right * 10 ** (right_power - power), power"""

DECIMAL_NUMBER = """def decimal_number(coefficient, power):
    if power >= 0:
        return coefficient * 10 ** power
    whole, remainder = divmod(coefficient, 10 ** (-power))
    if remainder == 0:
        return whole
    return float(str(coefficient) + 'e' + str(power))"""


def _binary_tool(operation, name, description, body, *helpers, a_schema=None, b_schema=None):
    number = {"type": "number"}
    inputs = {"type": "object", "properties": {"a": a_schema or number, "b": b_schema or number}, "required": ["a", "b"],
              "additionalProperties": False}
    entry = f"def run(arguments):\n    a, b = arguments['a'], arguments['b']\n{indent(body, '    ')}"
    return {"tool_id": f"math:{operation}", "version": 1, "name": name, "description": description,
            "input_schema": inputs, "output_schema": number, "source": "\n\n".join((entry, DECIMAL_PARTS, *helpers))}


COMPUTE_TOOLS = {tool["tool_id"]: tool for tool in (
    _binary_tool("add", "Сложение", "Вычисляет сумму a + b.",
                 "left, right, power = align_decimals(a, b)\n"
                 "return decimal_number(left + right, power)", ALIGN_DECIMALS, DECIMAL_NUMBER),
    _binary_tool("subtract", "Вычитание", "Вычитает b из a, сохраняя знак разности.",
                 "left, right, power = align_decimals(a, b)\n"
                 "return decimal_number(left - right, power)", ALIGN_DECIMALS, DECIMAL_NUMBER),
    _binary_tool("multiply", "Умножение", "Вычисляет произведение a × b. Удваивает число a с коэффициентом "
                 "удвоения b = 2, утраивает с b = 3.",
                 "left, left_power = decimal_parts(a)\n"
                 "right, right_power = decimal_parts(b)\n"
                 "return decimal_number(left * right, left_power + right_power)", DECIMAL_NUMBER),
    _binary_tool("power", "Возведение в степень", "Возводит a в целую степень b. Квадрат — b = 2, куб — b = 3.",
                 "exponent = int(b)\n"
                 "if exponent == 0:\n"
                 "    return 1\n"
                 "if a == 0:\n"
                 "    if exponent < 0:\n"
                 "        raise ValueError('Ноль нельзя возвести в отрицательную степень.')\n"
                 "    return 0\n"
                 "coefficient, scale = decimal_parts(a)\n"
                 "count = abs(exponent)\n"
                 "if (len(str(abs(coefficient))) + abs(scale)) * count > 1233:\n"
                 "    raise ValueError('Промежуточное число слишком велико.')\n"
                 "raised, shift = coefficient ** count, scale * count\n"
                 "if exponent > 0:\n"
                 "    return decimal_number(raised, shift)\n"
                 "left, right = (10 ** (-shift), raised) if shift < 0 else (1, raised * 10 ** shift)\n"
                 "quotient, remainder = divmod(left, right)\n"
                 "return quotient if remainder == 0 else left / right", DECIMAL_NUMBER,
                 b_schema={"type": "integer", "minimum": -MAX_EXPONENT, "maximum": MAX_EXPONENT}),
    _binary_tool("distance", "Расстояние между числами", "Возвращает абсолютную разность чисел a и b, "
                 "например ширину интервала между этими границами.",
                 "left, right, power = align_decimals(a, b)\n"
                 "return decimal_number(abs(left - right), power)", ALIGN_DECIMALS, DECIMAL_NUMBER),
    _binary_tool("rectangle_perimeter", "Периметр прямоугольника", "Возвращает периметр 2 × (a + b) по длинам сторон a и b.",
                 "left, right, power = align_decimals(a, b)\n"
                 "return decimal_number(2 * (left + right), power)", ALIGN_DECIMALS, DECIMAL_NUMBER,
                 a_schema={"type": "number", "minimum": 0, "title": "Первая сторона (a)"},
                 b_schema={"type": "number", "minimum": 0, "title": "Вторая сторона (b)"}),
    _binary_tool("divide", "Деление", "Делит число a на число b и возвращает частное. Например, a = 24 и b = 3 дают 8.",
                 'if b == 0:\n'
                 '    raise ValueError("Деление на ноль невозможно.")\n'
                 'left, right, _ = align_decimals(a, b)\n'
                 'quotient, remainder = divmod(left, right)\n'
                 'return quotient if remainder == 0 else left / right', ALIGN_DECIMALS),
    _binary_tool("remainder", "Остаток от деления", "Вычисляет остаток при делении числа a на число b (a % b), "
                 "включая дробные числа.",
                 'if b == 0:\n'
                 '    raise ValueError("Деление на ноль невозможно.")\n'
                 'left, right, power = align_decimals(a, b)\n'
                 'return decimal_number(left % right, power)', ALIGN_DECIMALS, DECIMAL_NUMBER),
)}


_OPERAND = r"[+\-−]?[0-9]+(?:[.,][0-9]+)?"
_LITERAL = rf"({_OPERAND})"
_LINKED_OPERAND = rf"(?P<operand>{_OPERAND})"
_POWER_VERB = r"возведи(?:те)?"
_FIXED_EXPONENT = r"\s+в\s+(?P<degree>квадрат|куб)\s*[.!?]?\s*"
_POWER_DEGREES = {"квадрат": 2, "куб": 3}
_LITERAL_POWER = re.compile(rf"\s*(?:пожалуйста,?\s+)?{_POWER_VERB}\s+{_LITERAL}{_FIXED_EXPONENT}", re.IGNORECASE)
_CALCULATE = r"(?:(?:найди|вычисли|посчитай)(?:те)?\s+)?"
_INTERVAL = rf"(?:от\s+{_LITERAL}\s+до\s+{_LITERAL}|{_LITERAL}\s*[–—-]\s*{_LITERAL})"
_TWO_INTERVALS = re.compile(
    rf"\s*{_CALCULATE}ширины\s+(?:(?:двух|2)\s+)?интервалов\s+{_INTERVAL}\s+и\s+{_INTERVAL}\s*[.!?]?\s*",
    re.IGNORECASE,
)
_BINARY_FORMS = (
    ("add", r"сложи(?:те)?", r"и|с"),
    ("subtract", r"вычти(?:те)?", "из"),
    ("multiply", r"умножь(?:те)?", "на"),
    ("power", _POWER_VERB, r"в\s+степень"),
    ("divide", r"раздели(?:те)?", "на"),
    ("distance", r"найди(?:те)?\s+расстояние\s+между", "и"),
    ("remainder", r"найди(?:те)?\s+остаток(?:\s+от\s+деления)?", "на"),
)
_BINARY_REQUESTS = tuple(
    (f"math:{operation}", re.compile(
        rf"\s*(?:пожалуйста,?\s+)?{verb}\s+{_LITERAL}\s+(?:{separator})\s+{_LITERAL}\s*[.!?]?\s*",
        re.IGNORECASE,
    ), operation == "subtract")
    for operation, verb, separator in _BINARY_FORMS
) + (("math:distance", re.compile(
    rf"\s*{_CALCULATE}ширин[ау]\s+интервала\s+{_INTERVAL}\s*[.!?]?\s*",
    re.IGNORECASE,
), False), ("math:rectangle_perimeter", re.compile(
    rf"\s*{_CALCULATE}периметр\s+прямоугольника\s+(?:(?:со\s+сторонами|с\s+длинами\s+сторон)\s+"
    rf"{_LITERAL}\s+и\s+{_LITERAL}|с\s+длиной\s+{_LITERAL}\s+и\s+шириной\s+{_LITERAL})\s*[.!?]?\s*",
    re.IGNORECASE,
), False), ("math:subtract", re.compile(
    rf"\s*{_CALCULATE}разност[ьи]\s+(?:чисел\s+)?{_LITERAL}\s+и\s+{_LITERAL}\s*[.!?]?\s*",
    re.IGNORECASE,
), False))

_RESULT_NOUNS = {
    "math:add": ("сумму", "суммы", "сумме"),
    "math:subtract": ("разность", "разности"),
    "math:multiply": ("произведение", "произведения", "произведению"),
    "math:divide": ("частное", "частного", "частному"),
    "math:remainder": ("остаток", "остатка", "остатку"),
    "math:distance": ("ширину", "ширины", "ширине", "расстояние", "расстояния", "расстоянию"),
    "math:rectangle_perimeter": ("периметр", "периметра", "периметру"),
}
_RESULT_TOOLS = {noun: tool_id for tool_id, nouns in _RESULT_NOUNS.items() for noun in nouns}
_NAMED_RESULT = rf"(?P<result_name>{'|'.join(_RESULT_TOOLS)})"
_RESULT_WORDS = (rf"(?:результат|полученный\s+результат|полученное\s+(?:число|значение|количество)"
                 rf"|его|е[её]|это\s+число|{_NAMED_RESULT})")
_RESULT_SOURCE = rf"(?:результата|полученного\s+(?:результата|числа|значения|количества)|{_NAMED_RESULT})"
_RESULT_TARGET = rf"(?:результату|полученному\s+(?:результату|числу|значению|количеству)|{_NAMED_RESULT})"
_FOLLOW_UP = re.compile(r"^\s*(?:теперь|тогда|затем)\s*,?\s+", re.IGNORECASE)
_LINKED_POWER = re.compile(rf"\s*{_POWER_VERB}\s+{_RESULT_WORDS}{_FIXED_EXPONENT}", re.IGNORECASE)
_MULTIPLIERS = tuple(
    (factor, re.compile(rf"\s*(?:{noun}|{verb}(?:те)?(?:\s+{_RESULT_WORDS})?)\s*[.!?]?\s*", re.IGNORECASE))
    for factor, noun, verb in ((2, "удвоение", "удвой"), (3, "утроение", "утрой"))
)
_LINKED_OPERATIONS = tuple(
    (f"math:{operation}", re.compile(rf"\s*{prefix}\s+{_LINKED_OPERAND}\s*[.!?]?\s*", re.IGNORECASE))
    for operation, prefix in (
        ("multiply", rf"умножь(?:те)?\s+{_RESULT_WORDS}\s+на"),
        ("power", rf"{_POWER_VERB}\s+{_RESULT_WORDS}\s+в\s+степень"),
        ("divide", rf"раздели(?:те)?\s+{_RESULT_WORDS}\s+на"),
        ("remainder", rf"найди(?:те)?\s+остаток\s+от\s+деления\s+{_RESULT_SOURCE}\s+на"),
    )
)
_LINKED_OFFSETS = (
    ("math:add", re.compile(
        rf"\s*(?:прибавь|прибавьте)\s+(?:к\s+{_RESULT_TARGET}\s+)?"
        rf"{_LINKED_OPERAND}\s*[.!?]?\s*", re.IGNORECASE,
    )),
    ("math:subtract", re.compile(
        rf"\s*вычти(?:те)?\s+{_LINKED_OPERAND}(?:\s+из\s+{_RESULT_SOURCE})?"
        r"\s*[.!?]?\s*", re.IGNORECASE,
    )),
)


def _parse_literal(raw, decimal_type=float):
    value = raw.replace("−", "-").replace(",", ".")
    if "." not in value:
        return int(value)
    number = decimal_type(value)
    if decimal_type is float and not isfinite(number):
        raise ValueError("Expected a finite operand.")
    return number


def literal_binary_request(question, *, decimal_type=float):
    """Recognize complete standalone calculations and retain their literal operands."""
    power = _LITERAL_POWER.fullmatch(question)
    if power:
        try:
            return "math:power", {"a": _parse_literal(power[1], decimal_type), "b": _POWER_DEGREES[power["degree"].casefold()]}
        except ValueError:
            return None
    for tool_id, pattern, reverse in _BINARY_REQUESTS:
        match = pattern.fullmatch(question)
        if match is None:
            continue
        try:
            left, right = [_parse_literal(value, decimal_type) for value in match.groups() if value is not None]
        except ValueError:
            return None
        if reverse:
            left, right = right, left
        return tool_id, {"a": left, "b": right}
    return None


def literal_interval_pair(question, *, decimal_type=float):
    match = _TWO_INTERVALS.fullmatch(question)
    if match is None:
        return None
    try:
        a, b, c, d = [_parse_literal(value, decimal_type) for value in match.groups() if value is not None]
    except ValueError:
        return None
    return {"a": a, "b": b}, {"a": c, "b": d}


def _matches_previous_result(match, previous_tool):
    return match is not None and (match["result_name"] is None
                                  or _RESULT_TOOLS[match["result_name"].casefold()] == previous_tool)


def literal_linked_request(question, *, previous_step=1, previous_tool=None, decimal_type=float):
    """Recognize an exact operation on the preceding numeric result."""
    question = _FOLLOW_UP.sub("", question, count=1)
    previous = {"$result": previous_step}
    power = _LINKED_POWER.fullmatch(question)
    if _matches_previous_result(power, previous_tool):
        return "math:power", {"a": previous, "b": _POWER_DEGREES[power["degree"].casefold()]}
    for factor, pattern in _MULTIPLIERS:
        if _matches_previous_result(pattern.fullmatch(question), previous_tool):
            return "math:multiply", {"a": previous, "b": factor}
    for tool_id, pattern in (*_LINKED_OPERATIONS, *_LINKED_OFFSETS):
        match = pattern.fullmatch(question)
        if _matches_previous_result(match, previous_tool):
            try:
                return tool_id, {"a": previous, "b": _parse_literal(match["operand"], decimal_type)}
            except ValueError:
                return None
    return None
