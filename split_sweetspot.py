"""Choose validation/test fractions for the v3 build from its circuit-stage metadata.

Conservative precision proxy: evaluation problems cluster within circuits, so a
detection rate is treated as having one independent observation per circuit
group (worst case p = 0.5): 95% CI half-width = 1.96 * sqrt(0.25 / groups).
Rare difficulty strata are concentrated in few circuits (random_never_detects
occurs in ~6% of groups), so a per-stratum circuit-level CI target would move
nearly all hard circuits out of training. Criteria instead (per candidate):
test half-width <= 6 points overall, and >= 15 circuit groups and >= 1,000
unique problems in every difficulty stratum (enough for a stratified eval with
circuit-bootstrap intervals); validation >= 90 groups and >= 5 groups per
stratum (checkpoint selection compares checkpoints on the same problems).
The recommendation is the feasible candidate keeping the most circuit groups
for training.
"""
import argparse
import itertools
import json
import math
from pathlib import Path

from circuit_split import group_circuits
from dataset_v3 import LEVELS, SPLITS, assign_splits


def half_width(groups):
    return 100 * 1.96 * math.sqrt(0.25 / groups) if groups else float('inf')


def evaluate(metadata, validation, test, seed):
    assignment = assign_splits(metadata, {'validation': validation, 'test': test}, seed)
    stats = {s: dict(groups=set(), rows=0, **{l: set() for l in LEVELS}, **{l + '_faults': 0 for l in LEVELS}) for s in SPLITS}
    for info in metadata:
        if info['rows']:
            s = stats[assignment[info['circuit_id']]]
            s['groups'].add(info['circuit_id'])
            s['rows'] += info['rows']
            for level in LEVELS:
                if info['faults'][level]:
                    s[level].add(info['circuit_id'])
                    s[level + '_faults'] += info['faults'][level]
    for s in stats.values():
        for key in ['groups'] + LEVELS:
            s[key] = len(s[key])
    t, v = stats['test'], stats['validation']
    feasible = (half_width(t['groups']) <= 6 and v['groups'] >= 90
                and all(t[l] >= 15 and t[l + '_faults'] >= 1000 and v[l] >= 5 for l in LEVELS))
    return stats, feasible


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument('output_dir')
    parser.add_argument('--seed', type=int, default=20260929)
    args = parser.parse_args()
    metadata = [json.loads(line) for path in sorted(Path(args.output_dir).glob('circuits.shard*.jsonl'))
                for line in path.read_text().splitlines()]
    metadata.sort(key=lambda m: m['index'])
    group_circuits(metadata)
    total_groups = len({m['circuit_id'] for m in metadata if m['rows']})
    print(f'Accepted circuits: {sum(1 for m in metadata if m["rows"])}, circuit groups: {total_groups}, '
          f'rows: {sum(m["rows"] for m in metadata)}\n')
    print('| val | test | train groups | train rows | val groups | test groups | test CI (all) | test CI (worst stratum) | '
          + ' | '.join(f'test groups/problems {l}' for l in LEVELS) + ' | feasible |')
    print('|' + '---|' * (9 + len(LEVELS)))
    best = None
    for validation, test in itertools.product((0.05, 0.075, 0.10), (0.10, 0.15, 0.175, 0.20, 0.225, 0.25)):
        stats, feasible = evaluate(metadata, validation, test, args.seed)
        t = stats['test']
        print(f"| {validation:.3f} | {test:.3f} | {stats['train']['groups']} | {stats['train']['rows']} | "
              f"{stats['validation']['groups']} | {t['groups']} | ±{half_width(t['groups']):.1f} | "
              f"±{max(half_width(t[l]) for l in LEVELS):.1f} | " + ' | '.join(f"{t[l]}/{t[l + '_faults']}" for l in LEVELS)
              + f" | {'yes' if feasible else 'no'} |")
        held_out = stats['validation']['groups'] + t['groups']
        if feasible and (best is None or held_out < best[0]):
            best = (held_out, validation, test, stats)
    if best is None:
        print('\nNo candidate meets the criteria.')
        return
    _, validation, test, stats = best
    print(f'\nRecommended: validation={validation}, test={test}')
    print(json.dumps({s: {k: v for k, v in stats[s].items()} for s in SPLITS}, indent=2))


if __name__ == '__main__':
    main()
