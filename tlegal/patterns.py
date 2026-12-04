"""Constraint inference by pattern matching on the netlist graph.

1. The netlist is a bipartite graph  devices <-> nets  with terminal-labelled edges
   (the representation used by SubGemini [Ohlrich+ DAC'93] and ALIGN [Kunal+ DAC'19]).
   Source and drain are interchangeable, so both carry the label 'sd'.
2. Primitives (cross-coupled pair, differential pair, current mirror, ...) are small
   pattern graphs found by VF2 induced-subgraph isomorphism [Cordella+ TPAMI'04].
3. Each seed pair defines a net involution  sigma  (a <-> b).  Symmetry is propagated
   along sigma to the rest of the circuit, as in constraint generation by
   Charbon/Malavasi/Sangiovanni-Vincentelli (ICCAD'93) and the symmetry-propagation
   step of MAGICAL / S3DET:   devices u, v form a pair  iff  sigma maps the terminals
   of u onto the terminals of v;  u is self-symmetric  iff  sigma maps it onto itself.

Result: `symmetry` / `match` constraints, so the user does not have to write them.
"""
from __future__ import annotations

from dataclasses import dataclass, field

import networkx as nx
from networkx.algorithms.isomorphism import GraphMatcher

from .model import SUPPLY_NETS, Constraint, Device

# name d g s [kind]   kind: n | p | *  (all '*' devices of one pattern share a type)
PATTERNS = [
    dict(name="cross_coupled_pair", spice="M1 a b t\nM2 b a t", role="seed", nonsupply=["a", "b"]),
    dict(name="differential_pair", spice="M1 o1 i1 t\nM2 o2 i2 t", role="seed", nonsupply=["t", "o1", "o2"]),
    dict(name="common_gate_pair", spice="M1 o1 g t\nM2 o2 g t", role="weak_seed", nonsupply=["o1", "o2"]),
    dict(name="current_mirror", spice="M1 a a t\nM2 b a t", role="match", nonsupply=["a", "b"]),
    dict(name="inverter", spice="MN y a vn n\nMP y a vp p", role="cluster", supply=["vn", "vp"], nonsupply=["y"]),
    dict(name="transmission_gate", spice="MN x gn y n\nMP x gp y p", role="cluster", nonsupply=["x", "y"]),
]


def netlist_graph(devices: dict[str, Device], supplies=SUPPLY_NETS) -> nx.Graph:
    g = nx.Graph()
    for n, d in devices.items():
        if not d.is_mos:
            continue
        g.add_node(("D", n), t="D", kind=d.kind)
        term: dict[str, set] = {}
        term.setdefault(d.g, set()).add("g")
        term.setdefault(d.d, set()).add("sd")
        term.setdefault(d.s, set()).add("sd2" if d.s == d.d else "sd")
        for net, lab in term.items():
            g.add_node(("N", net), t="N", supply=net in supplies)
            g.add_edge(("D", n), ("N", net), lab=frozenset(lab))
    return g


def _pattern_graph(p: dict, star_kind: str) -> nx.Graph:
    devs = {}
    for ln in p["spice"].splitlines():
        f = ln.split()
        kind = f[4] if len(f) > 4 else "*"
        devs[f[0]] = Device(f[0], star_kind if kind == "*" else kind, 1, 1, d=f[1], g=f[2], s=f[3])
    g = netlist_graph(devs, supplies=set())
    for node, a in g.nodes(data=True):
        if a["t"] == "N":
            a["need"] = ("supply" if node[1] in p.get("supply", []) else
                         "nonsupply" if node[1] in p.get("nonsupply", []) else "any")
    return g


def _node_match(ga, pa):
    if ga["t"] != pa["t"]:
        return False
    if ga["t"] == "D":
        return ga["kind"] == pa["kind"]
    need = pa.get("need", "any")
    return need == "any" or (need == "supply") == ga["supply"]


def find_primitives(devices: dict[str, Device]) -> list[tuple[str, dict]]:
    """All pattern occurrences: [(pattern name, {pattern node name -> netlist name})]."""
    g = netlist_graph(devices)
    out, seen = [], set()
    for p in PATTERNS:
        kinds = "np" if "*" in "".join(l.split()[4] if len(l.split()) > 4 else "*" for l in p["spice"].splitlines()) else "n"
        for k in kinds:
            pg = _pattern_graph(p, k)
            gm = GraphMatcher(g, pg, node_match=_node_match, edge_match=lambda a, b: a["lab"] == b["lab"])
            for iso in gm.subgraph_isomorphisms_iter():
                m = {pn[1]: gn[1] for gn, pn in iso.items()}
                key = (p["name"], frozenset(v for kk, v in m.items() if kk.startswith("M")))
                pair = [devices[m[k]] for k in ("M1", "M2") if k in m]
                if len(pair) == 2 and _size(pair[0]) != _size(pair[1]):
                    continue  # pair primitives need equal sizes
                if key not in seen:  # pattern automorphisms give duplicates
                    seen.add(key)
                    out.append((p["name"], m))
    return out


# ------------------------------------------------------------- propagation
@dataclass
class SymGroup:
    seed: str
    pairs: list = field(default_factory=list)
    selfs: list = field(default_factory=list)
    sigma: dict = field(default_factory=dict)


def _size(d: Device):
    return (d.kind, d.nf, d.nfin)


def _extend(sigma: dict, maps: list[tuple[str, str]], supplies) -> dict | None:
    """Add a<->b net mappings to the involution sigma, or None if inconsistent."""
    new = dict(sigma)
    for a, b in maps:
        if (a in supplies or b in supplies) and a != b:
            return None
        if new.get(a, b) != b or new.get(b, a) != a:
            return None
        new[a], new[b] = b, a
    return new


def _pair(u: Device, v: Device, sigma: dict, supplies, need_anchor: bool) -> dict | None:
    if _size(u) != _size(v):
        return None
    for sd in ([(u.d, v.d), (u.s, v.s)], [(u.d, v.s), (u.s, v.d)]):
        maps = sd + [(u.g, v.g)]
        if need_anchor and not any(a != b and sigma.get(a) == b for a, b in maps):
            continue
        new = _extend(sigma, maps, supplies)
        if new is not None:
            return new
    return None


def infer_constraints(devices: dict[str, Device], axis: str = "vertical", supplies=SUPPLY_NETS,
                      skip: set | None = None) -> tuple[list[Constraint], dict]:
    """Return (constraints, report)."""
    mos = {n: d for n, d in devices.items() if d.is_mos and n not in (skip or set())}
    prims = find_primitives(mos)
    touching: dict[str, list[str]] = {}
    for n, d in mos.items():
        for net in {d.d, d.g, d.s}:
            touching.setdefault(net, []).append(n)
    assigned: set[str] = set()
    groups: list[SymGroup] = []
    ambiguous: list[str] = []

    def grow(grp: SymGroup, sd_fixed: set):
        changed = True
        while changed:
            changed = False
            sig = grp.sigma
            for n in [k for k in sig if sig[k] != k]:  # asymmetric nets pull in pairs
                for u in touching.get(n, []):
                    if u in assigned:
                        continue
                    cand = []
                    for v in touching.get(sig[n], []):
                        if v != u and v not in assigned:
                            new = _pair(mos[u], mos[v], sig, supplies, need_anchor=True)
                            if new is not None:
                                cand.append((v, new))
                    if len(cand) == 1:
                        v, new = cand[0]
                        grp.sigma = sig = new
                        grp.pairs.append([u, v])
                        assigned.update((u, v))
                        sd_fixed.update(x for x in (mos[u].d, mos[u].s) if sig.get(x) == x and x not in supplies)
                        changed = True
                    elif len(cand) > 1:
                        ambiguous.append(u)
            for u, d in mos.items():  # devices mapped onto themselves
                if u in assigned:
                    continue
                sd = {d.d, d.s}
                if not all(x in supplies or x in sig for x in sd) or {sig.get(x, x) for x in sd} != sd:
                    continue
                spans = any(sig.get(x, x) != x for x in sd)  # e.g. equaliser between a and b
                on_tail = any(x in sd_fixed for x in sd)  # e.g. tail device on the common source
                if not (spans or on_tail) or sig.get(d.g, d.g) != d.g:  # gate must be sigma-fixed
                    continue
                grp.sigma = sig = _extend(sig, [(d.g, d.g)], supplies) or sig
                grp.selfs.append(u)
                assigned.add(u)
                changed = True

    def seed(name, u, v):
        if u in assigned or v in assigned:
            return
        sig = _pair(mos[u], mos[v], {}, supplies, need_anchor=False)
        if sig is None:
            return
        grp = SymGroup(seed=f"{name}({u},{v})", pairs=[[u, v]], sigma=sig)
        assigned.update((u, v))
        sd_fixed = {x for x in (mos[u].d, mos[u].s) if sig.get(x) == x and x not in supplies}
        grow(grp, sd_fixed)
        groups.append(grp)

    for want in ("cross_coupled_pair", "differential_pair"):
        for name, m in prims:
            if name == want:
                seed(name, m["M1"], m["M2"])
    partners: dict[str, set] = {}
    weak = [(m["M1"], m["M2"]) for name, m in prims if name == "common_gate_pair"
            and _size(mos[m["M1"]]) == _size(mos[m["M2"]])]
    for u, v in weak:
        partners.setdefault(u, set()).add(v)
        partners.setdefault(v, set()).add(u)
    for u, v in weak:  # only when the partner is unique
        if len(partners[u]) == 1 and len(partners[v]) == 1:
            seed("common_gate_pair", u, v)

    cons: list[Constraint] = []
    dropped = []
    for k, grp in enumerate(groups):
        selfs = grp.selfs
        if axis == "vertical" and selfs:  # all self-symmetric widths must share a parity
            par = [mos[s].w % 2 for s in selfs]
            keep = 1 if sum(par) * 2 > len(par) else 0
            dropped += [s for s in selfs if mos[s].w % 2 != keep]
            selfs = [s for s in selfs if mos[s].w % 2 == keep]
        cons.append(Constraint("symmetry", f"auto_sym{k}", {"axis": axis, "pairs": grp.pairs, "self": selfs}))
    mirrors: dict[str, list[str]] = {}
    for name, m in prims:
        if name == "current_mirror" and not {m["M1"], m["M2"]} & assigned and _size(mos[m["M1"]]) == _size(mos[m["M2"]]):
            mirrors.setdefault(m["M1"], [m["M1"]]).append(m["M2"])
    for k, ds in enumerate(mirrors.values()):
        cons.append(Constraint("match", f"auto_match{k}", {"devices": ds}))
    report = {
        "primitives": [(n, sorted(v for kk, v in m.items() if kk.startswith("M"))) for n, m in prims],
        "groups": [{"seed": g.seed, "pairs": g.pairs, "self": g.selfs,
                    "net_pairs": sorted({tuple(sorted((a, b))) for a, b in g.sigma.items() if a != b})} for g in groups],
        "ambiguous": sorted(set(ambiguous)),
        "self_dropped_for_parity": dropped,
        "unconstrained": sorted(set(mos) - assigned - {d for ds in mirrors.values() for d in ds}),
    }
    return cons, report
