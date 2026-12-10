"""Driver embedded in the Kaggle notebook for EvoMind adapter comparison."""

import hashlib
import json
import os
import subprocess
import sys
import tempfile
from collections import Counter
from importlib.metadata import version
from pathlib import Path

import torch
from huggingface_hub import snapshot_download
from peft import PeftModel
from pydantic_monty import Monty
from transformers import AutoModelForCausalLM, AutoTokenizer, BitsAndBytesConfig, GenerationConfig

from evomind.generation import StructuredQwen
from ml.kaggle_tool_adapter_scoring import pair_metrics, score_chain, score_route
from scoring import score
from training import TRAIN, answer_length, train


MODEL = "Qwen/Qwen3-8B"
REVISION = "b968826d9c46dd6066d109eabc6255188de91218"
OLD_REPO = "AbaD3v/MoonAI8b-qwen3"
OLD_REVISION = "f865d9af79d00ee79d2c4e3ccdc0ebb130711c79"
CACHE = "/kaggle/temp/evomind-hf"
MAX_NEW_TOKENS = 768
THINKING_TOKENS = 1024
HERE = Path(__file__).resolve().parent
REPAIR_NAMES = {
    "json_valid": "Ремонт · валидный JSON",
    "all_four": "Ремонт · все 4 теста",
    "object_create_all_four": "Ремонт · все 4 теста, поля и объект arguments",
}
AGENT_NAMES = {
    "route_schema": "Маршрутизация · JSON по схеме",
    "route_correct": "Маршрутизация · правильная цель и аргументы",
    "plan_schema": "Планы · JSON по схеме",
    "plan_correct_given_route": "Планы · правильный итог при известной цели",
    "chain_end_to_end": "Цепочки · правильная цель и выполненный план",
    "task_success": "Все задачи · правильное решение",
}


class AdaptedQwen(StructuredQwen):
    def route(self, messages, schema):
        # The deployed router disables LoRA. This experiment measures the adapter's own decisions.
        return self(messages, schema)


def data():
    manifest = read_json(HERE / "data-manifest.json")
    rows = {}
    for split in ("train", "evaluation", "repair_validation"):
        path = HERE / f"{split}.jsonl"
        if sha(path) != manifest[split]:
            raise ValueError(f"Изменился датасет {split}.")
        rows[split] = [json.loads(line) for line in path.read_text(encoding="utf-8").splitlines()]
    if tuple(map(len, rows.values())) != (588, 50, 24):
        raise ValueError("Ожидаются 588 train, 50 новых и 24 прежних контрольных диалога.")
    for split, examples in rows.items():
        ids = {row["trajectory_id"] for row in examples}
        if len(ids) != len(examples):
            raise ValueError(f"Повторяющиеся идентификаторы в {split}.")
    if Counter(row.get("kind", "repair") for row in rows["train"]) != {"route": 120, "chain": 180, "repair": 288}:
        raise ValueError("Неверный состав объединённого train.")
    if Counter(row["kind"] for row in rows["evaluation"]) != {"route": 20, "chain": 30}:
        raise ValueError("Неверный состав отложенной выборки.")
    if any(len(row["probes"]) != 4 for row in rows["repair_validation"]):
        raise ValueError("В прежней проверке нужны четыре теста на диалог.")
    training = rows["train"]
    for name in ("evaluation", "repair_validation"):
        if {row["family"] for row in training} & {row["family"] for row in rows[name]}:
            raise ValueError(f"Семейства train и {name} пересекаются.")
    return rows


def config(output, gpu_mode, micro_batch, use_thinking):
    source = [HERE / name for name in ("experiment.py", "training.py", "scoring.py")]
    source += sorted((HERE / "evomind").glob("*.py"))
    source += sorted((HERE / "ml").glob("*.py"))
    settings = {
        "base_model": MODEL, "base_revision": REVISION, "old_adapter": OLD_REPO, "old_revision": OLD_REVISION,
        "new_adapter_init": "fresh_lora", "routing_uses_adapter": True, "planning_uses_adapter": True,
        "planning_thinking": use_thinking, "max_thinking_tokens": THINKING_TOKENS,
        "planner_seed": 42, "repair_max_new_tokens": MAX_NEW_TOKENS, "attempts_per_decision": 1,
        "training": TRAIN, "gpu_mode": gpu_mode, "micro_batch_start": micro_batch,
        "dataset_sha256": read_json(HERE / "data-manifest.json"),
        "implementation_sha256": {str(file.relative_to(HERE)): sha(file) for file in source},
        "packages": {name: version(name) for name in ("torch", "transformers", "peft", "bitsandbytes",
                                                      "xgrammar", "sympy", "pydantic-monty", "jsonschema")},
    }
    path = output / "run.json"
    if path.exists() and read_json(path) != settings:
        raise ValueError("Настройки изменились. Укажи новый каталог RESULTS в первой ячейке.")
    save_json(path, settings)
    return settings


def old_adapter():
    return Path(snapshot_download(
        OLD_REPO, revision=OLD_REVISION, cache_dir=CACHE, token=False,
        allow_patterns=["adapter_config.json", "adapter_model.safetensors"],
    ))


def select_gpu():
    if not torch.cuda.is_available():
        raise RuntimeError("Включи GPU в настройках Kaggle.")
    free = [torch.cuda.mem_get_info(i)[0] for i in range(torch.cuda.device_count())]
    for index, memory in enumerate(free):
        print(f"cuda:{index} {torch.cuda.get_device_name(index)}, свободно {memory / 2**30:.2f} ГиБ")
    selected = max(range(len(free)), key=free.__getitem__)
    torch.cuda.set_device(selected)
    return selected


def evaluate_decision(generator, row, pool, *, thinking, seed):
    has_chain = row["kind"] == "chain"
    expected = row["expected"]
    route_prompt = expected["route_prompt"] if has_chain else row["messages"][:-1]
    route_schema = expected["route_schema"] if has_chain else row["response_schema"]
    raw_route = generator.route(route_prompt, route_schema)
    routed = score_route(raw_route, row)
    result = {"route_raw": raw_route, "route": routed, "route_schema": routed["schema_valid"],
              "route_correct": routed["correct"], "task_success": routed["correct"]}
    if has_chain:
        choose_plan = generator.plan if thinking else generator
        torch.manual_seed(seed)
        raw_plan = choose_plan(row["messages"][:-1], row["response_schema"])
        planned = score_chain(raw_plan, row, pool)
        end_to_end = routed["correct"] and planned["correct"]
        result.update(plan_raw=raw_plan, plan=planned, plan_schema=planned["schema_valid"],
                      plan_correct_given_route=planned["correct"], chain_end_to_end=end_to_end,
                      task_success=end_to_end)
    return result


def evaluate(stage, output, rows, settings):
    path = output / f"{stage}.json"
    saved = read_json(path) if path.exists() else {"evaluation": {}, "repair_validation": {}}
    pending = [(split, index, row) for split in saved for index, row in enumerate(rows[split])
               if row["trajectory_id"] not in saved[split]]
    if not pending:
        print(f"{stage}: все 74 проверки уже сохранены.")
        return
    adapter = old_adapter() if stage == "old" else output / "adapter"
    if not (adapter / "adapter_model.safetensors").is_file():
        raise FileNotFoundError(f"Нет весов адаптера: {adapter}")
    gpu = select_gpu()
    base, tokenizer = load(gpu)
    model = PeftModel.from_pretrained(base, str(adapter), is_trainable=False).eval()
    os.environ["EVOMIND_THINKING_TOKENS"] = str(settings["max_thinking_tokens"])
    generator = AdaptedQwen(model, tokenizer)
    with Monty(max_processes=1, request_timeout=5) as pool:
        for split, index, row in pending:
            key = row["trajectory_id"]
            if split == "evaluation":
                item = evaluate_decision(generator, row, pool, thinking=settings["planning_thinking"],
                                         seed=settings["planner_seed"] + index)
                detail = f"цель={item['route_correct']}"
                if row["kind"] == "chain":
                    detail += f" план={item['plan_correct_given_route']} итог={item['chain_end_to_end']}"
            else:
                # Use the unmasked legacy generation and the identical four Monty probes.
                item = generate(model, tokenizer, row)
                item["score"] = score(item["raw"], row["probes"], pool)
                detail = f"JSON={item['score']['json_valid']} тесты={item['score']['passed_tests']}/4"
            saved[split][key] = item
            save_json(path, saved)
            print(f"{stage:3s} {split:17s} {index + 1:2d}/{len(rows[split])} {key} {detail}", flush=True)


def compare(output, rows, settings):
    models = {stage: read_json(output / f"{stage}.json") for stage in ("old", "new")}
    all_ids = [row["trajectory_id"] for row in rows["evaluation"]]
    chain_ids = [row["trajectory_id"] for row in rows["evaluation"] if row["kind"] == "chain"]
    repair_ids = [row["trajectory_id"] for row in rows["repair_validation"]]
    for stage, values in models.items():
        if set(values["evaluation"]) != set(all_ids) or set(values["repair_validation"]) != set(repair_ids):
            raise ValueError(f"Заверши все проверки этапа {stage} перед сравнением.")
    old, new = (models[stage]["evaluation"] for stage in ("old", "new"))
    agent = {metric: pair_metrics(old, new, chain_ids if metric.startswith(("plan_", "chain_")) else all_ids, metric)
             for metric in AGENT_NAMES}
    old, new = ({key: value["score"] for key, value in models[stage]["repair_validation"].items()}
                for stage in ("old", "new"))
    repairs = {metric: pair_metrics(old, new, repair_ids, metric) for metric in REPAIR_NAMES}
    no_drop = all(item["delta"] >= 0 and not item["regressed"] for item in repairs.values())
    print(f"{'Метрика':52s} {'Старый':>8s} {'Новый':>8s} {'Δ':>5s}")
    for metric, item in {**agent, **repairs}.items():
        label = (AGENT_NAMES | REPAIR_NAMES)[metric]
        total = item["denominator"]
        print(f"{label:52s} {item['old']:4d}/{total:<3} {item['new']:4d}/{total:<3} {item['delta']:+5d}")
    print("Ремонт JSON: результат старого адаптера сохранён." if no_drop else
          "Ремонт JSON: есть регрессия. Посмотри repair_metrics в отчёте.")
    save_json(output / "comparison.json", {"run": settings, "agent_metrics": agent, "repair_metrics": repairs,
              "repair_no_regression": no_drop, "training": read_json(output / "adapter" / "training.json"),
              "old_adapter": f"{OLD_REPO}@{OLD_REVISION}", "new_adapter": str(output / "adapter")})
    print("Полный отчёт", output / "comparison.json")


def main(stage, output, gpu_mode, micro_batch, thinking):
    settings = config(output, gpu_mode, int(micro_batch), thinking == "true")
    rows = data()
    if stage == "check":
        select_gpu()
        tokenizer = AutoTokenizer.from_pretrained(MODEL, revision=REVISION, cache_dir=CACHE)
        for row in rows["train"]:
            answer_length(row, tokenizer.eos_token_id)
        adapter = old_adapter()
        if not (adapter / "adapter_model.safetensors").is_file():
            raise FileNotFoundError(f"Не скачались веса старого адаптера: {adapter}")
        print("Проверены 588 train, 50 новых задач, 24 проверки ремонта и старый адаптер.")
    elif stage == "train":
        select_gpu()
        if not (output / "adapter" / "adapter_model.safetensors").is_file():
            launch_training(output, gpu_mode, int(micro_batch))
        print("Новый адаптер", output / "adapter")
    elif stage in ("old", "new"):
        evaluate(stage, output, rows, settings)
    elif stage == "compare":
        compare(output, rows, settings)
    else:
        raise ValueError(stage)


def cli():
    stage, output, *options = sys.argv[1:]
    if stage == "train-worker":
        oom, micro_batch, *devices = options
        run_training_worker(Path(output), Path(oom), int(micro_batch), list(map(int, devices)))
    else:
        main(stage, Path(output), *options)
