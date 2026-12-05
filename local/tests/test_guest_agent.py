import ast
import json
import tempfile
import unittest
from pathlib import Path
from threading import Thread
from time import monotonic, sleep
from urllib.error import HTTPError
from urllib.request import Request, urlopen

from deploy.guest_chat import SITE, guest_server
from deploy.zerogpu.space_state import SpaceLibrary
from evomind.agent import Library, generated_python, revise_saved_tool
from pydantic_monty import Monty
from tests.test_local_chat import running_server


class SharedGuestTests(unittest.TestCase):
    def test_guest_agent_workspace_and_review(self):
        with tempfile.TemporaryDirectory() as folder:
            root = Path(folder)
            library = SpaceLibrary(root / "tools.sqlite")
            Library(library.path)
            with running_server(None, library, ui_directory=root) as local, guest_server(int(local.rsplit(":", 1)[1])) as gate:
                worker = Thread(target=gate.jobs.run, daemon=True)
                worker.start()
                server = Thread(target=gate.serve_forever, daemon=True)
                server.start()

                def api(path, payload=None, base=None):
                    base = base or f"http://127.0.0.1:{gate.server_port}"
                    headers = {"Content-Type": "application/json"}
                    if base != local:
                        headers["Origin"] = SITE
                    body = None if payload is None else json.dumps(payload).encode()
                    with urlopen(Request(base + path, body, headers), timeout=10) as response:
                        return json.load(response)

                try:
                    self.assertEqual(api("/api/tools?include=builtin"), api("/api/tools?include=builtin", base=local))
                    with self.assertRaises(HTTPError) as err:
                        api("/api/tools/backup")
                    self.assertEqual(err.exception.code, 404)
                    ticket = api("/chat", {"message": 'Примени инструмент math:add к {"a":2,"b":3}'})["ticket"]
                    cursor, frames = 0, []
                    deadline = monotonic() + 12
                    while monotonic() < deadline:
                        batch = api(f"/chat/{ticket}?cursor={cursor}")
                        frames.extend(batch["events"])
                        cursor = batch["cursor"]
                        if batch["state"] in ("done", "error"):
                            break
                        sleep(0.05)
                    self.assertTrue(frames[-1]["ok"], frames[-1])
                    self.assertEqual(frames[-1]["numeric_result"], "5")
                    self.assertTrue(any(frame.get("tool_name") for frame in frames))
                    self.assertEqual(api(f"/chat/{ticket}")["text"], frames[-1]["text"])
                    state = api("/api/ui-buttons")
                    proposal = {"revision": state["revision"], "changes": [{"op": "appearance", "patch": {"accent": "green"}}]}
                    preview = api("/api/ui-buttons/preview", proposal)
                    apply = {**proposal, "diff": preview["diff"]}
                    with self.assertRaises(HTTPError) as err:
                        api("/api/ui-buttons/apply", apply)
                    self.assertEqual(err.exception.code, 403)
                    self.assertEqual(api("/api/ui-buttons")["revision"], state["revision"])
                    saved = api("/api/ui-buttons/apply", {**apply, "confirmation": preview["confirmation"]})
                    self.assertEqual(api("/api/ui-buttons", base=local)["appearance"]["accent"], "green")
                    with self.assertRaises(HTTPError) as err:
                        api("/api/ui-buttons/apply", {**apply, "confirmation": preview["confirmation"]})
                    self.assertEqual(err.exception.code, 409)
                    api("/api/ui-buttons/undo", {"revision": saved["revision"], "confirmation": saved["undo_confirmation"]})
                    self.assertNotIn("appearance", api("/api/ui-buttons"))
                finally:
                    gate.jobs.stopped.set()
                    gate.shutdown()
                    worker.join(3)
                    server.join(3)

    def test_escaped_python_preserves_string_contents(self):
        program = 'def run(args):\n    return args["text"].split("\\n")'
        for raw in (program, program.replace("\n", r"\n"), json.dumps(program)[1:-1]):
            self.assertEqual(ast.dump(ast.parse(generated_python(raw))), ast.dump(ast.parse(program)))
        invalid = r"def broken(:\n    return 0"
        self.assertEqual(generated_python(invalid), invalid)

    def test_revision_validates_before_commit_and_preserves_old_version(self):
        with tempfile.TemporaryDirectory() as folder, Monty(max_processes=1, request_timeout=5) as pool:
            library = Library(Path(folder) / "tools.sqlite")
            original = {"name": "square", "description": "Квадрат", "tool_id": "t_square", "version": 1,
                        "source": 'def run(arguments):\n    return arguments["x"] ** 2',
                        "input_schema": {"type": "object"}, "output_schema": {"type": "integer"},
                        "checks": [{"arguments": {"x": 3}, "expected": 9, "passed": True}]}
            library.save("square", original)
            def model(messages, schema):
                return json.dumps({"action": "REPAIR_TOOL", "tool_id": "t_square", "version": 1, "source": code})
            code = "def run(arguments):\n    return 0"
            with self.assertRaises(ValueError):
                revise_saved_tool(model, "", "", library, original, pool, [])
            self.assertEqual(library.find("square"), original)
            code = 'def run(arguments):\n    x = arguments["x"]\n    return x * x'
            saved = revise_saved_tool(model, "", "", library, original, pool, [])
            self.assertEqual(saved["version"], 2)
            self.assertEqual(library.find("square"), saved)
            self.assertEqual(library.find_version("t_square", 1), original)
            self.assertEqual(library.search("square"), [saved])
