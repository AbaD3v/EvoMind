import os
import shutil
import subprocess
import sys
import time
from importlib.metadata import PackageNotFoundError, version
from pathlib import Path
from urllib.parse import quote
from zipfile import BadZipFile, ZipFile, is_zipfile


TORCH_VERSION = "2.9.1+cu128"
WHEEL_NAME = f"torch-{TORCH_VERSION}-cp312-cp312-win_amd64.whl"
INDEX = "https://download.pytorch.org/whl/cu128"
WHEEL_URL = f"https://download-r2.pytorch.org/whl/cu128/{quote(WHEEL_NAME)}"
RETRYABLE = {5, 6, 7, 18, 22, 28, 35, 52, 55, 56, 92}


def download_wheel(wheel):
    partial = wheel.with_suffix(".whl.part")
    if is_zipfile(partial):
        partial.replace(wheel)
        return
    for attempt in range(1, 5):
        received = partial.stat().st_size if partial.exists() else 0
        print(f"Скачиваю PyTorch с CUDA. Получено {received / 10**6:.0f} МБ, попытка {attempt}/4.", flush=True)
        result = subprocess.run([
            "curl.exe", "--disable", "--location", "--fail", "--show-error", "--progress-bar",
            "--proto", "=https", "--proto-redir", "=https", "--connect-timeout", "20",
            "--speed-limit", "1024", "--speed-time", "90",
            "--continue-at", "-", "--output", str(partial), WHEEL_URL,
        ])
        if result.returncode == 0 and is_zipfile(partial):
            partial.replace(wheel)
            return
        if result.returncode not in RETRYABLE or attempt == 4:
            break
        time.sleep(2 * attempt)
    raise RuntimeError(f"Загрузка PyTorch прервалась (curl {result.returncode}). Запусти Start-EvoMind.cmd снова.\n"
                       f"Скачанная часть сохраняется здесь: {partial}")


def install_torch(download_dir):
    try:
        if version("torch") == TORCH_VERSION:
            return
    except PackageNotFoundError:
        pass

    download_dir.mkdir(parents=True, exist_ok=True)
    wheel = download_dir / WHEEL_NAME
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
