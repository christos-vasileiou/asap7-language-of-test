"""TetraMAX simulation, top-off ATPG and compaction for complete test programs.

One program is simulated in two TetraMAX sessions (program_format explains the
two views):

1. the static view under the stuck-at model, with ``run_simulation -update`` for
   the good machine response of every vector, and fault simulation one pattern
   at a time for the faults each vector detects;
2. the pair view under the transition model, with the T1 responses from step 1,
   fault simulated one pair at a time.

Detection by one vector or one pair does not depend on the others (verified by
probes and by a whole-program cross-check in every session), so coverage of any
subset of a program, exact pruning and compaction follow from the per-entry
detection sets without another simulation.
"""
from __future__ import annotations

from dataclasses import dataclass, field
import hashlib
import math
import os
from pathlib import Path
import random
import re
import subprocess
import tempfile
import uuid

from program_format import (EMPTY, SA_KEY, TF_KEY, Ports, Program, ProgramError, Vector,
                            pair_stil, read_program_stil, static_stil)
from tetramax_backend import SimulationNetlist, configuration, tcl_word
from tetramax_seats import SimulationError, per_run_timeout_s, run_tmax_subprocess

VERSION = 'program-sim-v1'
TCL = Path(__file__).with_name('scripts') / 'tmax_program_fault_sim.tcl'
MODELS = {'sa': 'stuck', 'tf': 'transition'}
FAULT_TYPES = {'sa': ('sa0', 'sa1'), 'tf': ('str', 'stf')}
_GROUPS = {'DT': {'DS', 'DI', 'DR', 'D2', 'TP', 'DT'}, 'PT': {'AP', 'NP', 'PT'},
           'UD': {'UU', 'UO', 'UT', 'UB', 'UR', 'UD'}, 'AU': {'AN', 'AU', 'AX'},
           'ND': {'NC', 'NO', 'ND'}}
CLASS_GROUP = {code: group for group, codes in _GROUPS.items() for code in codes}


def fingerprint() -> str:
    """Identity of the simulator code, for simulator_provenance."""
    h = hashlib.sha256(VERSION.encode())
    for path in (Path(__file__), TCL, Path(__file__).with_name('program_format.py')):
        h.update(path.read_bytes())
    return h.hexdigest()


def parse_fault_report(text: str, types: tuple[str, str]) -> tuple[dict, dict]:
    """Uncollapsed ``report_faults`` text -> ({(type, pin): code}, {(type, pin): representative})."""
    codes, reps, current = {}, {}, None
    for line in text.splitlines():
        fields = line.split(None, 2)
        if len(fields) != 3 or fields[0] not in types:
            continue
        key = (fields[0], fields[2].strip())
        if fields[1] == '--':
            if current is None:
                raise ValueError(f'Equivalent fault without representative: {line}')
            codes[key], reps[key] = codes[current], current
            continue
        if fields[1] not in CLASS_GROUP:
            raise ValueError(f'Unknown TetraMAX fault class {fields[1]!r}: {line}')
        codes[key], reps[key], current = fields[1], key, key
    return codes, reps


@dataclass
class ModelResult:
    """Fault classes of one fault model under one program."""
    key: str                        # 'sa' or 'tf'
    universe: dict                  # fault -> code before simulation (UD is known here)
    reps: dict                      # fault -> equivalence class representative
    detected_by: list               # per entry (static vector or pair): set of DT faults
    final: dict                     # fault -> group DT / PT / ND / UD / AU
    sub: dict                       # fault -> subclass used for diagnosis (NC / NO / AP / NP ...)

    @property
    def testable(self) -> list:
        return [f for f, g in self.final.items() if g != 'UD']

    def detected(self, entries=None) -> set:
        sets = self.detected_by if entries is None else [self.detected_by[i] for i in entries]
        return set().union(*sets) if sets else set()

    def coverage(self, entries=None, weights=None) -> float:
        testable = self.testable
        if not testable:
            return 1.0
        found = self.detected(entries)
        if weights is None:
            return len(found & set(testable)) / len(testable)
        total = sum(weights[f] for f in testable)
        return sum(weights[f] for f in testable if f in found) / total

    def tetramax_coverage(self) -> float:
        """TetraMAX's test coverage: PT credited at one half."""
        testable = self.testable
        if not testable:
            return 1.0
        dt = sum(self.final[f] == 'DT' for f in testable)
        pt = sum(self.final[f] == 'PT' for f in testable)
        return (dt + 0.5 * pt) / len(testable)

    def first_detections(self, order=None) -> list[int]:
        seen, counts = set(), []
        for s in (self.detected_by if order is None else [self.detected_by[i] for i in order]):
            new = s - seen
            counts.append(len(new))
            seen |= new
        return counts


@dataclass
class ProgramResult:
    ports: Ports
    program: Program
    good_outputs: list               # static view order, strings over 0 / 1 / x
    sa: ModelResult
    tf: ModelResult
    pin_nets: dict = field(default_factory=dict)   # pin path -> net, for stem names
    pin_order: dict = field(default_factory=dict)  # pin path -> report order

    # -- fidelity -------------------------------------------------------------
    def response_errors(self) -> list[tuple]:
        """[(label, output name, stated, good)] for every wrong output bit."""
        errors = []
        for (label, vector), good in zip(self.program.static_vectors(), self.good_outputs):
            for name, stated, true in zip(self.ports.outputs, vector.outputs, good):
                if stated != true:
                    errors.append((label, name, stated, true))
        return errors

    @property
    def output_bits(self) -> int:
        return len(self.good_outputs) * len(self.ports.outputs)

    @property
    def fidelity(self) -> float:
        return 1.0 if not self.output_bits else 1 - len(self.response_errors()) / self.output_bits

    # -- coverage --------------------------------------------------------------
    @property
    def c_sa(self) -> float:
        return self.sa.coverage()

    @property
    def c_tf(self) -> float:
        return self.tf.coverage()

    def sa_first(self) -> list[int]:
        return self.sa.first_detections()

    def tf_first(self) -> list[int]:
        return self.tf.first_detections()

    def redundant(self) -> tuple[list[int], list[int]]:
        """(pairs, stuck-at vectors) that add no first detection in evaluation order.

        Removing all of them leaves both coverages unchanged: every detected
        fault keeps its first detecting entry, which has a first detection.
        """
        n = len(self.program.transition)
        sa, tf = self.sa_first(), self.tf_first()
        pairs = [k for k in range(n) if tf[k] == 0 and sa[2 * k] == 0 and sa[2 * k + 1] == 0]
        vectors = [i for i in range(len(self.program.stuck_at)) if sa[2 * n + i] == 0]
        return pairs, vectors

    def redundant_cycles(self) -> int:
        pairs, vectors = self.redundant()
        return 2 * len(pairs) + len(vectors)

    def summary(self) -> dict:
        pairs, vectors = self.redundant()
        return {'c_sa': self.c_sa, 'c_tf': self.c_tf, 'tmax_sa': self.sa.tetramax_coverage(),
                'tmax_tf': self.tf.tetramax_coverage(), 'fidelity': self.fidelity,
                'response_errors': len(self.response_errors()), 'cycles': self.program.cycles,
                'n_sa': len(self.program.stuck_at), 'n_tf': len(self.program.transition),
                'redundant_pairs': len(pairs), 'redundant_sa': len(vectors),
                'redundant_cycles': self.redundant_cycles(),
                'x_fraction': x_fraction(self.program),
                'testable_sa': len(self.sa.testable), 'testable_tf': len(self.tf.testable)}

    def fault_name(self, fault) -> str:
        """A stem by its net as in v4, unless the net is a port name (then the pin path)."""
        kind, pin = fault
        net = self.pin_nets.get(pin)
        if net is None or net in self.ports.inputs or net in self.ports.outputs:
            return f'{kind} {pin}'
        return f'{kind} {net}'

    def transition_diagnosis(self, fault) -> str:
        """Why a transition fault is undetected, from the stuck-at detections of each T1.

        A slow to rise fault on a site is detected by a pair when T0 holds the site
        at 0 and T1 detects it stuck-at-0 (mirror case for slow to fall).
        """
        kind, pin = fault
        target = ('sa0' if kind == 'str' else 'sa1', pin)
        t1 = [k for k in range(len(self.program.transition)) if target in self.sa.detected_by[2 * k + 1]]
        if not t1:
            return 'not propagated: no T1 sets the final value and carries it to an output'
        return (f'not launched: T1 of pair{"s" if len(t1) > 1 else ""} '
                + ', '.join(map(str, t1[:8])) + (' ...' if len(t1) > 8 else '')
                + f' would detect it, but T0 does not hold the site at {"0" if kind == "str" else "1"}')


def x_fraction(program: Program) -> float:
    bits = ''.join(v.inputs for _, v in program.static_vectors())
    return bits.count('x') / len(bits) if bits else 0.0


# ---------------------------------------------------------------------------
# TetraMAX sessions
# ---------------------------------------------------------------------------
def _native(netlist: str) -> SimulationNetlist:
    model = SimulationNetlist(netlist)
    if any(model.native_names[n] != n for n in model.input_nets + model.output_nets):
        raise ProgramError('Renamed escaped ports are unsupported by the program simulator')
    return model


def _session(model: SimulationNetlist, fault_model: str, stil: str | None, count: int, *,
             update: bool = False, write_pins: bool = False, atpg_fill: str = '',
             timeout=None, cancel=None) -> dict:
    """Run one TetraMAX session and return the text of its output files."""
    binary, libraries = configuration()
    with tempfile.TemporaryDirectory(prefix='tmax_program_') as run:
        run = Path(run)
        (run / 'design.v').write_text(model.native_netlist)
        if stil is not None:
            (run / 'patterns.stil').write_text(stil)
        request_id = uuid.uuid4().hex
        values = {'verilog_file': run / 'design.v', 'top_module': model.native_top, 'model': fault_model,
                  'stil_file': run / 'patterns.stil', 'pattern_count': count, 'update': int(update),
                  'write_pins': int(write_pins), 'atpg_fill': atpg_fill, 'request_id': request_id}
        manifest = '\n'.join(f'set {k} {tcl_word(v)}' for k, v in values.items())
        manifest += '\nset cell_libraries [list ' + ' '.join(tcl_word(v) for v in libraries) + ']\n'
        (run / 'request.tcl').write_text(manifest)
        try:
            process = run_tmax_subprocess([binary, '-shell', '-nostartup', str(TCL)], cwd=str(run),
                                          env={**os.environ, 'REQUEST_FILE': str(run / 'request.tcl')},
                                          timeout_s=timeout or per_run_timeout_s(), cancel=cancel)
        except subprocess.CalledProcessError as exc:
            detail = (run / 'error.txt').read_text().strip() if (run / 'error.txt').exists() else ''
            errors = [l.strip() for l in (exc.stdout or '').splitlines() if re.match(r'^\s*Error:', l)]
            raise SimulationError(f'TetraMAX failed ({exc.returncode}): {detail} {" | ".join(errors)}'[:800]) from exc
        if (run / 'error.txt').exists():
            raise SimulationError(f"TetraMAX: {(run / 'error.txt').read_text().strip()[:500]}")
        if process.returncode or re.search(r'^\s*Error:', process.stdout, re.M):
            errors = [l.strip() for l in process.stdout.splitlines() if re.match(r'^\s*Error:', l)]
            raise SimulationError(f'TetraMAX failed ({process.returncode}): '
                                  f'{" | ".join(errors)[:500] or process.stderr[-500:]}')
        if (run / 'result.tsv').read_text().split() != ['complete', request_id]:
            raise SimulationError('Missing TetraMAX completion marker')
        return {p.name: p.read_text() for p in run.iterdir() if p.suffix in ('.txt', '.log', '.stil', '.tsv')}


def _model_result(key: str, files: dict, count: int) -> ModelResult:
    types = FAULT_TYPES[key]
    universe, reps = parse_fault_report(files['universe.txt'], types)
    if not universe:
        raise SimulationError(f'TetraMAX reported no {MODELS[key]} faults')
    detected_by, seen = [], {f: set() for f in universe}
    if 'all_undetectable.tsv' in files:
        if any(CLASS_GROUP[c] != 'UD' for c in universe.values()):
            raise SimulationError('TetraMAX counted no testable fault, but the fault list has some')
        return ModelResult(key, universe, reps, [set() for _ in range(count)],
                           {f: 'UD' for f in universe}, dict(universe))
    for k in range(count):
        if 'Fault simulation completed: #patterns=1,' not in files.get(f'fault_simulation_{k}.log', ''):
            raise SimulationError(f'TetraMAX {MODELS[key]} fault simulation incomplete for pattern {k}')
        codes, _ = parse_fault_report(files[f'faults_{k}.txt'], types)
        if set(codes) != set(universe):
            raise SimulationError('The fault list changed between patterns')
        detected_by.append({f for f, c in codes.items() if CLASS_GROUP[c] == 'DT'})
        for f, c in codes.items():
            seen[f].add(c)
    final, sub = {}, {}
    for f, code in universe.items():
        groups = {CLASS_GROUP[c] for c in seen[f]}
        if CLASS_GROUP[code] == 'UD':
            final[f], sub[f] = 'UD', code
        elif 'DT' in groups:
            final[f], sub[f] = 'DT', 'DS'
        elif 'PT' in groups:
            final[f], sub[f] = 'PT', sorted(c for c in seen[f] if CLASS_GROUP[c] == 'PT')[0]
        else:
            final[f] = 'ND'
            sub[f] = 'NO' if 'NO' in seen[f] else 'NC'
    if count:
        whole, _ = parse_fault_report(files['faults_all.txt'], types)
        union = {f for f, g in final.items() if g == 'DT'}
        if {f for f, c in whole.items() if CLASS_GROUP[c] == 'DT'} != union:
            raise SimulationError(f'{MODELS[key]} detections of single patterns differ from the whole program')
    return ModelResult(key, universe, reps, detected_by, final, sub)


def _check_good(files: dict, count: int):
    text = files.get('good_simulation.log', '')
    if not re.search(rf'#patterns\s*=\s*{count}\b', text) and not re.search(rf'#patterns\s*=\s*{count}/', text):
        raise SimulationError(f'TetraMAX good machine simulation did not read {count} patterns')


def simulate_program(netlist: str, program: Program, *, ports: Ports | None = None,
                     timeout=None, cancel=None) -> ProgramResult:
    """Simulate ``program`` for both fault models (two TetraMAX sessions)."""
    model = _native(netlist)
    ports = ports or Ports(tuple(model.input_nets), tuple(model.output_nets))
    vectors = [v for _, v in program.static_vectors()]
    for v in vectors:
        if len(v.inputs) != len(ports.inputs) or len(v.outputs) != len(ports.outputs):
            raise ProgramError('Vector widths differ from the circuit ports')
    files = _session(model, 'stuck', static_stil(ports, vectors) if vectors else None, len(vectors),
                     update=bool(vectors), write_pins=True, timeout=timeout, cancel=cancel)
    good_outputs = []
    if vectors:
        _check_good(files, len(vectors))
        rows = read_program_stil(files['updated.stil'], ports)
        if len(rows) != len(vectors) or any(r[1] != v.inputs for r, v in zip(rows, vectors)):
            raise SimulationError('Updated STIL patterns differ from the program')
        good_outputs = [r[2] for r in rows]
    sa = _model_result('sa', files, len(vectors))
    pin_nets, pin_order = {}, {}
    for i, line in enumerate(files.get('pins.tsv', '').splitlines()):
        path, net, direction, kind = (line.split('\t') + ['', '', '', ''])[:4]
        pin_order.setdefault(path, i)
        if direction == 'OUT' and kind not in ('PI', 'PO') and net:
            pin_nets[path] = net.lstrip('/')
    pairs = program.transition
    t1 = [good_outputs[2 * k + 1] for k in range(len(pairs))]
    tf_files = _session(model, 'transition', pair_stil(ports, pairs, t1) if pairs else None, len(pairs),
                        timeout=timeout, cancel=cancel)
    if pairs:
        _check_good(tf_files, len(pairs))
        if not re.search(r'#fail_pats\s*=\s*0\(0\)', tf_files['good_simulation.log']):
            raise SimulationError('Pair view fails its own good machine responses (mode order)')
    tf = _model_result('tf', tf_files, len(pairs))
    return ProgramResult(ports, program, good_outputs, sa, tf, pin_nets, pin_order)


def with_good_outputs(program: Program, result: ProgramResult) -> Program:
    return program.with_outputs(result.good_outputs)


# ---------------------------------------------------------------------------
# Top-off ATPG, reference programs, pruning and compaction
# ---------------------------------------------------------------------------
def topoff(netlist: str, program: Program = EMPTY, *, models=('tf', 'sa'), fill: str = 'X',
           timeout=None, cancel=None) -> Program:
    """``program`` followed by TetraMAX ATPG for the faults it leaves.

    Transition top-off runs first and writes native pairs, stuck-at top-off runs
    on the static view of everything before it. Every output of the returned
    program is the good machine response.
    """
    model = _native(netlist)
    ports = Ports(tuple(model.input_nets), tuple(model.output_nets))
    current = program
    if current.entries:
        current = with_good_outputs(current, simulate_program(netlist, current, ports=ports,
                                                              timeout=timeout, cancel=cancel))
    for key in models:
        good = [v.outputs for _, v in current.static_vectors()]
        if key == 'tf':
            pairs = current.transition
            stil = pair_stil(ports, pairs, [good[2 * k + 1] for k in range(len(pairs))]) if pairs else None
            files = _session(model, 'transition', stil, len(pairs), atpg_fill=fill, timeout=timeout, cancel=cancel)
        else:
            vectors = [v for _, v in current.static_vectors()]
            files = _session(model, 'stuck', static_stil(ports, vectors) if vectors else None, len(vectors),
                             atpg_fill=fill, timeout=timeout, cancel=cancel)
        rows = read_program_stil(files['topoff.stil'], ports) if 'topoff.stil' in files else []
        if key == 'tf':
            if any(t0 is None for t0, _, _ in rows):
                raise SimulationError('Transition ATPG wrote a pattern without T0')
            new = Program((), tuple((Vector(t0, 'x' * len(ports.outputs)), Vector(t1, out))
                                    for t0, t1, out in rows))
        else:
            if any(t0 is not None for t0, _, _ in rows):
                raise SimulationError('Stuck-at ATPG wrote a transition pair')
            new = Program(tuple(Vector(t1, out) for _, t1, out in rows), ())
        current = current + new
        if new.entries:
            current = with_good_outputs(current, simulate_program(netlist, current, ports=ports,
                                                                  timeout=timeout, cancel=cancel))
    return current


def prune(program: Program, result: ProgramResult) -> Program:
    """Remove every redundant entry. Both coverages stay exactly the same."""
    pairs, vectors = result.redundant()
    return program.subset([k for k in range(len(program.transition)) if k not in set(pairs)],
                          [i for i in range(len(program.stuck_at)) if i not in set(vectors)])


def _entry_sets(result: ProgramResult):
    """[(kind, index, tf faults, sa faults)] in evaluation order."""
    n = len(result.program.transition)
    out = [('tf', k, result.tf.detected_by[k], result.sa.detected_by[2 * k] | result.sa.detected_by[2 * k + 1])
           for k in range(n)]
    out += [('sa', i, set(), result.sa.detected_by[2 * n + i]) for i in range(len(result.program.stuck_at))]
    return out


def compact(program: Program, result: ProgramResult) -> Program:
    """Reverse order fault simulation over the per-entry sets, then a forward prune.

    The union of detected faults of both models is preserved exactly.
    """
    return program.subset(*compact_indices(result))


def compact_indices(result: ProgramResult) -> tuple[list[int], list[int]]:
    """(pairs, stuck-at vectors) that :func:`compact` keeps."""
    entries = _entry_sets(result)
    covered_tf, covered_sa, keep = set(), set(), []
    for kind, index, tf, sa in reversed(entries):
        if tf - covered_tf or sa - covered_sa:
            keep.append((kind, index))
            covered_tf |= tf
            covered_sa |= sa
    kept = set(keep)
    # Forward pass: drop entries whose faults the remaining entries cover anyway.
    order = [e for e in entries if (e[0], e[1]) in kept]
    for e in list(order):
        rest = [o for o in order if o is not e]
        tf_rest = set().union(*(o[2] for o in rest)) if rest else set()
        sa_rest = set().union(*(o[3] for o in rest)) if rest else set()
        if e[2] <= tf_rest and e[3] <= sa_rest:
            order.remove(e)
    return (sorted(i for k, i, _, _ in order if k == 'tf'),
            sorted(i for k, i, _, _ in order if k == 'sa'))


def reference_programs(netlist: str, *, timeout=None) -> tuple[Program, ProgramResult, Program, ProgramResult]:
    """(reference, its result, compact reference, its result) as in Section 5.1 of the design."""
    reference = topoff(netlist, EMPTY, timeout=timeout)
    result = simulate_program(netlist, reference, timeout=timeout)
    small = compact(reference, result)
    small_result = simulate_program(netlist, small, timeout=timeout)
    for key in ('sa', 'tf'):
        if getattr(small_result, f'c_{key}') + 1e-12 < getattr(result, f'c_{key}'):
            raise SimulationError('Compaction lost coverage, so detection is not independent per entry')
    return reference, result, small, small_result


# ---------------------------------------------------------------------------
# Random baselines and difficulty weights
# ---------------------------------------------------------------------------
def random_program(ports: Ports, pairs: int, rng: random.Random) -> Program:
    bits = lambda n: ''.join(rng.choice('01') for _ in range(n))
    x = 'x' * len(ports.outputs)
    return Program((), tuple((Vector(bits(len(ports.inputs)), x), Vector(bits(len(ports.inputs)), x))
                             for _ in range(pairs)))


def random_pool(netlist: str, pairs: int, seed: int = 0, *, timeout=None) -> ProgramResult:
    """A pool of fully specified random pairs, simulated once per circuit."""
    ports = Ports.from_netlist(netlist)
    return simulate_program(netlist, random_program(ports, pairs, random.Random(seed)), ports=ports,
                            timeout=timeout)


def length_grid(reference_cycles: int, factor: int = 4) -> list[int]:
    """Doubling grid of test cycles (even, so whole pairs) up to factor times the reference."""
    top, grid, length = max(2, factor * reference_cycles), [], 2
    while length < top:
        grid.append(length)
        length *= 2
    return grid + [top + top % 2]


def miss_rates(pool: ProgramResult, lengths, samples: int = 32, seed: int = 0) -> dict:
    """{'sa'|'tf': {length: {fault: fraction of random programs that miss it}}}.

    A random program of L cycles is L/2 pairs drawn without replacement from the
    pool. Its stuck-at credit comes from both vectors of each pair.
    """
    rng = random.Random(seed)
    n = len(pool.program.transition)
    out = {'sa': {}, 'tf': {}}
    for length in lengths:
        k = max(1, length // 2)
        if k > n:
            raise ValueError(f'Pool of {n} pairs cannot sample programs of {k} pairs')
        miss = {'sa': {f: 0 for f in pool.sa.testable}, 'tf': {f: 0 for f in pool.tf.testable}}
        for _ in range(samples):
            chosen = rng.sample(range(n), k)
            found = {'tf': pool.tf.detected(chosen),
                     'sa': pool.sa.detected([2 * i for i in chosen] + [2 * i + 1 for i in chosen])}
            for key in miss:
                for f in miss[key]:
                    miss[key][f] += f not in found[key]
        for key in miss:
            out[key][length] = {f: c / samples for f, c in miss[key].items()}
    return out


def interpolate_miss(rates: dict, length: int) -> dict:
    """m_f at ``length`` cycles, linear in log length between grid points."""
    grid = sorted(rates)
    if length <= grid[0]:
        return dict(rates[grid[0]])
    if length >= grid[-1]:
        return dict(rates[grid[-1]])
    hi = next(g for g in grid if g >= length)
    lo = grid[grid.index(hi) - 1]
    t = (math.log(length) - math.log(lo)) / (math.log(hi) - math.log(lo))
    return {f: (1 - t) * rates[lo][f] + t * rates[hi][f] for f in rates[lo]}


def weights(miss: dict, epsilon: float = 0.1) -> dict:
    """w_f = epsilon + (1 - epsilon) m_f, fixed for a circuit at the reference length."""
    return {f: epsilon + (1 - epsilon) * m for f, m in miss.items()}


# ---------------------------------------------------------------------------
# Report
# ---------------------------------------------------------------------------
_SA_DIAGNOSIS = {'NC': 'not excited by any vector', 'NO': 'excited but not propagated to an output'}


def _classes(result: ProgramResult, model: ModelResult, group: str):
    members = {}
    for f, g in model.final.items():
        if g == group:
            members.setdefault(model.reps[f], []).append(f)
    order = lambda rep: (result.pin_order.get(rep[1], 1 << 30), rep[1], rep[0])
    return [(rep, members[rep]) for rep in sorted(members, key=order)]


def _n(count, word):
    return f'{count} {word}{"" if count == 1 else "s"}'


def _counts(values, limit):
    items = [f'{i}:{v}' for i, v in enumerate(values)]
    return ' '.join(items[:limit]) + (f' ... ({len(items) - limit} more)' if len(items) > limit else '')


def render_report(result: ProgramResult, module: str = 'circuit', *, max_classes: int = 32,
                  max_errors: int = 16, max_entries: int = 256) -> str:
    """The text the tool returns to the model (design Section 3.4)."""
    p = result.program
    n = len(p.transition)
    errors = result.response_errors()
    lines = [f'SIMULATION REPORT for {module}',
             f'program: {_n(len(p.stuck_at), "stuck-at vector")}, {_n(n, "transition pair")}, '
             f'{_n(p.cycles, "test cycle")}',
             f'expected outputs: {len(result.good_outputs) - len({e[0] for e in errors})} of '
             f'{_n(len(result.good_outputs), "vector")} correct']
    for label, name, stated, good in errors[:max_errors]:
        where = f'stuck-at {label[1]}' if label[0] == SA_KEY else f'transition {label[1]} {label[2]}'
        lines.append(f'  {where}, output {name}: stated {stated}, good machine {good}')
    if len(errors) > max_errors:
        lines.append(f'  ... {len(errors) - max_errors} more wrong output bits')
    for key, name in (('sa', 'stuck-at'), ('tf', 'transition')):
        m = getattr(result, key)
        groups = [m.final[f] for f in m.final]
        lines.append(f'{name}: {groups.count("DT")} of {len(m.testable)} testable detected '
                     f'({100 * m.coverage():.1f}%), {groups.count("PT")} possibly detected, '
                     f'{groups.count("UD")} undetectable')
    if n:
        sa, tf = result.sa_first(), result.tf_first()
        lines.append('first transition detections by pair: ' + _counts(tf, max_entries))
        lines.append('first stuck-at detections by pair (T0/T1): ' + _counts(
            [f'{sa[2 * k]}/{sa[2 * k + 1]}' for k in range(n)], max_entries))
    if p.stuck_at:
        lines.append('first stuck-at detections by stuck-at vector: '
                     + _counts(result.sa_first()[2 * n:], max_entries))
    pairs, vectors = result.redundant()
    if pairs or vectors:
        lines.append('redundant entries: ' + ', '.join([f'transition {k}' for k in pairs]
                                                         + [f'stuck-at {i}' for i in vectors]))
    for key, name in (('tf', 'transition'), ('sa', 'stuck-at')):
        m = getattr(result, key)
        for group, title in (('ND', 'undetected'), ('PT', 'possibly detected')):
            classes = _classes(result, m, group)
            if not classes:
                continue
            total = sum(len(v) for _, v in classes)
            lines.append(f'{title} {name} faults ({len(classes)} class{"es" if len(classes) != 1 else ""}, {total} fault{"s" if total != 1 else ""}'
                         + (f', first {max_classes} shown' if len(classes) > max_classes else '') + '):')
            for rep, members in classes[:max_classes]:
                size = f' ({len(members)} equivalent)' if len(members) > 1 else ''
                if group == 'PT':
                    reason = 'reaches an output only as x'
                elif key == 'tf':
                    reason = result.transition_diagnosis(rep)
                else:
                    reason = _SA_DIAGNOSIS['NO' if any(m.sub[f] == 'NO' for f in members) else 'NC']
                lines.append(f'  {result.fault_name(rep)}{size}  {reason}')
    return '\n'.join(lines)
