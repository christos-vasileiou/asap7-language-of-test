"""Combinational version of a scan circuit's cut view, without the cut's synthetic buffers.

``scan_view.cut_view`` turns every scan flop into a pseudo input ``v5_ppi_k`` that drives
the flop's QN net through a ``BUFx2``, and a pseudo output ``v5_ppo_k`` driven through a
``BUFx2`` from the flop's D net. TetraMAX and the fast simulator treat those buffers as
the identity, but the graph models have almost never seen a buffer: across the 4,782 v5
training circuits there is one ``BUFx2`` cell, against 35,106 inverters. On the ITC'99
pilot the models read the synthetic buffers as inverters (state-input value accuracy
0.29 to 0.32 against 0.66 to 0.70 for the same flops in the scan view).

The combinational version is therefore the cut without those buffers, which is also what
ITC'99's own ``_C`` netlists are (flip-flops replaced by input and output pairs):

* every use of a flop's QN net becomes a use of its pseudo input, so the input port drives
  the logic directly. Where the QN net is also a primary output, ``assign <po> = v5_ppi_k``
  keeps that output (assign statements are common in the training netlists).
* every pseudo output becomes ``assign v5_ppo_k = <D net>``.

A pseudo input drives only its buffer in the cut, so a fault on the QN net is the same
fault as one on the pseudo input stem. ``rename`` maps the QN nets to their pseudo inputs
so faults and labels can be carried over.
"""
from __future__ import annotations

import re
import sys
from dataclasses import dataclass, field
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))
from scan_view import BUF, PPI, PPO, SYNTH_PREFIX  # noqa: E402


@dataclass
class CombView:
    netlist: str
    rename: dict = field(default_factory=dict)      # QN net -> pseudo input port
    removed: set = field(default_factory=set)       # synthetic buffer instances


def _token(name: str) -> str:
    """Regex for one net name as a whole token (bus bits included)."""
    return rf"(?<![\w$\\\[]){re.escape(name)}(?![\w$\[])"


def comb_view(cut_netlist: str, ppi: dict, ppo: dict, outputs) -> CombView:
    """``ppi`` maps pseudo input to QN net, ``ppo`` pseudo output to D net, ``outputs`` are
    the cut view's primary outputs."""
    text = cut_netlist
    removed = set()
    for k in range(len(ppi)):
        for kind in ("ppi", "ppo"):
            inst = f"{SYNTH_PREFIX}{kind}_buf_{k}"
            pattern = rf"\n\s*{re.escape(BUF)}\s+{re.escape(inst)}\s*\([^;]*\);"
            text, n = re.subn(pattern, "", text)
            if n != 1:
                raise ValueError(f"expected one synthetic buffer {inst}, found {n}")
            removed.add(inst)
    rename = {qn: p for p, qn in ppi.items()}
    if len(rename) != len(ppi):
        raise ValueError("two flops share a QN net")
    body_start = text.index(";") + 1               # after the module header
    head, body = text[:body_start], text[body_start:]
    out_lines, extra = [], []
    for stmt in re.split(r"(?<=;)", body):
        stripped = stmt.strip()
        if not stripped or stripped == "endmodule":
            out_lines.append(stmt)
            continue
        if re.match(r"(input|output|inout|wire|reg)\b", stripped):
            out_lines.append(stmt)               # declarations keep every name
            continue
        if stripped.startswith("assign"):
            lhs, rhs = stmt.split("=", 1)
            for qn, p in rename.items():
                rhs = re.sub(_token(qn), p, rhs)
            out_lines.append(lhs + "=" + rhs)
            continue
        # A cell: rename the nets inside its pin connections.
        def pin(match):
            net = match.group(2).strip()
            return f"{match.group(1)}{rename.get(net, net)}{match.group(3)}"
        out_lines.append(re.sub(r"(\.\w+\s*\(\s*)([^()]*?)(\s*\))", pin, stmt))
    outputs = set(outputs)
    for qn, p in rename.items():
        if qn in outputs:
            extra.append(f"  assign {qn} = {p};")
    for p, d in ppo.items():
        extra.append(f"  assign {p} = {rename.get(d, d)};")
    body = "".join(out_lines)
    end = body.rindex("endmodule")
    body = body[:end].rstrip() + "\n" + "\n".join(extra) + "\nendmodule\n"
    netlist = head + body
    for inst in removed:
        if inst in netlist:
            raise ValueError(f"{inst} still in the netlist")
    if not netlist.startswith("module"):
        raise ValueError("cut netlist must start at module")
    return CombView(netlist=netlist, rename=rename, removed=removed)


def rename_fault(fault: str, rename: dict) -> str:
    stuck, net = fault.split(None, 1)
    return f"{stuck} {rename.get(net.strip(), net.strip())}"


def rename_list(text, rename: dict, removed: set) -> str:
    """A comma list of nets, gates or faults with QN nets renamed and synthetic buffers dropped."""
    items = []
    for item in (x.strip() for x in str(text or "").split(",")):
        if not item or item in removed:
            continue
        parts = item.split(None, 1)
        if len(parts) == 2 and parts[0] in ("sa0", "sa1"):
            items.append(rename_fault(item, rename))
        else:
            items.append(rename.get(item, item))
    return ", ".join(items)
