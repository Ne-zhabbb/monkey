# start.ps1 — запуск «Обезьяны»: при необходимости поднимает Ollama и стартует стража.
# Запуск: .\start.ps1
$ErrorActionPreference = 'Stop'
$ollamaUrl = 'http://127.0.0.1:11434/api/tags'

function Test-Ollama {
    try {
        $response = Invoke-WebRequest -Uri $ollamaUrl -TimeoutSec 3 -UseBasicParsing
        return $response.StatusCode -eq 200
    } catch {
        return $false
    }
}

if (-not (Test-Ollama)) {
    $ollama = Get-Command ollama -ErrorAction SilentlyContinue
    if (-not $ollama) {
        Write-Host 'ОШИБКА: ollama не найден в PATH. Установи Ollama: https://ollama.com/download' -ForegroundColor Red
        exit 1
    }
    Write-Host 'Ollama не отвечает — запускаю ollama serve в фоне...' -ForegroundColor Yellow
    Start-Process -FilePath $ollama.Source -ArgumentList 'serve' -WindowStyle Hidden
    Start-Sleep -Seconds 5
    if (-not (Test-Ollama)) {
        Write-Host 'ОШИБКА: ollama serve не поднялся (http://127.0.0.1:11434 не отвечает).' -ForegroundColor Red
        exit 1
    }
}

Write-Host 'Ollama отвечает — запускаю стража: python guardian.py' -ForegroundColor Green
Set-Location -LiteralPath $PSScriptRoot
& python guardian.py
