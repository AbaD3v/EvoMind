"""Score held-out decisions using EvoMind and a fresh offline catalog per case."""

from pathlib import Path
from tempfile import TemporaryDirectory

from jsonschema import Draft202012Validator, ValidationError

from evomind.agent import Library
from evomind.card_design import CODE_SCHEMA
from evomind.protocol import compact, parse
from evomind.tool_chain import run_chain
from ml.prepare_tool_decisions import CARD_ROUTES, FixtureWeb
from scoring import same_json


class RetryRequested(RuntimeError):
    """The benchmark allows only one candidate plan."""


def parse_decision(raw, schema):
    score = {"json_valid": False, "schema_valid": False}
    try:
        decision = parse(raw)
        score["json_valid"] = True
        Draft202012Validator(schema).validate(decision)
    except (ValidationError, ValueError, RecursionError) as error:
        score["error"] = (error.message if isinstance(error, ValidationError) else str(error))[:800]
        return None, score
    return decision, {**score, "schema_valid": True}


def score_route(raw, row):
    expected = row["expected"]
    schema = expected["route_schema"] if row["kind"] == "chain" else row["response_schema"]
    actual, score = parse_decision(raw, schema)
    return {**score, "correct": same_json(actual, expected["route"]), "actual": actual}


def bound_slots(plan):
    slots = set()
    for step in [*plan["steps"], *([plan["preview"]] if "preview" in plan else [])]:
        for name, value in step["arguments"].items():
            if isinstance(value, dict) and "$input" in value:
                slots.add((step["tool_id"], name))
    return slots


def score_chain(raw, row, pool):
    candidate, score = parse_decision(raw, row["response_schema"])
    score.update(correct=False, executed=False)
    if candidate is None:
        return score
    if candidate["status"] == "unavailable":
        return {**score, "error": "Планировщик отказался от выполнимой задачи."}
    steps = candidate["steps"]
    if any("create" in step for step in steps):
        return {**score, "error": "Для этой отложенной задачи нужные инструменты уже в библиотеке."}

    reference = parse(row["messages"][-1]["content"])
    wants_save = reference["status"] == "save_workflow"
    if (candidate["status"] == "save_workflow") != wants_save:
        return {**score, "error": "План неверно учитывает просьбу о сохранении инструмента."}
    if wants_save and not bound_slots(reference).issubset(bound_slots(candidate)):
        return {**score, "error": "План потерял вход, который должен меняться между вызовами."}

    goal = row["expected"]["route"]["operation"]
    fixture = row["fixture"]
    web = FixtureWeb(fixture) if goal != "tool_chain" else None
    request = parse(row["messages"][-2]["content"])
    tool_ids = {tool["tool_id"] for tool in fixture["catalog"]}
    cards = [card for card in request["tools"] if card["tool_id"] in tool_ids]
    delivered = False

    def replay(messages, schema):
        nonlocal delivered
        if schema == CODE_SCHEMA and fixture.get("card"):
            return compact(fixture["card"])
        if delivered:
            reason = parse(messages[-1]["content"]).get("error", "План потребовал повторной генерации.")
            raise RetryRequested(reason)
        delivered = True
        # Model inputs are frozen in the holdout. The executor may have newer instructional wording.
        if schema != row["response_schema"] or parse(messages[-1]["content"]) != request:
            raise RuntimeError("Входные данные или схема выполнения отличаются от проверенной версии датасета.")
        return raw

    with TemporaryDirectory(prefix="evomind-kaggle-eval-") as directory:
        library = Library(Path(directory) / "tools.sqlite")
        for tool in fixture["catalog"]:
            library.save(tool["tool_id"], tool)
        try:
            execution = run_chain(row["question"], cards, library, pool, replay, [], verify=replay,
                                  web=web, final_web_tool=CARD_ROUTES.get(goal))
        except RetryRequested as error:
            return {**score, "error": str(error)[:800]}
        except KeyError:
            return {**score, "error": "План обратился к источнику за пределами фикстуры."}

        if execution["status"] != "passed":
            return {**score, "error": execution["answer"]}
        saved = execution.get("saved_workflow")
        save_ok = not wants_save or (saved and library.find_version(saved["tool_id"], saved["version"]) is not None)

    actual = execution["result"]
    score.update(executed=True, actual=actual, correct=bool(save_ok and same_json(actual, row["expected"]["result"])))
    if goal == "web_design":
        score["design_brief"] = execution["executed"][-1]["arguments"].get("brief")
    if not score["correct"]:
        score["error"] = "Итог выполнения или сохранение отличаются от ожидаемых."
    return score


def pair_metrics(old, new, ids, metric):
    outcomes = {key: (bool(old[key][metric]), bool(new[key][metric])) for key in ids}
    previous = sum(a for a, _ in outcomes.values())
    current = sum(b for _, b in outcomes.values())
    return {"old": previous, "new": current, "delta": current - previous, "denominator": len(outcomes),
            "improved": [key for key, (a, b) in outcomes.items() if not a and b],
            "regressed": [key for key, (a, b) in outcomes.items() if a and not b]}
