"""Build the compact Kaggle notebook and its input archive for the QLoRA run."""

import ast
import base64
import hashlib
import io
import json
import textwrap
from pathlib import Path
from zipfile import ZIP_DEFLATED, ZipFile, ZipInfo


ROOT = Path(__file__).resolve().parents[1]
NOTEBOOKS = ROOT / "notebooks"
PREVIOUS = NOTEBOOKS / "kaggle_qwen3_qlora_repairs.ipynb"
OUTPUT = NOTEBOOKS / "kaggle_qwen3_qlora_tool_adapters.ipynb"
INPUT = ROOT / "build" / "tool_decisions" / "evomind-kaggle-input.zip"
KERNEL_MAX_BYTES = 1_000_000
DATA = {
    "train": ROOT / "build" / "tool_decisions" / "train.jsonl",
    "evaluation": ROOT / "build" / "tool_decisions" / "evaluation.jsonl",
    "repair_validation": ROOT / "build" / "create_tool_repairs" / "validation.jsonl",
}
EXPECTED = {
    "train": "9e17487cc7ce82a2eda0a4248e49a12171e1786559b32b4246f9dae52142c7e4",
    "evaluation": "1678112a5ef1feb1d039ac93b856f5dbcbffe4ba9a1073d18a61aefc780b9eb2",
    "repair_validation": "5c103132da374b3ba66d2e5cff4eaf55797a3ae93b94f185f10167fd4dd55bc8",
}
HELPERS = ("sha", "read_json", "save_json", "load", "generate", "training_devices",
           "launch_training", "run_training_worker")
SETUP = '''import os
import subprocess
import sys
import venv
from pathlib import Path

WORK = Path("/kaggle/temp/evomind-qlora-tool-adapters")
RESULTS = Path("/kaggle/working/evomind-qlora-tool-adapters-v1")
INPUT_ROOT = Path("/kaggle/input")
TRAIN_GPUS = "auto"  # "auto", "1" или "2"
MICRO_BATCH = 1
CHAIN_THINKING = True

WORK.mkdir(parents=True, exist_ok=True)
RESULTS.mkdir(parents=True, exist_ok=True)
env_dir = WORK / "venv"
python = env_dir / "bin/python"
if not python.is_file():
    venv.EnvBuilder(with_pip=False).create(env_dir)
child_env = os.environ.copy()
for key in ("PYTHONPATH", "PYTHONHOME"):
    child_env.pop(key, None)
child_env["PYTHONNOUSERSITE"] = "1"
pip = [sys.executable, "-I", "-m", "pip", "--isolated", "--python", str(python)]
packages = [
    "torch==2.7.1", "transformers==4.57.6", "huggingface-hub==0.36.2",
    "peft==0.17.1", "bitsandbytes==0.48.2", "accelerate==1.11.0",
    "pydantic-monty==1.6.0", "wrapt==1.17.3", "jsonschema==4.26.0",
    "sympy==1.14.0", "xgrammar==0.2.9",
]
subprocess.run([*pip, "install", "--no-cache-dir", *packages], env=child_env, check=True)
subprocess.run([*pip, "check"], env=child_env, check=True)
print("Каталог результатов", RESULTS)


def stage(name):
    args = [str(python), "-E", "-s", "-u", "experiment.py", name, str(RESULTS),
            TRAIN_GPUS, str(MICRO_BATCH), str(CHAIN_THINKING).lower()]
    subprocess.run(args, cwd=WORK, env=child_env, check=True)
'''


def legacy_cells():
    previous = json.loads(PREVIOUS.read_bytes())
    return {cell["id"]: "".join(cell["source"]).partition("\n")[2]
            for cell in previous["cells"] if "".join(cell["source"]).startswith("%%writefile")}


def shared_functions(source):
    lines = source.splitlines(keepends=True)
    definitions = {node.name: node for node in ast.parse(source).body if isinstance(node, ast.FunctionDef)}
    functions = []
    for name in HELPERS:
        node = definitions[name]
        start = node.decorator_list[0].lineno if node.decorator_list else node.lineno
        functions.append("".join(lines[start - 1:node.end_lineno]))
    return "\n\n".join(functions)


def extend_training(source):
    # Keep the old optimizer and masking. Include the four-example tail on one or two GPUs.
    changes = {
        "len(ids) <= 1024": "len(ids) <= 4096",
        "len(rows) % effective": "len(rows) % world",
        "for offset in range(0, local, micro_batch):": "for offset in range(0, len(indices), micro_batch):",
        "offset + micro_batch < local else": "offset + micro_batch < len(indices) else",
    }
    for before, after in changes.items():
        if source.count(before) != 1:
            raise ValueError(f"Обнови перенос trainer после изменения исходной ячейки: {before}")
        source = source.replace(before, after, 1)
    return source


def write(archive, name, content):
    archive.writestr(ZipInfo(name), content, compress_type=ZIP_DEFLATED, compresslevel=9)


def build_input_archive():
    with ZipFile(INPUT, "w") as archive:
        for split, path in DATA.items():
            content = path.read_bytes()
            if hashlib.sha256(content).hexdigest() != EXPECTED[split]:
                raise ValueError(f"Контрольная сумма {split} не совпадает.")
            write(archive, f"{split}.jsonl", content)
        write(archive, "data-manifest.json", json.dumps(EXPECTED))


def bundle():
    out = io.BytesIO()
    with ZipFile(out, "w") as archive:
        sources = [*sorted((ROOT / "evomind").glob("*.py")), ROOT / "ml" / "prepare_tool_decisions.py",
                   ROOT / "ml" / "prepare_pilot.py"]
        for path in sources:
            write(archive, path.relative_to(ROOT).as_posix(), path.read_bytes())
    packed = base64.b64encode(out.getvalue()).decode()
    quoted = "\n".join(f"    {part!r}" for part in textwrap.wrap(packed, 100))
    return ("from base64 import b64decode\nfrom hashlib import sha256\nfrom io import BytesIO\n"
            "import json\nfrom zipfile import BadZipFile, ZipFile\n\n"
            f"archive = (\n{quoted}\n)\n"
            "with ZipFile(BytesIO(b64decode(archive))) as bundle:\n"
            "    bundle.extractall(WORK)\n"
            f"expected = {EXPECTED!r}\n"
            f"input_name = {INPUT.name!r}\n"
            + INPUT_LOADER)


INPUT_LOADER = '''
file_names = {f"{split}.jsonl": digest for split, digest in expected.items()}


def load_data(read):
    if json.loads(read("data-manifest.json")) != expected:
        raise ValueError("Манифест набора данных относится к другой версии.")
    data = {name: read(name) for name in file_names}
    for name, content in data.items():
        if sha256(content).hexdigest() != file_names[name]:
            raise ValueError(f"Контрольная сумма {name} не совпадает.")
    return data


def find_input():
    # Kaggle may expose the original ZIP or unpack it on upload.
    problems = []
    for manifest in sorted(INPUT_ROOT.rglob("data-manifest.json")):
        try:
            return manifest.parent, load_data(lambda name: (manifest.parent / name).read_bytes())
        except (OSError, ValueError) as error:
            problems.append(f"{manifest.parent}: {error}")
    for path in sorted(INPUT_ROOT.rglob(input_name)):
        try:
            with ZipFile(path) as bundle:
                return path, load_data(bundle.read)
        except (OSError, ValueError, KeyError, BadZipFile) as error:
            problems.append(f"{path}: {error}")
    details = "\\n".join(problems)
    raise FileNotFoundError(f"Подключи {input_name} через Add Input и снова запусти эту ячейку.\\n{details}")


source, files = find_input()
for name, content in files.items():
    (WORK / name).write_bytes(content)
(WORK / "data-manifest.json").write_text(json.dumps(expected), encoding="utf-8")
print("Загружены 588 train, 50 задач и 24 проверки ремонта из", source)
'''


def cell(kind, name, source):
    content = {"cell_type": kind, "id": name, "metadata": {}, "source": source.splitlines(keepends=True)}
    if kind == "code":
        content.update(execution_count=None, outputs=[])
    return content


def write_source(name, source):
    return cell("code", name, f"%%writefile /kaggle/temp/evomind-qlora-tool-adapters/{name}.py\n{source}")


def main():
    build_input_archive()
    legacy = legacy_cells()
    driver = (ROOT / "ml" / "kaggle_tool_adapters.py").read_text(encoding="utf-8")
    driver += "\n\n" + shared_functions(legacy["experiment"]) + '\n\nif __name__ == "__main__":\n    cli()\n'
    evaluator = (ROOT / "ml" / "kaggle_tool_adapter_scoring.py").read_text(encoding="utf-8")
    cells = [
        cell("markdown", "intro", """# EvoMind · сравнение старого и нового QLoRA

В Kaggle загрузи `evomind-kaggle-input.zip` как Dataset и подключи его к ноутбуку через **Add Input**.
Включи **GPU** и **Internet**, затем нажми **Run All**. Ноутбук находит ZIP или его распакованное
содержимое в `/kaggle/input` и проверяет контрольные суммы.
Старый адаптер скачивается с закреплённого коммита `AbaD3v/MoonAI8b-qwen3`. Новый LoRA обучается
с нуля поверх той же базовой Qwen3-8B две эпохи на 588 диалогах.

Маршрутизатор и планировщик в обоих прогонах используют выбранный адаптер. На 50 отложенных задачах
сравниваются цель и аргументы, результат плана при известной цели и итог цепочки с предсказанной целью.
Веб-планы выполняются на фиксированных ответах. HTML берётся из фикстуры, поэтому оценивается план,
а не внешний вид карточки.

Старый набор ремонта проверяется отдельно на тех же 24 диалогах и четырёх тестах на каждый.
Генерация ответа ремонта идёт без маски JSON и без thinking. Отчёт показывает пары улучшений
и регрессий. Прежняя проверка интервалов остаётся отдельной.

В каталоге RESULTS сохраняются `adapter/`, `old.json`, `new.json` и `comparison.json`.
Можно повторно запустить ячейку проверки с тем же RESULTS, чтобы продолжить с последней сохранённой задачи.
Если меняешь настройки эксперимента, укажи новый RESULTS.
"""),
        cell("code", "setup", SETUP),
        cell("code", "dataset", bundle()),
        write_source("scoring", legacy["scoring"]),
        write_source("training", extend_training(legacy["training"])),
        cell("code", "decision-scoring", "%%writefile /kaggle/temp/evomind-qlora-tool-adapters/ml/kaggle_tool_adapter_scoring.py\n"
             + evaluator),
        write_source("experiment", driver),
    ]
    stages = [
        ("check", "Проверка данных и загрузка старого адаптера"),
        ("train", "Обучение нового адаптера"),
        ("old", "Старый адаптер · 50 задач и 24 диалога ремонта"),
        ("new", "Новый адаптер · те же 74 проверки"),
        ("compare", "Парное сравнение и проверка регрессий"),
    ]
    for index, (name, title) in enumerate(stages, 1):
        cells.append(cell("markdown", f"{name}-title", f"## {index}. {title}\n"))
        cells.append(cell("code", name, f'stage("{name}")\n'))
    notebook = {"cells": cells, "metadata": {"kernelspec": {"display_name": "Python 3",
                      "language": "python", "name": "python3"}}, "nbformat": 4, "nbformat_minor": 5}
    encoded = (json.dumps(notebook, ensure_ascii=False, indent=1) + "\n").encode("utf-8")
    if len(encoded) >= KERNEL_MAX_BYTES:
        raise ValueError(f"Ноутбук занимает {len(encoded)} байт и превышает лимит Kaggle.")
    OUTPUT.write_bytes(encoded)
    print(f"{OUTPUT} ({len(encoded)} bytes)")
    print(f"{INPUT} ({INPUT.stat().st_size} bytes)")


if __name__ == "__main__":
    main()
