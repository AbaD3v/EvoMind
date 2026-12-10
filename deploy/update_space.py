from getpass import getpass
from pathlib import Path
from zipfile import ZipFile

from huggingface_hub import CommitOperationAdd, HfApi


SPACE = "AbaD3v/MoonAI-8B_qlora_Qwen3"
ARCHIVE = Path(__file__).resolve().parents[1] / "build" / "evomind-zerogpu.zip"
FILES = (
    "app.py", "space_chat.py", "space_model.py", "README.md", "evomind/agent.py", "evomind/answer.py",
    "evomind/arithmetic.py", "evomind/catalog.py", "evomind/generation.py",
    "evomind/card_design.py", "evomind/planner.py", "evomind/protocol.py", "evomind/tool_chain.py", "evomind/web_tools.py",
)


def main():
    with ZipFile(ARCHIVE) as archive:
        operations = [
            CommitOperationAdd(path_in_repo=name, path_or_fileobj=archive.read(name))
            for name in FILES
        ]

    token = getpass("Hugging Face token with write access: ").strip()
    if not token:
        raise SystemExit("Enter a Hugging Face write token.")
    hub = HfApi(endpoint="https://huggingface.co", token=token)
    commit = hub.create_commit(
        repo_id=SPACE,
        repo_type="space",
        revision="main",
        operations=operations,
        commit_message="Accept lower ZeroGPU budgets when quota is limited",
    )
    print(commit.commit_url)


if __name__ == "__main__":
    main()
