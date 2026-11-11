#!/usr/bin/env python3
"""Statistics and Hugging Face upload for dataset v5 (v4 combinational + full-scan sequential).

stats  Problems and circuits tables.
       * combinational: the published, independently verified v4 tables (problems/,
         circuits/ of the v4 HF snapshot), unchanged apart from added v5 columns;
       * sequential: recomputed per circuit exactly as analysis/analyze_v4.py does, on the
         build's own cut netlist (the Analyzer seed is the cut text's digest, so the
         recomputed random-pattern probability must equal the stored one bit for bit).
       Every circuit also gets the implicit-task fields: netlist (the model's view),
       scan_cells and spf (sequential), and atpg_patterns, the ATPG patterns as
       [{"inputs": {...}, "outputs": {...}}] in the model's names.
push   Consolidate the per-circuit shards per split, write the card and upload
       (private) to the given repo.
"""
from __future__ import annotations

import argparse
from collections import Counter
import hashlib
import json
import math
import multiprocessing as mp
from pathlib import Path
import random
import re
import sys

import pyarrow as pa
import pyarrow.parquet as pq

HERE = Path(__file__).resolve().parent
sys.path.insert(0, str(HERE))
sys.path.insert(0, str(HERE.parent / "libatpgllm" / "scripts" / "eval"))
from fault_difficulty import Circuit, apply_lut, digest, raw_netlist, wilson  # noqa: E402
from pattern_mapping import read_pattern_mapping  # noqa: E402

SAMPLES, EXACT_MAX_INPUTS = 65536, 16
BANDS = [("easy", 1 / 4), ("medium", 1 / 16), ("hard", 1 / 256)]
CELL = re.compile(r"^\s*(\w+)_ASAP7_75t_[A-Z]+\s+\S+\s*\(", re.M)
ROWS_PER_FILE = 100_000
_state: dict = {}


# ----------------------------------------------------------------------------- helpers (as analyze_v4)

def band(p, exact):
    if p == 0:
        return "random_never_detects" if not exact else "proven_undetectable"
    for name, edge in BANDS:
        if p >= edge:
            return name
    return "very_hard"


def family(cell):
    return re.sub(r"x(p)?\d+.*$", "", cell)


def exhaustive_inputs(n):
    trials = 1 << n
    mask = (1 << trials) - 1
    words = []
    for j in range(n):
        half = 1 << j
        block = ((1 << half) - 1) << half
        words.append(block * (mask // ((1 << (2 * half)) - 1)))
    return words


def faulty(circuit, good, site, stuck, mask):
    bad = dict(good)
    forced = mask if stuck else 0
    bad[site] = forced
    changed = {site} if good[site] != forced else set()
    for out, deps, lut, _ in circuit.ops:
        if out == site:
            continue
        if changed.intersection(deps):
            value = apply_lut(lut, [bad[n] for n in deps], mask)
            bad[out] = value
            if value != good[out]:
                changed.add(out)
    return bad


def _finite(v):
    return v if math.isfinite(v) else None


def _ports(netlist, kind):
    names = []
    for decl in re.findall(rf"\b{kind}\b([^;]*);", netlist):
        names += [x for x in re.split(r"[\s,]+", re.sub(r"\[[^\]]*\]", "", decl)) if x]
    return len(names)


def init(tokenizer, config):
    from transformers import AutoTokenizer
    _state["gates"] = json.loads(Path(config).read_text())["gate_funcs"]
    _state["tok"] = AutoTokenizer.from_pretrained(tokenizer)


def prompt_tokens(row, fault):
    user = row["user_content"].format(module_name=row["module_name"], fault=fault, netlist=row["netlist"],
                                      scan_chain=row.get("scan_chain", ""))
    text = _state["tok"].apply_chat_template([{"role": "system", "content": row["system_content"]},
                                              {"role": "user", "content": user}],
                                             add_generation_prompt=True, tokenize=False)
    return len(_state["tok"](text, add_special_tokens=False)["input_ids"])


def _patterns_from_stil(stil_text, input_nets, output_nets, map_in=None, map_out=None):
    m = read_pattern_mapping(stil_text)
    out = []
    for k in sorted(m.patterns):
        pi, po = m.patterns[k]
        iv = dict(zip(m.inputs, (int(b) if b != "X" else "x" for b in pi)))
        ov = dict(zip(m.outputs, (int(b) if b != "X" else "x" for b in po)))
        iv = map_in(iv) if map_in else {n: iv[n] for n in input_nets}
        ov = map_out(ov) if map_out else {n: ov[n] for n in output_nets}
        out.append({"inputs": iv, "outputs": ov})
    return out


# ----------------------------------------------------------------------------- sequential stats

def seq_shard(item):
    from dataset_v5 import _ScanMap
    path, build, tmax_dir, source = item
    split = path.parent.name
    table = pq.read_table(path)
    cols = {c: table.column(c).to_pylist() for c in table.column_names}
    first = {c: cols[c][0] for c in cols}
    name = first["source_module_name"]
    cut_text = next((build / "cut_netlists").glob(f"shard_*/{name}.v")).read_text()
    text = raw_netlist({"netlist": cut_text})
    smap = _ScanMap(source)
    circuit = Circuit(text, _state["gates"])
    n = len(circuit.inputs)
    exact = n <= EXACT_MAX_INPUTS
    trials = (1 << n) if exact else SAMPLES
    mask = (1 << trials) - 1
    if exact:
        values = dict(zip(circuit.inputs, exhaustive_inputs(n)))
    else:
        rng = random.Random(1729 ^ int(digest(text)[:16], 16))
        values = {nm: rng.getrandbits(trials) for nm in circuit.inputs}
    good = circuit.simulate(values, mask)
    qn, dn = set(source["ppi"].values()), set(source["ppo"].values())
    per_fault = {}
    for i, fault in enumerate(cols["fault"]):
        vector = json.loads(cols["input_vector"][i])
        outputs = json.loads(cols["expected_output"][i])
        e = per_fault.setdefault(fault, dict(rows=0, care=[], out_x=0, stored=(
            cols["difficulty"][i], cols["random_detection_probability"][i], cols["random_trials"][i],
            cols["difficulty_method"][i])))
        e["rows"] += 1
        e["care"].append(sum(v != "x" for v in vector.values()))
        e["out_x"] += sum(v == "x" for v in outputs.values())
    problems = []
    for fault, e in per_fault.items():
        stuck, net = int(fault[2]), fault.split(" ", 1)[1].strip()
        site = circuit.alias[net]
        bad = faulty(circuit, good, site, stuck, mask)
        activation = good[site] if stuck == 0 else mask ^ good[site]
        detection = 0
        for o in circuit.outputs:
            detection |= good[o] ^ bad[o]
        a, d = activation.bit_count(), detection.bit_count()
        p = d / trials
        label, sp, st, sm = e["stored"]
        ci = [p, p] if exact else wilson(d, trials)
        loc = ("flop_output" if net in qn else "flop_input" if net in dn else
               "primary_input" if site in circuit.inputs else "primary_output" if site in circuit.outputs else "internal")
        problems.append(dict(
            split=split, circuit_kind="sequential", source_module_name=name, module_name=first["module_name"],
            netlist_id=first["netlist_id"], circuit_id=first["circuit_id"],
            netlist_sha256=hashlib.sha256(first["netlist"].encode()).hexdigest(), fault=fault, stuck_at=stuck,
            fault_net=net, location_class=loc, num_inputs=len(smap.inputs({k: 0 for k in circuit.inputs})),
            num_outputs=len(smap.outputs({k: 0 for k in circuit.outputs})), num_flops=len(qn),
            gate_count=circuit.gate_count - 2 * len(qn) - len(source.get("tied", [])),
            site_depth=circuit.depth[site], distance_to_output=_finite(circuit.distance[site]),
            fanout=circuit.fanout[site], scoap_cc=_finite(circuit.cc[site][1 - stuck]),
            scoap_co=_finite(circuit.co[site]), difficulty=label, difficulty_method=sm, random_trials=st,
            random_activations=a, random_detections=d, activation_probability=a / trials,
            propagation_given_activation=(d / a) if a else None, random_detection_probability=sp,
            p_ci95_low=ci[0], p_ci95_high=ci[1], p_matches=(p == sp and trials == st), rows=e["rows"],
            care_bits_min=min(e["care"]), care_bits_mean=sum(e["care"]) / len(e["care"]),
            prompt_tokens=prompt_tokens(first, fault)))
    stil = (tmax_dir / name / "simulation.stil").read_text()
    pats = _patterns_from_stil(stil, None, None, smap.inputs, smap.outputs)
    cells = Counter(family(c) for c in CELL.findall(first["netlist"]))
    info = smap.info
    spf = (Path(source["circuit_dir"]) / f"{info['design_name']}.spf").read_text()
    circuit_row = dict(
        split=split, circuit_kind="sequential", source_module_name=name, module_name=first["module_name"],
        netlist_id=first["netlist_id"], circuit_id=first["circuit_id"], netlist_sha256=problems[0]["netlist_sha256"],
        num_inputs=problems[0]["num_inputs"], num_outputs=problems[0]["num_outputs"], num_flops=len(qn),
        num_input_ports=_ports(first["netlist"], "input"), num_output_ports=_ports(first["netlist"], "output"),
        gate_count=int(info["total_cell_count"]), num_nets=len(set(circuit.alias.values())),
        depth=max(circuit.depth[o] for o in circuit.outputs), reconvergent_gates=circuit.reconvergent_gates,
        cell_families=json.dumps(dict(cells)), netlist_chars=len(first["netlist"]),
        rows=table.num_rows, problems=len(per_fault), patterns=len(pats),
        method="exhaustive" if exact else "monte_carlo",
        input_bits_total=sum(len(json.loads(v)) for v in cols["input_vector"]),
        input_bits_care=sum(sum(v != "x" for v in json.loads(x).values()) for x in cols["input_vector"]),
        prompt_tokens_min=min(q["prompt_tokens"] for q in problems),
        prompt_tokens_max=max(q["prompt_tokens"] for q in problems),
        netlist=first["netlist"], scan_chain=first["scan_chain"], scan_cells=json.dumps(info["scan_cells"]),
        spf=spf, atpg_patterns=json.dumps(pats), tmax_test_coverage=info.get("tmax_test_coverage"))
    return circuit_row, problems


def v4_patterns(item):
    from tetramax_backend import SimulationNetlist
    rel, source_module_name, netlist, stil_dir = item
    model = SimulationNetlist(netlist)
    stil = (stil_dir / source_module_name / "simulation.stil").read_text()
    return source_module_name, json.dumps(_patterns_from_stil(stil, model.input_nets, model.output_nets))


def stats(args):
    v5, build, out = Path(args.v5), Path(args.build), Path(args.out)
    out.mkdir(parents=True, exist_ok=True)
    sources = {s["module_name"]: s for s in (json.loads(l) for l in (build / "seq_source.jsonl").read_text().splitlines())
               if not s.get("rejection")}
    tmax_dir = build / "tmax_out"
    paths = sorted(v5.glob("*/seq-*.parquet"), key=lambda p: -p.stat().st_size)
    items = [(p, build, tmax_dir, sources[pq.read_table(p, columns=["source_module_name"]).column(0)[0].as_py()])
             for p in paths]
    circuits, problems = [], []
    with mp.Pool(args.workers, initializer=init, initargs=(args.tokenizer, HERE / "sim_config.json")) as pool:
        for k, (c, ps) in enumerate(pool.imap_unordered(seq_shard, items)):
            circuits.append(c)
            problems.extend(ps)
            if k % 200 == 0:
                print(f"{k}/{len(items)} sequential circuits, {len(problems)} problems", flush=True)
    mism = sum(not q["p_matches"] for q in problems)
    # v4: published, verified tables; add v5 columns and the implicit-task fields.
    manifest = json.loads((v5 / "split_manifest.json").read_text())
    v4_names = {c["source_module_name"]: c for c in manifest["circuits"] if c.get("circuit_kind") == "combinational" and c.get("rows")}
    first_rows = {}
    for rel in manifest["shards"]:
        if "/data-" in rel:
            t = pq.read_table(v5 / rel, columns=["source_module_name", "netlist"]).slice(0, 1).to_pylist()[0]
            first_rows[t["source_module_name"]] = (rel, t["netlist"])
    with mp.Pool(args.workers) as pool:
        pats = dict(pool.imap_unordered(v4_patterns, [(r, s, n, Path(args.v4_stil)) for s, (r, n) in first_rows.items()]))
    hf4 = Path(args.v4_hf)
    v4p = pa.concat_tables([pq.read_table(f) for f in sorted((hf4 / "problems").glob("*.parquet"))]).to_pylist()
    v4c = pa.concat_tables([pq.read_table(f) for f in sorted((hf4 / "circuits").glob("*.parquet"))]).to_pylist()
    for q in v4p:
        q.update(circuit_kind="combinational", num_flops=0)
    for c in v4c:
        if c["source_module_name"] not in v4_names:
            raise ValueError(f"v4 HF circuit {c['source_module_name']} missing from the v5 manifest")
        rel, netlist = first_rows[c["source_module_name"]]
        c.update(circuit_kind="combinational", num_flops=0, netlist=netlist, scan_chain="", scan_cells="",
                 spf="", atpg_patterns=pats[c["source_module_name"]], tmax_test_coverage=None)
    if len(v4c) != len(v4_names):
        raise ValueError("v4 HF circuits table and v5 manifest disagree")
    for name, rows in (("problems", v4p + problems), ("circuits", v4c + circuits)):
        keys = list(dict.fromkeys(k for r in rows for k in r))
        for split in ("train", "validation", "test"):
            part = [{k: r.get(k) for k in keys} for r in rows if r["split"] == split]
            (out / name).mkdir(exist_ok=True)
            pq.write_table(pa.Table.from_pylist(part), out / name / f"{split}-00000-of-00001.parquet")
    summary = dict(sequential_circuits=len(circuits), sequential_problems=len(problems), sequential_p_mismatches=mism,
                   v4_circuits=len(v4c), v4_problems=len(v4p),
                   sequential_prompt_tokens_over_8192=sum(q["prompt_tokens"] > 8192 for q in problems))
    (out / "stats_summary.json").write_text(json.dumps(summary, indent=2) + "\n")
    print(json.dumps(summary, indent=2))
    if mism:
        raise SystemExit(f"{mism} sequential problems: recomputed p differs from the stored label")


# ----------------------------------------------------------------------------- push

def consolidate(v5, staging, split):
    paths = sorted((v5 / split).glob("*.parquet"))
    batches, rows, files = [], 0, []
    (staging / "data").mkdir(parents=True, exist_ok=True)

    def flush():
        name = staging / "data" / f"{split}-{len(files):05d}.parquet"
        pq.write_table(pa.concat_tables(batches, promote_options="none"), name)
        files.append(name)
    order = None
    for path in paths:
        table = pq.read_table(path)
        # v4 shards carry circuit_id before the v5 columns, sequential shards after them:
        # one canonical column order (same names and types required) for every file.
        if order is None:
            order = table.schema.names
        if set(table.schema.names) != set(order):
            raise ValueError(f"{path}: columns differ from {order}")
        table = table.select(order).replace_schema_metadata(None)
        batches.append(table)
        rows += table.num_rows
        if rows >= ROWS_PER_FILE:
            flush()
            batches, rows = [], 0
    if batches:
        flush()
    for i, name in enumerate(files):
        name.rename(name.with_name(f"{split}-{i:05d}-of-{len(files):05d}.parquet"))


def push(args):
    import shutil
    from huggingface_hub import HfApi
    from circuit_split import audit_dataset
    v5, stats_dir, staging = Path(args.v5), Path(args.stats), Path(args.staging)
    if not args.upload_only:
        # Consolidation holds ~100k-row tables in memory: run it on a compute node.
        audit_dataset(v5)
        if staging.exists():
            raise FileExistsError(staging)
        for split in ("train", "validation", "test"):
            consolidate(v5, staging, split)
        for name in ("problems", "circuits"):
            shutil.copytree(stats_dir / name, staging / name)
        shutil.copy2(v5 / "split_manifest.json", staging / "split_manifest.json")
        shutil.copy2(stats_dir / "stats_summary.json", staging / "stats_summary.json")
        (staging / "README.md").write_text(Path(args.card).read_text())
        (staging / "STAGED").write_text("complete\n")
        if args.stage_only:
            print(f"staged {staging}")
            return
    elif not (staging / "STAGED").exists():
        raise SystemExit(f"{staging} is not a completed staging folder")
    api = HfApi()
    api.create_repo(args.repo, repo_type="dataset", private=True, exist_ok=True)
    info = api.repo_info(args.repo, repo_type="dataset")
    if not info.private:
        raise SystemExit(f"{args.repo} exists and is public; refusing to upload")
    api.upload_large_folder(repo_id=args.repo, repo_type="dataset", folder_path=str(staging),
                            ignore_patterns=["STAGED", ".cache/**"])
    print(f"uploaded {staging} to {args.repo}")


# ----------------------------------------------------------------------------- card

def card(args):
    import pandas as pd
    v5, stats_dir = Path(args.v5), Path(args.stats)
    m = json.loads((v5 / "split_manifest.json").read_text())
    summ = json.loads((stats_dir / "stats_summary.json").read_text())
    P = pd.concat([pd.read_parquet(f) for f in sorted((stats_dir / "problems").glob("*.parquet"))])
    C = pd.concat([pd.read_parquet(f) for f in sorted((stats_dir / "circuits").glob("*.parquet"))])
    splits, levels = m["splits"], m["difficulty"]["labels"]
    kr, rc = m["kind_row_counts"], m["row_counts"]
    seqc = C[C.circuit_kind == "sequential"]
    seqp = P[P.circuit_kind == "sequential"]
    def cc(kind, s):
        return int(((C.circuit_kind == kind) & (C.split == s)).sum())
    rows_t = ["| split | rows (combinational) | rows (sequential) | rows total | circuits (comb.) | circuits (seq.) |",
              "|---|---|---|---|---|---|"]
    rows_t += [f"| {s} | {kr[s]['combinational']:,} | {kr[s]['sequential']:,} | {rc[s]:,} | {cc('combinational', s):,} | {cc('sequential', s):,} |" for s in splits]
    dif_t = ["| split | " + " | ".join(f"`{l}`" for l in levels) + " |", "|---" * (len(levels) + 1) + "|"]
    for s in splits:
        g = seqp[seqp.split == s]
        dif_t.append(f"| {s} | " + " | ".join(f"{int((g.difficulty == l).sum()):,}" for l in levels) + " |")
    loc = seqp.location_class.value_counts()
    def over(df, lim):
        return f"{(df.prompt_tokens > lim).mean():.1%}"
    tok_t = ["| kind | problems | > 8,192 tokens | > 14,336 tokens | median |", "|---|---|---|---|---|"]
    for kind in ("combinational", "sequential"):
        g = P[P.circuit_kind == kind]
        tok_t.append(f"| {kind} | {len(g):,} | {over(g, 8192)} | {over(g, 14336)} | {int(g.prompt_tokens.median()):,} |")
    ex = seqc.sort_values("gate_count").iloc[len(seqc) // 3]
    clock_patch = next((p for p in m.get("patches", []) if p.get("name") == "clock-keys-v1"), None)
    clock_note = "" if clock_patch is None else (
        f"5. Clock names (patch `clock-keys-v1`, {clock_patch['rows']:,} rows in {len(clock_patch['shards'])} circuits): "
        "the clock is the port that drives the flip-flop CLK pins (the SPF\n"
        "   `ScanMasterClock`). Rows of circuits whose clock is a one-bit bus (`clk[0]`) or a port the synthesis clock\n"
        "   pattern missed no longer list it as an input; a declared input that feeds nothing (an unused `clk`) is listed\n"
        "   as `x`. Only names changed: simulation, faults and expected outputs are the same.\n")
    text = f"""---
license: mit
pretty_name: ASAP7 Language of Test v5
language:
- en
task_categories:
- text-generation
tags:
- atpg
- test-generation
- fault-simulation
- stuck-at-faults
- scan
- dft
- verilog
- gate-level-netlist
- asap7
size_categories:
- 1M<n<10M
configs:
- config_name: default
  default: true
  data_files:
""" + "".join(f"  - split: {s}\n    path: data/{s}-*\n" for s in splits) + """- config_name: problems
  data_files:
""" + "".join(f"  - split: {s}\n    path: problems/{s}-*\n" for s in splits) + """- config_name: circuits
  data_files:
""" + "".join(f"  - split: {s}\n    path: circuits/{s}-*\n" for s in splits) + f"""---

# ASAP7 Language of Test v5

Stuck-at test generation problems on ASAP7 (7 nm) gate-level netlists synthesized from FreeSet RTL.
v5 is v4 (combinational circuits, unchanged rows and splits) plus **{len(seqc):,} full-scan sequential circuits**.
Every row is one (circuit, fault, ATPG pattern) problem: the netlist, a target stuck-at fault, a test
that detects it (care bits; `x` = don't care), the expected response and TetraMAX good/bad snapshots.

{chr(10).join(rows_t)}

## Sequential circuits: what the model sees

The netlist is the real scan netlist: mux-scan flip-flops (`SDFH*`, `SDFL*`, and plain `DFF*` cells loaded
through their D input) in one chain from `test_si` to `test_so`, `test_se` selecting shift mode. A test loads
every flip-flop through the chain, applies the primary inputs, pulses the clock once and shifts the captured
values out. In a row:

* `input_vector` names the primary inputs **and each flip-flop's QN net** (the value loaded into it);
* `expected_output` names the primary outputs **and each flip-flop's D net** (the value it captures);
* `test_si`, `test_se`, `test_so` and the clock never appear: the scan procedure sets them;
* a QN net may also be a primary output (RTL `output reg`); setting it loads the flip-flop that drives it.

`system_content` adds a paragraph explaining this, and `user_content` ends with `{{scan_chain}}`, a table of the
chain in shift order. Example (`{ex['source_module_name']}`):

```
{ex['scan_chain']}
```

Simulating these rows needs data_preprocessing at branch `seq-v5` or later: `fault_sim.prepare_netlist` returns a
`ScanModel` for a scan netlist and both simulators (`fast_fault_sim`, `tetramax_fault_sim`) accept vectors in the
names above.

## How the sequential half was built

1. FreeSet RTL whose earlier synthesis was sequential with at most 300 cells, 32 flip-flops and one clock
   (5,587 designs) was synthesized again with full scan: Design Compiler W-2024.09 with the ASAP7 SEQ library
   patched with Liberty `test_cell` groups (ASAP7 ships none), `compile_ultra -scan`, one chain, registers kept
   one to one with the RTL. Formality proved every kept netlist equivalent to its RTL with `test_se=0`.
2. TetraMAX DRC traced the chain; only designs whose chain holds every sequential cell were kept (full scan),
   again capped at 300 cells and 32 flip-flops, deduplicated by normalized netlist text.
3. ATPG, stem fault simulation, snapshots and difficulty use the v4 pipeline on an internal *cut view* (each
   flip-flop replaced by a pseudo input on its QN net and a pseudo output on its D net), then every name is
   mapped back. Difficulty samples primary inputs and flip-flop states uniformly (65,536 vectors, exhaustive up
   to 16 inputs).
4. The cut view was checked against real scan simulation in TetraMAX (load, capture, unload with the DC
   protocol): random tests, fault-by-fault detection, and sampled built rows, with no disagreement.
{clock_note}
**Not included: designs with asynchronous set/reset flip-flops, latches or negative-edge flip-flops (no full-scan
or verified mapping in ASAP7), tristate logic, more than one clock, and faults on the scan path itself
(SI/SE/chain wiring), which a chain test detects rather than a capture test.**

## Splits

v4 circuits keep their v4 split and `circuit_id`. Sequential circuits are grouped among themselves on module name,
netlist identity and structure. A group that shares any of these with a v4 circuit takes that circuit's v4 split;
a member that would carry a v4 identity into another split is dropped
({len(m.get('sequential_dropped_for_v4_identity', []))} dropped); the remaining groups are split 7.5% / 15% by size and
hardest-difficulty strata. The audit (`circuit_split.audit_dataset`) checks that no `circuit_id`, `netlist_id` or
`module_name` crosses splits.

Sequential circuits per split: {', '.join(f"{s} {cc('sequential', s):,} ({cc('sequential', s) / max(1, len(seqc)):.1%})" for s in splits)}.
Validation and test hold fewer sequential circuits than the 7.5% / 15% targets because many sequential designs
share a module name or structure with v4 training circuits (`top`, `counter`, `register`, ...) and must stay in train.

Sequential problems by difficulty:

{chr(10).join(dif_t)}

Sequential fault sites: {', '.join(f'{k} {v:,}' for k, v in loc.items())}.
Recomputing every sequential problem's random-pattern probability from the stored netlist reproduces the stored
label bit for bit ({summ['sequential_p_mismatches']} mismatches over {summ['sequential_problems']:,} problems).

## Prompt length (Granite 4.2 tokenizer, system + user with chat template)

{chr(10).join(tok_t)}

Sequential prompts are longer (netlist plus chain table). Filter with `prompt_tokens` in the `problems` config.

## Configs

* `default`: the rows (v4 columns plus `circuit_kind` and `scan_chain`).
* `problems`: one row per (circuit, fault): random-pattern activation and propagation, SCOAP, depth,
  `location_class` (sequential adds `flop_output` and `flop_input`), care bits, `prompt_tokens`.
* `circuits`: one row per circuit with structure statistics and the implicit-task fields: `netlist`,
  `scan_cells` and `spf` (sequential), and `atpg_patterns`, the TetraMAX ATPG patterns as
  `[{{"inputs": ..., "outputs": ...}}]` in the names above.

Built at data_preprocessing `seq-v5`; manifest `split_manifest.json` (`dataset_version` v5, `v5_version`
`{m.get('v5_version')}`).
"""
    Path(args.out).write_text(text)
    print(f"wrote {args.out}")


def main():
    ap = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    sub = ap.add_subparsers(dest="stage", required=True)
    p = sub.add_parser("stats")
    p.add_argument("--v5", required=True); p.add_argument("--build", required=True); p.add_argument("--out", required=True)
    p.add_argument("--v4-hf", required=True, help="v4 HF snapshot with problems/ and circuits/")
    p.add_argument("--v4-stil", required=True, help="v4 TetraMAX folder (<source_module_name>/simulation.stil)")
    p.add_argument("--tokenizer", required=True); p.add_argument("--workers", type=int, default=16)
    p = sub.add_parser("push")
    p.add_argument("--v5", required=True); p.add_argument("--stats", required=True); p.add_argument("--staging", required=True)
    p.add_argument("--card", required=True); p.add_argument("--repo", default="chrivasileiou/asap7-language-of-test-v5")
    p.add_argument("--stage-only", action="store_true", help="consolidate and stage, no upload (compute node)")
    p.add_argument("--upload-only", action="store_true", help="upload an existing staging folder (login node)")
    p = sub.add_parser("card")
    p.add_argument("--v5", required=True); p.add_argument("--stats", required=True); p.add_argument("--out", required=True)
    args = ap.parse_args()
    {"stats": stats, "push": push, "card": card}[args.stage](args)


if __name__ == "__main__":
    main()
