#!/usr/bin/env python3
"""ITC'99 test set rows: sampled faults through the v5 row machinery.

Input: a build directory made by ``dataset_v5.py prepare`` (cut views) and ``make_csv``
(``seq_source.csv``), with ATPG from ``tmax.py --tcl-script scripts/tmax_atpg_only.tcl``.
For each circuit (one cut view):

1. pool: TetraMAX simulates all ATPG patterns against every net-stem fault
   (``scripts/tmax_sampled_fault_sim.tcl``, mode ``pool``). The detected stems on real
   nets are the pool. Faults on the cut's synthetic nets are left out, so the sequential
   and the combinational version get the same faults. Aliases of one stem count once.
2. difficulty: the v5 analyzer (65,536 random patterns, exact up to 16 inputs, the
   dataset_v3 bins) on a uniform random subset of the pool (``--difficulty-pool``).
3. sample: at most ``--per-level`` faults of each difficulty level from that subset.
   Each fault carries ``itc99_level_weight`` (the level's share in the subset over its
   share in the sample), so a reweighted rate stands for a uniform draw as in v5.
4. detect: TetraMAX simulates every pattern against the sampled stems only (mode
   ``detect``), and at most ``--max-patterns`` detecting patterns per fault are kept
   at random.
5. rows: ``final_dataset_creation.process_per_row`` on those (pattern, fault) pairs,
   which recomputes each snapshot with the fast simulator, checks the STIL outputs and
   drops a pair TetraMAX detects but the fast simulator does not. The drops are counted.
   Then the dataset_v3 difficulty columns. ``snapshot`` is stored empty ("{}") to keep
   the files small. The label builder never reads it.
6. two kinds per circuit: ``sequential`` maps the rows to the scan view as dataset_v5
   does (``to_scan_view``), ``combinational`` keeps the cut view as a circuit of its own
   (the ITC'99 ``_C`` idea in ASAP7 cells).

Writes ``<out>/validation/{seq,comb}-<index>.parquet`` and ``<out>/circuits.jsonl``.
The split is named ``validation`` only so the label and evaluation scripts run unchanged.
This set is test only and never trained on.

    python itc99/build_rows.py --build <build> --tetramax-folder <build>/tmax_out --out <rows> [--only s990014_b14]
"""
from __future__ import annotations

import argparse
import collections
import json
import os
import random
import re
import subprocess
import sys
import tempfile
import time
import uuid
from pathlib import Path

import pandas as pd
import pyarrow as pa
import pyarrow.parquet as pq

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT))
sys.path.insert(0, str(ROOT / "itc99"))
import dataset_v3  # noqa: E402  (puts libatpgllm's fault_difficulty on the path)
from circuit_split import digest, file_digest, netlist_identity  # noqa: E402
from dataset_v3 import DIFFICULTY, DIFFICULTY_EXACT_MAX_INPUTS, DIFFICULTY_SAMPLES, LEVELS  # noqa: E402
from dataset_v5 import _regexes, _ScanMap, to_scan_view  # noqa: E402
from fault_difficulty import Analyzer, difficulty_bin  # noqa: E402
from netlist_utils import verify_module_name  # noqa: E402
from pattern_mapping import read_pattern_mapping  # noqa: E402
from split_overlap import structure  # noqa: E402
from tetramax_backend import SimulationNetlist, canonical, configuration, tcl_word  # noqa: E402
from tetramax_batch import parse_uncollapsed  # noqa: E402
from tetramax_seats import acquire_tmax_seat  # noqa: E402

TCL = ROOT / "scripts" / "tmax_sampled_fault_sim.tcl"
ITC99_VERSION = "itc99-sampled-v1"


class _Run:
    """One TetraMAX request on a cut netlist and its STIL, in a temporary directory."""

    def __init__(self, netlist: str, stil: str, pattern_count: int, mode: str, faults=(), timeout: int = 36000):
        self.model = SimulationNetlist(netlist)
        if any(self.model.native_names[n] != n for n in self.model.input_nets + self.model.output_nets):
            raise ValueError("Renamed escaped ports are unsupported by the batch STIL flow")
        self.netlist, self.stil, self.n, self.mode, self.faults, self.timeout = \
            netlist, stil, pattern_count, mode, list(faults), timeout

    def __enter__(self):
        binary, libraries = configuration()
        self._tmp = tempfile.TemporaryDirectory(prefix=f"tmax_itc99_{self.mode}_")
        run = self.run = Path(self._tmp.name)
        (run / "design.v").write_text(self.model.native_netlist)
        (run / "patterns.stil").write_text(self.stil)
        request_id = uuid.uuid4().hex
        values = {"verilog_file": run / "design.v", "top_module": self.model.native_top,
                  "stil_file": run / "patterns.stil", "pattern_count": self.n, "request_id": request_id,
                  "mode": self.mode}
        manifest = "\n".join(f"set {k} {tcl_word(v)}" for k, v in values.items())
        manifest += "\nset cell_libraries [list " + " ".join(tcl_word(v) for v in libraries) + "]"
        manifest += "\nset net_aliases [list " + " ".join(
            "[list " + " ".join(tcl_word(self.model.native_names[n]) for n in group) + "]"
            for group in self.model.net_aliases) + "]"
        manifest += "\nset fault_list [list " + " ".join(
            f"[list {stuck[-1]} {tcl_word(pin)}]" for stuck, pin in self.faults) + "]"
        (run / "request.tcl").write_text(manifest + "\n")
        with acquire_tmax_seat():
            process = subprocess.run([binary, "-shell", "-nostartup", str(TCL)], cwd=run, capture_output=True,
                                     text=True, timeout=self.timeout,
                                     env={**os.environ, "REQUEST_FILE": str(run / "request.tcl")})
        if (run / "error.txt").exists() or process.returncode:
            keep = os.environ.get("ITC99_KEEP_FAILED_RUNS")
            if keep:  # keep the run directory (request, logs) for debugging
                import shutil
                shutil.copytree(run, Path(keep) / run.name, dirs_exist_ok=True)
                (Path(keep) / run.name / "stdout.txt").write_text(process.stdout + "\n" + process.stderr)
        if (run / "error.txt").exists():
            raise ValueError(f"TetraMAX: {(run / 'error.txt').read_text().strip()[:500]}")
        if process.returncode or re.search(r"^\s*Error:", process.stdout, re.M):
            errors = [l.strip() for l in process.stdout.splitlines() if re.match(r"^\s*Error:", l)]
            raise RuntimeError(f"TetraMAX failed ({process.returncode}): {' | '.join(errors)[:500] or process.stderr[-500:]}")
        if (run / "result.tsv").read_text().split() != ["complete", request_id]:
            raise RuntimeError("Missing TetraMAX completion marker")
        good = (run / "good_simulation.log").read_text()
        if not re.search(rf"Simulation completed: #patterns={self.n}, #fail_pats=0\(0\), "
                         r"#failing_meas=0\(0\), #rejected_pats=0", good):
            raise ValueError("TetraMAX good-machine simulation disagrees with STIL outputs")
        drivers = dict(line.split("\t", 1) for line in (run / "drivers.tsv").read_text().splitlines())
        self.stems = {n: canonical(drivers[canonical(self.model.native_names[n])]) for n in self.model.all_nets
                      if canonical(self.model.native_names[n]) in drivers}
        return self

    def __exit__(self, *exc):
        self._tmp.cleanup()
        return False


def stem_pool(netlist: str, stil: str, n: int):
    """Detected net-stem faults, one net per (stuck value, stem pin), and the stem map."""
    with _Run(netlist, stil, n, "pool") as r:
        classes = parse_uncollapsed((r.run / "faults_all.txt").read_text())
        stems = dict(r.stems)
    pool, seen = [], set()
    for net in sorted(stems):
        for stuck in ("sa0", "sa1"):
            pin = stems[net]
            if classes.get((stuck, pin)) == "DS" and (stuck, pin) not in seen:
                seen.add((stuck, pin))
                pool.append((stuck, net))
    return pool, stems


def detecting_patterns(netlist: str, stil: str, n: int, faults, stems):
    """{(stuck, net): [pattern index, ...]} for the given faults, from a per-pattern simulation."""
    pins = [(stuck, stems[net]) for stuck, net in faults]
    out = {f: [] for f in faults}
    with _Run(netlist, stil, n, "detect", pins) as r:
        for k in range(n):
            if "Fault simulation completed: #patterns=1," not in (r.run / f"fault_simulation_{k}.log").read_text():
                raise RuntimeError(f"TetraMAX fault simulation incomplete for pattern {k}")
            classes = parse_uncollapsed((r.run / f"faults_{k}.txt").read_text())
            for (stuck, net), (_, pin) in zip(faults, pins):
                if (stuck, pin) not in classes:
                    raise RuntimeError(f"No TetraMAX status for {stuck} {pin} ({net}) at pattern {k}")
                if classes[(stuck, pin)] == "DS":
                    out[(stuck, net)].append(k)
    return out


def combinational_rows(frame: pd.DataFrame, record: dict, src: dict, gate_func, decl_re, name_re):
    """The cut-view rows on the buffer-free combinational netlist (``itc99/comb_view.py``).

    Faults and label lists follow the QN-to-pseudo-input renaming, the synthetic buffers
    leave the gate lists. Every row is checked again with the fast simulator on the new
    netlist: the good outputs must equal the STIL outputs and the fault must be detected.
    Returns the rows, the netlist and the number of rows failing that check."""
    from fault_sim import OptimizedNetlist, fast_fault_sim

    from comb_view import comb_view, rename_fault, rename_list

    outputs = SimulationNetlist(record["netlist"]).output_nets
    view = comb_view(record["netlist"], src["ppi"], src["ppo"], outputs)
    comb = frame.copy()
    comb["fault"] = comb["fault"].map(lambda f: rename_fault(f, view.rename))
    for column in ("fault_propagation_gates", "fault_propagation_nets", "backtrack_gates", "backtrack_nets",
                   "detected_faults"):
        if column in comb:
            comb[column] = comb[column].map(lambda s: rename_list(s, view.rename, view.removed))
    comb["netlist"] = view.netlist
    compiled = OptimizedNetlist(view.netlist, gate_func, decl_re, name_re)
    errors = 0
    for vector, expected, fault in zip(comb["input_vector"], comb["expected_output"], comb["fault"]):
        vector, expected = json.loads(vector), json.loads(expected)
        snap = fast_fault_sim(vector, expected, fault, optimized_netlist=compiled, gate_func=gate_func)
        outs = snap.reindex(list(expected))
        good = {n: v if v == "x" else int(v) for n, v in outs["Good Machine"].items()}
        definite = outs[["Good Machine", "Bad Machine"]].isin([0, 1]).all(axis=1)
        detected = bool((definite & (outs["Good Machine"] != outs["Bad Machine"])).any())
        errors += int(good != expected or not detected)
    return comb, view.netlist, errors


def build_circuit(index: int, record: dict, src: dict, args, gate_func, decl_re, name_re):
    from final_dataset_creation import process_per_row

    name = record["module_name"]
    t0 = time.time()
    tdir = Path(args.tetramax_folder) / name
    stil_path = tdir / "simulation.stil"
    stil = stil_path.read_text()
    mapping = read_pattern_mapping(stil)
    n = len(mapping.patterns)
    if list(mapping.patterns) != list(range(n)):
        raise ValueError("STIL pattern labels are not 0..n-1 in file order")
    module_name, _ = verify_module_name(record["netlist"], name)
    # A purely combinational source (ISCAS'85) has no flops, no cut and no scan view.
    pure = src.get("circuit_kind") == "combinational"
    smap = None if pure else _ScanMap(src)
    info = {"index": index, "source_module_name": name, "module_name": module_name, "patterns": n,
            "num_instances": int(record["num_instances"]), "flops": src["flops"], "itc99_version": ITC99_VERSION,
            "stil_sha256": file_digest(stil_path)}

    pool, stems = stem_pool(record["netlist"], stil, n)
    if not pure:
        pool = [f for f in pool if not smap.synthetic(f[1])]
    info["pool"] = len(pool)
    rng = random.Random(digest(f"{args.seed}:{name}"))
    subset = rng.sample(pool, min(args.difficulty_pool, len(pool)))
    analyzer = Analyzer(config=ROOT / "sim_config.json", samples=DIFFICULTY_SAMPLES,
                        exact_max_inputs=DIFFICULTY_EXACT_MAX_INPUTS)
    t1 = time.time()
    analysed = {}
    for stuck, net in subset:
        result = analyzer.analyze({"netlist": record["netlist"], "fault": f"{stuck} {net}"})
        level = DIFFICULTY.get(difficulty_bin(result))
        if level is not None:
            analysed[(stuck, net)] = (level, result)
    info["difficulty_seconds"] = round(time.time() - t1, 1)
    info["difficulty_unresolved"] = len(subset) - len(analysed)
    by_level = {lv: [f for f in subset if f in analysed and analysed[f][0] == lv] for lv in LEVELS}
    info["subset_levels"] = {lv: len(v) for lv, v in by_level.items()}
    sample = []
    for lv in LEVELS:
        sample += rng.sample(by_level[lv], min(args.per_level, len(by_level[lv])))
    # Weight of a fault: its level's share in the analysed subset over its share in the sample.
    weight = {}
    for lv in LEVELS:
        chosen = [f for f in sample if analysed[f][0] == lv]
        for f in chosen:
            weight[f] = (len(by_level[lv]) / len(analysed)) / (len(chosen) / len(sample))
    info["sample_levels"] = dict(collections.Counter(analysed[f][0] for f in sample))

    t2 = time.time()
    detects = detecting_patterns(record["netlist"], stil, n, sample, stems)
    info["detect_seconds"] = round(time.time() - t2, 1)
    tetramax_detected = {k: [] for k in range(n)}
    pairs = 0
    for f, ks in detects.items():
        if not ks:
            raise RuntimeError(f"{name}: pool fault {f} has no detecting pattern in the per-pattern run")
        for k in sorted(rng.sample(ks, min(args.max_patterns, len(ks)))):
            tetramax_detected[k].append(f)
            pairs += 1
    info["detecting_patterns_median"] = int(pd.Series([len(v) for v in detects.values()]).median()) if detects else 0
    t3 = time.time()
    random.seed(digest(f"{args.seed}:{name}"))
    frame = process_per_row(record, Path(args.tetramax_folder), gate_func, decl_re, name_re,
                            tetramax_detected=tetramax_detected)
    info["rows_seconds"] = round(time.time() - t3, 1)
    info["pairs"] = pairs
    info["rows"] = len(frame)
    info["dropped_by_fast_simulator"] = pairs - len(frame)
    if frame.empty:
        info["rejection"] = "No rows"
        return info, None, None
    fault_key = frame["fault"].map(lambda s: tuple(s.split(None, 1)))
    frame["difficulty"] = fault_key.map(lambda f: analysed[f][0])
    frame["random_detection_probability"] = fault_key.map(lambda f: float(analysed[f][1]["random_detection_probability"]))
    frame["random_trials"] = fault_key.map(lambda f: int(analysed[f][1]["random_trials"]))
    frame["difficulty_method"] = fault_key.map(lambda f: analysed[f][1]["probability_method"])
    frame["itc99_level_weight"] = fault_key.map(lambda f: float(weight[f]))
    for column in ("input_vector", "expected_output"):
        frame[column] = frame[column].map(json.dumps)
    frame["snapshot"] = "{}"
    frame["module_name"] = module_name

    if pure:
        comb = frame.copy()
        comb_id = netlist_identity(record["netlist"])
        comb["netlist_id"] = comb_id
        comb["circuit_id"] = digest(comb_id)
        comb["circuit_kind"] = "combinational"
        comb["scan_chain"] = None
        info.update(netlist_id=comb_id, structure_id=structure(record["netlist"])[0], faults=len(sample),
                    comb_rows=len(comb), seconds=round(time.time() - t0, 1))
        return info, None, comb
    if args.seq_only:
        # The combinational version comes from its own source (ITC'99 bNN_C.bench), not from the cut.
        seq = to_scan_view(frame.copy(), smap)
        seq_id = netlist_identity(smap.scan_netlist)
        seq["netlist_id"] = seq_id
        seq["circuit_id"] = digest(seq_id)
        info.update(cut_netlist_id=netlist_identity(record["netlist"]), netlist_id=seq_id,
                    structure_id=structure(record["netlist"])[0], faults=len(sample), seq_rows=len(seq),
                    seconds=round(time.time() - t0, 1))
        return info, seq, None
    comb, comb_netlist, comb_errors = combinational_rows(frame, record, src, gate_func, decl_re, name_re)
    info["comb_check_failures"] = comb_errors
    if comb_errors:
        raise ValueError(f"{name}: {comb_errors} combinational rows fail the check on the buffer-free netlist")
    cut_id = netlist_identity(record["netlist"])
    comb_id = netlist_identity(comb_netlist)
    comb["source_module_name"] = "c" + name[1:]
    comb["netlist_id"] = comb_id
    comb["circuit_id"] = digest(comb_id)
    comb["circuit_kind"] = "combinational"
    comb["scan_chain"] = None

    seq = to_scan_view(frame.copy(), smap)
    seq_id = netlist_identity(smap.scan_netlist)
    seq["netlist_id"] = seq_id
    seq["circuit_id"] = digest(seq_id)
    info.update(cut_netlist_id=cut_id, comb_netlist_id=comb_id, netlist_id=seq_id,
                structure_id=structure(record["netlist"])[0],
                faults=len(sample), seq_rows=len(seq), comb_rows=len(comb), seconds=round(time.time() - t0, 1))
    return info, seq, comb


def main() -> int:
    from fault_sim import _normalize_gate_func

    ap = argparse.ArgumentParser(description=__doc__.split("\n")[0])
    ap.add_argument("--build", required=True, type=Path, help="dataset_v5 build dir (seq_source.jsonl, seq_source.csv)")
    ap.add_argument("--tetramax-folder", required=True, type=Path)
    ap.add_argument("--out", required=True, type=Path)
    ap.add_argument("--difficulty-pool", type=int, default=400)
    ap.add_argument("--per-level", type=int, default=12)
    ap.add_argument("--max-patterns", type=int, default=16)
    ap.add_argument("--seed", type=int, default=42)
    ap.add_argument("--only", nargs="*", default=None, help="source module names to build")
    ap.add_argument("--tag", default="", help="prefix of the parquet file names, so sets can share a directory")
    ap.add_argument("--seq-only", action="store_true",
                    help="scan sources: write the sequential rows only (the combinational version has its own source)")
    args = ap.parse_args()

    sources = {s["module_name"]: s for s in map(json.loads, (args.build / "seq_source.jsonl").read_text().splitlines())
               if not s.get("rejection")}
    records = pd.read_csv(args.build / "seq_source.csv", keep_default_na=False).to_dict("records")
    gate_func = _normalize_gate_func(str(ROOT / "sim_config.json"))
    decl_re, name_re = _regexes()
    split_dir = args.out / "validation"
    split_dir.mkdir(parents=True, exist_ok=True)
    meta = args.out / "circuits.jsonl"
    done = {json.loads(l)["source_module_name"] for l in meta.read_text().splitlines()} if meta.exists() else set()
    with meta.open("a") as stream:
        for index, record in enumerate(records):
            name = record["module_name"]
            if name in done or (args.only and name not in args.only):
                continue
            try:
                info, seq, comb = build_circuit(index, record, sources[name], args, gate_func, decl_re, name_re)
            except (ValueError, RuntimeError, KeyError, OSError, subprocess.TimeoutExpired) as error:
                info, seq, comb = {"index": index, "source_module_name": name,
                                   "rejection": f"{type(error).__name__}: {error}"}, None, None
            if seq is not None:
                pq.write_table(pa.Table.from_pandas(seq, preserve_index=False),
                               split_dir / f"seq-{args.tag}{index:05d}.parquet")
            if comb is not None:
                pq.write_table(pa.Table.from_pandas(comb, preserve_index=False),
                               split_dir / f"comb-{args.tag}{index:05d}.parquet")
            stream.write(json.dumps(info) + "\n")
            stream.flush()
            print(json.dumps(info), flush=True)
    return 0


if __name__ == "__main__":
    sys.exit(main())
