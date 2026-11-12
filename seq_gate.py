#!/usr/bin/env python3
"""Equivalence gate for the v5 cut view: real TetraMAX scan simulation vs. the cut netlist.

calibrate  For a few circuits and random fully specified tests, write real scan STIL
           under every shift-order / inversion convention and keep the conventions
           whose TetraMAX good-machine simulation fails no measure. Exactly one
           convention must survive on every circuit.
check      With fixed conventions, for N circuits: random tests must pass good-machine
           simulation, and for sampled faults the cut-view detection (Python fault
           simulation of the same test) must equal the real scan detection.

Expected values come from the Python simulator (fast_fault_sim) on the cut view, so
the comparison is between two independent simulators.
"""
from __future__ import annotations

import argparse
import itertools
import json
import os
import random
import re
import subprocess
import sys
import tempfile
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent))
from fault_sim import OptimizedNetlist, fast_fault_sim  # noqa: E402
from scan_view import XOR_SPECS, cut_view, scan_cells_from_netlist, scan_patterns  # noqa: E402
from tetramax_backend import configuration, tcl_word  # noqa: E402

TCL = Path(__file__).resolve().parent / "scripts" / "tmax_scan_sim.tcl"
SIM_CONFIG = Path(__file__).resolve().parent / "sim_config.json"
DECL_RE = re.compile(r"""^\s*(?P<kind>input|output|inout|wire|reg)\b\s*(?P<packed>\[\s*\d+\s*:\s*\d+\s*\])?\s*(?P<rest>[^;]+);""",
                     re.VERBOSE | re.MULTILINE)
NAME_RE = re.compile(r"""^\s*(?P<name>(?:\\[^\s]+)|(?:[A-Za-z_]\w*))\s*(?P<unpacked>\[\s*\d+\s*:\s*\d+\s*\])?\s*$""", re.VERBOSE)
SIM_RE = re.compile(r"Simulation completed: #patterns=(\d+), #fail_pats=(\d+)\(\d+\), #failing_meas=(\d+)")


class Circuit:
    def __init__(self, cdir: Path):
        self.dir = cdir
        self.info = json.loads((cdir / "info.json").read_text())
        self.top = self.info["design_name"]
        self.netlist_path = cdir / f"{self.top}.v"
        self.spf = (cdir / f"{self.top}.spf").read_text()
        self.cells = self.info["scan_cells"]
        # The clock drives the flop CLK pins (the SPF ScanMasterClock); info.json's DC
        # create_clock name can differ (patch clock-keys-v1).
        self.clocks = scan_cells_from_netlist(self.netlist_path.read_text())[1]
        self.cut = cut_view(self.netlist_path.read_text(), self.cells, self.clocks)
        self.model = OptimizedNetlist(self.cut.netlist, str(SIM_CONFIG), DECL_RE, NAME_RE)
        # `assign a = b;` aliases have no native driver; fault the stem, as the runtime
        # simulator does (tmax_vector_fault_sim.tcl resolves POs to their stem driver).
        self.alias = dict(re.findall(r"assign\s+(\S+?)\s*=\s*(\S+?)\s*;", self.netlist_path.read_text()))

    def stem(self, net: str) -> str:
        seen = set()
        while net in self.alias and net not in seen:
            seen.add(net)
            net = self.alias[net]
        return net

    def simulate(self, cut_inputs: dict, fault: str | None = None):
        """(good outputs in model view, detected?) for a cut-view input vector."""
        probe = fault or f"sa0 {self.model.input_nets[0]}"
        sim = fast_fault_sim(cut_inputs, {n: 0 for n in self.model.output_nets}, probe, self.model, str(SIM_CONFIG))
        good, bad = sim["Good Machine"], sim["Bad Machine"]
        outs = {n: good.get(n) for n in self.model.output_nets}
        outs = {k: (v if v in (0, 1) else "x") for k, v in outs.items()}
        detected = any(good.get(n) in (0, 1) and bad.get(n) in (0, 1) and good.get(n) != bad.get(n)
                       for n in self.model.output_nets)
        return self.cut.to_scan_outputs(outs), detected

    def random_test(self, rng: random.Random):
        cut_inputs = {n: rng.randint(0, 1) for n in self.model.input_nets}
        expected, _ = self.simulate(cut_inputs)
        return self.cut.to_scan_inputs(cut_inputs), expected, cut_inputs


def run_tmax(c: Circuit, stil: str, fault_net: str = "", stuck: int = 0, timeout: int = 900) -> dict:
    binary, libraries = configuration()
    fault_net = c.stem(fault_net) if fault_net else fault_net
    with tempfile.TemporaryDirectory(prefix="v5gate_") as run:
        run = Path(run)
        (run / "patterns.stil").write_text(stil)
        values = {"verilog_file": c.netlist_path, "top_module": c.top, "spf_file": c.dir / f"{c.top}.spf",
                  "stil_file": run / "patterns.stil", "fault_net": fault_net, "stuck_at": stuck}
        req = "\n".join(f"set {k} {tcl_word(v)}" for k, v in values.items())
        req += "\nset cell_libraries [list " + " ".join(tcl_word(v) for v in libraries) + "]\n"
        (run / "request.tcl").write_text(req)
        p = subprocess.run([binary, "-shell", "-nostartup", str(TCL)], cwd=run, capture_output=True, text=True,
                           timeout=timeout, env={**os.environ, "REQUEST_FILE": str(run / "request.tcl")})
        if (run / "error.txt").exists():
            return {"error": ((run / "error.txt").read_text().strip() or "tmax error") + " | " + " | ".join(l.strip() for l in p.stdout.splitlines() if l.strip().startswith("Error"))[:400]}
        log = (run / "good_simulation.log").read_text() if (run / "good_simulation.log").exists() else p.stdout
        m = SIM_RE.search(log)
        res = {"patterns": int(m[1]), "fail_pats": int(m[2]), "failing_meas": int(m[3])} if m else {"error": "no sim summary: " + log[-300:]}
        if fault_net and (run / "result.tsv").exists():
            res["fault_status"] = [l.split("\t")[1] for l in (run / "result.tsv").read_text().split("\n") if l.startswith("fault_status")]
        return res


def calibrate(circuits: list[Circuit], n_tests: int, seed: int) -> dict:
    surviving = None
    report = {}
    for c in circuits:
        rng = random.Random(f"{seed}:{c.dir.name}")
        tests = [c.random_test(rng)[:2] for _ in range(n_tests)]
        clock = c.clocks[0]
        ok = set()
        for shift, ls, us in itertools.product(("far", "near"), XOR_SPECS, XOR_SPECS):
            r = run_tmax(c, scan_patterns(c.spf, c.cells, tests, clock, shift, ls, us))
            if "error" not in r and r["fail_pats"] == 0 and r["patterns"] == n_tests:
                ok.add((shift, ls, us))
            if "error" in r and not report.get(c.dir.name):
                report[c.dir.name] = r["error"]
        print(f"{c.dir.name}: {len(c.cells)} flops, {len(ok)} conventions pass: {sorted(ok)[:6]}", flush=True)
        surviving = ok if surviving is None else surviving & ok
    return {"surviving": sorted(surviving or []), "errors": report}


def check(circuits: list[Circuit], conv: tuple, n_tests: int, n_faults: int, seed: int) -> dict:
    shift, ls, us = conv
    out = {"circuits": 0, "good_fail": [], "fault_checks": 0, "fault_mismatch": [], "errors": []}
    for c in circuits:
        rng = random.Random(f"{seed}:{c.dir.name}")
        clock = c.clocks[0]
        tests = [c.random_test(rng) for _ in range(n_tests)]
        r = run_tmax(c, scan_patterns(c.spf, c.cells, [t[:2] for t in tests], clock, shift, ls, us))
        out["circuits"] += 1
        if r.get("error"):
            out["errors"].append((c.dir.name, r["error"])); continue
        if r["fail_pats"]:
            out["good_fail"].append((c.dir.name, r["fail_pats"], r["failing_meas"]))
        # Real nets only (QN nets included, synthetic cut nets excluded).
        nets = sorted({n for n in c.model.net_dependencies} | set(c.model.input_nets))
        nets = [n for n in nets if not c.cut.synthetic(n)]
        nets = [c.cut.ppi.get(n, n) for n in nets]
        for _ in range(n_faults):
            scan_in, expected, cut_in = rng.choice(tests)
            net, stuck = rng.choice(nets), rng.randint(0, 1)
            cut_net = next((p for p, q in c.cut.ppi.items() if q == net), None)
            # A QN net is driven by its cut buffer; fault the buffer output (the real net).
            _, det_cut = c.simulate(cut_in, f"sa{stuck} {net}")
            rr = run_tmax(c, scan_patterns(c.spf, c.cells, [(scan_in, expected)], clock, shift, ls, us), net, stuck)
            out["fault_checks"] += 1
            if rr.get("error"):
                out["errors"].append((c.dir.name, net, rr["error"])); continue
            status = rr.get("fault_status", [])
            if "DI" in status:  # scan-path fault: detected through the shift by every pattern
                out["implied_by_chain"] = out.get("implied_by_chain", 0) + 1
                out["implied_cut_detected"] = out.get("implied_cut_detected", 0) + int(det_cut)
                continue
            det_scan = any(s == "DS" for s in status)
            if det_scan != det_cut:
                out["fault_mismatch"].append((c.dir.name, f"sa{stuck} {net}", det_cut, det_scan, rr.get("fault_status")))
        print(f"{c.dir.name}: good_fail={r['fail_pats']} checks={out['fault_checks']} mismatches={len(out['fault_mismatch'])}", flush=True)
    return out


def check_rows(v5_seq: Path, staging: Path, conv: tuple, per_circuit: int, seed: int) -> dict:
    """Built dataset rows (model view, x allowed) through real scan simulation.

    For each sampled row: TetraMAX must reproduce every specified expected bit
    (POs at capture, D nets at unload) and detect the row's fault (DS, or DI for a
    fault on the scan path). This checks dataset_v5's key mapping, not scan_view's.
    """
    import pyarrow.parquet as pq
    shift, ls, us = conv
    out = {"rows": 0, "good_fail": [], "not_detected": [], "implied_by_chain": 0, "errors": []}
    for f in sorted(staging.glob("seq-*.parquet")):
        frame = pq.read_table(f, columns=["source_module_name", "input_vector", "expected_output", "fault"]).to_pandas()
        name = frame["source_module_name"].iloc[0]
        ex, top = name[1:].split("_", 1)
        c = Circuit(v5_seq / "circuits" / f"{ex}_{top}")
        rng = random.Random(f"{seed}:{name}")
        for i in rng.sample(range(len(frame)), min(per_circuit, len(frame))):
            row = frame.iloc[i]
            iv, eo = json.loads(row["input_vector"]), json.loads(row["expected_output"])
            stuck, net = row["fault"].split(None, 1)
            stil = scan_patterns(c.spf, c.cells, [(iv, eo)], c.clocks[0], shift, ls, us)
            r = run_tmax(c, stil, net, int(stuck[2]))
            out["rows"] += 1
            if r.get("error"):
                out["errors"].append((name, row["fault"], r["error"])); continue
            if r["fail_pats"]:
                out["good_fail"].append((name, row["fault"], r["failing_meas"]))
            status = r.get("fault_status", [])
            if "DI" in status:
                out["implied_by_chain"] += 1
            elif "DS" not in status:
                out["not_detected"].append((name, row["fault"], status))
        print(f"{name}: rows={out['rows']} good_fail={len(out['good_fail'])} not_detected={len(out['not_detected'])}", flush=True)
    return out


def main() -> int:
    ap = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    ap.add_argument("mode", choices=["calibrate", "check", "rows"])
    ap.add_argument("--staging", type=Path)
    ap.add_argument("--per-circuit", type=int, default=5)
    ap.add_argument("v5_seq", type=Path)
    ap.add_argument("--circuits", nargs="*", help="circuit dir names; default: seeded sample")
    ap.add_argument("--sample", type=int, default=3)
    ap.add_argument("--tests", type=int, default=8)
    ap.add_argument("--faults", type=int, default=10)
    ap.add_argument("--conv", nargs=3, metavar=("SHIFT", "LOAD", "UNLOAD"))
    ap.add_argument("--seed", type=int, default=20261110)
    ap.add_argument("--out", type=Path)
    args = ap.parse_args()
    if args.mode == "rows":
        res = check_rows(args.v5_seq, args.staging, tuple(args.conv), args.per_circuit, args.seed)
        print(json.dumps(res, indent=1, default=str))
        if args.out:
            args.out.write_text(json.dumps(res, indent=1, default=str))
        return 0
    names = args.circuits or sorted(p.name for p in (args.v5_seq / "circuits").iterdir())
    if not args.circuits:
        names = random.Random(args.seed).sample(names, min(args.sample, len(names)))
    circuits, skipped = [], []
    for n in names:
        try:
            circuits.append(Circuit(args.v5_seq / "circuits" / n))
        except ValueError as e:
            skipped.append((n, str(e)))
    res = calibrate(circuits, args.tests, args.seed) if args.mode == "calibrate" else \
        check(circuits, tuple(args.conv), args.tests, args.faults, args.seed)
    res["skipped"] = skipped
    print(json.dumps(res, indent=1, default=str))
    if args.out:
        args.out.write_text(json.dumps(res, indent=1, default=str))
    return 0


if __name__ == "__main__":
    sys.exit(main())
