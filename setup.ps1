# setup.ps1 — подготовка окружения для «Обезьяны».
# Проверяет Python (>= 3.10), Ollama и модель qwen2.5:7b, ставит зависимости.
# Запуск: .\setup.ps1
$ErrorActionPreference = 'Stop'

function Fail([string]$Message) {
    Write-Host "ОШИБКА: $Message" -ForegroundColor Red
    exit 1
}

# --- Python >= 3.10 ---
$python = Get-Command python -ErrorAction SilentlyContinue
if (-not $python) {
    Fail 'python не найден в PATH. Установи Python 3.10+ (https://www.python.org/downloads/).'
}
$pyVersion = & python -c "import sys; print('%d.%d' % sys.version_info[:2])" 2>$null
if ($LASTEXITCODE -ne 0 -or -not $pyVersion) {
    Fail 'не удалось определить версию Python (python -c "import sys; ...").'
}
$pyParts = $pyVersion.Trim().Split('.')
if ([int]$pyParts[0] -lt 3 -or ([int]$pyParts[0] -eq 3 -and [int]$pyParts[1] -lt 10)) {
    Fail "нужен Python 3.10+, найден $pyVersion."
}
Write-Host "python $pyVersion — ok" -ForegroundColor Green

# --- Ollama ---
$ollama = Get-Command ollama -ErrorAction SilentlyContinue
if (-not $ollama) {
    Fail 'ollama не найден в PATH. Установи Ollama (https://ollama.com/download) и перезапусти терминал.'
}
$ollamaVersion = & ollama --version 2>&1 | Select-Object -First 1
Write-Host "ollama — ok ($ollamaVersion)" -ForegroundColor Green

# --- модель qwen2.5:7b ---
$hasModel = & ollama list 2>$null | Select-String -SimpleMatch 'qwen2.5:7b'
if ($hasModel) {
    Write-Host 'модель qwen2.5:7b — ok' -ForegroundColor Green
} else {
    Write-Host 'модель qwen2.5:7b не найдена — скачиваю (~5 GB)...' -ForegroundColor Yellow
    & ollama pull qwen2.5:7b
    if ($LASTEXITCODE -ne 0) {
        Fail 'ollama pull qwen2.5:7b завершился с ошибкой (Ollama запущен? см. start.ps1).'
    }
}

# --- зависимости Python ---
$req = Join-Path $PSScriptRoot 'requirements.txt'
Write-Host 'pip install -r requirements.txt...'
& python -m pip install -r $req
if ($LASTEXITCODE -ne 0) {
    Fail 'pip install завершился с ошибкой.'
}

Write-Host ''
Write-Host 'Готово. python guardian.py' -ForegroundColor Green
