#!/usr/bin/env python3
"""Select the full-scan sequential circuits for dataset v5 and stage them.

Input:
  --syn-out     syn.py SYN_SCAN=1 output root (work_*/example_*/{results,tmax})
  --chain-report  one ``RES <work_N/example_X> <top> rc= cells= seq= chain= cov= ...`` line
                  per design (the TetraMAX chain check)
Output (--out):
  circuits/<example_id>_<top>/{<top>.v, <top>.spf, info.json}
  manifest.jsonl  one line per kept circuit
  rejects.jsonl   one line per dropped design, with the reason

Keep rule (user decisions 2026-11-09/10):
  * TetraMAX ran (rc=0) and its scan chain holds every sequential cell (full scan)
  * total cells <= --max-cells, sequential cells <= --max-flops
  * exactly one clock port
  * first occurrence of each normalized netlist (comments and the DC header removed,
    whitespace collapsed); later copies are rejected as duplicates

info.json adds ``scan_cells``: one entry per flop, in TetraMAX order (index 0 is next to
test_so), with instance, cell type, D / QN / SI nets and TetraMAX's inversion flag. Shift
order from test_si is the reverse. Answers name a flop by its QN net, responses by its
D net (user decision 2026-11-10).
"""

from __future__ import annotations

import argparse
import hashlib
import json
import re
import shutil
import sys
from pathlib import Path

CELL_RE = re.compile(r"^\s*([A-Za-z_]\w*)\s+(\\\S+|[A-Za-z_][\w$\[\]]*)\s*\((.*?)\)\s*;", re.S | re.M)
PIN_RE = re.compile(r"\.(\w+)\s*\(\s*([^()]*?)\s*\)")
SCAN_ROW_RE = re.compile(
    r"^\s*(chain\d+)\s+(\d+)\s+MASTER\s+([IN]{2})\s+\d+\s+(\S+)\s+\((\S+)\)\s*$", re.M
)
SEQ_PREFIXES = ("SDF", "DFF", "DHL", "DLL")


def normalize_netlist(text: str) -> str:
    text = re.sub(r"/\*.*?\*/", " ", text, flags=re.S)
    text = re.sub(r"//[^\n]*", " ", text)
    return " ".join(text.split())


def parse_cells(netlist: str) -> dict[str, dict]:
    body = re.sub(r"/\*.*?\*/", " ", netlist, flags=re.S)
    body = re.sub(r"//[^\n]*", " ", body)
    cells: dict[str, dict] = {}
    for ref, inst, conns in CELL_RE.findall(body):
        if ref in ("module", "input", "output", "wire", "assign", "inout"):
            continue
        pins = {p: n.strip() for p, n in PIN_RE.findall(conns)}
        if pins:
            cells[inst] = {"ref": ref, "pins": pins}
    return cells


def parse_scan_cells(tmax_log: str) -> list[dict]:
    rows = []
    for chain, idx, inv, inst, ref in SCAN_ROW_RE.findall(tmax_log):
        rows.append({"chain": chain, "tmax_index": int(idx), "inv": inv, "instance": inst, "cell": ref})
    return rows


def parse_res(line: str) -> tuple[str, str, dict] | None:
    parts = line.split()
    if len(parts) < 4 or parts[0] != "RES":
        return None
    kv = dict(p.split("=", 1) for p in parts[3:] if "=" in p)
    return parts[1], parts[2], kv


def main() -> int:
    ap = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    ap.add_argument("--syn-out", required=True, type=Path)
    ap.add_argument("--chain-report", required=True, type=Path)
    ap.add_argument("--out", required=True, type=Path)
    ap.add_argument("--max-cells", type=int, default=300)
    ap.add_argument("--max-flops", type=int, default=32)
    args = ap.parse_args()

    out_c = args.out / "circuits"
    out_c.mkdir(parents=True, exist_ok=True)
    seen: dict[str, str] = {}
    kept, rejects = [], []

    rows = [r for r in map(parse_res, args.chain_report.read_text().splitlines()) if r]
    rows.sort(key=lambda r: int(r[0].split("example_")[1]))  # first occurrence = lowest FreeSet id
    for rel, top, kv in rows:
        ex_id = int(rel.split("example_")[1])
        d = args.syn_out / rel
        rec = {"example_id": ex_id, "design": top, "src": str(d)}

        def reject(reason: str, **extra) -> None:
            rejects.append({**rec, "reason": reason, **extra})

        seq, chain, cells = int(kv.get("seq", 0)), int(kv.get("chain", 0)), int(kv.get("cells", 0))
        if kv.get("rc") != "0":
            reject("tmax_error"); continue
        if seq == 0 or chain != seq:
            reject("not_full_scan", seq=seq, chain=chain); continue
        if cells > args.max_cells or seq > args.max_flops:
            reject("over_cap", cells=cells, seq=seq); continue

        info = json.loads((d / "results" / f"{top}_info.json").read_text())
        if info.get("verification_result") != "succeed":
            reject("not_verified"); continue
        if len(info.get("clock_ports") or []) != 1:
            reject("clock_count", clocks=info.get("clock_ports")); continue

        netlist = (d / "results" / f"{top}.v").read_text()
        digest = hashlib.sha256(normalize_netlist(netlist).encode()).hexdigest()
        if digest in seen:
            reject("duplicate_netlist", duplicate_of=seen[digest]); continue

        scan = parse_scan_cells((d / "tmax" / "tmax.log").read_text())
        net_cells = parse_cells(netlist)
        seq_insts = {i for i, c in net_cells.items() if c["ref"].startswith(SEQ_PREFIXES)}
        if len(scan) != seq or {s["instance"] for s in scan} != seq_insts:
            reject("scan_report_mismatch", scan_rows=len(scan), seq_insts=len(seq_insts)); continue
        bad = None
        for s in scan:
            pins = net_cells[s["instance"]]["pins"]
            if not pins.get("D") or not pins.get("QN"):
                bad = s["instance"]; break
            s.update({"D": pins["D"], "QN": pins["QN"], "SI": pins.get("SI")})
        if bad:
            reject("flop_pin_unconnected", instance=bad); continue

        name = f"{ex_id:06d}_{top}"
        dst = out_c / name
        dst.mkdir(exist_ok=True)
        shutil.copy2(d / "results" / f"{top}.v", dst / f"{top}.v")
        shutil.copy2(d / "results" / f"{top}.spf", dst / f"{top}.spf")
        info.update({
            "example_id": ex_id,
            "circuit_kind": "sequential",
            "netlist_sha256_normalized": digest,
            "tmax_test_coverage": float(kv["cov"]) if kv.get("cov", "NA") != "NA" else None,
            "scan_cells": sorted(scan, key=lambda s: s["tmax_index"]),
        })
        (dst / "info.json").write_text(json.dumps(info, indent=2))
        seen[digest] = name
        kept.append({"circuit": name, "example_id": ex_id, "design": top, "cells": cells,
                     "flops": seq, "coverage": info["tmax_test_coverage"], "sha256_normalized": digest})

    with open(args.out / "manifest.jsonl", "w") as f:
        f.writelines(json.dumps(k) + "\n" for k in kept)
    with open(args.out / "rejects.jsonl", "w") as f:
        f.writelines(json.dumps(r) + "\n" for r in rejects)
    reasons: dict[str, int] = {}
    for r in rejects:
        reasons[r["reason"]] = reasons.get(r["reason"], 0) + 1
    print(json.dumps({"checked": len(rows), "kept": len(kept), "rejected": reasons}, indent=1))
    return 0


if __name__ == "__main__":
    sys.exit(main())
