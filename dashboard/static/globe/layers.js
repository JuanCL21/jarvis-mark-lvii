/**
 * dashboard/static/globe/layers.js — InstancedMesh 3D layers (Quakes + GDACS Disasters)
 *
 * Strict performance design:
 * - Earthquakes: 1 InstancedMesh (1 draw call), size by magnitude, color by depth,
 *   GPU-driven pulse uniform for recent (<24h) quakes (zero CPU matrix work per frame).
 * - Disasters: 1 InstancedMesh (1 draw call) using a 6-icon procedural CanvasTexture
 *   atlas (EQ, TC, FL, VO, WF, DR) + per-instance icon index + GDACS alert color.
 * - Reuses existing buffers in place on periodic refresh; reallocates with 1.5x
 *   capacity headroom only when count exceeds current capacity (disposing old buffers).
 * - Zero Vector3 / Matrix4 / Color allocations inside animation or picking loops.
 */
import * as THREE from 'three';

const DEG2RAD = Math.PI / 180.0;
const QUAKE_RADIUS = 50.28;
const DISASTER_RADIUS = 51.15;
const RECENT_MS = 24 * 3600 * 1000;

// Scratch objects (zero allocations in hot paths)
const _pos = new THREE.Vector3();
const _norm = new THREE.Vector3();
const _up = new THREE.Vector3(0, 1, 0);
const _upAlt = new THREE.Vector3(1, 0, 0);
const _scale = new THREE.Vector3();
const _quat = new THREE.Quaternion();
const _mat = new THREE.Matrix4();
const _lookMat = new THREE.Matrix4();
const _zeroMat = new THREE.Matrix4().makeScale(0, 0, 0);
const _col = new THREE.Color();

// Depth color palette (legible on dark globe)
const COL_SHALLOW = new THREE.Color(0xff4d4f); // < 70 km
const COL_INTERM = new THREE.Color(0xf59e0b);  // 70 - 300 km
const COL_DEEP = new THREE.Color(0xa855f7);    // > 300 km

// GDACS alert level palette
const COL_GREEN = new THREE.Color(0x22c55e);
const COL_ORANGE = new THREE.Color(0xf97316);
const COL_RED = new THREE.Color(0xef4444);

export const DISASTER_TYPE_INDEX = {
  EQ: 0,
  TC: 1,
  FL: 2,
  VO: 3,
  WF: 4,
  DR: 5,
};

export const DISASTER_TYPE_LABELS = {
  EQ: 'Terremoto',
  TC: 'Ciclón',
  FL: 'Inundación',
  VO: 'Volcán',
  WF: 'Incendio',
  DR: 'Sequía',
};

function latLonToVec3(lat, lon, r, out) {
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

export function parseQuakeDepthKm(ev) {
  const m = String(ev.summary || '').match(/Profundidad:\s*([\d.]+)\s*km/i);
  return m ? parseFloat(m[1]) : 15.0;
}

export function parseQuakeMag(ev) {
  const m = String(ev.severity_text || ev.title || '').match(/M\s*([\d.]+)/i);
  if (m) return parseFloat(m[1]);
  return 2.0 + Number(ev.severity || 0) * 6.0;
}

export function parseDisasterType(ev) {
  const id = String(ev.id || '');
  const m = id.match(/^gdacs:([A-Z]{2})_/i);
  if (m && m[1].toUpperCase() in DISASTER_TYPE_INDEX) {
    return m[1].toUpperCase();
  }
  const t = `${ev.title || ''} ${ev.summary || ''}`.toLowerCase();
  if (t.includes('cyclone') || t.includes('storm') || t.includes('hurricane')) return 'TC';
  if (t.includes('flood')) return 'FL';
  if (t.includes('volcan')) return 'VO';
  if (t.includes('fire') || t.includes('wildfire')) return 'WF';
  if (t.includes('drought')) return 'DR';
  return 'EQ';
}

export function parseAlertLevel(ev) {
  const s = String(ev.severity_text || '').toLowerCase();
  if (s.startsWith('red') || Number(ev.severity) >= 0.85) return 'Red';
  if (s.startsWith('orange') || Number(ev.severity) >= 0.5) return 'Orange';
  return 'Green';
}

export function haversineKm(lat1, lon1, lat2, lon2) {
  const r = 6371.0;
  const p1 = lat1 * DEG2RAD;
  const p2 = lat2 * DEG2RAD;
  const dp = (lat2 - lat1) * DEG2RAD;
  const dl = (lon2 - lon1) * DEG2RAD;
  const a =
    Math.sin(dp * 0.5) ** 2 +
    Math.cos(p1) * Math.cos(p2) * Math.sin(dl * 0.5) ** 2;
  return 2 * r * Math.asin(Math.min(1.0, Math.sqrt(a)));
}

export function formatRelativeTime(isoStr) {
  if (!isoStr) return '';
  const ts = Date.parse(isoStr);
  if (Number.isNaN(ts)) return '';
  const diffSec = Math.max(0, Math.floor((Date.now() - ts) / 1000));
  if (diffSec < 60) return 'hace <1 min';
  const mins = Math.floor(diffSec / 60);
  if (mins < 60) return `hace ${mins} min`;
  const hrs = Math.floor(mins / 60);
  if (hrs < 48) return `hace ${hrs} h`;
  const days = Math.floor(hrs / 24);
  return `hace ${days} d`;
}

// ── Procedural 6x1 Canvas Atlas for GDACS disaster icons (1 texture total) ───
function createDisasterAtlasTexture() {
  const cell = 64;
  const cols = 6;
  const canvas = document.createElement('canvas');
  canvas.width = cell * cols;
  canvas.height = cell;
  const ctx = canvas.getContext('2d');
  ctx.clearRect(0, 0, canvas.width, canvas.height);

  function drawBadge(idx, drawIcon) {
    const ox = idx * cell;
    const cx = ox + cell * 0.5;
    const cy = cell * 0.5;
    // Soft circular dark backing + bright crisp white ring/glyph (tinted by instanceColor)
    ctx.save();
    ctx.beginPath();
    ctx.arc(cx, cy, 27, 0, Math.PI * 2);
    ctx.fillStyle = 'rgba(20, 24, 34, 0.78)';
    ctx.fill();
    ctx.lineWidth = 4.5;
    ctx.strokeStyle = '#ffffff';
    ctx.stroke();

    ctx.fillStyle = '#ffffff';
    ctx.strokeStyle = '#ffffff';
    ctx.lineCap = 'round';
    ctx.lineJoin = 'round';
    drawIcon(cx, cy);
    ctx.restore();
  }

  // 0: EQ (seismic waveform)
  drawBadge(0, (cx, cy) => {
    ctx.lineWidth = 4;
    ctx.beginPath();
    ctx.moveTo(cx - 17, cy);
    ctx.lineTo(cx - 10, cy);
    ctx.lineTo(cx - 5, cy - 13);
    ctx.lineTo(cx + 2, cy + 14);
    ctx.lineTo(cx + 8, cy - 9);
    ctx.lineTo(cx + 12, cy);
    ctx.lineTo(cx + 17, cy);
    ctx.stroke();
  });

  // 1: TC (cyclone spiral)
  drawBadge(1, (cx, cy) => {
    ctx.lineWidth = 4;
    ctx.beginPath();
    ctx.arc(cx, cy, 6, 0, Math.PI * 2);
    ctx.stroke();
    ctx.beginPath();
    ctx.arc(cx + 4, cy - 3, 13, Math.PI * 0.85, Math.PI * 1.85);
    ctx.stroke();
    ctx.beginPath();
    ctx.arc(cx - 4, cy + 3, 13, -Math.PI * 0.15, Math.PI * 0.85);
    ctx.stroke();
  });

  // 2: FL (flood waves)
  drawBadge(2, (cx, cy) => {
    ctx.lineWidth = 4;
    for (const dy of [-6, 4, 13]) {
      ctx.beginPath();
      ctx.moveTo(cx - 16, cy + dy);
      ctx.quadraticCurveTo(cx - 8, cy + dy - 6, cx, cy + dy);
      ctx.quadraticCurveTo(cx + 8, cy + dy + 6, cx + 16, cy + dy);
      ctx.stroke();
    }
  });

  // 3: VO (volcano cone + plume)
  drawBadge(3, (cx, cy) => {
    ctx.beginPath();
    ctx.moveTo(cx - 16, cy + 14);
    ctx.lineTo(cx - 5, cy - 4);
    ctx.lineTo(cx + 5, cy - 4);
    ctx.lineTo(cx + 16, cy + 14);
    ctx.closePath();
    ctx.fill();
    ctx.lineWidth = 3.5;
    ctx.beginPath();
    ctx.moveTo(cx, cy - 6);
    ctx.lineTo(cx - 7, cy - 16);
    ctx.moveTo(cx, cy - 6);
    ctx.lineTo(cx + 7, cy - 16);
    ctx.moveTo(cx, cy - 7);
    ctx.lineTo(cx, cy - 17);
    ctx.stroke();
  });

  // 4: WF (wildfire flame)
  drawBadge(4, (cx, cy) => {
    ctx.beginPath();
    ctx.moveTo(cx, cy - 17);
    ctx.bezierCurveTo(cx + 13, cy - 4, cx + 14, cy + 13, cx, cy + 16);
    ctx.bezierCurveTo(cx - 14, cy + 13, cx - 13, cy - 4, cx, cy - 17);
    ctx.closePath();
    ctx.fill();
  });

  // 5: DR (drought sun)
  drawBadge(5, (cx, cy) => {
    ctx.beginPath();
    ctx.arc(cx, cy, 8, 0, Math.PI * 2);
    ctx.fill();
    ctx.lineWidth = 3.5;
    for (let i = 0; i < 8; i++) {
      const a = (i * Math.PI) / 4;
      ctx.beginPath();
      ctx.moveTo(cx + Math.cos(a) * 12, cy + Math.sin(a) * 12);
      ctx.lineTo(cx + Math.cos(a) * 17, cy + Math.sin(a) * 17);
      ctx.stroke();
    }
  });

  const tex = new THREE.CanvasTexture(canvas);
  tex.colorSpace = THREE.SRGBColorSpace;
  tex.needsUpdate = true;
  return tex;
}

// ── Quakes ShaderMaterial (1 draw call, GPU pulse on recent <24h) ────────────
const QUAKE_VERT = /* glsl */ `
  attribute float aPulse;
  uniform float uPulseTime;
  varying vec3 vColor;
  varying float vGlow;

  void main() {
    float wave = 0.5 + 0.5 * sin(uPulseTime * 3.4);
    float scaleBoost = 1.0 + aPulse * 0.38 * wave;
    vec3 scaled = position * scaleBoost;
    vColor = instanceColor;
    vGlow = aPulse * wave;
    gl_Position = projectionMatrix * modelViewMatrix * instanceMatrix * vec4(scaled, 1.0);
  }
`;

const QUAKE_FRAG = /* glsl */ `
  varying vec3 vColor;
  varying float vGlow;

  void main() {
    vec3 col = vColor + vec3(0.28, 0.22, 0.12) * vGlow;
    gl_FragColor = vec4(col, 0.94);
  }
`;

// ── Disasters ShaderMaterial (1 draw call, 6-icon atlas + alert tint) ────────
const DISASTER_VERT = /* glsl */ `
  attribute float aIconIndex;
  varying vec2 vUv;
  varying vec3 vTint;

  void main() {
    vUv = vec2((uv.x + aIconIndex) / 6.0, uv.y);
    vTint = instanceColor;
    gl_Position = projectionMatrix * modelViewMatrix * instanceMatrix * vec4(position, 1.0);
  }
`;

const DISASTER_FRAG = /* glsl */ `
  uniform sampler2D uAtlasTex;
  varying vec2 vUv;
  varying vec3 vTint;

  void main() {
    vec4 tex = texture2D(uAtlasTex, vUv);
    if (tex.a < 0.15) discard;
    // Preserve dark center backing while tinting bright white icon strokes/ring
    float lum = max(tex.r, max(tex.g, tex.b));
    vec3 col = mix(vec3(0.05, 0.08, 0.14), vTint, smoothstep(0.22, 0.72, lum));
    gl_FragColor = vec4(col, tex.a);
  }
`;

export class GlobeLayers {
  constructor(scene) {
    this.scene = scene;
    this.quakesVisible = true;
    this.disastersVisible = true;

    this.quakes = [];
    this.disasters = [];
    this.recentQuakesCount = 0;

    // Shared geometries & materials
    this.quakeGeo = new THREE.SphereGeometry(1.0, 10, 8);
    this.quakeMat = new THREE.ShaderMaterial({
      vertexShader: QUAKE_VERT,
      fragmentShader: QUAKE_FRAG,
      uniforms: { uPulseTime: { value: 0.0 } },
      transparent: true,
      depthWrite: true,
    });
    this.quakeCapacity = 256;
    this.quakeMesh = null;
    this.quakePulseAttr = null;
    this._allocQuakeMesh(this.quakeCapacity);

    this.atlasTex = createDisasterAtlasTexture();
    this.disasterGeo = new THREE.PlaneGeometry(1.0, 1.0);
    this.disasterMat = new THREE.ShaderMaterial({
      vertexShader: DISASTER_VERT,
      fragmentShader: DISASTER_FRAG,
      uniforms: { uAtlasTex: { value: this.atlasTex } },
      transparent: true,
      depthWrite: false,
      side: THREE.DoubleSide,
    });
    this.disasterCapacity = 160;
    this.disasterMesh = null;
    this.disasterIconAttr = null;
    this._allocDisasterMesh(this.disasterCapacity);
  }

  _allocQuakeMesh(capacity) {
    if (this.quakeMesh) {
      this.scene.remove(this.quakeMesh);
      this.quakeMesh.geometry.dispose();
    }
    const geo = this.quakeGeo.clone();
    const pulseArr = new Float32Array(capacity);
    this.quakePulseAttr = new THREE.InstancedBufferAttribute(pulseArr, 1);
    geo.setAttribute('aPulse', this.quakePulseAttr);

    const mesh = new THREE.InstancedMesh(geo, this.quakeMat, capacity);
    mesh.count = 0;
    mesh.frustumCulled = false;
    mesh.visible = this.quakesVisible;
    // Initialize instanceColor buffer
    for (let i = 0; i < capacity; i++) {
      mesh.setMatrixAt(i, _zeroMat);
      mesh.setColorAt(i, COL_SHALLOW);
    }
    mesh.instanceMatrix.needsUpdate = true;
    if (mesh.instanceColor) mesh.instanceColor.needsUpdate = true;

    this.quakeCapacity = capacity;
    this.quakeMesh = mesh;
    this.scene.add(mesh);
  }

  _allocDisasterMesh(capacity) {
    if (this.disasterMesh) {
      this.scene.remove(this.disasterMesh);
      this.disasterMesh.geometry.dispose();
    }
    const geo = this.disasterGeo.clone();
    const iconArr = new Float32Array(capacity);
    this.disasterIconAttr = new THREE.InstancedBufferAttribute(iconArr, 1);
    geo.setAttribute('aIconIndex', this.disasterIconAttr);

    const mesh = new THREE.InstancedMesh(geo, this.disasterMat, capacity);
    mesh.count = 0;
    mesh.frustumCulled = false;
    mesh.visible = this.disastersVisible;
    mesh.renderOrder = 20;
    for (let i = 0; i < capacity; i++) {
      mesh.setMatrixAt(i, _zeroMat);
      mesh.setColorAt(i, COL_GREEN);
    }
    mesh.instanceMatrix.needsUpdate = true;
    if (mesh.instanceColor) mesh.instanceColor.needsUpdate = true;

    this.disasterCapacity = capacity;
    this.disasterMesh = mesh;
    this.scene.add(mesh);
  }

  setQuakes(events) {
    const valid = [];
    for (let i = 0; i < events.length; i++) {
      const ev = events[i];
      if (typeof ev.lat === 'number' && typeof ev.lon === 'number') {
        valid.push(ev);
      }
    }
    this.quakes = valid;

    if (valid.length > this.quakeCapacity) {
      this._allocQuakeMesh(Math.ceil(valid.length * 1.5));
    }

    const nowMs = Date.now();
    let recentCount = 0;
    const pulseArr = this.quakePulseAttr.array;

    for (let i = 0; i < valid.length; i++) {
      const ev = valid[i];
      const mag = parseQuakeMag(ev);
      const depth = parseQuakeDepthKm(ev);
      const radius = Math.max(0.32, Math.min(1.45, 0.25 + Math.max(0, mag - 2.0) * 0.19));

      latLonToVec3(ev.lat, ev.lon, QUAKE_RADIUS + radius * 0.35, _pos);
      _scale.set(radius, radius, radius);
      _quat.identity();
      _mat.compose(_pos, _quat, _scale);
      this.quakeMesh.setMatrixAt(i, _mat);

      if (depth < 70) _col.copy(COL_SHALLOW);
      else if (depth <= 300) _col.copy(COL_INTERM);
      else _col.copy(COL_DEEP);
      this.quakeMesh.setColorAt(i, _col);

      const evTs = Date.parse(ev.time || '');
      const isRecent = !Number.isNaN(evTs) && nowMs - evTs <= RECENT_MS && nowMs - evTs >= -3600000;
      pulseArr[i] = isRecent ? 1.0 : 0.0;
      if (isRecent) recentCount++;
    }

    this.recentQuakesCount = recentCount;
    this.quakeMesh.count = valid.length;
    this.quakeMesh.instanceMatrix.needsUpdate = true;
    if (this.quakeMesh.instanceColor) this.quakeMesh.instanceColor.needsUpdate = true;
    this.quakePulseAttr.needsUpdate = true;
    return valid.length;
  }

  setDisasters(events) {
    const valid = [];
    for (let i = 0; i < events.length; i++) {
      const ev = events[i];
      if (typeof ev.lat === 'number' && typeof ev.lon === 'number') {
        valid.push(ev);
      }
    }
    this.disasters = valid;

    if (valid.length > this.disasterCapacity) {
      this._allocDisasterMesh(Math.ceil(valid.length * 1.5));
    }

    const iconArr = this.disasterIconAttr.array;

    for (let i = 0; i < valid.length; i++) {
      const ev = valid[i];
      const dtype = parseDisasterType(ev);
      const alert = parseAlertLevel(ev);
      iconArr[i] = DISASTER_TYPE_INDEX[dtype] ?? 0;

      const size = alert === 'Red' ? 3.3 : alert === 'Orange' ? 2.85 : 2.45;
      latLonToVec3(ev.lat, ev.lon, DISASTER_RADIUS, _pos);
      _norm.copy(_pos).normalize();
      const upRef = Math.abs(_norm.y) > 0.96 ? _upAlt : _up;
      // Tangent quad facing outward from globe center
      _lookMat.lookAt(_pos, _norm.multiplyScalar(-1).add(_pos), upRef);
      _quat.setFromRotationMatrix(_lookMat);
      _scale.set(size, size, 1.0);
      _mat.compose(_pos, _quat, _scale);
      this.disasterMesh.setMatrixAt(i, _mat);

      if (alert === 'Red') _col.copy(COL_RED);
      else if (alert === 'Orange') _col.copy(COL_ORANGE);
      else _col.copy(COL_GREEN);
      this.disasterMesh.setColorAt(i, _col);
    }

    this.disasterMesh.count = valid.length;
    this.disasterMesh.instanceMatrix.needsUpdate = true;
    if (this.disasterMesh.instanceColor) this.disasterMesh.instanceColor.needsUpdate = true;
    this.disasterIconAttr.needsUpdate = true;
    return valid.length;
  }

  setVisibility(kind, visible) {
    if (kind === 'quake') {
      this.quakesVisible = Boolean(visible);
      if (this.quakeMesh) this.quakeMesh.visible = this.quakesVisible;
    } else if (kind === 'disaster') {
      this.disastersVisible = Boolean(visible);
      if (this.disasterMesh) this.disasterMesh.visible = this.disastersVisible;
    }
  }

  hasActivePulse() {
    return this.quakesVisible && this.recentQuakesCount > 0;
  }

  setPulseTime(seconds) {
    this.quakeMat.uniforms.uPulseTime.value = seconds;
  }

  /** Analytical picking: returns nearest visible marker within zoom-scaled angular threshold. */
  pickMarker(lat, lon, camDistance) {
    const maxDeg = Math.max(1.1, Math.min(4.2, camDistance * 0.022));
    const maxDistSq = maxDeg * maxDeg;
    const cosLat = Math.max(0.2, Math.cos(lat * DEG2RAD));
    let best = null;
    let bestScore = maxDistSq;

    if (this.disastersVisible) {
      for (let i = 0; i < this.disasters.length; i++) {
        const ev = this.disasters[i];
        const dLat = ev.lat - lat;
        let dLon = ev.lon - lon;
        if (dLon > 180) dLon -= 360;
        if (dLon < -180) dLon += 360;
        const dSq = dLat * dLat + (dLon * cosLat) ** 2;
        if (dSq < bestScore) {
          bestScore = dSq;
          best = ev;
        }
      }
    }

    if (this.quakesVisible) {
      for (let i = 0; i < this.quakes.length; i++) {
        const ev = this.quakes[i];
        const dLat = ev.lat - lat;
        let dLon = ev.lon - lon;
        if (dLon > 180) dLon -= 360;
        if (dLon < -180) dLon += 360;
        const dSq = dLat * dLat + (dLon * cosLat) ** 2;
        if (dSq < bestScore) {
          bestScore = dSq;
          best = ev;
        }
      }
    }

    return best;
  }

  /** Return loaded layer events within radiusKm of a country or matching its iso2. */
  findNearbyEvents(country, radiusKm = 500.0) {
    if (!country) return [];
    const out = [];
    const seen = new Set();
    const scan = (list) => {
      for (let i = 0; i < list.length; i++) {
        const ev = list[i];
        if (seen.has(ev.id)) continue;
        const matchIso = country.iso2 && ev.country_iso2 && ev.country_iso2 === country.iso2;
        const matchDist =
          typeof ev.lat === 'number' &&
          typeof ev.lon === 'number' &&
          haversineKm(country.centerLat, country.centerLon, ev.lat, ev.lon) <= radiusKm;
        if (matchIso || matchDist) {
          seen.add(ev.id);
          out.push(ev);
        }
      }
    };
    scan(this.quakes);
    scan(this.disasters);
    out.sort((a, b) => String(b.time || '').localeCompare(String(a.time || '')));
    return out.slice(0, 10);
  }

  dispose() {
    if (this.quakeMesh) {
      this.scene.remove(this.quakeMesh);
      this.quakeMesh.geometry.dispose();
      this.quakeMesh = null;
    }
    this.quakeGeo.dispose();
    this.quakeMat.dispose();

    if (this.disasterMesh) {
      this.scene.remove(this.disasterMesh);
      this.disasterMesh.geometry.dispose();
      this.disasterMesh = null;
    }
    this.disasterGeo.dispose();
    this.disasterMat.dispose();
    this.atlasTex.dispose();
  }
}
