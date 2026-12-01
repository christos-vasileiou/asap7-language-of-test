"""Netlist derivations of program entries (program_derivation, program_dataset.render_derivation)."""
import json
from pathlib import Path
import sys

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT))

import program_derivation as pd
from program_dataset import render_derivation
from program_format import Ports, parse_program

MUX = (ROOT / 'tests' / 'fixtures' / 'program_mux.v').read_text()   # o = s ? i2 : i1, inputs i1 i2 s
PORTS = Ports(('i1', 'i2', 's'), ('o',))


def test_three_valued_simulation_and_faults():
    logic = pd.Logic(MUX)
    good = logic.simulate('1x0')
    assert good['n2'] == 1 and good['o'] == 1          # s = 0 selects i1
    assert logic.simulate('xx1')['o'] == 'x'           # i2 unknown is selected
    assert logic.simulate('1x0', (('net', 'i1'), 0))['o'] == 0                   # stem fault
    assert logic.simulate('1x0', (('pin', 'U4', 'B2', 'i1'), 0))['o'] == 0       # branch fault on U4/B2
    assert logic.simulate('1x0', (('pin', 'U4', 'A2', 'i2'), 1))['o'] == 1       # branch not on the path
    assert logic.site('U4/B2') == ('pin', 'U4', 'B2', 'i1')
    assert logic.site('U3/Y') == ('net', 'n2') and logic.site('s') == ('net', 's')
    assert logic.cone('o') == {'i1', 'i2', 's'}


def test_pair_derivation_matches_the_circuit():
    logic = pd.Logic(MUX)
    d = pd.derive_pair(logic, '0x0', '1x0', ('str', 'i1'))
    assert d['launched'] and d['detected'] and d['observed'] == ['o']
    assert [g['instance'] for g in d['path']] == ['U4']
    sides = {n: v for _, n, v in d['path'][0]['side']}
    assert sides['s'] == '0' and sides['n2'] == '1'      # the other AND term is held off, n2 enables i1
    assert pd.check_against(d, {'T0': '0', 'T1': '1'})
    assert not pd.check_against(d, {'T0': '0', 'T1': '0'})
    text = pd.pair_text(0, d, 'str i1')
    assert 'In T0 = 0x0, i1 must be 0' in text and 'U4 (AO22x1_ASAP7_75t_R, input B2' in text
    # A pair that holds the site does not launch, and an x at the site blocks it.
    assert not pd.derive_pair(logic, '1x0', '1x0', ('str', 'i1'))['launched']
    assert not pd.derive_pair(logic, 'xx0', '1x0', ('str', 'i1'))['launched']


def test_vector_derivation_and_compression():
    logic = pd.Logic(MUX)
    d = pd.derive_vector(logic, '011', ('sa0', 'i2'))
    assert d['excited'] and d['detected'] and pd.check_against(d, {'v': '1'})
    assert pd.compress(['w[0]', 'w[1]', 'w[2]', 'w[4]', 'clk']) == 'w[2:0], w[4], clk'


def test_render_derivation_for_a_direct_row_and_a_response_repair():
    program = parse_program({'stuck-at': {}, 'transition': {
        '0': {'T0': ['0x0', '0'], 'T1': ['1x0', '1']}, '1': {'T0': ['x01', '0'], 'T1': ['x11', '1']}}}, PORTS)
    row = {'c_sa_after': 0.5, 'c_tf_after': 0.5}
    text, derivations = render_derivation(MUX, None, program, 'direct', row)
    assert len(derivations) == 2 and text.startswith('The netlist has 3 inputs, 1 output and 2 gates.')
    assert 'Pair 0 is written for' in text and 'Pair 1 is written for' in text
    wrong = parse_program({'stuck-at': {}, 'transition': {
        '0': {'T0': ['0x0', '1'], 'T1': ['1x0', '1']}, '1': {'T0': ['x01', '0'], 'T1': ['x11', '1']}}}, PORTS)
    row = {'c_sa_before': 0.5, 'c_tf_before': 0.5, 'c_sa_after': 0.5, 'c_tf_after': 0.5, 'report_before': ''}
    text, derivations = render_derivation(MUX, wrong, program, 'bad_responses', row)
    assert '1 stated output bit disagrees' in text and 'so o = 0, not 1.' in text and derivations == []


def test_derivations_do_not_depend_on_string_hashing():
    """Port maps and multi-output cells follow set order in fault_sim; derivations must not."""
    import os
    import subprocess
    adder = ('module add ( a, b, c, s, co ); input a, b, c; output s, co; wire n1, n2;\n'
             'FAx1_ASAP7_75t_R U1 ( .A(a), .B(b), .CI(c), .CON(n1), .SN(n2) );\n'
             'INVxp33_ASAP7_75t_R U2 ( .A(n1), .Y(co) );\nINVxp33_ASAP7_75t_R U3 ( .A(n2), .Y(s) );\nendmodule')
    code = ('import json, sys; sys.path.insert(0, %r); import program_derivation as p; '
            'l = p.Logic(sys.stdin.read()); print(json.dumps([l.order, p.derive_pair(l, "000", "100", ("str", "a"))]))'
            % str(ROOT))
    outs = {subprocess.run([sys.executable, '-c', code], input=adder, capture_output=True, text=True,
                           env={**os.environ, 'PYTHONHASHSEED': seed}, check=True).stdout for seed in ('1', '2', '3')}
    assert len(outs) == 1


def test_a_pair_used_for_a_stuck_at_fault_names_its_frame():
    """A pair whose vector is derived for a stuck-at fault says which vector, never "Stuck-at vector k"."""
    from program_dataset import pair_vector_text, relabel_pair_vectors
    logic = pd.Logic(MUX)
    d = {**pd.derive_vector(logic, '1x0', ('sa0', 'i1')), 'frame': 'T1'}
    full = pair_vector_text(pd.vector_text(0, d, 'sa0 i1'), 0, d)
    assert full.startswith('Pair 0 is used for a stuck-at fault: its T1 = 1x0 is written for sa0 i1.')
    short = pair_vector_text(pd.short_vector_text(0, d, 'sa0 i1'), 0, d)
    assert short.startswith('Pair 0 uses its T1 (1x0) for a stuck-at fault: it sets i1 to 1')
    old = pd.vector_text(0, d, 'sa0 i1').replace('Stuck-at vector', 'Pair', 1)   # the text built before 2026-11-05
    row = {'inputs': 'i1 i2 s', 'outputs': 'o', 'reasoning_content': 'Intro.\n' + old,
           'program_after': json.dumps({'stuck-at': {}, 'transition': {'0': {'T0': ['0x0', '0'], 'T1': ['1x0', '1']}}}),
           'derivation': json.dumps([{'entry': 'tf', 'index': 0, **{k: v for k, v in d.items() if k != 'frame'}}])}
    new = relabel_pair_vectors(row)
    assert new['reasoning_content'] == 'Intro.\n' + full and json.loads(new['derivation'])[0]['frame'] == 'T1'
    assert 'report' not in new['system_content']
