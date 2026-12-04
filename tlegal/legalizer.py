"""Exact transistor-level legalizer (OR-Tools CP-SAT).

Given a block (devices + constraints + optional global-placement positions), find integer grid
positions and orientations such that

  * every pair of devices obeys the technology spacing (or legally shares a diffusion),
  * every user constraint holds exactly (symmetry, mirror, match, align, order, region, ...),
  * the block fits its pitch / tiling boundary,

while minimising displacement from the global placement + HPWL + area.

If no legal solution exists, the model is re-solved with one assumption literal per
user constraint and the conflicting subset is reported and then minimised.
"""
from __future__ import annotations

import itertools
import time
from dataclasses import dataclass

from ortools.sat.python import cp_model

from .model import Block, Device, Placement, Tech, margin_for_tiling


class Infeasible(Exception):
    def __init__(self, block: str, core: list[str]):
        self.core = core
        super().__init__(f"block {block!r} has no legal placement; conflicting constraints: {core}")


@dataclass
class Options:
    time_limit_s: float = 20.0
    workers: int = 8
    w_disp: int = 1
    w_hpwl: int = 2
    w_area: int = 4
    w_share: int = 12
    allow_merge: bool = True  # False: objects never share diffusion (pre-merged strips)
    verbose: bool = False


def _gap(tech: Tech, a: Device, b: Device, axis: str) -> int:
    if a.is_mos and b.is_mos:
        if axis == "x":
            return tech.x_same_type if a.kind == b.kind else tech.x_diff_type
        return tech.y_same_type if a.kind == b.kind else tech.y_diff_type
    g = tech.x_max_gap if axis == "x" else tech.y_max_gap
    ca = (a.clear_x if axis == "x" else a.clear_y) if not a.is_mos else 0
    cb = (b.clear_x if axis == "x" else b.clear_y) if not b.is_mos else 0
    return max(0, g - ca - cb)


class _Builder:
    def __init__(self, tech: Tech, blk: Block, opt: Options, diagnose: bool):
        self.t, self.b, self.o, self.diag = tech, blk, opt, diagnose
        self.m = cp_model.CpModel()
        self.enf: dict[str, cp_model.IntVar] = {}
        self.share_terms: list = []
        self.merge: dict[tuple[str, str], cp_model.IntVar] = {}
        self.axes: dict[str, tuple[str, cp_model.IntVar]] = {}

    # one enforcement literal per named user constraint
    def lit(self, name: str):
        if name not in self.enf:
            v = self.m.NewBoolVar(f"en[{name}]")
            self.enf[name] = v
            if not self.diag:
                self.m.Add(v == 1)
        return self.enf[name]

    def build(self):
        m, t, b = self.m, self.t, self.b
        devs = b.devices
        sum_w = sum(d.w + t.x_max_gap for d in devs.values())
        sum_h = sum(d.h + t.y_max_gap for d in devs.values())
        mx = my_ = 0
        if b.tiling:
            mg = margin_for_tiling(t, b.tiling)
            mx, my_ = (mg, 0) if b.tiling.axis == "x" else (0, mg)
        W_ub = b.width if (b.width and not self.diag) else max(sum_w, b.width or 0)
        H_ub = b.height if (b.height and not self.diag) else max(sum_h, b.height or 0)
        self.W_ub, self.H_ub = W_ub, H_ub
        self.W = m.NewIntVar(0, W_ub, "W")
        self.H = m.NewIntVar(0, H_ub, "H")
        self.x, self.y, self.my, self.dout = {}, {}, {}, {}
        for n, d in devs.items():
            self.x[n] = m.NewIntVar(0, W_ub, f"x[{n}]")
            self.y[n] = m.NewIntVar(0, H_ub, f"y[{n}]")
            self.my[n] = m.NewBoolVar(f"my[{n}]")
            self.dout[n] = m.NewBoolVar(f"dout[{n}]")
            if d.is_mos and d.nf % 2:
                m.Add(self.dout[n] == 0)  # unused for odd nf
            m.Add(self.x[n] + d.w <= self.W)
            m.Add(self.y[n] + d.h <= self.H)
        # block boundary: pitch / width / tiling margins (tagged so diagnosis can blame them)
        if b.width:
            m.Add(self.W == b.width).OnlyEnforceIf(self.lit("region.width"))
        if b.height:
            m.Add(self.H == b.height).OnlyEnforceIf(self.lit("region.height(pitch)"))
        if b.tiling:
            e = self.lit(f"tiling.{b.tiling.axis}.{b.tiling.mode}")
            per = b.tiling.period
            if b.tiling.axis == "y":
                m.Add(self.H == per).OnlyEnforceIf(e)
            else:
                m.Add(self.W == per).OnlyEnforceIf(e)
            for n, d in devs.items():
                # a macro already carries clearance inside its footprint
                if b.tiling.axis == "y":
                    mg_d = max(0, my_ - (0 if d.is_mos else d.clear_y))
                    m.Add(self.y[n] >= mg_d).OnlyEnforceIf(e)
                    m.Add(self.y[n] + d.h + mg_d <= self.H).OnlyEnforceIf(e)
                else:
                    mg_d = max(0, mx - (0 if d.is_mos else d.clear_x))
                    m.Add(self.x[n] >= mg_d).OnlyEnforceIf(e)
                    m.Add(self.x[n] + d.w + mg_d <= self.W).OnlyEnforceIf(e)
        self._pairs()
        for c in b.constraints:
            getattr(self, f"_c_{c.type}")(c)
        self._objective()

    # ---------------------------------------------------------------- spacing
    def _orient_var(self, d: Device):
        return self.my[d.name] if d.nf % 2 else self.dout[d.name]

    def _merge_lit(self, a: Device, b: Device):
        """Literal: a sits immediately left of b sharing one diffusion (None if impossible)."""
        if not (a.is_mos and b.is_mos and a.kind == b.kind and a.h == b.h):
            return None
        ok = [(oa, ob) for oa in (0, 1) for ob in (0, 1)
              if a.end_nets(oa, oa)[1] == b.end_nets(ob, ob)[0]]
        if not ok:
            return None
        m = self.m
        lit = m.NewBoolVar(f"merge[{a.name}|{b.name}]")
        m.Add(self.x[b.name] == self.x[a.name] + a.w + self.t.x_merged).OnlyEnforceIf(lit)
        m.Add(self.y[b.name] == self.y[a.name]).OnlyEnforceIf(lit)
        va, vb = self._orient_var(a), self._orient_var(b)
        for oa, ob in itertools.product((0, 1), repeat=2):
            if (oa, ob) not in ok:
                m.AddBoolOr([lit.Not(), va if oa == 0 else va.Not(), vb if ob == 0 else vb.Not()])
        self.merge[(a.name, b.name)] = lit
        return lit

    def _pairs(self):
        m, t = self.m, self.t
        devs = self.b.devices
        names = list(devs)

        def eligible(p, q):
            return p.is_mos and q.is_mos and p.kind == q.kind and p.h == q.h

        # 1) direct merges (immediate neighbours sharing a diffusion)
        for i, j in itertools.permutations(names, 2):
            if self.o.allow_merge:
                self._merge_lit(devs[i], devs[j])
        # 2) chain(i, j): i and j lie on one continuous diffusion strip, i left of j.
        #    Justified by a direct merge or by chain(i,k) & chain(k,j); the span x_j - x_i
        #    strictly shrinks along any justification, so it cannot be circular.
        self.chain = {}
        for i, j in itertools.permutations(names, 2):
            if self.o.allow_merge and eligible(devs[i], devs[j]):
                c = m.NewBoolVar(f"chain[{i}|{j}]")
                m.Add(self.y[j] == self.y[i]).OnlyEnforceIf(c)
                m.Add(self.x[j] >= self.x[i] + devs[i].w).OnlyEnforceIf(c)
                self.chain[(i, j)] = c
        for (i, j), c in self.chain.items():
            why = [self.merge[(i, j)]] if (i, j) in self.merge else []
            for k in names:
                if (i, k) in self.chain and (k, j) in self.chain:
                    aux = m.NewBoolVar(f"via[{i}|{k}|{j}]")
                    m.AddImplication(aux, self.chain[(i, k)])
                    m.AddImplication(aux, self.chain[(k, j)])
                    why.append(aux)
            m.AddBoolOr([c.Not()] + why)
            if (i, j) in self.merge:
                m.AddImplication(self.merge[(i, j)], c)
        # 3) every pair: separated by the tech gap, or on one diffusion strip
        for i, j in itertools.combinations(names, 2):
            a, b = devs[i], devs[j]
            gx, gy = _gap(t, a, b, "x"), _gap(t, a, b, "y")
            lits = []
            for nm, (lhs, rhs) in {
                "L": (self.x[j], self.x[i] + a.w + gx),
                "R": (self.x[i], self.x[j] + b.w + gx),
                "B": (self.y[j], self.y[i] + a.h + gy),
                "A": (self.y[i], self.y[j] + b.h + gy),
            }.items():
                v = m.NewBoolVar(f"{nm}[{i},{j}]")
                m.Add(lhs >= rhs).OnlyEnforceIf(v)
                lits.append(v)
            lits += [self.chain[k] for k in ((i, j), (j, i)) if k in self.chain]
            m.AddBoolOr(lits)

    # ------------------------------------------------------------ constraints
    def _axis_var(self, c, vertical: bool):
        key = c.data.get("axis_group", c.name)
        if key not in self.axes:
            ub = 2 * (self.W_ub if vertical else self.H_ub)
            v = self.m.NewIntVar(0, ub, f"axis2[{key}]")
            self.axes[key] = ("vertical" if vertical else "horizontal", v)
            at = c.data.get("axis_at")
            if at == "center":
                self.m.Add(v == (self.W if vertical else self.H))
            elif at is not None:
                self.m.Add(v == int(round(2 * float(at))))
        return self.axes[key][1]

    def _c_symmetry(self, c):
        m, e = self.m, self.lit(c.name)
        vert = c.data.get("axis", "vertical") == "vertical"
        ax2 = self._axis_var(c, vert)
        P, Q = (self.x, self.y) if vert else (self.y, self.x)
        for a, b in c.data.get("pairs", []):
            da = self.b.devices[a]
            sz = da.w if vert else da.h
            m.Add(2 * P[a] + sz + 2 * P[b] + sz == 2 * ax2).OnlyEnforceIf(e)
            m.Add(Q[a] == Q[b]).OnlyEnforceIf(e)
            if vert:  # b is the MY image of a
                if da.is_mos and da.nf % 2 == 0:
                    m.Add(self.dout[a] == self.dout[b]).OnlyEnforceIf(e)
                else:
                    m.Add(self.my[a] + self.my[b] == 1).OnlyEnforceIf(e)
            else:  # MX image: same S/D order
                m.Add(self.my[a] == self.my[b]).OnlyEnforceIf(e)
                m.Add(self.dout[a] == self.dout[b]).OnlyEnforceIf(e)
        for s in c.data.get("self", []):
            d = self.b.devices[s]
            m.Add(2 * P[s] + (d.w if vert else d.h) == ax2).OnlyEnforceIf(e)

    def _c_mirror(self, c):
        m, e = self.m, self.lit(c.name)
        ds = c.data["devices"]
        for a, b in zip(ds, ds[1:]):
            da = self.b.devices[a]
            if da.is_mos and da.nf % 2 == 0:
                m.Add(self.dout[a] == self.dout[b]).OnlyEnforceIf(e)
            else:
                m.Add(self.my[a] + self.my[b] == 1).OnlyEnforceIf(e)

    def _c_match(self, c):
        m, e = self.m, self.lit(c.name)
        ds = c.data["devices"]
        for a, b in zip(ds, ds[1:]):
            m.Add(self.my[a] == self.my[b]).OnlyEnforceIf(e)
            m.Add(self.dout[a] == self.dout[b]).OnlyEnforceIf(e)
            if c.data.get("same_row", True):
                m.Add(self.y[a] == self.y[b]).OnlyEnforceIf(e)

    def _c_align(self, c):
        m, e = self.m, self.lit(c.name)
        ax = c.data.get("axis", "y")
        edge = c.data.get("edge", "low")
        P = self.x if ax == "x" else self.y

        def key(n):
            d = self.b.devices[n]
            sz = d.w if ax == "x" else d.h
            return {"low": 2 * P[n], "center": 2 * P[n] + sz, "high": 2 * P[n] + 2 * sz}[edge]

        ds = c.data["devices"]
        for a, b in zip(ds, ds[1:]):
            m.Add(key(a) == key(b)).OnlyEnforceIf(e)

    def _c_order(self, c):
        m, e = self.m, self.lit(c.name)
        ax = c.data.get("axis", "x")
        P = self.x if ax == "x" else self.y
        ds = c.data["devices"]
        for a, b in zip(ds, ds[1:]):
            d = self.b.devices[a]
            m.Add(P[b] >= P[a] + (d.w if ax == "x" else d.h)).OnlyEnforceIf(e)

    def _c_region(self, c):
        m, e = self.m, self.lit(c.name)
        x0, y0, x1, y1 = c.data["box"]
        for n in c.data["devices"]:
            d = self.b.devices[n]
            m.Add(self.x[n] >= x0).OnlyEnforceIf(e)
            m.Add(self.y[n] >= y0).OnlyEnforceIf(e)
            m.Add(self.x[n] + d.w <= x1).OnlyEnforceIf(e)
            m.Add(self.y[n] + d.h <= y1).OnlyEnforceIf(e)

    def _c_keepout(self, c):
        m, e = self.m, self.lit(c.name)
        x0, y0, x1, y1 = c.data["box"]
        for n in c.data.get("devices") or list(self.b.devices):
            d = self.b.devices[n]
            sides = [m.NewBoolVar(f"ko{k}[{n}]") for k in range(4)]
            m.Add(self.x[n] + d.w <= x0).OnlyEnforceIf(sides[0])
            m.Add(self.x[n] >= x1).OnlyEnforceIf(sides[1])
            m.Add(self.y[n] + d.h <= y0).OnlyEnforceIf(sides[2])
            m.Add(self.y[n] >= y1).OnlyEnforceIf(sides[3])
            m.AddBoolOr(sides).OnlyEnforceIf(e)

    def _c_orient(self, c):
        m, e = self.m, self.lit(c.name)
        for n in c.data["devices"]:
            if "my" in c.data:
                m.Add(self.my[n] == int(c.data["my"])).OnlyEnforceIf(e)
            if "drain_out" in c.data:
                m.Add(self.dout[n] == int(c.data["drain_out"])).OnlyEnforceIf(e)

    def _c_share_diffusion(self, c):
        m = self.m
        mode = c.data.get("mode", "require")
        ds = c.data["devices"]
        e = self.lit(c.name) if mode == "require" else None
        for a, b in zip(ds, ds[1:]):
            lits = [l for l in (self.merge.get((a, b)), self.merge.get((b, a))) if l is not None]
            if mode == "require":
                m.AddBoolOr(lits).OnlyEnforceIf(e)  # empty OR -> infeasible -> reported
            else:
                self.share_terms += lits

    # -------------------------------------------------------------- objective
    def _objective(self):
        m, b, o = self.m, self.b, self.o
        terms = []
        for n, d in b.devices.items():
            if n in b.gp:
                gx, gy = b.gp[n]
                for var, tgt, wt in ((self.x[n], gx, 2), (self.y[n], gy, 1)):  # 54nm vs 27nm
                    dv = m.NewIntVar(0, 10**6, f"disp[{var.Name()}]")
                    m.AddAbsEquality(dv, var - int(round(tgt)))
                    terms.append(o.w_disp * wt * dv)
        nets: dict[str, list] = {}
        for n, d in b.devices.items():
            for net in set(d.nets()) - b.ignore_nets:
                nets.setdefault(net, []).append(n)
        for net, members in nets.items():
            pins = [b.pins[net]] if net in b.pins else []
            if len(members) + len(pins) < 2:
                continue
            for ax, P, wt in (("x", self.x, 2), ("y", self.y, 1)):
                cs = [2 * P[n] + (b.devices[n].w if ax == "x" else b.devices[n].h) for n in members]
                cs += [int(round(2 * (p[0] if ax == "x" else p[1]))) for p in pins]
                hi = m.NewIntVar(0, 10**6, f"hi{ax}[{net}]")
                lo = m.NewIntVar(0, 10**6, f"lo{ax}[{net}]")
                m.AddMaxEquality(hi, cs)
                m.AddMinEquality(lo, cs)
                terms.append(o.w_hpwl * wt * (hi - lo))
        if not b.width:
            terms.append(o.w_area * 2 * self.W)
        if not b.height and not (b.tiling and b.tiling.axis == "y"):
            terms.append(o.w_area * self.H)
        for l in self.share_terms:
            terms.append(-o.w_share * l)
        m.Minimize(sum(terms))
        for n in b.devices:  # warm start from global placement
            if n in b.gp:
                m.AddHint(self.x[n], max(0, int(round(b.gp[n][0]))))
                m.AddHint(self.y[n], max(0, int(round(b.gp[n][1]))))


def legalize(tech: Tech, blk: Block, opt: Options | None = None) -> Placement:
    opt = opt or Options()
    bld = _Builder(tech, blk, opt, diagnose=False)
    bld.build()
    s = cp_model.CpSolver()
    s.parameters.max_time_in_seconds = opt.time_limit_s
    s.parameters.num_workers = opt.workers
    s.parameters.log_search_progress = opt.verbose
    t0 = time.time()
    st = s.Solve(bld.m)
    dt = time.time() - t0
    if st not in (cp_model.OPTIMAL, cp_model.FEASIBLE):
        if st == cp_model.INFEASIBLE:
            raise Infeasible(blk.name, diagnose(tech, blk, opt))
        raise RuntimeError(f"{blk.name}: solver returned {s.StatusName(st)} in {dt:.1f}s "
                           f"(raise time_limit_s or simplify constraints)")
    v = s.Value
    merged = [k for k, lit in bld.merge.items() if s.BooleanValue(lit)]
    axes = {k: v(var) / 2 for k, (_, var) in bld.axes.items()}
    return Placement(
        block=blk,
        x={n: v(bld.x[n]) for n in blk.devices},
        y={n: v(bld.y[n]) for n in blk.devices},
        my={n: v(bld.my[n]) for n in blk.devices},
        dout={n: v(bld.dout[n]) for n in blk.devices},
        merged=merged,
        axes=axes,
        width=v(bld.W),
        height=v(bld.H),
        status=s.StatusName(st),
        objective=s.ObjectiveValue(),
        solve_s=dt,
    )


def _feasible_with(tech, blk, opt, names) -> bool:
    bld = _Builder(tech, blk, opt, diagnose=True)
    bld.build()
    bld.m.ClearObjective()
    for n, lit in bld.enf.items():
        if n in names:
            bld.m.Add(lit == 1)
    s = cp_model.CpSolver()
    s.parameters.max_time_in_seconds = opt.time_limit_s
    s.parameters.num_workers = opt.workers
    return s.Solve(bld.m) in (cp_model.OPTIMAL, cp_model.FEASIBLE)


def diagnose(tech: Tech, blk: Block, opt: Options) -> list[str]:
    """Return a minimal set of user constraints that cannot hold together."""
    bld = _Builder(tech, blk, opt, diagnose=True)
    bld.build()
    bld.m.ClearObjective()
    bld.m.AddAssumptions(list(bld.enf.values()))
    s = cp_model.CpSolver()
    s.parameters.max_time_in_seconds = opt.time_limit_s
    s.parameters.num_workers = 1  # cores are reported reliably in single-worker mode
    st = s.Solve(bld.m)
    by_idx = {lit.Index(): n for n, lit in bld.enf.items()}
    if st != cp_model.INFEASIBLE:
        return ["<technology spacing alone: devices cannot fit>"]
    core = [by_idx[i] for i in s.SufficientAssumptionsForInfeasibility() if i in by_idx]
    # deletion-based minimisation
    i = 0
    while i < len(core):
        trial = core[:i] + core[i + 1:]
        if not _feasible_with(tech, blk, opt, set(trial)):
            core = trial
        else:
            i += 1
    return core
