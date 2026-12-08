<#
.SYNOPSIS
    Ejecuta la suite de pruebas pytest de JARVIS Mark-LVII usando .venv.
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
    Write-Host "[Tests] No se encontro .venv en $ProjectRoot. Ejecuta primero .\setup.ps1" -ForegroundColor Red
    exit 1
}

try { [Console]::OutputEncoding = [System.Text.Encoding]::UTF8 } catch {}
$env:PYTHONUTF8 = "1"
$env:PYTHONIOENCODING = "utf-8"

Write-Host "[Tests] Ejecutando pytest en $ProjectRoot ..." -ForegroundColor Cyan
& $VenvPython -m pytest @ExtraArgs
exit $LASTEXITCODE
