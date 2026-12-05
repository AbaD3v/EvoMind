import json
import re
import secrets
from collections import OrderedDict
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from threading import Condition, Event, Thread
from time import monotonic

SITE = "https://evomind-two.vercel.app"
ANSWER = {"type": "object", "properties": {"text": {"type": "string"}}, "required": ["text"],
          "additionalProperties": False}


def conversation(data):
    if not isinstance(data, dict):
        raise ValueError
    message = data.get("message")
    history = data.get("history", [])
    if not isinstance(message, str) or not 0 < len(message.strip()) <= 6000:
        raise ValueError
    if not isinstance(history, list) or len(history) > 4:
        raise ValueError
    messages = [{"role": "system", "content": "Ты EvoMind, дружелюбный ИИ-собеседник. Ответь на языке пользователя. "
                 "В гостевом чате доступны только сообщения этой беседы. Верни свой ответ в поле text."}]
    for turn in history:
        if not isinstance(turn, dict) or any(not isinstance(turn.get(k), str) or len(turn[k]) > 1200
                                             for k in ("question", "answer")):
            raise ValueError
        messages.extend([{"role": "user", "content": turn["question"]}, {"role": "assistant", "content": turn["answer"]}])
    return [*messages, {"role": "user", "content": message.strip()}]


class GuestQueue:
    def __init__(self, generate, requests):
        self.generate, self.requests = generate, requests
        self.jobs = OrderedDict()
        self.changed = Condition()
        self.stopped = Event()

    def submit(self, messages):
        with self.changed:
            now = monotonic()
            for key in list(self.jobs):
                if self.jobs[key].get("expires", float("inf")) < now:
                    del self.jobs[key]
            if sum(job["state"] in ("queued", "running") for job in self.jobs.values()) >= 4:
                return None
            ticket = secrets.token_urlsafe(24)
            self.jobs[ticket] = {"state": "queued", "messages": messages}
            while len(self.jobs) > 128:
                self.jobs.popitem(last=False)
            self.changed.notify()
            return ticket

    def read(self, ticket):
        with self.changed:
            job = self.jobs.get(ticket)
            if job and job.get("expires", float("inf")) > monotonic():
                return {key: job[key] for key in ("state", "text") if key in job}

    def run(self):
        while not self.stopped.is_set():
            with self.changed:
                picked = next((job for job in self.jobs.values() if job["state"] == "queued"), None)
                if picked is None:
                    self.changed.wait(timeout=1)
                    continue
            slot = self.requests.begin(None)
            if slot is None:
                self.stopped.wait(0.25)
                continue
            try:
                with self.changed:
                    picked["state"] = "running"
                    messages = picked.pop("messages")
                model = self.generate.with_budget(120).with_cancellation(self.stopped)
                answer = json.loads(model(messages, ANSWER))["text"]
                if not isinstance(answer, str) or not answer.strip():
                    raise ValueError("Empty answer")
                state = {"state": "done", "text": answer}
            except Exception as error:
                print(f"Guest chat: {type(error).__name__}", flush=True)
                state = {"state": "error", "text": "Модель не завершила ответ. Попробуй ещё раз."}
            finally:
                self.requests.finish(slot)
            with self.changed:
                picked.update(state, expires=monotonic() + 300)


class GuestHandler(BaseHTTPRequestHandler):
    def setup(self):
        super().setup()
        self.connection.settimeout(10)

    def log_message(self, *args):
        pass

    def reply(self, status, data=None):
        body = json.dumps(data, ensure_ascii=False).encode() if data is not None else b""
        self.send_response(status)
        if self.headers.get("Origin") == SITE:
            self.send_header("Access-Control-Allow-Origin", SITE)
        self.send_header("Access-Control-Allow-Methods", "GET, POST")
        self.send_header("Access-Control-Allow-Headers", "Content-Type")
        self.send_header("Access-Control-Max-Age", "600")
        self.send_header("Cache-Control", "no-store")
        self.send_header("Content-Type", "application/json; charset=utf-8")
        self.send_header("Content-Length", str(len(body)))
        self.end_headers()
        self.wfile.write(body)

    def do_OPTIONS(self):
        self.reply(204 if self.headers.get("Origin") == SITE else 403)

    def do_POST(self):
        if self.path != "/chat" or self.headers.get("Origin") != SITE:
            return self.reply(403)
        try:
            size = int(self.headers.get("Content-Length", "0"))
            if not 0 < size <= 65536 or self.headers.get_content_type() != "application/json":
                raise ValueError
            messages = conversation(json.loads(self.rfile.read(size)))
        except (ValueError, RecursionError, OSError):
            return self.reply(400)
        ticket = self.server.jobs.submit(messages)
        self.reply(202, {"ticket": ticket}) if ticket else self.reply(429)

    def do_GET(self):
        if self.path == "/health":
            return self.reply(200, {"service": "evomind-guest"})
        match = re.fullmatch(r"/chat/([A-Za-z0-9_-]{32})", self.path)
        if not match or self.headers.get("Origin") != SITE:
            return self.reply(404)
        state = self.server.jobs.read(match[1])
        self.reply(200, state) if state else self.reply(404)


def guest_server(generate, requests):
    server = ThreadingHTTPServer(("127.0.0.1", 0), GuestHandler)
    server.jobs = GuestQueue(generate, requests)
    return server
