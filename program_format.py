"""Complete test programs: JSON format, STIL views, prompts and reports.

A program has a stuck-at section of single vectors and a transition section of
(T0, T1) pairs. Every vector is ``[inputs, outputs]``: two strings over
``0``, ``1`` and ``x`` in the input and output order of :class:`Ports`.

    {"stuck-at": {"0": ["100", "1"]},
     "transition": {"0": {"T0": ["0x0", "0"], "T1": ["1x0", "1"]}}}

Simulation semantics (docs/proposals/TEST_PROGRAM_GENERATION.md, Section 2.2):
an input ``x`` is an unknown, never filled. An output ``x`` is not compared and
is correct only where the good machine is X. TetraMAX reads two views of one
program. The static view applies every vector as its own capture (pairs first,
T0 then T1, then the stuck-at section) and scores stuck-at faults and
fidelity. The pair view writes each pair in TetraMAX's native transition form,
``V {T0}`` followed by a capture of T1, so launches are credited only inside a
pair.

This module has no TetraMAX dependency. ``program_sim`` runs the simulator.
(It is not named test_*.py so that pytest never collects it.)
"""
from __future__ import annotations

from dataclasses import dataclass
import json
import re
from typing import Iterable, Mapping, Sequence

FORMAT_VERSION = 'test-program-json-v1'
SA_KEY = 'stuck-at'
TF_KEY = 'transition'
PAIR_KEYS = ('T0', 'T1')
ALPHABET = frozenset('01x')
TOOL_NAME = 'fault_simulate_program'


class ProgramError(ValueError):
    """A malformed program. The message is shown to the model."""


@dataclass(frozen=True)
class Vector:
    inputs: str
    outputs: str

    def as_list(self):
        return [self.inputs, self.outputs]


@dataclass(frozen=True)
class Program:
    stuck_at: tuple[Vector, ...] = ()
    transition: tuple[tuple[Vector, Vector], ...] = ()

    @property
    def cycles(self) -> int:
        """Test cycles: one per stuck-at vector, two per pair."""
        return len(self.stuck_at) + 2 * len(self.transition)

    @property
    def entries(self) -> int:
        return len(self.stuck_at) + len(self.transition)

    def to_json(self) -> dict:
        return {SA_KEY: {str(i): v.as_list() for i, v in enumerate(self.stuck_at)},
                TF_KEY: {str(k): {'T0': a.as_list(), 'T1': b.as_list()}
                         for k, (a, b) in enumerate(self.transition)}}

    def dumps(self, indent: bool = False) -> str:
        if not indent:
            return json.dumps(self.to_json(), separators=(', ', ': '))
        sa = ',\n'.join(f'  "{i}": {json.dumps(v.as_list())}' for i, v in enumerate(self.stuck_at))
        tf = ',\n'.join(f'  "{k}": {{"T0": {json.dumps(a.as_list())}, "T1": {json.dumps(b.as_list())}}}'
                        for k, (a, b) in enumerate(self.transition))
        return ('{"stuck-at": {' + (f'\n{sa}\n' if sa else '') + '},\n'
                ' "transition": {' + (f'\n{tf}\n' if tf else '') + '}}')

    def static_vectors(self) -> list[tuple[tuple, Vector]]:
        """The static view: pairs first (T0 then T1), then the stuck-at section."""
        out = []
        for k, (a, b) in enumerate(self.transition):
            out += [((TF_KEY, k, 'T0'), a), ((TF_KEY, k, 'T1'), b)]
        out += [((SA_KEY, i), v) for i, v in enumerate(self.stuck_at)]
        return out

    def with_outputs(self, outputs: Sequence[str]) -> 'Program':
        """Replace every output string, in static view order."""
        vectors = self.static_vectors()
        if len(outputs) != len(vectors):
            raise ValueError('One output string per static vector is required')
        new = {label: Vector(v.inputs, o) for (label, v), o in zip(vectors, outputs)}
        return Program(tuple(new[(SA_KEY, i)] for i in range(len(self.stuck_at))),
                       tuple((new[(TF_KEY, k, 'T0')], new[(TF_KEY, k, 'T1')])
                             for k in range(len(self.transition))))

    def subset(self, pairs: Iterable[int] = (), stuck_at: Iterable[int] = ()) -> 'Program':
        return Program(tuple(self.stuck_at[i] for i in stuck_at),
                       tuple(self.transition[k] for k in pairs))

    def __add__(self, other: 'Program') -> 'Program':
        return Program(self.stuck_at + other.stuck_at, self.transition + other.transition)


EMPTY = Program()


@dataclass(frozen=True)
class Ports:
    """Canonical input and output order, from the netlist declarations."""
    inputs: tuple[str, ...]
    outputs: tuple[str, ...]

    @classmethod
    def from_netlist(cls, netlist: str) -> 'Ports':
        from tetramax_backend import SimulationNetlist
        model = SimulationNetlist(netlist)
        return cls(tuple(model.input_nets), tuple(model.output_nets))


def _indexed(section, name, parse_item):
    if isinstance(section, list):
        items = list(section)
    elif isinstance(section, dict):
        keys = list(section)
        if any(not isinstance(k, str) or not re.fullmatch(r'0|[1-9]\d*', k) for k in keys):
            raise ProgramError(f'"{name}" keys must be the indices "0", "1", ... as strings')
        if sorted(int(k) for k in keys) != list(range(len(keys))):
            raise ProgramError(f'"{name}" indices must run from "0" to "{len(keys) - 1}" without gaps')
        items = [section[str(i)] for i in range(len(keys))]
    else:
        raise ProgramError(f'"{name}" must be an object indexed by "0", "1", ...')
    return tuple(parse_item(item, f'{name} {i}') for i, item in enumerate(items))


def _vector(value, where, ports: Ports | None):
    if (not isinstance(value, (list, tuple)) or len(value) != 2
            or not all(isinstance(s, str) for s in value)):
        raise ProgramError(f'{where} must be [inputs, outputs], two strings')
    inputs, outputs = value
    for kind, bits, width in (('inputs', inputs, ports and len(ports.inputs)),
                              ('outputs', outputs, ports and len(ports.outputs))):
        if set(bits) - ALPHABET:
            raise ProgramError(f'{where} {kind} may contain only 0, 1 and x: "{bits}"')
        if width is not None and len(bits) != width:
            raise ProgramError(f'{where} {kind} has {len(bits)} bits, the circuit has {width}')
    return Vector(inputs, outputs)


def parse_program(value, ports: Ports | None = None) -> Program:
    """Validate a model-written program (object or JSON text)."""
    if isinstance(value, str):
        try:
            value = json.loads(value)
        except json.JSONDecodeError as exc:
            raise ProgramError(f'program is not valid JSON: {exc.msg} at character {exc.pos}') from exc
    if not isinstance(value, dict):
        raise ProgramError('program must be a JSON object with "stuck-at" and "transition"')
    extra = set(value) - {SA_KEY, TF_KEY}
    if extra:
        raise ProgramError(f'unknown program keys {sorted(extra)}, expected "stuck-at" and "transition"')
    missing = {SA_KEY, TF_KEY} - set(value)
    if missing:
        raise ProgramError(f'program is missing {sorted(missing)} (use {{}} for an empty section)')

    def pair(item, where):
        if not isinstance(item, dict) or set(item) != set(PAIR_KEYS):
            raise ProgramError(f'{where} must be an object with exactly "T0" and "T1"')
        return tuple(_vector(item[t], f'{where} {t}', ports) for t in PAIR_KEYS)

    return Program(_indexed(value[SA_KEY], SA_KEY, lambda v, w: _vector(v, w, ports)),
                   _indexed(value[TF_KEY], TF_KEY, pair))


# ---------------------------------------------------------------------------
# STIL views
# ---------------------------------------------------------------------------
def _quote(name: str) -> str:
    if any(c in name for c in '\n\r\x00'):
        raise ValueError('Invalid STIL signal name')
    return '"' + name.replace('"', '\\"') + '"'


def _stil_inputs(bits: str) -> str:
    return bits.replace('x', 'N')


def _stil_outputs(bits: str | None, width: int) -> str:
    if bits is None:
        return 'X' * width
    return bits.translate(str.maketrans('01x', 'LHX'))


def _header(ports: Ports) -> str:
    signals = '\n'.join(f'  {_quote(n)} {d};' for names, d in ((ports.inputs, 'In'), (ports.outputs, 'Out'))
                        for n in names)
    groups = '\n'.join(f'  "{g}" = \'{" + ".join(_quote(n) for n in names)}\';'
                       for g, names in (('_pi', ports.inputs), ('_po', ports.outputs)))
    npi, npo = len(ports.inputs), len(ports.outputs)
    return f'''STIL 1.0 {{ Design 2005; }}
Signals {{
{signals}
}}
SignalGroups {{
{groups}
}}
Timing {{ WaveformTable "w" {{ Period '100ns'; Waveforms {{
  "_pi" {{ 0 {{ '0ns' D; }} }}
  "_pi" {{ 1 {{ '0ns' U; }} }}
  "_pi" {{ N {{ '0ns' N; }} }}
  "_pi" {{ Z {{ '0ns' Z; }} }}
  "_po" {{ X {{ '0ns' X; }} }}
  "_po" {{ H {{ '0ns' X; '40ns' H; }} }}
  "_po" {{ L {{ '0ns' X; '40ns' L; }} }}
  "_po" {{ T {{ '0ns' X; '40ns' T; }} }}
}} }} }}
ScanStructures {{ }}
PatternBurst "burst" {{ PatList {{ "pattern" {{ }} }} }}
PatternExec {{ PatternBurst "burst"; }}
Procedures {{ "capture" {{
  W "w";
  C {{ "_po"={"X" * npo}; }}
  "forcePI": V {{ "_pi"={"#" * npi}; }}
  "measurePO": V {{ "_po"={"#" * npo}; }}
}} }}
MacroDefs {{ }}
Pattern "pattern" {{
  W "w";
  C {{ "_pi"={"0" * npi}; "_po"={"X" * npo}; }}
'''


def static_stil(ports: Ports, vectors: Sequence[Vector], outputs: Sequence[str | None] | None = None) -> str:
    """Every vector as its own capture. ``outputs`` overrides the stated outputs."""
    npo = len(ports.outputs)
    body = []
    for k, v in enumerate(vectors):
        po = v.outputs if outputs is None else outputs[k]
        body.append(f'  "pattern {k}": Call "capture" {{ "_pi"={_stil_inputs(v.inputs)}; '
                    f'"_po"={_stil_outputs(po, npo)}; }}')
    return _header(ports) + '\n'.join(body) + ('\n' if body else '') + '}\n'


def pair_stil(ports: Ports, pairs: Sequence[tuple[Vector, Vector]], t1_outputs: Sequence[str | None]) -> str:
    """TetraMAX's native transition form: T0 forced, T1 captured and measured."""
    npo = len(ports.outputs)
    body = [f'  "pattern {k}": V {{ "_pi"={_stil_inputs(a.inputs)}; }} Call "capture" {{ '
            f'"_pi"={_stil_inputs(b.inputs)}; "_po"={_stil_outputs(t1_outputs[k], npo)}; }}'
            for k, (a, b) in enumerate(pairs)]
    return _header(ports) + '\n'.join(body) + ('\n' if body else '') + '}\n'


_QUOTED = r'"(?:\\.|[^"\\])*"'


def _unquote(token):
    return re.sub(r'\\([\\"])', r'\1', token[1:-1])


def read_program_stil(text: str, ports: Ports) -> list[tuple[str | None, str, str]]:
    """Patterns of a TetraMAX STIL file, remapped to ``ports`` order.

    Each pattern is ``(t0_inputs, t1_inputs, t1_outputs)``. ``t0_inputs`` is None
    for a single capture and the force-only vector of a transition pair otherwise.
    """
    text = re.sub(_QUOTED + r'|//[^\n]*|/\*.*?\*/|Ann\s*\{\*.*?\*\}',
                  lambda m: m[0] if m[0].startswith('"') else ' ', text, flags=re.S)
    groups = re.findall(r'\bSignalGroups\s*\{([^{}]*)\}', text, re.S)
    if len(groups) != 1:
        raise ValueError('Expected one SignalGroups block')

    def group(name):
        expr = re.findall(r'"' + name + r'"\s*=\s*\x27([^\x27]*)\x27\s*;', groups[0])
        if len(expr) != 1:
            raise ValueError(f'Expected exactly one {name} group')
        return [_unquote(x) for x in re.findall(_QUOTED, expr[0])]

    pi, po = group('_pi'), group('_po')
    if sorted(pi) != sorted(ports.inputs) or sorted(po) != sorted(ports.outputs):
        raise ValueError('STIL signal groups differ from the netlist ports')
    pi_index = [pi.index(n) for n in ports.inputs]
    po_index = [po.index(n) for n in ports.outputs]
    remap_in = lambda bits: ''.join(bits[i] for i in pi_index).replace('N', 'x')
    remap_out = lambda bits: ''.join(bits[i] for i in po_index).translate(str.maketrans('LHX', '01x'))
    body = text.split('Pattern "_pattern_"', 1)[-1] if 'Pattern "_pattern_"' in text else text
    labels = re.findall(r'"pattern\s+(\d+)"\s*:', body)
    found = re.findall(
        r'"pattern\s+(\d+)"\s*:\s*(?:V\s*\{\s*"_pi"\s*=\s*([01N\s]+);\s*\}\s*)?'
        r'Call\s+"capture"\s*\{\s*"_pi"\s*=\s*([01N\s]+);\s*"_po"\s*=\s*([HLX\s]+);\s*\}', body)
    if len(found) != len(labels) or [int(f[0]) for f in found] != list(range(len(found))):
        raise ValueError('Unsupported or unnumbered STIL patterns')
    squash = lambda s: re.sub(r'\s+', '', s)
    rows = []
    for _, t0, t1, out in found:
        t0, t1, out = squash(t0), squash(t1), squash(out)
        if (t0 and len(t0) != len(pi)) or len(t1) != len(pi) or len(out) != len(po):
            raise ValueError('STIL pattern width differs from its signal groups')
        rows.append((remap_in(t0) if t0 else None, remap_in(t1), remap_out(out)))
    return rows


# ---------------------------------------------------------------------------
# Prompt
# ---------------------------------------------------------------------------
SYSTEM_PROMPT = """You are a test engineer writing a complete manufacturing test program for a combinational gate-level netlist.

A test program is a JSON object with two sections:
- "stuck-at": single vectors, indexed "0", "1", ...
- "transition": pairs indexed "0", "1", ..., each {"T0": vector, "T1": vector}. T0 sets the initial value of a net and T1 switches it and carries the effect to an output.
Each vector is [inputs, outputs]: two strings over 0, 1 and x in the declared input and output order. An input x is a don't care and is simulated as unknown. An output must be the good machine response, and x is correct only where the response is unknown.

Stuck-at faults are credited over every vector the program applies, including T0 and T1. Transition faults are credited only inside a pair. Coverage counts detected faults only, not possibly detected ones.

Call the tool fault_simulate_program with your complete program to fault simulate it against every stuck-at and transition fault. Read the report, then write a complete improved program. Aim for the highest coverage of both fault models, keep every entry useful, and specify only the input bits a test needs."""


# Netlist-only task (2026-11-05): the model sees only the netlist and writes one
# complete program. It never reads a report, so the prompt does not mention one.
NETLIST_SYSTEM_PROMPT = SYSTEM_PROMPT.rsplit('\n\n', 1)[0] + """

Call the tool fault_simulate_program once with your complete program. Aim for the highest coverage of both fault models, keep every entry useful, and specify only the input bits a test needs."""

# The task description without the tool sentence, for a teacher that answers in text.
PROGRAM_FORMAT_TEXT = '\n\n'.join(SYSTEM_PROMPT.split('\n\n')[1:3])

def tool_schema() -> dict:
    return {'type': 'function', 'function': {
        'name': TOOL_NAME,
        'description': 'Fault simulate a complete test program against every stuck-at and transition fault '
                       'of the netlist and return a coverage report.',
        'parameters': {'type': 'object', 'properties': {
            'program': {'type': 'object', 'description': 'The complete test program, '
                        '{"stuck-at": {"0": [inputs, outputs], ...}, '
                        '"transition": {"0": {"T0": [inputs, outputs], "T1": [inputs, outputs]}, ...}}'},
            'doc_id': {'type': 'string', 'description': 'Netlist ID to simulate'}},
            'required': ['program', 'doc_id']}}}


def user_prompt(module: str, doc_id: str, netlist: str, ports: Ports, program: Program | None = None,
                report: str | None = None, history: Sequence[Mapping] = ()) -> str:
    """The memoryless state: netlist, latest program and its report, and a coverage history line."""
    parts = [f'Netlist ID: {doc_id}', f'Module: {module}',
             f'Inputs, in vector order ({len(ports.inputs)}): ' + ' '.join(ports.inputs),
             f'Outputs, in vector order ({len(ports.outputs)}): ' + ' '.join(ports.outputs),
             'Netlist:', '```verilog', netlist.strip(), '```']
    if program is None:
        parts.append('Write a complete test program for this netlist.')
    else:
        if history:
            parts.append('Coverage history: ' + '; '.join(
                f'round {h["round"]}: stuck-at {100 * h["sa"]:.1f}%, transition {100 * h["tf"]:.1f}%, '
                f'{h["cycles"]} cycles' for h in history))
        parts += ['Latest program:', '```json', program.dumps(indent=True), '```',
                  'Its simulation report:', '```', report.strip() if report else '(none)', '```',
                  'Write a complete improved program and simulate it.']
    return '\n'.join(parts)


def tool_call_text(program: Program, doc_id: str) -> str:
    return ('<tool_call>' + json.dumps({'name': TOOL_NAME, 'arguments': {
        'program': program.to_json(), 'doc_id': doc_id}}) + '</tool_call>')
