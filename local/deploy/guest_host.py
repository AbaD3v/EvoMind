import json
import os
import re
import subprocess
from contextlib import contextmanager
from pathlib import Path
from threading import Event, Thread
from urllib.request import Request, urlopen

from deploy.guest_chat import SITE, guest_server


def publish_address(program, key, port, stop):
    while not stop.is_set():
        origin = []
        ready = Event()
        def capture(pipe):
            with pipe:
                for line in pipe:
                    match = re.search(r"https://[a-z0-9-]+\.trycloudflare\.com(?=\s|\|)", line)
                    if match:
                        origin[:] = [match[0]]
                    if origin and "Registered tunnel connection" in line:
                        ready.set()
        process = subprocess.Popen([str(program), "tunnel", "--no-autoupdate", "--url", f"http://127.0.0.1:{port}"],
                                   stdout=subprocess.PIPE, stderr=subprocess.STDOUT, text=True, errors="replace")
        reader = Thread(target=capture, args=(process.stdout,), daemon=True)
        reader.start()
        try:
            for _ in range(60):
                if ready.wait(1) or stop.is_set() or process.poll() is not None:
                    break
            announced = False
            while ready.is_set() and not stop.is_set() and process.poll() is None:
                data = json.dumps({"origin": origin[0]}).encode()
                request = Request(SITE + "/api/home", data=data, headers={
                    "Authorization": "Bearer " + key.hex(), "Content-Type": "application/json"})
                try:
                    with urlopen(request, timeout=12) as reply:
                        if reply.status != 204:
                            raise OSError("Ответ сайта не подтвердил адрес")
                    if not announced:
                        print("Гостевой чат подключён к " + SITE, flush=True)
                        announced = True
                    delay = 45
                except OSError as error:
                    print(f"Гостевой чат: регистрация временно недоступна ({type(error).__name__})", flush=True)
                    delay = 8
                for _ in range(delay):
                    if stop.wait(1) or process.poll() is not None:
                        break
        finally:
            if process.poll() is None:
                process.terminate()
            process.wait()
            reader.join(timeout=3)
        stop.wait(4)


@contextmanager
def public_chat(generate, requests):
    folder = Path(os.getenv("LOCALAPPDATA") or Path.home() / ".local/share") / "EvoMind/guest-host"
    key_path = folder / "host.key"
    if not key_path.is_file() or os.getenv("EVOMIND_PUBLIC_CHAT") == "0":
        yield
        return
    program = folder / "cloudflared.exe"
    key = key_path.read_bytes()
    if not program.is_file() or len(key) != 32:
        raise ValueError("Проверь cloudflared.exe и host.key в " + str(folder))
    with guest_server(generate, requests) as server:
        stop = server.jobs.stopped
        serving = Thread(target=server.serve_forever, daemon=True)
        worker = Thread(target=server.jobs.run, daemon=True)
        publisher = Thread(target=publish_address, args=(program, key, server.server_port, stop), daemon=True)
        serving.start()
        worker.start()
        publisher.start()
        try:
            yield
        finally:
            stop.set()
            server.shutdown()
            serving.join()
            worker.join(timeout=5)
            publisher.join(timeout=16)
