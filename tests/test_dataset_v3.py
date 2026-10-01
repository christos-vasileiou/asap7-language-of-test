from pathlib import Path
import sys

import pytest

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))
from dataset_v3 import LEVELS, assign_splits
from tetramax_batch import parse_uncollapsed


def test_equivalent_faults_inherit_representative_class():
    report = ''' sa0   NC   U4/B1
 sa0   --   U3/Y
 sa0   NO   s
 sa0   DS   z
 sa0   --   \\add_x_1/U77/CON
'''
    assert parse_uncollapsed(report) == {
        ('sa0', 'U4/B1'): 'NC', ('sa0', 'U3/Y'): 'NC', ('sa0', 's'): 'NO',
        ('sa0', 'z'): 'DS', ('sa0', 'add_x_1/U77/CON'): 'DS'}


def test_equivalent_fault_without_representative_is_rejected():
    with pytest.raises(ValueError):
        parse_uncollapsed(' sa1   --   n1\n')


def test_splits_are_group_disjoint_and_cover_every_stratum():
    metadata = []
    for i in range(400):
        faults = dict.fromkeys(LEVELS, 0)
        faults[LEVELS[i % len(LEVELS)]] = 1
        # Two variants per circuit group must land in the same split.
        for variant in range(2):
            metadata.append(dict(circuit_id=f'c{i}', rows=1, num_instances=1 + i % 90, faults=faults))
    metadata.append(dict(circuit_id='rejected', rows=0, num_instances=3, faults=dict.fromkeys(LEVELS, 0)))
    assignment = assign_splits(metadata, {'validation': 0.1, 'test': 0.2}, seed=1)
    assert set(assignment) == {f'c{i}' for i in range(400)}
    counts = {s: sum(v == s for v in assignment.values()) for s in ('train', 'validation', 'test')}
    assert abs(counts['test'] - 80) <= 12 and abs(counts['validation'] - 40) <= 12
    assert assignment == assign_splits(metadata, {'validation': 0.1, 'test': 0.2}, seed=1)
    for level in range(len(LEVELS)):
        assert {assignment[f'c{i}'] for i in range(level, 400, len(LEVELS))} == {'train', 'validation', 'test'}
