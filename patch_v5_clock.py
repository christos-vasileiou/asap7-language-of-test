#!/usr/bin/env python3
"""Align v5 sequential rows with the runtime scan model's input names (patch clock-keys-v1).

The build named each circuit's clock from its DC ``create_clock`` port (info.json
``clock_ports``). Two cases disagree with the clock that actually drives the flops
(the SPF ``ScanMasterClock``, which ``scan_view.scan_cells_from_netlist`` reads from
the CLK pins):

* a one-bit bus clock (``input [0:0] clk``, ``.CLK(clk[0])``): the cut view kept the
  port, so every row carried ``"clk[0]": "x"``;
* flops clocked from a port the clock pattern missed (``midi_command_ready``,
  ``conv_end2``, ``p_clk_``): that port stayed in the rows as an input, and an
  unused port the pattern did match (``clk``) was dropped instead.

In the cut view every one of these ports is dangling (flop CLK pins are removed),
so the patch changes names only: per row it drops the real clock from
``input_vector`` and both snapshot machines, and adds each model input the row
lacks as ``x``. Simulation results, faults and expected outputs are unchanged.
Every added name must be a declared input that feeds nothing, and every dropped
name must be a clock of the runtime model, or the shard is refused.

    python patch_v5_clock.py dataset --v5 <dataset dir> --backup <dir> [--apply]
    python patch_v5_clock.py circuits --table <circuits parquet> --backup <dir> [--apply]
    python patch_v5_clock.py problems --table <problems parquet> --backup <dir> [--apply]
    python patch_v5_clock.py shard-kinds --v5 <dataset dir> --backup <dir> [--apply]

The stats tables (upload_v5.py stats) count inputs from the vectors, so
``circuits`` also fixes ``num_inputs`` and ``input_bits_total`` and records the
change per netlist for ``problems`` (run it after ``circuits``).
"""
from __future__ import annotations

import argparse
import hashlib
import json
import re
import shutil
import sys
import time
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent))
from fault_sim import prepare_netlist  # noqa: E402
from scan_view import DECL_RE, NAME_RE, ScanModel, _statements  # noqa: E402

PATCH = "clock-keys-v1"
GATES = json.loads((Path(__file__).resolve().parent / "sim_config.json").read_text())
SNAPSHOT_SEP = (",", ":")


def model_of(netlist: str) -> ScanModel:
    model = prepare_netlist(netlist, GATES, DECL_RE, NAME_RE)
    if not isinstance(model, ScanModel):
        raise ValueError("not a scan netlist")
    return model


def dangling_inputs(netlist: str) -> set[str]:
    """Declared input ports (bit names) that no cell pin or assign reads."""
    _, _, stmts = _statements(netlist)
    declared, used = set(), set()
    for s in stmts:
        m = re.match(r"input\s*(\[\s*(\d+)\s*:\s*(\d+)\s*\])?\s*(.*)$", s, re.S)
        if m:
            names = [n.strip() for n in m.group(4).split(",") if n.strip()]
            if m.group(1):
                hi, lo = int(m.group(2)), int(m.group(3))
                declared |= {f"{n}[{i}]" for n in names for i in range(min(hi, lo), max(hi, lo) + 1)}
            else:
                declared |= set(names)
            continue
        if re.match(r"(output|wire|inout)\b", s):
            continue
        rhs = s.split("=", 1)[1] if s.startswith("assign") else s
        used |= set(re.findall(r"\\\S+|[A-Za-z_][\w$]*(?:\[\d+\])?", rhs))
        used |= {re.sub(r"\[\d+\]$", "", n) for n in list(used)}
    return {n for n in declared if n not in used and re.sub(r"\[\d+\]$", "", n) not in used}


def plan_for(netlist: str, keys: list[str]) -> tuple[list[str], list[str]]:
    """(names to drop, names to add) so that ``keys`` becomes the model's input set."""
    model = model_of(netlist)
    want = set(model.input_nets)
    drop = [k for k in keys if k not in want]
    add = [n for n in model.input_nets if n not in set(keys)]
    clocks = set(model.clock_ports) | {re.sub(r"\[\d+\]$", "", c) for c in model.clock_ports}
    if any(k not in clocks for k in drop):
        raise ValueError(f"would drop non-clock inputs {[k for k in drop if k not in clocks]}")
    if add:
        free = dangling_inputs(netlist)
        if any(n not in free for n in add):
            raise ValueError(f"would add inputs that feed logic {[n for n in add if n not in free]}")
    return drop, add


def fix_vector(text: str, drop, add) -> str:
    vector = json.loads(text)
    if json.dumps(vector) != text:
        raise ValueError("input_vector is not in json.dumps form; refusing to rewrite")
    out = {k: v for k, v in vector.items() if k not in drop}
    out.update({n: "x" for n in add})
    return json.dumps(out)


def fix_snapshot(text: str, drop, add) -> str:
    snap = json.loads(text)
    if json.dumps(snap, separators=SNAPSHOT_SEP) != text:
        raise ValueError("snapshot is not in compact json form; refusing to rewrite")
    out = {}
    for machine, values in snap.items():
        fixed = {n: "x" for n in add}
        fixed.update({k: v for k, v in values.items() if k not in drop})
        out[machine] = fixed
    return json.dumps(out, separators=SNAPSHOT_SEP)


def sha256(path: Path) -> str:
    h = hashlib.sha256()
    with open(path, "rb") as f:
        for block in iter(lambda: f.read(1 << 20), b""):
            h.update(block)
    return h.hexdigest()


def write_like(table, original: Path, target: Path):
    import pyarrow.parquet as pq
    meta = pq.ParquetFile(original).metadata
    compression = meta.row_group(0).column(0).compression.lower() if meta.num_row_groups else "snappy"
    rows_per_group = max(1, meta.row_group(0).num_rows) if meta.num_row_groups else None
    tmp = target.with_suffix(".parquet.tmp")
    pq.write_table(table, tmp, compression=compression, row_group_size=rows_per_group)
    tmp.replace(target)


def cmd_dataset(args) -> int:
    import pyarrow as pa
    import pyarrow.parquet as pq
    root = Path(args.v5)
    manifest_path = root / "split_manifest.json"
    manifest = json.loads(manifest_path.read_text())
    if any(p.get("name") == PATCH for p in manifest.get("patches", [])):
        print(f"{PATCH} already applied")
        return 0
    backup = Path(args.backup)
    report = {"patch": PATCH, "shards": {}, "rows": 0, "refused": {}}
    for split in manifest["splits"]:
        for path in sorted((root / split).glob("seq-*.parquet")):
            name = f"{split}/{path.name}"
            pf = pq.ParquetFile(path)
            first = next(pf.iter_batches(batch_size=1, columns=["netlist", "input_vector"])).to_pylist()[0]
            try:
                drop, add = plan_for(first["netlist"], list(json.loads(first["input_vector"])))
            except ValueError as exc:
                report["refused"][name] = str(exc)
                continue
            if not drop and not add:
                continue
            table = pq.read_table(path)
            netlists = set(table.column("netlist").to_pylist())
            if len(netlists) != 1:
                report["refused"][name] = f"{len(netlists)} netlists in one shard"
                continue
            vectors = [fix_vector(v, drop, add) for v in table.column("input_vector").to_pylist()]
            snaps = [fix_snapshot(s, drop, add) for s in table.column("snapshot").to_pylist()]
            report["shards"][name] = {"rows": table.num_rows, "drop": drop, "add": add,
                                      "module": table.column("source_module_name")[0].as_py()}
            report["rows"] += table.num_rows
            if args.apply:
                (backup / split).mkdir(parents=True, exist_ok=True)
                kept = backup / split / path.name
                if not kept.exists():
                    shutil.copy2(path, kept)
                i, j = table.schema.get_field_index("input_vector"), table.schema.get_field_index("snapshot")
                table = table.set_column(i, table.schema.field(i), pa.array(vectors, table.schema.field(i).type))
                table = table.set_column(j, table.schema.field(j), pa.array(snaps, table.schema.field(j).type))
                write_like(table, kept, path)
                entry = manifest["shards"][name]
                if entry["rows"] != table.num_rows:
                    raise RuntimeError(f"{name}: row count changed")
                entry["sha256"] = sha256(path)
    print(json.dumps({k: v for k, v in report.items() if k != "shards"}, indent=1))
    by = {}
    for info in report["shards"].values():
        key = f"drop {info['drop']} add {info['add']}"
        by.setdefault(key, [0, 0])
        by[key][0] += 1
        by[key][1] += info["rows"]
    print(json.dumps(by, indent=1))
    if args.apply:
        if report["refused"]:
            print("refused shards were left unchanged")
        manifest.setdefault("patches", []).append({
            "name": PATCH, "applied": time.strftime("%Y-%m-%d %H:%M:%S"),
            "what": "input_vector and snapshot names aligned with the runtime scan model "
                    "(clock taken from the flop CLK pins); values and faults unchanged",
            "rows": report["rows"], "shards": sorted(report["shards"]), "backup": str(backup)})
        shutil.copy2(manifest_path, backup / "split_manifest.json.before_patch")
        tmp = manifest_path.with_suffix(".json.tmp")
        tmp.write_text(json.dumps(manifest, indent=1) + "\n")
        tmp.replace(manifest_path)
        (backup / "report.json").write_text(json.dumps(report, indent=1) + "\n")
        print(f"applied to {len(report['shards'])} shards, {report['rows']} rows; manifest updated")
    return 1 if report["refused"] else 0


def _replace_columns(table, rows, names):
    import pyarrow as pa
    for name in names:
        i = table.schema.get_field_index(name)
        table = table.set_column(i, table.schema.field(i), pa.array([r[name] for r in rows], table.schema.field(i).type))
    return table


def _write_patched(table, path: Path, backup: Path):
    backup.mkdir(parents=True, exist_ok=True)
    kept = backup / path.name
    if not kept.exists():
        shutil.copy2(path, kept)
    write_like(table, kept, path)


def cmd_circuits(args) -> int:
    """The circuits config: ``atpg_patterns`` inputs, ``num_inputs`` and
    ``input_bits_total`` (rows x inputs), per sequential circuit. Writes the
    per-netlist change of ``num_inputs`` to ``<backup>/num_inputs_delta.json``."""
    import pyarrow.parquet as pq
    path = Path(args.table)
    backup = Path(args.backup)
    table = pq.read_table(path)
    rows = table.to_pylist()
    deltas = {}
    for row in rows:
        if row.get("circuit_kind") != "sequential" or not row.get("atpg_patterns"):
            continue
        patterns = json.loads(row["atpg_patterns"])
        if not patterns:
            continue
        drop, add = plan_for(row["netlist"], list(patterns[0]["inputs"]))
        if not drop and not add:
            continue
        for p in patterns:
            inputs = {k: v for k, v in p["inputs"].items() if k not in drop}
            inputs.update({n: "x" for n in add})
            p["inputs"] = inputs
        row["atpg_patterns"] = json.dumps(patterns)
        if row["num_inputs"] != len(drop) + len(patterns[0]["inputs"]) - len(add):
            raise ValueError(f"{row['source_module_name']}: num_inputs {row['num_inputs']} is not the key count")
        row["num_inputs"] = len(patterns[0]["inputs"])
        row["input_bits_total"] = row["rows"] * row["num_inputs"]
        deltas[row["netlist_id"]] = len(add) - len(drop)
    print(f"{path.name}: {len(deltas)} circuits patched")
    if args.apply and deltas:
        _write_patched(_replace_columns(table, rows, ("atpg_patterns", "num_inputs", "input_bits_total")), path, backup)
        known = backup / "num_inputs_delta.json"
        merged = json.loads(known.read_text()) if known.exists() else {}
        merged.update(deltas)
        known.write_text(json.dumps(merged, indent=1) + "\n")
    return 0


def cmd_problems(args) -> int:
    """The problems config: ``num_inputs`` of the circuits ``circuits`` patched."""
    import pyarrow.parquet as pq
    path = Path(args.table)
    backup = Path(args.backup)
    deltas = json.loads((backup / "num_inputs_delta.json").read_text())
    table = pq.read_table(path)
    rows = table.to_pylist()
    changed = 0
    for row in rows:
        delta = deltas.get(row["netlist_id"])
        if delta:
            row["num_inputs"] += delta
            changed += 1
    print(f"{path.name}: {changed} problems patched")
    if args.apply and changed:
        _write_patched(_replace_columns(table, rows, ("num_inputs",)), path, backup)
    return 0


def cmd_shard_kinds(args) -> int:
    """Record each shard's ``circuit_kind`` in ``split_manifest.json`` (``shards[name]["kind"]``),
    so training orders the kinds without opening every shard footer."""
    import pyarrow.parquet as pq
    root = Path(args.v5)
    manifest_path = root / "split_manifest.json"
    manifest = json.loads(manifest_path.read_text())
    counts = {}
    for name, entry in manifest["shards"].items():
        column = pq.ParquetFile(root / name).read_row_group(0, columns=["circuit_kind"]).column(0).to_pylist()
        kinds = set(column)
        if len(kinds) != 1:
            raise ValueError(f"{name} holds kinds {sorted(kinds)}")
        entry["kind"] = kinds.pop()
        counts[entry["kind"]] = counts.get(entry["kind"], 0) + entry["rows"]
    want = {k: sum(v.get(k, 0) for v in manifest["kind_row_counts"].values()) for k in counts}
    if counts != want:
        raise ValueError(f"kind rows {counts} differ from kind_row_counts {want}")
    print(f"shard kinds: {counts}")
    if args.apply:
        shutil.copy2(manifest_path, Path(args.backup) / "split_manifest.json.before_shard_kinds")
        tmp = manifest_path.with_suffix(".json.tmp")
        tmp.write_text(json.dumps(manifest, indent=1) + "\n")
        tmp.replace(manifest_path)
    return 0


def main() -> int:
    ap = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    sub = ap.add_subparsers(dest="cmd", required=True)
    d = sub.add_parser("dataset")
    d.add_argument("--v5", required=True)
    d.add_argument("--backup", required=True)
    d.add_argument("--apply", action="store_true")
    for name in ("circuits", "problems"):
        c = sub.add_parser(name)
        c.add_argument("--table", required=True)
        c.add_argument("--backup", required=True)
        c.add_argument("--apply", action="store_true")
    k = sub.add_parser("shard-kinds")
    k.add_argument("--v5", required=True)
    k.add_argument("--backup", required=True)
    k.add_argument("--apply", action="store_true")
    args = ap.parse_args()
    return {"dataset": cmd_dataset, "circuits": cmd_circuits, "problems": cmd_problems,
            "shard-kinds": cmd_shard_kinds}[args.cmd](args)


if __name__ == "__main__":
    sys.exit(main())
