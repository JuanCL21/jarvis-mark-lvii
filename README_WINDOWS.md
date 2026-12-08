# JARVIS Mark-LVII — Guía para Windows 10/11

Esta guía documenta cómo instalar, configurar y ejecutar **JARVIS Mark-LVII** de forma nativa en Windows (rama `windows-port`), manteniendo compatibilidad total con Linux y macOS.

---

## Requisitos

- **Windows 10 / 11** (64 bits)
- **Python 3.11 – 3.13** (recomendado 3.11) o **[uv](https://docs.astral.sh/uv/)**
- **Micrófono y altavoces** con permiso habilitado en *Configuración → Privacidad y seguridad → Micrófono → Permitir que las aplicaciones de escritorio accedan al micrófono*
- *(Opcional)* **Git for Windows** (si deseas ejecutar scripts `.sh` vía `code_helper`)
- *(Opcional)* **Ollama / LM Studio** si quieres usar el modo 100% local

---

## Instalación desde cero

En una terminal de PowerShell dentro de la carpeta del proyecto:

```powershell
Set-ExecutionPolicy -Scope CurrentUser RemoteSigned   # solo una vez si PowerShell bloquea scripts
.\setup.ps1 -CreateDesktopShortcut
```

`setup.ps1` realiza automáticamente:
1. Creación del entorno virtual local `.venv` (Python 3.11).
2. Instalación de `requirements.txt` (incluyendo paquetes exclusivos de Windows: `pywin32`, `pycaw`, `comtypes`, `wmi`, `pywinauto`, `winotify`).
3. Instalación de **Playwright Chromium** para automatización del navegador (`browser_control`).
4. Preparación de `.env` desde `.env.example` (sin sobrescribir si ya existe).
5. Verificación/descarga de los modelos **Kokoro-ONNX** (~115 MB) en `models\kokoro\` (carpeta ignorada por Git).
6. Creación del acceso directo **JARVIS** en el Escritorio usando `config\jarvis.ico`.

---

## Configuración de claves

Puedes proporcionar tu clave de Gemini de cualquiera de estas dos formas (ninguna se sube a Git):

1. **Archivo `.env`** (copia `.env.example` → `.env` y define `GEMINI_API_KEY=...`), **o**
2. **Desde la interfaz gráfica** (guarda en `config\api_keys.json`, también ignorado por Git).

Si `GEMINI_API_KEY` está definida en `.env` o en las variables de entorno, tiene prioridad sobre `config\api_keys.json`.

---

## Cómo iniciar

```powershell
.\run.ps1
```

O haz doble clic en el acceso directo **JARVIS** del Escritorio.

---

## Datos de usuario y modelos en Windows

- **Datos de usuario (recordatorios y perfiles de navegador):** se guardan en `%APPDATA%\Jarvis` (`reminders\` y `profiles\`). Si existían archivos previos en `~\.jarvis` o `~\.jarvis_profiles`, se migran automáticamente sin borrar los originales.
- **Modelos Kokoro-ONNX:** se almacenan en `models\kokoro\` (`kokoro-v1.0.int8.onnx` + `voices-v1.0.bin`, ~115 MB en total). Puedes cambiar la ubicación con la variable `JARVIS_MODELS_DIR` en `.env`.
- **Memoria a largo plazo:** `memory\long_term.json` (se conserva intacta; no se versiona en Git).

---

## Notas de seguridad y diferencias respecto a Linux

- **Ejecución de código (`actions/code_helper.py` y `actions/dev_agent.py`):** a diferencia de `JARVIS_v1` (que exigía `bubblewrap`/`bwrap`, exclusivo del kernel Linux), Mark-LVII ejecuta scripts mediante `subprocess.run(..., cwd=carpeta_aislada, timeout=...)` con validación previa de rutas peligrosas (`core/code_checks.py`). Ten en cuenta que en Windows **no existe aislamiento de namespaces de kernel como `bwrap`**; el subproceso corre bajo tu usuario de Windows limitado por tiempo de espera (`timeout`) y confirmación en la UI para acciones irreversibles.
- **Dashboard remoto (`dashboard/server.py`):** corre en LAN sobre **HTTP `8000`** (redirige) y **HTTPS `8001`** (TLS autofirmado + AES-256-GCM). La detección del Firewall de Windows usa PowerShell (`Get-NetFirewallRule`), compatible con Windows en español y otros idiomas. La primera vez que abras *Remote Control* en la UI, Windows puede pedir una confirmación UAC para abrir los puertos `8000`/`8001`.
- **`core/cloud.py`:** módulo opcional exclusivo para desplegar un servidor remoto en VPS Linux (`systemd`/`ufw`); no se utiliza en la ejecución de escritorio en Windows.

---

## Problemas comunes en Windows

- **No se escucha o JARVIS no me oye:** abre **⚙ → Audio Devices** en el HUD y elige explícitamente tu micrófono y altavoces (usa el botón **TEST**). Asegúrate de que el micrófono tenga permiso en Privacidad de Windows.
- **El celular no conecta al Dashboard remoto:** verifica que tu red Wi-Fi esté configurada como **Privada** (*Configuración → Red e Internet → Propiedades*) y acepta la solicitud UAC al abrir *Remote Control* para abrir los puertos `8000`/`8001`.
- **`toggle_wifi` devuelve permiso denegado:** activar/desactivar adaptadores de red con `Disable-NetAdapter` requiere ejecutar PowerShell como Administrador en Windows 11.
- **Error de política de ejecución al correr `.\run.ps1`:** ejecuta `powershell -ExecutionPolicy Bypass -File .\run.ps1` o habilita `Set-ExecutionPolicy -Scope CurrentUser RemoteSigned`.
