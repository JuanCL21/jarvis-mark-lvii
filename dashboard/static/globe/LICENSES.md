# Licencias y procedencia de assets locales (`dashboard/static/globe/`)

Todos los recursos se sirven localmente desde el dashboard de JARVIS sin CDN externos.

| Archivo | Versión / resolución | Origen | Licencia |
|---|---|---|---|
| `vendor/three.module.min.js` | Three.js `0.169.0` (ES Module) | `https://cdn.jsdelivr.net/npm/three@0.169.0/build/three.module.min.js` | MIT (`vendor/THREE_LICENSE.txt`) |
| `vendor/OrbitControls.js` | Three.js `0.169.0` (`examples/jsm/controls`) | `https://cdn.jsdelivr.net/npm/three@0.169.0/examples/jsm/controls/OrbitControls.js` | MIT (`vendor/THREE_LICENSE.txt`) |
| `data/countries-110m.json` | `world-atlas@2.0.2` (Natural Earth 1:110m) | `https://cdn.jsdelivr.net/npm/world-atlas@2.0.2/countries-110m.json` | ISC (`world-atlas`) / Dominio Público (Natural Earth) |
| `data/names_es.json` | 177 territorios (ISO-3166-1 + IANA tz) | Generado para JARVIS | Propio del proyecto |
| `textures/earth_day_2048.jpg` | 2048×1024 px JPEG (512 KB) | NASA Visible Earth Blue Marble vía Three.js `r169` (`examples/textures/planets/earth_atmos_2048.jpg`) | Dominio Público (NASA) / MIT (Three.js) |
| `textures/earth_night_2048.jpg` | 2048×1024 px JPEG (188 KB, optimizado desde PNG) | NASA Earth Observatory Black Marble vía Three.js `r169` (`examples/textures/planets/earth_lights_2048.png`) | Dominio Público (NASA) / MIT (Three.js) |
| `flags/*.svg` | `flag-icons@7.2.3` (4×3 SVG minificados, solo países de Natural Earth 110m) | `https://cdn.jsdelivr.net/npm/flag-icons@7.2.3/flags/4x3/` | MIT (`flags/FLAG_ICONS_LICENSE.txt`) |
