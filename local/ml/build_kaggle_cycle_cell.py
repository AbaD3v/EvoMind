"""Refresh the runtime sources embedded in the standalone Kaggle cycle cell."""

import argparse
import ast
import base64
import gzip
import io
import json
import zlib
from pathlib import Path
from shutil import copymode
from tempfile import TemporaryDirectory
from textwrap import wrap


ROOT = Path(__file__).resolve().parents[1]
CELL = ROOT / "notebooks" / "kaggle_evomind_cycle_cell.py"


def embed_runtime(original):
    nodes = ast.parse(original).body
    assignment = next(node for node in nodes if isinstance(node, ast.Assign) and len(node.targets) == 1
                      and isinstance(node.targets[0], ast.Name) and node.targets[0].id == "bundle")
    paths = [*sorted((ROOT / "evomind").glob("*.py")), ROOT / "data" / "pilot" / "system.txt"]
    sources = {path.relative_to(ROOT).as_posix(): path.read_text(encoding="utf-8") for path in paths}
    data = json.dumps(sources, ensure_ascii=False, separators=(",", ":")).encode("utf-8")
    try:
        packed = base64.b64decode(ast.literal_eval(assignment.value), validate=True)
        if gzip.decompress(packed) == data:
            return original
    except (TypeError, ValueError, OSError, EOFError, zlib.error):
        pass
    compressed = io.BytesIO()
    with gzip.GzipFile(fileobj=compressed, mode="wb", mtime=0) as bundle:
        bundle.write(data)
    packed = base64.b64encode(compressed.getvalue()).decode("ascii")

    lines = original.decode("utf-8").splitlines(keepends=True)
    newline = "\r\n" if lines[assignment.lineno - 1].endswith("\r\n") else "\n"
    lines[assignment.lineno - 1:assignment.end_lineno] = [
        "bundle = (" + newline, *(f"    {line!r}{newline}" for line in wrap(packed, 100)), ")" + newline,
    ]
    return "".join(lines).encode("utf-8")


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--check", action="store_true", help="check whether the embedded sources are up to date")
    args = parser.parse_args()
    original = CELL.read_bytes()
    updated = embed_runtime(original)
    if updated == original:
        return
    if args.check:
        parser.exit(1, "Обнови ячейку командой python -m ml.build_kaggle_cycle_cell.\n")
    with TemporaryDirectory(prefix=".evomind-cell-", dir=CELL.parent) as directory:
        replacement = Path(directory) / CELL.name
        replacement.write_bytes(updated)
        copymode(CELL, replacement)
        replacement.replace(CELL)
    print(CELL.relative_to(ROOT))


if __name__ == "__main__":
    main()
