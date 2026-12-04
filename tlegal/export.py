"""Outputs: JSON placement, PNG plot, abstract FEOL GDS."""
from __future__ import annotations

import json
from pathlib import Path

from .checker import flatten
from .model import Placement, Tech


def to_json(pl: Placement, path) -> None:
    blk = pl.block
    data = {
        "block": blk.name,
        "status": pl.status,
        "solve_s": round(pl.solve_s, 3),
        "width_cpp": pl.width,
        "height_fin": pl.height,
        "axes": pl.axes,
        "merged": pl.merged,
        "devices": {
            n: {"kind": d.kind, "x": pl.x[n], "y": pl.y[n], "w": d.w, "h": d.h,
                "MY": pl.my[n], "drain_out": pl.dout[n],
                **({"d": d.d, "g": d.g, "s": d.s} if d.is_mos else {"macro_of": d.sub.block.name})}
            for n, d in blk.devices.items()
        },
    }
    Path(path).write_text(json.dumps(data, indent=1))


def plot(tech: Tech, pl: Placement, path, title: str = "", gp: dict | None = None) -> None:
    import matplotlib
    matplotlib.use("Agg")
    import matplotlib.pyplot as plt
    from matplotlib.patches import Rectangle

    cpp, fp = tech.cpp_nm, tech.fin_pitch_nm
    fl = flatten(pl)
    W, H = pl.width * cpp, pl.height * fp
    fig_w = max(6, min(22, W / 70))
    fig, ax = plt.subplots(figsize=(fig_w, max(3.5, fig_w * H / max(W, 1) + 1)))
    blk = pl.block
    if blk.tiling:  # ghost the neighbouring tiles
        for side in (-1, 1):
            if blk.tiling.axis == "y":
                ax.add_patch(Rectangle((0, H if side == 1 else -H), W, H, fc="#eeeeee", ec="#bbbbbb", lw=0.5, ls="--"))
            else:
                ax.add_patch(Rectangle((W if side == 1 else -W, 0), W, H, fc="#eeeeee", ec="#bbbbbb", lw=0.5, ls="--"))
    ax.add_patch(Rectangle((0, 0), W, H, fill=False, ec="k", lw=1.2))
    for n, d in blk.devices.items():  # macro outlines
        if not d.is_mos:
            ax.add_patch(Rectangle((pl.x[n] * cpp, pl.y[n] * fp), d.w * cpp, d.h * fp,
                                   fill=False, ec="#6a3d9a", lw=1, ls=":"))
            ax.text(pl.x[n] * cpp + 4, (pl.y[n] + d.h) * fp - 4, n + (" (MY)" if pl.my[n] else ""),
                    fontsize=6, color="#6a3d9a", va="top")
    for f in fl:
        x0, y0 = f.x * cpp, f.y * fp
        col = "#d62728" if f.kind == "p" else "#1f77b4"
        ax.add_patch(Rectangle((x0, y0), f.w * cpp, f.h * fp, fc=col, alpha=0.35, ec=col, lw=0.8))
        for g in range(f.w):  # gates
            gx = x0 + (g + 0.5) * cpp
            ax.plot([gx, gx], [y0 - 4, y0 + f.h * fp + 4], color="#2ca02c", lw=0.8)
        short = f.path.split("/")[-1]
        if len(fl) < 80 or "/" not in f.path:
            ax.text(x0 + f.w * cpp / 2, y0 + f.h * fp / 2, short, fontsize=5, ha="center", va="center")
    if gp:
        for n, (gx, gy) in gp.items():
            if n in blk.devices:
                d = blk.devices[n]
                ax.annotate("", xy=((pl.x[n] + d.w / 2) * cpp, (pl.y[n] + d.h / 2) * fp),
                            xytext=((gx + d.w / 2) * cpp, (gy + d.h / 2) * fp),
                            arrowprops=dict(arrowstyle="->", color="0.5", lw=0.5))
    for g, a in pl.axes.items():
        kind = next((c.data.get("axis", "vertical") for c in blk.constraints
                     if c.type == "symmetry" and c.data.get("axis_group", c.name) == g), "vertical")
        if kind == "vertical":
            ax.axvline(a * cpp, color="#ff7f0e", ls="--", lw=0.8)
        else:
            ax.axhline(a * fp, color="#ff7f0e", ls="--", lw=0.8)
    ax.set_xlim(-cpp, W + cpp)
    pad = H if blk.tiling and blk.tiling.axis == "y" else fp
    ax.set_ylim(-pad * 0.35, H + pad * 0.35)
    ax.set_aspect("equal")
    ax.set_xlabel("x [nm]  (1 CPP = 54 nm)")
    ax.set_ylabel("y [nm]  (1 fin = 27 nm)")
    ax.set_title(title or f"{blk.name}: {pl.width} CPP x {pl.height} fins "
                          f"({W / 1000:.3f} x {H / 1000:.3f} um)  merged={len(pl.merged)}", fontsize=9)
    fig.tight_layout()
    fig.savefig(path, dpi=200)
    plt.close(fig)


def to_gds(tech: Tech, pl: Placement, path) -> None:
    """Abstract FEOL view (FIN/GATE/ACTIVE/WELL/SELECT) for inspection in KLayout.
    Not DRC-clean: no MOL/BEOL, no GCUT, no dummy-gate fill, no taps."""
    import gdstk

    L = tech.gds_layers
    cpp, fp = tech.cpp_nm / 1000, tech.fin_pitch_nm / 1000
    ext = (tech.gate_w_nm / 2 + tech.active_ext_nm) / 1000
    lib = gdstk.Library(unit=1e-6, precision=1e-9)
    cell = lib.new_cell(pl.block.name)
    W, H = pl.width * cpp, pl.height * fp
    cell.add(gdstk.rectangle((0, 0), (W, H), layer=L["BOUNDARY"][0], datatype=L["BOUNDARY"][1]))
    for f in flatten(pl):
        x0 = (f.x + 0.5) * cpp - ext
        x1 = (f.x + f.w - 0.5) * cpp + ext
        y0, y1 = f.y * fp, (f.y + f.h) * fp
        cell.add(gdstk.rectangle((x0, y0), (x1, y1), layer=L["ACTIVE"][0], datatype=L["ACTIVE"][1]))
        sel = L["PSELECT"] if f.kind == "p" else L["NSELECT"]
        cell.add(gdstk.rectangle((x0 - 0.008, y0 - 0.008), (x1 + 0.008, y1 + 0.008), layer=sel[0], datatype=sel[1]))
        if f.kind == "p":
            e = 0.027
            cell.add(gdstk.rectangle((x0 - e, y0 - e), (x1 + e, y1 + e), layer=L["WELL"][0], datatype=L["WELL"][1]))
        for r in range(f.h):
            yc = (f.y + r + 0.5) * fp
            cell.add(gdstk.rectangle((x0, yc - 0.0035), (x1, yc + 0.0035), layer=L["FIN"][0], datatype=L["FIN"][1]))
        for g in range(f.w):
            gx = (f.x + g + 0.5) * cpp
            cell.add(gdstk.rectangle((gx - 0.010, y0 - 0.004), (gx + 0.010, y1 + 0.004),
                                     layer=L["GATE"][0], datatype=L["GATE"][1]))
        cell.add(gdstk.Label(f.path, ((x0 + x1) / 2, (y0 + y1) / 2), layer=L["ACTIVE"][0]))
    lib.write_gds(path)
