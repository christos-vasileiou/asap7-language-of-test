#!/usr/bin/env python3
"""Stage the synthesized ISCAS'85 circuits as a build directory for the ITC'99 row tools.

Input: the synthesis root copied from juno (``work_0/example_98NNNN/results/<top>.v`` and
``<top>_info.json``, from ``itc99/iscas85_syn_one.sh``). Kept: circuits whose Formality
verdict is ``succeed`` and that have no sequential cell. For each, the netlist (from
``module`` on, DC's header comment removed, lines over 40,000 characters wrapped for
TetraMAX) goes to ``<build>/cut_netlists/shard_00/c<id>_<top>.v`` and one line to
``<build>/seq_source.jsonl`` with ``circuit_kind`` combinational. ``dataset_v5.py csv``,
``tmax.py`` and ``itc99/build_rows.py`` then run on it unchanged.

``in_v5_train`` marks circuits whose module name appears among the v5 training circuits
(c17 and c432 do, with the same port counts), so the report can set them apart.

    python itc99/iscas85_stage.py --syn <root> --build <build> --v5-train <circuits_train.jsonl>
"""
from __future__ import annotations

import argparse
import json
import sys
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent))
from wrap_lines import wrap  # noqa: E402


def main() -> int:
    ap = argparse.ArgumentParser(description=__doc__.split("\n")[0])
    ap.add_argument("--syn", required=True, type=Path)
    ap.add_argument("--build", required=True, type=Path)
    ap.add_argument("--v5-train", type=Path)
    args = ap.parse_args()
    train_names = set()
    if args.v5_train:
        train_names = {json.loads(l).get("module_name") for l in args.v5_train.open()}
    out = args.build / "cut_netlists" / "shard_00"
    out.mkdir(parents=True, exist_ok=True)
    rows, rejected = [], []
    for d in sorted((args.syn / "work_0").glob("example_*")):
        top = (d / "top.txt").read_text().strip()
        info_p = d / "results" / f"{top}_info.json"
        if not info_p.exists():
            rejected.append({"design": top, "reason": "no netlist"})
            continue
        info = json.loads(info_p.read_text())
        if info.get("verification_result") != "succeed":
            rejected.append({"design": top, "reason": "not_verified"})
            continue
        if int(info.get("sequential_cell_count") or 0):
            rejected.append({"design": top, "reason": "sequential"})
            continue
        ex = int(d.name.split("_")[1])
        name = f"c{ex:06d}_{top}"
        text = (d / "results" / f"{top}.v").read_text()
        text = text[text.index("module"):]
        text = "\n".join(wrap(l) if len(l) > 40000 else l for l in text.split("\n"))
        (out / f"{name}.v").write_text(text)
        rows.append({"module_name": name, "circuit_dir": str(d), "example_id": ex, "design": top,
                     "num_instances": int(info["total_cell_count"]), "flops": 0, "circuit_kind": "combinational",
                     "ppi": {}, "ppo": {}, "tied": [], "in_v5_train": top in train_names})
    (args.build / "seq_source.jsonl").write_text("".join(json.dumps(r) + "\n" for r in rows))
    (args.build / "rejects.jsonl").write_text("".join(json.dumps(r) + "\n" for r in rejected))
    print(json.dumps({"kept": len(rows), "rejected": rejected,
                      "in_v5_train": [r["design"] for r in rows if r["in_v5_train"]]}))
    return 0


if __name__ == "__main__":
    sys.exit(main())
