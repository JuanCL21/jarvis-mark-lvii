<#
.SYNOPSIS
    Arranca JARVIS Mark-LVII en Windows usando el entorno virtual local (.venv).
.DESCRIPTION
    Activa .venv, carga variables desde .env (si existe), valida que exista una
    clave de API o modo local configurado, registra la salida en logs\ y ejecuta
    main.py. Si el arranque falla (incluso lanzado con -WindowStyle Hidden desde
    el acceso directo), muestra una notificacion de Windows con el error y la
    ruta del log.
#>
param(
    [Parameter(ValueFromRemainingArguments = $true)]
    [string[]]$ExtraArgs
)

$ErrorActionPreference = 'Stop'
$ProjectRoot = Split-Path -Parent $MyInvocation.MyCommand.Path
Set-Location -LiteralPath $ProjectRoot

# Preparar carpeta logs\ y archivo de log de esta sesion
$LogsDir = Join-Path $ProjectRoot "logs"
if (-not (Test-Path -LiteralPath $LogsDir)) {
    New-Item -ItemType Directory -Path $LogsDir -Force | Out-Null
}
$Timestamp = Get-Date -Format "yyyyMMdd_HHmmss"
$LogFile = Join-Path $LogsDir "jarvis_$Timestamp.log"

# Mantener solo los ultimos 20 logs para evitar crecimiento indefinido
try {
    Get-ChildItem -LiteralPath $LogsDir -Filter "jarvis_*.log" -File -ErrorAction SilentlyContinue |
        Sort-Object LastWriteTime -Descending |
        Select-Object -Skip 20 |
        Remove-Item -Force -ErrorAction SilentlyContinue
} catch {}

function Write-JarvisLog {
    param(
        [string]$Message,
        [string]$Color = "Gray"
    )
    $stamp = Get-Date -Format "yyyy-MM-dd HH:mm:ss"
    $line = "[$stamp] $Message"
    try {
        [System.IO.File]::AppendAllText(
            $LogFile,
            $line + [Environment]::NewLine,
            [System.Text.UTF8Encoding]::new($false)
        )
    } catch {}
    try {
        Write-Host $Message -ForegroundColor $Color
    } catch {}
}

function Show-JarvisErrorNotification {
    param(
        [string]$Title,
        [string]$Message
    )
    $shown = $false
    # 1) Toast nativo de Windows (WinRT) — funciona incluso si falta .venv
    try {
        [Windows.UI.Notifications.ToastNotificationManager, Windows.UI.Notifications, ContentType = WindowsRuntime] | Out-Null
        [Windows.Data.Xml.Dom.XmlDocument, Windows.Data.Xml.Dom.XmlDocument, ContentType = WindowsRuntime] | Out-Null
        $escTitle = [System.Security.SecurityElement]::Escape($Title)
        $escMsg   = [System.Security.SecurityElement]::Escape($Message)
        $xml = @"
<toast>
  <visual>
    <binding template="ToastGeneric">
      <text>$escTitle</text>
      <text>$escMsg</text>
    </binding>
  </visual>
</toast>
"@
        $doc = New-Object Windows.Data.Xml.Dom.XmlDocument
        $doc.LoadXml($xml)
        $toast = [Windows.UI.Notifications.ToastNotification]::new($doc)
        $appId = "{1AC14E77-02E7-4E5D-B744-2EB1AE5198B7}\WindowsPowerShell\v1.0\powershell.exe"
        [Windows.UI.Notifications.ToastNotificationManager]::CreateToastNotifier($appId).Show($toast)
        $shown = $true
    } catch {}

    # 2) Respaldo con globo de bandeja del sistema (no bloqueante)
    if (-not $shown) {
        try {
            Add-Type -AssemblyName System.Windows.Forms, System.Drawing
            $ni = New-Object System.Windows.Forms.NotifyIcon
            $ni.Icon = [System.Drawing.SystemIcons]::Error
            $ni.BalloonTipIcon = [System.Windows.Forms.ToolTipIcon]::Error
            $ni.BalloonTipTitle = $Title
            $ni.BalloonTipText = $Message.Substring(0, [Math]::Min(240, $Message.Length))
            $ni.Visible = $true
            $ni.ShowBalloonTip(6000)
            Start-Sleep -Milliseconds 1500
            $ni.Dispose()
            $shown = $true
        } catch {}
    }
}

function Fail-JarvisStartup {
    param(
        [string]$Reason,
        [int]$ExitCode = 1
    )
    Write-JarvisLog -Message "[JARVIS] ERROR: $Reason" -Color Red
    Write-JarvisLog -Message "[JARVIS] Log guardado en: $LogFile" -Color Yellow
    $shortReason = $Reason
    if ($shortReason.Length -gt 160) {
        $shortReason = $shortReason.Substring(0, 157) + "..."
    }
    Show-JarvisErrorNotification `
        -Title "JARVIS — Error al iniciar" `
        -Message "$shortReason`nLog: logs\jarvis_$Timestamp.log"
    exit $ExitCode
}

try {
    # Forzar UTF-8 y salida sin buffer en consola y Python
    try { [Console]::OutputEncoding = [System.Text.Encoding]::UTF8 } catch {}
    $env:PYTHONUTF8 = "1"
    $env:PYTHONIOENCODING = "utf-8"
    $env:PYTHONUNBUFFERED = "1"

    $VenvPython = Join-Path $ProjectRoot ".venv\Scripts\python.exe"
    if (-not (Test-Path -LiteralPath $VenvPython)) {
        Fail-JarvisStartup -Reason "No se encontro .venv en $ProjectRoot. Ejecuta primero .\setup.ps1." -ExitCode 1
    }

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
        Write-JarvisLog -Message "[JARVIS] Aviso: no se detecto GEMINI_API_KEY en .env ni en config\api_keys.json. Se abrira la pantalla inicial." -Color Yellow
    }

    Write-JarvisLog -Message "[JARVIS] Iniciando MARK LVII desde $ProjectRoot (log: $LogFile) ..." -Color Cyan

    # En PowerShell 5.1, NativeCommandError puede dispararse si stderr emite lineas con ErrorAction=Stop.
    $prevEap = $ErrorActionPreference
    $ErrorActionPreference = 'Continue'
    $MainScript = Join-Path $ProjectRoot "main.py"
    & $VenvPython $MainScript @ExtraArgs 2>&1 | ForEach-Object {
        $text = "$_"
        try {
            [System.IO.File]::AppendAllText(
                $LogFile,
                $text + [Environment]::NewLine,
                [System.Text.UTF8Encoding]::new($false)
            )
        } catch {}
        Write-Host $text
    }
    $exitCode = $LASTEXITCODE
    $ErrorActionPreference = $prevEap

    if ($exitCode -ne 0) {
        $lastErr = ""
        try {
            $tail = Get-Content -LiteralPath $LogFile -Tail 15 -Encoding UTF8 | Where-Object { $_.Trim() -ne "" }
            if ($tail) {
                $lastErr = ($tail | Select-Object -Last 2) -join " | "
            }
        } catch {}
        if (-not $lastErr) {
            $lastErr = "main.py termino con codigo $exitCode."
        }
        Fail-JarvisStartup -Reason $lastErr -ExitCode $exitCode
    }

    Write-JarvisLog -Message "[JARVIS] Cierre limpio (codigo 0)." -Color Cyan
    exit 0
} catch {
    Fail-JarvisStartup -Reason $_.Exception.Message -ExitCode 1
}
