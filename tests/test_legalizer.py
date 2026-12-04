import copy
import textwrap
from pathlib import Path

import pytest

from tlegal.checker import check
from tlegal.cli import run_flow
from tlegal.gp import quadratic_gp
from tlegal.legalizer import Infeasible, Options, legalize
from tlegal.model import Tech, load_block, parse_cdl, _cc_fully_mergeable

ROOT = Path(__file__).resolve().parents[1]
TECH = Tech.load(ROOT / "tech/asap7.yaml")
EX = ROOT / "examples/sram_io"
OPT = Options(time_limit_s=30)


def _block(tmp_path, cdl, spec, subs=None):
    (tmp_path / "n.cdl").write_text(textwrap.dedent(cdl))
    (tmp_path / "b.yaml").write_text("netlist: n.cdl\n" + textwrap.dedent(spec))
    b = load_block(tmp_path / "b.yaml", TECH, subs)
    b.gp = quadratic_gp(TECH, b)
    return b


@pytest.fixture(scope="module")
def flow(tmp_path_factory):
    _, res = run_flow(EX / "flow.yaml", tmp_path_factory.mktemp("out"), OPT, log=lambda *_: None)
    return res


# ---------------------------------------------------------------- happy path
def test_sram_io_flow_is_legal(flow):
    for name, pl in flow.items():
        assert pl.status == "OPTIMAL", name
        assert check(TECH, pl) == [], name


def test_pitch_matches_asap7_bank(flow):
    # 0.27 um per bitline pair (10 fins), 4:1 mux -> 1.08 um (40 fins)
    assert flow["prech_ymux"].height * TECH.fin_pitch_nm == 270
    assert flow["iocolgrp"].height * TECH.fin_pitch_nm == 1080


def test_common_centroid_is_one_diffusion(flow):
    pl = flow["iocolgrp"]
    chain = [("MN_LL__0", "MN_LR__0"), ("MN_LR__0", "MN_LR__1"), ("MN_LR__1", "MN_LL__1")]
    assert all(p in pl.merged for p in chain)


def test_mux_macros_face_the_arrays(flow):
    pl = flow["iocolgrp"]
    assert pl.x["MUXL"] < pl.x["MUXR"] and pl.my["MUXL"] == 0 and pl.my["MUXR"] == 1


# ----------------------------------------------------- checker catches errors
def test_checker_flags_spacing_and_symmetry(flow):
    pl = copy.copy(flow["prech_ymux"])
    pl.x = dict(pl.x)
    pl.x["MN_WBL"] -= 1  # break DDB to the read mux and the BL/BLB symmetry
    v = check(TECH, pl)
    assert any("spacing" in s for s in v)
    assert any("bl_blb" in s for s in v)


def test_checker_flags_orientation(flow):
    pl = copy.copy(flow["iocolgrp"])
    pl.my = dict(pl.my)
    pl.my["MP_ISOR"] = pl.my["MP_ISOL"]  # pair must be MY images
    assert any("mirror images" in s for s in check(TECH, pl))


def test_checker_flags_tiling_neighbour(flow):
    pl = copy.copy(flow["prech_ymux"])
    pl.y = dict(pl.y)
    top = max(pl.block.devices, key=lambda n: pl.y[n])
    pl.y[top] = pl.height - pl.block.devices[top].h  # touches the mirrored copy above
    assert any(s.startswith("tiling") for s in check(TECH, pl))


# ----------------------------------------------------------- diagnosis
SA_CDL = """
.SUBCKT t A B VDD VSS
MN1 A B VSS VSS nmos nfin=2 nf=2
MP1 A B VDD VDD pmos nfin=1 nf=1
.ENDS
"""


def test_parity_conflict_is_diagnosed(tmp_path):
    # nf=2 and nf=1 both self-symmetric on one axis: width must be even and odd
    b = _block(tmp_path, SA_CDL, """
        name: t
        region: {height: 12}
        constraints:
          - {type: symmetry, name: s, axis: vertical, axis_at: center, self: [MN1, MP1]}
    """)
    with pytest.raises(Infeasible) as e:
        legalize(TECH, b, OPT)
    assert e.value.core == ["s"]


def test_match_vs_mirror_conflict(tmp_path):
    cdl = """
    .SUBCKT t A B C VDD VSS
    MN1 A C VSS VSS nmos nfin=2
    MN2 B C VSS VSS nmos nfin=2
    .ENDS
    """
    b = _block(tmp_path, cdl, """
        name: t
        constraints:
          - {type: symmetry, name: sym, axis: vertical, pairs: [[MN1, MN2]]}
          - {type: match, name: same_orient, devices: [MN1, MN2]}
    """)
    with pytest.raises(Infeasible) as e:
        legalize(TECH, b, OPT)
    assert sorted(e.value.core) == ["same_orient", "sym"]


def test_pitch_too_small(tmp_path):
    spec = (EX / "prech_ymux.yaml").read_text().replace("netlist: prech_ymux.cdl\n", "")
    # 6 fins still fits (wider); 4 fins cannot hold mirrored BL/BLB + tiling margins
    spec = spec.replace("height: 10", "height: 4").replace("period: 10", "period: 4")
    b = _block(tmp_path, (EX / "prech_ymux.cdl").read_text(), spec)
    with pytest.raises(Infeasible) as e:
        legalize(TECH, b, OPT)
    assert sorted(e.value.core) == ["bl_blb", "tiling.y.mirror"]


# ------------------------------------------------------------- units
def test_parse_cdl_asap7_style():
    name, ports, devs = parse_cdl("""
.SUBCKT inv A Y VDD VSS
MM0 Y A VSS VSS nmos_rvt w=81.0n l=20n nfin=3
MM1 Y A VDD VDD pmos_rvt w=81.0n l=20n nfin=3 nf=2
.ENDS
""")
    assert name == "inv" and ports == ["A", "Y", "VDD", "VSS"]
    assert (devs[0].kind, devs[0].nfin, devs[0].nf) == ("n", 3, 1)
    assert (devs[1].kind, devs[1].w, devs[1].h) == ("p", 2, 3)


def test_cc_mergeability():
    _, _, d = parse_cdl("""
.SUBCKT t
MA X G N VSS nmos nfin=2
MB Y H N VSS nmos nfin=2
.ENDS
""")
    a, b = d
    import copy as c
    units = [c.copy(a), c.copy(b), c.copy(b), c.copy(a)]
    assert _cc_fully_mergeable(units)
    b.s = "OTHER"  # no common source -> cannot abut
    assert not _cc_fully_mergeable([c.copy(a), c.copy(b), c.copy(b), c.copy(a)])


# ------------------------------------------------- pattern matching / scalable flow
def _devs(name):
    return {d.name: d for d in parse_cdl((EX / f"{name}.cdl").read_text())[2]}


def test_patterns_recover_handwritten_symmetry():
    from tlegal.patterns import infer_constraints
    cons, rep = infer_constraints(_devs("iocolgrp"))
    (sym,) = [c for c in cons if c.type == "symmetry"]
    got = {frozenset(p) for p in sym.data["pairs"]}
    want = [("MN_LL", "MN_LR"), ("MP_LL", "MP_LR"), ("MP_ISOL", "MP_ISOR"), ("MN_WL", "MN_WR"), ("MP_PDL", "MP_PDR")]
    assert got == {frozenset(p) for p in want}
    assert set(sym.data["self"]) == {"MN_TAIL", "MP_EQS"}
    assert rep["unconstrained"] == [] and rep["ambiguous"] == []
    assert ("SL", "SR") in rep["groups"][0]["net_pairs"]


def test_auto_constraints_leaf_matches_handwritten(flow):
    b = load_block(EX / "prech_ymux_auto.yaml", TECH)
    b.gp = quadratic_gp(TECH, b)
    pl = legalize(TECH, b, OPT)
    assert check(TECH, pl) == []
    assert (pl.width, pl.height) == (flow["prech_ymux"].width, flow["prech_ymux"].height)


def test_strips_are_mirror_images():
    import sys
    sys.path.insert(0, str(ROOT))
    from bench.synth import make
    from tlegal.stacks import Strip, reduce_block
    b = make(120, seed=3)
    b.gp = quadratic_gp(TECH, b)
    rb, st = reduce_block(b)
    assert st["objects"] < st["devices"]
    for c in rb.constraints:
        for a, bb in c.data.get("pairs", []):
            sa, sb = rb.devices[a], rb.devices[bb]
            if isinstance(sa, Strip):
                assert [o for _, o in sa.members] == [o for _, o in sb.members] and sa.w == sb.w


def test_scalable_flow_is_legal_on_150_devices():
    import sys
    sys.path.insert(0, str(ROOT))
    from bench.synth import make
    from tlegal.scalable import ScalableOptions, legalize_scalable
    from tlegal.stacks import expand, reduce_block
    b = make(150, seed=1)
    b.height = 60
    b.gp = quadratic_gp(TECH, b)
    rb, _ = reduce_block(b)
    rpl, st = legalize_scalable(TECH, rb, ScalableOptions(time_limit_s=12))
    pl = expand(b, rpl)
    assert check(TECH, pl) == []          # independent checker, device level
    assert pl.height == 60 and st["first_s"] < 10


def test_scalable_reports_unfittable_chain():
    from tlegal.model import Block, Constraint, Device
    from tlegal.scalable import legalize_scalable
    # three self-symmetric devices on one axis must stack: 3*4 fins + gaps > pitch 10
    devs = {f"M{i}": Device(f"M{i}", "n", 2, 4, d=f"a{i}", g=f"g{i}", s="t", nf=2, nfin=4) for i in range(3)}
    b = Block("t", devs, [Constraint("symmetry", "s", {"axis": "vertical", "self": list(devs)})], None, 10)
    b.gp = {n: (0, 0) for n in devs}
    with pytest.raises(Infeasible) as e:
        legalize_scalable(TECH, b)
    assert "vertical chain" in e.value.core[0]


def test_dense_pack_flow_is_legal_and_dense():
    import sys
    sys.path.insert(0, str(ROOT))
    from bench.synth import make
    from tlegal.pack import build_islands, pack_best
    from tlegal.scalable import ScalableOptions, legalize_scalable
    from tlegal.stacks import expand, reduce_block
    b = make(150, seed=1)
    b.height = 60
    b.gp = quadratic_gp(TECH, b)
    rb, _ = reduce_block(b)
    init = pack_best(TECH, rb, build_islands(TECH, rb))
    rpl, _ = legalize_scalable(TECH, rb, ScalableOptions(time_limit_s=10),
                               Options(w_hpwl=1, w_disp=0, w_area=50), init=init)
    pl = expand(b, rpl)
    assert check(TECH, pl) == []
    assert pl.width <= init["W"]          # compaction + LNS never lose the legal start
    foot = sum((o.w + 2) * (o.h + 1) for o in rb.devices.values())
    assert foot / (pl.width * pl.height) >= 0.75
