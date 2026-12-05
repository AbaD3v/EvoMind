import json
from collections import OrderedDict
from hashlib import sha256
from threading import Lock
from urllib.parse import quote


class LocalWebAssets:
    def __init__(self, directory):
        self.directory = directory
        self.revisions = OrderedDict()
        self.lock = Lock()

    def index(self, metadata):
        modules = sorted(self.directory.rglob("*.mjs"))
        paths = [self.directory / "app.js", self.directory / "styles.css", *modules]
        files = {"/" + quote(path.relative_to(self.directory).as_posix()): path.read_bytes() for path in paths}
        digest = sha256()
        for url, content in files.items():
            digest.update(url.encode("utf-8") + b"\0")
            digest.update(sha256(content).digest())
        revision = digest.hexdigest()[:24]
        with self.lock:
            self.revisions[revision] = files
            self.revisions.move_to_end(revision)
            if len(self.revisions) > 4:
                self.revisions.popitem(last=False)

        imports = {url: f"{url}?v={revision}" for url in files if url.endswith(".mjs")}
        import_map = json.dumps({"imports": imports}, separators=(",", ":")).encode("utf-8")
        html = (self.directory / "index.html").read_bytes()
        shell = html.replace(b"<head>", b"<head>\n" + metadata + b'\n  <script type="importmap">'
                             + import_map + b"</script>", 1)
        for url in ("/styles.css", "/app.js"):
            shell = shell.replace(f'".{url}"'.encode(), f'"{url}?v={revision}"'.encode(), 1)
        return shell

    def read(self, url, revision):
        with self.lock:
            return self.revisions.get(revision, {}).get(url)
