import os
import shutil
import subprocess
import sys
import time
from hashlib import sha256
from importlib.metadata import PackageNotFoundError, version
from pathlib import Path
from urllib.parse import quote
from uuid import uuid4
from zipfile import BadZipFile, ZipFile, is_zipfile


TORCH_VERSION = "2.9.1+cu128"
WHEEL_NAME = f"torch-{TORCH_VERSION}-cp312-cp312-win_amd64.whl"
INDEX = "https://download.pytorch.org/whl/cu128"
WHEEL_URL = f"https://download-r2.pytorch.org/whl/cu128/{quote(WHEEL_NAME)}"
WHEEL_SHA256 = "3a01f0b64c10a82d444d9fd06b3e8c567b1158b76b2764b8f51bfd8f535064b0"
RETRYABLE = {5, 6, 7, 18, 22, 28, 35, 52, 55, 56, 92}
RESUME_ERRORS = {33, 36}


def matches_wheel(path):
    if not path.is_file():
        return False
    digest = sha256()
    with path.open("rb") as contents:
        for chunk in iter(lambda: contents.read(1024 * 1024), b""):
            digest.update(chunk)
    return digest.hexdigest() == WHEEL_SHA256


def save_unusable_download(path):
    saved = path.with_name(f"{path.name}.saved-{uuid4().hex[:8]}")
    path.rename(saved)
    print(f"Предыдущий файл сохранён в {saved}", flush=True)


def download_wheel(wheel):
    partial = wheel.with_suffix(".whl.part")
    if is_zipfile(partial):
        if matches_wheel(partial):
            partial.replace(wheel)
            return
        save_unusable_download(partial)
    for attempt in range(1, 5):
        received = partial.stat().st_size if partial.exists() else 0
        print(f"Скачиваю PyTorch с CUDA. Получено {received / 10**6:.0f} МБ, попытка {attempt}/4.", flush=True)
        result = subprocess.run([
            "curl.exe", "--disable", "--location", "--fail", "--show-error", "--progress-bar",
            "--proto", "=https", "--proto-redir", "=https", "--connect-timeout", "20",
            "--speed-limit", "1024", "--speed-time", "90",
            "--continue-at", "-", "--output", str(partial), WHEEL_URL,
        ])
        if result.returncode == 0:
            if matches_wheel(partial):
                partial.replace(wheel)
                return
            failure = "Контрольная сумма пакета не совпала."
            if partial.is_file():
                save_unusable_download(partial)
            if not received:
                break
        elif received and result.returncode in RESUME_ERRORS:
            failure = "Сервер отказал в продолжении загрузки."
            if partial.is_file():
                save_unusable_download(partial)
        else:
            failure = f"Загрузка PyTorch прервалась (curl {result.returncode})."
            if result.returncode not in RETRYABLE:
                break
        if attempt == 4:
            break
        time.sleep(2 * attempt)
    raise RuntimeError(f"{failure} Запусти Start-EvoMind.cmd снова.\n"
                       f"Папка загрузки PyTorch находится в {wheel.parent}")


def install_torch(download_dir):
    try:
        if version("torch") == TORCH_VERSION:
            return
    except PackageNotFoundError:
        pass

    download_dir.mkdir(parents=True, exist_ok=True)
    wheel = download_dir / WHEEL_NAME
    if wheel.is_file() and not matches_wheel(wheel):
        save_unusable_download(wheel)
    if not wheel.is_file():
        download_wheel(wheel)

    with ZipFile(wheel) as archive:
        required_bytes = sum(file.file_size for file in archive.infolist())
    free_bytes = shutil.disk_usage(sys.prefix).free
    if free_bytes < required_bytes:
        gigabyte = 10**9
        raise RuntimeError(f"Для распаковки PyTorch нужно {required_bytes / gigabyte:.1f} ГБ, "
                           f"свободно {free_bytes / gigabyte:.1f} ГБ. Скачанный пакет сохранён.")

    print("Устанавливаю PyTorch из скачанного файла…", flush=True)
    subprocess.run([
        sys.executable, "-m", "pip", "install", "--no-cache-dir", "--no-compile", "--timeout", "120",
        "--retries", "4", "--index-url", INDEX, str(wheel),
    ], check=True)
    wheel.unlink()


if __name__ == "__main__":
    try:
        install_torch(Path(os.environ["EVOMIND_LOCAL_DIR"]) / "downloads")
    except subprocess.CalledProcessError as error:
        sys.exit(f"Установка PyTorch завершилась с ошибкой {error.returncode}. Скачанный пакет сохранён.")
    except (OSError, RuntimeError, BadZipFile) as error:
        sys.exit(str(error))
