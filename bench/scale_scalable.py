"""usage: python3 bench/scale_scalable.py <budget_s> n1 n2 ..."""
import math, sys, time
sys.path.insert(0, ".")
from bench.synth import make
from tlegal.model import Tech
from tlegal.gp import quadratic_gp
from tlegal.stacks import reduce_block, expand
from tlegal.scalable import legalize_scalable, ScalableOptions
from tlegal.checker import check

t = Tech.load("tech/asap7.yaml")
budget = float(sys.argv[1])
PACK = "--pack" in sys.argv
sys.argv = [a for a in sys.argv if a != "--pack"]
from tlegal.pack import build_islands, pack_best
from tlegal.legalizer import Options


def hpwl(b, pl):
    tot = 0
    nets = {}
    for n, d in b.devices.items():
        for net in set(d.nets()) - b.ignore_nets:
            nets.setdefault(net, []).append(n)
    for mem in nets.values():
        xs = [(pl.x[n] + b.devices[n].w / 2) * 54 for n in mem]
        ys = [(pl.y[n] + b.devices[n].h / 2) * 27 for n in mem]
        tot += max(xs) - min(xs) + max(ys) - min(ys)
    return tot / 1000


for n in map(int, sys.argv[2:]):
    b = make(n)
    area = sum((d.w + 2) * (d.h + 1) for d in b.devices.values())
    b.height = int(math.sqrt(area * 2))
    b.gp = quadratic_gp(t, b)
    t0 = time.time()
    rb, rs = reduce_block(b)
    init = None
    if PACK:
        init = pack_best(t, rb, build_islands(t, rb), print)
        print(f"  islands + skyline: W={init['W']} in {time.time()-t0:.1f}s")
    foot = sum((o.w + 2) * (o.h + 1) for o in rb.devices.values())  # area incl. mandatory spacing
    rpl, st = legalize_scalable(t, rb, ScalableOptions(time_limit_s=budget, log=print),
                                Options(w_hpwl=1, w_disp=0, w_area=50) if PACK else None, init=init)
    pl = expand(b, rpl)
    viol = check(t, pl)
    first = st["history"][0]
    dens = sum(d.w * d.h for d in b.devices.values()) / (pl.width * pl.height)
    print(f"n={n}: {rs['objects']} objects ({rs['shared_diffusions']} shared diffusions) | first legal {first[0]:.1f}s W={first[2]} "
          f"| final W={pl.width} x H={pl.height} = {pl.width*.054:.2f} x {pl.height*.027:.2f} um, active density {dens:.0%}, "
          f"UTILIZATION {foot / (pl.width * pl.height):.0%}, HPWL {hpwl(b, pl):.1f} um | total {time.time()-t0:.0f}s | violations {len(viol)}", flush=True)
    for v in viol[:5]:
        print("   ", v)
