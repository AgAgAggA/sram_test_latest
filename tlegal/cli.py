"""Command line: run a bottom-up hierarchical flow.

    python -m tlegal.cli examples/sram_io/flow.yaml -o out/sram_io
"""
from __future__ import annotations

import argparse
import sys
from pathlib import Path

import yaml

from .checker import check
from .export import plot, to_gds, to_json
from .gp import quadratic_gp
from .legalizer import Infeasible, Options, legalize
from .model import Tech, load_block


def run_flow(flow_path, out_dir, opt: Options | None = None, log=print):
    flow_path = Path(flow_path)
    flow = yaml.safe_load(flow_path.read_text())
    tech = Tech.load(flow_path.parent / flow["tech"])
    out = Path(out_dir)
    out.mkdir(parents=True, exist_ok=True)
    results = {}
    for bf in flow["blocks"]:
        blk = load_block(flow_path.parent / bf, tech, results)
        blk.gp = quadratic_gp(tech, blk)
        gp = dict(blk.gp)
        pl = legalize(tech, blk, opt)
        viol = check(tech, pl)
        n_mos = sum(d.is_mos for d in blk.devices.values())
        log(f"[{blk.name}] {n_mos} MOS + {len(blk.devices) - n_mos} macros -> "
            f"{pl.width} CPP x {pl.height} fins = {pl.width * tech.cpp_nm / 1000:.3f} x "
            f"{pl.height * tech.fin_pitch_nm / 1000:.3f} um | {pl.status} {pl.solve_s:.2f}s | "
            f"merged diffusions {len(pl.merged)} | violations {len(viol)}")
        for v in viol:
            log("   VIOLATION " + v)
        to_json(pl, out / f"{blk.name}.json")
        plot(tech, pl, out / f"{blk.name}.png", gp=gp)
        to_gds(tech, pl, out / f"{blk.name}.gds")
        results[blk.name] = pl
    return tech, results


def main(argv=None):
    ap = argparse.ArgumentParser(prog="tlegal")
    ap.add_argument("flow")
    ap.add_argument("-o", "--out", default="out")
    ap.add_argument("-t", "--time", type=float, default=20.0)
    ap.add_argument("-v", "--verbose", action="store_true")
    a = ap.parse_args(argv)
    try:
        run_flow(a.flow, a.out, Options(time_limit_s=a.time, verbose=a.verbose))
    except Infeasible as e:
        print("INFEASIBLE:", e, file=sys.stderr)
        sys.exit(2)


if __name__ == "__main__":
    main()
