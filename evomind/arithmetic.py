import ast
import operator
import re
from dataclasses import dataclass
from decimal import Decimal, localcontext
from fractions import Fraction
from math import isfinite, isqrt

from jsonschema import Draft202012Validator, ValidationError

from evomind.math_tools import MAX_EXPONENT
from evomind.protocol import compact, parse, plan_json


REQUEST = re.compile(
    r"\b(?:найди(?:те)?|вычисли(?:те)?|посчитай(?:те)?)\s+"
    r"(?:значение\s+)?(?:арифметического\s+)?выражени[ея]\b", re.IGNORECASE,
)
_LITERAL_PREFIX = re.compile(
    r"^(?:пожалуйста,?\s+)?(?:(?:найди(?:те)?|вычисли(?:те)?|посчитай(?:те)?)\b"
    r"(?:\s+(?:значение\s+)?(?:арифметического\s+)?выражени[ея]\b)?|сколько\s+будет\b)\s*:?\s*",
    re.IGNORECASE,
)
_FORMULA_CHARACTERS = re.compile(r"(?:[0-9.()+*/% \t-]|sqrt)+")
_FORMULA_SYMBOLS = str.maketrans({"×": "*", "·": "*", "÷": "/", ":": "/", "−": "-", "^": "**", "√": "sqrt"})
_RESULT_OPERATORS = {"math:add": "+", "math:subtract": "-", "math:multiply": "*", "math:divide": "/",
                     "math:power": "**", "math:remainder": "%"}
SCHEMA = {"type": "object", "properties": {"expression": {"type": "string"}},
          "required": ["expression"], "additionalProperties": False}
INSTRUCTIONS = (
    "Переведи условие в одно числовое выражение. Используй цифры, десятичную точку, скобки, "
    "операции +, -, *, /, ** и sqrt(x). Сохрани все исходные числа и действия, включая самое последнее. "
    "Расставь скобки по смыслу текста. Не вычисляй части выражения и не пиши ответ числом. "
    "Если в запросе есть список распознанных чисел, перенеси их в формулу дословно. "
    "Верни формулу в поле expression."
)

_ONES = ("один одна одно одного одной", "два две двух", "три трех", "четыре четырех", "пять пяти",
         "шесть шести", "семь семи", "восемь восьми", "девять девяти")
_TEENS = ("десять десяти", "одиннадцать одиннадцати", "двенадцать двенадцати", "тринадцать тринадцати",
          "четырнадцать четырнадцати", "пятнадцать пятнадцати", "шестнадцать шестнадцати",
          "семнадцать семнадцати", "восемнадцать восемнадцати", "девятнадцать девятнадцати")
_TENS = ("двадцать двадцати", "тридцать тридцати", "сорок сорока", "пятьдесят пятидесяти",
         "шестьдесят шестидесяти", "семьдесят семидесяти", "восемьдесят восьмидесяти", "девяносто девяноста")
_HUNDREDS = ("сто ста", "двести двухсот", "триста трехсот", "четыреста четырехсот", "пятьсот пятисот",
             "шестьсот шестисот", "семьсот семисот", "восемьсот восьмисот", "девятьсот девятисот")
_VALUES = {form: index * factor for group, start, factor in
           ((_ONES, 1, 1), (_TEENS, 10, 1), (_TENS, 2, 10), (_HUNDREDS, 1, 100))
           for index, forms in enumerate(group, start) for form in forms.split()}


def _alternatives(group):
    return "(?:" + "|".join(" ".join(group).replace("е", "[её]").split()) + ")"


_ONE, _TEEN, _TEN, _HUNDRED = map(_alternatives, (_ONES, _TEENS, _TENS, _HUNDREDS))
_COMPOUND = re.compile(
    rf"\b(?:{_HUNDRED}\s+(?:{_TEN}(?:\s+{_ONE})?|{_TEEN}|{_ONE})|{_TEN}\s+{_ONE})\b", re.IGNORECASE,
)
_SCALE = r"(?:тысяч|миллион|миллиард|триллион)\w*"
_LEFT_SCALE = re.compile(rf"\b{_SCALE}\s*$", re.IGNORECASE)
_RIGHT_SCALE_OR_DECIMAL = re.compile(rf"\s+(?:{_SCALE}|цел\w*)\b", re.IGNORECASE)
_DECIMAL = re.compile(r"(?:[0-9]+(?:\.[0-9]+)?|\.[0-9]+)\Z")
_BINARY = {ast.Add: operator.add, ast.Sub: operator.sub, ast.Mult: operator.mul, ast.Div: operator.truediv,
           ast.Mod: operator.mod}


def normalize_numbers(text):
    numbers = []

    def substitute(match):
        words = match.group()
        if (_LEFT_SCALE.search(text, 0, match.start())
                or _RIGHT_SCALE_OR_DECIMAL.match(text, match.end())):
            return words
        value = sum(_VALUES[word] for word in words.casefold().replace("ё", "е").split())
        numbers.append(value)
        return str(value)

    return _COMPOUND.sub(substitute, text), sorted(set(numbers))


@dataclass(frozen=True)
class Formula:
    expression: str
    value: Fraction
    approximate: bool


def literal_formula(question):
    """Recognize a complete expression so its operands never pass through a model."""
    text = question.strip()
    prefix = _LITERAL_PREFIX.match(text)
    if prefix is not None:
        text = text[prefix.end():]
    if text.endswith(("?", "=", ".")):
        text = text[:-1].rstrip()
    expression = re.sub(r"(?<=[0-9]),(?=[0-9])", ".", text.casefold().translate(_FORMULA_SYMBOLS))
    if not _FORMULA_CHARACTERS.fullmatch(expression) or not re.search(r"[0-9]", expression):
        return None
    if prefix is None and not any(symbol in expression for symbol in "+-*/%("):
        return None
    return expression


def _binary_formula(tool_id, left, right):
    if tool_id == "math:distance":
        left, right = max(left, right), min(left, right)
        tool_id = "math:subtract"
    a, b = (format(value, "f") if isinstance(value, Decimal) else str(value) for value in (left, right))
    if tool_id == "math:rectangle_perimeter":
        return f"2 * (({a}) + ({b}))"
    return f"({a}) {_RESULT_OPERATORS[tool_id]} ({b})"


def fraction_formula(result, tool_id, operand):
    if re.fullmatch(r"-?[0-9]+/[1-9][0-9]*", result):
        return _binary_formula(tool_id, result, operand)
    return None


def _rounds_as_number(value):
    if isinstance(value, Fraction) and value.denominator == 1:
        return False
    try:
        number = float(value)
    except OverflowError:
        return True
    return not isfinite(number) or Fraction(str(number)) != value


def exact_binary_formula(tool_id, left, right):
    decimals = [value for value in (left, right) if isinstance(value, Decimal)]
    if tool_id == "math:rectangle_perimeter" and min(left, right) < 0:
        return None
    if not (decimals or tool_id == "math:divide" or (tool_id == "math:power" and right < 0)):
        return None
    expression = _binary_formula(tool_id, left, right)
    if any(_rounds_as_number(value) for value in decimals):
        return expression
    try:
        return expression if _rounds_as_number(evaluate(expression).value) else None
    except (SyntaxError, ValueError, ArithmeticError, RecursionError):
        return expression if decimals else None


def exact_chain_formula(operations):
    """Keep a fully recognized chain in rational arithmetic when a step would round."""
    expressions = []
    needs_exact = False
    for tool_id, arguments in operations:
        operands = arguments["a"], arguments["b"]
        # Recognized distances and perimeters take literal operands.
        if tool_id == "math:rectangle_perimeter" and min(operands) < 0:
            return None
        needs_exact |= any(isinstance(value, Decimal) and _rounds_as_number(value) for value in operands)
        left, right = (expressions[value["$result"] - 1] if isinstance(value, dict) else value for value in operands)
        expression = _binary_formula(tool_id, left, right)
        expressions.append(expression)
        try:
            result = evaluate(expression).value
        except (SyntaxError, ValueError, ArithmeticError, RecursionError):
            return expression if needs_exact else None
        needs_exact |= _rounds_as_number(result)
    return expressions[-1] if needs_exact else None


def evaluate(expression, required_numbers=()):
    expression = expression.strip()
    if len(expression) > 500 or "\n" in expression or "#" in expression:
        raise ValueError("Нужна одна короткая числовая формула.")
    tree = ast.parse(expression, mode="eval")
    if sum(1 for _ in ast.walk(tree)) > 100:
        raise ValueError("Формула слишком длинная.")
    literals = set()
    approximate = False

    def calculate(node):
        nonlocal approximate
        if isinstance(node, ast.Constant):
            token = ast.get_source_segment(expression, node)
            if token is None or len(token) > 50 or not _DECIMAL.fullmatch(token):
                raise ValueError("Числа в формуле должны быть целыми или десятичными.")
            value = Fraction(token)
            literals.add(value)
        elif isinstance(node, ast.UnaryOp) and type(node.op) in (ast.UAdd, ast.USub):
            value = calculate(node.operand)
            if isinstance(node.op, ast.USub):
                value = -value
        elif isinstance(node, ast.BinOp) and type(node.op) in _BINARY:
            value = _BINARY[type(node.op)](calculate(node.left), calculate(node.right))
        elif isinstance(node, ast.BinOp) and isinstance(node.op, ast.Pow):
            base, exponent = calculate(node.left), calculate(node.right)
            if exponent.denominator != 1 or abs(exponent) > MAX_EXPONENT:
                raise ValueError(f"Показатель степени должен быть целым от −{MAX_EXPONENT} до {MAX_EXPONENT}.")
            value = base ** int(exponent)
        elif (isinstance(node, ast.Call) and isinstance(node.func, ast.Name) and node.func.id == "sqrt"
              and len(node.args) == 1 and not node.keywords):
            radicand = calculate(node.args[0])
            if radicand < 0:
                raise ValueError("Для квадратного корня нужно неотрицательное число.")
            p, q = isqrt(radicand.numerator), isqrt(radicand.denominator)
            if Fraction(p * p, q * q) == radicand:
                value = Fraction(p, q)
            else:
                approximate = True
                with localcontext(prec=40):
                    value = Fraction((Decimal(radicand.numerator) / Decimal(radicand.denominator)).sqrt())
        else:
            raise ValueError("Допустимы только числа, арифметические операции и sqrt(x).")
        if max(value.numerator.bit_length(), value.denominator.bit_length()) > 4096:
            raise ValueError("Промежуточное число слишком велико.")
        return value

    value = calculate(tree.body)
    missing = sorted(set(required_numbers) - literals)
    if missing:
        raise ValueError(f"В формуле пропущены числа из условия {missing}.")
    return Formula(expression, value, approximate)


def _transcribe(reader, actor, task, events, instruction, *, thinking=False):
    if "previous_turn" in task:
        instruction += (" Подставляй значение из previous_turn или его списка earlier, когда question ссылается "
                        "на соответствующий ответ по содержанию или номеру turn.")
    messages = [{"role": "system", "content": f"{INSTRUCTIONS} {instruction}"},
                {"role": "user", "content": compact(task)}]
    events.append({"actor": actor, "action": "TRANSCRIBE_EXPRESSION", "status": "running"})
    raw = plan_json(reader, messages, SCHEMA, events) if thinking else reader(messages, SCHEMA)
    event = {"actor": actor, "action": "TRANSCRIBE_EXPRESSION", "raw": raw}
    try:
        proposal = parse(raw)
        Draft202012Validator(SCHEMA).validate(proposal)
        formula = evaluate(proposal["expression"], task["numbers"])
    except (ValidationError, ValueError, SyntaxError, ArithmeticError, RecursionError) as error:
        detail = error.message if isinstance(error, ValidationError) else str(error)
        events.append({**event, "status": "rejected", "error": detail[:250]})
        return None
    event.update(status="ok", expression=formula.expression, value=str(formula.value))
    if formula.approximate:
        event["approximate_value"] = _display_value(formula)
    events.append(event)
    return formula


def _agrees(left, right):
    if left.approximate or right.approximate:
        return abs(left.value - right.value) <= max(abs(left.value), abs(right.value), Fraction(1)) / 10**30
    return left.value == right.value


def _display_value(formula):
    if formula.approximate:
        with localcontext(prec=15):
            return str(Decimal(formula.value.numerator) / Decimal(formula.value.denominator))
    return int(formula.value) if formula.value.denominator == 1 else str(formula.value)


def _answer(formula, events):
    value = _display_value(formula)
    marker = "приблизительно " if formula.approximate else ""
    events.append({"actor": "runtime", "action": "EVALUATE_EXPRESSION", "status": "ok",
                   "expression": formula.expression, "result": value, "approximate": formula.approximate})
    return {"status": "passed", "expression": formula.expression, "result": value, "approximate": formula.approximate,
            "answer": f"Формула — {formula.expression}\nРезультат — {marker}{value}."}


def solve_expression(question, generate, verify, events, *, previous_turn=None, literal=None):
    if literal is not None:
        try:
            return _answer(evaluate(literal), events)
        except ZeroDivisionError:
            reason = "Деление на ноль невозможно."
        except ValueError as error:
            reason = str(error)
        except (SyntaxError, ArithmeticError, RecursionError):
            reason = "Проверь числа, знаки и скобки в выражении."
        events.append({"actor": "runtime", "action": "EVALUATE_EXPRESSION", "status": "rejected",
                       "expression": literal[:500], "error": reason})
        return {"status": "verification_rejected", "answer": reason}

    normalized, numbers = normalize_numbers(question)
    task = {"question": normalized, "numbers": numbers}
    if previous_turn is not None:
        task["previous_turn"] = previous_turn
    reviewer = generate if verify is None else verify
    actor = "model" if verify is None else "base_model"
    proposal = _transcribe(generate, "model", task, events, "Запиши выражение целиком.", thinking=True)
    reference = _transcribe(reviewer, actor, task, events, "Проследи последовательность действий с начала до конца.")
    if proposal and reference and _agrees(proposal, reference):
        return _answer(proposal, events)

    candidates = [formula for formula in (proposal, reference) if formula is not None]
    if candidates:
        revised = _transcribe(
            reviewer, actor, {**task, "candidates": [formula.expression for formula in candidates]}, events,
            "Проверь числа, знаки, группировку и последнее действие по условию. Запиши сверенную формулу.",
        )
        if revised and any(_agrees(revised, candidate) for candidate in candidates):
            return _answer(revised, events)
    return {"status": "verification_rejected",
            "answer": "Разбор условия не сошёлся. Пришли выражение в числах и скобках."}
