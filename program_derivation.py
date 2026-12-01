"""Exact derivations of test program entries from the netlist (the reasoning skeleton).

For one transition pair the derivation says, from three-valued simulation of the
netlist itself:

* which fault the pair is written for (the one it detects first, chosen by
  TetraMAX in program_sim) and which edge it needs;
* T0: the value the site must hold, the gate that drives the site and the
  values of that gate's inputs, and the primary inputs in the site's cone;
* T1: the final value at the site, and how a slow edge (the site stuck at its
  initial value) travels: every gate on the difference path, its input ports,
  the values of its other (side) inputs, and the outputs where good and faulty
  machines differ;
* which input bits stay x, and the expected outputs of T0 and T1.

A stuck-at vector gets the same account with one vector. Nothing here is
predicted: every value is simulated, and :func:`check_against` compares the
good machine outputs with TetraMAX's before a derivation is used. The text is
what a test engineer writes when deriving a program from the netlist.
"""
from __future__ import annotations

from functools import lru_cache
import json
from pathlib import Path
import re

from fault_sim import OptimizedNetlist, _compile_gate_port, _normalize_gate_func

DECL_RE = re.compile(r"""
    ^\s*(?P<kind>input|output|inout|wire|reg)\b\s*
    (?P<packed>\[\s*\d+\s*:\s*\d+\s*\])?\s*(?P<rest>[^;]+);
""", re.VERBOSE | re.MULTILINE)
NAME_RE = re.compile(r"""
    ^\s*(?P<name>(?:\\[^\s]+)|(?:[A-Za-z_]\w*))\s*(?P<unpacked>\[\s*\d+\s*:\s*\d+\s*\])?\s*$
""", re.VERBOSE)
X = 'x'
MAX_PATH_GATES = 6
MAX_SIDE_INPUTS = 4


@lru_cache(maxsize=1)
def gate_functions():
    config = Path(__file__).with_name('sim_config.json')
    return _normalize_gate_func(json.loads(config.read_text())['gate_funcs'])


def _bare(name: str) -> str:
    return name.strip().lstrip('\\').strip()


class Logic:
    """Three-valued good and faulty simulation with stem and branch faults."""

    def __init__(self, netlist: str):
        funcs = gate_functions()
        self.model = OptimizedNetlist(netlist, funcs, DECL_RE, NAME_RE)
        self.inputs = list(self.model.input_nets)
        self.outputs = list(self.model.output_nets)
        self.meta = {}           # out net -> (cell type, instance, out port, {in port: net})
        for cell, inst, out_port, out_net, ins in self.model.gate_metadata:
            # fault_sim builds the port map from a set, so its order follows the
            # process's string hashing; sort it so derivations are reproducible.
            self.meta[out_net] = (cell, inst, out_port, dict(sorted(ins.items())))
        self.by_instance = {_bare(m[1]): (net, m) for net, m in self.meta.items()}
        self.fanin = {}
        for net, (_, _, _, ins) in self.meta.items():
            self.fanin[net] = [n for n in ins.values() if not n.isdigit()]
        for kind, net, *rest in self.model.instructions:
            if kind == 'assign_net':
                self.fanin.setdefault(net, [rest[0]])
        self.order = self._order()

    def _order(self) -> list:
        """Driven nets in a topological order that ties break by name.

        fault_sim's instruction order follows set iteration for cells with several
        outputs (full adders), so it changes with the process's string hashing.
        """
        import heapq
        nets = [i[1] for i in self.model.instructions if i[0] != 'assign_const']
        driven = set(nets)
        pending = {n: {d for d in self.fanin.get(n, []) if d in driven and d != n} for n in nets}
        users = {}
        for n, deps in pending.items():
            for d in deps:
                users.setdefault(d, []).append(n)
        ready = [n for n, deps in pending.items() if not deps]
        heapq.heapify(ready)
        order = []
        while ready:
            n = heapq.heappop(ready)
            order.append(n)
            for u in users.get(n, []):
                pending[u].discard(n)
                if not pending[u]:
                    heapq.heappush(ready, u)
        return order + sorted(n for n in driven if n not in set(order))

    # -- sites ---------------------------------------------------------------
    def site(self, pin: str):
        """TetraMAX pin -> ('net', net) for a stem, ('pin', instance, port, net) for a branch."""
        pin = pin.strip()
        if '/' in pin:
            inst, port = pin.rsplit('/', 1)
            found = self.by_instance.get(_bare(inst))
            if found is None:
                return None
            out_net, (_, _, out_port, ins) = found
            if port == out_port:
                return ('net', out_net)
            if port in ins:
                return ('pin', _bare(inst), port, ins[port])
            return None
        name = _bare(pin)
        return ('net', name) if name in self.inputs or name in self.outputs or name in self.meta else None

    # -- simulation -----------------------------------------------------------
    def simulate(self, bits: str, fault=None) -> dict:
        """Net values for one input vector (string in input order); fault = (site, value)."""
        values = {net: (X if b == 'x' else int(b)) for net, b in zip(self.inputs, bits)}
        stem = fault[0][1] if fault and fault[0][0] == 'net' else None
        if stem in values:
            values[stem] = fault[1]

        def get(net):
            if isinstance(net, str) and net.isdigit():
                return int(net)
            return values.get(net, X)

        for instr in self.model.instructions:
            kind, net = instr[0], instr[1]
            if kind == 'assign_const':
                values.setdefault(net, instr[2])
            elif kind == 'assign_net':
                values[net] = get(instr[2])
            elif kind == 'gate':
                _, out_net, lut, syms, input_map, _ = instr
                inst = _bare(self.meta[out_net][1]) if out_net in self.meta else None
                args = []
                for port in syms:
                    v = get(input_map.get(port))
                    if fault and fault[0][0] == 'pin' and fault[0][1] == inst and fault[0][2] == port:
                        v = fault[1]
                    args.append(v)
                values[out_net] = _evaluate(lut, args)
            if stem is not None and net == stem:
                values[net] = fault[1]
        return values

    def cone(self, net: str) -> set:
        """Primary inputs in the transitive fan-in of ``net``."""
        seen, stack, found = set(), [net], set()
        while stack:
            n = stack.pop()
            if n in seen:
                continue
            seen.add(n)
            if n in self.inputs:
                found.add(n)
            stack.extend(self.fanin.get(n, []))
        return found


def _evaluate(lut, args):
    unknown = [i for i, a in enumerate(args) if a == X]
    seen = set()
    for fill in range(1 << len(unknown)):
        full = list(args)
        for j, i in enumerate(unknown):
            full[i] = (fill >> j) & 1
        if isinstance(lut, list):
            idx = 0
            for i, a in enumerate(full):
                idx |= (a << i)
            seen.add(lut[idx])
        else:
            seen.add(int(bool(lut(*full))))
        if len(seen) > 1:
            return X
    return seen.pop() if seen else X


def _v(value):
    return 'x' if value == X else str(value)


def _outputs(logic: Logic, values: dict) -> str:
    return ''.join(_v(values.get(n, X)) for n in logic.outputs)


def _difference(logic: Logic, good: dict, bad: dict, site):
    """Gates on the difference path in evaluation order, and the outputs that see it."""
    differs = lambda n: good.get(n, X) != X and bad.get(n, X) != X and good.get(n) != bad.get(n)
    on_path = {n for n in good if differs(n)}
    gates = []
    for out_net in logic.order:
        if out_net not in on_path or out_net not in logic.meta:
            continue
        if site[0] == 'net' and out_net == site[1]:
            continue  # the gate driving a stem site is where the fault sits, not the path
        cell, inst, out_port, ins = logic.meta[out_net]
        branch = site[0] == 'pin' and _bare(inst) == site[1]
        via = [p for p, n in ins.items() if n in on_path or (branch and p == site[2])]
        side = [(p, n, _v(good.get(n, X))) for p, n in ins.items() if p not in via and not n.isdigit()]
        gates.append({'instance': _bare(inst), 'cell': cell, 'out': out_net, 'via': via, 'side': side,
                      'good': _v(good[out_net]), 'faulty': _v(bad[out_net])})
    observed = [n for n in logic.outputs if differs(n)]
    return gates, observed


def _driver(logic: Logic, net: str, values: dict):
    if net in logic.inputs:
        return None
    if net in logic.meta:
        cell, inst, _, ins = logic.meta[net]
        return {'instance': _bare(inst), 'cell': cell,
                'inputs': [(p, n, _v(int(n) if n.isdigit() else values.get(n, X))) for p, n in ins.items()]}
    return None


def derive_pair(logic: Logic, t0: str, t1: str, fault) -> dict | None:
    """Derivation of one pair for a transition fault ('str'|'stf', TetraMAX pin)."""
    kind, pin = fault
    site = logic.site(pin)
    if site is None:
        return None
    net = site[1] if site[0] == 'net' else site[3]
    initial = 0 if kind == 'str' else 1
    g0, g1 = logic.simulate(t0), logic.simulate(t1)
    bad = logic.simulate(t1, (site, initial))
    gates, observed = _difference(logic, g1, bad, site)
    cone = logic.cone(net)
    return {'model': 'transition', 'fault': f'{kind} {pin}', 'edge': 'rise' if kind == 'str' else 'fall',
            'site': pin, 'net': net, 'branch': site[0] == 'pin', 'initial': initial, 'final': 1 - initial,
            't0': t0, 't1': t1, 't0_site': _v(g0.get(net, X)), 't1_site': _v(g1.get(net, X)),
            'driver_t0': _driver(logic, net, g0), 'driver_t1': _driver(logic, net, g1),
            'cone': sorted(cone), 'path': gates, 'observed': observed,
            'out_t0': _outputs(logic, g0), 'out_t1': _outputs(logic, g1),
            'x_t0': [n for n, b in zip(logic.inputs, t0) if b == 'x'],
            'x_t1': [n for n, b in zip(logic.inputs, t1) if b == 'x'],
            'launched': _v(g0.get(net, X)) == str(initial) and _v(g1.get(net, X)) == str(1 - initial),
            'detected': bool(observed)}


def derive_vector(logic: Logic, v: str, fault) -> dict | None:
    """Derivation of one stuck-at vector for ('sa0'|'sa1', TetraMAX pin)."""
    kind, pin = fault
    site = logic.site(pin)
    if site is None:
        return None
    net = site[1] if site[0] == 'net' else site[3]
    stuck = int(kind[-1])
    good = logic.simulate(v)
    bad = logic.simulate(v, (site, stuck))
    gates, observed = _difference(logic, good, bad, site)
    return {'model': 'stuck-at', 'fault': f'{kind} {pin}', 'site': pin, 'net': net, 'branch': site[0] == 'pin',
            'stuck': stuck, 'v': v, 'site_value': _v(good.get(net, X)), 'driver': _driver(logic, net, good),
            'cone': sorted(logic.cone(net)), 'path': gates, 'observed': observed, 'out': _outputs(logic, good),
            'x': [n for n, b in zip(logic.inputs, v) if b == 'x'],
            'excited': _v(good.get(net, X)) == str(1 - stuck), 'detected': bool(observed)}


# ---------------------------------------------------------------------------
# Text
# ---------------------------------------------------------------------------
def _driver_text(d, site_name):
    if d is None:
        return f'{site_name} is a primary input, so the vector sets it directly'
    ins = ', '.join(f'{p}={n}={v}' for p, n, v in d['inputs'])
    return f'{site_name} is driven by {d["instance"]} ({d["cell"]}) with {ins}'


def _path_text(path, observed):
    if not path:
        return (f'the site is output {", ".join(observed)} itself, so the tester sees it directly' if observed
                else 'it reaches no output')
    steps = []
    for g in path[:MAX_PATH_GATES]:
        side = [f'{p}={n}={v}' for p, n, v in g['side'][:MAX_SIDE_INPUTS]]
        hold = f', whose other inputs {", ".join(side)} let it pass' if side else ''
        steps.append(f'{g["instance"]} ({g["cell"]}, input {"/".join(g["via"])}, output {g["out"]} '
                     f'{g["good"]} instead of {g["faulty"]}{hold})')
    more = f' and {len(path) - MAX_PATH_GATES} more gates' if len(path) > MAX_PATH_GATES else ''
    return 'it travels through ' + '; '.join(steps) + more + f' to {", ".join(observed) or "no output"}'


def compress(names) -> str:
    """Bus bits as ranges: a[0], a[1], a[2], b -> a[2:0], b."""
    buses, order = {}, []
    for n in names:
        m = re.fullmatch(r'(.+)\[(\d+)\]', n)
        base = m.group(1) if m else n
        if base not in buses:
            buses[base] = []
            order.append(base)
        if m:
            buses[base].append(int(m.group(2)))
    parts = []
    for base in order:
        bits = sorted(buses[base])
        if not bits:
            parts.append(base)
            continue
        start = prev = bits[0]
        for b in bits[1:] + [None]:
            if b is not None and b == prev + 1:
                prev = b
                continue
            parts.append(f'{base}[{prev}:{start}]' if prev != start else f'{base}[{start}]')
            if b is not None:
                start = prev = b
    return ', '.join(parts)


def _x_text(names, both=True):
    if not names:
        return ''
    where = ' stay x' if both else ' are x in T0 or T1'
    return (f' Inputs {compress(names)}{where}.' if len(names) > 1
            else f' Input {names[0]}{" stays x" if both else " is x in T0 or T1"}.')


def _site_text(d: dict, name: str) -> str:
    pin = d['site']
    if d['branch']:
        inst, port = pin.rsplit('/', 1)
        return f'{name} sits on input {port} of {inst}, which net {d["net"]} drives'
    if '/' in pin:
        return f'{name} sits on net {d["net"]}, the output of {pin.rsplit("/", 1)[0]}'
    return f'{name} sits on net {d["net"]}'


def pair_text(k: int, d: dict, name: str) -> str:
    net = d['net']
    slow = 'slow to rise' if d['edge'] == 'rise' else 'slow to fall'
    t0 = (f'In T0 = {d["t0"]}, {net} must be {d["initial"]}: '
          + _driver_text(d['driver_t0'], net) + f', so {net} = {d["t0_site"]}.')
    t1 = (f'In T1 = {d["t1"]}, {net} = {d["t1_site"]}. If the site is {slow} it is still {d["initial"]}, and '
          + _path_text(d['path'], d['observed']) + '.')
    return (f'Pair {k} is written for {name}. {_site_text(d, name)}. {t0} {t1}'
            + _x_text([n for n in d['x_t0'] if n in set(d['x_t1'])])
            + (_x_text([n for n in sorted(set(d['x_t0']) ^ set(d['x_t1']))], both=False)
               if set(d['x_t0']) ^ set(d['x_t1']) else '')
            + f' Expected outputs: T0 {d["out_t0"]}, T1 {d["out_t1"]}.')


def vector_text(i: int, d: dict, name: str) -> str:
    net, want = d['net'], 1 - d['stuck']
    return (f'Stuck-at vector {i} = {d["v"]} is written for {name}. {_site_text(d, name)}. {net} must be {want}: '
            + _driver_text(d['driver'], net) + f', so {net} = {d["site_value"]}. Stuck at {d["stuck"]}, '
            + _path_text(d['path'], d['observed']) + '.' + _x_text(d['x']) + f' Expected outputs: {d["out"]}.')


def short_pair_text(k: int, d: dict, name: str) -> str:
    via = ', '.join(g['instance'] for g in d['path'][:4]) + (' ...' if len(d['path']) > 4 else '')
    return (f'Pair {k} ({d["t0"]} to {d["t1"]}) launches a {d["edge"]} for {name} and shows it at '
            f'{", ".join(d["observed"][:3]) or "no output"}' + (f' through {via}.' if via else '.'))


def short_vector_text(i: int, d: dict, name: str) -> str:
    return (f'Stuck-at vector {i} ({d["v"]}) sets {name.split(" ", 1)[1]} to {1 - d["stuck"]} for {name} and '
            f'shows it at {", ".join(d["observed"][:3]) or "no output"}.')


def check_against(d: dict, outputs: dict) -> bool:
    """The derivation's good machine outputs equal TetraMAX's (``outputs`` keyed 'T0', 'T1' or 'v')."""
    if d['model'] == 'transition':
        return d['out_t0'] == outputs['T0'] and d['out_t1'] == outputs['T1'] and d['launched'] and d['detected']
    return d['out'] == outputs['v'] and d['excited'] and d['detected']
