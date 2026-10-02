"""Publish an audited v3 build to a private Hugging Face dataset repo.

Per-circuit shards are concatenated into ~ROWS_PER_FILE-row parquet files per split;
the dataset card is generated from split_manifest.json plus split_sweetspot.md.
"""
import argparse
import json
from pathlib import Path

import pyarrow as pa
import pyarrow.parquet as pq
from huggingface_hub import HfApi

from circuit_split import audit_dataset

ROWS_PER_FILE = 100_000


def consolidate(build, staging, split):
    paths = sorted((build / split).glob('*.parquet'))
    batches, rows, files = [], 0, []
    def flush():
        name = staging / 'data' / f'{split}-{len(files):05d}.parquet'
        pq.write_table(pa.concat_tables(batches, promote_options='none'), name)
        files.append(name)
    for path in paths:
        table = pq.read_table(path)
        batches.append(table)
        rows += table.num_rows
        if rows >= ROWS_PER_FILE:
            flush()
            batches, rows = [], 0
    if batches:
        flush()
    for i, name in enumerate(files):  # HF-style shard names.
        name.rename(name.with_name(f'{split}-{i:05d}-of-{len(files):05d}.parquet'))


def card(manifest, sweetspot, overlap):
    splits = manifest['splits']
    counts, groups, diff = manifest['row_counts'], manifest['circuit_groups'], manifest['difficulty_row_counts']
    levels = manifest['difficulty']['labels']
    rejected = {}
    for c in manifest['circuits']:
        if not c['rows']:
            reason = c['rejection'].split(':')[0] if ':' in c['rejection'] else c['rejection']
            rejected[reason] = rejected.get(reason, 0) + 1
    header = ['---', 'license: mit', 'pretty_name: ASAP7 Language of Test v3', 'task_categories:', '- text-generation',
              'tags:', '- atpg', '- fault-simulation', '- verilog', '- asap7', 'configs:', '- config_name: default',
              '  data_files:'] + [f'  - split: {s}\n    path: data/{s}-*' for s in splits] + ['---', '']
    difficulty_table = ['| split | circuit groups | rows | ' + ' | '.join(f'rows `{l}`' for l in levels) + ' |', '|' + '---|' * (3 + len(levels))]
    difficulty_table += [f"| {s} | {groups[s]:,} | {counts[s]:,} | " + ' | '.join(f'{diff[s][l]:,}' for l in levels) + ' |'
                         for s in splits]
    sets = overlap['splits']
    held_out = [s for s in splits if s != 'train']
    def seen(split, key):
        return f"{sets[split][key]['in_train_pct']:.1f}%"
    overlap_table = ['| held-out split | notion | count in split | % also in train |', '|---|---|---|---|']
    for split in held_out:
        for key in ('problem_exact', 'problem_structural', 'exact', 'graph', 'netlist_id', 'module', 'circuit_id'):
            overlap_table.append(f"| {split} | {overlap['identity_notions'][key]} | {sets[split][key]['count']:,} | {seen(split, key)} |")
    level_table = ['| split | difficulty | unique problems | netlists | % problems in train (exact / structural) | '
                   '% netlists in train (exact / structural) |', '|---|---|---|---|---|---|']
    for split in held_out:
        for level in levels:
            d = overlap['difficulty'][split][level]
            level_table.append(f"| {split} | `{level}` | {d['problems']:,} | {d['netlists']:,} | "
                               f"{d['problems_in_train_exact_pct']:.1f}% / {d['problems_in_train_structural_pct']:.1f}% | "
                               f"{d['netlists_in_train_exact_pct']:.1f}% / {d['netlists_in_train_structural_pct']:.1f}% |")
    problems = {s: sets[s]['problem_exact']['count'] for s in splits}
    audit = overlap['difficulty_audit']
    body = f"""# ASAP7 Language of Test — v3 (dual-verified, difficulty-labelled)

Stuck-at test-generation problems on ASAP7 (7 nm) combinational gate-level netlists from FreeSet RTL.
A **problem** is the tuple *(netlist, fault)*, where `fault` = stuck value + location net (e.g. `sa0 n27`); it can
serve as the record index. A **row** is a problem paired with one ATPG input vector that detects it
(`pattern_index`), with the expected good-machine outputs, a fault-simulation snapshot and templated
chat/reasoning fields — a problem therefore has one or more rows (one per verified detecting pattern).

## At a glance: are validation/test problems and netlists seen in training?

**No — 0.0% of validation and test problems and 0.0% of their netlists occur in train**, under exact identity *and*
under a name-independent structural identity (renamed nets/ports/instances do not make a netlist new). This holds
in every difficulty level. Validation and test are also disjoint from each other.
Measured on the published parquet contents by `split_overlap.py` (`split_overlap.json`):

{chr(10).join(overlap_table)}

Unique problems: train {problems['train']:,}, validation {problems['validation']:,}, test {problems['test']:,}.

Identity notions: *exact* = identical netlist text (plus identical fault string for problems); *normalized* = equal
after dropping comments/whitespace, statement order, top-module and instance names; *structural* = equal
Weisfeiler–Lehman hash of the cell-function graph (nets labelled PI/PO/internal, cells labelled by their truth table
over ordered inputs, direct wire aliases collapsed) — plus, for problems, the WL hash of the fault net and the stuck
value. WL equality is necessary for isomorphism, so the structural check can only over-report overlap; 0% means no
held-out netlist or problem is a renamed copy of a training one. Structural counts are lower than exact counts because
renamed duplicate netlists and symmetric fault sites (e.g. equivalent bits of a bus) collapse to one key.

### Held-out problems by difficulty

{chr(10).join(level_table)}

## Verification: every row is simulated natively by TetraMAX

1. **Pattern mapping.** PI/PO bits come from the original TetraMAX STIL `_pi`/`_po` signal groups
   (`mapping_version={manifest['mapping_version']}`); CSV and STIL patterns must agree bit-for-bit. ATPG uses X-fill:
   don't-care inputs and unknown outputs are `"x"`.
2. **TetraMAX (native, O-2018.06).** For every circuit, all ATPG patterns are loaded; the good machine must match
   every STIL-expected output (`#fail_pats=0`). Each pattern is then fault-simulated against the stuck-at-0/1 fault
   on **every declared net stem** (the net's unique native driver, not a sink branch). Only `DS` (detected by
   simulation) faults become candidates. This regenerates the per-pattern fault lists natively instead of reusing the
   text-translated pin-fault reports that v1 had to validate (those mapped branch faults onto stems, producing false
   detection claims).
3. **Snapshot (TetraMAX pin data).** For each detected (pattern, fault), `set_pindata -fault_sim_results` gives the
   native good/faulty value of every declared net, including constant tie-cell nets. Good-machine outputs must equal
   the STIL label, X positions included, and at least one primary output must differ definitely (0/1 vs 1/0);
   otherwise the whole circuit is rejected. The propagation path is the nets whose definite values differ.
4. `detected_faults` auxiliary claims are restricted to faults independently verified for the same pattern
   (`fault_claims_version={manifest['fault_claims_version']}`).

`verification_version={manifest['verification_version']}`. Totals: TetraMAX reported
{sum(c.get('tetramax_ds', 0) for c in manifest['circuits']):,} (pattern, stem fault) detections in accepted-or-rejected
circuits; {sum(c.get('tetramax_rows', 0) for c in manifest['circuits']):,} rows were built from them.

## Difficulty flag (`difficulty`)

A property of the problem *(netlist, fault)*: p = probability that one uniform random input vector detects the fault
(some primary output differs between good and faulty machine), by packed Boolean simulation of all primary inputs
(n scalar PI bits, bus bits counted individually):

* **n ≤ 16:** all 2^n input vectors (at most 2^16 = 65,536) — p is exact;
* **n > 16:** 2^16 = 65,536 uniform random vectors, seeded per circuit — p is an estimate.

Audited on every row: {audit.get('rows_ok', 0):,} of {sum(audit.values()):,} rows have `random_trials` = 2^n with
`difficulty_method = exhaustive` when n ≤ 16, and `random_trials` = 65,536 with `monte_carlo` when n > 16.

| label | random detection probability p |
|---|---|
| `easy` | p ≥ 1/4 |
| `medium` | 1/16 ≤ p < 1/4 |
| `hard` | 1/256 ≤ p < 1/16 |
| `very_hard` | 0 < p < 1/256 |
| `random_never_detects` | none of the 65,536 random vectors detects it (yet the row's ATPG vector does); only possible for n > 16 |

Extra columns: `random_detection_probability`, `random_trials`, `difficulty_method` (`exhaustive`/`monte_carlo`).
Monte Carlo band membership near a boundary is an estimate.

## Splits (circuit-disjoint)

Circuits sharing a module name, a normalized netlist, or a name-independent structure are grouped (transitively)
before splitting, so no group, netlist (exact, normalized or structural) or module name appears in more than one split.
Groups are stratified by size and by the hardest difficulty they contain, then assigned by a seeded hash
(seed {manifest['seed']}): validation {manifest['split_fractions']['validation']:.1%}, test {manifest['split_fractions']['test']:.1%} of circuit groups.

{chr(10).join(difficulty_table)}

### How the split sizes were chosen

{sweetspot}

## Provenance and exclusions

Source: `{Path(manifest['source_csv']).name}` (sha256 `{manifest['source_csv_sha256'][:16]}…`), circuits with
0 < instances < 100. {sum(1 for c in manifest['circuits'] if c['rows']):,} circuits accepted,
{manifest['rejected_circuits']:,} rejected (first failure per circuit): {', '.join(f'{k}: {v}' for k, v in sorted(rejected.items(), key=lambda kv: -kv[1]))}.
`split_manifest.json` lists every circuit, its split, per-difficulty fault counts, verification counters and shard checksums.

Caveats: stuck-at faults are modelled on net stems only (no branch faults). Grouping is structural, not Boolean
equivalence.
Validation/test contain circuits of all sizes; loaders with a prompt-length limit should filter by length rather than
assume every held-out circuit fits.
"""
    return '\n'.join(header) + body


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument('build')
    parser.add_argument('--repo', default='chrivasileiou/asap7-language-of-test-v3')
    parser.add_argument('--staging', required=True, help='NEW directory for the upload files')
    parser.add_argument('--dry_run', action='store_true')
    args = parser.parse_args()
    build, staging = Path(args.build).resolve(), Path(args.staging).resolve()
    manifest = audit_dataset(build)
    (staging / 'data').mkdir(parents=True, exist_ok=False)
    for split in manifest['splits']:
        consolidate(build, staging, split)
    sweetspot = (build / 'split_sweetspot.md').read_text()
    overlap = json.loads((build / 'split_overlap.json').read_text())
    (staging / 'README.md').write_text(card(manifest, sweetspot, overlap))
    (staging / 'split_overlap.json').write_text((build / 'split_overlap.json').read_text())
    (staging / 'split_manifest.json').write_text((build / 'split_manifest.json').read_text())
    (staging / 'split_sweetspot.md').write_text(sweetspot)
    if args.dry_run:
        print(f'Dry run; upload staged at {staging}')
        return
    api = HfApi()
    api.create_repo(args.repo, repo_type='dataset', private=True, exist_ok=True)
    if not api.dataset_info(args.repo).private:
        raise SystemExit(f'{args.repo} is public; refusing to upload')
    # Replace every previously published shard so no stale split files survive a re-publish.
    api.upload_folder(repo_id=args.repo, repo_type='dataset', folder_path=staging, delete_patterns=['data/*'],
                      commit_message='v3 dataset: dual-verified rows, difficulty, structure-disjoint splits')
    print(json.dumps(dict(repo=args.repo, row_counts=manifest['row_counts']), indent=2))


if __name__ == '__main__':
    main()
