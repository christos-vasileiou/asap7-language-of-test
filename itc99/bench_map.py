#!/usr/bin/env python3
"""Structure-preserving technology mapping of ISCAS'89-format ``.bench`` netlists to ASAP7.

User decision 2026-11-19: the ITC'99 and ISCAS'85 test circuits keep their published gate
level structure. Nothing is synthesized or optimized. Every gate becomes the ASAP7 cell of
the same function and the same number of inputs, at the drive strength the v5 training
netlists use most (``CELL``), and keeps its output net name. Two exceptions, both forced
by the library:

* gates with more than five inputs (28 in ISCAS'85: c432, c1908, c3540, c5315) become a
  two-level tree: inner AND (for AND, NAND) or OR (for OR, NOR) cells of at most five
  inputs, then the outer cell of the original function.
* ASAP7 flip-flops have only an inverted output, so a ``Q = DFF(D)`` becomes the scan flop
  ``SDFHx1 <Q>_reg (.D(D), .QN(<Q>_QN), ...)`` and ``INVxp33 (.A(<Q>_QN), .Y(Q))``. The
  flops form one mux-scan chain in the order of the bench file (test_si, test_se, test_so,
  as DC's chains in v5), and the clock port is ``clock``.

A net that is both an input and an output of the bench file (``_C`` versions, where a
registered output becomes a pseudo input) gets an output port ``<net>_PO`` driven by
``assign``. ``reference`` writes the same circuit with Verilog primitives (and plain
registers) for Formality.

    python itc99/bench_map.py <in.bench> --top b14 --out <dir> [--sequential]
"""
from __future__ import annotations

import argparse
import json
import re
import sys
from dataclasses import dataclass, field
from pathlib import Path

LIB = "_ASAP7_75t_R"
CELL = {("AND", 2): "AND2x2", ("AND", 3): "AND3x1", ("AND", 4): "AND4x1", ("AND", 5): "AND5x1",
        ("NAND", 2): "NAND2xp33", ("NAND", 3): "NAND3xp33", ("NAND", 4): "NAND4xp25", ("NAND", 5): "NAND5xp2",
        ("OR", 2): "OR2x2", ("OR", 3): "OR3x1", ("OR", 4): "OR4x1", ("OR", 5): "OR5x1",
        ("NOR", 2): "NOR2xp33", ("NOR", 3): "NOR3xp33", ("NOR", 4): "NOR4xp25", ("NOR", 5): "NOR5xp2",
        ("XOR", 2): "XOR2xp5", ("XNOR", 2): "XNOR2xp5", ("NOT", 1): "INVxp33", ("BUFF", 1): "BUFx2"}
PINS = "ABCDE"
PRIM = {"AND": "and", "NAND": "nand", "OR": "or", "NOR": "nor", "XOR": "xor", "XNOR": "xnor",
        "NOT": "not", "BUFF": "buf", "BUF": "buf"}
INNER = {"AND": "AND", "NAND": "AND", "OR": "OR", "NOR": "OR"}
SCAN_FLOP, Q_INV = "SDFHx1", "INVxp33"


@dataclass
class Bench:
    inputs: list = field(default_factory=list)
    outputs: list = field(default_factory=list)
    gates: list = field(default_factory=list)      # (out, function, [inputs])
    dffs: list = field(default_factory=list)       # (q, d)


def net(name: str) -> str:
    """ISCAS'85 nets are numbers; Verilog needs an identifier."""
    return name if re.match(r"^[A-Za-z_][A-Za-z0-9_$]*$", name) else f"N{name}"


def parse_bench(path: Path) -> Bench:
    b = Bench()
    for raw in path.read_text().splitlines():
        line = raw.split("#")[0].strip()
        if not line:
            continue
        if m := re.match(r"INPUT\(\s*(\S+?)\s*\)$", line):
            b.inputs.append(net(m.group(1)))
        elif m := re.match(r"OUTPUT\(\s*(\S+?)\s*\)$", line):
            b.outputs.append(net(m.group(1)))
        elif m := re.match(r"(\S+)\s*=\s*(\w+)\((.*)\)$", line):
            out, fn = net(m.group(1)), m.group(2).upper()
            args = [net(a.strip()) for a in m.group(3).split(",") if a.strip()]
            if fn == "DFF":
                b.dffs.append((out, args[0]))
            else:
                fn = "BUFF" if fn == "BUF" else fn
                if fn not in PRIM or not args:
                    raise ValueError(f"{path.name}: unsupported gate {line}")
                b.gates.append((out, fn, args))
        else:
            raise ValueError(f"{path.name}: unparsed line {line}")
    return b


def output_ports(b: Bench) -> list:
    """(port, net) per OUTPUT line. A net listed again, or one that is also an input, gets an
    alias port ``<net>_PO`` / ``<net>_PO<k>`` driven by ``assign``, so every port is kept."""
    seen, ports, ins = {}, [], set(b.inputs)
    for o in b.outputs:
        k = seen.get(o, 0)
        seen[o] = k + 1
        if k == 0 and o not in ins:
            ports.append((o, o))
        else:
            ports.append((f"{o}_PO" if k == 0 else f"{o}_PO{k}", o))
    return ports


def _cell(fn: str, out: str, args: list, inst: str) -> str:
    pins = ", ".join(f".{PINS[i]}({a})" for i, a in enumerate(args))
    return f"  {CELL[(fn, len(args))]}{LIB} {inst} ( {pins}, .Y({out}) );"


def map_gate(out: str, fn: str, args: list, k: int, extra_wires: list) -> list:
    """One bench gate as one ASAP7 cell, or a two-level tree above five inputs."""
    if (fn, len(args)) in CELL:
        return [_cell(fn, out, args, f"g{k}")]
    if fn not in INNER:
        raise ValueError(f"no ASAP7 cell for {fn} with {len(args)} inputs")
    chunks = [args[i:i + 5] for i in range(0, len(args), 5)]
    if len(chunks) > 5:
        raise ValueError(f"{fn} with {len(args)} inputs needs more than two levels")
    lines, mids = [], []
    for j, ch in enumerate(chunks):
        if len(ch) == 1:
            mids.append(ch[0])
            continue
        mid = f"{out}_t{j}"
        extra_wires.append(mid)
        lines.append(_cell(INNER[fn], mid, ch, f"g{k}_t{j}"))
        mids.append(mid)
    lines.append(_cell(fn, out, mids, f"g{k}"))
    return lines


def _wrap_list(names: list, width: int = 1500) -> str:
    out, cur = [], ""
    for n in names:
        if cur and len(cur) + len(n) + 2 > width:
            out.append(cur + ",")
            cur = "    " + n
        else:
            cur = f"{cur}, {n}" if cur else n
    out.append(cur)
    return "\n".join(out)


def mapped(b: Bench, top: str, sequential: bool) -> tuple[str, dict]:
    """ASAP7 netlist and (for sequential circuits) the scan cells in TetraMAX's convention."""
    in_set = set(b.inputs)
    oports = output_ports(b)
    out_ports = [p for p, _ in oports]
    aliases = [(p, n) for p, n in oports if p != n]
    in_ports = list(b.inputs)
    if sequential:
        in_ports += ["clock", "test_si", "test_se"]
        out_ports += ["test_so"]
    driven = {g[0] for g in b.gates} | {q for q, _ in b.dffs}
    wires, extra, body = [], [], []
    for k, (out, fn, args) in enumerate(b.gates):
        body += map_gate(out, fn, args, k, extra)
    cells = []
    if sequential:
        prev = "test_si"
        for k, (q, d) in enumerate(b.dffs):
            qn = f"{q}_QN"
            extra.append(qn)
            body.append(f"  {SCAN_FLOP}{LIB} {q}_reg ( .D({d}), .SE(test_se), .SI({prev}), .CLK(clock), .QN({qn}) );")
            body.append(f"  {Q_INV}{LIB} {q}_qinv ( .A({qn}), .Y({q}) );")
            cells.append({"chain": "chain0", "tmax_index": len(b.dffs) - 1 - k, "inv": "NI",
                          "instance": f"{q}_reg", "cell": f"{SCAN_FLOP}{LIB}", "D": d, "QN": qn, "SI": prev})
            prev = qn
        body.append(f"  assign test_so = {prev};")
    elif b.dffs:
        raise ValueError("flip-flops in a combinational bench file")
    for p, o in aliases:
        body.append(f"  assign {p} = {o};")
    outs_plain = {p for p, n in oports if p == n}
    wires = sorted((driven - outs_plain - in_set) | set(extra), key=str)
    lines = [f"module {top} ( {_wrap_list(in_ports + out_ports)} );",
             f"  input {_wrap_list(in_ports)};",
             f"  output {_wrap_list(out_ports)};"]
    if wires:
        lines.append(f"  wire {_wrap_list(wires)};")
    lines += body + ["endmodule", ""]
    n_cells = sum(1 for l in body if LIB in l)
    info = {"design_name": top, "total_cell_count": n_cells, "sequential_cell_count": len(b.dffs),
            "sdf_cell_count": len(b.dffs), "combinational_cell_count": n_cells - len(b.dffs),
            "clock_ports": ["clock"] if sequential else [], "scan_cells": sorted(cells, key=lambda c: c["tmax_index"]),
            "mapping": "bench-1to1-asap7-v1", "bench_gates": len(b.gates), "bench_dffs": len(b.dffs),
            "wide_gates_split": sum(1 for _, fn, a in b.gates if (fn, len(a)) not in CELL),
            "po_aliases": len(aliases)}
    return "\n".join(lines), info


def reference(b: Bench, top: str, sequential: bool) -> str:
    """The same circuit in Verilog primitives and plain registers, for Formality. The register
    is the Q net itself, so Formality names it ``<Q>_reg``, the instance name of the mapped flop,
    and the scan path is described too (see below), so Formality checks both modes."""
    oports = output_ports(b)
    in_set = set(b.inputs)
    in_ports = list(b.inputs) + (["clock", "test_si", "test_se"] if sequential else [])
    out_ports = [p for p, _ in oports] + (["test_so"] if sequential else [])
    regs = {q for q, _ in b.dffs}
    driven = {g[0] for g in b.gates} | regs
    outs_plain = {p for p, n in oports if p == n}
    lines = [f"module {top} ( {_wrap_list(in_ports + out_ports)} );",
             f"  input {_wrap_list(in_ports)};", f"  output {_wrap_list(out_ports)};"]
    wires = sorted(driven - outs_plain - in_set - regs)
    if wires:
        lines.append(f"  wire {_wrap_list(wires)};")
    if regs:
        lines.append(f"  reg {_wrap_list(sorted(regs))};")
    for k, (out, fn, args) in enumerate(b.gates):
        lines.append(f"  {PRIM[fn]} g{k} ({out}, {', '.join(args)});")
    # Each register loads its D input, or in shift mode (test_se) the previous stage of the
    # chain. The mapped scan flops shift their QN, the inverted state, so stage k loads the
    # inverse of stage k-1. With the scan path in both designs every state can be loaded,
    # which is the full-scan assumption, and Formality finds no constant registers.
    prev = "test_si"
    for q, d in b.dffs:
        lines.append(f"  always @(posedge clock) {q} <= test_se ? {prev} : {d};")
        prev = f"~{q}"
    if sequential:
        lines.append(f"  assign test_so = {prev};" if b.dffs else "  assign test_so = test_si;")
    for p, o in oports:
        if p != o:
            lines.append(f"  assign {p} = {o};")
    lines += ["endmodule", ""]
    return "\n".join(lines)


def main() -> int:
    ap = argparse.ArgumentParser(description=__doc__.split("\n")[0])
    ap.add_argument("bench", type=Path)
    ap.add_argument("--top", required=True)
    ap.add_argument("--out", required=True, type=Path, help="writes <top>.v, design.v (reference), <top>_info.json")
    ap.add_argument("--sequential", action="store_true")
    args = ap.parse_args()
    b = parse_bench(args.bench)
    text, info = mapped(b, args.top, args.sequential)
    args.out.mkdir(parents=True, exist_ok=True)
    (args.out / "results").mkdir(exist_ok=True)
    (args.out / "results" / f"{args.top}.v").write_text(text)
    (args.out / "design.v").write_text(reference(b, args.top, args.sequential))
    (args.out / "top.txt").write_text(args.top + "\n")
    if args.sequential:
        # The ASAP7 scan flop stores its inverted state (QN), the reference register the state,
        # so Formality pairs every flop with its reference register as inverted.
        (args.out / "fm_match.tcl").write_text("".join(
            f"set_user_match -inverted r:/WORK/{args.top}/{c['instance']} i:/WORK/{args.top}/{c['instance']}\n"
            for c in info["scan_cells"]))
    info["source"] = str(args.bench)
    (args.out / "results" / f"{args.top}_info.json").write_text(json.dumps(info, indent=2))
    print(json.dumps({k: info[k] for k in ("design_name", "total_cell_count", "bench_gates", "bench_dffs",
                                            "wide_gates_split", "po_aliases")}))
    return 0


if __name__ == "__main__":
    sys.exit(main())
