# JARVIS Mark-LVII — Guía para Windows 10/11

Esta guía documenta cómo instalar, configurar, probar y ejecutar **JARVIS Mark-LVII** de forma nativa en Windows (ramas `windows-port` / `mejoras`), manteniendo compatibilidad con Linux y macOS.

---

## Requisitos

- **Windows 10 / 11** (64 bits)
- **Python 3.11 – 3.13** (recomendado 3.11) o **[uv](https://docs.astral.sh/uv/)**
- **Micrófono y altavoces** con permiso habilitado en *Configuración → Privacidad y seguridad → Micrófono → Permitir que las aplicaciones de escritorio accedan al micrófono*
- *(Opcional)* **Git for Windows** (si deseas ejecutar scripts `.sh` vía `code_helper`)
- *(Opcional)* **Ollama / LM Studio** si quieres usar el modo 100 % local

---

## Instalación desde cero

En una terminal de PowerShell dentro de la carpeta del proyecto:

```powershell
Set-ExecutionPolicy -Scope CurrentUser RemoteSigned   # solo una vez si PowerShell bloquea scripts
.\setup.ps1 -CreateDesktopShortcut
```

`setup.ps1` realiza automáticamente:
1. Creación del entorno virtual local `.venv` (Python 3.11).
2. Instalación de `requirements.txt` (incluyendo paquetes exclusivos de Windows: `pywin32`, `pycaw`, `comtypes`, `wmi`, `pywinauto`, `winotify`, `nvidia-ml-py`).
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

## Cómo iniciar y logs

```powershell
.\run.ps1
```

O haz doble clic en el acceso directo **JARVIS** del Escritorio (ejecuta `run.ps1` con `-WindowStyle Hidden`).

- **Logs automáticos:** cada ejecución guarda su salida completa en `logs\jarvis_YYYYMMDD_HHMMSS.log` (conserva los últimos 20 archivos; la carpeta `logs\` está en `.gitignore`).
- **Aviso de errores en arranque oculto:** si falta `.venv` o `main.py` termina con error, `run.ps1` muestra una **notificación de Windows** con el resumen del error y la ruta del log.
- **Instancia única:** si JARVIS ya está abierto y lo lanzas de nuevo, la segunda instancia trae al frente la ventana existente (incluso si estaba minimizada o en la bandeja) y sale automáticamente sin duplicar procesos ni chocar con el puerto del dashboard.

---

## Funcionalidades de escritorio en Windows

### Bandeja del sistema y botón cerrar (`X`)
- JARVIS muestra un ícono en la **bandeja del sistema** (`config\jarvis.ico`) con menú contextual:
  - **Mostrar / Ocultar JARVIS** (también con clic o doble clic en el ícono).
  - **Silenciar / Activar micrófono** (sincronizado con el HUD; el ícono de la bandeja cambia mostrando una insignia roja cuando está silenciado).
  - **Abrir dashboard** (abre el dashboard local en tu navegador).
  - **Salir** (siempre realiza un cierre real limpio).
- En **⚙ → `CLOSE ACTION: TRAY / EXIT`** puedes elegir qué hace el botón **X** de la ventana:
  - **Por defecto (`TRAY`):** oculta JARVIS a la bandeja del sistema en modo bajo consumo.
  - **`EXIT`:** cierra JARVIS por completo.

### Cierre rápido y respaldo de sesión
- Al cerrar de verdad (**Salir** en la bandeja o **X** con modo `EXIT`), la ventana se oculta al instante y guarda el resumen de sesión con un techo máximo de **8 s**.
- Si Gemini no responde en ese tiempo, la conversación cruda se guarda en `memory\pending_session.json` (gitignored) y se resume automáticamente en el siguiente arranque, sin dejar procesos `python.exe` colgados.

### Modo bajo consumo al minimizar u ocultar
- Al minimizar la ventana o enviarla a la bandeja del sistema, JARVIS pausa el render del orbe/cara (`60 FPS → 0 FPS`), detiene animaciones auxiliares y reduce los medidores CPU/RAM/GPU a **1 actualización cada 5 s** (reduciendo el CPU de la interfaz en más de un 90 %).
- El micrófono, Gemini Live, el dashboard y las rutinas siguen activos en segundo plano; al restaurar la ventana todo vuelve al instante.

### Auto-inicio con Windows (opcional)
- Actívalo o desactívalo desde **⚙ → `AUTO-START: OFF / ON`** (desactivado por defecto).
- Crea o elimina un acceso directo `JARVIS.lnk` dentro de la carpeta **Inicio del usuario** (`%APPDATA%\Microsoft\Windows\Start Menu\Programs\Startup`) apuntando a `run.ps1` oculto — sin tareas programadas ni privilegios de administrador.

### Audio, pantalla y Wi-Fi en Windows
- **Dispositivos de audio (`core/audio_devices.py`):** filtra automáticamente pseudo-dispositivos de Windows en cualquier idioma (*Asignador de sonido Microsoft*, *Controlador primario de captura de sonido*, *Microsoft Sound Mapper*, *Primary Sound Capture Driver*, etc.) y deja primero el dispositivo predeterminado real de Windows.
- **Captura de pantalla (`actions/screen_processor.py`):** usa una cadena con respaldos automáticos: `mss` → `PIL.ImageGrab` → PowerShell/.NET (`CopyFromScreen`).
- **`toggle_wifi` (`actions/computer_settings.py`):** si Windows no corre con privilegios de administrador, JARVIS avisa por voz y texto y solicita elevación UAC (`Start-Process -Verb RunAs`) únicamente para ese comando de adaptador de red.

---

## Globo e inteligencia mundial

JARVIS incluye un **Globo 3D de Inteligencia Mundial** local (`/globe` en el dashboard, 100 % sin CDN) respaldado por un único servicio en segundo plano (`core/world_intel/`) que alimenta tanto la interfaz visual como la herramienta de voz `world_intel`.

### Cómo abrirlo
- **Desde el HUD:** abre el panel **CONTROLS** y pulsa **`🌐 GLOBO`**. Se abre tu navegador automáticamente mediante un enlace de inicio de sesión de un solo uso válido por 60 s solo en `127.0.0.1`.
- **Por voz:** dile *"Jarvis, muéstrame Japón en el globo"*. Si ya tienes una pestaña de `/globe` abierta, JARVIS la gira hacia el país en tiempo real por WebSocket sin abrir una pestaña nueva; si está cerrada, la abre enfocada directamente en ese país.

### Frases de voz útiles
- **Resumen de país:** *"Jarvis, dame un resumen de Colombia"* (hora local, PIB, inflación, tipo de cambio, hasta 5 titulares y eventos cercanos; los enlaces completos aparecen en el panel de contenido del HUD).
- **Economía:** *"Jarvis, cómo está la economía de Alemania"*.
- **Sismos recientes:** *"Jarvis, qué sismos de magnitud mayor a 5 hubo hoy"*.
- **Desastres activos:** *"Jarvis, hay alertas de desastres activas ahora mismo"*.
- **Noticias temáticas:** *"Jarvis, qué noticias hay sobre energía solar"*.
- **Enfocar el globo:** *"Jarvis, enfoca el globo en Brasil"*.

### Cómo crear y gestionar alertas vigiladas
Las alertas vigiladas corren en Python puro (sin despertar al modelo de IA ni gastar tokens) únicamente cuando tienes al menos una regla configurada:
- **Crear alerta por voz:** *"Jarvis, avísame si hay un sismo de más de 6 en Colombia aunque sea de noche"* o *"Jarvis, envíame un aviso al celular si hay una alerta roja de desastre en Japón"*.
  - Antes de guardarla, JARVIS muestra un **banner de confirmación** en el HUD describiendo exactamente la regla en español.
  - Canales de entrega (`deliver`): `voice` (voz en el PC), `notify` (notificación de Windows), `both` (voz + Windows), `phone` (celular vía `ntfy`) o `all` (todos).
  - Respetan tus `quiet_hours` de `memory\routines.json` salvo que actives el permiso explícito para avisar en horas silenciosas.
  - Cada evento se deduplica por ID en `memory\world_cache\alerted.json` (retención de 7 días) para no repetir avisos.
- **Consultar alertas:** *"Jarvis, qué alertas mundiales tengo activas"*.
- **Eliminar alerta:** *"Jarvis, elimina la alerta `<ID>`"*.

> **Importante:** las alertas vigiladas solo funcionan mientras el **PC esté encendido** y **JARVIS esté abierto o minimizado en la bandeja del sistema**. Si apagas el equipo o cierras JARVIS por completo, no se emitirán avisos hasta que vuelva a arrancar.

### Cómo configurar avisos al celular (`ntfy`)
1. Instala la app gratuita **ntfy** en tu teléfono (Android o iOS).
2. En el HUD de JARVIS, abre **⚙ SETUP → `📱 AVISOS AL CELULAR`**.
3. Escanea el **código QR** desde la app (o suscríbete manualmente al tema privado `jarvis-...` generado aleatoriamente con 24 caracteres de alta entropía).
4. Pulsa **`Probar notificación`** para confirmar que el aviso llega a tu celular.
5. *(Opcional)* Si usas un servidor `ntfy` propio o cuenta autenticada, puedes definir `"ntfy_server"` y `"ntfy_token"` en `config\api_keys.json`. Los avisos usan prioridad `5` (*urgent*) para sismos `≥ M6.5` o alertas rojas GDACS, y `4` (*high*) para el resto, construidos exclusivamente con datos estructurados y sin información personal.

### Fuentes de datos y límites
Todas las consultas pasan por el backend local (máx. 4 peticiones simultáneas globales y 1 por fuente, timeout 8 s, caché en memoria y disco en `memory\world_cache\` con respaldo *stale* si una fuente falla):
- **Sismos:** USGS (`2.5_day` + `4.5_week`, TTL **60 s**), con respaldo automático a **EMSC** tras 2 fallos seguidos.
- **Desastres globales:** GDACS GeoJSON con respaldo RSS (TTL **10 min**). Los sismos reportados por GDACS y USGS/EMSC se deduplican automáticamente.
- **Noticias por país o tema:** Google News RSS (TTL **15 min**; idioma configurable con `"world_news_lang"`, por defecto `"es-419"`).
- **Economía:** Banco Mundial — PIB e inflación del último año publicado (TTL **24 h**; los datos macroeconómicos pueden tener rezago anual).
- **Divisas:** `open.er-api.com` (con atribución en la interfaz) y respaldo **Frankfurter** (TTL **12 h**).
- **Seguridad:** todos los textos externos se escapan en el navegador (`textContent`, nunca `innerHTML`) y llegan al modelo de voz envueltos en `outcome.untrusted()`.

---

## Pruebas automáticas (`pytest`)

Para ejecutar la suite completa de pruebas offline (las 20 acciones con mocks, rutas `%APPDATA%`, filtro de audio, `TaskStore`, memoria sobre copia temporal, `pending_session.json`, seguridad del dashboard, inteligencia mundial y alertas, instancia única, modo bajo consumo, bandeja y auto-inicio):

```powershell
.\tests.ps1
# o con detalle:
.\tests.ps1 -v
```

Los tests nunca modifican `memory\long_term.json` ni `config\api_keys.json` reales.

---

## Datos de usuario y modelos en Windows

- **Datos de usuario (recordatorios y perfiles de navegador):** se guardan en `%APPDATA%\Jarvis` (`reminders\` y `profiles\`). Si existían archivos previos en `~\.jarvis` o `~\.jarvis_profiles`, se migran automáticamente sin borrar los originales.
- **Modelos Kokoro-ONNX:** se almacenan en `models\kokoro\` (`kokoro-v1.0.int8.onnx` + `voices-v1.0.bin`, ~115 MB en total). Puedes cambiar la ubicación con `JARVIS_MODELS_DIR` en `.env`.
- **Memoria a largo plazo:** `memory\long_term.json` (se conserva intacta; no se versiona en Git).

---

## Seguridad del dashboard y diferencias respecto a Linux

- **Dashboard remoto (`dashboard/server.py`):**
  - **Por defecto escucha solo en `127.0.0.1:8000`** (no expuesto en la red local).
  - Para habilitar acceso desde el celular en tu LAN, agrega `"dashboard_lan": true` en `config\api_keys.json`. En modo LAN, **HTTPS es obligatorio en el puerto `8001`** con certificado autofirmado (`config\certs\`, generado automáticamente; el puerto `8000` redirige a HTTPS). Si no se pueden crear certificados, rehúsa exponer HTTP en LAN y vuelve a `127.0.0.1`.
  - Autenticación mediante **claves efímeras de un solo uso en memoria** (nunca en texto plano en config) y **límite de intentos** (6 fallos → bloqueo HTTP `429` durante 5 min en `/login` y `/auto-login`).
  - Las reglas de firewall de Windows agregadas al abrir *Remote Control* en modo LAN aplican exclusivamente al perfil **`private`** (`profile=private`).
- **Ejecución de código (`actions/code_helper.py` y `actions/dev_agent.py`):** a diferencia de Linux con `bubblewrap`/`bwrap`, en Windows los scripts corren mediante `subprocess.run(..., cwd=carpeta_aislada, timeout=...)` con validación de rutas peligrosas (`core/code_checks.py`) y confirmación en la UI para acciones irreversibles.
- **`core/cloud.py`:** módulo opcional exclusivo para desplegar en VPS Linux (`systemd`/`ufw`); no se usa en escritorio Windows.

---

## Problemas comunes en Windows

- **No se escucha o JARVIS no me oye:** abre **⚙ → Audio Devices** en el HUD, verifica que aparezca tu micrófono/altavoces reales (sin pseudo-dispositivos) y usa el botón **TEST**. Confirma también el permiso de micrófono en Privacidad de Windows.
- **El celular no conecta al Dashboard remoto:** asegúrate de tener `"dashboard_lan": true` en `config\api_keys.json`, que tu red en Windows sea **Privada** y acepta la solicitud UAC al abrir *Remote Control* (solo perfil privado).
- **Error de política de ejecución al correr `.\run.ps1` o `.\tests.ps1`:** ejecuta `powershell -ExecutionPolicy Bypass -File .\run.ps1` o habilita `Set-ExecutionPolicy -Scope CurrentUser RemoteSigned`.
