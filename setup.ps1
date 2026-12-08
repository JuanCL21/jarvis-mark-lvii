<#
.SYNOPSIS
    Instalacion limpia de JARVIS Mark-LVII en Windows 10/11.
.DESCRIPTION
    Crea .venv (Python 3.11-3.13 via uv o python -m venv), instala dependencias
    de requirements.txt, instala Chromium para Playwright, prepara .env desde
    .env.example, verifica/descarga modelos Kokoro-ONNX en models\kokoro y
    opcionalmente crea el acceso directo JARVIS en el Escritorio.
#>
param(
    [switch]$SkipPlaywright,
    [switch]$SkipKokoroDownload,
    [switch]$CreateDesktopShortcut
)

$ErrorActionPreference = 'Stop'
[Console]::OutputEncoding = [System.Text.Encoding]::UTF8
$ProjectRoot = Split-Path -Parent $MyInvocation.MyCommand.Path
Set-Location -LiteralPath $ProjectRoot

Write-Host "=== JARVIS MARK LVII — Setup Windows ===" -ForegroundColor Cyan

# 1. Crear entorno virtual (.venv) con uv (preferido) o python -m venv
$VenvDir = Join-Path $ProjectRoot ".venv"
$VenvPython = Join-Path $VenvDir "Scripts\python.exe"
$UvCmd = Get-Command uv -ErrorAction SilentlyContinue

if (-not (Test-Path -LiteralPath $VenvPython)) {
    if ($UvCmd) {
        Write-Host "[1/5] Creando .venv con uv (Python 3.11)..." -ForegroundColor Green
        & $UvCmd.Source venv $VenvDir --python 3.11
    } else {
        $PyCmd = Get-Command python -ErrorAction SilentlyContinue
        if (-not $PyCmd) {
            throw "No se encontro 'uv' ni 'python' (3.11-3.13) en PATH. Instala Python 3.11 o uv primero."
        }
        Write-Host "[1/5] Creando .venv con python -m venv..." -ForegroundColor Green
        & $PyCmd.Source -m venv $VenvDir
    }
} else {
    Write-Host "[1/5] Entorno .venv ya existe." -ForegroundColor DarkGray
}

# 2. Instalar dependencias Python
Write-Host "[2/5] Instalando dependencias de requirements.txt..." -ForegroundColor Green
$ReqFile = Join-Path $ProjectRoot "requirements.txt"
if ($UvCmd) {
    & $UvCmd.Source pip install --python $VenvPython -r $ReqFile
} else {
    & $VenvPython -m pip install --upgrade pip
    & $VenvPython -m pip install -r $ReqFile
}

# 3. Instalar navegador Chromium para Playwright (browser_control)
if (-not $SkipPlaywright) {
    Write-Host "[3/5] Instalando Playwright Chromium..." -ForegroundColor Green
    & $VenvPython -m playwright install chromium
} else {
    Write-Host "[3/5] Playwright omitido (-SkipPlaywright)." -ForegroundColor DarkGray
}

# 4. Verificar .env y modelos Kokoro-ONNX (~115 MB) en models\kokoro
Write-Host "[4/5] Verificando .env y modelos locales Kokoro-ONNX..." -ForegroundColor Green
$EnvFile = Join-Path $ProjectRoot ".env"
$EnvExample = Join-Path $ProjectRoot ".env.example"
if (-not (Test-Path -LiteralPath $EnvFile) -and (Test-Path -LiteralPath $EnvExample)) {
    Copy-Item -LiteralPath $EnvExample -Destination $EnvFile
    Write-Host "      Creado .env desde .env.example (completa GEMINI_API_KEY si no usas config\api_keys.json)." -ForegroundColor Yellow
}

$KokoroDir = Join-Path $ProjectRoot "models\kokoro"
$KokoroModel = Join-Path $KokoroDir "kokoro-v1.0.int8.onnx"
$KokoroVoices = Join-Path $KokoroDir "voices-v1.0.bin"
if (-not ((Test-Path -LiteralPath $KokoroModel) -and (Test-Path -LiteralPath $KokoroVoices))) {
    if (-not $SkipKokoroDownload) {
        Write-Host "      Descargando modelos Kokoro-ONNX (~115 MB) en models\kokoro..." -ForegroundColor Yellow
        & $VenvPython -c "from providers.tts_kokoro import ensure_models; print(ensure_models())"
    } else {
        Write-Host "      Modelos Kokoro no encontrados (omitidos por -SkipKokoroDownload)." -ForegroundColor DarkGray
    }
} else {
    Write-Host "      Modelos Kokoro-ONNX listos en models\kokoro." -ForegroundColor DarkGray
}

# 5. Acceso directo en el Escritorio (si se solicita)
if ($CreateDesktopShortcut) {
    Write-Host "[5/5] Creando acceso directo JARVIS en el Escritorio..." -ForegroundColor Green
    $DesktopDir = [Environment]::GetFolderPath("Desktop")
    $ShortcutPath = Join-Path $DesktopDir "JARVIS.lnk"
    $IconPath = Join-Path $ProjectRoot "config\jarvis.ico"
    $Wsh = New-Object -ComObject WScript.Shell
    $Sc = $Wsh.CreateShortcut($ShortcutPath)
    $Sc.TargetPath = "powershell.exe"
    $Sc.Arguments = "-NoProfile -ExecutionPolicy Bypass -WindowStyle Hidden -File `"$ProjectRoot\run.ps1`""
    $Sc.WorkingDirectory = $ProjectRoot
    $Sc.Description = "JARVIS Mark-LVII AI Assistant"
    if (Test-Path -LiteralPath $IconPath) {
        $Sc.IconLocation = "$IconPath,0"
    }
    $Sc.Save()
    Write-Host "      Acceso directo creado: $ShortcutPath" -ForegroundColor Green
} else {
    Write-Host "[5/5] Para crear el acceso directo en el Escritorio ejecuta: .\setup.ps1 -CreateDesktopShortcut" -ForegroundColor DarkGray
}

Write-Host ""
Write-Host "Instalacion completa. Inicia JARVIS con:  .\run.ps1" -ForegroundColor Cyan
