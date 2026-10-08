"""v3 build: TetraMAX-native rows (detections and net values), difficulty labels, train/validation/test.

Stage `circuits` (one SLURM array task per shard) writes staging parquet + metadata.
Stage `assemble` groups circuits, assigns circuit-disjoint splits, writes the manifest and audits.
"""
import json
import multiprocessing as mp
from pathlib import Path
import random
import subprocess
import sys
import time

import pandas as pd
import pyarrow as pa
import pyarrow.parquet as pq
from tqdm import tqdm

from circuit_split import audit_dataset, digest, file_digest, group_circuits, netlist_identity
from fault_claims import FAULT_CLAIMS_VERSION
from netlist_utils import verify_module_name
from pattern_mapping import MAPPING_VERSION, read_pattern_mapping
from split_overlap import structure
from tetramax_batch import detected_stem_faults

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / 'libatpgllm' / 'scripts' / 'eval'))
from fault_difficulty import Analyzer, difficulty_bin  # noqa: E402

VERIFICATION_VERSION = 'tetramax-stem-ds+native-pin-data-v2'
DIFFICULTY_SAMPLES, DIFFICULTY_EXACT_MAX_INPUTS = 65536, 16
# One row per alias of a detected stem: outputs tied to a constant net multiply rows
# (mksoc_map: 1,286 aliases x 205 patterns, ~120 GB per worker). v3's largest circuit had 52,054.
MAX_CIRCUIT_ROWS = 100_000
# fault_difficulty bands; an exhaustive zero contradicts a verified detecting pattern.
DIFFICULTY = {'easy_p>=0.25': 'easy', 'medium_0.0625<=p<0.25': 'medium',
              'hard_0.00390625<=p<0.0625': 'hard', 'very_hard_p<0.00390625': 'very_hard',
              'unresolved_zero_hits': 'random_never_detects'}
LEVELS = list(DIFFICULTY.values())
SPLITS = ('train', 'validation', 'test')


def _records(csv_dataset):
    records = []
    for chunk in pd.read_csv(csv_dataset, chunksize=100):
        # Same gate-count scope as the v1 repaired build.
        chunk = chunk[(chunk.num_instances > 0) & (chunk.num_instances < 100)]
        records.extend(chunk.to_dict('records'))
    if len({r['module_name'] for r in records}) != len(records):
        raise ValueError('Duplicate source module identifiers in input CSV')
    return records


def _circuit(item, tetramax_folder, gate_func, decl_re, name_re, seed):
    from final_dataset_creation import process_per_row
    index, record = item
    module_name, _ = verify_module_name(record['netlist'], record['module_name'])
    info = dict(index=index, source_module_name=record['module_name'], module_name=module_name,
                num_instances=int(record['num_instances']), rows=0)
    try:
        info['netlist_id'] = netlist_identity(record['netlist'])
    except ValueError as error:
        info['netlist_id'] = 'unsupported:' + digest(record['netlist'])
        info['rejection'] = f'ValueError: {error}'
        return info, None
    stil_path = tetramax_folder / record['module_name'] / 'simulation.stil'
    try:
        stil = stil_path.read_text()
        mapping = read_pattern_mapping(stil)
        if list(mapping.patterns) != list(range(len(mapping.patterns))):
            raise ValueError('STIL pattern labels are not 0..n-1 in file order')
        for attempt in range(3):  # Transient tool/license failures are retried, then reported.
            try:
                detected, info['tetramax_stem_faults'], snapshots = detected_stem_faults(record['netlist'], stil, len(mapping.patterns))
                break
            except (RuntimeError, subprocess.TimeoutExpired) as error:
                if attempt == 2:
                    info['rejection'] = f'TetraMAXToolError: {error}'
                    return info, None
                time.sleep(60 * (attempt + 1))
        info['tetramax_ds'] = sum(map(len, detected.values()))
        if info['tetramax_ds'] > MAX_CIRCUIT_ROWS:
            info['rejection'] = f"Too many rows: {info['tetramax_ds']} TetraMAX detections > {MAX_CIRCUIT_ROWS}"
            return info, None
        random.seed(digest(f"{seed}:{record['module_name']}"))
        frame = process_per_row(record, tetramax_folder, gate_func, decl_re, name_re,
                                tetramax_detected=detected, tetramax_values=snapshots)
    except (ValueError, KeyError, FileNotFoundError, pd.errors.ParserError) as error:
        info['rejection'] = f'{type(error).__name__}: {error}'
        return info, None
    info['tetramax_rows'] = len(frame)
    if frame.empty:
        info['rejection'] = 'No TetraMAX-detected rows'
        return info, None
    analyzer = Analyzer(config=Path(__file__).with_name('sim_config.json'), samples=DIFFICULTY_SAMPLES,
                        exact_max_inputs=DIFFICULTY_EXACT_MAX_INPUTS)
    faults = {f: analyzer.analyze({'netlist': record['netlist'], 'fault': f}) for f in frame['fault'].unique()}
    labels = {f: DIFFICULTY.get(difficulty_bin(row)) for f, row in faults.items()}
    frame = frame[frame['fault'].map(labels).notna()].copy()
    info['difficulty_rejected'] = info['tetramax_rows'] - len(frame)
    info['difficulty_errors'] = sorted({f"{difficulty_bin(r)}: {r.get('error', '')}" for f, r in faults.items() if labels[f] is None})[:5]
    if frame.empty:
        info['rejection'] = 'No rows with a difficulty label'
        return info, None
    frame['difficulty'] = frame['fault'].map(labels)
    frame['random_detection_probability'] = frame['fault'].map(lambda f: float(faults[f]['random_detection_probability']))
    frame['random_trials'] = frame['fault'].map(lambda f: int(faults[f]['random_trials']))
    frame['difficulty_method'] = frame['fault'].map(lambda f: faults[f]['probability_method'])
    for column in ('input_vector', 'expected_output'):
        frame[column] = frame[column].map(json.dumps)
    for key in ('netlist_id', 'module_name'):
        frame[key] = info[key]
    info['rows'] = len(frame)
    info['faults'] = {level: sum(labels[f] == level for f in frame['fault'].unique()) for level in LEVELS}
    info['stil_sha256'] = file_digest(stil_path)
    info['structure_id'] = structure(record['netlist'])[0]
    return info, frame


def build_shard(args, gate_func, decl_re, name_re):
    output = Path(args.output_dir).resolve()
    stage = output / 'staging'
    stage.mkdir(parents=True, exist_ok=True)
    metadata_path = output / f'circuits.shard{args.shard:03d}.jsonl'
    if metadata_path.exists():
        raise FileExistsError(metadata_path)  # Never mix a rerun with a partial shard.
    items = [(i, r) for i, r in enumerate(_records(args.csv_dataset)) if i % args.num_shards == args.shard]
    worker = _Worker(Path(args.tetramax_folder), gate_func, decl_re, name_re, args.seed)
    temporary = metadata_path.with_suffix('.tmp')
    with mp.Pool(args.workers) as pool, temporary.open('w') as stream:
        for info, frame in tqdm(pool.imap_unordered(worker, items), total=len(items), desc=f'Shard {args.shard}'):
            if frame is not None:
                pq.write_table(pa.Table.from_pandas(frame, preserve_index=False), stage / f"{info['index']:05d}.parquet")
            stream.write(json.dumps(info) + '\n')
            stream.flush()  # A crash must not lose finished circuits' records.
    temporary.rename(metadata_path)


class _Worker:
    def __init__(self, *args):
        self.args = args

    def __call__(self, item):
        return _circuit(item, *self.args)


def assign_splits(metadata, fractions, seed):
    """Circuit-group split, stratified by size and hardest difficulty present in the group.

    Within each stratum, groups are ordered by a seeded hash and assigned by
    quantile, so every stratum is represented proportionally in every split.
    """
    groups = {}
    for info in metadata:
        if info['rows']:
            groups.setdefault(info['circuit_id'], []).append(info)
    strata = {}
    for cid, members in groups.items():
        size = max(m['num_instances'] for m in members)
        size_bin = next(b for b in (4, 8, 16, 32, 64, 100) if size <= b)
        hardest = max(LEVELS.index(level) for m in members for level in LEVELS if m['faults'][level])
        strata.setdefault((size_bin, hardest), []).append(cid)
    assignment = {}
    for members in strata.values():
        members.sort(key=lambda cid: digest(f'{seed}:{cid}'))
        for j, cid in enumerate(members):
            q = (j + 0.5) / len(members)
            assignment[cid] = ('test' if q < fractions['test'] else
                               'validation' if q < fractions['test'] + fractions['validation'] else 'train')
    return assignment


def assemble(args):
    output = Path(args.output_dir).resolve()
    metadata = [json.loads(line) for path in sorted(output.glob('circuits.shard*.jsonl'))
                for line in path.read_text().splitlines()]
    if sorted(m['index'] for m in metadata) != list(range(len(_records(args.csv_dataset)))):
        raise ValueError('Shard metadata is incomplete or duplicated')
    metadata.sort(key=lambda m: m['index'])
    (output / 'INCOMPLETE').write_text('Do not train from this directory until assembly succeeds.\n')
    group_circuits(metadata)  # Rejected variants also establish identity.
    fractions = {'validation': args.validation_fraction, 'test': args.test_fraction}
    assignment = assign_splits(metadata, fractions, args.seed)
    counts = {split: 0 for split in SPLITS}
    difficulty_counts = {split: dict.fromkeys(LEVELS, 0) for split in SPLITS}
    shards = {}
    for split in SPLITS:
        (output / split).mkdir()
    for info in metadata:
        if not info['rows']:
            continue
        split = info['split'] = assignment[info['circuit_id']]
        staged = output / 'staging' / f"{info['index']:05d}.parquet"
        table = pq.read_table(staged)
        table = table.append_column('circuit_id', pa.array([info['circuit_id']] * table.num_rows))
        relative = f"{split}/data-{info['index']:05d}.parquet"
        pq.write_table(table, output / relative)
        staged.unlink()
        counts[split] += info['rows']
        for level, n in pd.Series(table.column('difficulty').to_pylist()).value_counts().items():
            difficulty_counts[split][level] += int(n)
        shards[relative] = {'sha256': file_digest(output / relative), 'rows': info['rows']}
    (output / 'staging').rmdir()
    rejected = [m for m in metadata if not m['rows']]
    manifest = dict(schema_version=2, splits=list(SPLITS), mapping_version=MAPPING_VERSION,
                    fault_claims_version=FAULT_CLAIMS_VERSION, verification_version=VERIFICATION_VERSION,
                    difficulty=dict(labels=LEVELS, random_samples=DIFFICULTY_SAMPLES,
                                    exhaustive_max_inputs=DIFFICULTY_EXACT_MAX_INPUTS,
                                    bands='easy p>=1/4; medium [1/16,1/4); hard [1/256,1/16); very_hard (0,1/256); '
                                          'random_never_detects: 0 hits in 65,536 uniform vectors'),
                    seed=args.seed, split_fractions=fractions,
                    source_csv=str(Path(args.csv_dataset).resolve()), source_csv_sha256=file_digest(args.csv_dataset),
                    row_counts=counts, difficulty_row_counts=difficulty_counts,
                    circuit_groups={s: len({c for c, v in assignment.items() if v == s}) for s in SPLITS},
                    rejected_circuits=len(rejected), circuits=metadata, shards=shards)
    (output / 'split_manifest.json').write_text(json.dumps(manifest, indent=2) + '\n')
    (output / 'INCOMPLETE').unlink()
    try:
        audit_dataset(output)
    except Exception:
        (output / 'INCOMPLETE').write_text('Final audit failed.\n')
        raise
    print(json.dumps(dict(row_counts=counts, circuit_groups=manifest['circuit_groups'],
                          rejected_circuits=len(rejected)), indent=2))
    return manifest
