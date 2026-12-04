"""Data model: technology, devices, constraints, blocks.

Coordinates are integers on the technology grid:
  x = gate slot index (1 CPP), y = fin row index (1 fin pitch).
A MOS device with nf fingers and nfin fins occupies slots [x, x+nf) and rows [y, y+nfin).
"""
from __future__ import annotations

import math
import re
from dataclasses import dataclass, field
from pathlib import Path

import yaml

SUPPLY_NETS = {"VDD", "VSS", "GND", "VCC", "0"}


# --------------------------------------------------------------------------- tech
@dataclass
class Tech:
    name: str
    cpp_nm: int
    fin_pitch_nm: int
    gate_w_nm: int
    active_ext_nm: int
    x_merged: int
    x_same_type: int
    x_diff_type: int
    y_same_type: int
    y_diff_type: int
    macro_halo_x: int
    macro_halo_y: int
    gds_layers: dict

    @classmethod
    def load(cls, path) -> "Tech":
        d = yaml.safe_load(Path(path).read_text())
        s = d["spacing"]
        return cls(
            name=d["name"],
            cpp_nm=d["grid"]["cpp_nm"],
            fin_pitch_nm=d["grid"]["fin_pitch_nm"],
            gate_w_nm=d["device"]["gate_w_nm"],
            active_ext_nm=d["device"]["active_ext_nm"],
            x_merged=s["x_merged"],
            x_same_type=s["x_same_type"],
            x_diff_type=s["x_diff_type"],
            y_same_type=s["y_same_type"],
            y_diff_type=s["y_diff_type"],
            macro_halo_x=d["macro_halo"]["x"],
            macro_halo_y=d["macro_halo"]["y"],
            gds_layers={k: tuple(v) for k, v in d["gds_layers"].items()},
        )

    @property
    def x_max_gap(self) -> int:
        return max(self.x_same_type, self.x_diff_type)

    @property
    def y_max_gap(self) -> int:
        return max(self.y_same_type, self.y_diff_type)


# ------------------------------------------------------------------------ devices
@dataclass
class Device:
    """A placeable object: a MOS transistor or a macro (a legalized sub-block)."""
    name: str
    kind: str  # 'n' | 'p' | 'macro'
    w: int  # slots
    h: int  # rows
    d: str = ""
    g: str = ""
    s: str = ""
    b: str = ""
    nf: int = 1
    nfin: int = 1
    # macro only: clearance from internal devices to the macro edge, and its content
    clear_x: int = 0
    clear_y: int = 0
    sub: "Placement | None" = None
    pins: list = field(default_factory=list)  # nets for HPWL (macros)
    parent: str = ""  # original device name if produced by finger splitting
    array: dict = field(default_factory=dict)  # macro only: {"n", "axis", "mode"}

    @property
    def is_mos(self) -> bool:
        return self.kind in ("n", "p")

    def nets(self) -> list[str]:
        if self.is_mos:
            return [n for n in (self.d, self.g, self.s) if n]
        return list(self.pins)

    def end_nets(self, my: int, dout: int) -> tuple[str, str]:
        """(left, right) diffusion nets for an orientation.

        Fingers alternate S/D starting with S on the left.
        nf odd : my=0 -> (S, D), my=1 (MY mirrored) -> (D, S)
        nf even: dout=0 -> (S, S), dout=1 (drain on the outside) -> (D, D)
        """
        if self.nf % 2:
            return (self.d, self.s) if my else (self.s, self.d)
        return (self.d, self.d) if dout else (self.s, self.s)


_MOS_RE = re.compile(r"^\s*(M\S+)\s+(\S+)\s+(\S+)\s+(\S+)\s+(\S+)\s+(\S+)(.*)$", re.I)


def parse_cdl(text: str, subckt: str | None = None) -> tuple[str, list[str], list[Device]]:
    """Minimal CDL/SPICE reader for ASAP7-style MOS lines:
        MM1 d g s b nmos_rvt w=81n l=20n nfin=3 [nf=2]
    Returns (subckt_name, ports, devices)."""
    lines: list[str] = []
    for raw in text.splitlines():
        if raw.startswith("+") and lines:
            lines[-1] += " " + raw[1:]
        else:
            lines.append(raw)
    name, ports, devs, inside = None, [], [], False
    for ln in lines:
        s = ln.strip()
        if not s or s.startswith("*"):
            continue
        up = s.upper()
        if up.startswith(".SUBCKT"):
            parts = s.split()
            if subckt is None or parts[1] == subckt:
                name, ports, inside = parts[1], parts[2:], True
            continue
        if up.startswith(".ENDS"):
            if inside:
                break
            continue
        if not inside:
            continue
        m = _MOS_RE.match(s)
        if not m:
            continue
        inst, d, g, src, b, model, rest = m.groups()
        params = dict(re.findall(r"(\w+)\s*=\s*([^\s]+)", rest))
        kind = "p" if model.lower().startswith("p") else "n"
        nfin = int(float(params.get("nfin", 1)))
        nf = int(float(params.get("nf", 1)))
        devs.append(Device(name=inst, kind=kind, w=nf, h=nfin, d=d, g=g, s=src, b=b, nf=nf, nfin=nfin))
    if name is None:
        raise ValueError(f"subckt {subckt!r} not found")
    return name, ports, devs


# -------------------------------------------------------------------- constraints
CONSTRAINT_TYPES = {
    "symmetry", "mirror", "match", "align", "order", "region",
    "share_diffusion", "common_centroid", "keepout", "orient",
}


@dataclass
class Constraint:
    type: str
    name: str
    data: dict

    def devices(self) -> list[str]:
        out = []
        for p in self.data.get("pairs", []):
            out += list(p)
        out += self.data.get("self", [])
        out += self.data.get("devices", [])
        return out


# ------------------------------------------------------------------------- blocks
@dataclass
class Tiling:
    axis: str  # 'x' | 'y'
    period: int
    mode: str  # 'mirror' | 'translate'


@dataclass
class Block:
    name: str
    devices: dict[str, Device]
    constraints: list[Constraint]
    width: int | None  # None -> minimise
    height: int | None
    tiling: Tiling | None = None
    gp: dict[str, tuple[float, float]] = field(default_factory=dict)  # initial positions
    pins: dict[str, tuple[float, float]] = field(default_factory=dict)  # fixed IO pin locations
    ignore_nets: set[str] = field(default_factory=lambda: set(SUPPLY_NETS))
    weights: dict = field(default_factory=dict)
    inference: dict = field(default_factory=dict)  # report of patterns.infer_constraints


@dataclass
class Placement:
    """Result of legalizing a block (local coordinates)."""
    block: Block
    x: dict[str, int]
    y: dict[str, int]
    my: dict[str, int]
    dout: dict[str, int]
    merged: list[tuple[str, str]]  # (left, right) pairs that share diffusion
    axes: dict[str, float]  # symmetry group -> axis position (grid units, may be .5)
    width: int
    height: int
    status: str = ""
    objective: float = 0.0
    solve_s: float = 0.0


def margin_for_tiling(tech: Tech, tiling: Tiling) -> int:
    """Clearance every device must keep from a tiled edge so that the abutting copy is legal.

    mirror    : a device faces its own MX/MY image (same type)  -> ceil(gap_same / 2)
    translate : it may face any device of the next copy          -> ceil(gap_max  / 2)
    """
    if tiling.axis == "y":
        gap = tech.y_same_type if tiling.mode == "mirror" else tech.y_max_gap
    else:
        gap = tech.x_same_type if tiling.mode == "mirror" else tech.x_max_gap
    return math.ceil(gap / 2)


def make_macro(tech: Tech, inst: str, pl: Placement, array: dict | None = None) -> Device:
    """Wrap a legalized block as a macro device, optionally as an array of tiled copies."""
    blk = pl.block
    n = (array or {}).get("n", 1)
    tiled_y = blk.tiling is not None and blk.tiling.axis == "y"
    tiled_x = blk.tiling is not None and blk.tiling.axis == "x"
    ax = (array or {}).get("axis", blk.tiling.axis if blk.tiling else "y")
    xs = [pl.x[d] for d in blk.devices]
    xe = [pl.x[d] + blk.devices[d].w for d in blk.devices]
    ys = [pl.y[d] for d in blk.devices]
    ye = [pl.y[d] + blk.devices[d].h for d in blk.devices]
    clr_x = min(min(xs), pl.width - max(xe))
    clr_y = min(min(ys), pl.height - max(ye))
    # along a tiled axis the tiling margin is already inside the block: no halo
    if blk.tiling and blk.tiling.axis == "x":
        w, cx = pl.width * (n if ax == "x" else 1), clr_x
    else:
        w, cx = pl.width + 2 * tech.macro_halo_x, clr_x + tech.macro_halo_x
    if blk.tiling and blk.tiling.axis == "y":
        h, cy = pl.height * (n if ax == "y" else 1), clr_y
    else:
        h, cy = pl.height + 2 * tech.macro_halo_y, clr_y + tech.macro_halo_y
    if n > 1 and not (blk.tiling and blk.tiling.axis == ax):
        raise ValueError(f"{inst}: arrays are only supported along the block's tiling axis")
    nets = sorted({nn for d in blk.devices.values() for nn in d.nets()} - blk.ignore_nets)
    m = Device(name=inst, kind="macro", w=w, h=h, clear_x=cx, clear_y=cy, sub=pl, pins=nets)
    m.array = {"n": n, "axis": ax, "mode": blk.tiling.mode if blk.tiling else "translate"}
    return m


def load_block(path, tech: Tech, sub_results: dict[str, Placement] | None = None) -> Block:
    """Load a block spec (YAML).  Sub-block instances must already be legalized
    and passed in `sub_results` (block name -> Placement)."""
    path = Path(path)
    spec = yaml.safe_load(path.read_text())
    devices: dict[str, Device] = {}
    if "netlist" in spec:
        _, _, devs = parse_cdl((path.parent / spec["netlist"]).read_text(), spec.get("subckt"))
        for d in devs:
            devices[d.name] = d
    for inst in spec.get("instances", []):
        pl = (sub_results or {})[inst["block"]]
        m = make_macro(tech, inst["name"], pl, inst.get("array"))
        m.pins = inst.get("pins", m.pins)
        devices[m.name] = m
    cons: list[Constraint] = []
    for i, c in enumerate(spec.get("constraints", [])):
        c = dict(c)
        t = c.pop("type")
        if t not in CONSTRAINT_TYPES:
            raise ValueError(f"unknown constraint type {t!r}")
        cons.append(Constraint(type=t, name=c.pop("name", f"{t}_{i}"), data=c))
    region = spec.get("region", {})
    til = spec.get("tiling")
    blk = Block(
        name=spec["name"],
        devices=devices,
        constraints=cons,
        width=region.get("width"),
        height=region.get("height"),
        tiling=Tiling(til["axis"], til["period"], til.get("mode", "mirror")) if til else None,
        pins={k: tuple(v) for k, v in spec.get("pins", {}).items()},
        weights=spec.get("weights", {}),
    )
    if "ignore_nets" in spec:
        blk.ignore_nets = set(spec["ignore_nets"])
    if "auto_constraints" in spec:  # infer symmetry / matching by pattern matching
        from .patterns import infer_constraints
        ac = spec["auto_constraints"] or {}
        taken = {d for c in blk.constraints if c.type in ("symmetry", "match", "common_centroid")
                 for d in c.devices()}
        inferred, blk.inference = infer_constraints(blk.devices, ac.get("axis", "vertical"), skip=taken)
        for c in inferred:
            c.data.update({k: v for k, v in ac.items() if k in ("axis_at", "axis_group")} if c.type == "symmetry" else {})
        blk.constraints += inferred
    expand_common_centroid(blk)
    validate(blk)
    return blk


def expand_common_centroid(blk: Block) -> None:
    """Rewrite each common_centroid constraint into finger-split devices plus
    symmetry / order / align / share_diffusion constraints.

    pattern 'ABBA' with devices [M1, M2]: M1 (nf=2) -> M1__0, M1__1 ; M2 likewise,
    placed in one row in order M1__0 M2__0 M2__1 M1__1, mirrored about one axis.
    """
    new_cons: list[Constraint] = []
    for c in blk.constraints:
        if c.type != "common_centroid":
            new_cons.append(c)
            continue
        names = c.data["devices"]
        pattern = c.data.get("pattern", "ABBA")
        letters = {ch: names[i] for i, ch in enumerate(sorted(set(pattern)))}
        if pattern != pattern[::-1]:
            raise ValueError(f"{c.name}: pattern {pattern} is not mirror-symmetric")
        count = {ch: pattern.count(ch) for ch in letters}
        units: list[str] = []
        idx = {ch: 0 for ch in letters}
        for ch in pattern:
            parent = blk.devices[letters[ch]]
            if parent.nf % count[ch]:
                raise ValueError(f"{c.name}: {parent.name} nf={parent.nf} not divisible by {count[ch]}")
            unf = parent.nf // count[ch]
            un = f"{parent.name}__{idx[ch]}"
            idx[ch] += 1
            blk.devices[un] = Device(name=un, kind=parent.kind, w=unf, h=parent.nfin, d=parent.d, g=parent.g,
                                     s=parent.s, b=parent.b, nf=unf, nfin=parent.nfin, parent=parent.name)
            units.append(un)
        gp_src = {letters[ch] for ch in letters}
        for p in gp_src:
            if p in blk.gp:
                for u in units:
                    if blk.devices[u].parent == p:
                        blk.gp[u] = blk.gp[p]
            del blk.devices[p]
        n = len(units)
        pairs = [[units[i], units[n - 1 - i]] for i in range(n // 2)]
        selfs = [units[n // 2]] if n % 2 else []
        base = c.name
        sym = {"axis": "vertical", "pairs": pairs, "self": selfs}
        if "axis_group" in c.data:
            sym["axis_group"] = c.data["axis_group"]
        new_cons.append(Constraint("symmetry", f"{base}.sym", sym))
        new_cons.append(Constraint("order", f"{base}.order", {"axis": "x", "devices": units}))
        new_cons.append(Constraint("align", f"{base}.row", {"axis": "y", "devices": units}))
        share = c.data.get("share", "auto")
        if share == "auto":  # require full abutment whenever the S/D nets allow it
            share = "require" if _cc_fully_mergeable([blk.devices[u] for u in units]) else "prefer"
        new_cons.append(Constraint("share_diffusion", f"{base}.share", {"devices": units, "mode": share}))
        # other constraints may refer to a split parent: expand it to all of its units
        for other in blk.constraints:
            if other is c:
                continue
            # region / keep-out apply to every unit; anything positional (order, align,
            # mirror, ...) refers to the first unit, which shares the row with the others
            expand_all = other.type in ("region", "keepout")
            if "devices" in other.data:
                other.data["devices"] = [u for d in other.data["devices"]
                                         for u in (_cc_expand(blk, d) if expand_all else _cc_expand(blk, d)[:1])]
            if other.type == "symmetry":
                for d in other.data.get("self", []) + [x for pr in other.data.get("pairs", []) for x in pr]:
                    if d not in blk.devices:
                        raise ValueError(f"{other.name}: {d} is split by {c.name}; "
                                         f"give it an axis_group instead of listing it")
    blk.constraints = new_cons


def _cc_fully_mergeable(units: list[Device]) -> bool:
    """Is there an orientation of the units, mirrored pairwise about the centre,
    such that every neighbour shares a diffusion?"""
    import itertools as it
    n = len(units)
    for half in it.product((0, 1), repeat=(n + 1) // 2):
        o = list(half) + [None] * (n - len(half))
        for i in range(n // 2):  # mirror image: flip odd-nf orientation
            o[n - 1 - i] = (1 - o[i]) if units[i].nf % 2 else o[i]
        ends = [u.end_nets(v, v) for u, v in zip(units, o)]
        if all(ends[i][1] == ends[i + 1][0] for i in range(n - 1)):
            return True
    return False


def _cc_expand(blk: Block, name: str) -> list[str]:
    if name in blk.devices:
        return [name]
    units = sorted(d for d in blk.devices if blk.devices[d].parent == name)
    return units or [name]


def validate(blk: Block) -> None:
    for c in blk.constraints:
        for d in c.devices():
            if d not in blk.devices:
                raise ValueError(f"constraint {c.name}: unknown device {d!r}")
        if c.type == "symmetry":
            for a, b in c.data.get("pairs", []):
                da, db = blk.devices[a], blk.devices[b]
                if (da.w, da.h, da.kind) != (db.w, db.h, db.kind):
                    raise ValueError(f"{c.name}: pair {a},{b} differ in size/type")
        if c.type == "match":
            ds = [blk.devices[d] for d in c.data["devices"]]
            if len({(d.w, d.h, d.kind) for d in ds}) != 1:
                raise ValueError(f"{c.name}: matched devices differ in size/type")
