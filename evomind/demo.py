import json
import tempfile
from pathlib import Path

from pydantic_monty import Monty

from evomind.agent import Contract, Library, solve


SYSTEM = Path(__file__).resolve().parents[1] / "data" / "pilot" / "system.txt"
INPUT_SCHEMA = {
    "type": "object",
    "properties": {"lots": {
        "type": "array", "minItems": 1,
        "items": {
            "type": "object",
            "properties": {"price": {"type": "integer", "minimum": 0},
                           "quantity": {"type": "integer", "minimum": 1}},
            "required": ["price", "quantity"], "additionalProperties": False,
        },
    }},
    "required": ["lots"], "additionalProperties": False,
}


def lots(*pairs):
    return {"lots": [{"price": price, "quantity": quantity} for price, quantity in pairs]}


CONTRACT = Contract("weighted_unit_price", INPUT_SCHEMA, {"type": "number"}, (
    (lots((10, 1), (30, 3)), 25),
    (lots((37, 6)), 37),
    (lots((0, 2), (100, 3)), 60),
    (lots((1, 1), (2, 3)), 1.75),
))
REQUESTS = (
    ("Для ежедневного отчёта создай и запомни инструмент расчёта средневзвешенной цены "
     "одной штуки по партиям. Взяли 8 штук по 75 ₽ и 2 по 100 ₽. Посчитай цену.",
     lots((75, 8), (100, 2)), 80),
    ("Примени сохранённый расчёт средней цены к новой закупке. Взяли 5 штук по 40 ₽ "
     "и 3 по 64 ₽. Сколько вышло за штуку в среднем?",
     lots((40, 5), (64, 3)), 49),
)


def run_demo(generate, directory, metadata=None):
    library_path = directory / "tools.sqlite"
    trace_path = directory / "trace.json"
    system = SYSTEM.read_text(encoding="utf-8").strip()
    trace = {"status": "running", "model": metadata, "requests": []}
    try:
        with Monty(max_processes=1, request_timeout=5) as pool:
            for question, arguments, expected in REQUESTS:
                print(question, flush=True)
                trace_item = {"question": question, "expected_result": expected, "events": []}
                trace["requests"].append(trace_item)
                outcome = solve(question, arguments, expected, contract=CONTRACT, library=Library(library_path),
                                pool=pool, generate=generate, system=system, events=trace_item["events"],
                                format_answer=lambda result: f"Средняя цена — {result:g} ₽ за штуку.")
                trace_item.update(outcome)
                status = "Создан и сохранён" if outcome["created"] else "Использован из библиотеки"
                print(f"{outcome['answer']} {status} {outcome['tool_id']} v{outcome['version']}.", flush=True)
        first, second = trace["requests"]
        trace["reused"] = (first["created"] and not second["created"]
                           and (first["tool_id"], first["version"]) == (second["tool_id"], second["version"]))
        if not trace["reused"]:
            raise RuntimeError("Демонстрация должна создать один инструмент и выполнить ту же версию дважды")
        trace["status"] = "passed"
    except Exception as error:
        trace.update(status="failed", error=f"{type(error).__name__}: {error}")
        raise
    finally:
        trace_path.write_text(json.dumps(trace, ensure_ascii=False, indent=2, allow_nan=False), encoding="utf-8")
        print(f"Трассировка {trace_path}\nБиблиотека {library_path}", flush=True)
    return trace


def run_kaggle(run_dir, questions=None):
    import torch
    from peft import PeftModel

    from experiment import MODEL, REVISION, load
    from evomind.catalog import run_catalog
    from evomind.generation import StructuredQwen

    settings = json.loads((run_dir / "run.json").read_text(encoding="utf-8"))
    adapter = run_dir / "adapter"
    if (settings["model"], settings["revision"]) != (MODEL, REVISION):
        raise ValueError("Ревизия модели в отчёте прогона отличается от ревизии загрузчика")
    if not (adapter / "adapter_model.safetensors").is_file():
        raise FileNotFoundError(adapter / "adapter_model.safetensors")
    if not torch.cuda.is_available():
        raise RuntimeError("Включи GPU в настройках Kaggle")
    gpu = max(range(torch.cuda.device_count()), key=lambda index: torch.cuda.mem_get_info(index)[0])
    torch.cuda.set_device(gpu)
    base, tokenizer = load(gpu)
    model = PeftModel.from_pretrained(base, str(adapter), is_trainable=False).eval()
    library_path = run_dir / "tools.sqlite"
    library = Library(library_path)
    previous_runs = sorted(run_dir.glob("evomind-cycle-*/tools.sqlite"),
                           key=lambda path: path.stat().st_mtime, reverse=True)
    for previous in previous_runs:
        trace = previous.with_name("trace.json")
        if trace.is_file() and json.loads(trace.read_text(encoding="utf-8")).get("status") == "passed":
            library.seed(previous)
            break
    directory = Path(tempfile.mkdtemp(prefix="evomind-catalog-", dir=run_dir))
    generate = StructuredQwen(model, tokenizer)
    run_catalog(generate, directory, library_path, questions=questions, verify=generate.without_adapter, metadata={
        "name": MODEL, "revision": REVISION, "adapter": str(adapter),
        "train_sha256": settings["dataset_sha256"]["train"], "gpu": torch.cuda.get_device_name(gpu),
    })
