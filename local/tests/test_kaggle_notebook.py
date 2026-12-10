import json
import os
import subprocess
import sys
import unittest
from tempfile import TemporaryDirectory
from types import ModuleType
from unittest.mock import MagicMock, Mock, call, patch

from ml.prepare_pilot import ACTION_FIELDS, DATA, MODEL, REVISION, load_tokenizer


NOTEBOOK = DATA.parents[1] / "notebooks" / "kaggle_qwen3_baseline.ipynb"


class KaggleNotebookTests(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.book = json.loads(NOTEBOOK.read_text(encoding="utf-8"))
        cls.code = {c["id"]: "".join(c["source"]) for c in cls.book["cells"] if c["cell_type"] == "code"}
        modules = {}
        for cell, name in (("cases", "cases"), ("tool-check", "tool_check"), ("scoring", "scoring")):
            module = ModuleType(name)
            with patch.dict(sys.modules, modules):
                exec(compile(cls.code[cell].split("\n", 1)[1], name, "exec"), module.__dict__)
            modules[name] = module
        cls.context = {**vars(modules["cases"]), **vars(modules["scoring"])}

    def test_code_compiles_and_notebook_starts_without_outputs(self):
        self.assertEqual(self.book["nbformat"], 4)
        for c in self.book["cells"]:
            if c["cell_type"] != "code":
                continue
            self.assertEqual(c["outputs"], [])
            self.assertIsNone(c["execution_count"])
            source = self.code[c["id"]]
            if source.startswith("%%writefile "):
                header, source = source.split("\n", 1)
                self.assertTrue(header.endswith(".py"))
            compile(source, c["id"], "exec")

    def test_install_and_launch_use_private_python_with_clean_package_path(self):
        with TemporaryDirectory() as tmp:
            install = self.code["install"].replace('"/kaggle/temp/evomind-baseline"', repr(tmp))
            context = {}
            with patch.dict(os.environ, {"PYTHONPATH": tmp}), patch("subprocess.run") as run:
                exec(compile(install, "install", "exec"), context)
                self.assertEqual(run.call_count, 2)
                python = str(context["env_python"])
                for call, operation in zip(run.call_args_list, ("install", "check")):
                    argv = call.args[0]
                    target = argv.index("--python") + 1
                    self.assertEqual(argv[target:target + 2], [python, operation])
                    self.assertNotIn("PYTHONPATH", call.kwargs["env"])
                    self.assertTrue(call.kwargs["check"])
                exec(compile(self.code["run"], "run", "exec"), context)
                self.assertEqual(run.call_args.args[0], [python, "-E", "-s", "-u", "report.py"])
            # The actual child has no access to the parent's transformers distribution.
            probe = "import importlib.util,sys; assert sys.prefix != sys.base_prefix; assert importlib.util.find_spec('transformers') is None"
            subprocess.run([python, "-I", "-c", probe], check=True, env=context["child_env"])
            subprocess.run([*context["pip"], "check"], check=True, capture_output=True, env=context["child_env"])

    def test_standalone_protocol_matches_the_pilot(self):
        self.assertEqual(self.context["SYSTEM"], (DATA / "system.txt").read_text(encoding="utf-8").strip())
        self.assertEqual(self.context["fields"], ACTION_FIELDS)
        for literal in (MODEL, REVISION):
            self.assertIn(f'"{literal}"', self.code["configuration"])

    def test_model_and_generation_metrics_use_the_gpu_with_most_free_memory(self):
        code = self.code["configuration"].split("\n", 1)[1]
        for free_gib, chosen in [([6, 14], 1), ([14, 6], 0), ([14], 0)]:
            with self.subTest(free_gib=free_gib):
                torch = MagicMock()
                transformers = MagicMock()
                cuda = torch.cuda
                cuda.device_count.return_value = len(free_gib)
                cuda.mem_get_info.side_effect = [(n * 2**30, 15 * 2**30) for n in free_gib]
                cuda.get_device_properties.return_value.total_memory = 15 * 2**30
                torch.inference_mode.return_value = lambda fn: fn
                load = transformers.AutoModelForCausalLM.from_pretrained
                model = load.return_value.eval.return_value
                model.device = f"cuda:{chosen}"
                tokenizer = transformers.AutoTokenizer.from_pretrained.return_value
                batch = tokenizer.apply_chat_template.return_value.to
                batch.return_value = {"input_ids": Mock(shape=(1, 10))}
                modules = {"torch": torch, "transformers": transformers}
                with patch.dict(sys.modules, modules), patch("importlib.metadata.version", return_value="test"), patch("builtins.print"):
                    context = {}
                    exec(compile(code, "runtime.py", "exec"), context)
                    context["generate"]([])
                cuda.mem_get_info.assert_has_calls([call(i) for i in range(len(free_gib))])
                cuda.set_device.assert_called_once_with(chosen)
                self.assertEqual(load.call_args.kwargs["device_map"], {"": chosen})
                batch.assert_called_once_with(model.device)
                self.assertEqual(cuda.synchronize.call_args_list, [call(chosen), call(chosen)])
                cuda.reset_peak_memory_stats.assert_called_once_with(chosen)
                cuda.max_memory_allocated.assert_called_once_with(chosen)

    def test_comparison_changes_only_observation_and_uses_native_template(self):
        initial, found, empty = self.context["cases"]
        self.assertEqual(found[1][:-1], empty[1][:-1])
        self.assertEqual(initial[1], found[1][:-2])
        tokenizer = load_tokenizer()
        for case, messages, expected in (initial, found, empty):
            with self.subTest(case=case):
                prompt = tokenizer.apply_chat_template(messages, tokenize=False, enable_thinking=False,
                                                       add_generation_prompt=True)
                self.assertTrue(prompt.endswith("<think>\n\n</think>\n\n"))
                if case != "first_turn":
                    self.assertIn("<tool_response>", prompt)
        self.assertEqual(json.loads(empty[1][-1]["content"])["matches"], [])
        self.assertEqual(json.loads(found[1][-1]["content"])["matches"], [self.context["catalog_entry"]])

    def test_scoring_separates_format_decision_and_arguments(self):
        score = self.context["score"]
        for raw in ('{"action": "A", "action": "B"}', '{"value": NaN}', "```json\n{}\n```"):
            self.assertFalse(score(raw, "SEARCH_TOOL")["json_valid"])
        wrong = score('{"action":"ANSWER","text":"Готово"}', "SEARCH_TOOL")
        self.assertTrue(wrong["fields_valid"])
        self.assertFalse(wrong["action_correct"])
        missing = score('{"action":"CREATE_TOOL"}', "CREATE_TOOL")
        self.assertTrue(missing["action_correct"])
        self.assertFalse(missing["fields_valid"])
        entry = self.context["catalog_entry"]
        action = {"action": "EXECUTE_TOOL", "tool_id": entry["tool_id"], "version": entry["version"],
                  "arguments": {"intervals": self.context["intervals"]}}
        self.assertTrue(score(json.dumps(action), "EXECUTE_TOOL")["reference_and_arguments_exact"])
        action["version"] -= 1
        self.assertFalse(score(json.dumps(action), "EXECUTE_TOOL")["reference_and_arguments_exact"])

    def test_retry_preserves_malformed_turn_and_only_sends_parser_feedback_once(self):
        name, messages, expected = self.context["cases"][-1]
        raw = '{"action":"CREATE_TOOL","input_schema":{maxItems:2}}'
        parent = {"case": name, "messages": messages, "expected": expected, "raw": raw,
                  **self.context["score"](raw, expected)}
        generate = Mock(return_value={"raw": "still invalid"})
        retry = self.context["retry_create"](parent, generate)
        generate.assert_called_once_with(retry["messages"])
        self.assertEqual(retry["messages"][:-2], messages)
        self.assertEqual(retry["messages"][-2], {"role": "assistant", "content": raw})
        self.assertEqual(retry["messages"][-1]["role"], "tool")
        feedback = json.loads(retry["messages"][-1]["content"])
        self.assertEqual(feedback["error"], parent["parse_error"])
        self.assertNotIn("arguments", feedback["message"])
        self.assertFalse(retry["json_valid"])
        self.assertIsNone(retry["function_check"])

    def test_retry_skips_valid_json_even_when_wrong_and_skips_other_actions(self):
        generate = Mock()
        for expected, raw in (("CREATE_TOOL", "{}"), ("CREATE_TOOL", "[]"), ("SEARCH_TOOL", "{")):
            parent = {"expected": expected, **self.context["score"](raw, expected)}
            self.assertEqual(self.context["retry_create"](parent, generate)["status"], "skipped")
        generate.assert_not_called()

    def test_corrected_function_actually_receives_objects_and_returns_merged_intervals(self):
        source = """def run(payload):
    merged = []
    for a, b in sorted(payload['intervals']):
        if merged and a <= merged[-1][1]:
            merged[-1][1] = max(merged[-1][1], b)
        else:
            merged.append([a, b])
    return merged"""
        action = {"action": "CREATE_TOOL", "name": "merge", "description": "Merge closed intervals",
                  "input_schema": {"type": "object"}, "output_schema": {"type": "array"}, "source": source}
        reply = self.context["score"](json.dumps(action), "CREATE_TOOL")
        self.assertTrue(reply["json_valid"] and reply["fields_valid"] and reply["input_schema_declares_object"])
        checks = reply["function_check"]
        self.assertTrue(checks["object_tests_passed"])
        self.assertEqual(len(checks["tests"]), 4)
        self.assertTrue(all(t["actual"] == t["expected"] for t in checks["tests"]))

    def test_valid_json_can_still_have_a_broken_function_or_schema(self):
        action = {"action": "CREATE_TOOL", "name": "bad", "description": "test",
                  "input_schema": {"type": "array"}, "output_schema": {"type": "array"},
                  "source": "def run(arguments):\n    return sorted(arguments)"}
        score = self.context["score"](json.dumps(action), "CREATE_TOOL")
        self.assertTrue(score["json_valid"])
        self.assertFalse(score["input_schema_declares_object"])
        self.assertTrue(score["function_check"]["object_calls_completed"])
        self.assertFalse(score["function_check"]["object_tests_passed"])
        action["source"] = "def run(arguments):\n    return arguments[0]"
        check = self.context["score"](json.dumps(action), "CREATE_TOOL")["function_check"]
        self.assertFalse(check["object_calls_completed"])
        self.assertIn("KeyError", check["tests"][0]["error"])
