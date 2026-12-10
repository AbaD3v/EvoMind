import hashlib
import hmac
import json
import re
import secrets
from collections import OrderedDict
from http.client import HTTPConnection, HTTPException
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from threading import Condition, Event
from time import monotonic
from urllib.parse import parse_qs, urlencode, urlsplit

SITE = "https://evomind-two.vercel.app"
GET_ROUTES = {"/api/tools": {"include", "diagnostics"}, "/api/tool": {"id", "version"}, "/api/ui-buttons": set()}
POST_ROUTES = {"/api/tool/run": {"id", "version"}, "/api/workflow": {"name"},
               "/api/ui-buttons/preview": set(), "/api/ui-buttons/apply": set(), "/api/ui-buttons/undo": set()}


def encode(value):
    return json.dumps(value, ensure_ascii=False, separators=(",", ":")).encode()


def chat_input(data):
    if not isinstance(data, dict) or not isinstance(data.get("message"), str) or not 0 < len(data["message"].strip()) <= 6000:
        raise ValueError
    payload = {key: data[key] for key in ("message", "previous_turn", "workspace") if key in data}
    # Older open tabs submitted question/answer pairs without a workspace.
    if "previous_turn" not in payload and data.get("history"):
        history = data["history"]
        if not isinstance(history, list) or len(history) > 4:
            raise ValueError
        turns = []
        for index, turn in enumerate(history, start=1):
            if not isinstance(turn, dict) or any(not isinstance(turn.get(k), str) for k in ("question", "answer")):
                raise ValueError
            turns.append({"turn": index, **{k: turn[k][:600] for k in ("question", "answer")}})
        payload["previous_turn"] = {**turns[-1], "earlier": turns[:-1]}
    return payload


class GuestQueue:
    def __init__(self, local_port):
        self.local_port = local_port
        self.jobs = OrderedDict()
        self.changed = Condition()
        self.stopped = Event()

    def submit(self, payload):
        with self.changed:
            for key in list(self.jobs):
                if self.jobs[key].get("expires", float("inf")) < monotonic():
                    del self.jobs[key]
            if sum(job["state"] in ("queued", "running") for job in self.jobs.values()) >= 4:
                return None
            ticket = secrets.token_urlsafe(24)
            self.jobs[ticket] = {"state": "queued", "payload": payload, "events": []}
            while len(self.jobs) > 32:
                self.jobs.popitem(last=False)
            self.changed.notify()
            return ticket

    def read(self, ticket, cursor):
        with self.changed:
            job = self.jobs.get(ticket)
            if not job or job.get("expires", float("inf")) <= monotonic():
                return None
            frames = job["events"]
            if cursor is None:
                return {"state": job["state"], **({"text": frames[-1]["text"]} if job["state"] in ("done", "error") else {})}
            if cursor > len(frames):
                raise ValueError
            batch = frames[cursor:cursor + 128]
            end = cursor + len(batch)
            state = job["state"] if end == len(frames) else "running"
            result = {"state": state, "events": batch, "cursor": end}
            # Support clients that predate progress events.
            if state in ("done", "error"):
                result["text"] = frames[-1]["text"]
            return result

    def execute(self, job):
        body = encode(job["payload"])
        deadline = monotonic() + 600
        while not self.stopped.is_set():
            conn = HTTPConnection("127.0.0.1", self.local_port, timeout=300)
            try:
                conn.request("POST", "/api/chat", body, {"Content-Type": "application/json"})
                response = conn.getresponse()
                if response.status == 409 and monotonic() < deadline:
                    self.stopped.wait(0.5)
                    continue
                if response.status != 200:
                    raise ValueError(f"agent HTTP {response.status}")
                with self.changed:
                    job["state"] = "running"
                for line in response:
                    event = json.loads(line)
                    with self.changed:
                        job["events"].append(event)
                        if event["type"] == "answer":
                            job.update(state="done" if event["ok"] else "error", expires=monotonic() + 300)
                            return
                raise ValueError("agent stream closed before its answer")
            finally:
                conn.close()

    def run(self):
        while not self.stopped.is_set():
            with self.changed:
                picked = next((job for job in self.jobs.values() if job["state"] == "queued"), None)
                if picked is None:
                    self.changed.wait(timeout=1)
                    continue
            try:
                self.execute(picked)
            except (OSError, HTTPException, ValueError, KeyError) as error:
                print(f"Guest agent: {type(error).__name__}: {str(error)[:100]}", flush=True)
                with self.changed:
                    picked["events"].append({"type": "answer", "ok": False, "text": "Не удалось завершить запрос к EvoMind."})
                    picked.update(state="error", expires=monotonic() + 300)
            finally:
                with self.changed:
                    picked.pop("payload", None)


class GuestHandler(BaseHTTPRequestHandler):
    def setup(self):
        super().setup()
        self.connection.settimeout(15)

    def log_message(self, *args):
        pass

    def reply(self, status, data=None):
        body = encode(data) if data is not None else b""
        self.send_response(status)
        if self.headers.get("Origin") == SITE:
            self.send_header("Access-Control-Allow-Origin", SITE)
        self.send_header("Access-Control-Allow-Methods", "GET, POST")
        self.send_header("Access-Control-Allow-Headers", "Content-Type")
        self.send_header("Cache-Control", "no-store")
        self.send_header("Content-Type", "application/json; charset=utf-8")
        self.send_header("Content-Length", str(len(body)))
        self.end_headers()
        self.wfile.write(body)

    def body(self, limit):
        size = int(self.headers.get("Content-Length", "0"))
        if not 0 < size <= limit or self.headers.get_content_type() != "application/json":
            raise ValueError
        return json.loads(self.rfile.read(size))

    def proof(self, action, revision, diff=""):
        return hmac.new(self.server.review_key, encode([action, revision, diff]), hashlib.sha256).hexdigest()

    def workspace(self, url, routes):
        fields = routes.get(url.path)
        if fields is None:
            return self.reply(404)
        params = parse_qs(url.query, keep_blank_values=True, max_num_fields=8)
        if params.keys() - fields or any(len(values) != 1 for values in params.values()):
            return self.reply(400)
        path = url.path + ("?" + urlencode(params, doseq=True) if params else "")
        data = self.body(4 * 1024 * 1024) if self.command == "POST" else None
        if url.path in ("/api/ui-buttons/apply", "/api/ui-buttons/undo"):
            action = url.path.rsplit("/", 1)[1]
            if not isinstance(data, dict):
                raise ValueError
            token = data.pop("confirmation", None)
            expected = self.proof(action, data.get("revision"), data.get("diff", ""))
            if not isinstance(token, str) or not re.fullmatch("[0-9a-f]{64}", token) or not hmac.compare_digest(token, expected):
                return self.reply(403, {"error": "Открой предпросмотр этой правки перед подтверждением."})
        conn = HTTPConnection("127.0.0.1", self.server.jobs.local_port, timeout=20)
        try:
            conn.request(self.command, path, encode(data) if data is not None else None, {"Content-Type": "application/json"})
            response = conn.getresponse()
            result = json.load(response) if "application/json" in response.getheader("Content-Type", "") else None
            if response.status == 200 and url.path == "/api/ui-buttons/preview":
                result["confirmation"] = self.proof("apply", result["revision"], result["diff"])
            if response.status == 200 and url.path == "/api/ui-buttons/apply":
                result["undo_confirmation"] = self.proof("undo", result["revision"])
            self.reply(response.status, result)
        finally:
            conn.close()

    def do_OPTIONS(self):
        self.reply(204 if self.headers.get("Origin") == SITE else 403)

    def do_POST(self):
        if self.headers.get("Origin") != SITE:
            return self.reply(403)
        try:
            if self.path != "/chat":
                return self.workspace(urlsplit(self.path), POST_ROUTES)
            ticket = self.server.jobs.submit(chat_input(self.body(1024 * 1024)))
            self.reply(202, {"ticket": ticket}) if ticket else self.reply(429)
        except (ValueError, RecursionError):
            self.reply(400)
        except (OSError, HTTPException):
            self.reply(503)

    def do_GET(self):
        if self.path == "/health":
            return self.reply(200, {"service": "evomind-guest"})
        if self.headers.get("Origin") != SITE:
            return self.reply(403)
        try:
            match = re.fullmatch(r"/chat/([A-Za-z0-9_-]{32})(?:\?cursor=([0-9]{1,8}))?", self.path)
            if not match:
                return self.workspace(urlsplit(self.path), GET_ROUTES)
            state = self.server.jobs.read(match[1], int(match[2]) if match[2] else None)
            self.reply(200, state) if state else self.reply(404)
        except (ValueError, RecursionError):
            self.reply(400)
        except (OSError, HTTPException):
            self.reply(503)


def guest_server(local_port):
    server = ThreadingHTTPServer(("127.0.0.1", 0), GuestHandler)
    server.jobs = GuestQueue(local_port)
    server.review_key = secrets.token_bytes(32)
    return server
