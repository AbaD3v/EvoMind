import logging
import sqlite3
from html import escape
from itertools import count
from pathlib import Path
from queue import SimpleQueue
from tempfile import TemporaryDirectory
from threading import Event, Thread

from huggingface_hub.utils import HfHubHTTPError

from evomind.agent import ToolVerificationError
from evomind.answer import chat_answer
from evomind.catalog import run_catalog
from evomind.protocol import GenerationCancelled, GenerationTimeExceeded, ModelResponseError, compact, parse
from evomind.web_tools import WebTools


LOGGER = logging.getLogger(__name__)


MODEL_STEP_TITLES = {
    "SEARCH_TOOL": "Ищу инструменты",
    "REPAIR_TOOL": "Исправляю функцию",
    "PLAN_TOOL": "Подбираю схему и тестовые входы",
    "REFERENCE_TOOL": "Сверяю постановку с базовой Qwen",
    "PLAN_CHAIN": "Составляю план цепочки",
}
INTERRUPTED_TITLES = {
    "ROUTE_TASK": "Не удалось разобрать запрос",
    "THINKING": "Анализ задачи прерван",
    "SEARCH_TOOL": "Поиск инструментов прерван",
    "REPAIR_TOOL": "Исправление функции прервано",
    "TRANSCRIBE_EXPRESSION": "Разбор формулы прерван",
    "REVIEW_CHAIN": "Сверка цепочки прервана",
    "REVIEW_PAIR": "Сверка назначений инструментов прервана",
    "SELECT_CHAIN_TOOL": "Поиск инструмента для шага прерван",
    "run": "Вызов инструмента прерван",
}


def _render(progress, answer=None):
    steps = "\n".join(f"- {line}" for line in progress)
    return f"**Ход работы**\n\n{steps}" + (f"\n\n---\n\n{answer}" if answer is not None else "")


def _updates(message, generate, library, *, include_thinking=False, cancel_event=None, previous_turn=None,
             workspace=None, validate_ui_changes=None):
    question = message.strip()
    if not question:
        yield "answer", {"text": "Напиши задачу или спроси, какие инструменты есть в библиотеке.", "ok": False}
        return

    updates = SimpleQueue()
    stopped = cancel_event if cancel_event is not None else Event()
    if cancel_event is not None and hasattr(generate, "with_cancellation"):
        generate = generate.with_cancellation(stopped)

    def check_open():
        if stopped.is_set():
            raise GenerationCancelled()

    def guarded(call, *extra):
        def checked(messages, schema):
            check_open()
            return call(messages, schema, *extra)
        return checked

    def send_thinking(text):
        check_open()
        updates.put(("thinking", text))

    stream_plan = getattr(generate, "stream_plan", None) if include_thinking else None
    stream_quick_plan = getattr(generate, "stream_quick_plan", None) if include_thinking else None
    call_model = guarded(generate)
    if hasattr(generate, "reply"):
        call_model.reply = generate.reply
    if hasattr(generate, "write_widget"):
        call_model.write_widget = guarded(generate.write_widget)
    if hasattr(generate, "plan_ui"):
        call_model.plan_ui = guarded(generate.plan_ui)
    if hasattr(generate, "route"):
        call_model.route = guarded(generate.route)
    if stream_plan is not None:
        call_model.plan = guarded(stream_plan, send_thinking)
    elif hasattr(generate, "plan"):
        call_model.plan = guarded(generate.plan)
    if stream_quick_plan is not None:
        call_model.quick_plan = guarded(stream_quick_plan, send_thinking)
    elif hasattr(generate, "quick_plan"):
        call_model.quick_plan = guarded(generate.quick_plan)
    if hasattr(generate, "linked_plan"):
        call_model.linked_plan = guarded(generate.linked_plan)
    if hasattr(generate, "choose_pair_tool"):
        call_model.choose_pair_tool = guarded(generate.choose_pair_tool)
    if hasattr(generate, "plan_bound_tool"):
        call_model.plan_bound_tool = guarded(generate.plan_bound_tool)
    if cancel_event is not None and hasattr(generate, "review_chain"):
        call_model.review_chain = guarded(generate.review_chain)
    call_model.tools_only = getattr(generate, "tools_only", False)
    verify = None if call_model.tools_only else guarded(lambda messages, schema: generate.without_adapter(messages, schema))

    def notify(event):
        check_open()
        stream = stream_quick_plan if event.get("quick") else stream_plan
        if stream is not None and event.get("action") == "THINKING":
            event["streams_text"] = True
        updates.put(("event", event))
        if event.get("action") == "SAVE_TOOL" and event.get("status") == "saved" and library.state_repo:
            try:
                library.save_snapshot()
            except (HfHubHTTPError, OSError, sqlite3.Error) as error:
                LOGGER.error("Tool snapshot failed (%s)", type(error).__name__)
                updates.put(("progress", "Копия в Dataset пока не обновилась. Инструмент доступен в этой сессии."))
            else:
                updates.put(("progress", "Обновил копию библиотеки в Dataset."))

    def run():
        try:
            with TemporaryDirectory() as directory:
                report = run_catalog(call_model, Path(directory), library.path, [question],
                                     verify=verify, on_event=notify, quiet=True, web=WebTools(),
                                     previous_turn=previous_turn, workspace=workspace,
                                     validate_ui_changes=validate_ui_changes)
            check_open()
            local = cancel_event is not None
            answer = chat_answer(report["requests"][0], include_workflow_draft=local, include_tool_refs=local)
            updates.put(("answer", answer))
        except GenerationCancelled:
            if cancel_event is not None:
                updates.put(("answer", {"text": "Запрос остановлен.", "ok": False, "cancelled": True}))
        except (ToolVerificationError, ModelResponseError) as error:
            updates.put(("answer", {"text": str(error), "ok": False}))
        except GenerationTimeExceeded:
            updates.put(("answer", {"text": "Задача не успела завершиться за оставшееся время ZeroGPU.",
                                    "ok": False}))
        except Exception as error:
            LOGGER.error("EvoMind request failed (%s)", type(error).__name__)
            updates.put(("answer", {"text": "Не удалось завершить задачу. Попробуй отправить запрос ещё раз.",
                                    "ok": False}))
        finally:
            updates.put(("done", None))

    yield "event", {"action": "ROUTE_TASK", "status": "running"}
    worker = Thread(target=run, name="evomind-chat", daemon=True)
    worker.start()
    try:
        while True:
            kind, content = updates.get()
            if kind == "done":
                return
            yield kind, content
    finally:
        stopped.set()
        worker.join()


def stream_reply(message, generate, library):
    progress = {}
    for event in stream_events(message, generate, library, include_thinking=False):
        if event["type"] == "answer":
            yield _render(progress.values(), event["text"]) if progress else event["text"]
        elif event["type"] == "step":
            progress[event["id"]] = escape(event["title"].replace("\n", " "))
            yield _render(progress.values())


def _detail(label, value, *, code=False):
    text = value if isinstance(value, str) else compact(value)
    return {"label": label, "text": text[:12000], "code": code}


def _event_key(event, operation):
    return (operation, event.get("attempt"), event.get("step"), event.get("tool_id"), event.get("version"),
            event.get("generation_attempt"))


def _describe_event(event):
    action, actor, status = event.get("action"), event.get("actor"), event.get("status")
    if action == "ROUTE_TASK":
        title, state = {
            "running": ("Разбираю запрос", "running"),
            "ok": ("Разобрал запрос", "success"),
            "rejected": ("Не удалось разобрать запрос", "error"),
        }[status]
        actions = event.get("actions", ())
        details = [_detail("Действия", "\n".join(f"{index}. {text}" for index, text in enumerate(actions, 1)))] if actions else []
        arithmetic = event.get("arithmetic", ())
        if arithmetic:
            details.append(_detail("Предложенные операции", "\n".join(arithmetic)))
        if event.get("corrected_literal_route"):
            details.append(_detail("Сверка операций", "Операции уточнены по явным действиям запроса."))
        return _event_key(event, action), title, state, [], details
    if action == "THINKING":
        running = status == "running"
        return (_event_key(event, action), "Анализирую задачу" if running else "Проанализировал задачу",
                "running" if running else "success", [], [])
    if action == "REVISE_WIDGET":
        title, state = {
            "running": ("Дорабатываю открытый блок", "running"),
            "ok": ("Подготовил новую версию блока", "success"),
            "failed": ("Не удалось доработать блок", "error"),
        }[status]
        return _event_key(event, action), title, state, [], []
    if action == "REVISE_PREVIEW":
        title, state = {
            "running": ("Дорабатываю карточку", "running"),
            "ok": ("Доработал карточку", "success"),
            "failed": ("Не удалось доработать карточку", "error"),
        }[status]
        return _event_key(event, action), title, state, [], []
    if action == "PLAN_UI_EDIT":
        title, state = {
            "running": ("Составляю и проверяю правку интерфейса", "running"),
            "ok": ("Проверил правку интерфейса", "success"),
            "failed": ("Не удалось проверить правку интерфейса", "error"),
        }[status]
        return _event_key(event, action), title, state, [], []
    if action == "WEB_TOOL":
        name = event["name"]
        key = _event_key(event, name)
        start, finish = {
            "web_search": ("Ищу в интернете", "Нашёл источники"),
            "read_page": ("Читаю страницу", "Прочитал страницу"),
            "github_profile": ("Открываю профиль GitHub", "Получил профиль GitHub"),
            "site_preview": ("Готовлю предпросмотр", "Подготовил предпросмотр"),
            "design_card": ("Оформляю карточку", "Подготовил HTML и CSS"),
        }[name]
        if status == "running":
            return key, start, "running", [], []
        if status == "failed":
            return key, "Веб-действие завершилось ошибкой", "error", [_detail("Причина", event["error"])], []
        details = [_detail("Адрес", event["url"])] if event.get("url") else [
            _detail("Запрос", event["query"]), _detail("Результаты", event["matches"])]
        if name == "site_preview":
            details.extend((_detail("Цвет рамки из плана", event["accent"]), _detail("Размер карточки", event["layout"])))
        if name == "design_card":
            details.extend((_detail("HTML", event["html"], code=True), _detail("CSS", event["css"], code=True)))
        if name == "web_search" and not event["matches"]:
            finish = "Поиск завершён без результатов"
        return key, finish, "success", details, []
    if action == "TRANSCRIBE_EXPRESSION":
        key = (action, actor)
        if status == "running":
            title = "Сверяю формулу с базовой Qwen" if actor == "base_model" else "Перевожу условие в формулу"
            return key, title, "running", [], []
        if status == "rejected":
            return (key, "Формула отклонена", "error",
                    [_detail("Ошибка", event["error"]), _detail("Ответ модели", event["raw"], code=True)], [])
        title = "Получил формулу для сверки" if actor == "base_model" else "Перевёл условие в формулу"
        label = "Приблизительное значение" if "approximate_value" in event else "Значение"
        value = event.get("approximate_value", event["value"])
        return (key, title, "success",
                [_detail("Формула", event["expression"], code=True), _detail(label, value, code=True)], [])
    if action == "MODEL_STEP_STARTED":
        step = event["step_action"]
        return _event_key(event, step), MODEL_STEP_TITLES[step], "running", [], []
    if action == "MODEL_RESPONSE_REJECTED":
        names = event["allowed_actions"]
        key = _event_key(event, names[0]) if len(names) == 1 else None
        title = "Повторяю ответ модели после ошибки формата" if event["retrying"] else "Модель вернула неверный формат"
        return key, title, "info" if event["retrying"] else "error", [_detail("Причина", event["error"])], []
    if action == "CHAIN_EXECUTION_FAILED":
        step = event.get("step")
        title = f"Исправляю шаг {step}" if step else "Исправляю цепочку"
        if status == "failed":
            title = f"Шаг {step} остановился" if step else "Цепочка остановилась"
        return None, title, "info" if status == "retrying" else "error", [_detail("Причина", event["error"])], []
    if action == "REVIEW_CHAIN":
        key = _event_key(event, action)
        if status == "running":
            return key, "Уточняю последнее вычисление", "running", [], []
        details = [_detail("По запросу", event["requested"]), _detail("По плану", event["planned"])] if "requested" in event else []
        if status == "accepted":
            return key, "Уточнил последнее вычисление", "success", details, []
        return key, "Нужно исправить план", "error", [*details, _detail("Причина", event["error"])], []
    if action == "REVIEW_PAIR":
        key = _event_key(event, action)
        if status == "running":
            return key, "Сверяю назначения инструментов", "running", [], []
        if status == "accepted":
            return key, "Сверил назначения инструментов", "success", [], []
        details = [_detail("Причина", event["error"])]
        if "planned" in event:
            details.insert(0, _detail("Карточка из плана", event["planned"]))
            details.insert(1, _detail("Вычисление из плана", event["calculation"]))
        return key, "Нужен другой инструмент", "error", details, []
    if action == "FILTER_REPEAT_TOOLS":
        return None, "Сверил сохранённые примеры", "success", [
            _detail("Исключены по примерам", "\n".join(event["excluded"])),
        ], []
    if action == "SELECT_CHAIN_TOOL":
        key = _event_key(event, action)
        position = "первого" if event["step"] == 1 else "второго"
        titles = {"running": (f"Подбираю инструмент для {position} шага", "running"),
                  "existing": (f"Подобрал инструмент для {position} шага", "success"),
                  "create": (f"Для {position} шага нужен новый инструмент", "success"),
                  "rejected": ("Уточняю выбор в плане цепочки", "info")}
        title, state = titles[status]
        details = [_detail("Карточка", event["name"])] if "name" in event else []
        if event.get("output_type"):
            details.append(_detail("Тип результата", event["output_type"]))
        return key, title, state, [], details
    if action in ("PLAN_TOOL", "REFERENCE_TOOL", "PLAN_CHAIN"):
        done = {
            "PLAN_TOOL": ("planned", "Подготовил схему и тестовые входы", "Не удалось подготовить схему и тесты"),
            "REFERENCE_TOOL": ("ready", "Получил эталонную функцию", "Базовая Qwen не подтвердила постановку"),
            "PLAN_CHAIN": ("planned", "Составил план цепочки", "Не удалось составить план цепочки"),
        }
        expected, success, failure = done[action]
        ok = status == expected
        details = [_detail("Причина", event["error"])] if not ok and event.get("error") else []
        if ok and event.get("steps"):
            details.append(_detail("Порядок вызовов", "\n".join(
                f"{index}. {name}" for index, name in enumerate(event["steps"], 1))))
        if ok and event.get("skipped_steps"):
            details.append(_detail("Убраны лишние шаги", event["skipped_steps"]))
        return _event_key(event, action), success if ok else failure, "success" if ok else "error", details, []
    if action == "SEARCH_TOOL":
        key = _event_key(event, action)
        if actor == "model":
            query = parse(event["raw"])["query"]
            return key, MODEL_STEP_TITLES[action], "running", [_detail("Запрос", query)], []
        matches = [f"{tool['name']} · {tool['tool_id']} v{tool['version']}" for tool in event["matches"]]
        details = [_detail("Запрос", event["query"]),
                   _detail("Найденные инструменты", "\n".join(matches) or "Совпадений нет.")]
        details.extend(_detail(f"Код {tool['name']}", tool["source"], code=True) for tool in event.get("sources", ()))
        title = f"Нашёл инструменты · {len(matches)}" if matches else "Подходящих инструментов нет"
        return key, title, "success", details, []
    if action == "TOOL_DRAFT":
        return (_event_key(event, "CREATE_TOOL"), f"Подготовил код · {event['name']}", "success",
                [_detail("Код инструмента", event["source"], code=True)], [])
    if action == "TOOL_CHECKING":
        key = _event_key(event, event["test_action"])
        return (key, f"Проверяю {event['name']}", "running",
                [_detail("Версия", f"{event['tool_id']} v{event['version']}"),
                 _detail("Код инструмента", event["source"], code=True)], [])
    if status in ("tests_passed", "tests_failed"):
        tests = event["tests"]
        failed = status == "tests_failed"
        lines = [_detail("Проверки", f"Пройдено {tests['passed']} из {tests['total']}.")]
        if failed and (case := tests["counterexample"]):
            lines += [_detail("Вход", case["arguments"], code=True), _detail("Ожидалось", case["expected"], code=True)]
            if "actual" in case:
                lines.append(_detail("Получено", case["actual"], code=True))
            if "error" in case:
                lines.append(_detail("Ошибка выполнения", case["error"]))
        if tests.get("request_failed"):
            title = "Проверка данных запроса не прошла"
        else:
            title = "Тест не прошёл" if failed else f"Проверки пройдены · {tests['passed']}/{tests['total']}"
        return (_event_key(event, action), title,
                "error" if failed else "success", [], lines)
    if action == "TOOL_STARTED":
        return (_event_key(event, "run"), f"Запускаю {event['name']}", "running",
                [_detail("Вход", event["arguments"], code=True), _detail("Код инструмента", event["source"], code=True)],
                [])
    if action == "EXECUTE_TOOL" and actor == "runtime" and status in ("ok", "failed"):
        ok = status == "ok"
        details = [_detail("Результат", event["result"], code=True)] if ok else [_detail("Ошибка", event["error"])]
        return (_event_key(event, "run"), "Получил результат инструмента" if ok else "Вызов завершился ошибкой",
                "success" if ok else "error", [], details)
    if action == "REPAIR_TOOL" and actor == "model":
        return (_event_key(event, action), "Исправил функцию", "success",
                [_detail("Исправленный код", parse(event["raw"])["source"], code=True)], [])
    if action == "SAVE_TOOL" and status == "saved":
        details = [_detail("Входные параметры", event["inputs"])] if "inputs" in event else []
        return None, f"Инструмент сохранён · {event['tool_id']} v{event['version']}", "success", details, []
    if action == "LIST_TOOLS":
        return None, "Получил список сохранённых инструментов", "success", [], []
    if action == "EVALUATE_EXPRESSION":
        if status == "rejected":
            return None, "Не удалось вычислить формулу", "error", [_detail("Причина", event["error"])], []
        return None, "Вычислил значение по формуле", "success", [], []
    return None


def stream_events(message, generate, library, *, include_thinking=True, cancel_event=None, previous_turn=None,
                  workspace=None, validate_ui_changes=None):
    pending = {}
    creations = {}
    ids = count(1)
    thinking_id = None
    for kind, content in _updates(message, generate, library, include_thinking=include_thinking,
                                  cancel_event=cancel_event, previous_turn=previous_turn, workspace=workspace,
                                  validate_ui_changes=validate_ui_changes):
        if kind == "thinking":
            if thinking_id is not None:
                yield {"type": "thinking", "id": thinking_id, "delta": content}
            continue
        if kind == "answer":
            interrupted = "info" if content.get("cancelled") else "error"
            for key, step in pending.items():
                title = INTERRUPTED_TITLES.get(key[0], "Шаг прерван")
                yield {**step, "title": title, "status": interrupted}
            for group in creations.values():
                yield {**group, "title": "Создание инструмента прервано", "status": interrupted}
            yield {"type": "answer", **content}
            continue
        event = content if kind == "event" else {}
        action = event.get("action")
        scope = (event.get("attempt"), event.get("step"))
        creation_started = action == "MODEL_STEP_STARTED" and event["step_action"] == "CREATE_TOOL"
        if (creation_started or action == "TOOL_DRAFT") and scope not in creations:
            group = {"type": "step", "id": next(ids), "group": True, "status": "running",
                     "title": "Создаю новый инструмент", "details": []}
            creations[scope] = group
            yield group
        if creation_started:
            continue

        group = creations.get(scope) if kind == "event" else None
        description = _describe_event(event) if kind == "event" else (None, content, "info", [], [])
        if description is not None:
            key, title, status, details, extra = description
            previous = pending.pop(key, None)
            if previous is None:
                previous = {"type": "step", "id": next(ids), "details": []}
                if group is not None:
                    previous["parent_id"] = group["id"]
            step = {**previous, "title": title, "status": status, "details": (details or previous["details"]) + extra}
            if action == "TOOL_STARTED":
                step["tool_name"] = event["name"]
            if action == "ROUTE_TASK":
                step["phase"] = "route"
            if action == "WEB_TOOL":
                step["phase"] = "web"
            if action == "THINKING":
                step["phase"] = "thinking"
                thinking_id = step["id"] if status == "running" else None
                if event.get("streams_text"):
                    step["streams_text"] = True
            if key is not None and status == "running":
                pending[key] = step
            yield step

        status = event.get("status")
        if group is not None and action == "SAVE_TOOL" and status == "saved":
            del creations[scope]
            yield {**group, "title": "Создал и сохранил инструмент", "status": "success"}
        elif group is not None and action == "BUILD_CHAIN_TOOL" and status == "failed":
            del creations[scope]
            yield {**group, "title": "Создание инструмента прервано", "status": "error",
                   "details": [_detail("Ошибка", event["error"])]}
