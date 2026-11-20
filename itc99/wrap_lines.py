#!/usr/bin/env python3
"""Wrap very long lines of cut-view netlists in place (TetraMAX reads at most 50,000
characters per line, error M18).

``scan_view.cut_view`` writes the module header and each declaration on one line. For
the large ITC'99 circuits (b17, b18, b19, b22) those lines run to 65k to 583k characters,
so TetraMAX's ``read_netlist`` fails. Only lines longer than ``--limit`` characters are
rewritten, by breaking after commas; Verilog ignores the line breaks, so the circuit is
unchanged. Files without such lines are left byte for byte as they are.

    python itc99/wrap_lines.py <cut_netlists>/shard_*/*.v
"""
from __future__ import annotations

import argparse
import sys
from pathlib import Path


def wrap(line: str, width: int = 2000) -> str:
    parts = line.split(", ")
    out, cur = [], parts[0]
    for p in parts[1:]:
        if len(cur) + 2 + len(p) > width:
            out.append(cur + ",")
            cur = "    " + p
        else:
            cur += ", " + p
    out.append(cur)
    return "\n".join(out)


def main() -> int:
    ap = argparse.ArgumentParser(description=__doc__.split("\n")[0])
    ap.add_argument("files", nargs="+", type=Path)
    ap.add_argument("--limit", type=int, default=40000)
    args = ap.parse_args()
    for f in args.files:
        text = f.read_text()
        lines = text.split("\n")
        if max(map(len, lines)) <= args.limit:
            continue
        new = "\n".join(wrap(l) if len(l) > args.limit else l for l in lines)
        if "".join(new.split()) != "".join(text.split()):
            raise ValueError(f"{f}: wrapping changed more than whitespace")
        f.write_text(new)
        print(f"{f.name}: longest line {max(map(len, lines))} -> {max(map(len, new.split(chr(10))))}")
    return 0


if __name__ == "__main__":
    sys.exit(main())
