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
    # rank-based spreading: keep the relative order, fill the region
    m = margin_for_tiling(tech, blk.tiling) if blk.tiling else 0

    def spread(v, size, lo, hi):
        order = np.argsort(v, kind="stable")
        tot = sum(size[i] for i in order) or 1
        out = np.zeros(N)
        acc = 0.0
        for i in order:
            out[i] = lo + (hi - lo) * (acc + size[i] / 2) / tot - size[i] / 2
            acc += size[i]
        return out

    ws = [blk.devices[n].w for n in names]
    hs = [blk.devices[n].h for n in names]
    sx = spread(X, ws, 0, W)
    sy = spread(Y, hs, m, H - m)
    return {n: (float(sx[i]), float(sy[i])) for n, i in idx.items()}
