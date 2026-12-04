import math, sys, time
sys.path.insert(0, ".")
from bench.synth import make
from tlegal.model import Tech
from tlegal.gp import quadratic_gp
from tlegal.legalizer import _Builder, Options, legalize
from tlegal.checker import check
t = Tech.load("tech/asap7.yaml")
for n in map(int, sys.argv[1:]):
    b = make(n)
    area = sum((d.w + 2) * (d.h + 1) for d in b.devices.values())
    b.height = int(math.sqrt(area * 2))  # ~square in nm (1 CPP = 2 fins)
    b.gp = quadratic_gp(t, b)
    t0 = time.time(); bl = _Builder(t, b, Options(), False); bl.build(); tb = time.time() - t0
    p = bl.m.Proto(); nv, nc = len(p.variables), len(p.constraints)
    try:
        pl = legalize(t, b, Options(time_limit_s=60))
        res = f"{pl.status:9s} solve {pl.solve_s:5.1f}s  W={pl.width} viol={len(check(t, pl))}"
    except Exception as e:
        res = f"FAIL {type(e).__name__}: {str(e)[:60]}"
    print(f"n={n:4d}  vars={nv:>9,} cons={nc:>9,} build {tb:5.1f}s | {res}", flush=True)
