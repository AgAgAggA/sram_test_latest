"""Scalable legalization: fix the topology, solve, then relax it locally.

For every pair of objects exactly one relation is fixed:  H (i left of j)  or  V (i below j).
With all relations fixed, non-overlap is a system of difference constraints

        x_j - x_i >= w_i + gap_x(i,j)        y_j - y_i >= h_i + gap_y(i,j)

i.e. the horizontal / vertical constraint graphs of layout compaction
[Liao & Wong, TCAD 1983], the same structure a sequence pair encodes
[Murata+ TCAD'96; symmetric-feasible form: Balasa & Lampaert TCAD'00].
Symmetry adds linear equalities (x_a + x_b + w = 2*axis, y_a = y_b), as in the
symmetry-aware LP legalization of Xu+ (ISPD'19) / MAGICAL (ICCAD'19).

Steps
  1. symmetrise the global placement, derive H/V relations from it.
     By construction the scaled GP is a witness, so the system is feasible if the
     block size is free.
  2. fixed pitch: the y-system is pure difference constraints -> longest path in a DAG.
     While the critical path exceeds the pitch, turn one critical V relation into H.
     If none can be turned, the critical chain itself is the infeasibility certificate.
  3. solve all positions with the relations fixed (no disjunctions -> fast).
  4. large-neighbourhood search [Shaw, CP'98]: free the relations inside a window of
     ~24 objects (full 4-way disjunction, exact), keep all others fixed, re-solve
     globally, re-extract relations from the new legal placement, repeat.
"""
from __future__ import annotations

import random
import time
from dataclasses import dataclass

import numpy as np
from ortools.sat.python import cp_model

from .legalizer import Infeasible, Options, _Builder, _gap
from .model import Block, Placement, Tech, margin_for_tiling


@dataclass
class ScalableOptions:
    time_limit_s: float = 120.0   # total budget
    window: int = 24              # objects freed per LNS step
    step_time_s: float = 2.0      # budget per LNS step
    first_time_s: float = 30.0
    workers: int = 8
    seed: int = 0
    log: object = None


class _Topo:
    """Pairwise relations between objects.  H[i,j]: i left of j.  V[i,j]: i below j."""

    def __init__(self, tech: Tech, blk: Block):
        self.t, self.b = tech, blk
        self.names = list(blk.devices)
        self.idx = {n: i for i, n in enumerate(self.names)}
        d = [blk.devices[n] for n in self.names]
        n = self.n = len(d)
        self.w = np.array([o.w for o in d])
        self.h = np.array([o.h for o in d])
        self.gx = np.array([[_gap(tech, a, b, "x") for b in d] for a in d])
        self.gy = np.array([[_gap(tech, a, b, "y") for b in d] for a in d])
        # objects forced onto one row (symmetric pairs, matched devices) share a y-group
        par = list(range(n))

        def find(u):
            while par[u] != u:
                par[u] = par[par[u]]
                u = par[u]
            return u

        self.axis_of = [-1] * n  # symmetry axis id
        self.is_self = [False] * n
        for k, c in enumerate(blk.constraints):
            if c.type == "symmetry":
                for a, b in c.data.get("pairs", []):
                    par[find(self.idx[a])] = find(self.idx[b])
                    self.axis_of[self.idx[a]] = self.axis_of[self.idx[b]] = k
                for s in c.data.get("self", []):
                    self.axis_of[self.idx[s]], self.is_self[self.idx[s]] = k, True
            elif c.type == "match" and c.data.get("same_row", True):
                ds = c.data["devices"]
                for a, b in zip(ds, ds[1:]):
                    par[find(self.idx[a])] = find(self.idx[b])
        self.yg = np.array([find(i) for i in range(n)])
        self.H = np.zeros((n, n), bool)
        self.V = np.zeros((n, n), bool)

    # ---- step 1 -------------------------------------------------------------
    def symmetrised_gp(self):
        b, n = self.b, self.n
        cx = np.array([b.gp[m][0] + self.w[i] / 2 for i, m in enumerate(self.names)], float)
        cy = np.array([b.gp[m][1] + self.h[i] / 2 for i, m in enumerate(self.names)], float)
        for c in b.constraints:
            if c.type != "symmetry":
                continue
            pairs = [(self.idx[a], self.idx[bb]) for a, bb in c.data.get("pairs", [])]
            selfs = [self.idx[s] for s in c.data.get("self", [])]
            mem = [i for p in pairs for i in p] + selfs
            ax = float(np.mean(cx[mem]))
            for k, (i, j) in enumerate(pairs):
                l, r = (i, j) if cx[i] <= cx[j] else (j, i)
                # distinct half-distances keep the mirrored orders consistent
                dlt = max(abs(cx[i] - cx[j]) / 2, self.w[i] / 2 + 1) + 1e-4 * (k + 1)
                cx[l], cx[r] = ax - dlt, ax + dlt
                cy[i] = cy[j] = (cy[i] + cy[j]) / 2
            for s in selfs:
                cx[s] = ax
        for g in set(self.yg):  # one y per y-group
            m = self.yg == g
            cy[m] = cy[m].mean()
        return cx, cy

    def _h_forbidden(self, i, j, cx):
        return abs(cx[i] - cx[j]) < 1e-9

    def from_gp(self):
        cx, cy = self.cx, self.cy = self.symmetrised_gp()
        n = self.n
        for i in range(n):
            for j in range(i + 1, n):
                same_row = self.yg[i] == self.yg[j]
                sx = 2 * (abs(cx[i] - cx[j]) - (self.w[i] + self.w[j]) / 2)  # in fin pitches
                sy = abs(cy[i] - cy[j]) - (self.h[i] + self.h[j]) / 2
                horiz = same_row or (sx >= sy and not self._h_forbidden(i, j, cx))
                if not horiz and abs(cy[i] - cy[j]) < 1e-9 and not self._h_forbidden(i, j, cx):
                    horiz = True
                if horiz:
                    a, bb = (i, j) if (cx[i], i) < (cx[j], j) else (j, i)
                    self.H[a, bb] = True
                else:
                    a, bb = (i, j) if (cy[i], self.yg[i]) < (cy[j], self.yg[j]) else (j, i)
                    self.V[a, bb] = True

    # ---- step 2 -------------------------------------------------------------
    def _longest_y(self, margin):
        n = self.n
        order = sorted(set(self.yg), key=lambda g: (self.cy[self.yg == g][0], g))
        y = np.full(n, margin, float)
        pred = {}
        for g in order:
            mem = np.where(self.yg == g)[0]
            best, arg = margin, None
            for j in mem:
                p = np.where(self.V[:, j])[0]
                if len(p):
                    val = y[p] + self.h[p] + self.gy[p, j]
                    k = int(np.argmax(val))
                    if val[k] > best:
                        best, arg = val[k], (int(p[k]), int(j))
            y[mem] = best
            pred[g] = arg
        return y, pred

    def fit_height(self, height, margin):
        """Turn critical V relations into H until the longest y-path fits the pitch."""
        flips = 0
        while True:
            y, pred = self._longest_y(margin)
            top = int(np.argmax(y + self.h))
            if y[top] + self.h[top] + margin <= height:
                return flips
            chain, edges, g = [top], [], self.yg[top]
            while pred.get(g) is not None:
                i, j = pred[g]
                edges.append((self.yg[i], g))
                chain.append(i)
                g = self.yg[i]
            best = None
            for g1, g2 in edges:
                m1, m2 = np.where(self.yg == g1)[0], np.where(self.yg == g2)[0]
                prs = [(i, j) for i in m1 for j in m2 if self.V[i, j]]
                if any(self._h_forbidden(i, j, self.cx) for i, j in prs):
                    continue
                score = min(abs(self.cx[i] - self.cx[j]) - (self.w[i] + self.w[j]) / 2 for i, j in prs)
                if best is None or score > best[0]:
                    best = (score, prs)
            if best is None:
                names = [self.names[i] for i in reversed(chain)]
                need = int(y[top] + self.h[top] + margin)
                raise Infeasible(self.b.name, [f"pitch {height} < {need} needed by the vertical chain "
                                               f"{' > '.join(names)} (same axis: cannot go side by side)"])
            for i, j in best[1]:
                self.V[i, j] = False
                a, bb = (i, j) if (self.cx[i], i) < (self.cx[j], j) else (j, i)
                self.H[a, bb] = True
                flips += 1

    # ---- step 4 helper ------------------------------------------------------
    def from_placement(self, x, y):
        n = self.n
        self.H[:] = False
        self.V[:] = False
        for i in range(n):
            for j in range(i + 1, n):
                sh = max(x[j] - (x[i] + self.w[i] + self.gx[i, j]), x[i] - (x[j] + self.w[j] + self.gx[i, j]))
                sv = max(y[j] - (y[i] + self.h[i] + self.gy[i, j]), y[i] - (y[j] + self.h[j] + self.gy[i, j]))
                if self.yg[i] == self.yg[j] or (sh >= 0 and (sv < 0 or 2 * sh >= sv)):
                    a, bb = (i, j) if x[i] < x[j] else (j, i)
                    self.H[a, bb] = True
                else:
                    a, bb = (i, j) if y[i] < y[j] else (j, i)
                    self.V[a, bb] = True

    def reduced(self, free: set):
        """Fixed relations minus those inside the window, transitively reduced
        (valid because gap(i,j) <= gap(i,k) + size_k + gap(k,j) for MOS objects)."""
        out = []
        for M in (self.H, self.V):
            F = M.copy()
            if free:
                f = np.array(sorted(free))
                F[np.ix_(f, f)] = False
            A = F.astype(np.float32)
            out.append(F & ~((A @ A) > 0))
        return out


class _RelBuilder(_Builder):
    def __init__(self, tech, blk, opt, topo: _Topo, free: set):
        super().__init__(tech, blk, opt, diagnose=False)
        self.topo, self.free = topo, free

    def _pairs(self):
        m, tp = self.m, self.topo
        nm = tp.names
        Hr, Vr = tp.reduced(self.free)
        for i, j in zip(*np.where(Hr)):
            m.Add(self.x[nm[j]] >= self.x[nm[i]] + int(tp.w[i] + tp.gx[i, j]))
        for i, j in zip(*np.where(Vr)):
            m.Add(self.y[nm[j]] >= self.y[nm[i]] + int(tp.h[i] + tp.gy[i, j]))
        fl = sorted(self.free)
        for a in range(len(fl)):
            for b in range(a + 1, len(fl)):
                i, j = fl[a], fl[b]
                lits = []
                for lhs, rhs in ((self.x[nm[j]], self.x[nm[i]] + int(tp.w[i] + tp.gx[i, j])),
                                 (self.x[nm[i]], self.x[nm[j]] + int(tp.w[j] + tp.gx[i, j])),
                                 (self.y[nm[j]], self.y[nm[i]] + int(tp.h[i] + tp.gy[i, j])),
                                 (self.y[nm[i]], self.y[nm[j]] + int(tp.h[j] + tp.gy[i, j]))):
                    v = m.NewBoolVar("")
                    m.Add(lhs >= rhs).OnlyEnforceIf(v)
                    lits.append(v)
                m.AddBoolOr(lits)


def _solve(tech, blk, topo, free, hint, tlimit, workers, opt: Options):
    bld = _RelBuilder(tech, blk, opt, topo, free)
    bld.build()
    if hint:
        bld.m.ClearHints()
        for n in blk.devices:
            bld.m.AddHint(bld.x[n], hint["x"][n])
            bld.m.AddHint(bld.y[n], hint["y"][n])
            bld.m.AddHint(bld.my[n], hint["my"][n])
            bld.m.AddHint(bld.dout[n], hint["dout"][n])
        bld.m.AddHint(bld.W, hint["W"])
        bld.m.AddHint(bld.H, hint["H"])
    s = cp_model.CpSolver()
    s.parameters.max_time_in_seconds = tlimit
    s.parameters.num_workers = workers
    st = s.Solve(bld.m)
    if st not in (cp_model.OPTIMAL, cp_model.FEASIBLE):
        return None, st
    v = s.Value
    return {"x": {n: v(bld.x[n]) for n in blk.devices}, "y": {n: v(bld.y[n]) for n in blk.devices},
            "my": {n: v(bld.my[n]) for n in blk.devices}, "dout": {n: v(bld.dout[n]) for n in blk.devices},
            "W": v(bld.W), "H": v(bld.H), "obj": s.ObjectiveValue(),
            "axes": {k: v(var) / 2 for k, (_, var) in bld.axes.items()}}, st


def legalize_scalable(tech: Tech, blk: Block, so: ScalableOptions | None = None,
                      opt: Options | None = None, init: dict | None = None) -> tuple[Placement, dict]:
    """Legalize an object-level block (see stacks.reduce_block). Returns (placement, stats)."""
    so, opt = so or ScalableOptions(), opt or Options()
    log = so.log or (lambda *_: None)
    t0 = time.time()
    rnd = random.Random(so.seed)
    topo = _Topo(tech, blk)
    stats = {"objects": topo.n, "flips": 0, "lns_steps": 0, "lns_accepted": 0, "history": []}
    height = blk.height or (blk.tiling.period if blk.tiling and blk.tiling.axis == "y" else None)
    margin = margin_for_tiling(tech, blk.tiling) if blk.tiling and blk.tiling.axis == "y" else 0
    if init is not None:  # a legal start (e.g. pack.skyline_pack): its relations are the topology
        topo.from_placement(np.array([init["x"][n] for n in topo.names]),
                            np.array([init["y"][n] for n in topo.names]))
        stats["init_W"] = init["W"]
    else:
        topo.from_gp()
        if height:
            stats["flips"] = topo.fit_height(height, margin)
    cur, st = _solve(tech, blk, topo, set(), init, so.first_time_s, so.workers, opt)
    if cur is None:
        if st == cp_model.INFEASIBLE:
            raise Infeasible(blk.name, ["fixed-topology system (symmetry parity or region constraints)"])
        raise RuntimeError(f"{blk.name}: no solution for the fixed topology within {so.first_time_s}s")
    stats["first_s"] = time.time() - t0
    stats["history"].append((stats["first_s"], cur["obj"], cur["W"]))
    log(f"  fixed topology: {topo.n} objects, {stats['flips']} flips, W={cur['W']} obj={cur['obj']:.0f} "
        f"in {stats['first_s']:.1f}s")
    names = topo.names
    partner = {}
    for c in blk.constraints:
        if c.type == "symmetry":
            for a, b in c.data.get("pairs", []):
                partner[topo.idx[a]], partner[topo.idx[b]] = topo.idx[b], topo.idx[a]
    while time.time() - t0 < so.time_limit_s - so.step_time_s:
        x = np.array([cur["x"][n] for n in names])
        y = np.array([cur["y"][n] for n in names])
        topo.from_placement(x, y)
        cxs, cys = 2 * x + topo.w, (2 * y + topo.h) / 2.0
        seed = rnd.randrange(topo.n)
        if not blk.width and rnd.random() < 0.6:  # attack the chain that sets the width
            j, crit = int(np.argmax(x + topo.w)), []
            while j is not None:
                crit.append(j)
                p = np.where(topo.H[:, j] & (x + topo.w + topo.gx[:, j] == x[j]))[0]
                j = int(p[0]) if len(p) else None
            seed = rnd.choice(crit)
        near = np.argsort(np.abs(cxs - cxs[seed]) + np.abs(cys - cys[seed]))
        free = set()
        for i in near:
            if len(free) >= so.window:
                break
            free.add(int(i))
            if int(i) in partner:
                free.add(partner[int(i)])
        new, _ = _solve(tech, blk, topo, free, cur, so.step_time_s, so.workers, opt)
        stats["lns_steps"] += 1
        if new is not None and new["obj"] < cur["obj"] - 1e-6:
            cur = new
            stats["lns_accepted"] += 1
            stats["history"].append((time.time() - t0, cur["obj"], cur["W"]))
    log(f"  LNS: {stats['lns_accepted']}/{stats['lns_steps']} steps improved, W={cur['W']} obj={cur['obj']:.0f}")
    pl = Placement(blk, cur["x"], cur["y"], cur["my"], cur["dout"], [], cur["axes"], cur["W"], cur["H"],
                   "FEASIBLE", cur["obj"], time.time() - t0)
    return pl, stats
