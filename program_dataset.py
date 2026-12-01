"""Build ``dataset-test-program-v1`` (docs/proposals/TEST_PROGRAM_GENERATION.md, Section 5).

For every circuit of the v4 manifest, with the v4 split unchanged:

1. reference and compact reference programs from TetraMAX top-off ATPG;
2. a pool of random fully specified pairs, simulated once, which gives the
   miss rate m_f(L) of every fault on a doubling grid of test cycles and the
   reward weights at the reference length;
3. rows: one memoryless transition (state program and its real report ->
   target program) per row kind and seed, with templated reasoning.

Work is resumable: each circuit writes ``work/<source_module>.json`` and is
skipped when that file exists with the current simulator fingerprint.
``assemble`` writes parquet shards, circuit files and ``program_manifest.json``.

    python program_dataset.py build --v4 ../data/freeset/dataset...v4 \\
        --netlists ../data/freeset/v4_source/netlists --stil ../data/freeset/v4_source/out \\
        --out ../data/freeset/dataset-test-program-v1 --workers 8
    python program_dataset.py assemble --out ../data/freeset/dataset-test-program-v1
"""
from __future__ import annotations

import argparse
from concurrent.futures import ProcessPoolExecutor, as_completed
import hashlib
import json
import os
from pathlib import Path
import random
import re
import sys
import time
import traceback

from circuit_split import netlist_identity
from program_format import (EMPTY, FORMAT_VERSION, SA_KEY, NETLIST_SYSTEM_PROMPT, SYSTEM_PROMPT, TOOL_NAME, Ports, Program,
                            Vector, parse_program, read_program_stil, tool_call_text, user_prompt)
import program_sim as ps

DATASET_NAME = 'dataset-test-program-v1'
SCHEMA_VERSION = 1
KINDS = ('direct', 'truncated', 'random_start', 'broken_init', 'stuck_at_only', 'bad_responses',
         'padded', 'compaction')
# Seeds per kind and circuit. Truncated and random start dominate (Section 5.3).
DEFAULT_COUNTS = {'direct': 1, 'truncated': 3, 'random_start': 3, 'broken_init': 1, 'stuck_at_only': 1,
                  'bad_responses': 1, 'padded': 1, 'compaction': 1}
STAGE = {k: ('compact' if k == 'compaction' else 'grow') for k in KINDS}
POOL_FACTOR = 4          # random pool pairs = POOL_FACTOR * reference cycles / 2 * 2, capped
POOL_CAP_PAIRS = 2048
GRID_FACTOR = 4
SAMPLES = 32
EPSILON = 0.1
MAX_LISTED = 12


def _seed(*parts) -> int:
    return int.from_bytes(hashlib.sha256('\x1f'.join(map(str, parts)).encode()).digest()[:8], 'big') >> 1


def _fault_id(fault) -> str:
    return f'{fault[0]} {fault[1]}'


# ---------------------------------------------------------------------------
# States and targets
# ---------------------------------------------------------------------------
def _drop(program: Program, rng: random.Random, low=0.25, high=0.75) -> Program:
    n_tf, n_sa = len(program.transition), len(program.stuck_at)
    total = n_tf + n_sa
    if total < 2:
        return EMPTY
    remove = set(rng.sample(range(total), max(1, min(total - 1, round(rng.uniform(low, high) * total)))))
    return program.subset([k for k in range(n_tf) if k not in remove],
                          [i for i in range(n_sa) if n_tf + i not in remove])


def _break_init(program: Program, rng: random.Random) -> Program:
    """T0 := T1 on some pairs, so they launch nothing."""
    pairs = list(program.transition)
    if not pairs:
        return program
    chosen = rng.sample(range(len(pairs)), max(1, round(0.3 * len(pairs))))
    for k in chosen:
        pairs[k] = (Vector(pairs[k][1].inputs, pairs[k][1].outputs), pairs[k][1])
    return Program(program.stuck_at, tuple(pairs))


def _corrupt_outputs(program: Program, rng: random.Random, rate=0.05) -> Program:
    outputs = []
    for _, v in program.static_vectors():
        bits = list(v.outputs)
        for i, b in enumerate(bits):
            if rng.random() < rate:
                bits[i] = {'0': rng.choice('1x'), '1': rng.choice('0x'), 'x': rng.choice('01')}[b]
        outputs.append(''.join(bits))
    if all(o == v.outputs for o, (_, v) in zip(outputs, program.static_vectors())) and outputs:
        o = outputs[0]
        outputs[0] = ('1' if o[0] != '1' else '0') + o[1:]
    return program.with_outputs(outputs)


def _pad(program: Program, ports: Ports, rng: random.Random) -> Program:
    extra_pairs = [program.transition[rng.randrange(len(program.transition))]
                   for _ in range(max(1, len(program.transition) // 4))] if program.transition else []
    extra_sa = [program.stuck_at[rng.randrange(len(program.stuck_at))]
                for _ in range(max(1, len(program.stuck_at) // 4))] if program.stuck_at else []
    random_pairs = ps.random_program(ports, max(1, program.entries // 8), rng).transition
    return Program(program.stuck_at + tuple(extra_sa), program.transition + tuple(extra_pairs) + random_pairs)


def _v4_stuck_at(stil_path: Path, ports: Ports) -> Program | None:
    if not stil_path.is_file():
        return None
    rows = read_program_stil(stil_path.read_text(), ports)
    if not rows or any(t0 is not None for t0, _, _ in rows):
        return None
    return Program(tuple(Vector(t1, out) for _, t1, out in rows), ())


# ---------------------------------------------------------------------------
# Reasoning
# ---------------------------------------------------------------------------
def _pct(x):
    return f'{100 * x:.1f}%'


def _n(count, word, plural=None):
    return f'{count} {word if count == 1 else plural or word + "s"}'


def _names(result, faults, limit=4):
    names = sorted(result.fault_name(f) for f in faults)
    return ', '.join(names[:limit]) + (f' and {len(names) - limit} more' if len(names) > limit else '')


def _match(state: Program, target: Program):
    """Which target entries come from the state: {('tf'|'sa', target index): state index}."""
    used, out = set(), {}
    for k, (a, b) in enumerate(target.transition):
        for j, (c, d) in enumerate(state.transition):
            if ('tf', j) not in used and (a.inputs, b.inputs) == (c.inputs, d.inputs):
                used.add(('tf', j)); out[('tf', k)] = j
                break
    for i, v in enumerate(target.stuck_at):
        for j, w in enumerate(state.stuck_at):
            if ('sa', j) not in used and v.inputs == w.inputs:
                used.add(('sa', j)); out[('sa', i)] = j
                break
    return out


def _new_faults(result, kind, index):
    """Faults that a target entry detects first, by model, in evaluation order."""
    n = len(result.program.transition)
    order_sa = list(range(len(result.sa.detected_by)))
    seen_sa, seen_tf = set(), set()
    firsts_sa = []
    for i in order_sa:
        firsts_sa.append(result.sa.detected_by[i] - seen_sa)
        seen_sa |= result.sa.detected_by[i]
    firsts_tf = []
    for k in range(n):
        firsts_tf.append(result.tf.detected_by[k] - seen_tf)
        seen_tf |= result.tf.detected_by[k]
    if kind == 'tf':
        return firsts_tf[index], firsts_sa[2 * index] | firsts_sa[2 * index + 1]
    return set(), firsts_sa[2 * n + index]


def render_reasoning(state: Program | None, state_result, target: Program, target_result, kind: str) -> str:
    """Templated reasoning from simulator facts only (Section 5.4)."""
    lines = []
    if state is None or not state.entries:
        lines.append('There is no program yet, so I write one from the netlist. Transition pairs come first, '
                     'because every T0 and T1 also counts for stuck-at faults, and stuck-at vectors only add '
                     'what the pairs leave.')
    else:
        s = state_result
        lines.append(f'The latest program has {_n(len(state.transition), "pair")} and '
                     f'{_n(len(state.stuck_at), "stuck-at vector")} in {state.cycles} cycles and reaches {_pct(s.c_sa)} stuck-at and '
                     f'{_pct(s.c_tf)} transition coverage.')
        errors = s.response_errors()
        if errors:
            lines.append(f'{len(errors)} stated output bits disagree with the good machine, so I recompute '
                         'every response.')
        pairs, vectors = s.redundant()
        if pairs or vectors:
            lines.append('Redundant entries add no first detection and can go: '
                         + ', '.join([f'pair {k}' for k in pairs] + [f'stuck-at {i}' for i in vectors]) + '.')
    matched = _match(state or EMPTY, target)
    kept_tf = [k for k in range(len(target.transition)) if ('tf', k) in matched]
    kept_sa = [i for i in range(len(target.stuck_at)) if ('sa', i) in matched]
    if state is not None and state.entries:
        if kept_tf or kept_sa:
            kept = [f'{len(kept_tf)} of the {_n(len(state.transition), "pair")}'] if state.transition else []
            kept += [f'{len(kept_sa)} of the {_n(len(state.stuck_at), "stuck-at vector")}'] if state.stuck_at else []
            lines.append('I keep ' + ' and '.join(kept) + '.')
        used = set(v for (kind_, _), v in matched.items() if kind_ == 'tf')
        free_state = [j for j in range(len(state.transition)) if j not in used]
        fixed = [k for k, (a, b) in enumerate(target.transition) if ('tf', k) not in matched
                 and any(b.inputs == state.transition[j][1].inputs and a.inputs != state.transition[j][0].inputs
                         for j in free_state)]
        if fixed:
            lines.append((f'Pair {fixed[0]} keeps its T1 but gets a new T0' if len(fixed) == 1 else
                          f'Pairs {", ".join(map(str, fixed[:MAX_LISTED]))} keep their T1 but get a new T0')
                         + ', because a T0 equal to T1 launches nothing.')
    added_tf = [k for k in range(len(target.transition)) if ('tf', k) not in matched]
    added_sa = [i for i in range(len(target.stuck_at)) if ('sa', i) not in matched]
    for k in added_tf[:MAX_LISTED]:
        tf, sa = _new_faults(target_result, 'tf', k)
        a, b = target.transition[k]
        free = (a.inputs + b.inputs).count('x')
        if tf:
            rep = sorted(tf)[0]
            edge = 'rise' if rep[0] == 'str' else 'fall'
            lines.append(f'Pair {k} launches a {edge} for {_names(target_result, [rep], 1)}: T0 holds the site at '
                         f'{"0" if edge == "rise" else "1"} and T1 switches it and carries the change to an output. '
                         f'It should be the first pair to detect {_n(len(tf), "transition fault")} ({_names(target_result, tf)})'
                         + (f' and {_n(len(sa), "stuck-at fault")}' if sa else '') + '.'
                         + (f' {free} of its {len(a.inputs) * 2} input bits {"stays" if free == 1 else "stay"} x.' if free else ''))
        else:
            lines.append(f'Pair {k} adds {_n(len(sa), "stuck-at detection")} ({_names(target_result, sa)}).')
    if len(added_tf) > MAX_LISTED:
        lines.append(f'{len(added_tf) - MAX_LISTED} more pairs each target the transition faults that remain.')
    for i in added_sa[:MAX_LISTED]:
        _, sa = _new_faults(target_result, 'sa', i)
        lines.append(f'Stuck-at vector {i} should detect {_n(len(sa), "fault")} the pairs miss ({_names(target_result, sa)}).')
    if len(added_sa) > MAX_LISTED:
        lines.append(f'{len(added_sa) - MAX_LISTED} more stuck-at vectors close the remaining stuck-at faults.')
    if kind == 'compaction':
        lines.append('Coverage is already complete, so I drop entries whose faults the others also detect.')
    lines.append(f'The new program has {_n(len(target.transition), "pair")} and '
                 f'{_n(len(target.stuck_at), "stuck-at vector")} in {target.cycles} cycles and should reach {_pct(target_result.c_sa)} stuck-at and '
                 f'{_pct(target_result.c_tf)} transition coverage.')
    return '\n'.join(lines)


MAX_FULL = 6
MAX_SHORT = 40


def _first_detections(result):
    """Per target entry, the faults it detects first: {('tf', k): (tf faults, sa faults), ('sa', i): ...}."""
    n = len(result.program.transition)
    seen_sa, seen_tf, firsts_sa, out = set(), set(), [], {}
    for s in result.sa.detected_by:
        firsts_sa.append(sorted(s - seen_sa))
        seen_sa |= s
    for k in range(n):
        tf = sorted(result.tf.detected_by[k] - seen_tf)
        seen_tf |= result.tf.detected_by[k]
        out[('tf', k)] = (tf, firsts_sa[2 * k] + firsts_sa[2 * k + 1], firsts_sa[2 * k], firsts_sa[2 * k + 1])
    for i in range(len(result.program.stuck_at)):
        out[('sa', i)] = ([], firsts_sa[2 * n + i], [], [])
    return out


MAX_CANDIDATES = 30
MAX_EARLIER = 40


def pair_vector_text(text: str, index: int, d: dict) -> str:
    """The stuck-at derivation of one vector of a pair, labelled as that pair and frame.

    ``vector_text`` and ``short_vector_text`` start with "Stuck-at vector i = bits"
    or "Stuck-at vector i (bits)"; for a pair that would name an entry that does
    not exist, or the pair without saying which of its vectors is meant.
    """
    frame, bits = d['frame'], d['v']
    full = f'Stuck-at vector {index} = {bits} is written for '
    if text.startswith(full):
        return f'Pair {index} is used for a stuck-at fault: its {frame} = {bits} is written for ' + text[len(full):]
    short = f'Stuck-at vector {index} ({bits}) '
    if text.startswith(short):
        return f'Pair {index} uses its {frame} ({bits}) for a stuck-at fault: it ' + text[len(short):]
    raise ValueError(f'unexpected vector text: {text[:60]!r}')


def relabel_pair_vectors(row: dict) -> dict:
    """Rewrite a built row's old "Pair k = bits" stuck-at texts with the frame (2026-11-05)."""
    import re as _re
    ports = Ports(tuple(row['inputs'].split()), tuple(row['outputs'].split()))
    target = parse_program(row['program_after'], ports)
    derivations = json.loads(row.get('derivation') or '[]')
    text = row['reasoning_content']
    for d in derivations:
        if d['entry'] != 'tf' or d['model'] == 'transition' or 'frame' in d:
            continue
        k, bits = d['index'], d['v']
        d['frame'] = frame = 'T1' if bits == target.transition[k][1].inputs else 'T0'
        text = text.replace(f'Pair {k} = {bits} is written for ',
                            f'Pair {k} is used for a stuck-at fault: its {frame} = {bits} is written for ', 1)
        text = _re.sub(rf'(?m)^Stuck-at vector {k} \({bits}\) ',
                       f'Pair {k} uses its {frame} ({bits}) for a stuck-at fault: it ', text, count=1)
    return dict(row, reasoning_content=text, derivation=json.dumps(derivations, separators=(',', ':')),
                system_content=NETLIST_SYSTEM_PROMPT)


def _derive_entry(logic, target, kind, index):
    """(derivation, fault name) for one target entry, chosen and confirmed by simulation.

    The fault is a net the entry launches (pair) or excites (vector) and carries
    to an output, preferring one that no earlier entry detects. The good machine
    outputs must equal the program's TetraMAX outputs, or the entry is skipped.
    """
    import program_derivation as pdv
    n = len(target.transition)
    if kind == 'tf':
        a, b = target.transition[index]
        g0, g1 = logic.simulate(a.inputs), logic.simulate(b.inputs)
        order = list(logic.inputs) + logic.order
        candidates = [(('str' if g0[net] == 0 else 'stf'), net) for net in dict.fromkeys(order)
                      if net in g0 and g0.get(net) in (0, 1) and g1.get(net) in (0, 1) and g0[net] != g1[net]]
        found = []
        for f in candidates[:MAX_CANDIDATES]:
            d = pdv.derive_pair(logic, a.inputs, b.inputs, f)
            if d and pdv.check_against(d, {'T0': a.outputs, 'T1': b.outputs}):
                found.append((f, d))
        for f, d in found:
            earlier = [pdv.derive_pair(logic, c.inputs, e.inputs, f) for c, e in target.transition[:index][-MAX_EARLIER:]]
            if not any(x and x['launched'] and x['detected'] for x in earlier):
                return d, f'{f[0]} {f[1]}'
        if found:
            return found[0][1], f'{found[0][0][0]} {found[0][0][1]}'
        vectors = [b, a]
    else:
        vectors = [target.stuck_at[index]]
    for vec in vectors:
        g = logic.simulate(vec.inputs)
        order = list(logic.inputs) + logic.order
        candidates = [(f'sa{1 - g[net]}', net) for net in dict.fromkeys(order) if g.get(net) in (0, 1)]
        found = []
        for f in candidates[:MAX_CANDIDATES]:
            d = pdv.derive_vector(logic, vec.inputs, f)
            if d and pdv.check_against(d, {'v': vec.outputs}):
                found.append((f, d))
        earlier = [v for _, v in target.static_vectors()][:2 * n + (index if kind == 'sa' else 0)][-MAX_EARLIER:]
        for f, d in found:
            if not any((x := pdv.derive_vector(logic, e.inputs, f)) and x['excited'] and x['detected'] for e in earlier):
                return d, f'{f[0]} {f[1]}'
        if found:
            return found[0][1], f'{found[0][0][0]} {found[0][0][1]}'
    return None, None


def _response_errors(logic, program):
    """[(label, output, stated, good)] by three-valued simulation of the netlist."""
    errors = []
    for label, vec in program.static_vectors():
        good = ''.join('x' if v == 'x' else str(v) for v in
                       (logic.simulate(vec.inputs).get(o, 'x') for o in logic.outputs))
        errors += [(label, o, s_, g) for o, s_, g in zip(logic.outputs, vec.outputs, good) if s_ != g]
    return errors


def _response_lines(logic, state, errors, limit=4):
    """How corrected outputs follow from the gates, for the first wrong ones."""
    import program_derivation as pdv
    lines = []
    for (label, name, stated, good) in errors[:limit]:
        if label[0] == SA_KEY:
            vec, where = state.stuck_at[label[1]], f'stuck-at vector {label[1]}'
        else:
            pair = state.transition[label[1]]
            vec, where = pair[0 if label[2] == 'T0' else 1], f'pair {label[1]} {label[2]}'
        values = logic.simulate(vec.inputs)
        d = pdv._driver(logic, name, values)
        why = (pdv._driver_text(d, name) if d else f'{name} follows the inputs directly')
        lines.append(f'In {where} = {vec.inputs}, {why}, so {name} = {good}, not {stated}.')
    return lines


def render_derivation(netlist, state: Program | None, target: Program, kind: str, row: dict):
    """(reasoning text, derivations) grounded in the netlist: every value comes from simulation."""
    import program_derivation as pdv
    logic = pdv.Logic(netlist)
    lines, derivations = [], []
    if state is None or not state.entries:
        gates = len(logic.meta)
        lines.append(f'The netlist has {_n(len(logic.inputs), "input")}, {_n(len(logic.outputs), "output")} and '
                     f'{_n(gates, "gate")}. '
                     'I write transition pairs first, because every T0 and T1 also counts for stuck-at faults, '
                     'and then stuck-at vectors for what the pairs leave. For each entry I pick the fault it is '
                     'for, set the site to its initial value in T0, and in T1 switch it and keep a path open to '
                     'an output.')
    else:
        lines.append(f'The latest program has {_n(len(state.transition), "pair")} and '
                     f'{_n(len(state.stuck_at), "stuck-at vector")} in {state.cycles} cycles and reaches '
                     f'{_pct(row["c_sa_before"])} stuck-at and {_pct(row["c_tf_before"])} transition coverage.')
        errors = _response_errors(logic, state)
        if errors:
            lines.append(f'{_n(len(errors), "stated output bit")} '
                         f'{"disagrees" if len(errors) == 1 else "disagree"} with the good machine. '
                         'I recompute them from the gates.')
            lines += _response_lines(logic, state, errors)
        redundant = re.search(r'^redundant entries: (.*)$', row.get('report_before') or '', re.M)
        if redundant:
            items = redundant.group(1).replace('transition ', 'pair ')
            lines.append(f'Redundant entries add no first detection and can go: {items}.')
        matched = _match(state, target)
        kept_tf = sum(1 for k in range(len(target.transition)) if ('tf', k) in matched)
        kept_sa = sum(1 for i in range(len(target.stuck_at)) if ('sa', i) in matched)
        kept = [f'{kept_tf} of the {_n(len(state.transition), "pair")}'] if state.transition else []
        kept += [f'{kept_sa} of the {_n(len(state.stuck_at), "stuck-at vector")}'] if state.stuck_at else []
        if kept:
            lines.append('I keep ' + ' and '.join(kept) + '.')
    matched = _match(state or EMPTY, target)
    todo = [('tf', k) for k in range(len(target.transition)) if ('tf', k) not in matched]
    todo += [('sa', i) for i in range(len(target.stuck_at)) if ('sa', i) not in matched]
    shown = 0
    for kind_, index in todo:
        d, name = _derive_entry(logic, target, kind_, index)
        if d is None:
            continue
        if kind_ == 'tf' and d['model'] != 'transition':
            # A pair used for a stuck-at fault: one of its two vectors is derived, and the text says which.
            d = {**d, 'frame': 'T1' if d['v'] == target.transition[index][1].inputs else 'T0'}
        derivations.append({'entry': kind_, 'index': index, **d})
        if shown < MAX_FULL:
            text = (pdv.pair_text(index, d, name) if d['model'] == 'transition'
                    else pair_vector_text(pdv.vector_text(index, d, name), index, d) if kind_ == 'tf'
                    else pdv.vector_text(index, d, name))
        elif shown < MAX_FULL + MAX_SHORT:
            text = (pdv.short_pair_text(index, d, name) if d['model'] == 'transition'
                    else pair_vector_text(pdv.short_vector_text(index, d, name), index, d) if kind_ == 'tf'
                    else pdv.short_vector_text(index, d, name))
        else:
            text = None
        if text:
            lines.append(text)
        shown += 1
    if shown > MAX_FULL + MAX_SHORT:
        lines.append(f'{shown - MAX_FULL - MAX_SHORT} more entries follow the same way for the faults that remain.')
    if kind == 'compaction':
        lines.append('Coverage is already complete, so I drop entries whose faults the others also detect.')
    lines.append(f'{"The program" if state is None or not state.entries else "The new program"} has '
                 f'{_n(len(target.transition), "pair")} and '
                 f'{_n(len(target.stuck_at), "stuck-at vector")} in {target.cycles} cycles and should reach '
                 f'{_pct(row["c_sa_after"])} stuck-at and {_pct(row["c_tf_after"])} transition coverage.')
    return '\n'.join(lines), derivations


# ---------------------------------------------------------------------------
# One circuit
# ---------------------------------------------------------------------------
def _program_json(p: Program | None) -> str:
    return '' if p is None else json.dumps(p.to_json(), separators=(',', ':'))


def _row(info, netlist, ports, kind, seed, state, state_result, target, target_result, round_index=0):
    module, doc_id = info['module_name'], info['source_module_name']
    report = ps.render_report(state_result, module) if state is not None else None
    summary_before = state_result.summary() if state is not None else {}
    summary_after = target_result.summary()
    return {
        'system_content': SYSTEM_PROMPT,
        'user_content': user_prompt(module, doc_id, netlist, ports, state, report),
        'reasoning_content': render_reasoning(state, state_result, target, target_result, kind),
        'answer_content': tool_call_text(target, doc_id),
        'module_name': module, 'source_module_name': doc_id, 'doc_id': doc_id, 'netlist': netlist,
        'netlist_id': info['netlist_id'], 'circuit_id': info['circuit_id'], 'split': info['split'],
        'mapping_version': FORMAT_VERSION, 'row_kind': kind, 'stage': STAGE[kind], 'round': round_index,
        'seed': seed, 'inputs': ' '.join(ports.inputs), 'outputs': ' '.join(ports.outputs),
        'program_before': _program_json(state), 'report_before': report or '',
        'program_after': _program_json(target),
        **{f'{k}_before': summary_before.get(k, 0.0) for k in ('c_sa', 'c_tf', 'fidelity', 'cycles')},
        **{f'{k}_after': summary_after[k] for k in ('c_sa', 'c_tf', 'fidelity', 'cycles', 'n_sa', 'n_tf',
                                                   'redundant_cycles', 'x_fraction')},
    }


def build_circuit(info: dict, netlist_dir: Path, stil_dir: Path | None, counts: dict, *, timeout=None):
    """(circuit record, rows) for one manifest circuit."""
    netlist = (netlist_dir / f"{info['source_module_name']}.v").read_text()
    if netlist_identity(netlist) != info['netlist_id']:
        raise ValueError('Netlist file differs from the v4 manifest')
    ports = Ports.from_netlist(netlist)
    reference, ref_result, small, small_result = ps.reference_programs(netlist, timeout=timeout)
    pool_pairs = min(POOL_CAP_PAIRS, max(8, POOL_FACTOR * reference.cycles))
    pool = ps.random_pool(netlist, pool_pairs, seed=_seed('pool', info['source_module_name']), timeout=timeout)
    grid = [L for L in ps.length_grid(reference.cycles, GRID_FACTOR) if L // 2 <= pool_pairs // 2] or [2]
    rates = ps.miss_rates(pool, grid, SAMPLES, seed=_seed('miss', info['source_module_name']))
    ref_len = max(2, reference.cycles)
    circuit = {
        'source_module_name': info['source_module_name'], 'module_name': info['module_name'],
        'netlist_id': info['netlist_id'], 'circuit_id': info['circuit_id'], 'split': info['split'],
        'inputs': list(ports.inputs), 'outputs': list(ports.outputs),
        'reference': reference.to_json(), 'reference_summary': ref_result.summary(),
        'compact': small.to_json(), 'compact_summary': small_result.summary(),
        'L_ref': reference.cycles, 'L_compact': small.cycles, 'grid': grid, 'pool_pairs': pool_pairs,
        'epsilon': EPSILON,
    }
    for key in ('sa', 'tf'):
        model = getattr(ref_result, key)
        faults = sorted(model.testable)
        miss_ref = ps.interpolate_miss(rates[key], ref_len)
        circuit[f'faults_{key}'] = [_fault_id(f) for f in faults]
        circuit[f'names_{key}'] = [ref_result.fault_name(f) for f in faults]
        circuit[f'miss_{key}'] = {str(L): [round(rates[key][L][f], 4) for f in faults] for L in grid}
        circuit[f'weights_{key}'] = [round(w, 4) for w in (ps.weights(miss_ref, EPSILON)[f] for f in faults)]
        circuit[f'random_mean_{key}'] = {str(L): 1 - sum(rates[key][L].values()) / max(1, len(faults)) for L in grid}
    rows = []
    for kind in KINDS:
        for s in range(counts.get(kind, 0)):
            seed = _seed(kind, info['source_module_name'], s)
            rng = random.Random(seed)
            target = None
            if kind == 'direct':
                state, target = None, reference
            elif kind == 'truncated':
                state = _drop(reference, rng)
            elif kind == 'random_start':
                length = max(1, round(rng.uniform(0.25, 1.0) * reference.cycles / 2))
                state = ps.random_program(ports, length, rng)
            elif kind == 'broken_init':
                if not reference.transition:
                    continue
                state, target = _break_init(reference, rng), reference
            elif kind == 'stuck_at_only':
                state = _v4_stuck_at(stil_dir / info['source_module_name'] / 'simulation.stil', ports) if stil_dir else None
                if state is None:
                    continue
            elif kind == 'bad_responses':
                state, target = _corrupt_outputs(reference, rng), reference
            elif kind == 'padded':
                state = _pad(reference, ports, rng)
            elif kind == 'compaction':
                start = ps.random_program(ports, max(1, reference.cycles // 4), rng)
                state = ps.topoff(netlist, start, timeout=timeout)
            if state is not None and kind not in ('bad_responses',):
                # States reached by a sensible writer state their responses correctly.
                state = ps.with_good_outputs(state, ps.simulate_program(netlist, state, ports=ports, timeout=timeout))
            state_result = ps.simulate_program(netlist, state, ports=ports, timeout=timeout) if state is not None else None
            if target is None:
                if kind == 'compaction':
                    target = ps.compact(state, state_result)
                else:
                    target = ps.topoff(netlist, ps.prune(state, state_result), timeout=timeout)
            target_result = ps.simulate_program(netlist, target, ports=ports, timeout=timeout)
            if kind != 'compaction':
                pruned = ps.prune(target, target_result)
                if pruned != target:
                    target = pruned
                    target_result = ps.simulate_program(netlist, target, ports=ports, timeout=timeout)
            if target_result.fidelity != 1.0:
                raise RuntimeError(f'{kind}: target responses are not the good machine responses')
            if state_result is not None:
                for key in ('c_sa', 'c_tf'):
                    if getattr(target_result, key) + 1e-12 < getattr(state_result, key):
                        raise RuntimeError(f'{kind}: target lowers {key}')
            rows.append(_row(info, netlist, ports, kind, seed, state, state_result, target, target_result))
    return circuit, rows


def _work(args):
    info, netlist_dir, stil_dir, counts, out, fingerprint = args
    path = out / 'work' / f"{info['source_module_name']}.json"
    if path.exists():
        try:
            previous = json.loads(path.read_text())
            # A circuit that failed is built again; only a finished one is reused.
            if previous.get('fingerprint') == fingerprint and 'error' not in previous:
                return info['source_module_name'], 'cached', 0.0
        except json.JSONDecodeError:
            pass
    start = time.time()
    try:
        circuit, rows = build_circuit(info, Path(netlist_dir), Path(stil_dir) if stil_dir else None, counts)
        payload = {'fingerprint': fingerprint, 'circuit': circuit, 'rows': rows}
        status = 'ok'
    except Exception as exc:  # recorded and reported, never silently dropped
        payload = {'fingerprint': fingerprint, 'error': f'{type(exc).__name__}: {exc}',
                   'traceback': traceback.format_exc()[-4000:]}
        status = 'error'
    tmp = path.with_suffix('.tmp')
    tmp.write_text(json.dumps(payload))
    tmp.replace(path)
    return info['source_module_name'], status, time.time() - start


def build(args):
    v4 = Path(args.v4)
    manifest = json.loads((v4 / 'split_manifest.json').read_text())
    circuits = [c for c in manifest['circuits'] if c.get('split')]
    if args.only:
        wanted = set(args.only.split(','))
        circuits = [c for c in circuits if c['source_module_name'] in wanted]
    if args.max_stem_faults:
        circuits = [c for c in circuits if c['tetramax_stem_faults'] <= args.max_stem_faults]
    if args.limit:
        circuits = circuits[:args.limit]
    out = Path(args.out)
    (out / 'work').mkdir(parents=True, exist_ok=True)
    counts = dict(DEFAULT_COUNTS)
    for item in args.counts or []:
        kind, n = item.split('=')
        if kind not in KINDS:
            raise SystemExit(f'Unknown row kind {kind}')
        counts[kind] = int(n)
    fingerprint = hashlib.sha256((ps.fingerprint() + json.dumps(counts, sort_keys=True)
                                  + Path(__file__).read_text()).encode()).hexdigest()
    (out / 'build_config.json').write_text(json.dumps({
        'dataset': DATASET_NAME, 'v4': str(v4.resolve()), 'netlists': str(Path(args.netlists).resolve()),
        'stil': str(Path(args.stil).resolve()) if args.stil else None, 'counts': counts,
        'fingerprint': fingerprint, 'simulator': ps.fingerprint(), 'circuits': len(circuits)}, indent=2) + '\n')
    jobs = [(c, args.netlists, args.stil, counts, out, fingerprint) for c in circuits]
    done = errors = 0
    with ProcessPoolExecutor(max_workers=args.workers) as pool:
        for future in as_completed([pool.submit(_work, j) for j in jobs]):
            name, status, seconds = future.result()
            done += 1
            errors += status == 'error'
            print(f'[{done}/{len(jobs)}] {name} {status} {seconds:.1f}s', flush=True)
    print(f'Finished: {done} circuits, {errors} errors', flush=True)
    return 1 if errors and not args.allow_errors else 0


def assemble(args):
    import pyarrow as pa
    import pyarrow.parquet as pq
    out = Path(args.out)
    config = json.loads((out / 'build_config.json').read_text())
    rows = {s: [] for s in ('train', 'validation', 'test')}
    errors, circuits = {}, {}
    dropped = {}
    for path in sorted((out / 'work').glob('*.json')):
        payload = json.loads(path.read_text())
        if payload.get('fingerprint') != config['fingerprint']:
            raise SystemExit(f'{path.name} was built by another configuration')
        if 'error' in payload:
            errors[path.stem] = payload['error']
            continue
        circuit = payload['circuit']
        circuits[circuit['source_module_name']] = circuit
        for row in payload['rows']:
            size = len(row['user_content']) + len(row['reasoning_content']) + len(row['answer_content'])
            if args.max_chars and size > args.max_chars:
                dropped[row['row_kind']] = dropped.get(row['row_kind'], 0) + 1
                continue
            rows[row['split']].append(row)
    (out / 'circuits').mkdir(exist_ok=True)
    for name, circuit in circuits.items():
        (out / 'circuits' / f'{name}.json').write_text(json.dumps(circuit))
    shards = {}
    for split, items in rows.items():
        if not items:
            continue
        (out / split).mkdir(exist_ok=True)
        items.sort(key=lambda r: (r['source_module_name'], r['row_kind'], r['seed']))
        for i in range(0, len(items), args.shard_rows):
            name = f'{split}/data-{i // args.shard_rows:05d}.parquet'
            pq.write_table(pa.Table.from_pylist(items[i:i + args.shard_rows]), out / name)
            shards[name] = hashlib.sha256((out / name).read_bytes()).hexdigest()
    kinds = {s: {k: sum(r['row_kind'] == k for r in items) for k in KINDS} for s, items in rows.items()}
    manifest = {
        'dataset': DATASET_NAME, 'schema_version': SCHEMA_VERSION, 'format_version': FORMAT_VERSION,
        'tool': TOOL_NAME, 'mapping_version': FORMAT_VERSION, 'simulator_version': ps.VERSION,
        'simulator_fingerprint': config['simulator'], 'build_fingerprint': config['fingerprint'],
        'source_v4': config['v4'], 'counts_per_circuit': config['counts'],
        'rows': {s: len(v) for s, v in rows.items()}, 'row_kinds': kinds,
        'circuits': {s: sorted({r['source_module_name'] for r in v}) for s, v in rows.items()},
        'circuit_errors': errors, 'dropped_over_max_chars': dropped, 'max_chars': args.max_chars,
        'shards': shards, 'epsilon': EPSILON, 'grid_factor': GRID_FACTOR, 'samples': SAMPLES,
    }
    (out / 'program_manifest.json').write_text(json.dumps(manifest, indent=2) + '\n')
    print(json.dumps({k: manifest[k] for k in ('rows', 'row_kinds', 'dropped_over_max_chars')}, indent=2))
    print(f'{len(errors)} circuits failed: {sorted(errors)[:10]}')
    return 0


def _reason_circuit(args):
    """Rebuild the reasoning of every row of one circuit from the netlist alone (no TetraMAX)."""
    rows, = args
    out, fallback = [], 0
    for row in rows:
        ports = Ports(tuple(row['inputs'].split()), tuple(row['outputs'].split()))
        target = parse_program(row['program_after'], ports)
        state = parse_program(row['program_before'], ports) if row.get('program_before') else None
        try:
            text, derivations = render_derivation(row['netlist'], state, target, row['row_kind'], row)
            new = dict(row, reasoning_template=row['reasoning_content'], reasoning_content=text,
                       derivation=json.dumps(derivations, separators=(',', ':')), reasoning_source='derivation')
        except Exception as exc:  # kept with its old reasoning and counted
            fallback += 1
            new = dict(row, reasoning_template=row['reasoning_content'], derivation='[]',
                       reasoning_source=f'template ({type(exc).__name__})')
        out.append(new)
    return out, fallback


def reason(args):
    """Netlist-grounded reasoning for every row of an assembled dataset, into a new directory."""
    import pyarrow as pa
    import pyarrow.parquet as pq
    import shutil
    src, out = Path(args.source), Path(args.out)
    out.mkdir(parents=True, exist_ok=True)
    manifest = json.loads((src / 'program_manifest.json').read_text())
    total_fallback = 0
    for split in ('train', 'validation', 'test'):
        files = sorted((src / split).glob('*.parquet'))
        if not files:
            continue
        rows = [r for f in files for r in pq.read_table(f).to_pylist()]
        by_circuit = {}
        for r in rows:
            by_circuit.setdefault(r['doc_id'], []).append(r)
        if args.limit:
            by_circuit = dict(list(by_circuit.items())[:args.limit])
        done = []
        with ProcessPoolExecutor(max_workers=args.workers) as pool:
            futures = [pool.submit(_reason_circuit, (v,)) for v in by_circuit.values()]
            for n, future in enumerate(as_completed(futures), 1):
                rows_out, fb = future.result()
                done += rows_out
                total_fallback += fb
                if n % 100 == 0 or n == len(futures):
                    print(f'[reason] {split}: {n}/{len(futures)} circuits, {total_fallback} rows kept their template',
                          flush=True)
        (out / split).mkdir(exist_ok=True)
        done.sort(key=lambda r: (r['source_module_name'], r['row_kind'], r['seed']))
        for i in range(0, len(done), args.shard_rows):
            pq.write_table(pa.Table.from_pylist(done[i:i + args.shard_rows]),
                           out / split / f'data-{i // args.shard_rows:05d}.parquet')
    if not (out / 'circuits').exists():
        (out / 'circuits').symlink_to((src / 'circuits').resolve(), target_is_directory=True)
    manifest.update({'reasoning': 'netlist derivation (program_derivation.py)', 'derived_from': str(src.resolve()),
                     'reasoning_fallback_rows': total_fallback})
    (out / 'program_manifest.json').write_text(json.dumps(manifest, indent=2) + '\n')
    print(f'[reason] done, {total_fallback} rows kept their template', flush=True)
    return 0


def _netlist_circuit(args):
    """Netlist-only rows for one circuit: every distinct complete program, derived from the netlist."""
    rows, circuit = args
    first = rows[0]
    ports = Ports(tuple(first['inputs'].split()), tuple(first['outputs'].split()))
    candidates = []   # (source, program json, c_sa, c_tf)
    if circuit:
        for key in ('reference', 'compact'):
            summary = circuit[f'{key}_summary']
            candidates.append((key, json.dumps(circuit[key], separators=(',', ':')), summary['c_sa'], summary['c_tf']))
    for r in rows:
        candidates.append((r['row_kind'], r['program_after'], r['c_sa_after'], r['c_tf_after']))
    seen, out = set(), []
    for source, program_text, c_sa, c_tf in candidates:
        program = parse_program(program_text, ports)
        key = json.dumps(program.to_json(), sort_keys=True)
        if not program.entries or key in seen:
            continue
        seen.add(key)
        context = {'c_sa_after': c_sa, 'c_tf_after': c_tf}
        text, derivations = render_derivation(first['netlist'], None, program, 'direct', context)
        if not derivations:
            continue   # no entry can be derived from the netlist (outputs tied to constants): never train on it
        row = {k: first[k] for k in ('system_content', 'module_name', 'source_module_name', 'doc_id', 'netlist',
                                    'netlist_id', 'circuit_id', 'split', 'mapping_version', 'inputs', 'outputs')}
        row.update({
            'system_content': NETLIST_SYSTEM_PROMPT,
            'user_content': user_prompt(first['module_name'], first['doc_id'], first['netlist'], ports),
            'reasoning_content': text, 'answer_content': tool_call_text(program, first['doc_id']),
            'program_before': '', 'report_before': '', 'program_after': json.dumps(program.to_json(), separators=(',', ':')),
            'row_kind': 'direct', 'target_source': source, 'stage': 'grow', 'round': 0,
            'seed': _seed('netlist', first['doc_id'], len(out)),
            'c_sa_before': 0.0, 'c_tf_before': 0.0, 'fidelity_before': 0.0, 'cycles_before': 0.0,
            'c_sa_after': c_sa, 'c_tf_after': c_tf, 'fidelity_after': 1.0, 'cycles_after': program.cycles,
            'n_sa_after': len(program.stuck_at), 'n_tf_after': len(program.transition),
            'redundant_cycles_after': 0, 'x_fraction_after': ps.x_fraction(program),
            'derivation': json.dumps(derivations, separators=(',', ':')), 'reasoning_source': 'derivation'})
        out.append(row)
    return out


def netlist_only(args):
    """A dataset whose every prompt is the netlist alone (the student never sees a program)."""
    import pyarrow as pa
    import pyarrow.parquet as pq
    src, out = Path(args.source), Path(args.out)
    out.mkdir(parents=True, exist_ok=True)
    manifest = json.loads((src / 'program_manifest.json').read_text())
    counts = {}
    for split in ('train', 'validation', 'test'):
        files = sorted((src / split).glob('*.parquet'))
        if not files:
            continue
        by_circuit = {}
        for f in files:
            for r in pq.read_table(f).to_pylist():
                by_circuit.setdefault(r['doc_id'], []).append(r)
        if args.limit:
            by_circuit = dict(list(by_circuit.items())[:args.limit])
        jobs = []
        for doc, rows in by_circuit.items():
            path = src / 'circuits' / f'{doc}.json'
            jobs.append((rows, json.loads(path.read_text()) if path.exists() else None))
        done = []
        with ProcessPoolExecutor(max_workers=args.workers) as pool:
            for n, future in enumerate(as_completed([pool.submit(_netlist_circuit, j) for j in jobs]), 1):
                done += future.result()
                if n % 200 == 0 or n == len(jobs):
                    print(f'[netlist] {split}: {n}/{len(jobs)} circuits, {len(done)} rows', flush=True)
        (out / split).mkdir(exist_ok=True)
        done.sort(key=lambda r: (r['source_module_name'], r['seed']))
        for i in range(0, len(done), args.shard_rows):
            pq.write_table(pa.Table.from_pylist(done[i:i + args.shard_rows]),
                           out / split / f'data-{i // args.shard_rows:05d}.parquet')
        counts[split] = len(done)
    if not (out / 'circuits').exists():
        (out / 'circuits').symlink_to((src / 'circuits').resolve(), target_is_directory=True)
    manifest.update({'rows': counts, 'row_kinds': {s: {'direct': n} for s, n in counts.items()},
                     'prompt': 'netlist only', 'reasoning': 'netlist derivation of every entry',
                     'derived_from': str(src.resolve())})
    (out / 'program_manifest.json').write_text(json.dumps(manifest, indent=2) + '\n')
    print(f'[netlist] done: {counts}', flush=True)
    return 0


def relabel(args):
    import os
    import pyarrow as pa
    import pyarrow.parquet as pq
    root, changed, total, dropped = Path(args.dataset), 0, 0, {}
    for shard in sorted(root.glob('*/*.parquet')):
        table = pq.read_table(shard)
        rows = table.to_pylist()
        new = [relabel_pair_vectors(r) for r in rows]
        changed += sum(a['reasoning_content'] != b['reasoning_content'] for a, b in zip(rows, new))
        total += len(rows)
        if args.drop_underived:
            # A row whose reasoning derives no entry states a program without reasons.
            kept = [r for r in new if json.loads(r.get('derivation') or '[]')]
            if len(kept) < len(new):
                dropped[shard.parent.name] = dropped.get(shard.parent.name, 0) + len(new) - len(kept)
            new = kept
        tmp = shard.with_suffix('.parquet.tmp')
        pq.write_table(pa.Table.from_pylist(new, schema=table.schema), tmp)
        os.replace(tmp, shard)
    manifest = root / 'program_manifest.json'
    if manifest.exists():
        m = json.loads(manifest.read_text())
        m['relabelled'] = {'date': '2026-11-05', 'rows': total, 'rows_changed': changed,
                           'what': 'pair stuck-at texts name their frame; netlist-only system prompt'}
        if dropped:
            m['dropped_underived'] = dropped
            m['rows'] = {split: n - dropped.get(split, 0) for split, n in m.get('rows', {}).items()}
            m['row_kinds'] = {split: {'direct': n} for split, n in m['rows'].items()}
        manifest.write_text(json.dumps(m, indent=2) + '\n')
    print(f'[relabel] {changed} of {total} rows changed in {root}; dropped without a derivation: {dropped or 0}')
    return 0


def main(argv=None):
    parser = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    sub = parser.add_subparsers(dest='command', required=True)
    b = sub.add_parser('build')
    b.add_argument('--v4', required=True, help='v4 dataset directory with split_manifest.json')
    b.add_argument('--netlists', required=True, help='directory of <source_module_name>.v')
    b.add_argument('--stil', help='v4_source/out with <source_module_name>/simulation.stil (stuck-at only rows)')
    b.add_argument('--out', required=True)
    b.add_argument('--workers', type=int, default=8)
    b.add_argument('--only', help='comma separated source module names')
    b.add_argument('--limit', type=int)
    b.add_argument('--max-stem-faults', type=int)
    b.add_argument('--counts', nargs='*', help='kind=n overrides, e.g. truncated=2')
    b.add_argument('--allow-errors', action='store_true')
    a = sub.add_parser('assemble')
    a.add_argument('--out', required=True)
    a.add_argument('--max-chars', type=int, default=60000,
                   help='drop rows whose prompt, reasoning and answer exceed this many characters')
    a.add_argument('--shard-rows', type=int, default=2000)
    r = sub.add_parser('reason', help='rebuild the reasoning of an assembled dataset from netlist derivations')
    r.add_argument('--source', required=True)
    r.add_argument('--out', required=True)
    r.add_argument('--workers', type=int, default=16)
    r.add_argument('--limit', type=int, help='first N circuits per split (smoke runs)')
    r.add_argument('--shard-rows', type=int, default=2000)
    n = sub.add_parser('netlist-only', help='rows whose prompt is the netlist alone, one per distinct program')
    n.add_argument('--source', required=True)
    n.add_argument('--out', required=True)
    n.add_argument('--workers', type=int, default=16)
    n.add_argument('--limit', type=int)
    n.add_argument('--shard-rows', type=int, default=2000)
    lab = sub.add_parser('relabel', help='label pair stuck-at texts with their frame and set the netlist-only '
                                         'system prompt, in place (netlist-only datasets built before 2026-11-05)')
    lab.add_argument('--dataset', required=True)
    lab.add_argument('--drop-underived', action='store_true', help='remove rows whose reasoning derives no entry')
    args = parser.parse_args(argv)
    return {'build': build, 'assemble': assemble, 'reason': reason, 'netlist-only': netlist_only,
            'relabel': relabel}[args.command](args)


if __name__ == '__main__':
    sys.exit(main())
