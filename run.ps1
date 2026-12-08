<#
.SYNOPSIS
    Arranca JARVIS Mark-LVII en Windows usando el entorno virtual local (.venv).
.DESCRIPTION
    Activa .venv, carga variables desde .env (si existe), valida que exista una
    clave de API o modo local configurado, y ejecuta main.py.
#>
param(
    [Parameter(ValueFromRemainingArguments = $true)]
    [string[]]$ExtraArgs
)

$ErrorActionPreference = 'Stop'
$ProjectRoot = Split-Path -Parent $MyInvocation.MyCommand.Path
Set-Location -LiteralPath $ProjectRoot

$VenvPython = Join-Path $ProjectRoot ".venv\Scripts\python.exe"
if (-not (Test-Path -LiteralPath $VenvPython)) {
    Write-Host "[JARVIS] No se encontro .venv en $ProjectRoot" -ForegroundColor Red
    Write-Host "         Ejecuta primero:  .\setup.ps1" -ForegroundColor Yellow
    exit 1
}

# Forzar UTF-8 y salida sin buffer en consola y Python
[Console]::OutputEncoding = [System.Text.Encoding]::UTF8
$env:PYTHONUTF8 = "1"
$env:PYTHONIOENCODING = "utf-8"
$env:PYTHONUNBUFFERED = "1"

# Cargar variables desde .env si existe (sin sobrescribir variables ya definidas)
$EnvFile = Join-Path $ProjectRoot ".env"
if (Test-Path -LiteralPath $EnvFile) {
    Get-Content -LiteralPath $EnvFile -Encoding UTF8 | ForEach-Object {
        $line = $_.Trim()
        if (-not $line -or $line.StartsWith("#") -or ($line -notmatch '=')) { return }
        $parts = $line -split '=', 2
        $key = $parts[0].Trim()
        $val = $parts[1].Trim().Trim('"').Trim("'")
        if ($key -and -not (Test-Path "Env:$key") -and $val -ne "") {
            Set-Item -Path "Env:$key" -Value $val
        }
    }
}

# Validar configuracion minima de claves (sin imprimir valores secretos)
$HasEnvKey = ($env:GEMINI_API_KEY -and $env:GEMINI_API_KEY.Trim().Length -gt 15)
$HasJsonConfig = $false
$ApiJsonPath = Join-Path $ProjectRoot "config\api_keys.json"
if (Test-Path -LiteralPath $ApiJsonPath) {
    try {
        $cfg = Get-Content -LiteralPath $ApiJsonPath -Raw -Encoding UTF8 | ConvertFrom-Json
        if (($cfg.gemini_api_key -and $cfg.gemini_api_key.Length -gt 15) -or
            ($cfg.local_only -eq $true) -or
            ($cfg.providers -and $cfg.providers.mode -eq "pipeline")) {
            $HasJsonConfig = $true
        }
    } catch {}
}

if (-not $HasEnvKey -and -not $HasJsonConfig) {
    Write-Host "[JARVIS] Aviso: no se detecto GEMINI_API_KEY en .env ni en config\api_keys.json." -ForegroundColor Yellow
    Write-Host "         JARVIS abrira la pantalla inicial para pegarla o activar modo local." -ForegroundColor Yellow
}

Write-Host "[JARVIS] Iniciando MARK LVII desde $ProjectRoot ..." -ForegroundColor Cyan
& $VenvPython (Join-Path $ProjectRoot "main.py") @ExtraArgs
exit $LASTEXITCODE
