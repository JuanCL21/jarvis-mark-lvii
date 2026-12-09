/**
 * dashboard/static/globe/globe.js — High-performance 3D World Intel Globe (G2)
 *
 * Key engineering invariants:
 * - Single WebGLRenderer, pixelRatio <= 1.5, SphereGeometry(50, 64, 64).
 * - Single GLSL day/night ShaderMaterial (night lights ONLY on dark hemisphere,
 *   sun direction updated every 60 s via astronomical subsolar calculation).
 * - Render-on-demand: zero frames rendered when idle or document.hidden.
 * - All borders in ONE LineSegments; country highlight in ONE disposable LineSegments.
 * - Analytical ray-sphere picking -> (lat, lon) -> bbox-indexed point-in-polygon.
 * - Click vs drag (< 5 px), north-up spherical camera slerp (zero roll).
 * - Zero Vector3 / Quaternion allocations inside render, tween, or picking loops.
 * - Full dispose() on pagehide / beforeunload and via window.__globeLifecycle.
 */
import * as THREE from 'three';
import { OrbitControls } from '/globe/vendor/OrbitControls.js';

// ── Auth gate (identical pattern to dashboard/static/app.html) ───────────────
const _authToken = sessionStorage.getItem('jarvis_token');
if (!_authToken) {
  location.replace('/login');
  throw new Error('Not authenticated');
}

// ── Constants & pre-allocated scratch objects (zero per-frame allocations) ───
const EARTH_RADIUS = 50.0;
const BORDER_RADIUS = 50.08;
const HIGHLIGHT_RADIUS = 50.15;
const DEFAULT_CAM_DIST = 165.0;
const CLICK_MAX_DRAG_PX = 5.0;
const DAMPING_MAX_MS = 1500.0;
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

    // Lit day side (subtle ambient + solar diffuse)
    vec3 dayCol = dayTex * (0.14 + 0.96 * diffuse);

    // Night side: faint deep-blue earthshine + city lights ONLY on dark side
    float nightMask = 1.0 - dayMask;
    vec3 nightBase = dayTex * vec3(0.035, 0.055, 0.10);
    vec3 cityLights = nightTex * vec3(1.25, 0.96, 0.62) * 1.15;
    vec3 nightCol = nightBase + cityLights;

    vec3 color = mix(nightCol, dayCol, dayMask);

    // Subtle atmospheric Fresnel rim inside same draw call
    float rim = pow(1.0 - max(dot(N, V), 0.0), 3.2);
    vec3 atmo = vec3(0.18, 0.56, 0.98) * rim * (0.28 + 0.55 * dayMask);
    color += atmo;

    gl_FragColor = vec4(color, 1.0);
  }
`;

// ── Coordinate helpers (exact match to Three.js SphereGeometry UV mapping) ───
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

function iso2ToFlag(iso2) {
  if (!iso2 || iso2.length !== 2) return '🌐';
  const u = iso2.toUpperCase();
  const a = u.charCodeAt(0);
  const b = u.charCodeAt(1);
  if (a < 65 || a > 90 || b < 65 || b > 90) return '🌐';
  return String.fromCodePoint(0x1f1e6 + (a - 65), 0x1f1e6 + (b - 65));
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
    } catch (_) {
      // Fallback below
    }
  }
  const offsetH = Math.round((fallbackLon || 0) / 15.0);
  const d = new Date(now.getTime() + (now.getTimezoneOffset() * 60 + offsetH * 3600) * 1000);
  return `${String(d.getHours()).padStart(2, '0')}:${String(d.getMinutes()).padStart(2, '0')}`;
}

// ── Minimal pure-JS TopoJSON decoder (zero external dependency) ──────────────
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

    // Build per-polygon bboxes (avoids antimeridian wrap inflating whole-globe bbox)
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

    countries.push({
      key: rawKey,
      iso2: meta.iso2 || '',
      nameEs: meta.name_es || props.name || rawKey,
      tz: meta.tz || '',
      polygons,
      polyBboxes,
      centerLat: mainCenterLat,
      centerLon: mainCenterLon,
      span: mainSpan,
    });
  }

  return countries;
}

// ── Point-in-polygon with bbox index ─────────────────────────────────────────
function pointInRing(lon, lat, ring) {
  let inside = false;
  for (let i = 0, j = ring.length - 1; i < ring.length; j = i++) {
    const xi = ring[i][0];
    const yi = ring[i][1];
    const xj = ring[j][0];
    const yj = ring[j][1];
    if (Math.abs(xi - xj) > 180) continue; // skip antimeridian seam segment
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

// ── Build LineSegments BufferGeometry from country rings ─────────────────────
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

function easeInOutCubic(t) {
  return t < 0.5 ? 4 * t * t * t : 1 - Math.pow(-2 * t + 2, 3) / 2;
}

export function destroyGlobe() {
  if (!_state) return;
  const s = _state;
  _state = null;

  if (s.rafId) cancelAnimationFrame(s.rafId);
  if (s.hoverRafId) cancelAnimationFrame(s.hoverRafId);
  if (s.sunInterval) clearInterval(s.sunInterval);
  if (s.clockInterval) clearInterval(s.clockInterval);

  window.removeEventListener('resize', s.onResize);
  document.removeEventListener('visibilitychange', s.onVisibility);
  s.stage.removeEventListener('pointerdown', s.onPointerDown);
  s.stage.removeEventListener('pointermove', s.onPointerMove);
  s.stage.removeEventListener('pointerup', s.onPointerUp);
  s.btnReset?.removeEventListener('click', s.onResetClick);
  s.btnCloseCard?.removeEventListener('click', s.onCloseCard);

  s.controls.dispose();

  if (s.highlightLines) {
    s.scene.remove(s.highlightLines);
    s.highlightLines.geometry.dispose();
  }
  if (s.highlightMat) s.highlightMat.dispose();

  if (s.bordersLines) {
    s.scene.remove(s.bordersLines);
    s.bordersLines.geometry.dispose();
  }
  if (s.bordersMat) s.bordersMat.dispose();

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
  const flagEl = document.getElementById('country-flag');
  const nameEl = document.getElementById('country-name');
  const isoEl = document.getElementById('country-iso');
  const clockEl = document.getElementById('country-clock');
  const btnReset = document.getElementById('btn-reset-view');
  const btnCloseCard = document.getElementById('btn-close-card');

  const w = stage.clientWidth || window.innerWidth;
  const h = stage.clientHeight || window.innerHeight;

  const scene = new THREE.Scene();
  const camera = new THREE.PerspectiveCamera(42, w / h, 0.5, 800);
  camera.up.copy(_vUp);
  // Start facing the Americas/Atlantic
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

  const texLoader = new THREE.TextureLoader();
  const requestRender = () => {
    if (!_state || document.hidden || _state.inRenderTick) return;
    _state.needsRender = true;
    if (_state.rafId === 0) {
      _state.rafId = requestAnimationFrame(renderTick);
    }
  };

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
  const earthMesh = new THREE.Mesh(earthGeo, earthMat);
  scene.add(earthMesh);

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

  // State bag
  const s = {
    stage,
    scene,
    camera,
    renderer,
    controls,
    earthGeo,
    earthMat,
    dayTex,
    nightTex,
    bordersMat,
    bordersLines: null,
    highlightMat,
    highlightLines: null,
    countries: [],
    selected: null,
    needsRender: true,
    inRenderTick: false,
    rafId: 0,
    hoverRafId: 0,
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
    fpsWindowStart: performance.now(),
    fpsWindowFrames: 0,
    btnReset,
    btnCloseCard,
    onResize: null,
    onVisibility: null,
    onPointerDown: null,
    onPointerMove: null,
    onPointerUp: null,
    onResetClick: null,
    onCloseCard: null,
  };
  _state = s;

  // ── Analytical ray-sphere picking (zero mesh raycast, zero allocations) ──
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

  // ── North-up spherical camera slerp ──────────────────────────────────────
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

  function showCountryCard(country) {
    if (!country) {
      cardEl.classList.add('hidden');
      if (s.clockInterval) {
        clearInterval(s.clockInterval);
        s.clockInterval = 0;
      }
      return;
    }
    flagEl.textContent = iso2ToFlag(country.iso2);
    nameEl.textContent = country.nameEs;
    isoEl.textContent = country.iso2 || '—';
    clockEl.textContent = formatCountryTime(country.tz, country.centerLon);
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
  }

  function selectCountry(country) {
    s.selected = country;
    clearHighlight();

    if (!country) {
      showCountryCard(null);
      hoverNameEl.textContent = 'EN ESPERA DE ENTRADA…';
      requestRender();
      return;
    }

    const hGeom = buildBordersGeometry([country], HIGHLIGHT_RADIUS);
    s.highlightLines = new THREE.LineSegments(hGeom, highlightMat);
    scene.add(s.highlightLines);

    hoverNameEl.textContent = `OBJETIVO: ${country.nameEs.toUpperCase()}`;
    showCountryCard(country);

    const targetDist = Math.max(78.0, Math.min(160.0, 74.0 + country.span * 1.35));
    flyToLatLon(country.centerLat, country.centerLon, targetDist);
  }

  // ── Render-on-demand loop ────────────────────────────────────────────────
  function renderTick(now) {
    if (!_state) return;
    s.rafId = 0;
    if (document.hidden) return;

    s.inRenderTick = true;
    const frameT0 = performance.now();
    let keepAnimating = false;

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
        keepAnimating = true;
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
        keepAnimating = true;
      } else {
        s.dampingDeadline = 0;
      }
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

    if (keepAnimating && !document.hidden && s.rafId === 0) {
      s.rafId = requestAnimationFrame(renderTick);
    }
  }

  // ── OrbitControls events ─────────────────────────────────────────────────
  controls.addEventListener('start', () => {
    s.tweenActive = false;
    s.isInteracting = true;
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

  // ── Pointer picking (throttled 1/frame + click vs drag < 5px) ────────────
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
        coordsEl.textContent = 'LAT: --.-° · LON: --.-°';
        if (!s.selected) hoverNameEl.textContent = 'EN ESPERA DE ENTRADA…';
        return;
      }
      coordsEl.textContent = `LAT: ${hit.lat.toFixed(1)}° · LON: ${hit.lon.toFixed(1)}°`;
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
      if (s.rafId) {
        cancelAnimationFrame(s.rafId);
        s.rafId = 0;
      }
    } else {
      requestRender();
    }
  };

  s.onResetClick = (e) => {
    e.stopPropagation();
    selectCountry(null);
    flyToLatLon(12.0, -68.0, DEFAULT_CAM_DIST);
  };

  s.onCloseCard = (e) => {
    e.stopPropagation();
    selectCountry(null);
  };

  stage.addEventListener('pointerdown', s.onPointerDown);
  stage.addEventListener('pointermove', s.onPointerMove);
  stage.addEventListener('pointerup', s.onPointerUp);
  window.addEventListener('resize', s.onResize);
  document.addEventListener('visibilitychange', s.onVisibility);
  btnReset?.addEventListener('click', s.onResetClick);
  btnCloseCard?.addEventListener('click', s.onCloseCard);

  // Update sun direction every 60 s (real-time day/night terminator)
  s.sunInterval = setInterval(() => {
    if (!_state) return;
    updateSunVector(_vSun);
    requestRender();
  }, 60000);

  // Initial render immediately, then add borders once TopoJSON decodes
  requestRender();
  statusEl.textContent = 'CARGANDO FRONTERAS…';

  loadWorldData()
    .then((countries) => {
      if (_state !== s) return;
      s.countries = countries;
      const bGeom = buildBordersGeometry(countries, BORDER_RADIUS);
      s.bordersLines = new THREE.LineSegments(bGeom, bordersMat);
      scene.add(s.bordersLines);
      statusEl.textContent = `LISTO · ${countries.length} TERRITORIOS`;
      requestRender();
    })
    .catch((err) => {
      if (_state !== s) return;
      statusEl.textContent = `ERROR DE DATOS: ${err.message}`;
    });
}

window.__globeLifecycle = { init: initGlobe, destroy: destroyGlobe };
window.addEventListener('pagehide', destroyGlobe);
window.addEventListener('beforeunload', destroyGlobe);

initGlobe();
