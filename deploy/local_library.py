import sqlite3
from contextlib import closing

from evomind.agent import parse_tool_record, readable_tool_record, same_json_value
from evomind.tool_chain import COMPUTE_TOOLS


def _read_backup(path):
    uri = path.resolve().as_uri() + "?mode=ro&immutable=1"
    with closing(sqlite3.connect(uri, uri=True)) as source:
        source.execute("PRAGMA trusted_schema=OFF")
        table = source.execute("PRAGMA table_list('tools')").fetchone()
        if table is None or table[:4] != ("main", "tools", "table", 2):
            raise ValueError("В копии должна быть таблица инструментов EvoMind.")
        rows = []
        for operation, raw in source.execute("SELECT operation, record FROM tools ORDER BY operation"):
            if not isinstance(operation, str) or not operation.strip() or not isinstance(raw, str):
                raise ValueError("В копии есть запись с неверными полями инструмента.")
            rows.append((operation, raw, _parse_tool(raw)))
        return rows


def _parse_tool(raw):
    tool = parse_tool_record(raw)
    for field in ("tool_id", "name", "description"):
        if not tool[field].strip():
            raise ValueError(f"У инструмента отсутствует поле {field}.")
    if tool["tool_id"] in COMPUTE_TOOLS or tool.get("kind") == "builtin_web":
        raise ValueError("В копии обнаружен идентификатор встроенного инструмента.")
    for field, expected in (("source", str), ("input_schema", dict), ("output_schema", dict)):
        if field in tool and not isinstance(tool[field], expected):
            raise ValueError("В копии есть неверная схема или код инструмента.")
    return tool


def _identity(tool):
    return tool["tool_id"], tool["version"]


def restore_library(path, backup):
    try:
        rows = _read_backup(backup)
    except (sqlite3.Error, RecursionError, UnicodeError) as error:
        raise ValueError("Файл копии не читается как библиотека EvoMind.") from error
    counts = {"added": 0, "present": 0, "conflicts": 0}
    with closing(sqlite3.connect(path)) as db, db:
        db.execute("BEGIN IMMEDIATE")
        by_operation = {operation: readable_tool_record(raw)
                        for operation, raw in db.execute("SELECT operation, record FROM tools")}
        by_identity = {_identity(tool): tool for tool in by_operation.values() if tool is not None}
        for operation, raw, tool in rows:
            identity = _identity(tool)
            same_operation = by_operation.get(operation)
            same_identity = by_identity.get(identity)
            if same_operation is None and operation in by_operation:
                counts["conflicts"] += 1
                continue
            if same_operation is None and same_identity is None:
                db.execute("INSERT INTO tools VALUES (?, ?)", (operation, raw))
                by_operation[operation] = by_identity[identity] = tool
                counts["added"] += 1
            elif all(same_json_value(tool, existing) for existing in (same_operation, same_identity)
                     if existing is not None):
                counts["present"] += 1
            else:
                counts["conflicts"] += 1
    return counts
