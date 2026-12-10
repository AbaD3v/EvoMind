import io
import json
import subprocess
import sys
import tempfile
import unittest
from contextlib import redirect_stdout
from pathlib import Path
from types import ModuleType
from unittest.mock import MagicMock, Mock, patch

from pydantic_monty import Monty


BOOK = Path(__file__).resolve().parents[1] / "notebooks" / "kaggle_qwen3_qlora_repairs.ipynb"


class QloraNotebookTests(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        book = json.loads(BOOK.read_text(encoding="utf-8"))
        cells = [c for c in book["cells"] if c["cell_type"] == "code"]
        cls.code = {c["id"]: "".join(c["source"]) for c in cells}
        for key, source in cls.code.items():
            compile(source.partition("\n")[2] if source.startswith("%%") else source, key, "exec")
        cls.directory = tempfile.TemporaryDirectory()
        cls.addClassCleanup(cls.directory.cleanup)
        cls.work = Path(cls.directory.name)
        with redirect_stdout(io.StringIO()):
            exec(cls.code["dataset"], {"WORK": cls.work})
        scoring = ModuleType("scoring")
        exec(cls.code["scoring"].partition("\n")[2], vars(scoring))
        cls.experiment = ModuleType("experiment")
        cls.experiment.__file__ = str(cls.work / "experiment.py")
        torch = MagicMock()
        torch.inference_mode.return_value = lambda fn: fn
        stubs = {"scoring": scoring, "training": MagicMock(), "peft": MagicMock(),
                 "torch": torch, "transformers": MagicMock()}
        with patch.dict(sys.modules, stubs):
            exec(cls.code["experiment"].partition("\n")[2], vars(cls.experiment))
        cls.rows = cls.experiment.data()["validation"]

    def test_embedded_data_and_stage_order(self):
        rows = self.experiment.data()
        self.assertEqual([len(rows[s]) for s in ("train", "validation")], [288, 24])
        self.assertEqual(sum(row.get("repair_scope") == "syntax_and_arguments" for row in rows["train"]), 48)
        self.assertTrue(all(len(row["probes"]) == 4 for row in self.rows))
        self.assertEqual([k for k in self.code if f'stage("{k}"' in self.code[k]],
                         ["baseline", "train", "qlora", "compare"])

    def test_setup_opens_new_results_directory_in_an_existing_kernel(self):
        with tempfile.TemporaryDirectory() as tmp:
            working = Path(tmp)
            old = working / "old-run"
            old.mkdir()
            manifest = old / "run.json"
            manifest.write_text('{"dataset_sha256": {"train": "old"}}', encoding="utf-8")
            source = self.code["setup"].replace('"/kaggle/working"', repr(str(working)))
            source = source.replace('"/kaggle/temp/evomind-qlora"', repr(str(working / "work")))
            kernel = {"RESULTS": old}
            with patch("venv.EnvBuilder"), patch("subprocess.run") as launch, redirect_stdout(io.StringIO()):
                exec(source, kernel)
                fresh = kernel["RESULTS"]
                self.assertNotEqual(fresh, old)
                self.assertEqual(fresh.parent, working)
                self.assertTrue(fresh.is_dir())
                kernel["stage"]("baseline")
                self.assertEqual(launch.call_args.args[0][-1], str(fresh))
            self.assertEqual(json.loads(manifest.read_text(encoding="utf-8"))["dataset_sha256"]["train"], "old")

    def test_auto_chooses_fastest_available_layout_and_retries_only_cuda_oom(self):
        exp = self.experiment
        gib = 2**30
        self.assertEqual(exp.training_devices([6 * gib, 14 * gib], "auto"), [1])
        self.assertEqual(exp.training_devices([13 * gib, 14 * gib], "auto"), [1, 0])
        attempts = []

        def fake_run(argv, check):
            worker = argv.index("train-worker")
            oom = Path(argv[worker + 2])
            attempts.append((argv[worker + 3], argv[worker + 4:]))
            if len(attempts) < 3:
                oom.touch()
                return subprocess.CompletedProcess(argv, 1)
            return subprocess.CompletedProcess(argv, 0)

        with patch.object(exp.torch.cuda, "device_count", return_value=2), \
                patch.object(exp.torch.cuda, "mem_get_info", side_effect=[(13 * gib, 14 * gib), (14 * gib, 14 * gib)]), \
                patch.object(exp.subprocess, "run", side_effect=fake_run) as launch, redirect_stdout(io.StringIO()):
            exp.launch_training(self.work, "auto", 2)
        self.assertEqual(attempts, [("2", ["1", "0"]), ("1", ["1", "0"]), ("2", ["1"])])
        self.assertIn("--nproc-per-node=2", launch.call_args_list[0].args[0])
        self.assertNotIn("--nproc-per-node=2", launch.call_args_list[-1].args[0])

        failed = subprocess.CompletedProcess(["worker"], 1)
        with patch.object(exp.torch.cuda, "device_count", return_value=1), \
                patch.object(exp.torch.cuda, "mem_get_info", return_value=(14 * gib, 14 * gib)), \
                patch.object(exp.subprocess, "run", return_value=failed) as launch, redirect_stdout(io.StringIO()):
            with self.assertRaises(subprocess.CalledProcessError):
                exp.launch_training(self.work, "auto", 2)
        launch.assert_called_once()

    def test_generator_receives_only_history_and_requests_one_greedy_completion(self):
        exp = self.experiment
        row = self.rows[0]
        prompt = MagicMock()
        n = next(i for i, label in enumerate(row["labels"]) if label != -100)
        prompt.__getitem__.return_value.__getitem__.return_value.tolist.return_value = row["input_ids"][:n]
        prompt.to.return_value = {"input_ids": "prompt_only"}
        tokenizer = Mock(eos_token_id=99, pad_token_id=0)
        tokenizer.apply_chat_template.return_value = prompt
        model = MagicMock()
        model.generate.return_value.__getitem__.return_value.tolist.return_value = [7, 99]
        with patch.object(exp, "GenerationConfig") as config:
            answer = exp.generate(model, tokenizer, row)
        args, kwargs = tokenizer.apply_chat_template.call_args
        self.assertEqual(args, (row["messages"][:-1],))
        self.assertEqual((kwargs["enable_thinking"], kwargs["add_generation_prompt"]), (False, True))
        self.assertEqual(config.call_args.kwargs["num_return_sequences"], 1)
        self.assertEqual(config.call_args.kwargs["max_new_tokens"], 768)
        self.assertFalse(config.call_args.kwargs["do_sample"])
        model.generate.assert_called_once()
        self.assertIs(model.generate.call_args.kwargs["use_model_defaults"], False)
        self.assertEqual(answer["stop"], "eos")
        self.assertEqual(tokenizer.decode.call_args.args, ([7],))

    def test_scores_all_gold_actions_and_distinguishes_syntax_only_menu_fix(self):
        with Monty(max_processes=1, request_timeout=5) as pool:
            for row in self.rows:
                probes = row["probes"]
                raw = row["messages"][-3]["content"]
                self.assertFalse(self.experiment.score(raw, probes, pool)["json_valid"])
                gold = self.experiment.score(row["messages"][-1]["content"], probes, pool)
                self.assertEqual(gold["passed_tests"], 4)
                self.assertTrue(gold["object_create_all_four"])
                if row["repair_scope"] == "syntax_and_arguments":
                    partial = self.experiment.score(raw.replace("type:", '"type":', 1), probes, pool)
                    self.assertTrue(partial["json_valid"])
                    self.assertEqual(partial["passed_tests"], 0)

    def test_strict_json_and_typed_comparison(self):
        exp = self.experiment
        probes = [{"arguments": {}, "expected": [1]}] * 4
        with Monty(max_processes=1, request_timeout=5) as pool:
            for raw in ('{"name":"x","name":"y"}', "NaN", "{} extra"):
                self.assertFalse(exp.score(raw, probes, pool)["json_valid"])
            wrong = json.dumps({"action": "CREATE_TOOL", "source": "def run(arguments):\n    return [True]"})
            result = exp.score(wrong, probes, pool)
            self.assertTrue(result["json_valid"])
            self.assertFalse(result["all_four"])
            self.assertEqual(result["passed_tests"], 0)

    def test_resume_reuses_answer_and_summary_pairs_by_id(self):
        exp, rows = self.experiment, self.rows[:2]
        with tempfile.TemporaryDirectory() as tmp, redirect_stdout(io.StringIO()):
            out = Path(tmp)
            exp.save_json(out / "run.json", {})
            (out / "adapter").mkdir()
            exp.save_json(out / "adapter" / "training.json", {})
            def fake_generate(model, tokenizer, row):
                return {"raw": row["messages"][-1]["content"]}
            with patch.object(exp, "load", return_value=(MagicMock(), Mock())), \
                    patch.object(exp, "generate", side_effect=fake_generate) as gen:
                with patch.object(exp, "score", side_effect=RuntimeError("worker offline")), \
                        self.assertRaisesRegex(RuntimeError, "worker offline"):
                    exp.evaluate("baseline", out, rows, 0)
                self.assertEqual(gen.call_count, 1)
                exp.evaluate("baseline", out, rows, 0)
                exp.evaluate("baseline", out, rows, 0)
                self.assertEqual(gen.call_count, 2)
            saved = exp.read_json(out / "baseline.json")
            first = rows[0]["trajectory_id"]
            with Monty(max_processes=1, request_timeout=5) as pool:
                saved[first] = {"raw": "{}", "score": exp.score("{}", rows[0]["probes"], pool)}
            exp.save_json(out / "qlora.json", dict(reversed(saved.items())))
            exp.compare(out, rows)
            totals = exp.read_json(out / "comparison.json")["metrics"]
            self.assertEqual(totals["all_four"]["regressed"], [first])
            self.assertEqual(totals["all_four"]["delta"], -1)
            self.assertEqual(totals["json_valid"]["delta"], 0)
