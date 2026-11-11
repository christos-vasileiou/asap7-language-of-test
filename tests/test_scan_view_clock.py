"""Clock handling of the v5 runtime scan model and the clock-keys-v1 patch plan."""
import json
from pathlib import Path

import pytest

from fault_sim import fast_fault_sim, prepare_netlist
from patch_v5_clock import fix_snapshot, fix_vector, plan_for
from scan_view import DECL_RE, NAME_RE, ScanModel, scan_cells_from_netlist

GATES = json.loads((Path(__file__).resolve().parents[1] / "sim_config.json").read_text())


def netlist(clock_decl: str, clock_pin: str, extra_ports: str = "", extra_decl: str = "") -> str:
    return f"""module top ( y, {clock_decl.split()[-1].rstrip(';')}, a, {extra_ports}test_si, test_se, test_so );
  output y;
  {clock_decl}
  input a, test_si, test_se;
  {extra_decl}
  output test_so;
  wire n1, q;
  assign test_so = q;
  SDFHx1_ASAP7_75t_R r_reg ( .D(n1), .SI(test_si), .SE(test_se), .CLK({clock_pin}), .QN(q) );
  INVx1_ASAP7_75t_R U1 ( .A(a), .Y(n1) );
  AND2x2_ASAP7_75t_R U2 ( .A(q), .B(a), .Y(y) );
endmodule
"""


BUS = netlist("input [0:0] clk;", "clk[0]")
SCALAR = netlist("input clk;", "clk")
# Flops clocked from `strobe`; `clk` is declared but feeds nothing.
ODD = netlist("input strobe;", "strobe", extra_ports="clk, ", extra_decl="input clk;")


def model(text):
    m = prepare_netlist(text, GATES, DECL_RE, NAME_RE)
    assert isinstance(m, ScanModel)
    return m


@pytest.mark.parametrize("text, clock", [(BUS, "clk[0]"), (SCALAR, "clk"), (ODD, "strobe")])
def test_clock_is_the_port_driving_clk_pins(text, clock):
    _, clocks = scan_cells_from_netlist(text)
    assert clocks == [clock]


@pytest.mark.parametrize("text", [BUS, SCALAR])
def test_clock_never_reaches_the_model(text):
    m = model(text)
    assert set(m.input_nets) == {"a", "q"}
    assert set(m.output_nets) == {"y", "n1"}
    assert "clk" not in m.cut.netlist.split("endmodule")[0].split(";")[0]  # header
    assert "input [0:0] clk" not in m.cut.netlist


def test_unused_port_named_clk_is_an_ordinary_input():
    assert set(model(ODD).input_nets) == {"clk", "a", "q"}


def test_bus_clock_simulates():
    m = model(BUS)
    frame = fast_fault_sim({"a": 1, "q": 1}, {}, "sa0 a", m, GATES)
    assert "error" not in frame.columns
    assert frame.loc["y", "Good Machine"] == 1 and frame.loc["y", "Bad Machine"] == 0


def test_plan_drops_bus_clock():
    assert plan_for(BUS, ["clk[0]", "a", "q"]) == (["clk[0]"], [])
    assert plan_for(SCALAR, ["a", "q"]) == ([], [])


def test_plan_swaps_real_clock_for_unused_input():
    assert plan_for(ODD, ["strobe", "a", "q"]) == (["strobe"], ["clk"])


def test_plan_refuses_to_drop_a_real_input():
    with pytest.raises(ValueError, match="non-clock"):
        plan_for(SCALAR, ["a", "q", "b"])


def test_fixers_keep_format_and_values():
    vector = json.dumps({"strobe": "x", "a": 1, "q": 0})
    assert fix_vector(vector, ["strobe"], ["clk"]) == json.dumps({"a": 1, "q": 0, "clk": "x"})
    snap = json.dumps({"Good Machine": {"strobe": "x", "a": 1}, "Bad Machine": {"strobe": "x", "a": 0}},
                      separators=(",", ":"))
    fixed = json.loads(fix_snapshot(snap, ["strobe"], ["clk"]))
    assert fixed == {"Good Machine": {"clk": "x", "a": 1}, "Bad Machine": {"clk": "x", "a": 0}}
    with pytest.raises(ValueError):
        fix_vector('{"a":1}', [], [])  # not json.dumps form: refuse rather than reformat
