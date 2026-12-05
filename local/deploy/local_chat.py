import json
from collections import deque
from threading import Condition, Event, Lock
from time import monotonic


MAX_REPLAY_BYTES = 1024 * 1024
MAX_COMPLETED_REQUESTS = 4
REPLAY_SECONDS = 300
CANCELLED_FRAME = (json.dumps({"type": "answer", "text": "Запрос остановлен.", "ok": False, "cancelled": True},
                              ensure_ascii=False) + "\n").encode("utf-8")


class LocalChatRequest:
    def __init__(self, request_id):
        self.id = request_id
        self.cancelled = Event()
        self.changed = Condition()
        self.frames = deque()
        self.first_frame = 0
        self.frame_bytes = 0
        self.done = False
        self.cancel_requested = False

    def _append(self, frame):
        if self.id is None:
            return
        while self.frames and self.frame_bytes + len(frame) > MAX_REPLAY_BYTES:
            self.frame_bytes -= len(self.frames.popleft())
            self.first_frame += 1
        self.frames.append(frame)
        self.frame_bytes += len(frame)

    def publish(self, frame):
        if self.id is not None and len(frame) <= MAX_REPLAY_BYTES:
            with self.changed:
                if not self.done:
                    self._append(frame)
                    self.changed.notify_all()

    def finish(self, answer):
        with self.changed:
            if self.done:
                return
            if answer is not None:
                self._append(answer)
            self.done = True
            self.changed.notify_all()

    def cancel(self):
        self.cancel_requested = True
        self.cancelled.set()
        self.finish(CANCELLED_FRAME)

    def replay(self):
        cursor = 0
        while True:
            with self.changed:
                self.changed.wait_for(lambda: self.done or cursor < self.first_frame + len(self.frames))
                cursor = max(cursor, self.first_frame)
                if cursor == self.first_frame + len(self.frames):
                    return
                frame = self.frames[cursor - self.first_frame]
                cursor += 1
            yield frame


class LocalChatRequests:
    def __init__(self):
        self.lock = Lock()
        self.active = None
        self.completed = {}

    def _prune(self):
        now = monotonic()
        while self.completed:
            first = next(iter(self.completed))
            if len(self.completed) <= MAX_COMPLETED_REQUESTS and self.completed[first][0] > now:
                break
            self.completed.pop(first)

    def begin(self, request_id):
        with self.lock:
            self._prune()
            if self.active is not None or request_id in self.completed:
                return None
            self.active = LocalChatRequest(request_id)
            return self.active

    def cancel(self, request_id):
        with self.lock:
            if self.active is None or self.active.id != request_id:
                return False
            # End the response now and keep the model reserved until the worker exits.
            self.active.cancel()
            return True

    def is_cancelling(self):
        with self.lock:
            return self.active is not None and self.active.cancel_requested

    def find(self, request_id):
        with self.lock:
            if self.active is not None and self.active.id == request_id:
                return self.active
            self._prune()
            saved = self.completed.get(request_id)
            return saved[1] if saved is not None else None

    def finish(self, request, answer=None):
        with self.lock:
            if self.active is not request:
                return
            self.active = None
            if request.id is not None:
                self.completed[request.id] = (monotonic() + REPLAY_SECONDS, request)
                self._prune()
            request.finish(answer)
