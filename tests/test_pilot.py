import json
import unittest
from pathlib import Path
from tempfile import TemporaryDirectory

from ml.prepare_pilot import DATA, IGNORE, compact, load_tokenizer, prepare_case, validate, write_rows


def read_case(name):
    return json.loads((DATA / f"{name}.json").read_text(encoding="utf-8"))


class PilotTests(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.tokenizer = load_tokenizer()
        cls.system = (DATA / "system.txt").read_text(encoding="utf-8").strip()

    def samples(self, case, limit=1024):
        return list(prepare_case(case, self.system, self.tokenizer, limit))

    def test_supervision_matches_native_inference_prefix_and_only_the_selected_json(self):
        for path in sorted(DATA.glob("*.json")):
            case = read_case(path.stem)
            samples = self.samples(case)
            expected = [i for i, m in enumerate(case["messages"]) if m.get("train_target")]
            self.assertEqual([s["message_index"] for s in samples], expected)
            for s in samples:
                index = s["message_index"]
                with self.subTest(case=case["id"], index=index):
                    decisions = case["messages"]
                    history = [{"role": "system", "content": self.system}]
                    for m in decisions[:index]:
                        content = m["content"] if m["role"] == "user" else compact(m["content"])
                        history.append({"role": m["role"], "content": content})
                    prefix_ids = self.tokenizer.apply_chat_template(
                        history, tokenize=True, add_generation_prompt=True, enable_thinking=False)
                    boundary = len(prefix_ids)
                    self.assertEqual(s["input_ids"][:boundary], prefix_ids)
                    self.assertEqual(s["labels"][:boundary], [IGNORE] * boundary)
                    self.assertEqual(s["labels"][boundary:], s["input_ids"][boundary:])
                    self.assertEqual(s["labels"][-1], self.tokenizer.eos_token_id)
                    self.assertEqual(self.tokenizer.decode(s["labels"][boundary:-1]),
                                     compact(decisions[index]["content"]))

    def test_failed_version_is_context_for_repair_and_has_no_target(self):
        case = read_case("repair")
        rows = self.samples(case)
        messages = case["messages"]
        first = next(i for i, m in enumerate(messages) if m["role"] == "assistant"
                     and m["content"]["action"] == "CREATE_TOOL")
        repair = next(s for s in rows if messages[s["message_index"]]["content"]["action"] == "REPAIR_TOOL")
        self.assertNotIn(first, [s["message_index"] for s in rows])
        context = self.tokenizer.decode([t for t, label in zip(repair["input_ids"], repair["labels"])
                                         if label == IGNORE])
        self.assertIn(compact(messages[first]["content"]), context)
        self.assertIn(compact(messages[first + 1]["content"]), context)
        self.assertNotIn("train_target", context)
        self.assertNotIn(compact(messages[repair["message_index"] + 1]["content"]), context)

    def test_rejects_training_on_the_failed_implementation(self):
        case = read_case("repair")
        failed = next(m for m in case["messages"] if m.get("train_target") is False)
        failed["train_target"] = True
        with self.assertRaisesRegex(ValueError, "rejected implementation"):
            validate(case["messages"])

    def test_rejects_misaligned_observation(self):
        case = read_case("reuse")
        case["messages"][2]["content"]["action"] = "SAVE_TOOL"
        with self.assertRaisesRegex(ValueError, "does not match"):
            validate(case["messages"])

    def test_never_truncates_a_target_to_fit(self):
        with self.assertRaisesRegex(ValueError, "tokens, limit"):
            self.samples(read_case("direct"), limit=32)

    def test_jsonl_round_trip(self):
        rows = self.samples(read_case("direct"))
        with TemporaryDirectory() as directory:
            output = Path(directory) / "pilot.jsonl"
            write_rows(output, rows)
            self.assertEqual([json.loads(line) for line in output.read_text().splitlines()], rows)


if __name__ == "__main__":
    unittest.main()
