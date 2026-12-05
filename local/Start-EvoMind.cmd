@echo off
setlocal
chcp 65001 >nul
cd /d "%~dp0" || exit /b 1
if not defined EVOMIND_MODEL_DIR set "EVOMIND_MODEL_DIR=%CD%\models"
if not defined EVOMIND_LOCAL_DIR set "EVOMIND_LOCAL_DIR=%LOCALAPPDATA%\EvoMind\local"
set "EVOMIND_VENV=%EVOMIND_LOCAL_DIR%\venv"
set "EVOMIND_PYTHON=%EVOMIND_VENV%\Scripts\python.exe"
set "EVOMIND_READY=%EVOMIND_VENV%\cuda-cu128-nf4-v1.ready"
set "PYTHONUTF8=1"
set "PYTHONFAULTHANDLER=1"
set "HF_HUB_OFFLINE=1"

if not exist "%EVOMIND_MODEL_DIR%\" mkdir "%EVOMIND_MODEL_DIR%" || goto failed
for %%F in (config.json tokenizer.json tokenizer_config.json model.safetensors.index.json) do (
    if not exist "%EVOMIND_MODEL_DIR%\%%F" (
        echo Missing %%F in "%EVOMIND_MODEL_DIR%".
        echo Put the Qwen3-8B and MoonAI adapter files together in that folder and start again.
        goto failed
    )
)

if exist "%EVOMIND_PYTHON%" goto dependencies
echo Creating the EvoMind environment...
where py >nul 2>nul
if not errorlevel 1 (
    py -3.12 -m venv "%EVOMIND_VENV%" && goto dependencies
)
set "EVOMIND_RUNTIME=%USERPROFILE%\.cache\codex-runtimes\codex-primary-runtime\dependencies\python\python.exe"
if exist "%EVOMIND_RUNTIME%" (
    "%EVOMIND_RUNTIME%" -m venv "%EVOMIND_VENV%" && goto dependencies
)
python -c "import sys; sys.exit(sys.version_info[:2] != (3, 12))" >nul 2>nul
if not errorlevel 1 (
    python -m venv "%EVOMIND_VENV%" && goto dependencies
)
echo Install Python 3.12 x64 from https://www.python.org/downloads/windows/ and run this file again.
goto failed

:dependencies
if exist "%EVOMIND_READY%" goto launch
echo Installing PyTorch with CUDA 12.8 and EvoMind dependencies...
"%EVOMIND_PYTHON%" -u -m deploy.setup_torch || goto failed
"%EVOMIND_PYTHON%" -m pip install --no-cache-dir --timeout 120 --retries 4 -r deploy/zerogpu/requirements.txt || goto failed
"%EVOMIND_PYTHON%" -m pip check || goto failed
type nul > "%EVOMIND_READY%" || goto failed

:launch
"%EVOMIND_PYTHON%" -u -m deploy.local %*
if not "%ERRORLEVEL%"=="0" goto failed
exit /b 0

:failed
echo EvoMind could not start. See the error above.
if "%~1"=="" pause
exit /b 1
