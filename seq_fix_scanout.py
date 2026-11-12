#!/usr/bin/env python3
"""Give the last scan cell a private QN net where DC named it ``test_so``.

DC connects the scan-out port straight to the last chain cell's QN. When that QN also
feeds functional logic, the net takes the port's name, so the logic reads ``test_so``
and an answer would have to set ``test_so`` to load an ordinary state bit. The user
decided (2026-11-10) to rename the net and buffer the port:

    SDFHx1 state_reg ( ... .QN(test_so) );  NAND2 U35 ( .A(test_so), ... );
 -> SDFHx1 state_reg ( ... .QN(state_reg_QN) );  NAND2 U35 ( .A(state_reg_QN), ... );
    wire state_reg_QN;  assign test_so = state_reg_QN;

The port list and the SPF are unchanged (the SPF names only ports). info.json's
scan_cells QN entry is updated and ``scanout_renamed`` records the change. Changed
circuits must be re-verified (Formality) and re-checked (TetraMAX); their names are
written to --changed.

Usage: seq_fix_scanout.py <v5_seq dir> --changed <file>
"""

from __future__ import annotations

import argparse
import json
import re
import sys
from pathlib import Path

PIN_USE = re.compile(r"(\.\w+\s*\(\s*)test_so(\s*\))")


def fix_circuit(cdir: Path) -> str | None:
    info_p = cdir / "info.json"
    info = json.loads(info_p.read_text())
    if info.get("scanout_renamed"):
        return None
    cells = [s for s in info["scan_cells"] if s["QN"] == "test_so"]
    if not cells:
        return None
    if len(cells) != 1:
        raise ValueError(f"{cdir.name}: {len(cells)} cells drive test_so")
    cell = cells[0]
    top = info["design_name"]
    v_p = cdir / f"{top}.v"
    text = v_p.read_text()
    new = re.sub(r"[^\w]", "_", cell["instance"]) + "_QN"
    if re.search(rf"\b{re.escape(new)}\b", text):
        raise ValueError(f"{cdir.name}: name {new} already used")
    text, n = PIN_USE.subn(rf"\g<1>{new}\g<2>", text)
    if n < 2:  # the QN pin itself plus at least one functional reader
        raise ValueError(f"{cdir.name}: expected >=2 pin uses of test_so, found {n}")
    if re.search(r"\bassign\b[^;]*\btest_so\b", text):
        raise ValueError(f"{cdir.name}: test_so already used in an assign")
    end = text.rindex("endmodule")
    text = text[:end] + f"  wire {new};\n  assign test_so = {new};\n" + text[end:]
    v_p.write_text(text)
    cell["QN"] = new
    for s in info["scan_cells"]:  # the next cell's SI (if any) read test_so too
        if s.get("SI") == "test_so":
            s["SI"] = new
    info["scanout_renamed"] = {"instance": cell["instance"], "qn_net": new, "pin_uses": n}
    info["verification_result"] = "pending_rerun"
    info_p.write_text(json.dumps(info, indent=2))
    return cdir.name


def main() -> int:
    ap = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    ap.add_argument("v5_seq", type=Path)
    ap.add_argument("--changed", required=True, type=Path)
    args = ap.parse_args()
    changed = [c for c in (fix_circuit(d) for d in sorted((args.v5_seq / "circuits").iterdir())) if c]
    args.changed.write_text("".join(c + "\n" for c in changed))
    print(f"renamed test_so in {len(changed)} circuits")
    return 0


if __name__ == "__main__":
    sys.exit(main())
