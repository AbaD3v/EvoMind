import argparse
import json
import logging
import os
import re
import socket
import sqlite3
import webbrowser
from contextlib import ExitStack, closing
from datetime import datetime
from functools import partial
from http.server import SimpleHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from shutil import copyfile, copyfileobj
from tempfile import TemporaryDirectory
from threading import Lock, Thread
from urllib.parse import parse_qs, urlsplit

from jsonschema import Draft202012Validator, ValidationError
from pydantic_monty import Monty, MontyError

from deploy.local_chat import FAILED_FRAME, LocalChatRequests
from deploy.guest_host import public_chat
from deploy.local_library import restore_library
from deploy.local_ui import LocalUIButtons, RevisionConflict, WIDGET_PREVIEW
from deploy.local_web import LocalWebAssets
from deploy.zerogpu.space_chat import stream_events
from deploy.zerogpu.space_state import DB_FILE, EXPORT_FILE, SpaceLibrary, copy_database
from evomind.agent import CATALOG_FIELDS, COMPUTE_WORKFLOW_KIND, PUBLIC_INFO_FIELDS, TOOL_ERRORS, Library, read_tool_inventory
from evomind.answer import RESULT_CONTEXT_LIMIT
from evomind.protocol import GenerationCancelled, ModelResponseError, parse
from evomind.tool_chain import (
    COMPUTE_TOOLS, WORKFLOW_COMPONENT_EXCLUSIONS, WORKFLOW_RECIPE, execute_computation, save_computation_workflow,
)
from evomind.ui_customization import APPEARANCE_SCHEMA, UIEditRejected, revise_widget, widget_examples
from evomind.web_tools import DESIGN, PREVIEW, public_url


ROOT = Path(__file__).resolve().parents[1]
LOGGER = logging.getLogger(__name__)
WEB = ROOT / "web"
MODEL_INDEX = "model.safetensors.index.json"
MODEL_FILES = ("config.json", "tokenizer.json", "tokenizer_config.json", MODEL_INDEX)
ADAPTER_FILES = ("adapter_config.json", "adapter_model.safetensors")
HOST = "127.0.0.1"
PORT = 8766
MAX_MESSAGE_BYTES = 65_536
UI_RUNTIME_ATTEMPTS = 5
MAX_LIBRARY_BACKUP_BYTES = 64 * 1024 * 1024
CONTEXT_LIMITS = {"question": 2_000, "answer": 1_200, "result": RESULT_CONTEXT_LIMIT}
EARLIER_CONTEXT_LIMITS = {"question": 600, "answer": 600, "result": 400}
STATIC_EXTENSIONS = (".css", ".js", ".mjs")
LOCAL_METADATA = (b'  <meta name="evomind-local" content="true">'
                  b'\n  <meta name="evomind-local-cancel" content="true">'
                  b'\n  <meta name="evomind-local-chat-resume" content="true">'
                  b'\n  <meta name="evomind-local-tool-details" content="true">'
                  b'\n  <meta name="evomind-local-tool-run" content="true">'
                  b'\n  <meta name="evomind-local-tool-backup" content="true">'
                  b'\n  <meta name="evomind-local-tool-restore" content="true">'
                  b'\n  <meta name="evomind-local-earlier-turns" content="true">'
                  b'\n  <meta name="evomind-local-editing" content="true">'
                  b'\n  <meta name="evomind-local-ui-code" content="true">'
                  b'\n  <meta name="evomind-local-compute-workflow" content="true">')
TOOLS_ONLY_METADATA = b'\n  <meta name="evomind-tools-only" content="true">'


def _check_context_turn(turn, limits, *, extra=()):
    allowed = limits.keys() | {"turn", *extra}
    if (not isinstance(turn, dict) or not {"question", "answer"} <= turn.keys()
            or turn.keys() - allowed):
        raise ValueError("Invalid previous turn")
    if "turn" in turn and (type(turn["turn"]) is not int or turn["turn"] < 1):
        raise ValueError("Invalid turn number")
    for field in turn.keys() & limits.keys():
        value = turn[field]
        if not isinstance(value, str) or not value.strip() or len(value) > limits[field]:
            raise ValueError("Invalid previous turn")
        value.encode("utf-8")


def _previous_turn(data):
    previous = data.get("previous_turn")
    if previous is None:
        return None
    _check_context_turn(previous, CONTEXT_LIMITS, extra=("earlier",))
    earlier = previous.get("earlier", [])
    if not isinstance(earlier, list) or len(earlier) > 3:
        raise ValueError("Invalid earlier turns")
    for turn in earlier:
        _check_context_turn(turn, EARLIER_CONTEXT_LIMITS)
    if len(earlier) == 3 and len({turn.get("turn") for turn in earlier}) != 3:
        raise ValueError("Repeated earlier turn")
    return previous


WORKSPACE_SCHEMA = {"type": "object", "additionalProperties": False, "properties": {
    "appearance": APPEARANCE_SCHEMA,
    "ui_editor": {"type": "boolean"},
    "ui_checks": {"type": "boolean"},
    "ui_auto": {"type": "boolean"},
    "widget_preview": WIDGET_PREVIEW,
    "preview": {"anyOf": [PREVIEW, {**DESIGN, "properties": {
        **DESIGN["properties"], "link_label": {"type": "string", "maxLength": 60},
    }}]},
    "revise_preview": {"type": "boolean"},
}}


def _workspace(data):
    workspace = data.get("workspace")
    if workspace is None:
        return None
    Draft202012Validator(WORKSPACE_SCHEMA).validate(workspace)
    if (workspace.get("ui_checks") or workspace.get("ui_auto")) and (
        not workspace.get("ui_editor") or not workspace.get("ui_checks") or not data.get("request_id")
    ):
        raise ValueError("UI checks need a local resumable chat request")
    if "widget_preview" in workspace and (not workspace.get("ui_editor") or not any(
        change.get("block", {}).get("type") == "widget" for change in workspace["widget_preview"]["changes"]
    )):
        raise ValueError("No widget in the open preview")
    preview = workspace.get("preview")
    if workspace.get("revise_preview") and not preview:
        raise ValueError("No preview to revise")
    if preview and (preview["url"] or preview["type"] == "site_preview"):
        public_url(preview["url"])
    return workspace


def _tool_reference(query):
    params = parse_qs(query)
    tool_id, = params.get("id", ())
    raw_version, = params.get("version", ())
    version = int(raw_version)
    if version < 1:
        raise ValueError("Invalid tool version")
    return tool_id, version


def _tool_checks(recorded):
    checks = []
    if not isinstance(recorded, list):
        return checks
    for case in recorded:
        if (not isinstance(case, dict) or not isinstance(case.get("arguments"), dict)
                or not isinstance(case.get("passed"), bool)):
            continue
        values = {field: json.dumps(case[field], ensure_ascii=False, indent=2)
                  for field in ("arguments", "expected", "actual") if field in case}
        values["passed"] = case["passed"]
        if isinstance(case.get("error"), str):
            values["error"] = case["error"]
        checks.append(values)
    return checks


class LocalChatHandler(SimpleHTTPRequestHandler):
    extensions_map = {**SimpleHTTPRequestHandler.extensions_map, ".js": "text/javascript", ".mjs": "text/javascript"}

    def __init__(self, *args, library, requests, manual_tool_lock, restore_lock, assets, ui_buttons,
                 tailscale_host=None, **kwargs):
        self.tailscale_host = tailscale_host
        self.library = library
        self.requests = requests
        self.manual_tool_lock = manual_tool_lock
        self.restore_lock = restore_lock
        self.assets = assets
        self.ui_buttons = ui_buttons
        super().__init__(*args, directory=assets.directory, **kwargs)

    def setup(self):
        super().setup()
        self.connection.settimeout(30)

    def _headers(self, content_type, length=None, *, status=200, cache="no-store"):
        self.send_response(status)
        self.send_header("Content-Type", content_type)
        self.send_header("Cache-Control", cache)
        if length is not None:
            self.send_header("Content-Length", str(length))
        self.end_headers()

    def end_headers(self):
        path, _, query = getattr(self, "path", "").partition("?")
        if path.endswith(STATIC_EXTENSIONS) and "v" not in parse_qs(query):
            self.send_header("Cache-Control", "no-cache")
        super().end_headers()

    def _versioned_asset(self, url):
        revisions = parse_qs(url.query).get("v")
        if not revisions or not url.path.endswith(STATIC_EXTENSIONS):
            return False
        content = self.assets.read(url.path, revisions[0]) if len(revisions) == 1 else None
        if content is None:
            self.send_error(404, "Asset revision is unavailable")
            return True
        self._headers(self.guess_type(url.path), len(content), cache="private, max-age=31536000, immutable")
        if self.command == "GET":
            self.wfile.write(content)
        return True

    def do_HEAD(self):
        if self._check_origin() and not self._versioned_asset(urlsplit(self.path)):
            super().do_HEAD()

    def _check_origin(self):
        loopback = f"{HOST}:{self.server.server_port}"
        host = self.headers.get("Host")
        origin = self.headers.get("Origin")
        if host == loopback and origin in (None, f"http://{loopback}"):
            return True
        if self.tailscale_host and host in (self.tailscale_host, loopback) and origin in (
            None, f"https://{self.tailscale_host}"
        ):
            return True
        self.send_error(403)
        return False

    def _json_response(self, value, *, status=200, indent=None):
        body = json.dumps(value, ensure_ascii=False, indent=indent).encode("utf-8")
        self._headers("application/json; charset=utf-8", len(body), status=status)
        self.wfile.write(body)

    def _open_chat_stream(self):
        self.connection.settimeout(15)
        try:
            self._headers("application/x-ndjson; charset=utf-8")
            return True
        except (ConnectionError, TimeoutError):
            return False

    def _write_chat_frame(self, frame):
        try:
            self.wfile.write(frame)
            return True
        except (ConnectionError, TimeoutError):
            return False

    def _resume_chat(self, query):
        ids = parse_qs(query).get("request_id", ())
        if len(ids) != 1 or not 0 < len(ids[0]) <= 64:
            self.send_error(400, "Invalid request ID")
            return
        request = self.requests.find(ids[0])
        if request is None:
            self._headers("application/json", 0, status=404)
            return
        self._stream_request(request)

    def _stream_request(self, request):
        if self._open_chat_stream():
            for frame in request.replay():
                if not self._write_chat_frame(frame):
                    break

    def _finish_ui_edit(self, request, message, workspace, revision, changes, answer):
        proposal = self.ui_buttons.propose_changes(revision, changes)
        if workspace.get("ui_checks"):
            generate = self.server.generate
            if hasattr(generate, "with_cancellation"):
                generate = generate.with_cancellation(request.cancelled)
            tests = {index: widget_examples(generate, message, change["block"]) for index, change in enumerate(changes)
                     if change.get("block", {}).get("type") == "widget"}
            for number in range(1, UI_RUNTIME_ATTEMPTS + 1):
                widgets = [{"index": index, "block": changes[index]["block"], "tests": cases}
                           for index, cases in tests.items()]
                if not widgets:
                    break
                feedback = request.check_widgets(number, widgets)
                if request.cancelled.is_set():
                    raise GenerationCancelled()
                if feedback is None:
                    raise UIEditRejected("Браузер не завершил проверку виджета. Открой чат и повтори запрос.")
                failure = feedback["failure"]
                if failure is None:
                    break
                if number == UI_RUNTIME_ATTEMPTS:
                    raise UIEditRejected(f"После {number} проверок виджет всё ещё выдаёт ошибку. {failure['reason']}")
                request.publish(b'{"type":"ui_repair"}\n')
                changes = revise_widget(generate, message, changes, failure["index"], "edit", feedback=failure["reason"])
                if request.cancelled.is_set():
                    raise GenerationCancelled()
                proposal = self.ui_buttons.propose_changes(revision, changes)
        if not workspace.get("ui_auto"):
            answer["ui_code_proposal"] = proposal
            return
        if not request.begin_commit():
            raise GenerationCancelled()
        self.ui_buttons.apply(revision, None, proposal["diff"], changes=changes)
        summary = "\n".join(f"- {item}" for item in proposal["summary"])
        answer.update(text=f"Проверил и применил улучшение интерфейса.\n\n{summary}", ui_applied=True)

    def _generate_chat(self, request, message, previous_turn, workspace, *, write=None):
        answer = None
        ui_revision = None

        def validate_ui_changes(changes):
            try:
                self.ui_buttons.propose_changes(ui_revision, changes)
            except RevisionConflict as error:
                raise UIEditRejected(str(error)) from error
            except OSError as error:
                raise UIEditRejected("Не удалось прочитать код интерфейса для проверки.") from error

        try:
            if workspace and workspace.pop("ui_editor", False):
                try:
                    state = self.ui_buttons.read()
                except (OSError, ValueError, ValidationError):
                    pass
                else:
                    ui_revision = state["revision"]
                    workspace["ui_revision"] = ui_revision
                    workspace["ui_buttons"] = state["inventory"]
                    workspace["ui_layout"] = state["layout_inventory"]
            with closing(stream_events(message, self.server.generate, self.library, cancel_event=request.cancelled,
                                       previous_turn=previous_turn, workspace=workspace,
                                       validate_ui_changes=validate_ui_changes if ui_revision is not None else None)) as events:
                for event in events:
                    if request.cancelled.is_set():
                        break
                    finished = event["type"] == "answer"
                    if finished:
                        changes = event.pop("ui_button_changes", None)
                        if ui_revision is not None and event.get("appearance_patch"):
                            changes = [{"op": "appearance", "patch": event.pop("appearance_patch")}]
                        if changes is not None:
                            try:
                                self._finish_ui_edit(request, message, workspace or {}, ui_revision, changes, event)
                            except (OSError, ValidationError):
                                event.update(ok=False, text="Не удалось подготовить правку кода интерфейса.")
                            except ValueError as error:
                                event.update(ok=False, text=str(error))
                        draft = event.get("workflow_draft")
                        if draft is not None and len(draft.encode("utf-8")) > MAX_MESSAGE_BYTES:
                            event.pop("workflow_draft")
                        for ref in event.get("tool_refs", ()):
                            arguments = ref.get("arguments_json")
                            if arguments is not None and len(arguments.encode("utf-8")) > MAX_MESSAGE_BYTES:
                                ref.pop("arguments_json")
                    frame = (json.dumps(event, ensure_ascii=False) + "\n").encode("utf-8")
                    if finished:
                        answer = frame
                        break
                    if write is None:
                        request.publish(frame)
                    elif not write(frame):
                        break
        except GenerationCancelled:
            pass
        except Exception as error:
            LOGGER.error("Local chat stream failed (%s)", type(error).__name__)
        finally:
            if answer is None and not request.cancel_requested:
                answer = FAILED_FRAME
            self.requests.finish(request, answer)
        if answer is not None and write is not None:
            write(answer)

    def _find_tool(self, tool_id, version):
        builtin = COMPUTE_TOOLS.get(tool_id)
        if builtin is not None and builtin["version"] == version:
            return builtin
        return Library(self.library.path).find_version(tool_id, version)

    def _tool_details(self, tool_id, version):
        builtin = COMPUTE_TOOLS.get(tool_id)
        tool = builtin if builtin is not None and builtin["version"] == version else None
        versions = []
        if tool is None:
            records = list(Library(self.library.path).iter_versions(tool_id))
            tool = next((record for record in records if record["version"] == version), None)
            versions = sorted({record["version"] for record in records}, reverse=True)
        if tool is None:
            self.send_error(404, "Tool not found")
            return
        detail = {key: tool[key] for key in (*CATALOG_FIELDS, "source", "kind") if key in tool}
        if len(versions) > 1:
            detail["versions"] = versions
        if tool.get("kind") == COMPUTE_WORKFLOW_KIND:
            self._workflow_details(detail)
        checks = _tool_checks(tool.get("checks"))
        if checks:
            detail["checks"] = checks
        example = next((check["arguments"] for check in checks if check["passed"]), None)
        if builtin is tool:
            detail["builtin"] = True
            if example is None:
                example = json.dumps({"a": 2, "b": 3}, indent=2)
        if example is not None:
            detail["example"] = example
        self._json_response(detail)

    def _workflow_details(self, detail):
        try:
            recipe = parse(detail.get("source"))
            Draft202012Validator(WORKFLOW_RECIPE).validate(recipe)
        except (TypeError, ValueError, ValidationError, RecursionError):
            detail["workflow_error"] = "Не удалось прочитать шаги сохранённой цепочки."
            return
        detail["source"] = json.dumps(recipe, ensure_ascii=False, indent=2)
        steps = []
        for step in recipe["steps"]:
            tool_id, version = step["tool_id"], step["version"]
            component = self._find_tool(tool_id, version)
            available = bool(component and component.get("kind") not in WORKFLOW_COMPONENT_EXCLUSIONS
                             and isinstance(component.get("source"), str)
                             and all(isinstance(component.get(field), dict) for field in ("input_schema", "output_schema")))
            steps.append({"tool_id": tool_id, "version": version, "available": available,
                          "name": component["name"] if component else tool_id})
        detail["workflow_steps"] = steps

    def _run_tool(self, tool_id, version, arguments):
        tool = self._find_tool(tool_id, version)
        if tool is None:
            self._json_response({"error": "Версия инструмента недоступна."}, status=404)
            return
        if (tool.get("kind") in ("web_workflow", "builtin_web") or not isinstance(tool.get("source"), str)
                or any(not isinstance(tool.get(field), dict) for field in ("input_schema", "output_schema"))):
            self._json_response({"error": "Для этого инструмента ручной запуск недоступен."}, status=422)
            return
        def execute(pool):
            library = Library(self.library.path) if tool.get("kind") == COMPUTE_WORKFLOW_KIND else None
            return execute_computation(tool, arguments, library, pool)

        self._local_computation(execute, indent=2)

    def _save_workflow(self, name, draft):
        def save(pool):
            tool = save_computation_workflow(name, draft, Library(self.library.path), pool)
            return {field: tool[field] for field in PUBLIC_INFO_FIELDS}

        self._local_computation(save, status=201)

    def _local_computation(self, execute, *, status=200, indent=None):
        if not self.manual_tool_lock.acquire(blocking=False):
            self._json_response({"error": "Другой инструмент ещё выполняется. Попробуй ещё раз."}, status=409)
            return
        try:
            with Monty(max_processes=1, request_timeout=5) as pool:
                result = execute(pool)
        except TOOL_ERRORS as error:
            detail = error.message if isinstance(error, ValidationError) else str(error)
            self._json_response({"error": detail[:300]}, status=422)
        except (MontyError, OSError, sqlite3.Error):
            self._json_response({"error": "Среда выполнения инструмента недоступна."}, status=503)
        else:
            self._json_response(result, status=status, indent=indent)
        finally:
            self.manual_tool_lock.release()

    def _backup_tools(self):
        with TemporaryDirectory(prefix="evomind-tools-") as directory:
            snapshot = Path(directory) / DB_FILE
            try:
                copy_database(self.library.path, snapshot)
            except (sqlite3.Error, OSError):
                self._json_response({"error": "Не удалось создать копию библиотеки."}, status=503)
                return
            filename = f"evomind-tools-{datetime.now():%Y%m%d-%H%M%S}.sqlite"
            with snapshot.open("rb") as contents:
                self.send_response(200)
                self.send_header("Content-Type", "application/vnd.sqlite3")
                self.send_header("Content-Disposition", f'attachment; filename="{filename}"')
                self.send_header("Cache-Control", "no-store")
                self.send_header("Content-Length", str(snapshot.stat().st_size))
                self.end_headers()
                copyfileobj(contents, self.wfile)

    def _restore_tools(self):
        if self.headers.get_content_type() != "application/vnd.sqlite3":
            self._json_response({"error": "Выбери резервную копию SQLite."}, status=415)
            return
        try:
            size = int(self.headers.get("Content-Length", "0"))
        except ValueError:
            size = 0
        if not 0 < size <= MAX_LIBRARY_BACKUP_BYTES:
            self._json_response({"error": "Размер файла резервной копии должен быть от 1 байта до 64 МБ."}, status=413)
            return
        if not self.restore_lock.acquire(blocking=False):
            self._json_response({"error": "Другая копия уже загружается."}, status=409)
            return
        try:
            contents = self.rfile.read(size)
            if len(contents) != size or not contents.startswith(b"SQLite format 3\0"):
                raise ValueError("Выбранный файл не является резервной копией SQLite.")
            with TemporaryDirectory(prefix="evomind-restore-") as directory:
                backup = Path(directory) / DB_FILE
                backup.write_bytes(contents)
                counts = restore_library(self.library.path, backup)
        except ValueError as error:
            self._json_response({"error": str(error)[:300]}, status=400)
        except (sqlite3.Error, OSError):
            self._json_response({"error": "Локальная библиотека недоступна для восстановления."}, status=503)
        else:
            self._json_response(counts)
        finally:
            self.restore_lock.release()

    def do_GET(self):
        if not self._check_origin():
            return
        url = urlsplit(self.path)
        if self._versioned_asset(url):
            return
        path = url.path
        if path in ("/", "/index.html"):
            metadata = LOCAL_METADATA + TOOLS_ONLY_METADATA if self.server.tools_only else LOCAL_METADATA
            html = self.assets.index(metadata)
            self._headers("text/html; charset=utf-8", len(html))
            self.wfile.write(html)
        elif path == "/api/chat/resume":
            self._resume_chat(url.query)
        elif path == "/api/ui-buttons":
            try:
                self._json_response(self.ui_buttons.read())
            except (OSError, ValueError, ValidationError):
                self._json_response({"error": "Не удалось прочитать код добавленных кнопок."}, status=500)
        elif path == "/api/tools":
            params = parse_qs(url.query)
            cards, unreadable = read_tool_inventory(self.library.path)
            if params.get("include") == ["builtin"]:
                summary = ({key: tool[key] for key in PUBLIC_INFO_FIELDS} for tool in COMPUTE_TOOLS.values())
                cards.extend({**card, "builtin": True} for card in summary)
            payload = {"tools": cards, "unreadable": unreadable} if params.get("diagnostics") == ["1"] else cards
            self._json_response(payload)
        elif path == "/api/tools/backup":
            try:
                self._backup_tools()
            except (BrokenPipeError, ConnectionResetError, ConnectionAbortedError):
                pass
        elif path == "/api/tool":
            try:
                tool_id, version = _tool_reference(url.query)
            except ValueError:
                self.send_error(400, "Invalid tool ID or version")
                return
            self._tool_details(tool_id, version)
        else:
            super().do_GET()

    def do_POST(self):
        if not self._check_origin():
            return
        url = urlsplit(self.path)
        if url.path == "/api/tools/restore":
            try:
                self._restore_tools()
            except (BrokenPipeError, ConnectionResetError, ConnectionAbortedError):
                pass
            return
        manual = url.path == "/api/tool/run"
        save_workflow = url.path == "/api/workflow"
        edit_ui = url.path in ("/api/ui-buttons/preview", "/api/ui-buttons/apply", "/api/ui-buttons/undo")
        if not (manual or save_workflow or edit_ui) and self.path not in ("/api/chat", "/api/cancel", "/api/chat/ui-check"):
            self.send_error(404)
            return
        if self.headers.get_content_type() != "application/json":
            self.send_error(415)
            return
        chat = url.path == "/api/chat"
        try:
            size = int(self.headers.get("Content-Length", "0"))
            if not 0 < size <= (4 * 1024 * 1024 if edit_ui else 1024 * 1024 if chat else MAX_MESSAGE_BYTES):
                raise ValueError
            body = self.rfile.read(size)
            if len(body) != size:
                raise ValueError
            data = parse(body) if manual or save_workflow else json.loads(body)
            if not isinstance(data, dict):
                raise ValueError
            if chat and size > MAX_MESSAGE_BYTES:
                workspace = data.get("workspace")
                if not isinstance(workspace, dict) or "widget_preview" not in workspace:
                    raise ValueError
                rest = {**data, "workspace": {key: val for key, val in workspace.items() if key != "widget_preview"}}
                if len(json.dumps(rest, ensure_ascii=False).encode("utf-8")) > MAX_MESSAGE_BYTES:
                    raise ValueError
            if manual:
                tool_id, version = _tool_reference(url.query)
            if save_workflow:
                name, = parse_qs(url.query).get("name", ())
            request_id = data.get("request_id")
            if (not (manual or save_workflow) and request_id is not None
                    and (not isinstance(request_id, str) or not 0 < len(request_id) <= 64)):
                raise ValueError
        except (ValueError, RecursionError):
            if manual:
                self._json_response({"error": "Проверь версию инструмента и аргументы JSON."}, status=400)
            elif save_workflow:
                self._json_response({"error": "Проверь название и данные цепочки."}, status=400)
            elif chat:
                self._json_response({"error": "Не удалось прочитать сообщение."}, status=400)
            else:
                self.send_error(400, "Invalid request")
            return
        if manual:
            self._run_tool(tool_id, version, data)
            return
        if save_workflow:
            self._save_workflow(name, data)
            return
        if edit_ui:
            self._edit_ui_buttons(data, operation=url.path.rsplit("/", 1)[-1])
            return
        if self.path == "/api/cancel":
            if request_id is None:
                self.send_error(400, "Missing request ID")
                return
            self._headers("application/json", 0, status=202 if self.requests.cancel(request_id) else 404)
            return
        if self.path == "/api/chat/ui-check":
            failure = data.get("failure")
            number = data.get("number")
            if (data.keys() != {"request_id", "number", "failure"} or request_id is None or type(number) is not int or
                not 1 <= number <= UI_RUNTIME_ATTEMPTS or (failure is not None and (
                    not isinstance(failure, dict) or failure.keys() != {"index", "reason"} or
                    type(failure["index"]) is not int or not isinstance(failure["reason"], str) or
                    not 0 < len(failure["reason"]) <= 500))):
                self.send_error(400, "Invalid UI check")
                return
            request = self.requests.find(request_id)
            accepted = request is not None and request.report_ui_check(number, failure)
            self._headers("application/json", 0, status=202 if accepted else 409)
            return
        message = data.get("message")
        if not isinstance(message, str) or not message.strip():
            self._json_response({"error": "Напиши сообщение для EvoMind."}, status=400)
            return
        try:
            previous_turn = _previous_turn(data)
            workspace = _workspace(data)
        except (ValueError, ValidationError, RecursionError):
            self._json_response({"error": "Не удалось прочитать контекст запроса."}, status=400)
            return
        request, model_stopping = self.requests.begin(request_id)
        if request is None:
            if model_stopping:
                self._json_response({"code": "model_stopping",
                                     "error": "Модель ещё завершает отменённый запрос. Попробуй снова чуть позже."}, status=409)
            else:
                self._json_response({"error": "EvoMind уже обрабатывает запрос."}, status=409)
            return
        message = message.strip()
        if request_id is not None:
            worker = Thread(target=self._generate_chat, args=(request, message, previous_turn, workspace),
                            daemon=True, name="evomind-local-request")
            try:
                worker.start()
            except RuntimeError:
                self.requests.finish(request, FAILED_FRAME)
            self._stream_request(request)
        elif self._open_chat_stream():
            self._generate_chat(request, message, previous_turn, workspace, write=self._write_chat_frame)
        else:
            self.requests.finish(request)


    def _edit_ui_buttons(self, data, *, operation):
        required = {"revision"}
        if operation == "apply":
            required = {"revision", "diff", "changes" if "changes" in data else "button"}
        elif operation == "preview":
            required = {"revision", "changes"}
        revision = data.get("revision")
        if data.keys() != required or not isinstance(revision, str) or len(revision) != 64:
            self._json_response({"error": "Нужна корректная версия правки."}, status=400)
            return
        try:
            if operation == "preview":
                state = self.ui_buttons.propose_changes(revision, data["changes"])
            elif operation == "apply":
                state = self.ui_buttons.apply(revision, data.get("button"), data["diff"], changes=data.get("changes"))
            else:
                state = self.ui_buttons.undo(revision)
        except RevisionConflict as error:
            self._json_response({"error": str(error)}, status=409)
        except ValidationError:
            self._json_response({"error": "Проверь операцию и параметры элемента интерфейса."}, status=400)
        except ValueError as error:
            self._json_response({"error": str(error)}, status=400)
        except OSError:
            self._json_response({"error": "Не удалось записать правку кода интерфейса."}, status=500)
        else:
            self._json_response(state)


def tailscale_hostname(value):
    host = value.lower().removesuffix(".")
    label = r"[a-z0-9](?:[a-z0-9-]{0,61}[a-z0-9])?"
    if len(host) > 253 or not re.fullmatch(rf"{label}\.{label}\.ts\.net", host):
        raise argparse.ArgumentTypeError("Нужно полное DNS-имя этого ПК из Tailscale, например pc.example.ts.net")
    return host


class LocalHTTPServer(ThreadingHTTPServer):
    def server_bind(self):
        if os.name == "nt":
            # Windows permits simultaneous binds to the same port with SO_REUSEADDR.
            self.allow_reuse_address = False
            self.socket.setsockopt(socket.SOL_SOCKET, socket.SO_EXCLUSIVEADDRUSE, 1)
        super().server_bind()


def _tools_only_model(_messages, _schema):
    raise ModelResponseError("Для этого запроса нужна Qwen. Запусти EvoMind в обычном режиме.")


_tools_only_model.tools_only = True


def create_server(generate, library, port=PORT, *, ui_directory=None, tailscale_host=None, tools_only=False):
    handler = partial(LocalChatHandler, library=library, requests=LocalChatRequests(),
                      tailscale_host=tailscale_host,
                      manual_tool_lock=Lock(), restore_lock=Lock(), assets=LocalWebAssets(WEB),
                      ui_buttons=LocalUIButtons(WEB if ui_directory is None else ui_directory))
    server = LocalHTTPServer((HOST, port), handler)
    server.generate = _tools_only_model if tools_only else generate
    server.tools_only = tools_only
    return server


def load_library(directory, adapter):
    directory.mkdir(parents=True, exist_ok=True)
    library = SpaceLibrary(directory / DB_FILE)
    if not library.path.exists() and any((adapter / name).is_file() for name in (DB_FILE, EXPORT_FILE)):
        try:
            return SpaceLibrary.load(directory, adapter)
        except FileNotFoundError:
            pass
    Library(library.path)
    return library


def active_local_adapter(model_dir, explicit=None):
    if explicit is not None:
        return explicit.expanduser().resolve()
    marker = model_dir / "active-adapter.txt"
    if not marker.is_file():
        return model_dir
    selection = marker.read_text(encoding="utf-8").strip()
    if not selection:
        raise ValueError(f"Укажи папку адаптера в {marker}.")
    return (model_dir / Path(selection).expanduser()).resolve()


def local_weight_index(directory, *, adapter=None):
    adapter = directory if adapter is None else adapter
    missing = [name for name in MODEL_FILES if not (directory / name).is_file()]
    if missing:
        raise ValueError(f"В папке {directory} не хватает файлов: {', '.join(missing)}")
    missing = [name for name in ADAPTER_FILES if not (adapter / name).is_file()]
    if missing:
        raise ValueError(f"В папке адаптера {adapter} не хватает файлов: {', '.join(missing)}")
    try:
        index = json.loads((directory / MODEL_INDEX).read_text(encoding="utf-8"))
        filenames = set(index["weight_map"].values())
        if not filenames or not isinstance(index["metadata"], dict):
            raise ValueError
        if any(Path(name).name != name or not name.endswith(".safetensors") for name in filenames):
            raise ValueError
    except (AttributeError, KeyError, TypeError, ValueError) as error:
        raise ValueError(f"Файл {directory / MODEL_INDEX} повреждён. Скачай его заново.") from error
    missing = [name for name in sorted(filenames) if not (directory / name).is_file()]
    if missing:
        raise ValueError(f"В папке {directory} не хватает частей Qwen3-8B: {', '.join(missing)}")
    index["weight_map"] = {key: str(directory / name) for key, name in index["weight_map"].items()}
    return index


def write_base_files(model_dir, base_path, index):
    # Transformers detects adapter_config.json automatically. Give it a base-only index
    # with paths to the original shards so the base and adapter can share one folder.
    copyfile(model_dir / "config.json", base_path / "config.json")
    if (model_dir / "generation_config.json").is_file():
        copyfile(model_dir / "generation_config.json", base_path / "generation_config.json")
    (base_path / MODEL_INDEX).write_text(json.dumps(index), encoding="utf-8")


def load_local_qwen(model_dir, index, *, adapter=None):
    from deploy.zerogpu.space_model import load_qwen

    with ExitStack() as stack:
        base_path = Path(stack.enter_context(TemporaryDirectory(prefix="evomind_qwen_")))
        write_base_files(model_dir, base_path, index)
        if os.name == "nt":
            from unittest.mock import patch

            from safetensors import safe_open

            # Transformers 4.57 uses memory mapping by default, which can crash on Windows.
            read_tensor_file = partial(safe_open, backend="pread")
            stack.enter_context(patch("transformers.modeling_utils.safe_open", read_tensor_file))
            stack.enter_context(patch("safetensors.torch.safe_open", read_tensor_file))
        return load_qwen(adapter or model_dir, base_path=base_path, tokenizer_path=model_dir)


def check_generation(generate):
    schema = {"type": "object", "properties": {"ok": {"type": "boolean"}},
              "required": ["ok"], "additionalProperties": False}
    messages = [{"role": "user", "content": 'Set "ok" to true.'}]
    for run in (generate, generate.without_adapter):
        result = json.loads(run(messages, schema))
        if result != {"ok": True}:
            raise RuntimeError(f"Некорректный результат проверки модели: {result}")


def load_generator(model_dir, index, adapter):
    import torch

    if not torch.cuda.is_available():
        raise SystemExit("CUDA недоступна. Проверь драйвер NVIDIA и установку PyTorch с CUDA.")

    device = torch.cuda.get_device_properties(0)
    print(f"GPU: {device.name} ({device.total_memory / 2**30:.1f} GiB)", flush=True)
    if os.name == "nt":
        # The Windows logits processor uses the CPU mask and does not need TVM's optional CUDA build.
        os.environ.setdefault("TVM_FFI_DISABLE_TORCH_C_DLPACK", "1")

    from xgrammar.contrib.hf import LogitsProcessor

    from evomind.generation import StructuredQwen

    class WindowsLogitsProcessor(LogitsProcessor):
        def __call__(self, input_ids, scores):
            # The Windows GPU still runs Qwen. Only the grammar mask uses the CPU backend.
            return super().__call__(input_ids, scores.cpu()).to(scores.device)

    print(f"Загружаю Qwen3-8B из {model_dir}\nАдаптер {adapter}", flush=True)
    processor = WindowsLogitsProcessor if os.name == "nt" else LogitsProcessor
    try:
        model, tokenizer = load_local_qwen(model_dir, index, adapter=adapter)
        return StructuredQwen(model, tokenizer, logits_processor=processor, adapted_decisions=adapter != model_dir)
    except torch.cuda.OutOfMemoryError as error:
        raise SystemExit("Не хватило видеопамяти для Qwen3-8B. Закрой приложения, использующие GPU, "
                         "и запусти EvoMind снова.") from error
    except OSError as error:
        if os.name == "nt" and (getattr(error, "winerror", None) == 1455 or "os error 1455" in str(error)):
            raise SystemExit("Windows не хватило доступной памяти и файла подкачки при загрузке Qwen3-8B (1455). "
                             "Закрой приложения, которые занимают много памяти, и запусти EvoMind снова.") from error
        raise


def main():
    parser = argparse.ArgumentParser(description="Локальный EvoMind")
    mode = parser.add_mutually_exclusive_group()
    mode.add_argument("--check", action="store_true", help="проверить генерацию на GPU и завершиться")
    mode.add_argument("--tools-only", action="store_true", help="открыть формулы и библиотеку без модели и CUDA")
    parser.add_argument("--no-browser", action="store_true", help="запустить без открытия браузера")
    parser.add_argument("--port", type=int, default=PORT, help="порт локального чата")
    parser.add_argument("--adapter-dir", type=Path, help="папка адаптера для выбора цели и планирования")
    parser.add_argument("--tailscale-host", type=tailscale_hostname, help="DNS-имя ПК для доступа через Tailscale Serve")
    args = parser.parse_args()
    if not 0 <= args.port <= 65535:
        parser.error("Порт должен быть числом от 0 до 65535.")

    model_dir = Path(os.getenv("EVOMIND_MODEL_DIR") or ROOT / "models").expanduser().resolve()
    if not args.tools_only:
        try:
            adapter = active_local_adapter(model_dir, args.adapter_dir)
            index = local_weight_index(model_dir, adapter=adapter)
        except (OSError, ValueError) as error:
            parser.exit(1, f"{error}\n")

    if args.check:
        import torch

        generate = load_generator(model_dir, index, adapter)
        check_generation(generate)
        print(f"Проверка пройдена. Пиковая память PyTorch: {torch.cuda.max_memory_allocated() / 2**30:.2f} GiB")
        return

    local_data = Path(os.getenv("LOCALAPPDATA") or Path.home() / ".local" / "share")
    library = load_library(Path(os.getenv("EVOMIND_LOCAL_DIR") or local_data / "EvoMind" / "local"), model_dir)
    try:
        server = create_server(None, library, args.port, tailscale_host=args.tailscale_host, tools_only=args.tools_only)
    except OSError as error:
        parser.exit(1, f"Не удалось открыть порт {args.port} ({error}). "
                    "Если EvoMind уже запущен, открой его в браузере или укажи другой --port.\n")
    with server, ExitStack() as stack:
        if args.tools_only:
            print("Режим без модели. Доступны числовые формулы и готовые инструменты.", flush=True)
        else:
            server.generate = load_generator(model_dir, index, adapter)
            try:
                stack.enter_context(public_chat(server.server_port))
            except (OSError, ValueError) as error:
                print(f"Публичный чат недоступен: {error}", flush=True)
        url = f"http://{HOST}:{server.server_port}/"
        print(f"EvoMind открыт по адресу {url}\nОстановка: Ctrl+C", flush=True)
        if not args.no_browser:
            webbrowser.open(url)
        try:
            server.serve_forever()
        except KeyboardInterrupt:
            pass


if __name__ == "__main__":
    main()
