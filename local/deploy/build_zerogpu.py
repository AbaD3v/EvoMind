from pathlib import Path
from zipfile import ZIP_DEFLATED, ZipFile


ROOT = Path(__file__).resolve().parents[1]
SOURCE = ROOT / "deploy" / "zerogpu"
DESTINATION = ROOT / "build" / "evomind-zerogpu.zip"


def main():
    DESTINATION.parent.mkdir(parents=True, exist_ok=True)
    with ZipFile(DESTINATION, "w", ZIP_DEFLATED) as bundle:
        for source in sorted(SOURCE.iterdir()):
            if source.is_file():
                bundle.write(source, source.name)
        for source in sorted((ROOT / "evomind").glob("*.py")):
            bundle.write(source, source.relative_to(ROOT).as_posix())
        bundle.write(ROOT / "data" / "pilot" / "system.txt", "data/pilot/system.txt")
    print(DESTINATION)


if __name__ == "__main__":
    main()
