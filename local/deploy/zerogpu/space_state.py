import shutil
import sqlite3
from contextlib import closing
from dataclasses import dataclass, field
from pathlib import Path
from tempfile import TemporaryDirectory
from zipfile import ZipFile

from huggingface_hub import HfApi, hf_hub_download
from huggingface_hub.utils import EntryNotFoundError


DB_FILE = "tools.sqlite"
EXPORT_FILE = "MoonAI8b-qwen3.zip"


def copy_database(source, destination):
    uri = source.resolve().as_uri() + "?mode=ro"
    with closing(sqlite3.connect(uri, uri=True)) as original:
        original.execute("SELECT operation, record FROM tools LIMIT 1").fetchone()
        with closing(sqlite3.connect(destination)) as copy:
            original.backup(copy)


def _seed_database(snapshot, destination):
    direct = snapshot / DB_FILE
    if direct.is_file():
        copy_database(direct, destination)
        return
    export = snapshot / EXPORT_FILE
    if export.is_file():
        with TemporaryDirectory() as directory, ZipFile(export) as archive:
            if DB_FILE in archive.namelist():
                copy = Path(directory) / DB_FILE
                with archive.open(DB_FILE) as source, copy.open("wb") as target:
                    shutil.copyfileobj(source, target)
                copy_database(copy, destination)
                return
    raise FileNotFoundError(f"В репозитории адаптера нужен {DB_FILE} или ZIP с этим файлом.")


@dataclass(frozen=True)
class SpaceLibrary:
    path: Path
    state_repo: str | None = None
    token: str | None = field(default=None, repr=False)

    @classmethod
    def load(cls, directory, snapshot, *, state_repo=None, token=None):
        directory.mkdir(parents=True, exist_ok=True)
        library = cls(directory / DB_FILE, state_repo, token)
        if state_repo:
            info = HfApi(token=token or False).repo_info(state_repo, repo_type="dataset")
            if info.private is not True:
                raise ValueError("Для снимков tools.sqlite укажи приватный Dataset.")
            try:
                saved = hf_hub_download(state_repo, DB_FILE, repo_type="dataset", revision=info.sha,
                                        token=token or False)
            except EntryNotFoundError:
                pass
            else:
                copy_database(Path(saved), library.path)
                return library
        _seed_database(snapshot, library.path)
        return library

    def save_snapshot(self):
        if self.state_repo is None:
            return
        with TemporaryDirectory() as directory:
            snapshot = Path(directory) / DB_FILE
            copy_database(self.path, snapshot)
            HfApi(token=self.token or False).upload_file(
                path_or_fileobj=str(snapshot), path_in_repo=DB_FILE, repo_id=self.state_repo, repo_type="dataset",
                commit_message="Save EvoMind tool library",
            )
