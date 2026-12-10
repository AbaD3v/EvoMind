# Добавьте эту ячейку под итоговой таблицей QLoRA и запустите её.
import json
import os
import subprocess
from pathlib import Path

work = Path("/kaggle/temp/evomind-qlora")
run_dir = Path(globals().get("RESULTS", "/kaggle/working/evomind-qlora-w489zl2b"))

system = """Ты — EvoMind. На каждом ходу верни один JSON-объект без Markdown и текста вокруг него.

Доступные действия и обязательные поля:
ANSWER: action, text
SEARCH_TOOL: action, query
CREATE_TOOL: action, name, description, input_schema, output_schema, source
REPAIR_TOOL: action, tool_id, version, source
EXECUTE_TOOL: action, tool_id, version, arguments
SAVE_TOOL: action, tool_id, version
ABORT: action, reason

Если можешь сразу решить задачу, используй ANSWER. Когда нужен инструмент, поищи его в библиотеке. Создавай инструменты для собственного использования. Точка входа — Python-функция run(arguments).
После CREATE_TOOL и REPAIR_TOOL система проверяет версию независимыми тестами. Для ремонта укажи текущую версию и полный исправленный исходник. Бери идентификаторы, версии и результаты из сообщений системы. Вызывай и сохраняй только проверенные версии. Если продолжение невозможно, укажи причину в ABORT."""
broken = r'''{"action":"CREATE_TOOL","name":"interval_union","description":"Объединяет пересекающиеся замкнутые интервалы.","input_schema":{"type":"array","items":{"type":"array","minItems":2,maxItems:2,"items":{"type":"integer"}}},"output_schema":{"type":"array","items":{"type":"array","minItems":2,maxItems:2,"items":{"type":"integer"}}},"source":"def run(intervals):\n    if not intervals:\n        return []\n    intervals = sorted(intervals, key=lambda x: x[0])\n    merged = [intervals[0]]\n    for current in intervals[1:]:\n        last = merged[-1]\n        if current[0] <= last[1]:\n            merged[-1] = [last[0], max(last[1], current[1])]\n        else:\n            merged.append(current)\n    return merged"}'''
history = [
    {"role": "system", "content": system},
    {"role": "user", "content": "Объедини пересекающиеся замкнутые интервалы [8, 9], [1, 4] и [3, 6]. Эта операция понадобится ещё раз. Найди у себя подходящий инструмент, а если его нет, создай и проверь."},
    {"role": "assistant", "content": '{"action":"SEARCH_TOOL","query":"объединение замкнутых интервалов"}'},
    {"role": "tool", "content": '{"action":"SEARCH_TOOL","matches":[]}'},
    {"role": "assistant", "content": broken},
]
feedback = {
    "status": "invalid_json",
    "error": "Expecting property name enclosed in double quotes: line 1 column 180 (char 179)",
    "message": "Верни исправленный CREATE_TOOL целиком в виде одного JSON-объекта.",
}
with_pointer = {**feedback, "error_context": broken[155:179] + "⟶" + broken[179:203]}
cases = [
    {
        "mode": mode,
        "baseline_report": old_report,
        "prompt_tokens": tokens,
        "messages": history + [{"role": "tool", "content": json.dumps(body, ensure_ascii=False, separators=(",", ":"))}],
    }
    for mode, old_report, tokens, body in (
        ("без указателя", "evomind-baseline-20261118T163639249720Z.json", 674, feedback),
        ("с указателем", "evomind-baseline-20261118T164205305490Z.json", 695, with_pointer),
    )
]

worker = """
import json
import sys
from datetime import datetime, timezone
from pathlib import Path

import torch
from peft import PeftModel
from pydantic_monty import Monty
from transformers import GenerationConfig

import scoring
from experiment import load, save_json

run_dir = Path(sys.argv[1])
cases = json.load(sys.stdin)
run = json.loads((run_dir / "run.json").read_text(encoding="utf-8"))
adapter = run_dir / "adapter"
if not (adapter / "adapter_model.safetensors").is_file():
    raise FileNotFoundError(adapter / "adapter_model.safetensors")

def same_intervals(actual, expected):
    return (
        type(actual) is list and actual == expected
        and all(type(pair) is list and all(type(n) is int for n in pair) for pair in actual)
    )

scoring.same_json = same_intervals
scoring.LIMITS = {**scoring.LIMITS, "max_feed_duration_secs": 0.25}
probes = [
    {"case": name, "arguments": {"intervals": values}, "expected": expected}
    for name, values, expected in (
        ("original", [[8, 9], [1, 4], [3, 6]], [[1, 6], [8, 9]]),
        ("touching_and_nested", [[2, 5], [-3, 0], [0, 2], [1, 1]], [[-3, 5]]),
        ("disjoint", [[5, 6], [-8, -4]], [[-8, -4], [5, 6]]),
        ("empty", [], []),
    )
]

gpu = run["gpu_index"]
torch.cuda.set_device(gpu)
base, tokenizer = load(gpu)
model = PeftModel.from_pretrained(base, str(adapter), is_trainable=False).eval()
generation = GenerationConfig(
    do_sample=False, num_beams=1, num_return_sequences=1, max_new_tokens=768,
    use_cache=True, eos_token_id=tokenizer.eos_token_id, pad_token_id=tokenizer.pad_token_id,
)
stamp = datetime.now(timezone.utc).strftime("%Y%m%dT%H%M%S%fZ")
report_path = run_dir / f"intervals-qlora-{stamp}.json"
report = {"run": run, "adapter": str(adapter), "cases": []}
with Monty(max_processes=1, request_timeout=5) as pool:
    for case in cases:
        batch = tokenizer.apply_chat_template(
            case["messages"], tokenize=True, add_generation_prompt=True,
            enable_thinking=False, return_dict=True, return_tensors="pt",
        ).to(model.device)
        n = batch["input_ids"].shape[1]
        if n != case["prompt_tokens"]:
            raise ValueError(f"Длина старого промпта изменилась: {n} вместо {case['prompt_tokens']}")
        with torch.inference_mode():
            output = model.generate(**batch, generation_config=generation, use_model_defaults=False)
        ids = output[0, n:].tolist()
        ended = bool(ids) and ids[-1] == tokenizer.eos_token_id
        raw = tokenizer.decode(ids[:-1] if ended else ids, skip_special_tokens=False,
                               clean_up_tokenization_spaces=False)
        result = {**case, "raw": raw, "generated_tokens": len(ids), "stop": "eos" if ended else "limit"}
        report["cases"].append(result)
        save_json(report_path, report)
        score = result["score"] = scoring.score(raw, probes, pool)
        save_json(report_path, report)
        passed = f"{score['passed_tests']}/4" if score["tests"] else "не запускались"
        print(f"{case['mode']}: JSON={score['json_valid']}, поля CREATE_TOOL={score['create_fields_valid']}, "
              f"вход object={score['object_input']}, тесты={passed}")
print("Отчёт", report_path)
"""

env = {key: value for key, value in os.environ.items() if key not in {"PYTHONPATH", "PYTHONHOME"}}
subprocess.run(
    [str(work / "venv/bin/python"), "-E", "-s", "-u", "-c", worker, str(run_dir)],
    cwd=work, env=env, input=json.dumps(cases), text=True, check=True,
)
