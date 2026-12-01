#!/usr/bin/env python3
"""Stage the structure-preserving mapped ITC'99 scan netlists (``itc99/bench_map.py
--sequential``) as a v5_seq directory, so ``dataset_v5.py prepare`` (cut views) and the rest
of the v5 sequential row path run unchanged.

Writes ``<out>/circuits/<id>_<top>/{<top>.v, info.json}`` and ``<out>/manifest.jsonl`` for every
circuit whose Formality verdict is ``succeed``. ``info.json`` already holds the scan cells in
TetraMAX's convention (index 0 next to test_so), written by the mapper from the chain it built.

    python itc99/mapped_seq_stage.py --mapped <dir with work_0/example_*> --out <v5_seq dir>
"""
from __future__ import annotations

import argparse
import json
import shutil
import sys
from pathlib import Path


def main() -> int:
    ap = argparse.ArgumentParser(description=__doc__.split("\n")[0])
    ap.add_argument("--mapped", required=True, type=Path)
    ap.add_argument("--out", required=True, type=Path)
    args = ap.parse_args()
    (args.out / "circuits").mkdir(parents=True, exist_ok=True)
    kept, rejects = [], []
    for d in sorted((args.mapped / "work_0").glob("example_*")):
        top = (d / "top.txt").read_text().strip()
        info = json.loads((d / "results" / f"{top}_info.json").read_text())
        ex = int(d.name.split("_")[1])
        if info.get("verification_result") != "succeed":
            rejects.append({"example_id": ex, "design": top, "reason": "not_verified"})
            continue
        if not info.get("scan_cells"):
            rejects.append({"example_id": ex, "design": top, "reason": "no scan cells"})
            continue
        name = f"{ex:06d}_{top}"
        dst = args.out / "circuits" / name
        dst.mkdir(exist_ok=True)
        shutil.copy2(d / "results" / f"{top}.v", dst / f"{top}.v")
        info.update({"example_id": ex, "circuit_kind": "sequential"})
        (dst / "info.json").write_text(json.dumps(info, indent=2))
        kept.append({"circuit": name, "example_id": ex, "design": top, "cells": info["total_cell_count"],
                     "flops": info["sequential_cell_count"]})
    (args.out / "manifest.jsonl").write_text("".join(json.dumps(k) + "\n" for k in kept))
    (args.out / "rejects.jsonl").write_text("".join(json.dumps(r) + "\n" for r in rejects))
    print(json.dumps({"kept": len(kept), "rejected": rejects}))
    return 0


if __name__ == "__main__":
    sys.exit(main())
