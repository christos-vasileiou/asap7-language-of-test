"""TetraMAX fault simulation of every declared net stem, for all ATPG patterns of one circuit.

One TetraMAX session per circuit (vs. one per vector/fault in tetramax_backend).
Concurrency/license seats are the caller's responsibility.
"""
import os
from pathlib import Path
import re
import subprocess
import tempfile
import uuid

from tetramax_backend import SimulationNetlist, canonical, configuration, tcl_word

TCL = Path(__file__).with_name('scripts') / 'tmax_stem_fault_sim.tcl'


def parse_uncollapsed(text):
    """{(stuck, canonical pin): class}; '--' rows share the preceding representative's class."""
    classes, current = {}, None
    for line in text.splitlines():
        fields = line.split(None, 2)
        if len(fields) != 3 or fields[0] not in ('sa0', 'sa1'):
            continue
        if fields[1] != '--':
            current = fields[1]
        if current is None:
            raise ValueError(f'Equivalent fault without representative: {line}')
        classes[(fields[0], canonical(fields[2]))] = current
    return classes


def parse_values(text, names):
    """values.tsv -> {(pattern, stuck, canonical stem pin): {declared net: (good, bad)}}; X -> 'x'."""
    blocks, current = {}, None
    for line in text.splitlines():
        fields = line.split('\t')
        if fields[0] == '#':
            current = blocks.setdefault((int(fields[1]), f'sa{fields[2]}', canonical(fields[3])), {})
            continue
        net, good, bad = fields
        if current is None or not {good, bad} <= {'0', '1', 'X'}:
            raise ValueError(f'Malformed TetraMAX value line: {line}')
        if canonical(net) not in names:
            continue  # Cell-internal or undeclared native net.
        pair = tuple(int(v) if v != 'X' else 'x' for v in (good, bad))
        net = names[canonical(net)]
        if current.setdefault(net, pair) != pair:
            raise ValueError(f'Conflicting TetraMAX values for {net}')
    return blocks


def detected_stem_faults(netlist, stil_text, pattern_count, timeout=1800):
    """Return ({pattern: [(stuck, net), ...]}, number of stem faults simulated, snapshots).

    snapshots[(pattern, stuck, net)] = {declared net: (good, bad)} from TetraMAX pin data
    (set_pindata -fault_sim_results) for every detected stem fault.
    """
    model = SimulationNetlist(netlist)
    if any(model.native_names[n] != n for n in model.input_nets + model.output_nets):
        raise ValueError('Renamed escaped ports are unsupported by the batch STIL flow')
    binary, libraries = configuration()
    with tempfile.TemporaryDirectory(prefix='tmax_stem_') as run:
        run = Path(run)
        (run / 'design.v').write_text(model.native_netlist)
        (run / 'patterns.stil').write_text(stil_text)
        request_id = uuid.uuid4().hex
        values = {'verilog_file': run / 'design.v', 'top_module': model.native_top,
                  'stil_file': run / 'patterns.stil', 'pattern_count': pattern_count, 'request_id': request_id}
        manifest = '\n'.join(f'set {k} {tcl_word(v)}' for k, v in values.items())
        manifest += '\nset cell_libraries [list ' + ' '.join(tcl_word(v) for v in libraries) + ']'
        manifest += '\nset net_aliases [list ' + ' '.join(
            '[list ' + ' '.join(tcl_word(model.native_names[n]) for n in group) + ']'
            for group in model.net_aliases) + ']'
        (run / 'request.tcl').write_text(manifest + '\n')
        process = subprocess.run([binary, '-shell', '-nostartup', str(TCL)], cwd=run, capture_output=True,
                                 text=True, timeout=timeout, env={**os.environ, 'REQUEST_FILE': str(run / 'request.tcl')})
        if (run / 'error.txt').exists():
            raise ValueError(f"TetraMAX: {(run / 'error.txt').read_text().strip()[:500]}")
        if process.returncode or re.search(r'^\s*Error:', process.stdout, re.M):
            errors = [l.strip() for l in process.stdout.splitlines() if re.match(r'^\s*Error:', l)]
            raise RuntimeError(f'TetraMAX failed ({process.returncode}): {" | ".join(errors)[:500] or process.stderr[-500:]}')
        if (run / 'result.tsv').read_text().split() != ['complete', request_id]:
            raise RuntimeError('Missing TetraMAX completion marker')
        good = (run / 'good_simulation.log').read_text()
        if not re.search(rf'Simulation completed: #patterns={pattern_count}, #fail_pats=0\(0\), '
                         r'#failing_meas=0\(0\), #rejected_pats=0', good):
            raise ValueError('TetraMAX good-machine simulation disagrees with STIL outputs')
        drivers = dict(line.split('\t', 1) for line in (run / 'drivers.tsv').read_text().splitlines())
        stems = {n: canonical(drivers[canonical(model.native_names[n])]) for n in model.all_nets
                 if canonical(model.native_names[n]) in drivers}
        names = {canonical(model.native_names[n]): n for n in model.all_nets}
        blocks = parse_values((run / 'values.tsv').read_text(), names)
        detected, snapshots = {}, {}
        for k in range(pattern_count):
            if 'Fault simulation completed: #patterns=1,' not in (run / f'fault_simulation_{k}.log').read_text():
                raise RuntimeError(f'TetraMAX fault simulation incomplete for pattern {k}')
            classes = parse_uncollapsed((run / f'faults_{k}.txt').read_text())
            detected[k] = []
            for net, pin in stems.items():
                for stuck in ('sa0', 'sa1'):
                    if (stuck, pin) not in classes:
                        raise RuntimeError(f'No TetraMAX status for {stuck} stem {pin} ({net})')
                    if classes[(stuck, pin)] == 'DS':
                        detected[k].append((stuck, net))
                        if (k, stuck, pin) not in blocks:
                            raise RuntimeError(f'No TetraMAX values for pattern {k} {stuck} {net}')
                        snapshots[(k, stuck, net)] = blocks[(k, stuck, pin)]
        return detected, 2 * len(stems), snapshots
