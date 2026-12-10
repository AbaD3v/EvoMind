"""Export reviewed EvoMind routing and planning dialogues using the runtime prompts."""

import argparse
import hashlib
import json
import re
from collections import Counter
from pathlib import Path
from tempfile import TemporaryDirectory
from unittest.mock import patch

from jsonschema import Draft202012Validator, ValidationError
from pydantic_monty import Monty

from evomind.agent import Library, list_saved_tools, run_tool
from evomind.card_design import CODE_SCHEMA
from evomind.catalog import OPERATIONS, _reference_operation, route
from evomind.protocol import compact, parse
from evomind.references import integer_references
from evomind.tool_chain import run_chain
from evomind.web_tools import WebTools
from ml.prepare_pilot import encode_decision, load_tokenizer, write_rows


ROOT = Path(__file__).resolve().parents[1]
SOURCE = ROOT / "data" / "tool_decisions"
REPAIRS = ROOT / "data" / "create_tool_repairs"
ORIGINAL_TRAIN = ROOT / "build" / "create_tool_repairs" / "train.jsonl"
ORIGINAL_SHA256 = "95588e5af8a6a9249cf1e57d055127ef1b064fdbf56e831632e369f5ee88cc13"
CARD_ROUTES = {"web_preview": "site_preview", "web_design": "design_card"}


class CaptureRoute:
    def __init__(self, target):
        self.target = target
        self.messages = None
        self.schema = None

    def __call__(self, messages, schema):
        if self.messages is not None:
            raise ValueError("The reference decision must work on the first attempt.")
        self.messages, self.schema = messages, schema
        Draft202012Validator(schema).validate(self.target)
        return compact(self.target)


class FixtureWeb(WebTools):
    """Run the real web schemas and binding logic against recorded offline responses."""

    def __init__(self, case):
        super().__init__()
        self.search_key = None if case.get("no_search") else "offline-fixture"
        self.pages = {url: self.page(url, content) for url, content in case.get("pages", {}).items()}
        self.fixtures = {
            "read_page": self.pages,
            "github_profile": {name: self.page(f"https://github.com/{name}", content)
                               for name, content in case.get("profiles", {}).items()},
            "web_search": {query: {"type": "web_search", "query": query,
                                   "results": [{key: self.pages[url][key]
                                                for key in ("url", "title", "description")} for url in urls]}
                           for query, urls in case.get("search", {}).items()},
        }

    @staticmethod
    def page(url, content):
        title, description, body = content
        return {"type": "web_page", "url": url, "title": title, "description": description, "text": body}

    def _fetch(self, name, value, fetch):
        return super()._fetch(name, value, lambda key: self.fixtures[name][key])


def read_cases(split):
    for path in sorted((SOURCE / split).glob("*.txt")):
        family = path.stem
        for number, line in enumerate(path.read_text(encoding="utf-8").splitlines(), 1):
            if not line.strip() or line.startswith("#"):
                continue
            try:
                question, raw = line.split(" | ", 1)
                case = parse(raw)
            except ValueError as error:
                raise ValueError(f"{path.name}:{number}: expected question | JSON") from error
            yield {"trajectory_id": f"{family}/{number:02}", "family": family,
                   "question": question.strip(), "split": split, **case}


def fixture_tool(name, namespace="fixture"):
    path = REPAIRS / "tasks" / f"{name}.json"
    task = json.loads(path.read_text(encoding="utf-8"))
    tool = {key: value for key, value in task["target"].items() if key != "action"}
    digest = hashlib.sha256(f"{namespace}/{name}".encode()).hexdigest()
    version = 2 if digest[12] == "0" else 1
    return {**tool, "tool_id": f"t_{digest[:12]}", "version": version}


def resolve_plan(case, catalog):
    def references(value):
        if isinstance(value, list):
            return [references(item) for item in value]
        if isinstance(value, dict):
            return {key: references(item) for key, item in value.items()}
        if isinstance(value, str) and re.fullmatch(r"\$[1-9]\d*(?:\.[\w-]+)*", value):
            step, *path = value[1:].split(".")
            ref = {"$result": int(step)}
            if path:
                ref["path"] = [int(key) if key.isdecimal() else key for key in path]
            return ref
        return value

    def expand(step):
        if isinstance(step, dict):
            return {**step, "arguments": references(step["arguments"])}
        tool_name, arguments = step
        card = catalog.get(tool_name)
        return {"tool_id": card["tool_id"] if card else tool_name,
                "version": card["version"] if card else 1, "arguments": references(arguments)}

    plan = dict(case["plan"])
    for key in ("steps", "preview"):
        if key not in plan:
            continue
        plan[key] = expand(plan[key]) if key == "preview" else [expand(step) for step in plan[key]]
    return plan


def conversations(case, pool, library, operations, catalog):
    # Set the exact catalog visible to this request, including intentional distractors.
    for name, tool in catalog.items():
        library.save(name, tool)
    cards = list_saved_tools(library.path, with_schemas=True)
    web = FixtureWeb(case)
    desired_route = {"operation": case["route"]}
    if "arguments" in case:
        desired_route["arguments"] = case["arguments"]
    capture = CaptureRoute(desired_route)
    selected = route(case["question"], capture, operations, [], saved_tools=cards, can_create=True,
                     web=web, interactive=True, use_shortcuts=False)
    if selected != desired_route:
        raise ValueError(f"runtime selected {selected!r}; expected {desired_route!r}")
    if "plan" not in case:
        if capture.messages is None:
            raise ValueError("A deterministic router decision cannot be a model training example.")
        if selected["operation"] in operations:
            expected = case["expected"]
            actual = operations[selected["operation"]].oracle(selected["arguments"])
            if actual != expected:
                raise ValueError(f"route execution produced {actual!r}; expected {expected!r}")
        return "route", capture, None

    planner = CaptureRoute(resolve_plan(case, catalog))
    created = iter(case.get("create_fixtures", ()))

    def execute_created(step, arguments, **kwargs):
        # Verify the planned contract and execution. The fixture supplies only the new function's implementation.
        name = next(created)
        if name in catalog:
            raise ValueError(f"Creation duplicates the available tool {name}.")
        tool = fixture_tool(name)
        result = run_tool(pool, tool, arguments)
        Draft202012Validator(step["output_schema"]).validate(result)
        library.save(tool["tool_id"], tool)
        return {"name": tool["name"], "tool_id": tool["tool_id"], "version": tool["version"],
                "result": result, "created": True}

    def generate(messages, schema):
        if schema == CODE_SCHEMA:
            return compact(case["card"])
        if planner.messages is not None:
            failure = parse(messages[-1]["content"]).get("error", "unexpected additional call")
            raise ValueError(f"First plan rejected: {failure}")
        return planner(messages, schema)

    events = []
    with patch("evomind.tool_chain._supply_tool", side_effect=execute_created):
        result = run_chain(case["question"], cards, library, pool, generate, events,
                           verify=generate, web=web if case["route"] != "tool_chain" else None,
                           final_web_tool=CARD_ROUTES.get(case["route"]))
    if result["status"] != "passed":
        raise ValueError(result["answer"])
    if any(event.get("skipped_steps") for event in events):
        raise ValueError("The reference workflow contained redundant calls.")
    if planner.target["status"] == "save_workflow":
        saved = result["saved_workflow"]
        if library.find_version(saved["tool_id"], saved["version"]) is None:
            raise ValueError("Expected the web workflow to be saved.")
    if next(created, None) is not None:
        raise ValueError("Unused implementation fixture.")
    actual = result["result"]
    if "expected_fields" in case:
        actual = {key: actual[key] for key in case["expected_fields"]}
        expected = case["expected_fields"]
    else:
        expected = case["expected"]
    if actual != expected:
        raise ValueError(f"chain produced {actual!r}; expected {expected!r}")
    return "chain", planner, {"result": result["result"], "route": desired_route, "route_prompt": capture.messages,
                              "route_schema": capture.schema}


def build(splits, tokenizer=None, max_length=4096):
    outputs = {split: [] for split in splits}
    seen = set()
    families = {}
    operations = {**OPERATIONS, **{key: _reference_operation(label, contract)
                                  for key, (label, contract) in integer_references().items()}}
    with TemporaryDirectory(prefix="evomind-review-") as directory, Monty(max_processes=1, request_timeout=5) as pool:
        db = Path(directory) / "tools.sqlite"
        for split in outputs:
            for case in read_cases(split):
                name = case["trajectory_id"]
                question = question_key(case["question"])
                if not question or question in seen:
                    raise ValueError(f"Missing or duplicate question at {name}.")
                seen.add(question)
                family = case["family"]
                if families.setdefault(family, split) != split:
                    raise ValueError(f"Family {family} occurs in both splits.")
                db.unlink(missing_ok=True)
                try:
                    names = case.get("tools", ())
                    if len(set(names)) != len(names):
                        raise ValueError("Duplicate tool in the input catalog.")
                    catalog = {tool: fixture_tool(tool, name) for tool in names}
                    kind, decision, details = conversations(case, pool, Library(db), operations, catalog)
                except (ValueError, ValidationError, TypeError, StopIteration, KeyError) as error:
                    detail = error.message if isinstance(error, ValidationError) else str(error)
                    raise ValueError(f"{name}: {detail}") from None
                target = compact(decision.target)
                row = {**{key: case[key] for key in ("trajectory_id", "family", "split", "question")},
                       "kind": kind, "provenance": "individually_authored_dialogue",
                       "message_index": len(decision.messages),
                       "messages": [*decision.messages, {"role": "assistant", "content": target}]}
                if split == "evaluation":
                    expected = details or {"route": decision.target}
                    if kind == "route" and "expected" in case:
                        expected["result"] = case["expected"]
                    row["expected"] = expected
                    row["response_schema"] = decision.schema
                    row["fixture"] = {key: case[key] for key in (
                        "pages", "profiles", "search", "no_search", "card", "create_fixtures"
                    ) if key in case}
                    row["fixture"]["catalog"] = list(catalog.values())
                elif tokenizer is not None:
                    ids, labels = encode_decision(tokenizer, decision.messages, target)
                    if len(ids) > max_length:
                        raise ValueError(f"{name}: {len(ids)} tokens exceed max length {max_length}.")
                    row.update(input_ids=ids, labels=labels)
                outputs[split].append(row)
    return outputs


def question_key(text):
    return " ".join(text.casefold().split())


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--output-dir", type=Path, default=ROOT / "build" / "tool_decisions")
    parser.add_argument("--check", action="store_true", help="Validate authored dialogues without encoding tokens.")
    parser.add_argument("--max-length", type=int, default=4096)
    options = parser.parse_args()
    rows = build(("train", "evaluation"), None if options.check else load_tokenizer(), options.max_length)
    for split, values in rows.items():
        print(f"{split}: {len(values)} dialogues, {dict(Counter(row['kind'] for row in values))}")
    if options.check:
        return
    if (len(rows["train"]), len(rows["evaluation"])) != (300, 50):
        raise ValueError("The released dataset needs exactly 300 training and 50 evaluation decisions.")
    original_bytes = ORIGINAL_TRAIN.read_bytes()
    if hashlib.sha256(original_bytes).hexdigest() != ORIGINAL_SHA256:
        raise ValueError("Original repairs do not match the dataset from the training report.")
    original = [json.loads(line) for line in original_bytes.splitlines()]
    if len(original) != 288:
        raise ValueError("Expected 288 original repairs.")
    original_questions = {question_key(message["content"]) for row in original for message in row["messages"]
                          if message["role"] == "user"}
    if any(question_key(row["question"]) in original_questions for split in rows.values() for row in split):
        raise ValueError("A new dialogue duplicates a question from the original dataset.")
    write_rows(options.output_dir / "train_new.jsonl", rows["train"])
    write_rows(options.output_dir / "train.jsonl", [*original, *rows["train"]])
    write_rows(options.output_dir / "evaluation.jsonl", rows["evaluation"])
    print(f"longest train dialogue: {max(len(row['input_ids']) for row in rows['train'])} tokens")


if __name__ == "__main__":
    main()
