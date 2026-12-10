"""Build supervised CREATE_TOOL corrections with real JSON parser feedback."""

import argparse
import json
from pathlib import Path

from jsonschema import Draft202012Validator
from pydantic_monty import Monty

from ml.prepare_pilot import ACTION_FIELDS, DATA, compact, encode_decision, load_tokenizer, write_rows


ROOT = DATA.parent / "create_tool_repairs"
FEEDBACK = "Верни исправленный CREATE_TOOL целиком в виде одного JSON-объекта."
EDITS = {
    "unquoted_type": ('"type":', 'type:'),
    "unquoted_required": ('"required":', 'required:'),
    "unquoted_max_items": ('"maxItems":', 'maxItems:'),
    "single_quoted_name": ('"name":', "'name':"),
    "literal_newline": ("\\n", "\n"),
    "invalid_source_escape": ("\\n", "\\q"),
    "missing_schema_comma": (',"properties":', '"properties":'),
    "missing_comma": (',"output_schema":', '"output_schema":'),
    "missing_colon": ('"input_schema":', '"input_schema"'),
}


def read_json(path):
    return json.loads(path.read_text(encoding="utf-8"))


def read_splits():
    splits = read_json(ROOT / "splits.json")
    families = [family for group in splits.values() for family in group]
    if set(splits) != {"train", "validation", "test"} or len(families) != len(set(families)):
        raise ValueError("Each family must belong to exactly one of train, validation or test.")
    declared = set(splits["train"] + splits["validation"])
    if declared != {p.stem for p in (ROOT / "tasks").glob("*.json")}:
        raise ValueError("Source tasks must match the train and validation families.")
    return splits


def check_target(task, pool):
    action = task["target"]
    fields = ACTION_FIELDS["CREATE_TOOL"]
    if (action.get("action") != "CREATE_TOOL" or set(action) != {"action", *fields}
            or any(type(action[key]) is not kind for key, kind in fields.items())):
        raise ValueError("Invalid target CREATE_TOOL.")
    if action["input_schema"].get("type") != "object" or not task["probes"]:
        raise ValueError("Expected an arguments object and independent test cases.")
    for schema in (action["input_schema"], action["output_schema"]):
        Draft202012Validator.check_schema(schema)
    inputs = Draft202012Validator(action["input_schema"])
    outputs = Draft202012Validator(action["output_schema"])
    limits = {"max_feed_duration_secs": 0.5, "max_memory": 2_000_000,
              "max_recursion_depth": 64, "max_suspensions": 32, "max_total_sleep_secs": 0.0}
    for probe in task["probes"]:
        inputs.validate(probe["arguments"])
        outputs.validate(probe["expected"])
        with pool.checkout(limits=limits) as session:
            session.feed_run(action["source"])
            actual = session.feed_run("run(arguments)", inputs={"arguments": probe["arguments"]})
        outputs.validate(actual)
        if actual != probe["expected"]:
            raise ValueError(f"{task['family']}: {probe['arguments']!r} returned {actual!r}")


def damage(raw, kind):
    if kind == "truncated_object":
        return raw[:-1]
    if kind == "trailing_comma":
        return raw[:-1] + ",}"
    before, after = EDITS[kind]
    if before not in raw:
        raise ValueError(f"Cannot apply {kind} to this target.")
    return raw.replace(before, after, -1 if kind == "unquoted_max_items" else 1)


def parser_feedback(raw, with_pointer):
    try:
        json.loads(raw)
    except json.JSONDecodeError as error:
        feedback = {"status": "invalid_json", "error": str(error), "message": FEEDBACK}
        if with_pointer:
            pos = error.pos
            feedback["error_context"] = raw[max(0, pos - 24):pos] + "⟶" + raw[pos:pos + 24]
        return feedback
    raise ValueError("The assistant turn must genuinely fail JSON parsing.")


def examples(task, split, system, tokenizer, max_length):
    family = task["family"]
    correct = compact(task["target"])
    if len(task["errors"]) != 3 or len(set(task["errors"])) != 3:
        raise ValueError(f"{family}: expected three distinct JSON corruption types")
    drafts = dict.fromkeys(task["errors"], task["contract_draft"]) if "contract_draft" in task else {}
    drafts.update(task.get("contract_drafts", {}))
    if drafts.keys() - set(task["errors"]):
        raise ValueError(f"{family}: contract drafts must refer to a declared error")
    for index, kind in enumerate(task["errors"]):
        draft = task["target"]
        if kind in drafts:
            if set(drafts[kind]) != {"input_schema", "source"}:
                raise ValueError(f"{family}/{kind}: expected an input schema and source for the draft")
            draft = {**draft, **drafts[kind]}
        wrong = damage(compact(draft), kind)
        feedback = parser_feedback(wrong, with_pointer=(index == 1))
        history = [
            {"role": "system", "content": system},
            {"role": "user", "content": task["user"]},
            {"role": "assistant", "content": compact({"action": "SEARCH_TOOL", "query": task["query"]})},
            {"role": "tool", "content": compact({"action": "SEARCH_TOOL", "matches": []})},
            {"role": "assistant", "content": wrong},
            {"role": "tool", "content": compact(feedback)},
        ]
        ids, labels = encode_decision(tokenizer, history, correct)
        if len(ids) > max_length:
            raise ValueError(f"{family}/{kind} needs {len(ids)} tokens, limit is {max_length}.")
        row = {
            "trajectory_id": f"{family}/{kind}", "family": family, "split": split,
            "provenance": "hand_authored_target_synthetic_corruption", "error_kind": kind,
            "message_index": len(history), "messages": [*history, {"role": "assistant", "content": correct}],
            "input_ids": ids, "labels": labels,
        }
        if split == "validation" or kind in drafts:
            row["repair_scope"] = "syntax_and_arguments" if kind in drafts else "syntax"
        if split == "validation":
            row["probes"] = task["probes"]
        yield row


def build(max_length):
    splits = read_splits()
    tokenizer = load_tokenizer()
    system = (DATA / "system.txt").read_text(encoding="utf-8").strip()
    rows = {"train": [], "validation": []}
    with Monty(max_processes=1, request_timeout=5) as pool:
        for split, samples in rows.items():
            for family in splits[split]:
                task = read_json(ROOT / "tasks" / f"{family}.json")
                if task["family"] != family:
                    raise ValueError(f"Family mismatch in {family}.json")
                check_target(task, pool)
                samples.extend(examples(task, split, system, tokenizer, max_length))
    return rows


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--max-length", type=int, default=1024)
    parser.add_argument("--output-dir", type=Path, default=Path("build/create_tool_repairs"))
    args = parser.parse_args()
    for split, rows in build(args.max_length).items():
        path = args.output_dir / f"{split}.jsonl"
        write_rows(path, rows)
        print(f"{path}: {len(rows)} examples, longest {max(len(r['input_ids']) for r in rows)} tokens")


if __name__ == "__main__":
    main()
