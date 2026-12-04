"""Problem reduction: merge devices into diffusion strips before legalization.

Diffusion graph [Uehara & vanCleemput, IEEE TC 1981]: nets are vertices, each transistor
is an edge  source -- drain.  A trail in this graph is a row of transistors on one
continuous diffusion; a minimum trail cover is the Euler-trail problem.  Analog variants
add symmetry [Malavasi & Pandini TCAD'95; Basaran & Rutenbar DAC'96]: here a trail is
built on one half of a symmetry group and mirrored for the other half, so the two
strips are exact mirror images by construction.

We use a greedy, locality-bounded trail cover (max length, max distance in the global
placement) rather than the optimum cover: long strips destroy placement freedom.

A strip is one rigid object for the legalizer, which removes the O(n^3) `chain`
relation of the exact model and typically halves the object count.
"""
from __future__ import annotations

from dataclasses import dataclass, field

from .model import Block, Constraint, Device, Placement

SCALABLE_TYPES = {"symmetry", "match", "mirror", "orient"}


@dataclass
class Strip(Device):
    members: list = field(default_factory=list)  # [(device name, orientation)], left -> right
    left_net: str = ""
    right_net: str = ""
    all_nets: list = field(default_factory=list)

    def nets(self):
        return list(self.all_nets)

    def end_nets(self, my: int, dout: int):
        return (self.right_net, self.left_net) if my else (self.left_net, self.right_net)


def _ends(d: Device, o: int):
    return d.end_nets(o, o)


def _flip(d: Device, o: int) -> int:
    return 1 - o if d.nf % 2 else o


def greedy_trails(devs: dict[str, Device], names: list[str], gp: dict, max_len: int, radius: float):
    """Cover `names` with trails of the diffusion graph. Returns [[(name, orient), ...]]."""
    def dist(a, b):
        (ax, ay), (bx, by) = gp.get(a, (0, 0)), gp.get(b, (0, 0))
        return 2 * abs(ax - bx) + abs(ay - by)  # 1 CPP = 2 fin pitches

    left = sorted(names, key=lambda n: (gp.get(n, (0, 0)), n))
    out = []
    while left:
        u = left.pop(0)
        best = None
        for o0 in (0, 1):
            seq, pool = [(u, o0)], list(left)
            for side in (1, 0):  # extend right, then left
                while len(seq) < max_len:
                    end_name, end_o = seq[-1] if side else seq[0]
                    net = _ends(devs[end_name], end_o)[side]
                    cand = [(dist(end_name, v), v, o) for v in pool for o in (0, 1)
                            if (devs[v].kind, devs[v].h) == (devs[u].kind, devs[u].h)
                            and _ends(devs[v], o)[1 - side] == net and dist(end_name, v) <= radius]
                    if not cand:
                        break
                    _, v, o = min(cand)
                    pool.remove(v)
                    seq = seq + [(v, o)] if side else [(v, o)] + seq
            if best is None or len(seq) > len(best):
                best = seq
        for n, _ in best[0:]:
            if n in left:
                left.remove(n)
        out.append(best)
    return out


def _make_strip(devs, name, seq) -> Device:
    if len(seq) == 1:
        return devs[seq[0][0]]
    first, last = devs[seq[0][0]], devs[seq[-1][0]]
    nets = sorted({n for m, _ in seq for n in devs[m].nets()})
    return Strip(name=name, kind=first.kind, w=sum(devs[m].nf for m, _ in seq), h=first.h, nf=1, nfin=first.nfin,
                 members=list(seq), left_net=_ends(first, seq[0][1])[0], right_net=_ends(last, seq[-1][1])[1],
                 all_nets=nets)


def reduce_block(blk: Block, max_len: int = 4, radius: float = 16.0) -> tuple[Block, dict]:
    """Device-level block -> object-level block (strips + remaining devices)."""
    devs = blk.devices
    bad = sorted({c.type for c in blk.constraints} - SCALABLE_TYPES)
    if bad or any(not d.is_mos for d in devs.values()):
        raise ValueError(f"scalable flow supports MOS devices and {sorted(SCALABLE_TYPES)} only (got {bad})")
    objs: dict[str, Device] = {}
    cons: list[Constraint] = []
    owner: dict[str, str] = {}
    used: set[str] = set()
    k = 0

    def add(seq):
        nonlocal k
        o = _make_strip(devs, f"S{k}", seq)
        k += 1
        objs[o.name] = o
        for m, _ in seq:
            owner[m] = o.name
        return o.name

    for c in blk.constraints:
        if c.type != "symmetry":
            for d in c.devices():
                if d not in used:
                    used.add(d)
                    add([(d, 0)])
            cons.append(Constraint(c.type, c.name, dict(c.data)))
            continue
        if c.data.get("axis", "vertical") != "vertical":
            raise ValueError("scalable flow: vertical symmetry axes only")
        partner = {a: b for a, b in c.data.get("pairs", [])}
        selfs = c.data.get("self", [])
        used.update(partner, partner.values(), selfs)
        pairs = []
        for seq in greedy_trails(devs, list(partner), blk.gp, max_len, radius):
            cut = [[seq[0]]]  # the mirrored trail must be a valid trail too
            for (a0, o0), (a1, o1) in zip(seq, seq[1:]):
                ok = _ends(devs[partner[a0]], o0)[1] == _ends(devs[partner[a1]], o1)[0]
                cut[-1].append((a1, o1)) if ok else cut.append([(a1, o1)])
            for part in cut:
                pairs.append([add(part), add([(partner[a], o) for a, o in part])])
        data = dict(c.data)
        data["pairs"], data["self"] = pairs, [add([(s, 0)]) for s in selfs]
        cons.append(Constraint("symmetry", c.name, data))
    free = [n for n in devs if n not in used]
    for seq in greedy_trails(devs, free, blk.gp, max_len, radius):
        add(seq)
    gp = {}
    if blk.gp:
        for n, o in objs.items():
            mem = [m for m, _ in o.members] if isinstance(o, Strip) else [n]
            cx = sum(blk.gp[m][0] + devs[m].w / 2 for m in mem) / len(mem)
            cy = sum(blk.gp[m][1] + devs[m].h / 2 for m in mem) / len(mem)
            gp[n] = (cx - o.w / 2, cy - o.h / 2)
    rb = Block(blk.name + ".reduced", objs, cons, blk.width, blk.height, blk.tiling, gp, dict(blk.pins),
               set(blk.ignore_nets), dict(blk.weights))
    stats = {"devices": len(devs), "objects": len(objs),
             "strips": sum(isinstance(o, Strip) for o in objs.values()),
             "shared_diffusions": sum(len(o.members) - 1 for o in objs.values() if isinstance(o, Strip))}
    return rb, stats


def expand(blk: Block, rpl: Placement) -> Placement:
    """Object-level placement -> device-level placement of the original block."""
    x, y, my, dout, merged = {}, {}, {}, {}, []
    for n, o in rpl.block.devices.items():
        if not isinstance(o, Strip):
            x[n], y[n], my[n], dout[n] = rpl.x[n], rpl.y[n], rpl.my[n], rpl.dout[n]
            continue
        flip = rpl.my[n]
        seq = [(m, _flip(blk.devices[m], oo)) for m, oo in reversed(o.members)] if flip else list(o.members)
        cur = rpl.x[n]
        for i, (m, oo) in enumerate(seq):
            d = blk.devices[m]
            x[m], y[m] = cur, rpl.y[n]
            my[m], dout[m] = (oo, 0) if d.nf % 2 else (0, oo)
            cur += d.w
            if i:
                merged.append((seq[i - 1][0], m))
    return Placement(blk, x, y, my, dout, merged, dict(rpl.axes), rpl.width, rpl.height,
                     rpl.status, rpl.objective, rpl.solve_s)
