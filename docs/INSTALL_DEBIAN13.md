# Instalación en Linux Debian 13 (Trixie)

Guía de despliegue de **JARVIS Mark-LVII** en **Debian 13 (Trixie)** tanto en modo **Servidor / Headless (`--headless`)** como en **Escritorio completo (`PyQt6`)**.

> **Nota sobre PEP 668 y Python 3.13 en Debian 13:** Debian 13 incluye Python 3.13 en el sistema con entorno gestionado externamente (`EXTERNALLY-MANAGED`). `run.sh` utiliza [`uv`](https://docs.astral.sh/uv/) para aprovisionar automáticamente un entorno aislado `.venv` con **Python 3.11**, sin tocar el Python del sistema ni requerir `sudo pip`.

---

## 1. Dependencias del sistema (`apt`)

### Opción A — Instalación mínima Headless / Servidor (`--headless`)
Ideal para VPS, mini-PC o servidor doméstico sin entorno gráfico (ejecuta el motor `asyncio`, `DashboardServer`, `RoutineEngine`, `WorldIntelService` y plugins; audio local opcional si hay tarjeta de sonido):

```bash
sudo apt update
sudo apt install -y \
  curl ca-certificates git \
  libportaudio2 ffmpeg
```

*(Opcional si el servidor tiene salida de audio PipeWire/PulseAudio para rampa de volumen):*
```bash
sudo apt install -y wireplumber pulseaudio-utils
```

### Opción B — Instalación Desktop completa (HUD PyQt6)
Incluye todas las librerías nativas de audio, vídeo, bandeja, portapapeles, notificaciones de escritorio y backend Qt6 XCB/Wayland en Debian 13:

```bash
sudo apt update
sudo apt install -y \
  curl ca-certificates git \
  libportaudio2 ffmpeg \
  libxcb-cursor0 libegl1 libgl1 libxkbcommon0 libxkbcommon-x11-0 libdbus-1-3 \
  libxcb-icccm4 libxcb-image0 libxcb-keysyms1 libxcb-randr0 \
  libxcb-render-util0 libxcb-shape0 libxcb-xinerama0 libxcb-xkb1 \
  wireplumber pulseaudio-utils libnotify-bin xdg-utils
```

---

## 2. Instalar `uv` (gestor de Python 3.11 y paquetes)

Si aún no tienes `uv` en tu usuario:

```bash
curl -LsSf https://astral.sh/uv/install.sh | sh
source "$HOME/.local/bin/env" 2>/dev/null || export PATH="$HOME/.local/bin:$PATH"
```

---

## 3. Clonar, configurar y arrancar

```bash
git clone <URL_DEL_REPOSITORIO> jarvis-mark-lvii
cd jarvis-mark-lvii
chmod +x run.sh
```

Configura tu clave de API (mediante `.env` o desde el asistente visual en Desktop):

```bash
cp .env.example .env 2>/dev/null || touch .env
# Edita .env y añade: GEMINI_API_KEY=tu_clave_aqui
chmod 600 .env
```

### Arranque en Escritorio (PyQt6 HUD)
```bash
./run.sh
```

### Arranque en Servidor / Headless (sin X11 ni Wayland)
```bash
./run.sh --headless
```
*(Si `DISPLAY` y `WAYLAND_DISPLAY` no están definidos en Linux, JARVIS activa automáticamente el modo `HeadlessUI` aunque no se pase `--headless`).*

- **Rutas XDG en Linux:**
  - Datos y perfiles: `${XDG_DATA_HOME:-~/.local/share}/jarvis/`
  - Caché pública: `${XDG_CACHE_HOME:-~/.cache}/jarvis/`
  - Logs de ejecución: `${XDG_DATA_HOME:-~/.local/share}/jarvis/logs/jarvis.log`
  - Lock de instancia única: `${XDG_RUNTIME_DIR:-/tmp}/jarvis-<uid>.lock`
