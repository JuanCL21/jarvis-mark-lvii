/**
 * dashboard/static/globe/globe.js — 3D World Intel Globe (G2 + G3)
 *
 * G2 base invariants preserved:
 * - Single WebGLRenderer, pixelRatio <= 1.5, SphereGeometry(50, 64, 64).
 * - Single day/night shader (sun updated every 60 s; night lights only on dark side).
 * - Render-on-demand: 0 frames when idle without active pulses or when document.hidden;
 *   <= 30 FPS throttled loop when recent (<24h) quake pulses are visible.
 * - Borders in 1 LineSegments, highlight in 1 disposable LineSegments.
 * - Analytical ray-sphere picking -> marker picking -> country point-in-polygon.
 * - Click vs drag (< 5 px), north-up spherical slerp camera, zero per-frame allocations.
 *
 * G3 additions:
 * - InstancedMesh layers for Quakes (1 draw call) and Disasters (1 draw call, 6-icon atlas).
 * - Periodic refresh (60 s quakes, 10 min disasters) paused when document.hidden.
 * - Full country panel: local 4x3 SVG flag, economy, FX, nearby events (<500km), <=8 news,
 *   native=1 toggle, SpeechSynthesis es-* TTS, AbortController, loading skeleton, textContent-only.
 * - Search with NFD normalization + Spanish autocomplete + collapsible alphabetical country list.
 */
import * as THREE from 'three';
import { OrbitControls } from '/globe/vendor/OrbitControls.js';
import {
  DISASTER_TYPE_LABELS,
  GlobeLayers,
  formatRelativeTime,
  parseAlertLevel,
  parseDisasterType,
  parseQuakeDepthKm,
  parseQuakeMag,
} from '/globe/layers.js';

// ── Auth gate (same sessionStorage pattern as app.html) ──────────────────────
const _authToken = sessionStorage.getItem('jarvis_token');
if (!_authToken) {
  location.replace('/login');
  throw new Error('Not authenticated');
}

function authHeaders() {
  return { Authorization: `Bearer ${_authToken}` };
}

// ── Constants & pre-allocated scratch objects ────────────────────────────────
const EARTH_RADIUS = 50.0;
const BORDER_RADIUS = 50.08;
const HIGHLIGHT_RADIUS = 50.15;
const DEFAULT_CAM_DIST = 165.0;
const CLICK_MAX_DRAG_PX = 5.0;
const DAMPING_MAX_MS = 1500.0;
const PULSE_INTERVAL_MS = 40.0; // ~25 FPS cap (strictly <= 30 FPS)
const QUAKE_REFRESH_MS = 60000;
const DISASTER_REFRESH_MS = 600000;
const DEG2RAD = Math.PI / 180.0;
const RAD2DEG = 180.0 / Math.PI;

const _vSun = new THREE.Vector3(1, 0, 0);
const _vRayOrigin = new THREE.Vector3();
const _vRayDir = new THREE.Vector3();
const _vHit = new THREE.Vector3();
const _vNdc = new THREE.Vector3();
const _vStartDir = new THREE.Vector3();
const _vTargetDir = new THREE.Vector3();
const _vCurDir = new THREE.Vector3();
const _vPrevCamPos = new THREE.Vector3();
const _qStart = new THREE.Quaternion();
const _qTarget = new THREE.Quaternion();
const _qCur = new THREE.Quaternion();
const _vTmpA = new THREE.Vector3();
const _vTmpB = new THREE.Vector3();
const _vUp = new THREE.Vector3(0, 1, 0);

// ── Day/Night Single Shader ──────────────────────────────────────────────────
const EARTH_VERT = /* glsl */ `
  varying vec2 vUv;
  varying vec3 vNormalW;
  varying vec3 vPosW;

  void main() {
    vUv = uv;
    vec4 wp = modelMatrix * vec4(position, 1.0);
    vPosW = wp.xyz;
    vNormalW = normalize(mat3(modelMatrix) * normal);
    gl_Position = projectionMatrix * viewMatrix * wp;
  }
`;

const EARTH_FRAG = /* glsl */ `
  uniform sampler2D uDayTex;
  uniform sampler2D uNightTex;
  uniform vec3 uSunDir;

  varying vec2 vUv;
  varying vec3 vNormalW;
  varying vec3 vPosW;

  void main() {
    vec3 N = normalize(vNormalW);
    vec3 L = normalize(uSunDir);
    vec3 V = normalize(cameraPosition - vPosW);

    float ndl = dot(N, L);
    float dayMask = smoothstep(-0.16, 0.22, ndl);
    float diffuse = max(ndl, 0.0);

    vec3 dayTex = texture2D(uDayTex, vUv).rgb;
    vec3 nightTex = texture2D(uNightTex, vUv).rgb;

    vec3 dayCol = dayTex * (0.14 + 0.96 * diffuse);
    vec3 nightBase = dayTex * vec3(0.035, 0.055, 0.10);
    vec3 cityLights = nightTex * vec3(1.25, 0.96, 0.62) * 1.15;
    vec3 nightCol = nightBase + cityLights;

    vec3 color = mix(nightCol, dayCol, dayMask);

    float rim = pow(1.0 - max(dot(N, V), 0.0), 3.2);
    vec3 atmo = vec3(0.18, 0.56, 0.98) * rim * (0.28 + 0.55 * dayMask);
    color += atmo;

    gl_FragColor = vec4(color, 1.0);
  }
`;

// ── Pure utility helpers ─────────────────────────────────────────────────────
function normalizeNFD(str) {
  return String(str || '')
    .normalize('NFD')
    .replace(/[\u0300-\u036f]/g, '')
    .toLowerCase()
    .trim();
}

function latLonToVec3Out(lat, lon, r, out) {
  const phi = (90.0 - lat) * DEG2RAD;
  const theta = (lon + 180.0) * DEG2RAD;
  const sinPhi = Math.sin(phi);
  out.set(
    -r * sinPhi * Math.cos(theta),
    r * Math.cos(phi),
    r * sinPhi * Math.sin(theta)
  );
  return out;
}

function updateSunVector(out) {
  const now = new Date();
  const utcHours =
    now.getUTCHours() + now.getUTCMinutes() / 60.0 + now.getUTCSeconds() / 3600.0;
  const sunLon = (12.0 - utcHours) * 15.0;
  const startOfYear = Date.UTC(now.getUTCFullYear(), 0, 1);
  const dayOfYear = Math.floor((now.getTime() - startOfYear) / 86400000);
  const decl = -23.44 * Math.cos(((2.0 * Math.PI) / 365.0) * (dayOfYear + 10));
  return latLonToVec3Out(decl, sunLon, 1.0, out).normalize();
}

function formatCountryTime(tz, fallbackLon) {
  const now = new Date();
  if (tz) {
    try {
      return new Intl.DateTimeFormat('en-GB', {
        timeZone: tz,
        hour: '2-digit',
        minute: '2-digit',
        hour12: false,
      }).format(now);
    } catch (_) {}
  }
  const offsetH = Math.round((fallbackLon || 0) / 15.0);
  const d = new Date(now.getTime() + (now.getTimezoneOffset() * 60 + offsetH * 3600) * 1000);
  return `${String(d.getHours()).padStart(2, '0')}:${String(d.getMinutes()).padStart(2, '0')}`;
}

function formatGdp(val, year) {
  if (typeof val !== 'number' || Number.isNaN(val)) return 'N/D';
  let txt;
  if (val >= 1e12) txt = `$${(val / 1e12).toFixed(2)} T`;
  else if (val >= 1e9) txt = `$${(val / 1e9).toFixed(1)} B`;
  else if (val >= 1e6) txt = `$${(val / 1e6).toFixed(1)} M`;
  else txt = `$${val.toFixed(0)}`;
  return year ? `${txt} (${year})` : txt;
}

function formatAgeMinutes(updatedMs) {
  if (!updatedMs) return '—';
  const mins = Math.max(0, Math.floor((Date.now() - updatedMs) / 60000));
  return mins === 0 ? 'hace <1 min' : `hace ${mins} min`;
}

function isSafeHttpUrl(url) {
  if (!url) return false;
  try {
    const u = new URL(String(url));
    return u.protocol === 'https:' || u.protocol === 'http:';
  } catch (_) {
    return false;
  }
}

function renderFlagInto(container, iso2) {
  container.replaceChildren();
  const code = String(iso2 || '').trim().toUpperCase();
  const fallback = () => {
    container.replaceChildren();
    const span = document.createElement('span');
    span.className = 'flag-fallback';
    span.textContent = code || '??';
    container.appendChild(span);
  };
  if (code.length !== 2) {
    fallback();
    return;
  }
  const img = document.createElement('img');
  img.className = 'flag-img';
  img.alt = code;
  img.width = 36;
  img.height = 27;
  img.src = `/globe/flags/${code.toLowerCase()}.svg`;
  img.addEventListener('error', fallback, { once: true });
  container.appendChild(img);
}

// ── SpeechSynthesis (best es-* voice, toggle start/stop) ─────────────────────
function pickBestSpanishVoice() {
  if (!('speechSynthesis' in window)) return null;
  const voices = window.speechSynthesis.getVoices() || [];
  const esVoices = voices.filter((v) => String(v.lang || '').toLowerCase().startsWith('es'));
  if (!esVoices.length) return null;
  const rank = (v) => {
    const lang = String(v.lang || '').toLowerCase();
    const name = String(v.name || '').toLowerCase();
    let score = 0;
    if (name.includes('natural') || name.includes('neural') || name.includes('online')) score += 40;
    if (lang === 'es-co' || lang === 'es-419') score += 30;
    else if (lang === 'es-mx' || lang === 'es-us') score += 20;
    else if (lang === 'es-es') score += 15;
    if (v.localService) score += 5;
    return score;
  };
  esVoices.sort((a, b) => rank(b) - rank(a));
  return esVoices[0];
}

// ── Pure-JS TopoJSON decoder ─────────────────────────────────────────────────
function decodeTopoJSON(topo, namesEs) {
  const scale = topo.transform ? topo.transform.scale : [1, 1];
  const translate = topo.transform ? topo.transform.translate : [0, 0];

  const decodedArcs = topo.arcs.map((arc) => {
    const pts = new Array(arc.length);
    let x = 0;
    let y = 0;
    for (let i = 0; i < arc.length; i++) {
      x += arc[i][0];
      y += arc[i][1];
      pts[i] = [x * scale[0] + translate[0], y * scale[1] + translate[1]];
    }
    return pts;
  });

  function ringFromArcIds(arcIds) {
    const ring = [];
    for (let i = 0; i < arcIds.length; i++) {
      const idx = arcIds[i];
      const arc = idx >= 0 ? decodedArcs[idx] : decodedArcs[~idx];
      if (!arc) continue;
      if (idx >= 0) {
        const start = i === 0 ? 0 : 1;
        for (let j = start; j < arc.length; j++) ring.push(arc[j]);
      } else {
        const start = i === 0 ? arc.length - 1 : arc.length - 2;
        for (let j = start; j >= 0; j--) ring.push(arc[j]);
      }
    }
    return ring;
  }

  const countries = [];
  const geoms = topo.objects.countries.geometries;

  for (let gIdx = 0; gIdx < geoms.length; gIdx++) {
    const g = geoms[gIdx];
    const props = g.properties || {};
    const rawKey = g.id != null ? String(g.id) : String(props.name || '');
    const meta = namesEs[rawKey] || namesEs[props.name] || {};

    const polygons = [];
    if (g.type === 'Polygon') {
      polygons.push(g.arcs.map(ringFromArcIds));
    } else if (g.type === 'MultiPolygon') {
      for (let p = 0; p < g.arcs.length; p++) {
        polygons.push(g.arcs[p].map(ringFromArcIds));
      }
    }

    const polyBboxes = [];
    let bestArea = -1;
    let mainCenterLon = 0;
    let mainCenterLat = 0;
    let mainSpan = 12;

    for (let p = 0; p < polygons.length; p++) {
      const outer = polygons[p][0];
      if (!outer || outer.length < 3) {
        polyBboxes.push([181, 91, -181, -91]);
        continue;
      }
      let minLon = 180;
      let maxLon = -180;
      let minLat = 90;
      let maxLat = -90;
      for (let k = 0; k < outer.length; k++) {
        const lon = outer[k][0];
        const lat = outer[k][1];
        if (lon < minLon) minLon = lon;
        if (lon > maxLon) maxLon = lon;
        if (lat < minLat) minLat = lat;
        if (lat > maxLat) maxLat = lat;
      }
      polyBboxes.push([minLon, minLat, maxLon, maxLat]);
      const spanLon = maxLon - minLon;
      const spanLat = maxLat - minLat;
      const areaApprox = (spanLon > 260 ? 20 : spanLon) * spanLat;
      if (areaApprox > bestArea) {
        bestArea = areaApprox;
        mainCenterLon = spanLon > 260 ? 178.0 : (minLon + maxLon) * 0.5;
        mainCenterLat = (minLat + maxLat) * 0.5;
        mainSpan = Math.max(spanLon > 260 ? 25 : spanLon, spanLat);
      }
    }

    const nameEs = meta.name_es || props.name || rawKey;
    countries.push({
      key: rawKey,
      iso2: meta.iso2 || '',
      nameEs,
      nameNorm: normalizeNFD(nameEs),
      tz: meta.tz || '',
      polygons,
      polyBboxes,
      centerLat: mainCenterLat,
      centerLon: mainCenterLon,
      span: mainSpan,
    });
  }

  countries.sort((a, b) => a.nameEs.localeCompare(b.nameEs, 'es'));
  return countries;
}

function pointInRing(lon, lat, ring) {
  let inside = false;
  for (let i = 0, j = ring.length - 1; i < ring.length; j = i++) {
    const xi = ring[i][0];
    const yi = ring[i][1];
    const xj = ring[j][0];
    const yj = ring[j][1];
    if (Math.abs(xi - xj) > 180) continue;
    const intersect =
      yi > lat !== yj > lat && lon < ((xj - xi) * (lat - yi)) / (yj - yi + 1e-12) + xi;
    if (intersect) inside = !inside;
  }
  return inside;
}

function findCountryAtLatLon(countries, lat, lon) {
  for (let i = 0; i < countries.length; i++) {
    const c = countries[i];
    const bboxes = c.polyBboxes;
    for (let p = 0; p < bboxes.length; p++) {
      const b = bboxes[p];
      if (lat < b[1] || lat > b[3] || lon < b[0] || lon > b[2]) continue;
      const rings = c.polygons[p];
      if (!rings || rings.length === 0) continue;
      if (pointInRing(lon, lat, rings[0])) {
        let inHole = false;
        for (let h = 1; h < rings.length; h++) {
          if (pointInRing(lon, lat, rings[h])) {
            inHole = true;
            break;
          }
        }
        if (!inHole) return c;
      }
    }
  }
  return null;
}

function buildBordersGeometry(countryList, radius) {
  let segmentCount = 0;
  for (let c = 0; c < countryList.length; c++) {
    const polys = countryList[c].polygons;
    for (let p = 0; p < polys.length; p++) {
      const rings = polys[p];
      for (let r = 0; r < rings.length; r++) {
        const ring = rings[r];
        for (let k = 0; k < ring.length - 1; k++) {
          if (Math.abs(ring[k][0] - ring[k + 1][0]) <= 180) segmentCount++;
        }
      }
    }
  }

  const positions = new Float32Array(segmentCount * 6);
  let ptr = 0;
  for (let c = 0; c < countryList.length; c++) {
    const polys = countryList[c].polygons;
    for (let p = 0; p < polys.length; p++) {
      const rings = polys[p];
      for (let r = 0; r < rings.length; r++) {
        const ring = rings[r];
        for (let k = 0; k < ring.length - 1; k++) {
          const p0 = ring[k];
          const p1 = ring[k + 1];
          if (Math.abs(p0[0] - p1[0]) > 180) continue;
          latLonToVec3Out(p0[1], p0[0], radius, _vTmpA);
          latLonToVec3Out(p1[1], p1[0], radius, _vTmpB);
          positions[ptr++] = _vTmpA.x;
          positions[ptr++] = _vTmpA.y;
          positions[ptr++] = _vTmpA.z;
          positions[ptr++] = _vTmpB.x;
          positions[ptr++] = _vTmpB.y;
          positions[ptr++] = _vTmpB.z;
        }
      }
    }
  }

  const geom = new THREE.BufferGeometry();
  geom.setAttribute('position', new THREE.BufferAttribute(positions, 3));
  return geom;
}

function easeInOutCubic(t) {
  return t < 0.5 ? 4 * t * t * t : 1 - Math.pow(-2 * t + 2, 3) / 2;
}

// ── Module state & exposed telemetry ─────────────────────────────────────────
const _stats = {
  framesRendered: 0,
  lastFrameMs: 0,
  fps: 0,
  drawCalls: 0,
  triangles: 0,
  textures: 0,
  geometries: 0,
};
window.__globeStats = _stats;

let _state = null;
let _cachedCountries = null;
let _cachedDataPromise = null;

function loadWorldData() {
  if (_cachedCountries) return Promise.resolve(_cachedCountries);
  if (!_cachedDataPromise) {
    _cachedDataPromise = Promise.all([
      fetch('/globe/data/countries-110m.json').then((r) => r.json()),
      fetch('/globe/data/names_es.json').then((r) => r.json()),
    ]).then(([topo, namesEs]) => {
      _cachedCountries = decodeTopoJSON(topo, namesEs);
      return _cachedCountries;
    });
  }
  return _cachedDataPromise;
}

function stopSpeech(btnEl) {
  if ('speechSynthesis' in window && window.speechSynthesis.speaking) {
    window.speechSynthesis.cancel();
  }
  if (btnEl) {
    btnEl.textContent = 'Escuchar';
    btnEl.classList.remove('active');
  }
}

export function destroyGlobe() {
  if (!_state) return;
  const s = _state;
  _state = null;

  stopSpeech(s.btnSpeak);
  if (s.countryAbort) s.countryAbort.abort();

  if (s.rafId) cancelAnimationFrame(s.rafId);
  if (s.hoverRafId) cancelAnimationFrame(s.hoverRafId);
  if (s.pulseTimer) clearTimeout(s.pulseTimer);
  if (s.sunInterval) clearInterval(s.sunInterval);
  if (s.clockInterval) clearInterval(s.clockInterval);
  if (s.ageInterval) clearInterval(s.ageInterval);
  if (s.quakeRefreshTimer) clearInterval(s.quakeRefreshTimer);
  if (s.disasterRefreshTimer) clearInterval(s.disasterRefreshTimer);
  if (s.wsReconnectTimer) clearTimeout(s.wsReconnectTimer);
  if (s.ws) {
    try {
      s.ws.onopen = null;
      s.ws.onmessage = null;
      s.ws.onclose = null;
      s.ws.onerror = null;
      s.ws.close();
    } catch (_) {}
    s.ws = null;
  }

  window.removeEventListener('resize', s.onResize);
  document.removeEventListener('visibilitychange', s.onVisibility);
  document.removeEventListener('click', s.onDocClick);
  s.stage.removeEventListener('pointerdown', s.onPointerDown);
  s.stage.removeEventListener('pointermove', s.onPointerMove);
  s.stage.removeEventListener('pointerup', s.onPointerUp);
  s.btnReset?.removeEventListener('click', s.onResetClick);
  s.btnCloseCard?.removeEventListener('click', s.onCloseCard);
  s.btnCloseMarker?.removeEventListener('click', s.onCloseMarker);
  s.toggleQuakes?.removeEventListener('change', s.onToggleQuakes);
  s.toggleDisasters?.removeEventListener('change', s.onToggleDisasters);
  s.searchInput?.removeEventListener('input', s.onSearchInput);
  s.searchInput?.removeEventListener('keydown', s.onSearchKeydown);
  s.btnToggleCountries?.removeEventListener('click', s.onToggleCountries);
  s.btnNativeNews?.removeEventListener('click', s.onNativeToggle);
  s.btnSpeak?.removeEventListener('click', s.onSpeakClick);

  s.controls.dispose();
  s.layers.dispose();

  if (s.highlightLines) {
    s.scene.remove(s.highlightLines);
    s.highlightLines.geometry.dispose();
  }
  s.highlightMat.dispose();

  if (s.bordersLines) {
    s.scene.remove(s.bordersLines);
    s.bordersLines.geometry.dispose();
  }
  s.bordersMat.dispose();

  s.earthGeo.dispose();
  s.earthMat.dispose();
  s.dayTex.dispose();
  s.nightTex.dispose();

  s.renderer.dispose();
  if (s.renderer.domElement.parentNode === s.stage) {
    s.stage.removeChild(s.renderer.domElement);
  }

  _stats.textures = 0;
  _stats.geometries = 0;
  _stats.drawCalls = 0;
  _stats.triangles = 0;
}

export function initGlobe() {
  if (_state) destroyGlobe();

  const stage = document.getElementById('globe-stage');
  const hoverNameEl = document.getElementById('hover-name');
  const coordsEl = document.getElementById('coords-readout');
  const statusEl = document.getElementById('status-readout');

  const cardEl = document.getElementById('country-card');
  const flagWrapEl = document.getElementById('country-flag-wrap');
  const nameEl = document.getElementById('country-name');
  const isoEl = document.getElementById('country-iso');
  const clockEl = document.getElementById('country-clock');
  const metricGdpEl = document.getElementById('metric-gdp');
  const metricCpiEl = document.getElementById('metric-cpi');
  const metricFxEl = document.getElementById('metric-fx');
  const metricFxAttrEl = document.getElementById('metric-fx-attr');
  const nearbyListEl = document.getElementById('nearby-list');
  const newsListEl = document.getElementById('country-news-list');
  const btnNativeNews = document.getElementById('btn-native-news');
  const btnSpeak = document.getElementById('btn-speak-news');

  const markerCardEl = document.getElementById('marker-card');
  const markerBadgeEl = document.getElementById('marker-badge');
  const markerTitleEl = document.getElementById('marker-title');
  const markerTimeEl = document.getElementById('marker-time');
  const markerSummaryEl = document.getElementById('marker-summary');
  const markerCoordsEl = document.getElementById('marker-coords');
  const markerLinkEl = document.getElementById('marker-link');

  const tooltipEl = document.getElementById('marker-tooltip');
  const ttBadgeEl = document.getElementById('tt-badge');
  const ttTimeEl = document.getElementById('tt-time');
  const ttTitleEl = document.getElementById('tt-title');
  const ttPlaceEl = document.getElementById('tt-place');

  const toggleQuakes = document.getElementById('toggle-quakes');
  const toggleDisasters = document.getElementById('toggle-disasters');
  const quakesCountEl = document.getElementById('quakes-count');
  const quakesAgeEl = document.getElementById('quakes-age');
  const quakesStaleEl = document.getElementById('quakes-stale');
  const disastersCountEl = document.getElementById('disasters-count');
  const disastersAgeEl = document.getElementById('disasters-age');
  const disastersStaleEl = document.getElementById('disasters-stale');

  const searchInput = document.getElementById('country-search');
  const searchDropdown = document.getElementById('search-dropdown');
  const countriesPanel = document.getElementById('countries-panel');
  const btnToggleCountries = document.getElementById('btn-toggle-countries');
  const countriesToggleLabel = document.getElementById('countries-toggle-label');
  const countriesToggleArrow = document.getElementById('countries-toggle-arrow');
  const countriesListEl = document.getElementById('countries-list');

  const btnReset = document.getElementById('btn-reset-view');
  const btnCloseCard = document.getElementById('btn-close-card');
  const btnCloseMarker = document.getElementById('btn-close-marker');

  const w = stage.clientWidth || window.innerWidth;
  const h = stage.clientHeight || window.innerHeight;

  const scene = new THREE.Scene();
  const camera = new THREE.PerspectiveCamera(42, w / h, 0.5, 800);
  camera.up.copy(_vUp);
  latLonToVec3Out(12.0, -68.0, DEFAULT_CAM_DIST, camera.position);
  camera.lookAt(0, 0, 0);

  const renderer = new THREE.WebGLRenderer({
    antialias: true,
    alpha: false,
    powerPreference: 'default',
  });
  renderer.setClearColor(0x020617, 1);
  renderer.setPixelRatio(Math.min(window.devicePixelRatio || 1, 1.5));
  renderer.setSize(w, h);
  stage.appendChild(renderer.domElement);

  const controls = new OrbitControls(camera, renderer.domElement);
  controls.enableDamping = true;
  controls.dampingFactor = 0.08;
  controls.enablePan = false;
  controls.rotateSpeed = 0.65;
  controls.zoomSpeed = 0.85;
  controls.minDistance = 68.0;
  controls.maxDistance = 300.0;
  controls.autoRotate = false;

  const requestRender = () => {
    if (!_state || document.hidden || _state.inRenderTick) return;
    _state.needsRender = true;
    if (_state.rafId === 0) {
      _state.rafId = requestAnimationFrame(renderTick);
    }
  };

  const texLoader = new THREE.TextureLoader();
  const dayTex = texLoader.load('/globe/textures/earth_day_2048.jpg', requestRender);
  dayTex.colorSpace = THREE.SRGBColorSpace;
  dayTex.anisotropy = 2;

  const nightTex = texLoader.load('/globe/textures/earth_night_2048.jpg', requestRender);
  nightTex.colorSpace = THREE.SRGBColorSpace;
  nightTex.anisotropy = 2;

  updateSunVector(_vSun);
  const earthGeo = new THREE.SphereGeometry(EARTH_RADIUS, 64, 64);
  const earthMat = new THREE.ShaderMaterial({
    vertexShader: EARTH_VERT,
    fragmentShader: EARTH_FRAG,
    uniforms: {
      uDayTex: { value: dayTex },
      uNightTex: { value: nightTex },
      uSunDir: { value: _vSun },
    },
  });
  scene.add(new THREE.Mesh(earthGeo, earthMat));

  const bordersMat = new THREE.LineBasicMaterial({
    color: 0x38bdf8,
    transparent: true,
    opacity: 0.28,
    depthWrite: false,
  });
  const highlightMat = new THREE.LineBasicMaterial({
    color: 0x00f0ff,
    transparent: true,
    opacity: 0.95,
    depthWrite: false,
  });

  const layers = new GlobeLayers(scene);

  const s = {
    stage,
    scene,
    camera,
    renderer,
    controls,
    layers,
    earthGeo,
    earthMat,
    dayTex,
    nightTex,
    bordersMat,
    bordersLines: null,
    highlightMat,
    highlightLines: null,
    countries: [],
    countryLiMap: new Map(),
    selected: null,
    selectedBrief: null,
    nativeMode: false,
    countryAbort: null,
    quakesUpdatedMs: 0,
    disastersUpdatedMs: 0,
    needsRender: true,
    inRenderTick: false,
    rafId: 0,
    hoverRafId: 0,
    pulseTimer: 0,
    pulseStartMs: performance.now(),
    pendingMoveX: 0,
    pendingMoveY: 0,
    downX: 0,
    downY: 0,
    pointerActive: false,
    isInteracting: false,
    dampingDeadline: 0,
    tweenActive: false,
    tweenStartMs: 0,
    tweenDurationMs: 750,
    tweenStartDist: DEFAULT_CAM_DIST,
    tweenTargetDist: DEFAULT_CAM_DIST,
    sunInterval: 0,
    clockInterval: 0,
    ageInterval: 0,
    quakeRefreshTimer: 0,
    disasterRefreshTimer: 0,
    fpsWindowStart: performance.now(),
    fpsWindowFrames: 0,
    btnReset,
    btnCloseCard,
    btnCloseMarker,
    toggleQuakes,
    toggleDisasters,
    searchInput,
    btnToggleCountries,
    btnNativeNews,
    btnSpeak,
    onResize: null,
    onVisibility: null,
    onDocClick: null,
    onPointerDown: null,
    onPointerMove: null,
    onPointerUp: null,
    onResetClick: null,
    onCloseCard: null,
    onCloseMarker: null,
    onToggleQuakes: null,
    onToggleDisasters: null,
    onSearchInput: null,
    onSearchKeydown: null,
    onToggleCountries: null,
    onNativeToggle: null,
    onSpeakClick: null,
  };
  _state = s;

  // ── Analytical ray-sphere picking ────────────────────────────────────────
  function pickSphereLatLon(clientX, clientY) {
    const rect = renderer.domElement.getBoundingClientRect();
    if (rect.width <= 0 || rect.height <= 0) return null;
    const nx = ((clientX - rect.left) / rect.width) * 2.0 - 1.0;
    const ny = -((clientY - rect.top) / rect.height) * 2.0 + 1.0;

    _vNdc.set(nx, ny, 0.5).unproject(camera);
    _vRayOrigin.copy(camera.position);
    _vRayDir.copy(_vNdc).sub(_vRayOrigin).normalize();

    const b = _vRayOrigin.dot(_vRayDir);
    const c = _vRayOrigin.dot(_vRayOrigin) - EARTH_RADIUS * EARTH_RADIUS;
    const disc = b * b - c;
    if (disc < 0.0) return null;

    const t = -b - Math.sqrt(disc);
    if (t < 0.0) return null;

    _vHit.copy(_vRayDir).multiplyScalar(t).add(_vRayOrigin);
    const ratioY = Math.max(-1.0, Math.min(1.0, _vHit.y / EARTH_RADIUS));
    const lat = Math.asin(ratioY) * RAD2DEG;
    let theta = Math.atan2(_vHit.z, -_vHit.x);
    if (theta < 0.0) theta += Math.PI * 2.0;
    const lon = theta * RAD2DEG - 180.0;
    return { lat, lon };
  }

  // ── Camera focus (north-up spherical slerp) ──────────────────────────────
  function flyToLatLon(lat, lon, targetDist) {
    _vStartDir.copy(camera.position).normalize();
    latLonToVec3Out(lat, lon, 1.0, _vTargetDir).normalize();
    _qStart.identity();
    _qTarget.setFromUnitVectors(_vStartDir, _vTargetDir);

    s.tweenStartDist = camera.position.length();
    s.tweenTargetDist = Math.max(controls.minDistance, Math.min(controls.maxDistance, targetDist));
    s.tweenStartMs = performance.now();
    s.tweenDurationMs = 750;
    s.tweenActive = true;
    requestRender();
  }

  function clearHighlight() {
    if (s.highlightLines) {
      scene.remove(s.highlightLines);
      s.highlightLines.geometry.dispose();
      s.highlightLines = null;
    }
  }

  // ── Tooltip & Marker Detail Card ─────────────────────────────────────────
  function hideTooltip() {
    tooltipEl.classList.add('hidden');
  }

  function showTooltip(ev, clientX, clientY) {
    if (ev.kind === 'quake') {
      const mag = parseQuakeMag(ev);
      const depth = parseQuakeDepthKm(ev);
      ttBadgeEl.textContent = `SISMO M${mag.toFixed(1)} · ${depth.toFixed(0)} km`;
    } else {
      const dtype = parseDisasterType(ev);
      const alert = parseAlertLevel(ev);
      ttBadgeEl.textContent = `${DISASTER_TYPE_LABELS[dtype] || dtype} · ${alert}`;
    }
    ttTimeEl.textContent = formatRelativeTime(ev.time);
    ttTitleEl.textContent = ev.title || 'Evento';
    ttPlaceEl.textContent = ev.country_iso2
      ? `${ev.country_iso2} · ${ev.lat?.toFixed(1)}°, ${ev.lon?.toFixed(1)}°`
      : `${ev.lat?.toFixed(1)}°, ${ev.lon?.toFixed(1)}°`;

    tooltipEl.classList.remove('hidden');
    const pad = 14;
    const tw = tooltipEl.offsetWidth || 240;
    const th = tooltipEl.offsetHeight || 72;
    const x = Math.min(window.innerWidth - tw - pad, clientX + 14);
    const y = Math.min(window.innerHeight - th - 36, clientY + 14);
    tooltipEl.style.left = `${Math.max(8, x)}px`;
    tooltipEl.style.top = `${Math.max(8, y)}px`;
  }

  function showMarkerCard(ev) {
    hideTooltip();
    stopSpeech(btnSpeak);
    cardEl.classList.add('hidden');
    if (s.clockInterval) {
      clearInterval(s.clockInterval);
      s.clockInterval = 0;
    }

    if (ev.kind === 'quake') {
      const mag = parseQuakeMag(ev);
      const depth = parseQuakeDepthKm(ev);
      markerBadgeEl.textContent = `SISMO M${mag.toFixed(1)}`;
      markerCoordsEl.textContent = `Profundidad: ${depth.toFixed(1)} km · LAT ${ev.lat?.toFixed(2)}° · LON ${ev.lon?.toFixed(2)}° · Fuente: ${String(ev.source || '').toUpperCase()}`;
    } else {
      const dtype = parseDisasterType(ev);
      const alert = parseAlertLevel(ev);
      const srcLabel = (Array.isArray(ev.sources) && ev.sources.length
        ? ev.sources.join(' + ')
        : (ev.source || 'GDACS')).toUpperCase();
      markerBadgeEl.textContent = `${DISASTER_TYPE_LABELS[dtype] || dtype} · ${alert}`;
      markerCoordsEl.textContent = `Alerta: ${ev.severity_text || alert} · LAT ${ev.lat?.toFixed(2)}° · LON ${ev.lon?.toFixed(2)}° · Fuente: ${srcLabel}`;
    }
    markerTitleEl.textContent = ev.title || 'Evento';
    markerTimeEl.textContent = `${formatRelativeTime(ev.time)} (${ev.time || ''})`;
    markerSummaryEl.textContent = ev.summary || ev.title || '';

    if (isSafeHttpUrl(ev.url)) {
      markerLinkEl.href = ev.url;
      markerLinkEl.classList.remove('hidden');
    } else {
      markerLinkEl.classList.add('hidden');
    }

    markerCardEl.classList.remove('hidden');
    if (typeof ev.lat === 'number' && typeof ev.lon === 'number') {
      flyToLatLon(ev.lat, ev.lon, Math.min(camera.position.length(), 115.0));
    }
  }

  // ── Country Panel rendering (textContent / createElement only) ───────────
  function renderNearbyEvents(events) {
    nearbyListEl.replaceChildren();
    if (!events || events.length === 0) {
      const p = document.createElement('div');
      p.className = 'empty-note';
      p.textContent = 'Sin sismos ni desastres registrados a < 500 km.';
      nearbyListEl.appendChild(p);
      return;
    }
    const maxShow = Math.min(events.length, 5);
    for (let i = 0; i < maxShow; i++) {
      const ev = events[i];
      const row = document.createElement('div');
      row.className = 'nearby-item';
      const titleSpan = document.createElement('span');
      titleSpan.className = 'nearby-title';
      titleSpan.textContent = ev.title || 'Evento';
      const tagSpan = document.createElement('span');
      tagSpan.className = 'nearby-tag';
      tagSpan.textContent = ev.severity_text || ev.kind;
      row.appendChild(titleSpan);
      row.appendChild(tagSpan);
      row.addEventListener('click', (e) => {
        e.stopPropagation();
        showMarkerCard(ev);
      });
      nearbyListEl.appendChild(row);
    }
  }

  function renderNewsList(articles) {
    newsListEl.replaceChildren();
    if (!articles || articles.length === 0) {
      const p = document.createElement('div');
      p.className = 'empty-note';
      p.textContent = 'No se encontraron noticias recientes para este país.';
      newsListEl.appendChild(p);
      return;
    }
    const maxShow = Math.min(articles.length, 8);
    for (let i = 0; i < maxShow; i++) {
      const art = articles[i];
      const card = document.createElement('article');
      card.className = 'news-card';

      const meta = document.createElement('div');
      meta.className = 'news-card-meta';
      const src = document.createElement('span');
      src.className = 'news-source';
      src.textContent = art.severity_text || art.source || 'Noticias';
      const tm = document.createElement('span');
      tm.className = 'news-time';
      tm.textContent = formatRelativeTime(art.time);
      meta.appendChild(src);
      meta.appendChild(tm);

      const title = document.createElement('div');
      title.className = 'news-title';
      title.textContent = art.title || '';

      card.appendChild(meta);
      card.appendChild(title);

      if (isSafeHttpUrl(art.url)) {
        const a = document.createElement('a');
        a.className = 'news-link';
        a.href = art.url;
        a.target = '_blank';
        a.rel = 'noopener noreferrer';
        a.textContent = 'Leer fuente ↗';
        card.appendChild(a);
      }
      newsListEl.appendChild(card);
    }
  }

  function showLoadingSkeleton() {
    metricGdpEl.textContent = '…';
    metricCpiEl.textContent = '…';
    metricFxEl.textContent = '…';
    metricFxAttrEl.textContent = '';
    newsListEl.replaceChildren();
    for (let i = 0; i < 3; i++) {
      const sk = document.createElement('div');
      sk.className = 'skeleton';
      newsListEl.appendChild(sk);
    }
  }

  async function fetchCountryBrief(country, nativeFlag) {
    if (!country || !country.iso2) {
      metricGdpEl.textContent = 'N/D';
      metricCpiEl.textContent = 'N/D';
      metricFxEl.textContent = 'N/D';
      renderNewsList([]);
      return;
    }
    if (s.countryAbort) s.countryAbort.abort();
    const ctrl = new AbortController();
    s.countryAbort = ctrl;

    showLoadingSkeleton();
    const q = nativeFlag ? '?native=1' : '';
    try {
      const resp = await fetch(`/api/world/country/${encodeURIComponent(country.iso2)}${q}`, {
        headers: authHeaders(),
        signal: ctrl.signal,
      });
      if (resp.status === 401) {
        location.replace('/login');
        return;
      }
      if (!resp.ok) throw new Error(`HTTP ${resp.status}`);
      const brief = await resp.json();
      if (_state !== s || s.selected !== country) return;
      s.selectedBrief = brief;

      const econ = brief.economy || {};
      metricGdpEl.textContent = formatGdp(econ.gdp, econ.year);
      metricCpiEl.textContent =
        typeof econ.inflation === 'number'
          ? `${econ.inflation.toFixed(2)}%${econ.year ? ` (${econ.year})` : ''}`
          : 'N/D';

      const fx = brief.fx || {};
      if (fx.currency && typeof fx.rate_vs_usd === 'number') {
        metricFxEl.textContent = `1 USD = ${fx.rate_vs_usd.toLocaleString('es-CO', { maximumFractionDigits: 2 })} ${fx.currency}`;
        metricFxAttrEl.textContent = fx.attribution || fx.source || '';
      } else {
        metricFxEl.textContent = fx.currency ? `${fx.currency} (N/D)` : 'N/D';
        metricFxAttrEl.textContent = '';
      }

      if (brief.local_time) {
        clockEl.textContent = brief.local_time;
      }

      const localNearby = layers.findNearbyEvents(country, 500.0);
      const mergedNearby = localNearby.length > 0 ? localNearby : brief.events || [];
      renderNearbyEvents(mergedNearby);
      renderNewsList(brief.news || []);
    } catch (err) {
      if (err && err.name === 'AbortError') return;
      if (_state !== s || s.selected !== country) return;
      newsListEl.replaceChildren();
      const p = document.createElement('div');
      p.className = 'empty-note';
      p.textContent = 'No se pudo cargar el briefing del país.';
      newsListEl.appendChild(p);
    }
  }

  function showCountryCard(country) {
    stopSpeech(btnSpeak);
    markerCardEl.classList.add('hidden');
    if (!country) {
      cardEl.classList.add('hidden');
      if (s.countryAbort) {
        s.countryAbort.abort();
        s.countryAbort = null;
      }
      if (s.clockInterval) {
        clearInterval(s.clockInterval);
        s.clockInterval = 0;
      }
      return;
    }

    s.nativeMode = false;
    s.selectedBrief = null;
    btnNativeNews.textContent = 'Ver en idioma local';
    btnNativeNews.classList.remove('active');

    renderFlagInto(flagWrapEl, country.iso2);
    nameEl.textContent = country.nameEs;
    isoEl.textContent = country.iso2 || '—';
    clockEl.textContent = formatCountryTime(country.tz, country.centerLon);
    renderNearbyEvents(layers.findNearbyEvents(country, 500.0));
    cardEl.classList.remove('hidden');

    if (s.clockInterval) clearInterval(s.clockInterval);
    s.clockInterval = setInterval(() => {
      if (_state && _state.selected) {
        clockEl.textContent = formatCountryTime(
          _state.selected.tz,
          _state.selected.centerLon
        );
      }
    }, 1000);

    fetchCountryBrief(country, false);
  }

  function selectCountry(country) {
    if (s.selected && s.countryLiMap.has(s.selected.key)) {
      s.countryLiMap.get(s.selected.key).classList.remove('active');
    }
    s.selected = country;
    clearHighlight();

    if (!country) {
      showCountryCard(null);
      hoverNameEl.textContent = 'EN ESPERA DE ENTRADA…';
      requestRender();
      return;
    }

    if (s.countryLiMap.has(country.key)) {
      const li = s.countryLiMap.get(country.key);
      li.classList.add('active');
      if (!countriesPanel.classList.contains('collapsed')) {
        li.scrollIntoView({ block: 'nearest' });
      }
    }

    const hGeom = buildBordersGeometry([country], HIGHLIGHT_RADIUS);
    s.highlightLines = new THREE.LineSegments(hGeom, highlightMat);
    scene.add(s.highlightLines);

    hoverNameEl.textContent = `OBJETIVO: ${country.nameEs.toUpperCase()}`;
    showCountryCard(country);

    const targetDist = Math.max(78.0, Math.min(160.0, 74.0 + country.span * 1.35));
    flyToLatLon(country.centerLat, country.centerLon, targetDist);
  }

  // ── Layer data loading & periodic refresh ────────────────────────────────
  function updateLayerAgeLabels() {
    quakesAgeEl.textContent = formatAgeMinutes(s.quakesUpdatedMs);
    disastersAgeEl.textContent = formatAgeMinutes(s.disastersUpdatedMs);
  }

  function applyLayersResponse(data, requestedKinds) {
    const events = data.events || [];
    const sources = data.sources || {};
    const nowMs = Date.now();

    if (requestedKinds.includes('quake')) {
      const qEvs = events.filter((e) => e.kind === 'quake');
      const count = layers.setQuakes(qEvs);
      quakesCountEl.textContent = String(count);
      s.quakesUpdatedMs = nowMs;
      const qStale = Boolean(sources.quake && sources.quake.stale);
      quakesStaleEl.classList.toggle('hidden', !qStale);
    }

    if (requestedKinds.includes('disaster')) {
      const dEvs = events.filter((e) => e.kind === 'disaster');
      const count = layers.setDisasters(dEvs);
      disastersCountEl.textContent = String(count);
      s.disastersUpdatedMs = nowMs;
      const dStale = Boolean(sources.disaster && sources.disaster.stale);
      disastersStaleEl.classList.toggle('hidden', !dStale);
    }

    updateLayerAgeLabels();
    if (s.selected) {
      renderNearbyEvents(layers.findNearbyEvents(s.selected, 500.0));
    }
    requestRender();
  }

  async function fetchLayers(kinds) {
    if (!_state || document.hidden) return;
    try {
      const resp = await fetch(`/api/world/layers?kinds=${encodeURIComponent(kinds.join(','))}`, {
        headers: authHeaders(),
      });
      if (resp.status === 401) {
        location.replace('/login');
        return;
      }
      if (!resp.ok) return;
      const data = await resp.json();
      if (_state !== s) return;
      applyLayersResponse(data, kinds);
    } catch (_) {
      // Keep existing layer data silently
    }
  }

  function startLayerTimers() {
    stopLayerTimers();
    s.quakeRefreshTimer = setInterval(() => {
      if (!document.hidden) fetchLayers(['quake']);
    }, QUAKE_REFRESH_MS);
    s.disasterRefreshTimer = setInterval(() => {
      if (!document.hidden) fetchLayers(['disaster']);
    }, DISASTER_REFRESH_MS);
  }

  function stopLayerTimers() {
    if (s.quakeRefreshTimer) {
      clearInterval(s.quakeRefreshTimer);
      s.quakeRefreshTimer = 0;
    }
    if (s.disasterRefreshTimer) {
      clearInterval(s.disasterRefreshTimer);
      s.disasterRefreshTimer = 0;
    }
  }

  // ── Render-on-demand loop (0 FPS idle without pulses; <=30 FPS with pulses) ──
  function schedulePulseTick() {
    if (!_state || document.hidden || s.rafId !== 0 || s.pulseTimer !== 0) return;
    if (!layers.hasActivePulse()) return;
    s.pulseTimer = setTimeout(() => {
      s.pulseTimer = 0;
      if (_state && !document.hidden && layers.hasActivePulse() && s.rafId === 0) {
        s.rafId = requestAnimationFrame(renderTick);
      }
    }, PULSE_INTERVAL_MS);
  }

  function renderTick(now) {
    if (!_state) return;
    s.rafId = 0;
    if (document.hidden) return;

    s.inRenderTick = true;
    const frameT0 = performance.now();
    let keepFastLoop = false;

    if (s.tweenActive) {
      const progress = Math.min(1.0, (now - s.tweenStartMs) / s.tweenDurationMs);
      const ease = easeInOutCubic(progress);
      _qCur.slerpQuaternions(_qStart, _qTarget, ease);
      _vCurDir.copy(_vStartDir).applyQuaternion(_qCur).normalize();
      const dist = s.tweenStartDist + (s.tweenTargetDist - s.tweenStartDist) * ease;
      camera.position.copy(_vCurDir).multiplyScalar(dist);
      camera.up.copy(_vUp);
      camera.lookAt(0, 0, 0);
      if (progress < 1.0) {
        keepFastLoop = true;
      } else {
        s.tweenActive = false;
        controls.target.set(0, 0, 0);
        controls.update();
      }
    } else if (s.isInteracting || now < s.dampingDeadline) {
      _vPrevCamPos.copy(camera.position);
      controls.update();
      camera.up.copy(_vUp);
      const moved = camera.position.distanceToSquared(_vPrevCamPos);
      if (s.isInteracting || (moved > 1e-6 && now < s.dampingDeadline)) {
        keepFastLoop = true;
      } else {
        s.dampingDeadline = 0;
      }
    }

    if (layers.hasActivePulse()) {
      layers.setPulseTime((now - s.pulseStartMs) * 0.001);
    }

    s.needsRender = false;
    renderer.render(scene, camera);
    s.inRenderTick = false;

    const frameMs = performance.now() - frameT0;
    _stats.framesRendered += 1;
    _stats.lastFrameMs = +frameMs.toFixed(2);
    _stats.drawCalls = renderer.info.render.calls;
    _stats.triangles = renderer.info.render.triangles;
    _stats.textures = renderer.info.memory.textures;
    _stats.geometries = renderer.info.memory.geometries;

    s.fpsWindowFrames += 1;
    const winDt = now - s.fpsWindowStart;
    if (winDt >= 500) {
      _stats.fps = +((s.fpsWindowFrames * 1000) / winDt).toFixed(1);
      s.fpsWindowStart = now;
      s.fpsWindowFrames = 0;
    }

    if (keepFastLoop && !document.hidden && s.rafId === 0) {
      s.rafId = requestAnimationFrame(renderTick);
    } else if (!document.hidden && layers.hasActivePulse()) {
      schedulePulseTick();
    }
  }

  // ── Search & Collapsible Country List ────────────────────────────────────
  function populateCountryList(countries) {
    countriesListEl.replaceChildren();
    s.countryLiMap.clear();
    countriesToggleLabel.textContent = `PAÍSES (${countries.length})`;
    const frag = document.createDocumentFragment();
    for (let i = 0; i < countries.length; i++) {
      const c = countries[i];
      const li = document.createElement('li');
      li.className = 'country-li';
      const spName = document.createElement('span');
      spName.textContent = c.nameEs;
      const spIso = document.createElement('span');
      spIso.className = 'search-item-iso';
      spIso.textContent = c.iso2 || '';
      li.appendChild(spName);
      li.appendChild(spIso);
      li.addEventListener('click', (e) => {
        e.stopPropagation();
        selectCountry(c);
      });
      s.countryLiMap.set(c.key, li);
      frag.appendChild(li);
    }
    countriesListEl.appendChild(frag);
  }

  s.onSearchInput = () => {
    const q = normalizeNFD(searchInput.value);
    const matches = [];
    for (let i = 0; i < s.countries.length; i++) {
      const c = s.countries[i];
      const hit = !q || c.nameNorm.includes(q) || (c.iso2 && c.iso2.toLowerCase() === q);
      const li = s.countryLiMap.get(c.key);
      if (li) li.classList.toggle('hidden', !hit);
      if (q && hit) matches.push(c);
    }

    searchDropdown.replaceChildren();
    if (!q || matches.length === 0) {
      searchDropdown.classList.add('hidden');
      return;
    }
    const maxItems = Math.min(matches.length, 7);
    for (let i = 0; i < maxItems; i++) {
      const m = matches[i];
      const div = document.createElement('div');
      div.className = 'search-item';
      div.setAttribute('role', 'option');
      const spN = document.createElement('span');
      spN.textContent = m.nameEs;
      const spI = document.createElement('span');
      spI.className = 'search-item-iso';
      spI.textContent = m.iso2 || '';
      div.appendChild(spN);
      div.appendChild(spI);
      div.addEventListener('click', (e) => {
        e.stopPropagation();
        searchInput.value = m.nameEs;
        searchDropdown.classList.add('hidden');
        selectCountry(m);
      });
      searchDropdown.appendChild(div);
    }
    searchDropdown.classList.remove('hidden');
  };

  s.onSearchKeydown = (e) => {
    if (e.key === 'Enter') {
      const q = normalizeNFD(searchInput.value);
      if (!q) return;
      const match = s.countries.find(
        (c) => c.nameNorm.startsWith(q) || c.nameNorm.includes(q) || c.iso2.toLowerCase() === q
      );
      if (match) {
        e.preventDefault();
        searchInput.value = match.nameEs;
        searchDropdown.classList.add('hidden');
        selectCountry(match);
      }
    } else if (e.key === 'Escape') {
      searchDropdown.classList.add('hidden');
    }
  };

  s.onToggleCountries = () => {
    const collapsed = countriesPanel.classList.toggle('collapsed');
    countriesToggleArrow.textContent = collapsed ? '▸' : '▾';
  };

  // ── OrbitControls & pointer events ───────────────────────────────────────
  controls.addEventListener('start', () => {
    s.tweenActive = false;
    s.isInteracting = true;
    hideTooltip();
    s.fpsWindowStart = performance.now();
    s.fpsWindowFrames = 0;
    requestRender();
  });
  controls.addEventListener('change', () => {
    requestRender();
  });
  controls.addEventListener('end', () => {
    s.isInteracting = false;
    s.dampingDeadline = performance.now() + DAMPING_MAX_MS;
    requestRender();
  });

  s.onPointerDown = (e) => {
    s.pointerActive = true;
    s.downX = e.clientX;
    s.downY = e.clientY;
  };

  s.onPointerMove = (e) => {
    s.pendingMoveX = e.clientX;
    s.pendingMoveY = e.clientY;
    if (s.hoverRafId !== 0) return;
    s.hoverRafId = requestAnimationFrame(() => {
      s.hoverRafId = 0;
      if (!_state || s.isInteracting) return;
      const hit = pickSphereLatLon(s.pendingMoveX, s.pendingMoveY);
      if (!hit) {
        hideTooltip();
        coordsEl.textContent = 'LAT: --.-° · LON: --.-°';
        if (!s.selected) hoverNameEl.textContent = 'EN ESPERA DE ENTRADA…';
        return;
      }
      coordsEl.textContent = `LAT: ${hit.lat.toFixed(1)}° · LON: ${hit.lon.toFixed(1)}°`;

      const marker = layers.pickMarker(hit.lat, hit.lon, camera.position.length());
      if (marker) {
        showTooltip(marker, s.pendingMoveX, s.pendingMoveY);
        hoverNameEl.textContent = (marker.title || 'EVENTO').toUpperCase();
        return;
      }
      hideTooltip();

      const found = findCountryAtLatLon(s.countries, hit.lat, hit.lon);
      if (found) {
        hoverNameEl.textContent = found.nameEs.toUpperCase();
      } else if (s.selected) {
        hoverNameEl.textContent = `OBJETIVO: ${s.selected.nameEs.toUpperCase()}`;
      } else {
        hoverNameEl.textContent = 'OCÉANO / SIN TERRITORIO';
      }
    });
  };

  s.onPointerUp = (e) => {
    if (!s.pointerActive) return;
    s.pointerActive = false;
    const dist = Math.hypot(e.clientX - s.downX, e.clientY - s.downY);
    if (dist >= CLICK_MAX_DRAG_PX) return;
    e.stopPropagation();

    const hit = pickSphereLatLon(e.clientX, e.clientY);
    if (!hit) {
      selectCountry(null);
      markerCardEl.classList.add('hidden');
      return;
    }

    const marker = layers.pickMarker(hit.lat, hit.lon, camera.position.length());
    if (marker) {
      showMarkerCard(marker);
      return;
    }

    const found = findCountryAtLatLon(s.countries, hit.lat, hit.lon);
    selectCountry(found);
  };

  s.onResize = () => {
    if (!_state) return;
    const nw = stage.clientWidth || window.innerWidth;
    const nh = stage.clientHeight || window.innerHeight;
    camera.aspect = nw / nh;
    camera.updateProjectionMatrix();
    renderer.setPixelRatio(Math.min(window.devicePixelRatio || 1, 1.5));
    renderer.setSize(nw, nh);
    requestRender();
  };

  s.onVisibility = () => {
    if (document.hidden) {
      stopLayerTimers();
      if (s.rafId) {
        cancelAnimationFrame(s.rafId);
        s.rafId = 0;
      }
      if (s.pulseTimer) {
        clearTimeout(s.pulseTimer);
        s.pulseTimer = 0;
      }
    } else {
      startLayerTimers();
      requestRender();
    }
  };

  s.onDocClick = (e) => {
    if (!e.target.closest('.search-box')) {
      searchDropdown.classList.add('hidden');
    }
  };

  s.onResetClick = (e) => {
    e.stopPropagation();
    markerCardEl.classList.add('hidden');
    selectCountry(null);
    flyToLatLon(12.0, -68.0, DEFAULT_CAM_DIST);
  };

  s.onCloseCard = (e) => {
    e.stopPropagation();
    selectCountry(null);
  };

  s.onCloseMarker = (e) => {
    e.stopPropagation();
    markerCardEl.classList.add('hidden');
  };

  s.onToggleQuakes = () => {
    layers.setVisibility('quake', toggleQuakes.checked);
    if (!toggleQuakes.checked && s.pulseTimer) {
      clearTimeout(s.pulseTimer);
      s.pulseTimer = 0;
    }
    requestRender();
  };

  s.onToggleDisasters = () => {
    layers.setVisibility('disaster', toggleDisasters.checked);
    requestRender();
  };

  s.onNativeToggle = (e) => {
    e.stopPropagation();
    if (!s.selected) return;
    stopSpeech(btnSpeak);
    s.nativeMode = !s.nativeMode;
    btnNativeNews.textContent = s.nativeMode ? 'Ver en español' : 'Ver en idioma local';
    btnNativeNews.classList.toggle('active', s.nativeMode);
    fetchCountryBrief(s.selected, s.nativeMode);
  };

  s.onSpeakClick = (e) => {
    e.stopPropagation();
    if (!('speechSynthesis' in window) || !s.selected) return;
    if (window.speechSynthesis.speaking) {
      stopSpeech(btnSpeak);
      return;
    }
    const news = (s.selectedBrief && s.selectedBrief.news) || [];
    const top3 = news.slice(0, 3).map((a) => a.title).filter(Boolean);
    const spoken =
      top3.length > 0
        ? `${s.selected.nameEs}. ${top3.join('. ')}`
        : `${s.selected.nameEs}. Sin titulares recientes disponibles.`;

    const utter = new SpeechSynthesisUtterance(spoken);
    const voice = pickBestSpanishVoice();
    if (voice) {
      utter.voice = voice;
      utter.lang = voice.lang;
    } else {
      utter.lang = 'es-419';
    }
    utter.rate = 1.03;

    btnSpeak.textContent = 'Detener';
    btnSpeak.classList.add('active');
    const resetBtn = () => {
      btnSpeak.textContent = 'Escuchar';
      btnSpeak.classList.remove('active');
    };
    utter.onend = resetBtn;
    utter.onerror = resetBtn;
    window.speechSynthesis.speak(utter);
  };

  // Register listeners
  stage.addEventListener('pointerdown', s.onPointerDown);
  stage.addEventListener('pointermove', s.onPointerMove);
  stage.addEventListener('pointerup', s.onPointerUp);
  window.addEventListener('resize', s.onResize);
  document.addEventListener('visibilitychange', s.onVisibility);
  document.addEventListener('click', s.onDocClick);
  btnReset?.addEventListener('click', s.onResetClick);
  btnCloseCard?.addEventListener('click', s.onCloseCard);
  btnCloseMarker?.addEventListener('click', s.onCloseMarker);
  toggleQuakes?.addEventListener('change', s.onToggleQuakes);
  toggleDisasters?.addEventListener('change', s.onToggleDisasters);
  searchInput?.addEventListener('input', s.onSearchInput);
  searchInput?.addEventListener('keydown', s.onSearchKeydown);
  btnToggleCountries?.addEventListener('click', s.onToggleCountries);
  btnNativeNews?.addEventListener('click', s.onNativeToggle);
  btnSpeak?.addEventListener('click', s.onSpeakClick);

  // Timers: sun every 60 s, layer age label every 30 s, layers periodic refresh
  s.sunInterval = setInterval(() => {
    if (!_state) return;
    updateSunVector(_vSun);
    requestRender();
  }, 60000);
  s.ageInterval = setInterval(updateLayerAgeLabels, 30000);

  // Expose controlled test hooks for G3 benchmarking & verification
  window.__globeDebug = {
    selectByIso2(iso2) {
      const code = String(iso2 || '').toUpperCase();
      const c = s.countries.find((x) => x.iso2 === code);
      if (c) selectCountry(c);
      return Boolean(c);
    },
    setQuakesData(events) {
      const n = layers.setQuakes(events || []);
      quakesCountEl.textContent = String(n);
      if (!layers.hasActivePulse() && s.pulseTimer) {
        clearTimeout(s.pulseTimer);
        s.pulseTimer = 0;
      }
      requestRender();
      return { count: n, recent: layers.recentQuakesCount };
    },
    getMarkers() {
      return {
        quakes: layers.quakes.length,
        recentQuakes: layers.recentQuakesCount,
        disasters: layers.disasters.length,
        firstQuake: layers.quakes[0] || null,
        firstDisaster: layers.disasters[0] || null,
      };
    },
    projectLatLonToClient(lat, lon) {
      latLonToVec3Out(lat, lon, EARTH_RADIUS, _vTmpA);
      _vTmpA.project(camera);
      const rect = renderer.domElement.getBoundingClientRect();
      return {
        x: rect.left + (_vTmpA.x * 0.5 + 0.5) * rect.width,
        y: rect.top + (-_vTmpA.y * 0.5 + 0.5) * rect.height,
        z: _vTmpA.z,
      };
    },
    flyTo(lat, lon, dist = 120) {
      flyToLatLon(lat, lon, dist);
    },
  };

  // Initial ?focus=ISO2 URL query + live WebSocket listener for JARVIS globe_focus
  const _initialFocusParam = new URLSearchParams(window.location.search).get('focus');
  s.pendingFocusIso2 = _initialFocusParam ? _initialFocusParam.trim().toUpperCase() : null;
  s.ws = null;
  s.wsReconnectTimer = 0;

  function applyFocusCommand(iso2, lat, lon) {
    if (iso2) {
      const code = String(iso2).trim().toUpperCase();
      const found = s.countries.find((x) => x.iso2 === code);
      if (found) {
        selectCountry(found);
        return true;
      }
      // Countries still loading: defer until loadWorldData() resolves
      s.pendingFocusIso2 = code;
      return true;
    }
    if (typeof lat === 'number' && typeof lon === 'number') {
      flyToLatLon(lat, lon, Math.min(camera.position.length(), 115.0));
      return true;
    }
    return false;
  }

  function connectGlobeWs() {
    if (_state !== s) return;
    if (s.wsReconnectTimer) {
      clearTimeout(s.wsReconnectTimer);
      s.wsReconnectTimer = 0;
    }
    const proto = window.location.protocol === 'https:' ? 'wss:' : 'ws:';
    const wsUrl = `${proto}//${window.location.host}/ws?token=${encodeURIComponent(_authToken)}`;
    let ws;
    try {
      ws = new WebSocket(wsUrl);
    } catch (_) {
      return;
    }
    s.ws = ws;
    ws.onopen = () => {
      if (_state !== s || s.ws !== ws) return;
      try {
        ws.send(JSON.stringify({ type: 'globe_hello' }));
      } catch (_) {}
    };
    ws.onmessage = (ev) => {
      if (_state !== s) return;
      let msg;
      try {
        msg = JSON.parse(ev.data);
      } catch (_) {
        return;
      }
      if (!msg || msg.type !== 'globe_focus') return;
      applyFocusCommand(msg.iso2 || null, msg.lat, msg.lon);
      try {
        if (ws.readyState === WebSocket.OPEN) {
          ws.send(JSON.stringify({ type: 'globe_focus_ack', iso2: msg.iso2 || null }));
        }
      } catch (_) {}
    };
    ws.onclose = () => {
      if (_state !== s || s.ws !== ws) return;
      s.ws = null;
      if (!document.hidden) {
        s.wsReconnectTimer = setTimeout(connectGlobeWs, 5000);
      }
    };
    ws.onerror = () => {
      // onclose handles cleanup/reconnect
    };
  }

  requestRender();
  statusEl.textContent = 'CARGANDO FRONTERAS…';

  loadWorldData()
    .then((countries) => {
      if (_state !== s) return;
      s.countries = countries;
      const bGeom = buildBordersGeometry(countries, BORDER_RADIUS);
      s.bordersLines = new THREE.LineSegments(bGeom, bordersMat);
      scene.add(s.bordersLines);
      populateCountryList(countries);
      statusEl.textContent = `LISTO · ${countries.length} TERRITORIOS`;
      if (s.pendingFocusIso2) {
        const targetCode = s.pendingFocusIso2;
        s.pendingFocusIso2 = null;
        const found = countries.find((x) => x.iso2 === targetCode);
        if (found) selectCountry(found);
      }
      requestRender();
    })
    .catch((err) => {
      if (_state !== s) return;
      statusEl.textContent = `ERROR DE DATOS: ${err.message}`;
    });

  // Connect WS for JARVIS globe_focus signals + initial single /api/world/layers fetch
  connectGlobeWs();
  fetchLayers(['quake', 'disaster']);
  startLayerTimers();
}

window.__globeLifecycle = { init: initGlobe, destroy: destroyGlobe };
window.addEventListener('pagehide', destroyGlobe);
window.addEventListener('beforeunload', destroyGlobe);

initGlobe();
