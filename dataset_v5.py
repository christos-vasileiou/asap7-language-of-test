#!/usr/bin/env python3
"""Dataset v5: v4 combinational circuits + full-scan sequential circuits.

The sequential rows are built with the v4 machinery (dataset_v3._circuit: TetraMAX
X-fill ATPG, stem fault simulation, native snapshots, difficulty) on the internal
CUT view of each scan netlist (scan_view.cut_view), then mapped to the model view:
the row's netlist is the real scan netlist, inputs are PIs + flop QN nets, outputs
are POs + flop D nets. Synthetic cut nets and faults are dropped.

Stages (sequential half):
  prepare   v5_seq circuits -> BUILD/cut_netlists/shard_NN/<name>.v + BUILD/seq_source.jsonl
  (atpg)    python tmax.py --verilog-files BUILD/cut_netlists/shard_NN --output-dir BUILD/tmax_out
  csv       BUILD/tmax_out -> BUILD/seq_source.csv (v4 source-CSV columns)
  circuits  one shard of the CSV -> BUILD/staging/*.parquet + BUILD/circuits.shardNNN.jsonl
  assemble  v4 dataset + BUILD -> OUTPUT (v4 splits frozen, new groups split 7.5/15)
"""
from __future__ import annotations

import argparse
from collections import Counter
import json
import multiprocessing as mp
import random
import re
import shutil
import sys
from pathlib import Path

import pandas as pd
import pyarrow as pa
import pyarrow.parquet as pq

sys.path.insert(0, str(Path(__file__).resolve().parent))
from circuit_split import audit_dataset, digest, file_digest, group_circuits, netlist_identity  # noqa: E402
from scan_view import SCAN_SYSTEM_HINT, chain_table, cut_view, scan_cells_from_netlist  # noqa: E402

SEQ_PREFIX = "s"  # source_module_name = s<example id>_<top>; v4 uses <index>_<top>
SIZE_BINS = (4, 8, 16, 32, 64, 100, 200, 300)
LEVELS = ["easy", "medium", "hard", "very_hard", "random_never_detects"]
SPLITS = ("train", "validation", "test")
SCAN_USER_SUFFIX = "\n\n{scan_chain}"
V5_VERSION = "v5-fullscan-cut-view-v1"
_LIST_COLUMNS = ("fault_propagation_gates", "fault_propagation_nets", "backtrack_gates", "backtrack_nets")


def _regexes():
    decl_re = re.compile(r"""
        ^\s*(?P<kind>input|output|inout|wire|reg)\b\s*
        (?P<packed>\[\s*\d+\s*:\s*\d+\s*\])?\s*(?P<rest>[^;]+);""", re.VERBOSE | re.MULTILINE)
    name_re = re.compile(r"""
        ^\s*(?P<name>(?:\\[^\s]+)|(?:[A-Za-z_]\w*))\s*(?P<unpacked>\[\s*\d+\s*:\s*\d+\s*\])?\s*$""", re.VERBOSE)
    return decl_re, name_re


# ----------------------------------------------------------------------------- prepare

def prepare(args):
    build = Path(args.build)
    out_dir = build / "cut_netlists"
    if out_dir.exists():
        raise FileExistsError(out_dir)
    manifest = [json.loads(l) for l in (Path(args.v5_seq) / "manifest.jsonl").read_text().splitlines()]
    rows, rejected = [], 0
    for k, m in enumerate(manifest):
        cdir = Path(args.v5_seq) / "circuits" / m["circuit"]
        info = json.loads((cdir / "info.json").read_text())
        name = f"{SEQ_PREFIX}{m['example_id']:06d}_{info['design_name']}"
        row = {"module_name": name, "circuit_dir": str(cdir), "example_id": m["example_id"],
               "num_instances": int(info["total_cell_count"]), "flops": len(info["scan_cells"])}
        try:
            text = (cdir / f"{info['design_name']}.v").read_text()
            # The clock is the port driving the flop CLK pins (the SPF ScanMasterClock), as at
            # runtime; info.json's DC create_clock name can miss it (patch clock-keys-v1).
            cv = cut_view(text, info["scan_cells"], scan_cells_from_netlist(text)[1])
        except ValueError as error:
            row["rejection"] = f"cut: {error}"
            rejected += 1
        else:
            shard = out_dir / f"shard_{k % args.atpg_shards:02d}"
            shard.mkdir(parents=True, exist_ok=True)
            (shard / f"{name}.v").write_text(cv.netlist)
            row.update(ppi=cv.ppi, ppo=cv.ppo, tied=cv.tied)
        rows.append(row)
    (build / "seq_source.jsonl").write_text("".join(json.dumps(r) + "\n" for r in rows))
    print(f"{len(rows)} circuits, {rejected} rejected by the cut, {args.atpg_shards} ATPG shards")


# ----------------------------------------------------------------------------- csv

def make_csv(args):
    from x_fill_source import pattern_table
    build = Path(args.build)
    tmax = Path(args.tetramax_folder)
    records, missing = [], 0
    for src in (json.loads(l) for l in (build / "seq_source.jsonl").read_text().splitlines()):
        if src.get("rejection"):
            continue
        shard_files = list((build / "cut_netlists").glob(f"shard_*/{src['module_name']}.v"))
        netlist = shard_files[0].read_text()
        patterns = ""
        path = tmax / src["module_name"] / "patterns.txt"
        if path.exists():
            try:
                patterns = pattern_table(path)
            except ValueError as error:
                print(f"Skipped: {error}")
        else:
            missing += 1
        records.append({"module_name": src["module_name"], "netlist": netlist, "patterns": patterns,
                        "num_instances": src["num_instances"]})
    pd.DataFrame(records).to_csv(build / "seq_source.csv", index=False)
    print(f"{len(records)} circuits, {missing} without ATPG patterns")


# ----------------------------------------------------------------------------- circuits

class _ScanMap:
    def __init__(self, src: dict):
        self.ppi, self.ppo, self.tied = src["ppi"], src["ppo"], set(src["tied"])
        cdir = Path(src["circuit_dir"])
        self.info = json.loads((cdir / "info.json").read_text())
        # v4 netlists start at `module`; drop DC's comment header (it carries a timestamp).
        text = (cdir / f"{self.info['design_name']}.v").read_text()
        self.scan_netlist = text[text.index("module"):]
        cells = sorted(self.info["scan_cells"], key=lambda c: -c["tmax_index"])  # shift order
        self.qn_order = [c["QN"] for c in cells]
        self.d_order = [c["D"] for c in cells]
        self.chain = chain_table(self.info["scan_cells"])

    def synthetic(self, name: str) -> bool:
        base = re.sub(r"\[\d+\]$", "", name.strip().lstrip("\\"))
        return base.startswith("v5_") or base in self.tied

    def inputs(self, vec: dict) -> dict:
        pis = {k: v for k, v in vec.items() if not self.synthetic(k)}
        flops = {self.ppi[k]: v for k, v in vec.items() if k in self.ppi}
        # Flop keys follow the chain table; a QN net that is also a PO is a flop key here.
        out = {k: v for k, v in pis.items() if k not in flops}
        out.update({q: flops[q] for q in self.qn_order if q in flops})
        return out

    def outputs(self, vec: dict) -> dict:
        out = {k: v for k, v in vec.items() if not self.synthetic(k)}
        for k, v in vec.items():
            if k in self.ppo:
                d = self.ppo[k]
                if d in out and out[d] != v:
                    raise ValueError(f"PO and D net {d} disagree")
                out.pop(d, None)
        out.update({d: vec[p] for d in self.d_order for p, dd in self.ppo.items() if dd == d and p in vec})
        return out

    def names(self, text: str) -> str:
        return ", ".join(t for t in (x.strip() for x in str(text).split(",")) if t and not self.synthetic(t))

    def faults(self, text: str) -> str:
        keep = []
        for t in (x.strip() for x in str(text).split(",")):
            if t and not self.synthetic(t.split(None, 1)[1] if " " in t else t):
                keep.append(t)
        return ", ".join(keep)

    def snapshot(self, text: str) -> str:
        snap = json.loads(text)
        return json.dumps({m: {k: v for k, v in vals.items() if not self.synthetic(k)} for m, vals in snap.items()},
                          separators=(",", ":"))


def to_scan_view(frame: pd.DataFrame, smap: _ScanMap) -> pd.DataFrame:
    frame = frame[~frame["fault"].map(lambda f: smap.synthetic(f.split(None, 1)[1]))].copy()
    if frame.empty:
        return frame
    frame["input_vector"] = frame["input_vector"].map(lambda s: json.dumps(smap.inputs(json.loads(s))))
    frame["expected_output"] = frame["expected_output"].map(lambda s: json.dumps(smap.outputs(json.loads(s))))
    frame["snapshot"] = frame["snapshot"].map(smap.snapshot)
    frame["detected_faults"] = frame["detected_faults"].map(smap.faults)
    for col in _LIST_COLUMNS:
        if col in frame:
            frame[col] = frame[col].map(smap.names)
    frame["netlist"] = smap.scan_netlist
    frame["system_content"] = frame["system_content"].map(lambda s: f"{s} {SCAN_SYSTEM_HINT}")
    frame["user_content"] = frame["user_content"].map(lambda s: s + SCAN_USER_SUFFIX)
    frame["scan_chain"] = smap.chain
    frame["circuit_kind"] = "sequential"
    return frame


def _seq_circuit(item, tetramax_folder, gate_func, decl_re, name_re, seed, sources):
    import dataset_v3
    from split_overlap import structure
    index, record = item
    src = sources[record["module_name"]]
    info, frame = dataset_v3._circuit((index, record), tetramax_folder, gate_func, decl_re, name_re, seed)
    info.update(circuit_kind="sequential", flops=src["flops"], example_id=src["example_id"])
    smap = _ScanMap(src)
    # Identity is the scan netlist's (the model's view) even for rejected circuits;
    # structure_id stays the cut view's WL hash (the WL parser rejects flops).
    info["cut_netlist_id"] = info.get("netlist_id")
    info["netlist_id"] = netlist_identity(smap.scan_netlist)
    if frame is None:
        return info, None
    frame = to_scan_view(frame, smap)
    frame["netlist_id"] = info["netlist_id"]
    info["rows"] = len(frame)
    if frame.empty:
        info["rejection"] = "No rows after dropping synthetic cut faults"
        return info, None
    info["faults"] = {lv: int(frame.loc[frame["difficulty"] == lv, "fault"].nunique()) for lv in LEVELS}
    return info, frame


class _Worker:
    def __init__(self, *args):
        self.args = args

    def __call__(self, item):
        return _seq_circuit(item, *self.args)


def circuits(args):
    from fault_sim import _normalize_gate_func
    build = Path(args.build)
    stage = build / "staging"
    stage.mkdir(parents=True, exist_ok=True)
    meta_path = build / f"circuits.shard{args.shard:03d}.jsonl"
    if meta_path.exists():
        raise FileExistsError(meta_path)
    sources = {s["module_name"]: s for s in (json.loads(l) for l in (build / "seq_source.jsonl").read_text().splitlines())
               if not s.get("rejection")}
    records = pd.read_csv(build / "seq_source.csv", keep_default_na=False).to_dict("records")
    items = [(i, r) for i, r in enumerate(records) if i % args.num_shards == args.shard]
    gate_func = _normalize_gate_func(str(Path(__file__).with_name("sim_config.json")))
    decl_re, name_re = _regexes()
    worker = _Worker(Path(args.tetramax_folder), gate_func, decl_re, name_re, args.seed, sources)
    tmp = meta_path.with_suffix(".tmp")
    with mp.Pool(args.workers) as pool, tmp.open("w") as stream:
        for info, frame in pool.imap_unordered(worker, items):
            if frame is not None:
                pq.write_table(pa.Table.from_pandas(frame, preserve_index=False), stage / f"seq-{info['index']:05d}.parquet")
            stream.write(json.dumps(info) + "\n")
            stream.flush()
    tmp.rename(meta_path)


# ----------------------------------------------------------------------------- assemble

def _size_bin(n):
    return next(b for b in SIZE_BINS if n <= b)


def assemble(args):
    v4, build, output = Path(args.v4), Path(args.build), Path(args.output)
    if output.exists():
        raise FileExistsError(output)
    v4m = json.loads((v4 / "split_manifest.json").read_text())
    v4c = v4m["circuits"]
    seq = [json.loads(l) for p in sorted(build.glob("circuits.shard*.jsonl")) for l in p.read_text().splitlines()]
    n_csv = len(pd.read_csv(build / "seq_source.csv", usecols=["module_name"]))
    if sorted(m["index"] for m in seq) != list(range(n_csv)):
        raise ValueError("Sequential shard metadata is incomplete or duplicated")
    for m in v4c:
        m.setdefault("circuit_kind", "combinational")
    union = [dict(m, _v4=True) for m in v4c] + [dict(m, _v4=False) for m in seq]
    keys = ("module_name", "netlist_id", "structure_id")  # the identities group_circuits joins on
    # The split of every v4 identity value. A v4 group never spans splits; rejected v4
    # circuits carry their group's circuit_id and so its split.
    v4_group_split = {m["circuit_id"]: m["split"] for m in v4c if m.get("rows") and m.get("split")}
    v4_key_split = {}
    for m in v4c:
        s = v4_group_split.get(m.get("circuit_id"))
        for k in keys:
            if s and m.get(k):
                v4_key_split.setdefault((k, m[k]), set()).add(s)
    if any(len(v) > 1 for v in v4_key_split.values()):
        raise ValueError("A v4 identity spans two splits")

    def direct(m):
        """Splits forced on m by the v4 circuits it shares an identity with."""
        return {next(iter(v4_key_split[(k, m[k])])) for k in keys if m.get(k) and (k, m[k]) in v4_key_split}

    def seq_groups(members):
        parent = list(range(len(members)))
        def root(i):
            while parent[i] != i:
                parent[i] = parent[parent[i]]
                i = parent[i]
            return i
        first = {}
        for i, m in enumerate(members):
            for k in keys:
                if m.get(k):
                    j = first.setdefault((k, m[k]), i)
                    parent[root(i)] = root(j)
        out = {}
        for i, m in enumerate(members):
            out.setdefault(root(i), []).append(m)
        return list(out.values())

    # Sequential circuits are grouped among themselves. A group takes the split its
    # direct v4 matches force. When those disagree, the members forcing a minority
    # split are dropped and the rest regrouped, so only circuits that would carry a
    # v4 identity across splits are lost (not every member of a large union component).
    active = [m for m in union[len(v4c):] if m.get("rows")]
    dropped = []
    while True:
        conflict = False
        for g in seq_groups(active):
            need = Counter(s for m in g for s in direct(m))
            if len(need) > 1:
                keep = sorted(need, key=lambda s: (-need[s], SPLITS.index(s)))[0]
                for m in g:
                    if direct(m) - {keep}:
                        m["rejection"], m["rows"] = f"would carry a v4 {sorted(direct(m))} identity into {keep}", 0
                        dropped.append(m["module_name"])
                conflict = True
        active = [m for m in active if m.get("rows")]
        if not conflict:
            break
    strata = {}
    groups = seq_groups(active)
    for g in groups:
        cid = digest("\n".join(sorted({m["netlist_id"] for m in g})))
        need = {s for m in g for s in direct(m)}
        for m in g:
            m["circuit_id"] = m["v5_group_id"] = cid
        if need:
            for m in g:
                m["split"], m["split_source"] = next(iter(need)), "inherited_from_v4_identity"
            continue
        size = _size_bin(max(m["num_instances"] for m in g))
        hardest = max(LEVELS.index(lv) for m in g for lv in LEVELS if m["faults"].get(lv))
        strata.setdefault((size, hardest), []).append((cid, g))
    fractions = {"validation": args.validation_fraction, "test": args.test_fraction}
    for members in strata.values():
        members.sort(key=lambda cg: digest(f"{args.seed}:{cg[0]}"))
        for j, (cid, g) in enumerate(members):
            q = (j + 0.5) / len(members)
            split = "test" if q < fractions["test"] else "validation" if q < fractions["test"] + fractions["validation"] else "train"
            for m in g:
                m["split"], m["split_source"] = split, "stratified_new_group"
    # v4 circuits keep their published circuit_id and split.
    for m in union[:len(v4c)]:
        m["v5_group_id"] = m.get("circuit_id")
    (output / "INCOMPLETE").parent.mkdir(parents=True)
    (output / "INCOMPLETE").write_text("Do not train from this directory until assembly succeeds.\n")
    counts = {s: 0 for s in SPLITS}
    diff_counts = {s: dict.fromkeys(LEVELS, 0) for s in SPLITS}
    kind_counts = {s: {"combinational": 0, "sequential": 0} for s in SPLITS}
    shards = {}
    for s in SPLITS:
        (output / s).mkdir()
    for rel, meta in v4m["shards"].items():
        table = pq.read_table(v4 / rel)
        n = table.num_rows
        table = table.append_column("scan_chain", pa.array([""] * n)).append_column("circuit_kind", pa.array(["combinational"] * n))
        pq.write_table(table, output / rel)
        split = rel.split("/")[0]
        counts[split] += n
        kind_counts[split]["combinational"] += n
        for lv, k in pd.Series(table.column("difficulty").to_pylist()).value_counts().items():
            diff_counts[split][lv] += int(k)
        shards[rel] = {"sha256": file_digest(output / rel), "rows": n, "kind": "combinational"}
    for m in union[len(v4c):]:
        if not m.get("rows"):
            continue
        staged = build / "staging" / f"seq-{m['index']:05d}.parquet"
        table = pq.read_table(staged)
        table = table.append_column("circuit_id", pa.array([m["circuit_id"]] * table.num_rows))
        rel = f"{m['split']}/seq-{m['index']:05d}.parquet"
        pq.write_table(table, output / rel)
        counts[m["split"]] += m["rows"]
        kind_counts[m["split"]]["sequential"] += m["rows"]
        for lv, k in pd.Series(table.column("difficulty").to_pylist()).value_counts().items():
            diff_counts[m["split"]][lv] += int(k)
        shards[rel] = {"sha256": file_digest(output / rel), "rows": m["rows"], "kind": "sequential"}
    circuits_meta = [{k: v for k, v in m.items() if k != "_v4"} for m in union]
    manifest = {k: v for k, v in v4m.items() if k not in ("circuits", "shards", "row_counts", "difficulty_row_counts",
                                                           "circuit_groups", "rejected_circuits")}
    manifest.update(
        dataset_version="v5", v5_version=V5_VERSION,
        v4_source=str(v4.resolve()), v4_manifest_sha256=file_digest(v4 / "split_manifest.json"),
        sequential_source=str((build / "seq_source.csv").resolve()),
        sequential_source_sha256=file_digest(build / "seq_source.csv"),
        sequential_split_seed=args.seed, sequential_split_fractions=fractions,
        split_policy="v4 circuits keep their v4 split and circuit_id. Sequential circuits are grouped among "
                     "themselves on module_name, netlist_id and structure_id; a group sharing an identity with v4 "
                     "takes that v4 split, members that would carry a v4 identity of another split are dropped, "
                     "and the remaining groups are split by (size bin, hardest difficulty) strata",
        row_counts=counts, difficulty_row_counts=diff_counts, kind_row_counts=kind_counts,
        circuit_groups={s: len({m["circuit_id"] for m in circuits_meta if m.get("rows") and m.get("split") == s}) for s in SPLITS},
        sequential_circuits={s: sum(1 for m in union[len(v4c):] if m.get("rows") and m.get("split") == s) for s in SPLITS},
        rejected_circuits=sum(1 for m in circuits_meta if not m.get("rows")),
        sequential_dropped_for_v4_identity=dropped, circuits=circuits_meta, shards=shards)
    (output / "split_manifest.json").write_text(json.dumps(manifest, indent=2) + "\n")
    (output / "INCOMPLETE").unlink()
    try:
        audit_dataset(output)
    except Exception:
        (output / "INCOMPLETE").write_text("Final audit failed.\n")
        raise
    print(json.dumps({"row_counts": counts, "kind_row_counts": kind_counts, "sequential_circuits": manifest["sequential_circuits"],
                      "dropped_for_v4_identity": len(dropped)}, indent=1))


def main():
    ap = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    sub = ap.add_subparsers(dest="stage", required=True)
    p = sub.add_parser("prepare"); p.add_argument("--v5-seq", required=True); p.add_argument("--build", required=True)
    p.add_argument("--atpg-shards", type=int, default=16)
    p = sub.add_parser("csv"); p.add_argument("--build", required=True); p.add_argument("--tetramax-folder", required=True)
    p = sub.add_parser("circuits"); p.add_argument("--build", required=True); p.add_argument("--tetramax-folder", required=True)
    p.add_argument("--num-shards", type=int, default=1); p.add_argument("--shard", type=int, default=0)
    p.add_argument("--workers", type=int, default=4); p.add_argument("--seed", type=int, default=20261110)
    p = sub.add_parser("assemble"); p.add_argument("--v4", required=True); p.add_argument("--build", required=True)
    p.add_argument("--output", required=True); p.add_argument("--seed", type=int, default=20261110)
    p.add_argument("--validation-fraction", type=float, default=0.075); p.add_argument("--test-fraction", type=float, default=0.15)
    args = ap.parse_args()
    {"prepare": prepare, "csv": make_csv, "circuits": circuits, "assemble": assemble}[args.stage](args)


if __name__ == "__main__":
    main()
