"""Measure how much of validation/test is already present in train, for a built v3 dataset.

Problem = (netlist, fault), where fault = stuck value + location net; rows add the
ATPG pattern. Two identity notions are measured:
* exact: identical netlist text (and identical fault string for problems);
* structural: name-independent. Nets are nodes labelled PI/PO/internal, cells are
  nodes labelled by their Boolean function (truth table over ordered inputs), with
  direct wire aliases collapsed. A Weisfeiler-Lehman hash of this graph identifies a
  netlist up to renaming of nets, ports and instances; the WL hash of the fault net
  plus the stuck value identifies the fault location within it. WL equality is
  necessary (not sufficient) for isomorphism, so "structurally seen" can only be
  over-counted: a structural 0% means no train netlist/problem is an isomorphic copy.
Also audits difficulty provenance: all 2^n vectors when n <= 16 PIs, else 2^16 random.
"""
import argparse
from collections import defaultdict
import hashlib
import json
import multiprocessing as mp
from pathlib import Path
import sys

import networkx as nx
import pyarrow.parquet as pq

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / 'libatpgllm' / 'scripts' / 'eval'))
from fault_difficulty import Circuit  # noqa: E402

LEVELS = ['easy', 'medium', 'hard', 'very_hard', 'random_never_detects']
GATES = json.loads(Path(__file__).with_name('sim_config.json').read_text())['gate_funcs']
WL_ITERATIONS = 16


def structure(netlist):
    """(graph hash, {net name: node hash}, number of scalar PIs)."""
    circuit = Circuit(netlist, GATES)
    graph = nx.Graph()
    for net in set(circuit.alias.values()):
        graph.add_node(('net', net), label=('PI' if net in circuit.inputs else '')
                       + ('PO' if net in circuit.outputs else '') + 'net')
    for i, (dest, deps, lut, _) in enumerate(circuit.ops):
        gate = ('gate', i)
        graph.add_node(gate, label=f'lut{lut}')
        for j, dep in enumerate(deps):
            graph.add_edge(('net', dep), gate, label=f'in{j}')
        graph.add_edge(gate, ('net', dest), label='out')
    graph_hash = nx.weisfeiler_lehman_graph_hash(graph, 'label', 'label', WL_ITERATIONS)
    nodes = nx.weisfeiler_lehman_subgraph_hashes(graph, 'label', 'label', WL_ITERATIONS)
    return graph_hash, {n: nodes[('net', circuit.alias[n])][-1] for n in circuit.alias}, len(circuit.meta.input_nets)


def shard(path):
    split = path.parent.name
    table = pq.read_table(path, columns=['netlist', 'fault', 'difficulty', 'random_trials', 'difficulty_method',
                                         'module_name', 'netlist_id', 'circuit_id'])
    netlist = table.column('netlist')[0].as_py()
    exact = hashlib.sha256(netlist.encode()).hexdigest()
    try:
        graph_hash, node_hash, n_inputs = structure(netlist)
    except (ValueError, KeyError) as error:
        graph_hash, node_hash, n_inputs = 'unparsed:' + exact, {}, None
    problems, audit = {}, defaultdict(int)
    for fault, level, trials, method in zip(*(table.column(c).to_pylist() for c in
                                              ('fault', 'difficulty', 'random_trials', 'difficulty_method'))):
        stuck, net = fault.split(' ', 1)
        problems[fault] = (level, f"{graph_hash}|{node_hash.get(net, 'unmapped:' + net)}|{stuck}")
        expected = (2 ** n_inputs, 'exhaustive') if n_inputs is not None and n_inputs <= 16 else (65536, 'monte_carlo')
        audit['rows_ok' if n_inputs is not None and (trials, method) == expected else 'rows_bad'] += 1
    return dict(split=split, exact=exact, graph=graph_hash, module=table.column('module_name')[0].as_py(),
                netlist_id=table.column('netlist_id')[0].as_py(), circuit_id=table.column('circuit_id')[0].as_py(),
                rows=table.num_rows, problems=problems, audit=dict(audit), n_inputs=n_inputs)


def pct(part, whole):
    return round(100 * part / whole, 3) if whole else None


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument('build')
    parser.add_argument('--workers', type=int, default=16)
    args = parser.parse_args()
    build = Path(args.build)
    paths = sorted(build.glob('*/data-*.parquet'))
    with mp.Pool(args.workers) as pool:
        shards = pool.map(shard, paths, chunksize=8)
    splits = sorted({s['split'] for s in shards}, key=['train', 'validation', 'test'].index)
    sets = {s: defaultdict(set) for s in splits}
    per_level = {s: {l: defaultdict(set) for l in LEVELS} for s in splits}
    rows = defaultdict(int)
    audit = defaultdict(int)
    for s in shards:
        d = sets[s['split']]
        rows[s['split']] += s['rows']
        for key in ('exact', 'graph', 'module', 'netlist_id', 'circuit_id'):
            d[key].add(s[key])
        for fault, (level, structural) in s['problems'].items():
            for target in (d, per_level[s['split']][level]):
                target['problem_exact'].add((s['exact'], fault))
                target['problem_structural'].add(structural)
            per_level[s['split']][level]['exact'].add(s['exact'])
            per_level[s['split']][level]['graph'].add(s['graph'])
        for key, value in s['audit'].items():
            audit[key] += value
    names = dict(problem_exact='problems (exact netlist text + fault)',
                 problem_structural='problems (structural, name-independent)',
                 exact='netlists (exact text)', graph='netlists (structural, name-independent)',
                 netlist_id='netlists (normalized: comments/order/instance names ignored)',
                 module='module names', circuit_id='circuit groups')
    report = dict(rows=dict(rows), difficulty_audit=dict(audit), splits={}, difficulty={})
    for split in splits:
        report['splits'][split] = {k: dict(count=len(sets[split][k])) for k in names}
        for other in splits:
            if other != split:
                for k in names:
                    report['splits'][split][k][f'in_{other}_pct'] = pct(len(sets[split][k] & sets[other][k]), len(sets[split][k]))
        report['difficulty'][split] = {level: dict(
            problems=len(per_level[split][level]['problem_exact']),
            netlists=len(per_level[split][level]['exact']),
            problems_in_train_exact_pct=pct(len(per_level[split][level]['problem_exact'] & sets['train']['problem_exact']),
                                            len(per_level[split][level]['problem_exact'])),
            problems_in_train_structural_pct=pct(len(per_level[split][level]['problem_structural'] & sets['train']['problem_structural']),
                                                 len(per_level[split][level]['problem_structural'])),
            netlists_in_train_exact_pct=pct(len(per_level[split][level]['exact'] & sets['train']['exact']),
                                            len(per_level[split][level]['exact'])),
            netlists_in_train_structural_pct=pct(len(per_level[split][level]['graph'] & sets['train']['graph']),
                                                 len(per_level[split][level]['graph'])))
            for level in LEVELS}
    report['identity_notions'] = names
    report['unparsed_netlists'] = sum(s['graph'].startswith('unparsed:') for s in shards)
    report['unmapped_fault_nets'] = sum(v[1].split('|')[1].startswith('unmapped:') for s in shards for v in s['problems'].values())
    (build / 'split_overlap.json').write_text(json.dumps(report, indent=2) + '\n')
    print(json.dumps(report, indent=2))


if __name__ == '__main__':
    main()
