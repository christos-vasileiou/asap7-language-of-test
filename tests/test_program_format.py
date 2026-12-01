"""Program format, STIL views and the set logic of program_sim (no TetraMAX needed).

Licensed checks that reproduce the design probes run with RUN_TETRAMAX_TESTS=1.
"""
import json
import os
from pathlib import Path
import random
import sys

import pytest

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT))

from program_format import (EMPTY, Ports, Program, ProgramError, Vector, pair_stil, parse_program,
                            read_program_stil, static_stil, tool_call_text, user_prompt)
import program_sim as ps

MUX = (ROOT / 'tests' / 'fixtures' / 'program_mux.v').read_text()
PORTS = Ports(('i1', 'i2', 's'), ('o',))
# Section 3.3 of docs/proposals/TEST_PROGRAM_GENERATION.md (libatpgllm).
GOOD = {"stuck-at": {"0": ["100", "1"], "1": ["x01", "0"]},
        "transition": {"0": {"T0": ["0x0", "0"], "T1": ["1x0", "1"]},
                       "1": {"T0": ["1x0", "1"], "T1": ["0x0", "0"]},
                       "2": {"T0": ["x01", "0"], "T1": ["x11", "1"]},
                       "3": {"T0": ["x11", "1"], "T1": ["x01", "0"]},
                       "4": {"T0": ["010", "0"], "T1": ["011", "1"]},
                       "5": {"T0": ["011", "1"], "T1": ["010", "0"]},
                       "6": {"T0": ["100", "1"], "T1": ["101", "0"]},
                       "7": {"T0": ["101", "0"], "T1": ["100", "1"]}}}


def test_ports_follow_declarations():
    assert Ports.from_netlist(MUX) == PORTS


def test_round_trip_and_cycles():
    p = parse_program(json.dumps(GOOD), PORTS)
    assert p.cycles == 18 and p.entries == 10
    assert parse_program(p.dumps(), PORTS) == p
    assert parse_program(p.dumps(indent=True), PORTS) == p
    assert p.to_json() == GOOD
    labels = [label for label, _ in p.static_vectors()]
    assert labels[:2] == [('transition', 0, 'T0'), ('transition', 0, 'T1')]
    assert labels[-1] == ('stuck-at', 1)


@pytest.mark.parametrize('bad, message', [
    ('{"stuck-at": {}}', 'missing'),
    ('{"stuck_at": {}, "transition": {}}', 'unknown program keys'),
    ('{"stuck-at": {"1": ["100", "1"]}, "transition": {}}', 'without gaps'),
    ('{"stuck-at": {"0": ["10", "1"]}, "transition": {}}', 'has 2 bits'),
    ('{"stuck-at": {"0": ["1X0", "1"]}, "transition": {}}', 'only 0, 1 and x'),
    ('{"stuck-at": {}, "transition": {"0": {"T0": ["100", "1"]}}}', 'exactly "T0" and "T1"'),
    ('{"stuck-at": {"0": "100"}, "transition": {}}', 'two strings'),
    ('{"stuck-at": {}, "transition": {}', 'not valid JSON'),
])
def test_validation_messages(bad, message):
    with pytest.raises(ProgramError, match=message):
        parse_program(bad, PORTS)


def test_lists_are_accepted_as_sections():
    p = parse_program({'stuck-at': [['100', '1']], 'transition': []}, PORTS)
    assert p.stuck_at == (Vector('100', '1'),)


def test_static_and_pair_views_round_trip():
    p = parse_program(GOOD, PORTS)
    vectors = [v for _, v in p.static_vectors()]
    rows = read_program_stil(static_stil(PORTS, vectors), PORTS)
    assert [(r[1], r[2]) for r in rows] == [(v.inputs, v.outputs) for v in vectors]
    assert all(r[0] is None for r in rows)
    t1 = [b.outputs for _, b in p.transition]
    rows = read_program_stil(pair_stil(PORTS, p.transition, t1), PORTS)
    assert [(r[0], r[1], r[2]) for r in rows] == [(a.inputs, b.inputs, b.outputs) for a, b in p.transition]
    assert read_program_stil(static_stil(PORTS, []), PORTS) == []


def test_tetramax_stil_is_remapped_by_name():
    # TetraMAX writes buses MSB first; the program uses declaration order.
    ports = Ports(('a[0]', 'a[1]', 'b'), ('y',))
    text = static_stil(Ports(('b', 'a[1]', 'a[0]'), ('y',)), [Vector('10x', '1')])
    assert read_program_stil(text, ports) == [(None, 'x01', '1')]


def test_with_outputs_and_subset():
    p = parse_program(GOOD, PORTS)
    q = p.with_outputs(['x'] * 18)
    assert all(v.outputs == 'x' for _, v in q.static_vectors())
    assert p.subset([1], [0]).to_json() == {'stuck-at': {'0': ['100', '1']},
                                            'transition': {'0': GOOD['transition']['1']}}


def test_prompt_and_tool_call():
    p = parse_program(GOOD, PORTS)
    text = user_prompt('mux', 'mux', MUX, PORTS, p, 'REPORT', [{'round': 1, 'sa': 1, 'tf': .5, 'cycles': 18}])
    assert 'Inputs, in vector order (3): i1 i2 s' in text and 'round 1: stuck-at 100.0%' in text
    call = json.loads(tool_call_text(p, 'mux')[len('<tool_call>'):-len('</tool_call>')])
    assert parse_program(call['arguments']['program'], PORTS) == p
    empty = user_prompt('mux', 'mux', MUX, PORTS)
    assert empty.endswith('Write a complete test program for this netlist.') and 'program:' not in empty.lower()


def _fake_result(program, tf_sets, sa_sets):
    universe_tf = {f: 'NC' for s in tf_sets for f in s} | {('str', 'z'): 'NC'}
    universe_sa = {f: 'NC' for s in sa_sets for f in s}
    def model(key, universe, sets):
        found = set().union(*sets) if sets else set()
        return ps.ModelResult(key, universe, {f: f for f in universe}, [set(s) for s in sets],
                              {f: 'DT' if f in found else 'ND' for f in universe}, {f: 'NC' for f in universe})
    outputs = [v.outputs for _, v in program.static_vectors()]
    return ps.ProgramResult(PORTS, program, outputs, model('sa', universe_sa, sa_sets),
                            model('tf', universe_tf, tf_sets))


def _preserved(result, pairs, vectors):
    n = len(result.program.transition)
    tf = result.tf.detected(pairs)
    sa = result.sa.detected([2 * k for k in pairs] + [2 * k + 1 for k in pairs] + [2 * n + i for i in vectors])
    return tf == result.tf.detected() and sa == result.sa.detected()


def test_redundancy_prune_and_compact_preserve_detections():
    v = Vector('000', '0')
    program = Program((v, v), ((v, v), (v, v), (v, v)))
    a, b, c = ('str', 'a'), ('str', 'b'), ('stf', 'c')
    sa = [{('sa0', 'p')}, set(), {('sa0', 'p')}, {('sa1', 'q')}, set(), set(), {('sa1', 'q')}, {('sa0', 'r')}]
    result = _fake_result(program, [{a, b}, {b}, {a, c}], sa)
    # Pair 1 adds sa1 q first, so only stuck-at vector 0 is redundant in order.
    assert result.redundant() == ([], [0])
    assert result.tf.coverage() == pytest.approx(3 / 4)
    assert ps.prune(program, result).cycles == program.cycles - 1
    pairs, vectors = ps.compact_indices(result)
    assert _preserved(result, pairs, vectors)
    # Pair 1 is covered by pair 0 (b) and stuck-at vector 0 (sa1 q).
    assert 2 * len(pairs) + len(vectors) < program.cycles


def test_compact_never_drops_a_fault():
    rng = random.Random(3)
    tf_faults = [('str', f'n{i}') for i in range(30)]
    sa_faults = [('sa0', f'n{i}') for i in range(30)]
    v = Vector('000', '0')
    for _ in range(200):
        n_pairs, n_sa = rng.randint(1, 8), rng.randint(0, 5)
        program = Program((v,) * n_sa, ((v, v),) * n_pairs)
        tf = [set(rng.sample(tf_faults, rng.randint(0, 6))) for _ in range(n_pairs)]
        sa = [set(rng.sample(sa_faults, rng.randint(0, 4))) for _ in range(2 * n_pairs + n_sa)]
        result = _fake_result(program, tf, sa)
        pairs, vectors = ps.compact_indices(result)
        assert _preserved(result, pairs, vectors)
        pruned_pairs, pruned_vectors = result.redundant()
        assert _preserved(result, [k for k in range(n_pairs) if k not in pruned_pairs],
                          [i for i in range(n_sa) if i not in pruned_vectors])
        assert len(pairs) * 2 + len(vectors) <= program.cycles - result.redundant_cycles()


def test_length_grid_and_interpolation():
    assert ps.length_grid(10) == [2, 4, 8, 16, 32, 40]
    rates = {2: {'f': 1.0}, 8: {'f': 0.5}}
    assert ps.interpolate_miss(rates, 4)['f'] == pytest.approx(0.75)
    assert ps.interpolate_miss(rates, 1)['f'] == 1.0 and ps.interpolate_miss(rates, 64)['f'] == 0.5
    assert ps.weights({'f': 0.5})['f'] == pytest.approx(0.55)


def test_fault_report_parser_groups_equivalents():
    text = ' str   NO   U3/Y\n str   --   U3/A\n stf   DS   o\n sa0   DS   o\n'
    codes, reps = ps.parse_fault_report(text, ('str', 'stf'))
    assert codes == {('str', 'U3/Y'): 'NO', ('str', 'U3/A'): 'NO', ('stf', 'o'): 'DS'}
    assert reps[('str', 'U3/A')] == ('str', 'U3/Y')
    with pytest.raises(ValueError):
        ps.parse_fault_report(' str   QQ   a\n', ('str', 'stf'))


licensed = pytest.mark.skipif(os.environ.get('RUN_TETRAMAX_TESTS') != '1',
                              reason='Requires an explicitly authorized licensed TetraMAX run')


@licensed
def test_tetramax_mux_reports_match_the_design():
    good = ps.simulate_program(MUX, parse_program(GOOD, PORTS))
    assert (good.c_sa, good.c_tf, good.fidelity) == (1.0, 1.0, 1.0)
    assert good.tf_first() == [4, 4, 2, 2, 2, 2, 3, 3]
    assert good.sa_first() == [4, 7, 0, 0, 2, 3, 0, 0, 2, 1, 0, 0, 0, 3, 0, 0, 0, 0]
    assert good.redundant() == ([], [0, 1])
    flawed = dict(GOOD, **{'stuck-at': {'0': ['100', '1'], '1': ['0x1', '0']},
                           'transition': {k: v for k, v in GOOD['transition'].items() if int(k) < 6}})
    bad = ps.simulate_program(MUX, parse_program(flawed, PORTS))
    assert bad.response_errors() == [(('stuck-at', 1), 'o', '0', 'x')]
    assert round(bad.c_sa, 4) == round(19 / 22, 4) and round(bad.c_tf, 4) == round(16 / 22, 4)
    assert round(bad.sa.tetramax_coverage(), 4) == 0.9318
    report = ps.render_report(bad, 'mux')
    # Pair 0's T1 (1x0) detects sa0 n2, but its T0 also holds n2 at 1. No T1 is 101, which stf n2 needs.
    assert 'str n2 (3 equivalent)  not launched: T1 of pair 0 would detect it, but T0 does not hold the site at 0' in report
    assert 'stf n2 (3 equivalent)  not propagated: no T1 sets the final value and carries it to an output' in report
    assert 'sa1 n2 (3 equivalent)  reaches an output only as x' in report


@licensed
def test_tetramax_pairs_are_independent_and_x_masks():
    # Pair 0 ends with i1 = 0 and pair 1 starts with i1 = 1: no credit across pairs.
    p = parse_program({'stuck-at': {}, 'transition': {'0': {'T0': ['100', '1'], 'T1': ['000', '0']},
                                                      '1': {'T0': ['100', '1'], 'T1': ['100', '1']}}}, PORTS)
    r = ps.simulate_program(MUX, p)
    assert r.tf.final[('str', 'i1')] == 'ND' and r.tf.final[('stf', 'i1')] == 'DT'
    assert ('not launched: T1 of pair 1 would detect it, but T0 does not hold the site at 0'
            in ps.render_report(r, 'mux'))
    assert 'stf U4/Y' not in ps.render_report(r, 'mux') or 'stf o' not in ps.render_report(r, 'mux')
    # A stated x over a known output is an error, and so is a value where the good machine is X.
    q = parse_program({'stuck-at': {'0': ['0x0', 'x'], '1': ['x00', '1']}, 'transition': {}}, PORTS)
    r = ps.simulate_program(MUX, q)
    assert r.good_outputs == ['0', 'x'] and len(r.response_errors()) == 2


@licensed
def test_tetramax_topoff_reference_and_empty_program():
    empty = ps.simulate_program(MUX, EMPTY)
    assert empty.c_sa == 0 and empty.c_tf == 0 and len(empty.sa.testable) == 22
    start = parse_program({'stuck-at': {}, 'transition': {'0': GOOD['transition']['0']}}, PORTS)
    full = ps.topoff(MUX, start)
    assert full.transition[0] == start.transition[0]
    r = ps.simulate_program(MUX, full)
    assert (r.c_sa, r.c_tf, r.fidelity) == (1.0, 1.0, 1.0)
    reference, rr, small, rs = ps.reference_programs(MUX)
    assert (rs.c_sa, rs.c_tf) == (1.0, 1.0) and small.cycles <= reference.cycles


@licensed
def test_tetramax_circuit_without_testable_transition_faults():
    # Outputs tied to a constant (v4 circuits 344_keyboard, 2868_top): run_fault_sim refuses
    # a fault list with no testable fault, so the simulator must not call it.
    tied = 'module tied ( a, y ); input a; output y; TIEHIx1_ASAP7_75t_R U1 ( .H(y) ); endmodule'
    ports = Ports(('a',), ('y',))
    r = ps.simulate_program(tied, parse_program({'stuck-at': {'0': ['x', '1']},
                                                 'transition': {'0': {'T0': ['0', '1'], 'T1': ['1', '1']}}}, ports))
    assert not r.tf.testable and r.c_tf == 1.0 and r.sa.testable and r.c_sa == 1.0
    reference = ps.topoff(tied)
    assert not reference.transition and ps.simulate_program(tied, reference).c_sa == 1.0
