<#
.SYNOPSIS
    Actualiza la copia estable de JARVIS (C:\dev\jarvis-estable) a un tag de git aprobado (E5).
.DESCRIPTION
    Hace checkout del tag indicado en el worktree estable, sincroniza su .venv con uv
    y ejecuta pytest. Si cualquier paso falla, revierte automaticamente al commit/tag
    anterior y re-sincroniza dependencias.
.EXAMPLE
    powershell -NoProfile -ExecutionPolicy Bypass -File .\actualizar_estable.ps1 -Tag estable-1
#>
[CmdletBinding()]
param(
    [Parameter(Mandatory = $true)]
    [string]$Tag,

    [string]$WorktreePath = "C:\dev\jarvis-estable"
)

$ErrorActionPreference = 'Stop'

if (-not (Test-Path -LiteralPath $WorktreePath)) {
    throw "No existe el worktree estable en $WorktreePath."
}

$RepoPath = Split-Path -Parent $MyInvocation.MyCommand.Path
$VenvPy = Join-Path $WorktreePath ".venv\Scripts\python.exe"
$VenvPytest = Join-Path $WorktreePath ".venv\Scripts\pytest.exe"
$ReqFile = Join-Path $WorktreePath "requirements.txt"

# Verificar que el tag existe
$targetHash = (& git -C $RepoPath rev-parse --verify "$Tag^{commit}" 2>$null)
if ($LASTEXITCODE -ne 0 -or -not $targetHash) {
    throw "El tag o referencia '$Tag' no existe en $RepoPath."
}
$targetHash = $targetHash.Trim()

# Guardar estado anterior para rollback automatico
$prevRef = (& git -C $WorktreePath describe --tags --exact-match 2>$null)
if ($LASTEXITCODE -ne 0 -or -not $prevRef) {
    $prevRef = (& git -C $WorktreePath rev-parse HEAD).Trim()
} else {
    $prevRef = $prevRef.Trim()
}

Write-Host "[Estable] Actualizando $WorktreePath de '$prevRef' a '$Tag' ($targetHash)..." -ForegroundColor Cyan

function Invoke-Rollback {
    Write-Warning "[Estable] Fallo la actualizacion. Revirtiendo a '$prevRef'..."
    & git -C $WorktreePath checkout --detach $prevRef
    if ((Test-Path -LiteralPath $VenvPy) -and (Test-Path -LiteralPath $ReqFile)) {
        & uv pip install --python $VenvPy -r $ReqFile | Out-Null
    }
    Write-Host "[Estable] Revertido a '$prevRef'." -ForegroundColor Yellow
}

try {
    & git -C $WorktreePath checkout --detach $Tag
    if ($LASTEXITCODE -ne 0) { throw "git checkout --detach $Tag fallo." }

    if (-not (Test-Path -LiteralPath $VenvPy)) {
        Write-Host "[Estable] Creando .venv con uv..." -ForegroundColor Cyan
        & uv venv (Join-Path $WorktreePath ".venv")
        if ($LASTEXITCODE -ne 0) { throw "uv venv fallo." }
    }

    Write-Host "[Estable] Sincronizando dependencias con uv..." -ForegroundColor Cyan
    & uv pip install --python $VenvPy -r $ReqFile
    if ($LASTEXITCODE -ne 0) { throw "uv pip install fallo." }

    Write-Host "[Estable] Ejecutando pytest en $WorktreePath..." -ForegroundColor Cyan
    Push-Location -LiteralPath $WorktreePath
    try {
        $env:QT_QPA_PLATFORM = "offscreen"
        & $VenvPytest -q
        $testCode = $LASTEXITCODE
    } finally {
        Remove-Item Env:QT_QPA_PLATFORM -ErrorAction SilentlyContinue
        Pop-Location
    }
    if ($testCode -ne 0) {
        throw "pytest fallo con codigo $testCode."
    }

    Write-Host "[Estable] Actualizacion a '$Tag' completada y verificada." -ForegroundColor Green
} catch {
    Write-Host "[Estable] ERROR: $_" -ForegroundColor Red
    Invoke-Rollback
    exit 1
}
