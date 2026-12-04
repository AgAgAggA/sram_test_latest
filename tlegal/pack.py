"""Dense constructive start for the scalable flow.

1. Symmetry islands [Lin, Chang, Lin, TCAD 2009]: the members of one symmetry group
   are placed together.  Each group is small, so its island is solved *exactly*
   (legalizer.legalize) for minimum area.
2. Skyline (left-most fit) packing of islands and free objects into the fixed pitch,
   in global-placement x order, with exact technology gaps between member rectangles.

The result is legal by construction and is then compacted / improved by
scalable.legalize_scalable(init=...).
"""
from __future__ import annotations

import numpy as np

from .legalizer import Options, legalize
from .model import Block, Tech, margin_for_tiling


def build_islands(tech: Tech, rb: Block, island_time_s: float = 1.5):
    """Return rigid rectangles: [{W, H, cx, cy, members: [(name, dx, dy, my, dout)]}]."""
    par = {n: n for n in rb.devices}

    def find(u):
        while par[u] != u:
            par[u] = par[par[u]]
            u = par[u]
        return u

    for c in rb.constraints:
        ds = c.devices()
        for a in ds[1:]:
            par[find(a)] = find(ds[0])
    clusters: dict[str, list[str]] = {}
    for n in rb.devices:
        clusters.setdefault(find(n), []).append(n)
    rects = []
    for root, mem in clusters.items():
        cx = float(np.mean([rb.gp[m][0] + rb.devices[m].w / 2 for m in mem]))
        cy = float(np.mean([rb.gp[m][1] + rb.devices[m].h / 2 for m in mem]))
        if len(mem) == 1:
            d = rb.devices[mem[0]]
            rects.append({"W": d.w, "H": d.h, "cx": cx, "cy": cy, "members": [(mem[0], 0, 0, 0, 0)]})
            continue
        cons = [c for c in rb.constraints if c.devices() and find(c.devices()[0]) == root]
        sub = Block(f"island_{root}", {m: rb.devices[m] for m in mem}, cons, None, None,
                    gp={}, ignore_nets=set(rb.ignore_nets))
        pl = legalize(tech, sub, Options(time_limit_s=island_time_s, w_hpwl=0, w_disp=0, allow_merge=False))
        rects.append({"W": pl.width, "H": pl.height, "cx": cx, "cy": cy,
                      "members": [(m, pl.x[m], pl.y[m], pl.my[m], pl.dout[m]) for m in mem]})
    return rects


def pack_best(tech: Tech, rb: Block, rects, log=None):
    """Try a few orderings; keep the narrowest legal packing."""
    best = None
    for islands_first in (False, True):
        for lam in (0.3, 0.05):
            r = skyline_pack(tech, rb, rects, lam, islands_first)
            if log:
                log(f"  pack(islands_first={islands_first}, lam={lam}): W={r['W']}")
            if best is None or r["W"] < best["W"]:
                best = r
    return best


def skyline_pack(tech: Tech, rb: Block, rects, lam: float = 0.3, islands_first: bool = False):
    height = rb.height or rb.tiling.period
    margin = margin_for_tiling(tech, rb.tiling) if rb.tiling and rb.tiling.axis == "y" else 0
    px, py, pw, ph, pk = (np.zeros(0, int) for _ in range(5))
    out = {"x": {}, "y": {}, "my": {}, "dout": {}}
    key = lambda r: (islands_first and len(r["members"]) == 1, r["cx"] - r["W"] / 2)
    for r in sorted(rects, key=key):
        if r["H"] > height - 2 * margin:
            raise ValueError(f"island of {[m[0] for m in r['members']]} is taller than the pitch")
        mem = [(rb.devices[m], dx, dy) for m, dx, dy, _, _ in r["members"]]
        best = None
        for y in range(margin, height - margin - r["H"] + 1):
            xmin = 0
            if len(px) and len(mem) == 1:  # single object: bottom-left with hole filling
                d = mem[0][0]
                k = 1 if d.kind == "p" else 0
                g = np.where(pk == k, tech.y_same_type, tech.y_diff_type)
                conf = ~((py >= y + d.h + g) | (y >= py + ph + g))
                if conf.any():
                    gx = np.where(pk == k, tech.x_same_type, tech.x_diff_type)[conf]
                    lo, hi = px[conf] - d.w - gx, px[conf] + pw[conf] + gx  # forbidden: lo < x < hi
                    cand = np.unique(np.append(hi, 0))
                    cand = cand[cand >= 0]
                    ok = ~((cand[:, None] > lo[None, :]) & (cand[:, None] < hi[None, :])).any(axis=1)
                    xmin = int(cand[ok].min())
            elif len(px):
                for d, dx, dy in mem:
                    k = 1 if d.kind == "p" else 0
                    g = np.where(pk == k, tech.y_same_type, tech.y_diff_type)
                    conf = ~((py >= y + dy + d.h + g) | (y + dy >= py + ph + g))
                    if conf.any():
                        gx = np.where(pk == k, tech.x_same_type, tech.x_diff_type)
                        xmin = max(xmin, int((px + pw + gx)[conf].max()) - dx)
            cost = 2 * xmin + lam * abs(y + r["H"] / 2 - r["cy"])
            if best is None or cost < best[0]:
                best = (cost, xmin, y)
        _, x, y = best
        for (m, dx, dy, my, dout), (d, _, _) in zip(r["members"], mem):
            out["x"][m], out["y"][m], out["my"][m], out["dout"][m] = x + dx, y + dy, my, dout
            px, py = np.append(px, x + dx), np.append(py, y + dy)
            pw, ph, pk = np.append(pw, d.w), np.append(ph, d.h), np.append(pk, 1 if d.kind == "p" else 0)
    out["W"] = int((px + pw).max())
    out["H"] = height
    return out
