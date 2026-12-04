"""Minimal quadratic global placement, standing in for a real analytical placer.

The legalizer only needs a target position per device; any global placer
(ePlace-style, MAGICAL, ALIGN, a hand sketch) can supply `block.gp` instead.
"""
from __future__ import annotations

import math

import numpy as np

from .model import Block, Tech, margin_for_tiling


def estimate_width(tech: Tech, blk: Block) -> int:
    if blk.width:
        return blk.width
    H = blk.height or blk.tiling.period if blk.tiling else blk.height
    area = sum((d.w + tech.x_max_gap) * (d.h + tech.y_same_type) for d in blk.devices.values())
    if not H:
        return max(4, int(math.sqrt(area * 2)))
    return max(max(d.w for d in blk.devices.values()) + 2, int(math.ceil(area / H * 1.4)))


def quadratic_gp(tech: Tech, blk: Block, anchor: float = 1e-3) -> dict[str, tuple[float, float]]:
    names = list(blk.devices)
    idx = {n: i for i, n in enumerate(names)}
    N = len(names)
    W = estimate_width(tech, blk)
    H = blk.height or (blk.tiling.period if blk.tiling and blk.tiling.axis == "y" else W)
    L = np.zeros((N, N))
    bx, by = np.zeros(N), np.zeros(N)
    nets: dict[str, list[int]] = {}
    for n, d in blk.devices.items():
        for net in set(d.nets()) - blk.ignore_nets:
            nets.setdefault(net, []).append(idx[n])
    for net, mem in nets.items():
        k = len(mem) + (1 if net in blk.pins else 0)
        if k < 2:
            continue
        wgt = 1.0 / (k - 1)
        for a in range(len(mem)):
            for b in range(a + 1, len(mem)):
                i, j = mem[a], mem[b]
                L[i, i] += wgt; L[j, j] += wgt; L[i, j] -= wgt; L[j, i] -= wgt
        if net in blk.pins:
            px, py = blk.pins[net]
            for i in mem:
                L[i, i] += wgt; bx[i] += wgt * px; by[i] += wgt * py
    for i in range(N):  # weak pull to the centre keeps the system non-singular
        L[i, i] += anchor; bx[i] += anchor * W / 2; by[i] += anchor * H / 2
    X, Y = np.linalg.solve(L, bx), np.linalg.solve(L, by)
    # 2-D spreading by recursive area bisection (keeps relative order, uniform density).
    m = margin_for_tiling(tech, blk.tiling) if blk.tiling else 0
    ws = [blk.devices[n].w for n in names]
    hs = [blk.devices[n].h for n in names]
    area = [(ws[i] + tech.x_max_gap) * (hs[i] + tech.y_same_type) for i in range(N)]
    out = {}

    def bisect(ids, x0, y0, x1, y1):
        if len(ids) == 1:
            i = ids[0]
            out[names[i]] = ((x0 + x1) / 2 - ws[i] / 2, (y0 + y1) / 2 - hs[i] / 2)
            return
        horiz = 2 * (x1 - x0) >= (y1 - y0)  # 1 CPP = 2 fin pitches
        ids = sorted(ids, key=lambda i: ((X[i] if horiz else Y[i]), i))
        tot, acc, k = sum(area[i] for i in ids), 0.0, 0
        while k < len(ids) - 1 and acc + area[ids[k]] / 2 < tot / 2:
            acc += area[ids[k]]
            k += 1
        k = max(1, k)
        f = sum(area[i] for i in ids[:k]) / tot
        if horiz:
            xm = x0 + (x1 - x0) * f
            bisect(ids[:k], x0, y0, xm, y1)
            bisect(ids[k:], xm, y0, x1, y1)
        else:
            ym = y0 + (y1 - y0) * f
            bisect(ids[:k], x0, y0, x1, ym)
            bisect(ids[k:], x0, ym, x1, y1)

    bisect(list(range(N)), 0, m, W, H - m)
    return out
