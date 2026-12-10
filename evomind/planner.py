from dataclasses import dataclass
from itertools import product
from math import ceil, floor

from jsonschema import Draft202012Validator, SchemaError, ValidationError

from evomind.agent import CATALOG_FIELDS, TOOL_ERRORS, Contract, generated_python, run_tool
from evomind.protocol import compact, parse, plan_json


VERIFICATION = "base_qwen_reference_executed_in_monty"
TESTS = 4
_OMITTED = object()
SCHEMA_KEYS = {
    "object": {"properties", "required", "additionalProperties"},
    "array": {"items", "minItems", "maxItems"},
    "string": {"minLength", "maxLength"},
    "integer": {"minimum", "maximum"},
    "number": {"minimum", "maximum"},
    "boolean": set(),
    "null": set(),
}
SCHEMA_ANNOTATIONS = {"description", "title"}


class PlanRejected(ValueError):
    """The task or test proposal failed the checks required for saving."""


@dataclass(frozen=True)
class CheckedPlan:
    contract: Contract
    specification: str
    arguments: dict
    expected: object
    answer_hint: dict | None = None


def _record(**fields):
    return {"type": "object", "properties": fields, "required": list(fields), "additionalProperties": False}


def _status(value, **fields):
    return _record(status={"const": value}, **fields)


REQUIRED_PLAN_SCHEMA = _status(
    "planned",
    name={"type": "string", "minLength": 1, "maxLength": 80},
    specification={"type": "string", "minLength": 1, "maxLength": 500},
    input_schema={"type": "object", "additionalProperties": True},
    output_schema={"type": "object", "additionalProperties": True},
    arguments={"type": "object", "additionalProperties": True},
    probes={"type": "array", "minItems": TESTS, "maxItems": TESTS,
            "items": _record(arguments={"type": "object", "additionalProperties": True})},
)
REQUIRED_PLAN_SCHEMA["properties"]["answer_hint"] = _record(
    subject={"type": "string", "minLength": 1, "maxLength": 100},
    method={"type": "string", "minLength": 1, "maxLength": 180},
)
REQUIRED_PLAN_SCHEMA["properties"]["answer_hint"]["required"] = ["subject"]
PLAN_SCHEMA = {"anyOf": [REQUIRED_PLAN_SCHEMA, _status("unsupported")]}
BOUND_PLAN_SCHEMA = {"anyOf": [
    {**REQUIRED_PLAN_SCHEMA,
     "properties": {field: schema for field, schema in REQUIRED_PLAN_SCHEMA["properties"].items()
                    if field != "arguments"},
     "required": [field for field in REQUIRED_PLAN_SCHEMA["required"] if field != "arguments"]},
    _status("unsupported"),
]}
REFERENCE_SCHEMA = {"anyOf": [
    _status("ready", source={"type": "string"}),
    _status("unsupported", reason={"type": "string"}),
]}


def normalize_tool_schema(raw):
    kind = raw.get("type") if isinstance(raw, dict) else None
    if not isinstance(kind, str) or kind not in SCHEMA_KEYS:
        raise PlanRejected("Схема инструмента должна использовать простые типы JSON.")
    if raw.keys() - (SCHEMA_KEYS[kind] | SCHEMA_ANNOTATIONS | {"type"}):
        raise PlanRejected("Предложенная схема содержит неподдерживаемое ограничение.")
    schema = {key: value for key, value in raw.items() if key not in SCHEMA_ANNOTATIONS}
    if kind == "object":
        properties = schema.get("properties", {})
        if not isinstance(properties, dict) or schema.get("additionalProperties", False) is not False:
            raise PlanRejected("У объекта нужен явный набор разрешённых полей.")
        schema["properties"] = {key: normalize_tool_schema(value) for key, value in properties.items()}
        schema.setdefault("required", list(properties))
        schema["additionalProperties"] = False
    if kind == "array":
        schema["items"] = normalize_tool_schema(schema.get("items"))
    return schema


def _variants(value):
    if isinstance(value, dict):
        for key, item in value.items():
            for alternative in _variants(item):
                yield {**value, key: alternative}
    elif isinstance(value, list):
        yield from ([], value[:1], value[:-1], value[::-1], value + value)
        for index, item in enumerate(value):
            for alternative in _variants(item):
                yield [*value[:index], alternative, *value[index + 1:]]
    elif isinstance(value, str):
        yield from ("", value[:1], value[:-1], value[::-1], value + "x", "a", "b")
    elif isinstance(value, bool):
        yield not value
    elif isinstance(value, (int, float)):
        yield from (0, 1, -1, value + 1, value - 1)


def _small_domain(schema, limit):
    kind = schema["type"]
    if kind == "boolean":
        return [False, True]
    if kind == "null":
        return [None]
    if kind == "string" and schema.get("maxLength") == 0:
        return [""]
    if kind == "integer" and {"minimum", "maximum"} <= schema.keys():
        first, last = ceil(schema["minimum"]), floor(schema["maximum"])
        return list(range(first, last + 1)) if last - first + 1 <= limit else None
    if kind == "array" and schema.get("maxItems", limit + 1) <= limit:
        minimum = schema.get("minItems", 0)
        maximum = schema["maxItems"]
        if minimum == maximum == 0:
            return [[]]
        lengths = range(minimum, maximum + 1)
        items = _small_domain(schema["items"], limit)
        if items is None or sum(len(items) ** length for length in lengths) > limit:
            return None
        return [list(row) for length in lengths for row in product(items, repeat=length)]
    if kind == "object" and schema.get("additionalProperties") is False:
        required = set(schema["required"])
        fields = schema["properties"]
        domains = []
        size = 1
        for name, field in fields.items():
            domain = _small_domain(field, limit)
            if domain is None:
                return None
            if name not in required:
                domain = [_OMITTED, *domain]
            size *= len(domain)
            if size > limit:
                return None
            domains.append(domain)
        return [{name: value for name, value in zip(fields, row) if value is not _OMITTED}
                for row in product(*domains)]
    return None


def _prepare_inputs(proposal, schema, events):
    validator = Draft202012Validator(schema)

    def validate(arguments, label):
        try:
            validator.validate(arguments)
        except ValidationError as error:
            raise PlanRejected(f"{label} {compact(arguments)[:100]}. {error.message[:120]}") from error

    actual = proposal["arguments"]
    validate(actual, "Аргументы запроса")
    probes = [probe["arguments"] for probe in proposal["probes"]]
    target_count = len(probes) + 1
    inputs = [actual]
    domain = _small_domain(schema, target_count)
    if domain is not None and actual in domain:
        inputs.extend(value for value in domain if value != actual and validator.is_valid(value))
        events.append({"actor": "runtime", "action": "PREPARE_TEST_INPUTS", "exhaustive": True, "inputs": len(inputs)})
        return inputs

    for index, arguments in enumerate(probes, 1):
        validate(arguments, f"Аргументы теста №{index}")
        if arguments not in inputs:
            inputs.append(arguments)

    unique_count = len(inputs)
    if unique_count < target_count:
        # Iterate over accepted examples too. This can vary multiple object fields
        # while stopping as soon as the required number of inputs is available.
        for seed in inputs:
            for alternative in _variants(seed):
                if alternative not in inputs and validator.is_valid(alternative):
                    inputs.append(alternative)
                    if len(inputs) == target_count:
                        events.append({"actor": "runtime", "action": "PREPARE_TEST_INPUTS",
                                       "duplicates_removed": target_count - unique_count,
                                       "added_inputs": inputs[unique_count:]})
                        return inputs
        raise PlanRejected("По входной схеме не удалось подобрать четыре разных тестовых входа.")
    return inputs


def _evaluate_reference(source, input_schema, output_schema, inputs, pool):
    reference = {"source": generated_python(source), "input_schema": input_schema, "output_schema": output_schema}
    cases = []
    for index, arguments in enumerate(inputs):
        try:
            expected = run_tool(pool, reference, arguments)
        except TOOL_ERRORS as error:
            label = "пользовательском входе" if index == 0 else f"тесте №{index}"
            detail = error.message if isinstance(error, ValidationError) else str(error)
            raise PlanRejected(f"Эталонная функция завершилась ошибкой на {label} {compact(arguments)[:100]}. "
                               f"{detail[:110]}") from error
        cases.append((arguments, expected))
    return cases


def _ask(generate, actor, action, system, user, schema, events, *, prepare=None, thinking_attempt=1, first_model=None):
    messages = [{"role": "system", "content": system}, {"role": "user", "content": user}]
    validator = Draft202012Validator(schema)
    for attempt in (1, 2):
        events.append({"actor": "runtime", "action": "MODEL_STEP_STARTED", "step_action": action,
                       "generation_attempt": attempt})
        if attempt == 1 and first_model is not None:
            raw = first_model(messages, schema)
        elif action == "PLAN_TOOL" and attempt == thinking_attempt:
            raw = plan_json(generate, messages, schema, events)
        else:
            raw = generate(messages, schema)
        event = {"actor": actor, "action": action, "raw": raw, "generation_attempt": attempt}
        try:
            parsed = parse(raw)
            validator.validate(parsed)
            compact(parsed)
            if attempt < thinking_attempt and parsed["status"] == "unsupported":
                raise PlanRejected("Перепроверь, можно ли выполнить подзадачу с переданными аргументами.")
            prepared = prepare(parsed) if prepare else parsed
        except (ValueError, ValidationError, SchemaError, RecursionError) as error:
            detail = error.message if isinstance(error, (ValidationError, SchemaError)) else str(error)
            events.append({**event, "status": "rejected", "error": detail[:250]})
            if attempt == 2:
                raise PlanRejected(f"Не удалось получить корректный {'план' if action == 'PLAN_TOOL' else 'эталон'} "
                                   f"за две попытки. {detail[:250]}") from error
            correction = {"previous_response": raw[:1600], "validation_error": detail[:250]}
            messages = [messages[0], {"role": "user", "content": f"{user}\n\n"
                        "Предыдущий ответ отклонён. Верни заново только полный JSON по схеме. "
                        f"Сведения об ошибке {compact(correction)}"}]
            continue
        event["status"] = parsed["status"]
        events.append(event)
        return prepared


def plan_tool(question, library, pool, generate, verify, events, *, required=False, fixed_arguments=None,
              chain_context=None, fixed_output_schema=None, fixed_input_schema=None):
    nearby = [{field: tool[field] for field in CATALOG_FIELDS} for tool in library.search(question)]
    fallback = ("Для ответа используй только данные запроса и чистые вычисления." if required else
                "Если нужны сеть, файлы, актуальные внешние данные или нет определённого ответа, верни unsupported.")
    task = question
    inputs_note = (
        "Если задачу можно решить по предоставленным или разрешённым к выбору данным, опиши "
        "вычисление в specification, входную и выходную JSON Schema и arguments. "
        "Если пользователь разрешает выбрать числа или исходные величины, задай конкретный "
        "пример с понятными названиями полей. Выбери данные, из которых следует вычислить ответ. "
        "Например, для площади прямоугольника выбери длину и ширину и вычисли их произведение. "
        "Если пользователь просит только создать инструмент, выбери небольшой вход для первого вызова. "
    )
    schema = REQUIRED_PLAN_SCHEMA if required else PLAN_SCHEMA
    if fixed_arguments is not None:
        planned, unsupported = BOUND_PLAN_SCHEMA["anyOf"]
        if chain_context is not None:
            task += f"\nОбщий запрос для справки — {chain_context}"
        task += f"\n\nФактические аргументы шага {compact(fixed_arguments)}."
        inputs_note = (
            "Опиши вычисление именно для подзадачи этого шага и подбери входную и выходную JSON Schema. "
            "Используй уже переданные имена и значения аргументов. Входная схема должна принимать этот объект "
            "и подходить для повторного использования инструмента на других данных. "
        )
        if chain_context is not None:
            inputs_note += ("Предыдущие вычисления уже выполнены. Их результаты находятся в фактических аргументах. "
                            "Используй эти значения как вход текущего преобразования. ")
        if fixed_input_schema is not None:
            props = planned["properties"]
            planned = {**planned, "properties": {**props, "input_schema": {"const": fixed_input_schema},
                       "probes": {**props["probes"], "items": _record(arguments=fixed_input_schema)}}}
            inputs_note += ("Входная схема уже согласована в плане цепочки. "
                            f"Верни её как input_schema {compact(fixed_input_schema)}. ")
        if fixed_output_schema is not None:
            planned = {**planned, "properties": {
                **planned["properties"], "output_schema": {"const": fixed_output_schema},
            }}
            inputs_note += ("Выходная схема уже согласована в плане цепочки. "
                            f"Верни её как output_schema {compact(fixed_output_schema)}. ")
        schema = {"anyOf": [planned] if required else [planned, unsupported]}

    preparation_events = []
    first_model = None
    if fixed_arguments is not None and fixed_output_schema and fixed_output_schema.get("type") == "string":
        first_model = getattr(generate, "plan_bound_tool", None)

    def prepare(proposal):
        if proposal["status"] == "unsupported":
            return None
        if fixed_arguments is not None:
            proposal["arguments"] = fixed_arguments
        input_schema = normalize_tool_schema(proposal["input_schema"])
        output_schema = normalize_tool_schema(proposal["output_schema"])
        if input_schema["type"] != "object":
            raise PlanRejected("Вход инструмента должен быть объектом arguments.")
        for tool_schema in (input_schema, output_schema):
            Draft202012Validator.check_schema(tool_schema)
        inputs = _prepare_inputs(proposal, input_schema, preparation_events)
        return proposal, input_schema, output_schema, inputs

    try:
        prepared = _ask(
            generate, "model", "PLAN_TOOL",
            "Спроектируй повторно используемую чистую Python-функцию над JSON. "
            f"{inputs_note}"
            "Подбери четыре дополнительных разных входа в probes. Ожидаемые значения вычислит среда. "
            "Для маленькой конечной области перечисли все допустимые входы и заполни оставшиеся позиции повторами. "
            "Входная схема должна принимать все данные, допустимые по постановке. "
            "Выбирай короткие примеры, включая граничный случай и случай, различающий близкие алгоритмы. "
            "Просьбу показать код обработает среда после выполнения. Схемы и тесты описывают сам расчёт. "
            "Допустимы простые типы JSON. Объекты объявляй через properties, required и additionalProperties:false. "
            "Для массивов указывай items. Не пиши реализацию. "
            "Опиши способ вычисления простым и точным предложением в specification. "
            "В answer_hint укажи subject, короткое название искомой величины по-русски без результата. "
            "Используй факты из задачи. Значение результата и статусы инструмента добавит среда. "
            f"Подходящие карточки из библиотеки можно использовать как образец схемы. {fallback}",
            f"{task}\n\nКарточки библиотеки {compact(nearby)}", schema, events,
            prepare=prepare, thinking_attempt=2 if fixed_arguments is not None else 1,
            first_model=first_model,
        )
        if prepared is None:
            return None
        proposal, input_schema, output_schema, inputs = prepared
        for event in preparation_events:
            events.append(event)

        input_check = "Сверь спецификацию с запросом и проверь, соответствует ли предложенный вход данным пользователя. "
        if chain_context is not None:
            input_check = ("Проверь, что спецификация решает подзадачу, а вход принимает переданные аргументы шага. "
                           "Предыдущие шаги уже вычислили эти аргументы. ")
        elif fixed_arguments is not None:
            input_check = "Сверь спецификацию с запросом и проверь, принимает ли схема явно заданный объект пользователя. "

        def prepare_reference(evidence):
            if evidence["status"] != "ready":
                return evidence, ()
            cases = _evaluate_reference(evidence["source"], input_schema, output_schema, inputs, pool)
            return evidence, cases

        evidence, cases = _ask(
            verify, "base_model", "REFERENCE_TOOL",
            "Напиши независимую эталонную реализацию на Python. "
            f"{input_check}"
            "Проверь, что границы входной схемы следуют из постановки задачи. "
            "Верни ready и source с функцией run(arguments), которая принимает объект входной схемы "
            "и вычисляет результат для любого допустимого входа. Используй встроенные функции и обычный Python. "
            "Среда сама выполнит программу на тестах. Если условия расходятся или нужны внешние данные, "
            "верни unsupported и краткую причину.",
            compact({"question": question, "specification": proposal["specification"],
                     "request_arguments": proposal["arguments"], "input_schema": input_schema,
                     "output_schema": output_schema}),
            REFERENCE_SCHEMA, events, prepare=prepare_reference,
        )
        if evidence["status"] != "ready":
            raise PlanRejected(f"Базовая Qwen отклонила постановку. {evidence['reason'][:240]}")
    except (ValidationError, SchemaError) as error:
        raise PlanRejected(f"Схема или тестовые данные отклонены. {error.message[:200]}") from error
    except (ValueError, RecursionError) as error:
        if isinstance(error, PlanRejected):
            raise
        raise PlanRejected("Ответ с планом или эталоном не разобрался как JSON.") from error

    events.append({"actor": "runtime", "action": "COMPUTE_EXPECTED", "status": "ok",
                   "cases": [{"arguments": args, "expected": value} for args, value in cases]})

    arguments, expected = cases[0]
    contract = Contract(f"generated:{proposal['name']}", input_schema, output_schema, tuple(cases[1:] or cases),
                        runtime_arguments=True, verification=VERIFICATION)
    return CheckedPlan(contract, proposal["specification"], arguments, expected, proposal.get("answer_hint"))
