#!/usr/bin/env python3
"""Stage the ITC'99 RT-level VHDL for the v5 full-scan synthesis flow.

Source: the PoliTo I99T benchmarks (https://github.com/squillero/itc99-poli, EUPL 1.2;
Corno, Sonza Reorda, Squillero, "RT-level ITC'99 benchmarks and first ATPG results",
IEEE Design & Test of Computers 17(3), 2000). Each benchmark is one ``bNN.vhd``.

Every ITC'99 process has the form ``if reset='1' then <init> elsif clock'event and
clock='1' then <next state> end if``, an asynchronous reset. ASAP7 has no scan flop with
an asynchronous reset, so DC would map these registers to non-scan DFFASRHQN cells and
the circuit would not be full scan. The reset test becomes ``if false then``, which removes
the asynchronous branch and leaves plain clocked registers. This matches the standard
gate-level ITC'99 netlists (``bNN.bench``), which have no reset input either (the
benchmark's own ``add_reset.pl`` exists to add one). The ``reset`` port stays in the entity,
unused. Nothing else in the RTL changes.

Output layout mirrors syn.py's (``work_0/example_<id>/design.vhd``) so the v5 chain check
(``tmax_one.sh``) and ``seq_select.py`` read it unchanged. Example ids are 990000 + the
benchmark number (b14 is 990014), far above the FreeSet ids.

    python itc99/prepare_rtl.py --src ../data/itc99/src/i99t --out <syn_root> b01 b14
"""
from __future__ import annotations

import argparse
import json
import re
import sys
from pathlib import Path

RESET_IF = re.compile(r"\bif\s*\(?\s*reset\s*=\s*'1'\s*\)?\s*then\b", re.I)
CLOCK_ELSIF = re.compile(r"\belsif\s+clock\s*'\s*event\s+and\s+clock\s*=\s*'1'\s+then\b", re.I)
EXAMPLE_BASE = 990000


def example_id(bench: str) -> int:
    return EXAMPLE_BASE + int(bench.lstrip("bB"))


def disable_async_reset(text: str) -> tuple[str, int]:
    """Replace every asynchronous reset test. Refuses a file whose reset tests and
    clock-edge ``elsif`` branches do not pair one to one."""
    resets, edges = len(RESET_IF.findall(text)), len(CLOCK_ELSIF.findall(text))
    if resets == 0 or resets != edges:
        raise ValueError(f"{resets} reset tests against {edges} clock-edge elsif branches")
    out, n = RESET_IF.subn("if false then", text)
    if re.search(r"\breset\s*=", out, re.I):
        raise ValueError("reset is still read after the rewrite")
    return out, n


def main() -> int:
    ap = argparse.ArgumentParser(description=__doc__.split("\n")[0])
    ap.add_argument("--src", required=True, type=Path, help="i99t directory of the PoliTo repository")
    ap.add_argument("--out", required=True, type=Path, help="synthesis root (work_0/example_<id>/ inside)")
    ap.add_argument("benches", nargs="+")
    args = ap.parse_args()
    manifest = []
    for bench in args.benches:
        vhd = args.src / bench / f"{bench}.vhd"
        text, n = disable_async_reset(vhd.read_text())
        d = args.out / "work_0" / f"example_{example_id(bench):06d}"
        d.mkdir(parents=True, exist_ok=True)
        (d / "design.vhd").write_text(text)
        (d / "top.txt").write_text(bench + "\n")
        manifest.append({"bench": bench, "example_id": example_id(bench), "dir": str(d), "reset_tests": n})
        print(f"{bench}: {n} reset tests disabled -> {d}")
    with open(args.out / "itc99_rtl.jsonl", "a") as f:
        f.writelines(json.dumps(m) + "\n" for m in manifest)
    return 0


if __name__ == "__main__":
    sys.exit(main())
