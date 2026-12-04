"""Independent legality checker.

Shares no code with the CP-SAT model on purpose: it re-derives every rule from the
geometry, so a modelling bug in the legalizer shows up here.
"""
from __future__ import annotations

import itertools
from dataclasses import dataclass

from .model import Placement, Tech, Tiling, margin_for_tiling


@dataclass
class FlatDev:
    path: str
    kind: str  # n | p
    x: int
    y: int
    w: int
    h: int
    left: str  # diffusion net at left / right end (hierarchically qualified)
    right: str


# ------------------------------------------------------------------ geometry
def _gap(tech: Tech, ka: str, kb: str, axis: str) -> int:
    if axis == "x":
        return tech.x_same_type if ka == kb else tech.x_diff_type
    return tech.y_same_type if ka == kb else tech.y_diff_type


def _abut(tech: Tech, p: FlatDev, q: FlatDev) -> bool:
    """p immediately left of q, sharing one diffusion of the same net."""
    return (p.kind == q.kind and p.h == q.h and p.y == q.y and q.x == p.x + p.w + tech.x_merged
            and p.right == q.left)


def diffusion_strips(tech: Tech, fl: list[FlatDev]) -> dict[str, int]:
    """Union-find over abutted devices: path -> strip id (one continuous active)."""
    parent = {f.path: f.path for f in fl}

    def find(u):
        while parent[u] != u:
            parent[u] = parent[parent[u]]
            u = parent[u]
        return u

    rows: dict[tuple, list[FlatDev]] = {}
    for f in fl:
        rows.setdefault((f.kind, f.y, f.h), []).append(f)
    for row in rows.values():
        row.sort(key=lambda f: f.x)
        for p, q in zip(row, row[1:]):
            if _abut(tech, p, q):
                parent[find(p.path)] = find(q.path)
    ids: dict[str, int] = {}
    return {f.path: ids.setdefault(find(f.path), len(ids)) for f in fl}


def _pair_ok(tech: Tech, a: FlatDev, b: FlatDev, strip: dict | None = None) -> tuple[bool, str]:
    gx, gy = _gap(tech, a.kind, b.kind, "x"), _gap(tech, a.kind, b.kind, "y")
    if b.x >= a.x + a.w + gx or a.x >= b.x + b.w + gx:
        return True, ""
    if b.y >= a.y + a.h + gy or a.y >= b.y + b.h + gy:
        return True, ""
    # the only other legal case: both on one continuous diffusion strip (no overlap)
    if strip and a.path in strip and strip.get(a.path) == strip.get(b.path) and \
            (b.x >= a.x + a.w or a.x >= b.x + b.w):
        return True, "same strip"
    dx = max(b.x - (a.x + a.w), a.x - (b.x + b.w))
    dy = max(b.y - (a.y + a.h), a.y - (b.y + b.h))
    return False, f"spacing {a.path} / {b.path}: dx={dx} (need {gx}) dy={dy} (need {gy})"


def flatten(pl: Placement, prefix: str = "") -> list[FlatDev]:
    """Flatten a placement (with macros / arrays) into absolute device rectangles."""
    out: list[FlatDev] = []

    def walk(pl: Placement, rect, fx: bool, pre: str):
        for n, d in pl.block.devices.items():
            x, y = pl.x[n], pl.y[n]
            if d.is_mos:
                gx, gy = rect(x, y, d.w, d.h)
                L, R = d.end_nets(pl.my[n], pl.dout[n])
                if fx:
                    L, R = R, L
                q = lambda net: net if net in pl.block.ignore_nets else pre + net
                out.append(FlatDev(pre + n, d.kind, gx, gy, d.w, d.h, q(L), q(R)))
                continue
            sub = d.sub
            arr = d.array or {"n": 1, "axis": "y", "mode": "translate"}
            sb = sub.block
            tiled_x = sb.tiling is not None and sb.tiling.axis == "x"
            tiled_y = sb.tiling is not None and sb.tiling.axis == "y"
            hx = 0 if tiled_x else d.clear_x - _clr(sub, "x")
            hy = 0 if tiled_y else d.clear_y - _clr(sub, "y")
            for k in range(arr["n"]):
                ox = k * sub.width if arr["axis"] == "x" else 0
                oy = k * sub.height if arr["axis"] == "y" else 0
                kfx = arr["axis"] == "x" and arr["mode"] == "mirror" and k % 2 == 1
                kfy = arr["axis"] == "y" and arr["mode"] == "mirror" and k % 2 == 1

                def child(cx, cy, cw, ch, x=x, y=y, d=d, ox=ox, oy=oy, kfx=kfx, kfy=kfy, hx=hx, hy=hy):
                    if kfx:
                        cx = sub.width - (cx + cw)
                    if kfy:
                        cy = sub.height - (cy + ch)
                    lx, ly = hx + ox + cx, hy + oy + cy
                    if pl.my[d.name]:
                        lx = d.w - (lx + cw)
                    return rect(x + lx, y + ly, cw, ch)

                walk(sub, child, fx ^ bool(pl.my[d.name]) ^ kfx, f"{pre}{n}[{k}]/")

    walk(pl, lambda x, y, w, h: (x, y), False, prefix)
    return out


def _clr(pl: Placement, axis: str) -> int:
    devs = pl.block.devices
    if axis == "x":
        return min(min(pl.x[n] for n in devs), pl.width - max(pl.x[n] + devs[n].w for n in devs))
    return min(min(pl.y[n] for n in devs), pl.height - max(pl.y[n] + devs[n].h for n in devs))


def _tile_copies(fl: list[FlatDev], til: Tiling, W: int, H: int) -> list[FlatDev]:
    """The two neighbouring copies of the block created by tiling."""
    out = []
    for side in (-1, 1):
        for f in fl:
            if til.axis == "y":
                if til.mode == "mirror":
                    ny = (2 * H - f.y - f.h) if side == 1 else (-f.y - f.h)
                else:
                    ny = f.y + side * H
                out.append(FlatDev(f"tile{side:+d}:" + f.path, f.kind, f.x, ny, f.w, f.h, f.left, f.right))
            else:
                if til.mode == "mirror":
                    nx = (2 * W - f.x - f.w) if side == 1 else (-f.x - f.w)
                    L, R = f.right, f.left
                else:
                    nx, L, R = f.x + side * W, f.left, f.right
                out.append(FlatDev(f"tile{side:+d}:" + f.path, f.kind, nx, f.y, f.w, f.h, L, R))
    return out


# ------------------------------------------------------------------- checks
def check(tech: Tech, pl: Placement, flat: bool = True) -> list[str]:
    """Return a list of violations (empty = legal)."""
    v: list[str] = []
    blk = pl.block
    devs = blk.devices
    # boundary
    for n, d in devs.items():
        if pl.x[n] < 0 or pl.y[n] < 0 or pl.x[n] + d.w > pl.width or pl.y[n] + d.h > pl.height:
            v.append(f"boundary: {n} outside {pl.width}x{pl.height}")
    if blk.height and pl.height != blk.height:
        v.append(f"pitch: height {pl.height} != {blk.height}")
    if blk.width and pl.width != blk.width:
        v.append(f"width {pl.width} != {blk.width}")
    if blk.tiling:
        per = pl.height if blk.tiling.axis == "y" else pl.width
        if per != blk.tiling.period:
            v.append(f"tiling period {per} != {blk.tiling.period}")
    # macro-level overlap (macros carry halos, so plain non-overlap is the rule here)
    names = list(devs)
    for i, j in itertools.combinations(names, 2):
        a, b = devs[i], devs[j]
        if a.is_mos and b.is_mos:
            continue
        if not (pl.x[j] >= pl.x[i] + a.w or pl.x[i] >= pl.x[j] + b.w
                or pl.y[j] >= pl.y[i] + a.h or pl.y[i] >= pl.y[j] + b.h):
            v.append(f"overlap: {i} / {j}")
    # device-level spacing, on the flattened view, including tiling neighbours
    fl = flatten(pl)
    strip = diffusion_strips(tech, fl)
    for a, b in itertools.combinations(fl, 2):
        ok, msg = _pair_ok(tech, a, b, strip)
        if not ok:
            v.append(msg)
    if blk.tiling:
        for a in fl:
            for b in _tile_copies(fl, blk.tiling, pl.width, pl.height):
                ok, msg = _pair_ok(tech, a, b)
                if not ok:
                    v.append("tiling " + msg)
    v += _check_constraints(pl)
    return v


def _cx2(pl, n):
    return 2 * pl.x[n] + pl.block.devices[n].w


def _cy2(pl, n):
    return 2 * pl.y[n] + pl.block.devices[n].h


def _orient_key(pl, n):
    d = pl.block.devices[n]
    return pl.dout[n] if (d.is_mos and d.nf % 2 == 0) else pl.my[n]


def _check_constraints(pl: Placement) -> list[str]:
    v: list[str] = []
    blk = pl.block
    devs = blk.devices
    axis_groups: dict[str, set] = {}
    for c in blk.constraints:
        t, dd = c.type, c.data
        if t == "symmetry":
            vert = dd.get("axis", "vertical") == "vertical"
            C = (lambda n: _cx2(pl, n)) if vert else (lambda n: _cy2(pl, n))
            Q = pl.y if vert else pl.x
            axes = set()
            for a, b in dd.get("pairs", []):
                axes.add(C(a) + C(b))  # = 4 * axis
                if Q[a] != Q[b]:
                    v.append(f"{c.name}: {a},{b} not on the same {'row' if vert else 'column'}")
                ka, kb = _orient_key(pl, a), _orient_key(pl, b)
                mirrored_kind = vert and not (devs[a].is_mos and devs[a].nf % 2 == 0)
                if mirrored_kind and ka == kb:
                    v.append(f"{c.name}: {a},{b} are not mirror images (MY)")
                if not mirrored_kind and ka != kb:
                    v.append(f"{c.name}: {a},{b} orientation differs")
            for s in dd.get("self", []):
                axes.add(2 * C(s))
            if len(axes) > 1:
                v.append(f"{c.name}: devices are not symmetric about one axis ({sorted(a / 4 for a in axes)})")
            if axes:
                axis_groups.setdefault(dd.get("axis_group", c.name), set()).update(axes)
                at = dd.get("axis_at")
                full = 2 * (pl.width if vert else pl.height)
                if at == "center" and axes != {full}:
                    v.append(f"{c.name}: axis not at block centre")
        elif t == "mirror":
            ds = dd["devices"]
            for a, b in zip(ds, ds[1:]):
                even = devs[a].is_mos and devs[a].nf % 2 == 0
                if not even and pl.my[a] == pl.my[b]:
                    v.append(f"{c.name}: {a},{b} not mirrored")
                if even and pl.dout[a] != pl.dout[b]:
                    v.append(f"{c.name}: {a},{b} S/D arrangement differs")
        elif t == "match":
            ds = dd["devices"]
            for a, b in zip(ds, ds[1:]):
                if (pl.my[a], pl.dout[a]) != (pl.my[b], pl.dout[b]):
                    v.append(f"{c.name}: {a},{b} orientation differs")
                if dd.get("same_row", True) and pl.y[a] != pl.y[b]:
                    v.append(f"{c.name}: {a},{b} not on the same row")
        elif t == "align":
            ax, edge = dd.get("axis", "y"), dd.get("edge", "low")
            P = pl.x if ax == "x" else pl.y
            sz = (lambda n: devs[n].w) if ax == "x" else (lambda n: devs[n].h)
            k = {"low": lambda n: 2 * P[n], "center": lambda n: 2 * P[n] + sz(n),
                 "high": lambda n: 2 * (P[n] + sz(n))}[edge]
            if len({k(n) for n in dd["devices"]}) > 1:
                v.append(f"{c.name}: not aligned ({ax}/{edge})")
        elif t == "order":
            ax = dd.get("axis", "x")
            ds = dd["devices"]
            for a, b in zip(ds, ds[1:]):
                if ax == "x" and pl.x[b] < pl.x[a] + devs[a].w:
                    v.append(f"{c.name}: {b} not right of {a}")
                if ax == "y" and pl.y[b] < pl.y[a] + devs[a].h:
                    v.append(f"{c.name}: {b} not above {a}")
        elif t == "region":
            x0, y0, x1, y1 = dd["box"]
            for n in dd["devices"]:
                if pl.x[n] < x0 or pl.y[n] < y0 or pl.x[n] + devs[n].w > x1 or pl.y[n] + devs[n].h > y1:
                    v.append(f"{c.name}: {n} outside region")
        elif t == "keepout":
            x0, y0, x1, y1 = dd["box"]
            for n in dd.get("devices") or list(devs):
                if not (pl.x[n] + devs[n].w <= x0 or pl.x[n] >= x1 or pl.y[n] + devs[n].h <= y0 or pl.y[n] >= y1):
                    v.append(f"{c.name}: {n} inside keep-out")
        elif t == "orient":
            for n in dd["devices"]:
                if "my" in dd and pl.my[n] != int(dd["my"]):
                    v.append(f"{c.name}: {n} MY={pl.my[n]}, want {dd['my']}")
                if "drain_out" in dd and pl.dout[n] != int(dd["drain_out"]):
                    v.append(f"{c.name}: {n} drain_out={pl.dout[n]}, want {dd['drain_out']}")
        elif t == "share_diffusion" and dd.get("mode", "require") == "require":
            m = set(pl.merged)
            ds = dd["devices"]
            for a, b in zip(ds, ds[1:]):
                if (a, b) not in m and (b, a) not in m:
                    v.append(f"{c.name}: {a},{b} do not share a diffusion")
    for g, axes in axis_groups.items():
        if len(axes) > 1:
            v.append(f"axis_group {g}: groups use different axes {sorted(a / 4 for a in axes)}")
    return v


def tiling_margin_ok(tech: Tech, pl: Placement) -> bool:
    if not pl.block.tiling:
        return True
    m = margin_for_tiling(tech, pl.block.tiling)
    return _clr(pl, pl.block.tiling.axis) >= m
