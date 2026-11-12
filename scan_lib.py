#!/usr/bin/env python3
"""Add Liberty ``test_cell`` groups to the ASAP7 scan flops so DFT Compiler can use them.

The ASAP7 SEQ libraries ship SDFH*/SDFL* mux-scan flops, but without ``test_cell``
groups. Design Compiler therefore sees them as ordinary flops with an odd next-state
function, and ``compile_ultra -scan`` / ``insert_dft`` cannot build scan chains.

For each SDF[HL]x* cell this inserts the non-scan (mission-mode) view::

    test_cell () {
      pin (D)   { direction : input; }
      pin (SI)  { direction : input; signal_type : test_scan_in; }
      pin (SE)  { direction : input; signal_type : test_scan_enable; }
      pin (CLK) { direction : input; }
      ff (IQ,IQN) { clocked_on : "<same as the cell>"; next_state : "D"; }
      pin (QN)  { direction : output; function : "IQN"; signal_type : test_scan_out_inverted; }
    }

The cell's own functional ff is ``IQN = SE ? !SI : !D`` with ``QN = IQN``, so in
mission mode QN is the inverted D, and in shift mode QN carries the inverted SI.

Usage::

    python scan_lib.py patch  <in.lib> <out.lib>        # writes the patched Liberty text
    python scan_lib.py lc_tcl <out.lib> <out.db>        # prints an lc_shell script

The patched library keeps its library name, so the .db is a drop-in replacement in
``DBS`` (syn.py ``SCAN_SEQ_DB`` override).
"""

from __future__ import annotations

import re
import sys
from pathlib import Path

SCAN_CELL_RE = re.compile(r"^(\s*)cell\s*\(\s*(SDF[HL]x\w+)\s*\)\s*\{\s*$")
ANY_CELL_RE = re.compile(r"^\s*cell\s*\(")
CLOCKED_ON_RE = re.compile(r'clocked_on\s*:\s*"([^"]+)"')


def _test_cell(indent: str, clocked_on: str) -> list[str]:
    i1, i2, i3 = indent + "  ", indent + "    ", indent + "      "
    return [
        f"{i1}test_cell () {{\n",
        f"{i2}pin (D) {{\n{i3}direction : input;\n{i2}}}\n",
        f"{i2}pin (SI) {{\n{i3}direction : input;\n{i3}signal_type : test_scan_in;\n{i2}}}\n",
        f"{i2}pin (SE) {{\n{i3}direction : input;\n{i3}signal_type : test_scan_enable;\n{i2}}}\n",
        f"{i2}pin (CLK) {{\n{i3}direction : input;\n{i2}}}\n",
        f'{i2}ff (IQ,IQN) {{\n{i3}clocked_on : "{clocked_on}";\n{i3}next_state : "D";\n{i2}}}\n',
        f'{i2}pin (QN) {{\n{i3}direction : output;\n{i3}function : "IQN";\n'
        f"{i3}signal_type : test_scan_out_inverted;\n{i2}}}\n",
        f"{i1}}}\n",
    ]


NEXTSTATE_TYPES = {"D": "data", "SI": "scan_in", "SE": "scan_enable"}


def _add_nextstate_types(body: list[str], indent: str) -> list[str]:
    """Add ``nextstate_type`` to the cell's own D/SI/SE pins (Library Compiler wants it
    on scan cells, otherwise it warns 'cell is missing the nextstate_type attribute')."""
    pin_re = re.compile(rf"^{re.escape(indent)}  pin\s*\(\s*(\w+)\s*\)\s*\{{\s*$")
    out: list[str] = []
    for k, line in enumerate(body):
        out.append(line)
        m = pin_re.match(line)
        if m and m.group(1) in NEXTSTATE_TYPES:
            nxt = body[k + 1] if k + 1 < len(body) else ""
            if "nextstate_type" not in nxt:
                out.append(f"{indent}    nextstate_type : {NEXTSTATE_TYPES[m.group(1)]};\n")
    return out


def patch_lines(lines: list[str]) -> tuple[list[str], list[str]]:
    """Return (patched lines, names of patched cells).

    A cell block is closed by the line holding only ``}`` at the cell's own indent.
    The test_cell group goes just before that line.
    """
    out: list[str] = []
    patched: list[str] = []
    i = 0
    n = len(lines)
    while i < n:
        m = SCAN_CELL_RE.match(lines[i])
        if not m:
            out.append(lines[i])
            i += 1
            continue
        indent, name = m.group(1), m.group(2)
        close_re = re.compile(rf"^{re.escape(indent)}\}}\s*$")
        j = i + 1
        clocked_on = None
        has_test_cell = False
        while j < n and not close_re.match(lines[j]):
            if ANY_CELL_RE.match(lines[j]):
                raise ValueError(f"{name}: next cell starts before the block closes (line {j + 1})")
            if "test_cell" in lines[j]:
                has_test_cell = True
            cm = CLOCKED_ON_RE.search(lines[j])
            if cm and clocked_on is None:
                clocked_on = cm.group(1)
            j += 1
        if j >= n:
            raise ValueError(f"{name}: unterminated cell block")
        if clocked_on is None:
            raise ValueError(f"{name}: no ff clocked_on found")
        body = lines[i:j]
        if not has_test_cell:
            body = _add_nextstate_types(body, indent)
        out.extend(body)
        if not has_test_cell:
            out.extend(_test_cell(indent, clocked_on))
            patched.append(name)
        out.append(lines[j])
        i = j + 1
    return out, patched


def library_name(text: str) -> str:
    m = re.search(r"^\s*library\s*\(\s*([^)\s]+)\s*\)", text, re.M)
    if not m:
        raise ValueError("no library ( ... ) header")
    return m.group(1)


def lc_tcl(lib_path: Path, db_path: Path) -> str:
    name = library_name(lib_path.read_text())
    return (
        f"read_lib {lib_path}\n"
        f"write_lib {name} -format db -output {db_path}\n"
        "quit\n"
    )


def main(argv: list[str]) -> int:
    if len(argv) == 3 and argv[0] == "patch":
        src, dst = Path(argv[1]), Path(argv[2])
        lines = src.read_text().splitlines(keepends=True)
        out, patched = patch_lines(lines)
        if not patched:
            print("no SDF[HL] cell needed patching", file=sys.stderr)
            return 1
        dst.write_text("".join(out))
        print(f"patched {len(patched)} cells: {' '.join(patched)}")
        return 0
    if len(argv) == 3 and argv[0] == "lc_tcl":
        sys.stdout.write(lc_tcl(Path(argv[1]), Path(argv[2])))
        return 0
    print(__doc__, file=sys.stderr)
    return 2


if __name__ == "__main__":
    raise SystemExit(main(sys.argv[1:]))
