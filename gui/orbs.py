"""gui/orbs.py — Pure-geometry 2D orb engine ported from `thinking-orbs`.

All nine modes (`orbits`, `globe`, `rubik`, `wave`, `web`, `braid`, `ribbon`,
`ring`, `morph`) and both preset sizes (`64`, `20`) are preserved here so any
orb state can be enabled later without rewriting the geometry layer.

Currently the JARVIS HUD exposes only `connecting` (`web` — 48 dots + dynamic
edges at the 64px preset) for low-power Orb mode.
"""
from __future__ import annotations

import math
from dataclasses import dataclass
from typing import Callable

from PyQt6.QtCore import QLineF, QPointF, Qt
from PyQt6.QtGui import QBrush, QColor, QPainter, QPen

# ── Core geometry types ──────────────────────────────────────────────────────

@dataclass
class OrbDot:
    x: float
    y: float
    z: float
    r: float
    white: float      # paper-theme ink in [0, 1]; inverted (1 - white) on dark
    a: float = 1.0


@dataclass
class OrbLine:
    x1: float
    y1: float
    x2: float
    y2: float
    white: float
    w: float
    a: float = 1.0


@dataclass
class OrbFrame:
    dots: list[OrbDot]
    lines: list[OrbLine]


ModeOpts = dict[str, float]
ModeFrame = Callable[[float, float, ModeOpts], OrbFrame]


# ── Shared math primitives (from thinking-orbs/src/engine/core.ts) ──────────

_GOLDEN_ANGLE = math.pi * (3.0 - math.sqrt(5.0))


def lerp(a: float, b: float, f: float) -> float:
    return a + (b - a) * f


def frac(x: float) -> float:
    return x - math.floor(x)


def hash_d(a: float, b: float) -> float:
    h = math.sin(a * 12.9898 + b * 78.233) * 43758.5453
    return h - math.floor(h)


def vnoise(x: float, y: float) -> float:
    xi = math.floor(x)
    yi = math.floor(y)
    fx = x - xi
    fy = y - yi
    fx = fx * fx * (3.0 - 2.0 * fx)
    fy = fy * fy * (3.0 - 2.0 * fy)
    a = hash_d(xi, yi)
    b = hash_d(xi + 1, yi)
    c = hash_d(xi, yi + 1)
    d = hash_d(xi + 1, yi + 1)
    return a + (b - a) * fx + (c - a) * fy + (a - b - c + d) * fx * fy


def fib_dir(i: int, n: int) -> tuple[float, float, float]:
    y = 1.0 - (2.0 * (i + 0.5)) / n
    rad = math.sqrt(max(0.0, 1.0 - y * y))
    a = i * _GOLDEN_ANGLE
    return (rad * math.cos(a), y, rad * math.sin(a))


def angle_delta(a: float, b: float) -> float:
    return math.atan2(math.sin(a - b), math.cos(a - b))


def make_proj(yaw: float, tilt: float, cx: float, cy: float, scale: float):
    st = math.sin(tilt)
    ct = math.cos(tilt)
    sy = math.sin(yaw)
    cyw = math.cos(yaw)

    def proj(x: float, y: float, z: float) -> tuple[float, float, float]:
        x1 = x * cyw + z * sy
        z1 = -x * sy + z * cyw
        y1 = y * ct - z1 * st
        z2 = y * st + z1 * ct
        return (cx + x1 * scale, cy - y1 * scale, z2)

    return proj


def radius_scale(size: float, power: float) -> float:
    return (size / 300.0) ** power


def finalize_frame(dots: list[OrbDot], lines: list[OrbLine],
                   r_min: float = 0.3) -> OrbFrame:
    visible: list[OrbDot] = []
    for d in dots:
        if d.a < 0.02:
            continue
        if d.r < r_min:
            d.r = r_min
        visible.append(d)
    visible.sort(key=lambda d: d.z)
    vis_lines = [l for l in lines if l.a >= 0.02]
    return OrbFrame(dots=visible, lines=vis_lines)


# ── Mode 1: Web ("connecting") — ACTIVE IN UI ────────────────────────────────

def frame_web(size: float, t: float, o: ModeOpts) -> OrbFrame:
    cx = size / 2.0
    cy = size / 2.0
    R = (size / 2.0) * 0.8 * o.get("spread", 1.0)
    pt = make_proj(t * 0.12, 0.32, cx, cy, R)
    rs = radius_scale(size, o.get("rsPow", 0.6))

    node_n = int(o.get("nodeN", 30))
    thr = o.get("thr", 0.72)
    node_r = o.get("nodeR", 1.4)
    node_r_depth = o.get("nodeRDepth", 1.8)
    line_w = max(0.6, o.get("lineW", 0.8) * rs)

    # Nodes on Fibonacci sphere + slow deterministic noise wander
    nodes: list[tuple[float, float, float]] = []
    proj_nodes: list[tuple[float, float, float]] = []
    for i in range(node_n):
        d0, d1, d2 = fib_dir(i, node_n)
        x = d0 + 0.3 * (vnoise(i * 0.31 + 9.0, t * 0.24) - 0.5) * 2.0
        y = d1 + 0.3 * (vnoise(i * 0.53 + 27.0, t * 0.21) - 0.5) * 2.0
        z = d2 + 0.3 * (vnoise(i * 0.77 + 55.0, t * 0.27) - 0.5) * 2.0
        inv_l = 1.0 / max(1e-9, math.sqrt(x * x + y * y + z * z))
        nx, ny, nz = x * inv_l, y * inv_l, z * inv_l
        nodes.append((nx, ny, nz))
        proj_nodes.append(pt(nx, ny, nz))

    lines: list[OrbLine] = []
    dots: list[OrbDot] = []

    thr2 = thr * thr
    for i in range(node_n):
        ni0, ni1, ni2 = nodes[i]
        x1, y1, z1 = proj_nodes[i]
        for j in range(i + 1, node_n):
            nj0, nj1, nj2 = nodes[j]
            dx = ni0 - nj0
            dy = ni1 - nj1
            dz = ni2 - nj2
            d2 = dx * dx + dy * dy + dz * dz
            if d2 >= thr2:
                continue
            dist = math.sqrt(d2)
            x2, y2, z2 = proj_nodes[j]
            depth = ((z1 + z2) * 0.5 + 1.0) * 0.5
            lines.append(OrbLine(
                x1=x1, y1=y1, x2=x2, y2=y2,
                white=0.42,
                a=(1.0 - dist / thr) * (0.3 + 0.55 * depth),
                w=line_w,
            ))

    for i in range(node_n):
        px, py, z = proj_nodes[i]
        depth = (z + 1.0) * 0.5
        pulse = 1.0 + 0.25 * math.sin(t * 1.4 + i * 2.7)
        dots.append(OrbDot(
            x=px, y=py, z=z,
            r=(node_r + node_r_depth * depth) * pulse * rs,
            white=0.55 - 0.45 * depth,
            a=1.0,
        ))

    # Bright signal packets travelling along paired nodes
    signals = int(o.get("signals", 5))
    for s in range(signals):
        phase = t * 0.55 + s * 7.31
        seg = math.floor(phase)
        a_idx = min(node_n - 1, math.floor(hash_d(seg, s * 3.1 + 1.7) * node_n))
        b_idx = min(node_n - 1, math.floor(hash_d(seg, s * 5.7 + 4.2) * node_n))
        if a_idx == b_idx:
            continue
        f = frac(phase)
        na, nb = nodes[a_idx], nodes[b_idx]
        x = lerp(na[0], nb[0], f)
        y = lerp(na[1], nb[1], f)
        z = lerp(na[2], nb[2], f)
        l = max(1e-6, math.sqrt(x * x + y * y + z * z))
        px, py, zr = pt(x / l, y / l, z / l)
        depth = (zr + 1.0) * 0.5
        dots.append(OrbDot(
            x=px, y=py, z=zr,
            r=(node_r * 1.5 + node_r_depth * depth) * rs,
            white=0.05,
            a=0.5 + 0.5 * depth,
        ))

    return finalize_frame(dots, lines, o.get("rMin", 0.3))


# ── Mode 2: Orbits ("working") ───────────────────────────────────────────────

def frame_orbits(size: float, t: float, o: ModeOpts) -> OrbFrame:
    cx = size / 2.0
    cy = size / 2.0
    R = (size / 2.0) * 0.82
    pt = make_proj(t * 0.12, 0.3, cx, cy, 1.0)
    rs = radius_scale(size, o.get("rsPow", 0.6))

    dots: list[OrbDot] = []
    orbit_n = int(o.get("orbitN", 12))
    ghost_n = int(o.get("ghostN", 40))
    particles = int(o.get("particles", 3))
    ghost_r = o.get("ghostR", 0.9) * rs
    ghost_a = o.get("ghostA", 0.5)
    part_r = o.get("partR", 1.2)
    part_r_depth = o.get("partRDepth", 1.6)

    for orb in range(orbit_n):
        h1 = hash_d(orb, 1.7)
        h2 = hash_d(orb, 5.2)
        h3 = hash_d(orb, 8.9)
        ro = R * (0.45 + 0.52 * h1)
        th = h1 * 2.0 * math.pi
        phi = math.acos(max(-1.0, min(1.0, 2.0 * h2 - 1.0)))
        nx = math.sin(phi) * math.cos(th)
        ny = math.cos(phi)
        nz = math.sin(phi) * math.sin(th)
        ux, uy, uz = -ny, nx, 0.0
        ul = max(1e-6, math.sqrt(ux * ux + uy * uy))
        ux /= ul
        uy /= ul
        vx = ny * uz - nz * uy
        vy = nz * ux - nx * uz
        vz = nx * uy - ny * ux
        speed = (0.25 + 0.55 * h3) * (1.0 if h3 > 0.5 else -1.0)

        for k in range(ghost_n):
            a = (k / ghost_n) * 2.0 * math.pi
            ca, sa = math.cos(a), math.sin(a)
            px, py, z = pt((ux * ca + vx * sa) * ro,
                           (uy * ca + vy * sa) * ro,
                           (uz * ca + vz * sa) * ro)
            depth = (z / ro + 1.0) * 0.5
            dots.append(OrbDot(px, py, z, ghost_r, 0.72, ghost_a * (0.4 + 0.6 * depth)))

        for m in range(particles):
            a = t * speed + (m / particles) * 2.0 * math.pi + h2 * 6.0
            ca, sa = math.cos(a), math.sin(a)
            px, py, z = pt((ux * ca + vx * sa) * ro,
                           (uy * ca + vy * sa) * ro,
                           (uz * ca + vz * sa) * ro)
            depth = (z / ro + 1.0) * 0.5
            dots.append(OrbDot(px, py, z, (part_r + part_r_depth * depth) * rs,
                               0.3 - 0.22 * depth, 1.0))

    return finalize_frame(dots, [], o.get("rMin", 0.3))


# ── Modes 3–5: Lattice modes — Globe, Rubik, Wave ───────────────────────────

def _solve_cycle(time_val: float, count: int, slot_dur: float, rest: float):
    cyc = 2.0 * count * slot_dur + rest
    tc = time_val % cyc
    amount = [0.0] * count
    active = -1
    if tc < 2.0 * count * slot_dur:
        slot = int(math.floor(tc / slot_dur))
        p = (tc - slot * slot_dur) / slot_dur
        cl = min(1.0, p / 0.7)
        ep = 1.0 - (1.0 - cl) ** 3
        if slot < count:
            for i in range(slot):
                amount[i] = 1.0
            amount[slot] = ep
            active = slot
        else:
            u = 2 * count - 1 - slot
            for i in range(u):
                amount[i] = 1.0
            amount[u] = 1.0 - ep
            active = u
    return amount, active


def _make_moves(count: int) -> list[tuple[int, float, float, float]]:
    moves: list[tuple[int, float, float, float]] = []
    for i in range(count):
        axis = min(2, int(math.floor(hash_d(i, 2.3) * 3.0)))
        lo = -1.0 + 0.5 * min(3, int(math.floor(hash_d(i, 5.9) * 4.0)))
        direction = 1.0 if hash_d(i, 7.7) < 0.5 else -1.0
        moves.append((axis, lo, lo + 0.5, direction * math.pi * 0.5))
    return moves


def _apply_moves(x: float, y: float, z: float, moves, amount, active):
    in_active = False
    for i, (axis, lo, hi, ang) in enumerate(moves):
        am = amount[i]
        if am <= 0.0:
            continue
        coord = x if axis == 0 else (y if axis == 1 else z)
        if coord < lo or coord >= hi:
            continue
        if i == active:
            in_active = True
        a = ang * am
        ca, sa = math.cos(a), math.sin(a)
        if axis == 0:
            y, z = y * ca - z * sa, y * sa + z * ca
        elif axis == 1:
            x, z = x * ca + z * sa, -x * sa + z * ca
        else:
            x, y = x * ca - y * sa, x * sa + y * ca
    return x, y, z, in_active


def frame_globe(size: float, t: float, o: ModeOpts) -> OrbFrame:
    spin = 0.5
    cx, cy = size / 2.0, size / 2.0
    radius = (size / 2.0) * 0.82
    tilt = 0.4 + 0.06 * math.sin(t * 0.35)
    pt = make_proj(t * spin, tilt, cx, cy, radius)
    scan = t * (spin + (1.7 - spin) * o.get("scanMul", 1.0))
    rs = radius_scale(size, o.get("rsPow", 0.6))
    dim_base = o.get("dimBase", 1.0)

    dots: list[OrbDot] = []
    lat_rings = int(o.get("latRings", 17))
    lon_density = o.get("lonDensity", 44.0)
    r_base = o.get("rBase", 0.6)
    r_depth = o.get("rDepth", 1.7)
    r_boost = o.get("rBoost", 1.0)
    ink_far = o.get("inkFar", 0.62)
    ink_span = o.get("inkSpan", 0.54)

    for li in range(lat_rings + 1):
        lat = -math.pi * 0.5 + (li / lat_rings) * math.pi
        cos_lat = math.cos(lat)
        sin_lat = math.sin(lat)
        lon_count = max(1, round(abs(cos_lat) * lon_density))
        for lj in range(lon_count):
            lon = (lj / lon_count) * 2.0 * math.pi
            px, py, z = pt(cos_lat * math.cos(lon), sin_lat, cos_lat * math.sin(lon))
            depth = (z + 1.0) * 0.5
            d = angle_delta(lon + t * spin, scan)
            boost = math.exp(-(d * d) / 0.18) * max(0.0, z)
            dots.append(OrbDot(
                px, py, z,
                (r_base + r_depth * depth + r_boost * boost) * rs,
                ink_far - ink_span * depth,
                dim_base + (1.0 - dim_base) * min(1.0, boost),
            ))
    return finalize_frame(dots, [], o.get("rMin", 0.3))


def frame_rubik(size: float, t: float, o: ModeOpts) -> OrbFrame:
    cx, cy = size / 2.0, size / 2.0
    R = (size / 2.0) * 0.82
    pt = make_proj(t * 0.55, 0.35 + 0.1 * math.sin(t * 0.9), cx, cy, R)
    rs = radius_scale(size, o.get("rsPow", 0.6))
    move_count = int(o.get("moveCount", 14))
    moves = _make_moves(move_count)
    amount, active = _solve_cycle(t, move_count, 0.42, 1.2)

    dots: list[OrbDot] = []
    lat_rings = int(o.get("latRings", 15))
    lon_density = o.get("lonDensity", 40.0)
    r_base = o.get("rBase", 0.6)
    r_depth = o.get("rDepth", 1.7)
    r_active = o.get("rActive", 0.3)
    ink_far = o.get("inkFar", 0.62)
    ink_span = o.get("inkSpan", 0.54)

    for li in range(lat_rings + 1):
        lat = -math.pi * 0.5 + (li / lat_rings) * math.pi
        cos_lat = math.cos(lat)
        sin_lat = math.sin(lat)
        lon_count = max(1, round(abs(cos_lat) * lon_density))
        for lj in range(lon_count):
            lon = (lj / lon_count) * 2.0 * math.pi
            x, y, z, in_active = _apply_moves(
                cos_lat * math.cos(lon), sin_lat, cos_lat * math.sin(lon),
                moves, amount, active,
            )
            px, py, zr = pt(x, y, z)
            depth = (zr + 1.0) * 0.5
            dots.append(OrbDot(
                px, py, zr,
                (r_base + r_depth * depth + (r_active if in_active else 0.0)) * rs,
                ink_far - ink_span * depth - (0.14 if in_active else 0.0),
                1.0,
            ))
    return finalize_frame(dots, [], o.get("rMin", 0.3))


def frame_wave(size: float, t: float, o: ModeOpts) -> OrbFrame:
    cx, cy = size / 2.0, size / 2.0
    R = (size / 2.0) * 0.874
    pt = make_proj(t * 0.18, 0.38, cx, cy, 1.0)
    rs = radius_scale(size, o.get("rsPow", 0.6))

    dots: list[OrbDot] = []
    rings = int(o.get("rings", 15))
    lon_density = o.get("lonDensity", 40.0)
    r_base = o.get("rBase", 0.6)
    r_depth = o.get("rDepth", 1.7)

    for ri in range(rings + 1):
        lat = -math.pi * 0.5 + (ri / rings) * math.pi
        cos_lat = math.cos(lat)
        sin_lat = math.sin(lat)
        w = 0.62 * math.sin(t * 2.1 - ri * 0.52) + 0.38 * math.sin(t * 1.27 + ri * 0.83)
        rr = R * (0.88 + 0.105 * w)
        lon_count = max(1, round(abs(cos_lat) * lon_density))
        crest = max(0.0, w)
        for lj in range(lon_count):
            lon = (lj / lon_count) * 2.0 * math.pi
            px, py, z = pt(cos_lat * math.cos(lon) * rr, sin_lat * rr,
                           cos_lat * math.sin(lon) * rr)
            depth = (z / R + 1.0) * 0.5
            dots.append(OrbDot(
                px, py, z,
                (r_base + r_depth * depth) * (1.0 + 0.4 * crest) * rs,
                0.66 - 0.56 * depth - 0.1 * crest,
                1.0,
            ))
    return finalize_frame(dots, [], o.get("rMin", 0.3))


# ── Mode 6: Braid ("weaving") ────────────────────────────────────────────────

def frame_braid(size: float, t: float, o: ModeOpts) -> OrbFrame:
    cx, cy = size / 2.0, size / 2.0
    R = (size / 2.0) * 0.76
    pt = make_proj(t * 0.4, 0.3, cx, cy, 1.0)
    rs = radius_scale(size, o.get("rsPow", 0.6))

    dots: list[OrbDot] = []
    ghost_n = int(o.get("ghostN", 150))
    for i in range(ghost_n):
        d = fib_dir(i, ghost_n)
        px, py, z = pt(d[0] * R, d[1] * R, d[2] * R)
        depth = (z / R + 1.0) * 0.5
        dots.append(OrbDot(px, py, z, 0.8 * rs, 0.78, 0.1 + 0.22 * depth))

    strand_n = int(o.get("strandN", 52))
    turns = o.get("turns", 3.0)
    r_base = o.get("rBase", 1.2)
    r_depth = o.get("rDepth", 1.8)
    for s in range(3):
        phase = (s / 3.0) * 2.0 * math.pi
        for i in range(strand_n):
            u = (frac(i / strand_n + t * 0.045) * 2.0 - 1.0) * 0.96
            surf = math.sqrt(max(0.0, 1.0 - u * u))
            end_fade = min(1.0, (1.0 - abs(u)) / 0.1)
            a = u * math.pi * turns + phase
            weave = 1.0 + 0.075 * math.sin(u * math.pi * turns * 2.0 + phase * 2.0 + t * 0.8)
            rr = surf * R * weave
            px, py, zr = pt(math.cos(a) * rr, u * R * weave, math.sin(a) * rr)
            depth = (zr / R + 1.0) * 0.5
            dots.append(OrbDot(
                px, py, zr,
                (r_base + r_depth * depth) * rs,
                0.55 - 0.45 * depth,
                end_fade * (0.45 + 0.55 * depth),
            ))
    return finalize_frame(dots, [], o.get("rMin", 0.3))


# ── Modes 7 & 8: Ribbon ("composing") & Ring ("breathing") ──────────────────

def frame_ribbon(size: float, t: float, o: ModeOpts) -> OrbFrame:
    cx, cy = size / 2.0, size / 2.0
    R = (size / 2.0) * 0.78
    spin = o.get("spin", 1.0)
    cam_tilt = 0.3
    pt = make_proj(t * 0.1 * spin, cam_tilt, cx, cy, 1.0)
    rs = radius_scale(size, o.get("rsPow", 0.6))

    dots: list[OrbDot] = []
    ghost_n = int(o.get("ghostN", 150))
    for i in range(ghost_n):
        d = fib_dir(i, ghost_n)
        px, py, z = pt(d[0] * R, d[1] * R, d[2] * R)
        depth = (z / R + 1.0) * 0.5
        dots.append(OrbDot(px, py, z, 0.8 * rs, 0.78, 0.1 + 0.22 * depth))

    face_on = bool(o.get("faceOn", 0.0))
    ya = t * 0.24 * spin
    ta = -cam_tilt if face_on else 0.55 + 0.3 * math.sin(t * 0.18) * spin
    ux, uy, uz = math.cos(ya), 0.0, math.sin(ya)
    vx, vy, vz = -uz * math.sin(ta), math.cos(ta), ux * math.sin(ta)
    nx = uy * vz - uz * vy
    ny = uz * vx - ux * vz
    nz = ux * vy - uy * vx

    wob_mul = o.get("wobMul", 1.0)
    wob_amp = 0.23 * wob_mul
    base_r = (R / (1.0 + 0.85 * wob_amp)) if face_on else R

    base_lanes = o.get("lanes", 5.0)
    segs = int(o.get("segs", 88))
    lanes = max(1, round(base_lanes * o.get("bandMul", 1.0)))
    r_base = o.get("rBase", 1.1)
    r_depth = o.get("rDepth", 1.7)

    for w in range(lanes):
        lane_off = (w - (lanes - 1) / 2.0) * 0.075
        edge = abs(w - (lanes - 1) / 2.0) / max(1.0, (lanes - 1) / 2.0)
        for k in range(segs):
            a = (k / segs) * 2.0 * math.pi
            wob = (0.16 * math.sin(a * 3.0 - t * 1.7 + w * 0.22)
                   + 0.07 * math.sin(a * 5.0 + t * 1.1)) * wob_mul
            radial = (1.0 + wob) if face_on else 1.0
            off = lane_off if face_on else (lane_off + wob)
            ca, sa = math.cos(a), math.sin(a)
            x = ux * ca + vx * sa + nx * off
            y = uy * ca + vy * sa + ny * off
            z = uz * ca + vz * sa + nz * off
            l = max(1e-9, math.sqrt(x * x + y * y + z * z))
            rr = base_r * radial
            px, py, zr = pt((x / l) * rr, (y / l) * rr, (z / l) * rr)
            depth = (zr / R + 1.0) * 0.5
            dots.append(OrbDot(
                px, py, zr,
                (r_base + r_depth * depth) * (1.0 - 0.25 * edge) * rs,
                0.52 - 0.44 * depth + 0.18 * edge,
                0.4 + 0.6 * depth,
            ))
    return finalize_frame(dots, [], o.get("rMin", 0.3))


# ── Mode 9: Morph ("shaping") ────────────────────────────────────────────────

def _smooth_e(x: float) -> float:
    return x * x * (3.0 - 2.0 * x)


def _poly_path(verts: list[tuple[float, float]]):
    V = len(verts)
    L: list[float] = []
    total = 0.0
    for i in range(V):
        a = verts[i]
        b = verts[(i + 1) % V]
        l = math.hypot(b[0] - a[0], b[1] - a[1])
        L.append(l)
        total += l

    def sample(f: float) -> tuple[float, float]:
        target = f * total
        i = 0
        while target > L[i] and i < V - 1:
            target -= L[i]
            i += 1
        a = verts[i]
        b = verts[(i + 1) % V]
        ff = min(1.0, target / L[i]) if L[i] else 0.0
        return (a[0] + (b[0] - a[0]) * ff, a[1] + (b[1] - a[1]) * ff)

    return sample


def _circle_path(f: float) -> tuple[float, float]:
    a = -math.pi * 0.5 + f * 2.0 * math.pi
    return (math.cos(a) * 0.24, math.sin(a) * 0.24)


_MORPH_CYCLE = [
    _circle_path,
    _poly_path([(0.0, -0.26), (0.24, 0.16), (-0.24, 0.16)]),
    _poly_path([(0.0, -0.2), (0.2, -0.2), (0.2, 0.2), (-0.2, 0.2), (-0.2, -0.2)]),
]


def frame_morph(size: float, t: float, o: ModeOpts) -> OrbFrame:
    hold, morph = 1.4, 0.9
    seg_dur = hold + morph
    K = len(_MORPH_CYCLE)
    tc = t % (seg_dur * K)
    k = int(math.floor(tc / seg_dur))
    local = tc - k * seg_dur
    m = _smooth_e((local - hold) / morph) if local > hold else 0.0
    sprd = o.get("spread", 1.0)

    pA = _MORPH_CYCLE[k]
    pB = _MORPH_CYCLE[(k + 1) % K]
    M = 160
    pts: list[tuple[float, float]] = []
    for i in range(M):
        f = i / M
        a = pA(f)
        b = pB(f)
        pts.append(((a[0] + (b[0] - a[0]) * m) * sprd,
                    (a[1] + (b[1] - a[1]) * m) * sprd))
    L: list[float] = []
    total = 0.0
    for i in range(M):
        a = pts[i]
        b = pts[(i + 1) % M]
        l = math.hypot(b[0] - a[0], b[1] - a[1])
        L.append(l)
        total += l

    n = max(6, round(34.0 * o.get("iconD", 1.0)))
    re = o.get("rDot", 0.021) * 1.35 * sprd
    pulse = 1.0 + 0.02 * math.sin(local * 3.1)

    dots: list[OrbDot] = []
    c2 = size / 2.0
    seg = 0
    acc = 0.0
    for k2 in range(n):
        target = (k2 / n) * total
        while acc + L[seg] < target and seg < M - 1:
            acc += L[seg]
            seg += 1
        a = pts[seg]
        b = pts[(seg + 1) % M]
        f = min(1.0, (target - acc) / L[seg]) if L[seg] else 0.0
        x = (a[0] + (b[0] - a[0]) * f) * pulse
        y = (a[1] + (b[1] - a[1]) * f) * pulse
        dots.append(OrbDot(c2 + x * size, c2 + y * size, 0.0,
                           max(0.35, re * size), 0.1, 1.0))
    return finalize_frame(dots, [], o.get("rMin", 0.25))


# ── Registry, Profiles & Shipped Presets ────────────────────────────────────

MODE_FRAMES: dict[str, ModeFrame] = {
    "orbits": frame_orbits,
    "globe": frame_globe,
    "rubik": frame_rubik,
    "wave": frame_wave,
    "web": frame_web,
    "braid": frame_braid,
    "ribbon": frame_ribbon,
    "ring": frame_ribbon,
    "morph": frame_morph,
}

STATE_TO_MODE: dict[str, str] = {
    "working": "orbits",
    "searching": "globe",
    "solving": "rubik",
    "listening": "wave",
    "connecting": "web",
    "weaving": "braid",
    "composing": "ribbon",
    "breathing": "ring",
    "shaping": "morph",
}

_COUNT_PAIRS = (("latRings", "lonDensity"), ("rings", "lonDensity"), ("lanes", "segs"))
_COUNT_KEYS = ("orbitN", "ghostN", "nodeN", "strandN", "signals")
_RADIUS_KEYS = (
    "rBase", "rDepth", "rActive", "rDot", "ghostR",
    "partR", "partRDepth", "nodeR", "nodeRDepth",
)

BASE_PROFILES: dict[str, ModeOpts] = {
    "globe": {
        "latRings": 17, "lonDensity": 44, "rBase": 0.6, "rDepth": 1.7,
        "rBoost": 1.0, "inkFar": 0.62, "inkSpan": 0.54, "rsPow": 0.6, "rMin": 0.3,
    },
    "orbits": {
        "orbitN": 12, "ghostN": 40, "ghostR": 0.9, "ghostA": 0.5,
        "particles": 3, "partR": 1.2, "partRDepth": 1.6, "rsPow": 0.6, "rMin": 0.3,
    },
    "rubik": {
        "latRings": 15, "lonDensity": 40, "moveCount": 14, "rBase": 0.6,
        "rDepth": 1.7, "rActive": 0.3, "inkFar": 0.62, "inkSpan": 0.54,
        "rsPow": 0.6, "rMin": 0.3,
    },
    "wave": {
        "rings": 15, "lonDensity": 40, "rBase": 0.6, "rDepth": 1.7,
        "rsPow": 0.6, "rMin": 0.3,
    },
    "web": {
        "nodeN": 30, "thr": 0.72, "signals": 5, "nodeR": 1.4,
        "nodeRDepth": 1.8, "lineW": 0.8, "rsPow": 0.6, "rMin": 0.3,
    },
    "braid": {
        "strandN": 52, "turns": 3.0, "ghostN": 150, "rBase": 1.2,
        "rDepth": 1.8, "rsPow": 0.6, "rMin": 0.3,
    },
    "ribbon": {
        "lanes": 5, "segs": 88, "ghostN": 150, "rBase": 1.1,
        "rDepth": 1.7, "rsPow": 0.6, "rMin": 0.3,
    },
    "ring": {
        "lanes": 5, "segs": 88, "ghostN": 0, "faceOn": 1,
        "rBase": 1.1, "rDepth": 1.7, "rsPow": 0.6, "rMin": 0.3,
    },
    "morph": {
        "rDot": 0.021, "iconD": 1.0, "rMin": 0.25,
    },
}

PRESETS: dict[str, dict[int, dict]] = {
    "orbits": {
        64: {"speed": 1.885, "count": 1.0, "size": 1.0},
        20: {"speed": 3.9, "count": 0.238, "size": 2.4},
    },
    "globe": {
        64: {"speed": 2.015, "count": 0.42, "size": 1.15, "extra": {"scanMul": 4.08, "dimBase": 0.45}},
        20: {"speed": 2.665, "count": 0.105, "size": 1.75, "extra": {"scanMul": 4.335, "dimBase": 0.45}},
    },
    "rubik": {
        64: {"speed": 1.82, "count": 0.35, "size": 1.05},
        20: {"speed": 1.95, "count": 0.088, "size": 1.9},
    },
    "wave": {
        64: {"speed": 4.388, "count": 0.341, "size": 1.0},
        20: {"speed": 3.998, "count": 0.105, "size": 1.6},
    },
    "web": {
        64: {"speed": 3.315, "count": 1.35, "size": 0.95},
        20: {"speed": 6.63, "count": 0.25, "size": 1.52},
    },
    "braid": {
        64: {"speed": 1.625, "count": 0.5, "size": 1.0},
        20: {"speed": 2.75, "count": 0.1125, "size": 1.36},
    },
    "ribbon": {
        64: {"speed": 2.34, "count": 0.25, "size": 0.85, "extra": {"spin": 0.0, "bandMul": 3.9, "wobMul": 1.0}},
        20: {"speed": 3.12, "count": 0.051, "size": 1.073, "extra": {"spin": 0.0, "bandMul": 4.94, "wobMul": 1.0}},
    },
    "ring": {
        64: {"speed": 3.24, "count": 0.25, "size": 0.956, "extra": {"spin": 0.0, "bandMul": 3.627, "wobMul": 0.368}},
        20: {"speed": 3.78, "count": 0.028, "size": 1.622, "extra": {"spin": 0.0, "bandMul": 3.968, "wobMul": 0.565}},
    },
    "morph": {
        64: {"speed": 2.405, "count": 0.702, "size": 0.395, "extra": {"spread": 1.45}},
        20: {"speed": 2.08, "count": 0.53, "size": 1.011, "extra": {"spread": 1.45}},
    },
}


def scale_counts(opts: ModeOpts, scale: float) -> ModeOpts:
    out = dict(opts)
    done: set[str] = set()
    rt = math.sqrt(scale)
    for a, b in _COUNT_PAIRS:
        if a in out and b in out and a not in done and b not in done:
            out[a] = max(2, round(out[a] * rt))
            out[b] = max(2, round(out[b] * rt))
            done.add(a)
            done.add(b)
    for k in _COUNT_KEYS:
        if k in out and out[k] != 0 and k not in done:
            out[k] = max(1, round(out[k] * scale))
    if "iconD" in out:
        out["iconD"] = max(0.02, out["iconD"] * scale)
    return out


def scale_radii(opts: ModeOpts, scale: float) -> ModeOpts:
    out = dict(opts)
    for k in _RADIUS_KEYS:
        if k in out:
            out[k] = out[k] * scale
    out["rSizeMul"] = out.get("rSizeMul", 1.0) * scale
    return out


@dataclass(frozen=True)
class ResolvedPreset:
    state: str
    mode: str
    size: int
    speed: float
    opts: ModeOpts


_PRESET_CACHE: dict[tuple[str, int], ResolvedPreset] = {}


def resolve_preset(state: str = "connecting", size: int = 64) -> ResolvedPreset:
    """Resolve a (state, size) pair to its mode, speed, and scaled draw opts."""
    key = (state, size)
    hit = _PRESET_CACHE.get(key)
    if hit is not None:
        return hit
    mode = STATE_TO_MODE[state]
    preset = PRESETS[mode][size]
    opts: ModeOpts = dict(BASE_PROFILES[mode])
    if preset["count"] != 1.0:
        opts = scale_counts(opts, preset["count"])
    if preset["size"] != 1.0:
        opts = scale_radii(opts, preset["size"])
    if "extra" in preset:
        opts.update(preset["extra"])
    resolved = ResolvedPreset(state=state, mode=mode, size=size,
                              speed=preset["speed"], opts=opts)
    _PRESET_CACHE[key] = resolved
    return resolved


# ── QPainter renderer for OrbFrame ───────────────────────────────────────────

def _tint_rgb(base: QColor, ink: float) -> tuple[int, int, int]:
    """Scale `base` RGB cleanly by dark-theme ink intensity in [0, 1]."""
    k = max(0.0, min(1.0, ink))
    return (
        int(base.red() * k + 0.5),
        int(base.green() * k + 0.5),
        int(base.blue() * k + 0.5),
    )


def paint_orb_frame(
    p: QPainter,
    frame: OrbFrame,
    cx: float,
    cy: float,
    target_size: float,
    canonical_size: float,
    node_col: QColor,
    line_col: QColor,
    signal_col: QColor,
) -> None:
    """Draw a canonical OrbFrame scaled cleanly onto (cx, cy) with zero glow."""
    if canonical_size <= 0 or target_size <= 0:
        return
    scale = target_size / canonical_size
    ox = cx - target_size * 0.5
    oy = cy - target_size * 0.5
    # Line width grows sub-linearly so edges stay crisp and clearly legible at HUD scale
    lw_scale = scale ** 0.55

    # 1. Edges first, so nodes sit cleanly on top
    p.setBrush(Qt.BrushStyle.NoBrush)
    for l in frame.lines:
        ink = min(1.0, (1.0 - max(0.0, min(1.0, l.white))) * 1.28)
        r, g, b = _tint_rgb(line_col, ink)
        alpha = max(0, min(255, int(min(1.0, l.a * 1.18) * 255.0 + 0.5)))
        pen = QPen(QColor(r, g, b, alpha), max(0.95, l.w * lw_scale))
        pen.setCapStyle(Qt.PenCapStyle.RoundCap)
        p.setPen(pen)
        p.drawLine(QLineF(
            ox + l.x1 * scale, oy + l.y1 * scale,
            ox + l.x2 * scale, oy + l.y2 * scale,
        ))

    # 2. Z-sorted dots (nodes + signal packets)
    p.setPen(Qt.PenStyle.NoPen)
    for d in frame.dots:
        ink = 1.0 - max(0.0, min(1.0, d.white))
        # Signal packets in `web` carry white == 0.05 (near-white brightest marks)
        base = signal_col if d.white <= 0.08 else node_col
        r, g, b = _tint_rgb(base, ink)
        alpha = max(0, min(255, int(d.a * 255.0 + 0.5)))
        p.setBrush(QBrush(QColor(r, g, b, alpha)))
        rad = d.r * scale
        p.drawEllipse(QPointF(ox + d.x * scale, oy + d.y * scale), rad, rad)
