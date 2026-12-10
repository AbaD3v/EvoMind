import json
import unittest
from collections import defaultdict

from jsonschema import Draft202012Validator
from pydantic_monty import Monty, MontyRuntimeError

from ml import prepare_json_repairs as repairs
from ml.prepare_pilot import IGNORE, load_tokenizer


class JsonRepairTests(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.rows = repairs.build(1024)
        cls.tokenizer = load_tokenizer()

    def test_families_and_evaluation_prompts_stay_out_of_training(self):
        splits = repairs.read_splits()
        self.assertEqual(splits["test"], ["merge_intervals"])
        for split, rows in self.rows.items():
            self.assertEqual({r["family"] for r in rows}, set(splits[split]))
            self.assertTrue(all(r["split"] == split for r in rows))
            self.assertEqual(len({r["trajectory_id"] for r in rows}), len(rows))
            messages = "\n".join(m["content"] for row in rows for m in row["messages"]).lower()
            for marker in ("интервал", "interval", "intervals_017"):
                self.assertNotIn(marker, messages)

    def test_training_release_has_96_distinct_tools_and_three_repairs_per_tool(self):
        by_name = defaultdict(list)
        sources = set()
        for row in self.rows["train"]:
            action = json.loads(row["messages"][-1]["content"])
            by_name[action["name"]].append(row)
            sources.add(action["source"])
        self.assertEqual(len(by_name), 96)
        self.assertEqual(len(sources), 96)
        self.assertEqual(len(self.rows["train"]), 288)
        for name, rows in by_name.items():
            with self.subTest(tool=name):
                self.assertEqual(len(rows), 3)
                self.assertEqual(len({r["error_kind"] for r in rows}), 3)
                self.assertEqual(len({r["messages"][-3]["content"] for r in rows}), 3)
                self.assertEqual(len({r["messages"][-1]["content"] for r in rows}), 1)

    def test_train_compound_drafts_need_arguments_as_an_object(self):
        compound = [r for r in self.rows["train"] if r.get("repair_scope") == "syntax_and_arguments"]
        self.assertEqual(len(compound), 48)
        families = {r["family"] for r in compound}
        self.assertEqual(len(families), 16)
        with Monty(max_processes=1, request_timeout=5) as pool:
            for family in sorted(families):
                with self.subTest(family=family):
                    task = repairs.read_json(repairs.ROOT / "tasks" / f"{family}.json")
                    draft = task["contract_draft"]
                    input_schema = Draft202012Validator(draft["input_schema"])
                    input_schema.check_schema(draft["input_schema"])
                    self.assertEqual(len(task["probes"]), 4)
                    self.assertNotEqual(draft["source"], task["target"]["source"])
                    # The draft implements the operation on a bare value. The object calls
                    # in EvoMind require wrapping the schema and extracting the field.
                    for probe in task["probes"]:
                        args = probe["arguments"]
                        (bare,) = args.values()
                        self.assertTrue(input_schema.is_valid(bare))
                        self.assertFalse(input_schema.is_valid(args))
                        for payload in (bare, args):
                            with pool.checkout(limits={"max_feed_duration_secs": 0.5, "max_memory": 2_000_000}) as session:
                                session.feed_run(draft["source"])
                                try:
                                    actual = session.feed_run("run(arguments)", inputs={"arguments": payload})
                                except MontyRuntimeError:
                                    if payload is bare:
                                        raise
                                else:
                                    if payload is bare:
                                        self.assertEqual(actual, probe["expected"])
                                    else:
                                        self.assertNotEqual(actual, probe["expected"])
                    repairs.check_target(task, pool)

    def test_compound_train_examples_with_max_items_damage_both_keys(self):
        rows = [row for row in self.rows["train"] if row["error_kind"] == "unquoted_max_items"
                and row.get("repair_scope") == "syntax_and_arguments"]
        self.assertEqual(len(rows), 8)
        self.assertEqual(sum("error_context" in json.loads(r["messages"][-2]["content"]) for r in rows), 4)
        for row in rows:
            with self.subTest(task=row["trajectory_id"]):
                malformed = row["messages"][-3]["content"]
                self.assertEqual(malformed.count("maxItems:"), 2)
                first_fix = malformed.replace("maxItems:", '"maxItems":', 1)
                with self.assertRaises(json.JSONDecodeError) as caught:
                    json.loads(first_fix)
                self.assertEqual(caught.exception.pos, first_fix.index("maxItems:"))
                partial = json.loads(first_fix.replace("maxItems:", '"maxItems":', 1))
                gold = json.loads(row["messages"][-1]["content"])
                self.assertEqual(partial["input_schema"]["type"], "array")
                self.assertEqual(gold["input_schema"]["type"], "object")
                self.assertNotEqual(partial["source"], gold["source"])

    def test_feedback_is_the_real_error_for_the_exact_visible_bytes(self):
        for split, rows in self.rows.items():
            modes = set()
            for row in rows:
                with self.subTest(split=split, task=row["trajectory_id"]):
                    failed, observation, target = row["messages"][-3:]
                    self.assertEqual([failed["role"], observation["role"], target["role"]],
                                     ["assistant", "tool", "assistant"])
                    feedback = json.loads(observation["content"])
                    self.assertEqual(feedback["status"], "invalid_json")
                    with self.assertRaises(json.JSONDecodeError) as caught:
                        json.loads(failed["content"])
                    self.assertEqual(feedback["error"], str(caught.exception))
                    pointer = feedback.get("error_context")
                    modes.add(pointer is not None)
                    if pointer is not None:
                        pos = caught.exception.pos
                        raw = failed["content"]
                        self.assertEqual(pointer, raw[max(0, pos - 24):pos] + "⟶" + raw[pos:pos + 24])
                    task = repairs.read_json(repairs.ROOT / "tasks" / f"{row['family']}.json")
                    self.assertEqual(json.loads(target["content"]), task["target"])
            self.assertEqual(modes, {False, True})

    def test_only_the_final_complete_create_action_and_eos_are_supervised(self):
        for rows in self.rows.values():
            for row in rows:
                with self.subTest(task=row["trajectory_id"]):
                    messages = row["messages"]
                    self.assertEqual(row["message_index"], len(messages) - 1)
                    prefix = self.tokenizer.apply_chat_template(messages[:-1], tokenize=True,
                                                               add_generation_prompt=True, enable_thinking=False)
                    ids, labels = row["input_ids"], row["labels"]
                    self.assertEqual(ids[:len(prefix)], prefix)
                    self.assertEqual(labels[:len(prefix)], [IGNORE] * len(prefix))
                    self.assertEqual(labels[len(prefix):], ids[len(prefix):])
                    self.assertEqual(labels[-1], self.tokenizer.eos_token_id)
                    self.assertEqual(self.tokenizer.decode(labels[len(prefix):-1]), messages[-1]["content"])

    def test_sandbox_rejects_incorrect_target_despite_valid_json(self):
        task = repairs.read_json(repairs.ROOT / "tasks" / "digit_checksum.json")
        task["target"]["source"] = "def run(arguments):\n    return 0"
        with Monty(max_processes=1, request_timeout=5) as pool:
            with self.assertRaisesRegex(ValueError, "digit_checksum"):
                repairs.check_target(task, pool)

    def test_validation_covers_training_errors_and_exports_four_hidden_checks(self):
        validation = self.rows["validation"]
        self.assertEqual(len(validation), 24)
        self.assertEqual(len({r["family"] for r in validation}), 8)
        self.assertEqual({r["error_kind"] for r in validation}, {r["error_kind"] for r in self.rows["train"]})
        for row in validation:
            task = repairs.read_json(repairs.ROOT / "tasks" / f"{row['family']}.json")
            self.assertEqual(row["probes"], task["probes"])
            self.assertEqual(len({json.dumps(p["arguments"], sort_keys=True) for p in row["probes"]}), 4)
            self.assertNotIn('"probes":', "".join(m["content"] for m in row["messages"]))

    def test_stereo_repair_requires_both_max_items_keys(self):
        row = next(r for r in self.rows["validation"]
                   if r["trajectory_id"] == "stereo_sum_difference/unquoted_max_items")
        raw, observation, target = (m["content"] for m in row["messages"][-3:])
        self.assertIn("⟶maxItems:", json.loads(observation)["error_context"])
        self.assertEqual(raw.count("maxItems:"), 2)
        first_fix = raw.replace("maxItems:", '"maxItems":', 1)
        with self.assertRaises(json.JSONDecodeError) as caught:
            json.loads(first_fix)
        self.assertEqual(caught.exception.pos, first_fix.index("maxItems:"))
        self.assertEqual(first_fix.replace("maxItems:", '"maxItems":', 1), target)
        self.assertEqual(row["repair_scope"], "syntax")

    def test_menu_repair_requires_the_object_contract_after_json_parses(self):
        (row,) = (r for r in self.rows["validation"] if r["repair_scope"] == "syntax_and_arguments")
        self.assertEqual(row["trajectory_id"], "menu_breadcrumb/unquoted_type")
        draft = json.loads(row["messages"][-3]["content"].replace("type:", '"type":', 1))
        gold = json.loads(row["messages"][-1]["content"])
        self.assertEqual(draft["input_schema"]["type"], "array")
        self.assertEqual(gold["input_schema"]["type"], "object")
        with Monty(max_processes=1, request_timeout=5) as pool:
            for probe in row["probes"]:
                args = probe["arguments"]
                self.assertFalse(Draft202012Validator(draft["input_schema"]).is_valid(args))
                self.assertTrue(Draft202012Validator(gold["input_schema"]).is_valid(args))
                for action, expected in ((draft, "parts"), (gold, probe["expected"])):
                    with pool.checkout(limits={"max_feed_duration_secs": 0.5, "max_memory": 2_000_000}) as session:
                        session.feed_run(action["source"])
                        actual = session.feed_run("run(arguments)", inputs={"arguments": args})
                    self.assertEqual(actual, expected)
                self.assertNotEqual(probe["expected"], "parts")

    def test_integral_decimals_work_with_the_exported_functions(self):
        with Monty(max_processes=1, request_timeout=5) as pool:
            for path in (repairs.ROOT / "tasks").glob("*.json"):
                task = repairs.read_json(path)
                decimal_probes = []
                for probe in task["probes"]:
                    raw = json.dumps(probe["arguments"])
                    args = json.loads(raw, parse_int=float)
                    if json.dumps(args) != raw:
                        decimal_probes.append({"arguments": args, "expected": probe["expected"]})
                if decimal_probes:
                    with self.subTest(family=task["family"]):
                        repairs.check_target({**task, "probes": decimal_probes}, pool)

    def test_integer_arithmetic_stays_exact_on_mixed_representations(self):
        n = 2**53
        cases = [
            ("box_count", {"items": float(n), "capacity": 1}, n),
            ("receipt_with_tax", {"prices": [float(n), 1], "tax_bp": 0}, n + 1),
            ("modular_power", {"base": n - 1, "exponent": 2.0, "modulus": n + 1}, 4),
            ("first_overdraft", {"opening": float(n), "changes": [1, -n, -1]}, None),
            ("nearest_point", {"points": [[n, 1], [n, 0]], "target": [0.0, 0]}, 1),
        ]
        with Monty(max_processes=1, request_timeout=5) as pool:
            for family, args, expected in cases:
                with self.subTest(family=family):
                    task = repairs.read_json(repairs.ROOT / "tasks" / f"{family}.json")
                    repairs.check_target({**task, "probes": [{"arguments": args, "expected": expected}]}, pool)

    def test_token_schemas_reject_a_trailing_line_break(self):
        cases = [
            ("digit_checksum", {"digits": "123\n"}),
            ("bitmap_row_numbers", {"rows": ["1\n"]}),
            ("board_winners", {"rows": ["XXX\n", "...", "..."]}),
            ("walk_endpoint", {"moves": "NE\n"}),
            ("compare_versions", {"left": "1\n", "right": "1.0"}),
            ("compare_versions", {"left": "1", "right": "1.0\n"}),
        ]
        for family, args in cases:
            with self.subTest(family=family, args=args):
                task = repairs.read_json(repairs.ROOT / "tasks" / f"{family}.json")
                self.assertFalse(Draft202012Validator(task["target"]["input_schema"]).is_valid(args))
        task = repairs.read_json(repairs.ROOT / "tasks" / "hex_color.json")
        self.assertFalse(Draft202012Validator(task["target"]["output_schema"]).is_valid("#FFFFFF\n"))

    def test_frozen_evaluation_keeps_the_two_original_retry_conditions(self):
        directory = repairs.DATA.parent / "evaluation" / "merge_intervals"
        baseline, plain, marked = [
            repairs.read_json(directory / f"evomind-baseline-20261118T{stamp}Z.json")
            for stamp in ("161516928194", "163639249720", "164205305490")
        ]
        original = next(r for r in baseline["results"] if r["case"] == "empty")
        for report, pointer in ((plain, False), (marked, True)):
            retry = report["create_retry"]
            self.assertEqual(retry["messages"][:-2], original["messages"])
            self.assertEqual(retry["messages"][-2]["content"], original["raw"])
            self.assertEqual(json.loads(retry["messages"][-1]["content"]),
                             repairs.parser_feedback(original["raw"], pointer))
