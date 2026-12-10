@echo off
setlocal
set "EVOMIND_DOWNLOAD_SCRIPT=%~f0"
powershell.exe -NoLogo -NoProfile -Command "$file = Get-Content -LiteralPath $env:EVOMIND_DOWNLOAD_SCRIPT -Raw -Encoding UTF8; $parts = $file -split '(?m)^# POWERSHELL_PAYLOAD\r?$', 2; & ([ScriptBlock]::Create($parts[1]))"
set "EVOMIND_DOWNLOAD_EXIT=%ERRORLEVEL%"
pause
exit /b %EVOMIND_DOWNLOAD_EXIT%
# POWERSHELL_PAYLOAD
$ErrorActionPreference = 'Stop'

$project = Split-Path -Parent $env:EVOMIND_DOWNLOAD_SCRIPT
$models = Join-Path $project 'models'
$base = 'https://huggingface.co/Qwen/Qwen3-8B/resolve/b968826d9c46dd6066d109eabc6255188de91218'
$adapter = 'https://huggingface.co/AbaD3v/MoonAI8b-qwen3/resolve/f865d9af79d00ee79d2c4e3ccdc0ebb130711c79'

function Get-CachedHuggingFaceToken {
    if ($env:HF_TOKEN) { return $env:HF_TOKEN.Trim() }
    $tokenFile = $env:HF_TOKEN_PATH
    if (-not $tokenFile) {
        $hfCache = $env:HF_HOME
        if (-not $hfCache) { $hfCache = Join-Path $env:USERPROFILE '.cache\huggingface' }
        $tokenFile = Join-Path $hfCache 'token'
    }
    if (Test-Path -LiteralPath $tokenFile -PathType Leaf) {
        return ([string](Get-Content -LiteralPath $tokenFile -Raw)).Trim()
    }
}

function Save-ModelFile([string]$repository, [string]$name, [string]$token) {
    $destination = Join-Path $models $name
    if ((Test-Path -LiteralPath $destination -PathType Leaf) -and (Get-Item -LiteralPath $destination).Length -gt 0) {
        Write-Host "Уже есть $name"
        return '200'
    }

    $partial = "$destination.part"
    $curlArgs = @('--proto', '=https', '--proto-redir', '=https', '--location', '--fail',
        '--connect-timeout', '12', '--retry', '2', '--continue-at', '-', '--progress-bar', '--show-error',
        '--output', $partial, '--write-out', '%{http_code}', "$repository/$name")
    Write-Host "Скачиваю $name"
    if ($token) {
        if ($token -cnotmatch '^hf_[A-Za-z0-9]+$') { throw 'Токен Hugging Face должен начинаться с hf_.' }
        $http = "Authorization: Bearer $token" | & curl.exe --disable --header '@-' @curlArgs
    } else {
        $http = & curl.exe --disable @curlArgs
    }
    $curlCode = $LASTEXITCODE
    if ($curlCode -eq 0 -and $http -in ('200', '206') -and (Get-Item -LiteralPath $partial).Length -gt 0) {
        Move-Item -LiteralPath $partial -Destination $destination -Force
        return $http
    }
    if ($http -in ('401', '403', '404')) { return $http }
    throw "Не удалось скачать $name (curl $curlCode, HTTP $http). Запусти файл снова, чтобы продолжить."
}

function Confirm-Download([string]$status, [string]$name) {
    if ($status -notin ('200', '206')) { throw "Файл $name недоступен (HTTP $status)." }
}

try {
    Get-Command curl.exe -ErrorAction Stop | Out-Null
    [IO.Directory]::CreateDirectory($models) | Out-Null
    $lockFile = Join-Path $models '.download.lock'
    $lock = [IO.File]::Open($lockFile, 'OpenOrCreate', 'ReadWrite', 'None')
    try {
        Write-Host "Папка для весов: $models"
        $token = Get-CachedHuggingFaceToken
        foreach ($name in @('adapter_config.json', 'adapter_model.safetensors')) {
            $status = Save-ModelFile $adapter $name $token
            if ($status -in ('401', '403', '404')) {
                Write-Host 'Для адаптера нужен токен аккаунта с доступом к AbaD3v/MoonAI8b-qwen3.'
                Write-Host 'Токен с правом чтения можно создать на https://huggingface.co/settings/tokens'
                $entered = Read-Host 'Вставь токен Hugging Face' -AsSecureString
                $token = [System.Net.NetworkCredential]::new('', $entered).Password.Trim()
                if (-not $token) { throw 'Загрузка адаптера остановлена. Запусти файл снова, когда будет токен.' }
                $status = Save-ModelFile $adapter $name $token
            }
            Confirm-Download $status $name
        }
        $token = $null

        $indexName = 'model.safetensors.index.json'
        foreach ($name in @('config.json', 'generation_config.json', 'tokenizer.json', 'tokenizer_config.json',
                            'merges.txt', 'vocab.json', $indexName)) {
            Confirm-Download (Save-ModelFile $base $name) $name
        }
        $index = Get-Content -LiteralPath (Join-Path $models $indexName) -Raw -Encoding UTF8 | ConvertFrom-Json
        $shards = @($index.weight_map.PSObject.Properties.Value | Sort-Object -Unique)
        if ($shards.Count -ne 5 -or @($shards -notmatch '^model-\d{5}-of-00005\.safetensors$').Count) {
            throw "Индекс $indexName не совпадает с версией Qwen3-8B из проекта."
        }
        foreach ($name in $shards) { Confirm-Download (Save-ModelFile $base $name) $name }

        Write-Host 'Готово. Все веса и файлы модели лежат в models. Открой Start-EvoMind.cmd.' -ForegroundColor Green
    } finally {
        $lock.Dispose()
    }
} catch {
    Write-Host $_.Exception.Message -ForegroundColor Red
    exit 1
}
