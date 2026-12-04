"""Synthetic flat transistor netlist (no repetition) for scaling studies.
Statistics loosely follow analog/SRAM-periphery blocks: ~40% of devices in
symmetric pairs, mixed N/P, nfin 1-4, nf 1-2, local net connectivity."""
import random
from tlegal.model import Block, Constraint, Device


def make(n, seed=0, sym_frac=0.4, height=None):
    rnd = random.Random(seed)
    devs, nets = {}, [f"n{i}" for i in range(max(4, n // 2))]
    def net(i):  # locality: devices mostly connect to nearby nets
        return nets[max(0, min(len(nets) - 1, i // 2 + rnd.randint(-3, 3)))]
    pairs, i = [], 0
    while i < n:
        kind, nfin, nf = rnd.choice("np"), rnd.randint(1, 4), rnd.choice([1, 1, 2])
        if rnd.random() < sym_frac and i + 1 < n:
            s = net(i)
            for k in range(2):
                devs[f"M{i+k}"] = Device(f"M{i+k}", kind, nf, nfin, d=net(i) + f"_{k}", g=net(i + 1) + f"_{1-k}",
                                         s=s, b="VSS", nf=nf, nfin=nfin)
            pairs.append([f"M{i}", f"M{i+1}"]); i += 2
        else:
            devs[f"M{i}"] = Device(f"M{i}", kind, nf, nfin, d=net(i), g=net(i + 1), s=rnd.choice([net(i), "VDD", "VSS"]),
                                   b="VSS", nf=nf, nfin=nfin); i += 1
    # several independent symmetry groups (2-6 pairs each, own axis), as in real blocks
    cons, k = [], 0
    while pairs:
        g = rnd.randint(2, 6)
        cons.append(Constraint("symmetry", f"sym{k}", {"axis": "vertical", "pairs": pairs[:g]}))
        pairs, k = pairs[g:], k + 1
    return Block(f"synth{n}", devs, cons, width=None, height=height)
