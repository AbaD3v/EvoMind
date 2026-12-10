from evomind.protocol import compact


RESULT_CONTEXT_LIMIT = 1200


def _sentence(text):
    text = text.strip()
    if text and text[-1] not in ".!?":
        return text + "."
    return text


def _value(value):
    if isinstance(value, str) and value.isprintable() and value == value.strip():
        return f"«{value}»"
    return compact(value)


def _tool_note(name, created, test_count):
    checks = "один тест" if test_count == 1 else f"{test_count} из {test_count} тестов"
    if created:
        return (f"Я создал и применил инструмент «{name}». "
                f"Он прошёл {checks} и сохранён в библиотеке.")
    return (f"Я использовал инструмент «{name}» из библиотеки. "
            f"Он прошёл {checks}.")


def _sections(item):
    if "expression" in item:
        marker = "приблизительно " if item["approximate"] else ""
        return {"lead": _sentence(f"Результат — {marker}{item['result']}"),
                "explanation": f"Я вычислил выражение по формуле {item['expression']}."}

    if item["operation"] in ("tool_chain", "web_task"):
        names = " → ".join(row["name"] for row in item["executed"])
        saved = [row for row in item["executed"] if row["created"]]
        note = " ".join(_tool_note(row["name"], True, row["test_count"]) for row in saved)
        return {"lead": _sentence(f"Результат — {_value(item['result'])}"),
                "explanation": f"Я связал вызовы инструментов в таком порядке — {names}.",
                "tool_note": note}

    if item["operation"] == "tool_call":
        return {"lead": _sentence(f"Результат — {_value(item['result'])}"),
                "tool_note": f"Я использовал инструмент «{item['tool_name']}»."}

    if "tool_name" not in item or item["operation"] in ("catalog_view", "tool_details"):
        return None
    lead = item["answer"]
    explanation = item.get("explanation", "")
    if item["operation"].startswith("generated:"):
        hint = item.get("answer_hint") or {}
        subject = " ".join(hint.get("subject", "").split()).strip(" .:—") or "Результат"
        lead = _sentence(f"{subject} — {_value(item['result'])}")
        explanation = _sentence(explanation)
    return {"lead": lead, "explanation": explanation,
            "tool_note": _tool_note(item["tool_name"], item["created"], item["test_count"])}


def _tool_references(item):
    if item["operation"] == "catalog_view":
        return []
    single = item.get("inspected_tool", {"tool_id": item.get("tool_id"), "version": item.get("version"),
                                         "name": item.get("tool_name"), "arguments": item.get("arguments")})
    references = {}
    for row in item.get("executed", (single,)):
        tool_id, version, name = row.get("tool_id"), row.get("version"), row.get("name")
        if tool_id and version and name and not row.get("web"):
            ref = {"tool_id": tool_id, "version": version, "name": name}
            arguments = row.get("arguments")
            if isinstance(arguments, dict):
                ref["arguments_json"] = compact(arguments)
            if "step" in row:
                ref["step"] = row["step"]
            references.setdefault((tool_id, version, ref.get("arguments_json")), ref)
    return list(references.values())


def chat_answer(item, *, include_workflow_draft=False, include_tool_refs=False):
    if "web_result" in item:
        return _web_answer(item["web_result"], item.get("saved_workflow"))
    answer = {"text": item["answer"], "ok": item["status"] in ("passed", "answered_directly")}
    value = item.get("result")
    if answer["ok"] and type(value) in (int, float):
        answer["numeric_result"] = compact(value)
    elif (item["status"] == "passed" and "result" in item and not item.get("approximate")
          and item["operation"] not in ("catalog_view", "tool_details")):
        raw = compact(value)
        if len(raw) <= RESULT_CONTEXT_LIMIT:
            answer["result_json"] = raw
    if include_workflow_draft and "workflow_draft" in item:
        answer["workflow_draft"] = item["workflow_draft"]
    if item.get("appearance_patch"):
        answer["appearance_patch"] = item["appearance_patch"]
    if "ui_button_changes" in item:
        answer["ui_button_changes"] = item["ui_button_changes"]
    if include_tool_refs and item["status"] == "passed":
        tools = _tool_references(item)
        if tools:
            answer["tool_refs"] = tools
    sections = _sections(item) if item["status"] == "passed" else None
    if sections:
        answer["presentation"] = sections
        answer["text"] = "\n\n".join(part for part in sections.values() if part)
    if item.get("source"):
        answer["text"] += f"\n\nКод инструмента\n\n````python\n{item['source']}\n````"
    return answer


def _web_answer(result, saved):
    kind = result["type"]
    if kind == "web_search":
        entries = result["results"]
        lead = "Нашёл источники" if entries else "По запросу ничего не нашёл."
        lines = [lead, *(f"{entry['title']}\n{entry['url']}\n{entry['description']}" for entry in entries)]
    elif kind == "html_card":
        lead = _sentence(result["title"])
        lines = [lead, result["url"]]
    else:
        lead = _sentence(result["title"])
        description = result.get("excerpt") or result.get("text") or result["description"]
        lines = [lead, result["url"], description]
    presentation = {"lead": lead}
    if saved:
        note = f"Проверил на примере и сохранил веб-инструмент «{saved['name']}» ({saved['tool_id']} v{saved['version']})."
        lines.append(note)
        presentation["tool_note"] = note
    return {"text": "\n\n".join(line for line in lines if line), "ok": True,
            "presentation": presentation, "web_result": result}
