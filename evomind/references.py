"""Discover bounded integer computations with a trusted reference implementation."""

import re
from functools import lru_cache
from inspect import getdoc

from sympy import Function, __version__ as sympy_version
from sympy.functions.combinatorial import numbers

from evomind.agent import Contract


MAX_INDEX = 75
ROMAN_RESULT_REQUEST = re.compile(
    r"(?:запиши|представь|вырази|преобразуй|переведи)(?:те)?\s+"
    r"(?:результат|полученный\s+результат|полученное\s+число|его)\s+"
    r"(?:римскими\s+цифрами|в\s+римские\s+цифры)\s*[.!?]?",
    re.IGNORECASE,
)
ROMAN_SPECIFICATION = (
    "Возвращай каноническую римскую запись целого value от 1 до 3999. "
    "Пары по убыванию — 1000 M, 900 CM, 500 D, 400 CD, 100 C, 90 XC, "
    "50 L, 40 XL, 10 X, 9 IX, 5 V, 4 IV, 1 I. Для каждой пары добавь символы по целому частному "
    "и продолжи с остатком."
)


def roman_numeral(value):
    if type(value) not in (int, float) or not 1 <= value <= 3999 or value != int(value):
        raise ValueError("Для римской записи нужно целое число от 1 до 3999.")
    thousands, hundreds, tens, units = (int(digit) for digit in f"{int(value):04d}")
    return ("M" * thousands
            + ("", "C", "CC", "CCC", "CD", "D", "DC", "DCC", "DCCC", "CM")[hundreds]
            + ("", "X", "XX", "XXX", "XL", "L", "LX", "LXX", "LXXX", "XC")[tens]
            + ("", "I", "II", "III", "IV", "V", "VI", "VII", "VIII", "IX")[units])


ROMAN_CONTRACT = Contract(
    "roman_numeral",
    {"type": "object", "properties": {"value": {"type": "integer", "minimum": 1, "maximum": 3999}},
     "required": ["value"], "additionalProperties": False},
    {"type": "string"},
    tuple(({"value": value}, roman_numeral(value)) for value in (1, 4, 9, 40, 90, 400, 900, 998, 1994, 3999)),
    reference="Каноническая римская запись по десятичным разрядам",
    runtime_arguments=True, accepts_wider_integer_range=True,
    search_query="римские цифры roman numeral",
)


def _integer_value(function, n):
    try:
        result = function(n)
    except (ValueError, TypeError):
        return None
    return int(result) if result.is_Integer else None


@lru_cache(maxsize=1)
def integer_references():
    contracts = {}
    for name, function in sorted(vars(numbers).items()):
        # SymPy 1.14 evaluates this sequence at n - 1 and can return a cached
        # high-index value at n = 0.
        if name == "motzkin":
            continue
        if (name.startswith("_") or not isinstance(function, type)
                or not issubclass(function, Function) or function.__module__ != numbers.__name__
                or 1 not in function.nargs):
            continue
        values = []
        for n in range(1, MAX_INDEX + 1):
            result = _integer_value(function, n)
            if result is None:
                break
            values.append(result)
        if len(values) != MAX_INDEX:
            continue
        zero = _integer_value(function, 0)
        minimum = 0 if zero is not None else 1
        if minimum == 0:
            values.insert(0, zero)
        schema = {
            "type": "object",
            "properties": {"n": {"type": "integer", "minimum": minimum, "maximum": MAX_INDEX}},
            "required": ["n"], "additionalProperties": False,
        }
        contract = Contract(
            operation=f"sympy:{name}", input_schema=schema, output_schema={"type": "integer"},
            probes=tuple(({"n": index}, value) for index, value in enumerate(values, start=minimum)),
            reference=f"{numbers.__name__}.{name} (SymPy {sympy_version})",
        )
        summary = " ".join((getdoc(function) or name).split("\n\n")[0].split())
        contracts[contract.operation] = (summary, contract)
    return contracts
