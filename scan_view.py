"""Full-scan sequential circuits (dataset v5): cut view, chain table and scan STIL.

The model reads the real scan netlist (user decision 2026-11-10). A test names
primary inputs plus each scan flop's QN net (the value loaded through the chain),
and its response names primary outputs plus each flop's D net (the captured value).

Under full scan with test_se=0 at capture, that test is the combinational test of
the *cut view*: every flop removed, its QN net driven from a new pseudo input and
its D net observed at a new pseudo output. The dataset build and the runtime
simulator use the cut view internally; ``scan_patterns`` writes the same tests as
real scan STIL (load_unload + capture) so TetraMAX can check the equivalence.

Cut view rules:
  * flop k (TetraMAX order) becomes ``v5_ppi_k -> BUFx2 -> QN net`` and
    ``D net -> BUFx2 -> v5_ppo_k``. Synthetic names never collide with real nets
    (QN nets are often primary outputs, D nets sometimes primary inputs).
  * test_si and test_se are tied low (TIELO) if anything still reads them, then
    removed from the ports; test_so and its assign are removed.
  * the clock must feed only flop CLK pins; otherwise the circuit is rejected.
"""
from __future__ import annotations

from dataclasses import dataclass, field
import json
import re

SCAN_PORTS = ("test_si", "test_se", "test_so")
PPI, PPO = "v5_ppi_", "v5_ppo_"
SYNTH_PREFIX = "v5_"
BUF, TIE = "BUFx2_ASAP7_75t_R", "TIELOx1_ASAP7_75t_R"
SEQ_CELL = re.compile(r"^(SDF|DFF|DHL|DLL|ICG)")
_ID = r"\\\S+|[A-Za-z_][\w$]*"


@dataclass
class CutView:
    netlist: str
    ppi: dict = field(default_factory=dict)   # v5_ppi_k -> QN net
    ppo: dict = field(default_factory=dict)   # v5_ppo_k -> D net
    tied: list = field(default_factory=list)  # scan inputs tied low (synthetic nets)

    def synthetic(self, name: str) -> bool:
        base = re.sub(r"\[\d+\]$", "", name.lstrip("\\"))
        return base.startswith(SYNTH_PREFIX) or base in self.tied

    def to_scan_inputs(self, vector: dict) -> dict:
        """Cut-view input vector -> model view (PIs + QN nets)."""
        return {self.ppi.get(k, k): v for k, v in vector.items() if k in self.ppi or not self.synthetic(k)}

    def to_scan_outputs(self, vector: dict) -> dict:
        """Cut-view output vector -> model view (POs + D nets); duplicate names must agree."""
        out = {}
        for k, v in vector.items():
            if k in self.ppo:
                k = self.ppo[k]
            elif self.synthetic(k):
                continue
            if k in out and out[k] != v:
                raise ValueError(f"Conflicting values for {k}: {out[k]} vs {v}")
            out[k] = v
        return out

    def to_cut_inputs(self, vector: dict) -> dict:
        """Model-view input vector (PIs + QN nets) -> cut-view input vector."""
        inv = {qn: p for p, qn in self.ppi.items()}
        out = {}
        for k, v in vector.items():
            if k in SCAN_PORTS or k in self.tied:
                raise ValueError(f"{k} is set by the scan procedure, not by the test")
            out[inv.get(k, k)] = v
        return out


def _statements(netlist: str):
    body = re.sub(r"/\*.*?\*/", " ", netlist, flags=re.S)
    body = re.sub(r"//[^\n]*", " ", body)
    m = re.search(r"\bmodule\s+(" + _ID + r")\s*\((.*?)\)\s*;", body, re.S)
    if not m or body.count("endmodule") != 1:
        raise ValueError("Expected one structural module")
    top, ports = m.group(1), [p.strip() for p in m.group(2).split(",") if p.strip()]
    rest = body[m.end():body.rindex("endmodule")]
    return top, ports, [s.strip() for s in rest.split(";") if s.strip()]


def _decl_names(stmt: str):
    m = re.match(r"(input|output|inout|wire)\s*(\[[^\]]+\])?\s*(.*)$", stmt, re.S)
    if not m:
        return None
    return m.group(1), m.group(2), [n.strip() for n in m.group(3).split(",") if n.strip()]


def cut_view(scan_netlist: str, scan_cells: list[dict], clock_ports: list[str]) -> CutView:
    top, ports, stmts = _statements(scan_netlist)
    flops = {c["instance"]: c for c in scan_cells}
    kept, uses = [], {}
    removed = set()
    for s in stmts:
        if (d := _decl_names(s)) is not None:
            kept.append(("decl", d))
            continue
        if s.startswith("assign"):
            lhs = re.match(r"assign\s+(" + _ID + r"(?:\[\d+\])?)\s*=", s)
            if lhs and lhs.group(1) == "test_so":
                continue
            kept.append(("raw", s))
            for n in re.findall(_ID, s.split("=", 1)[1]):
                uses[n] = uses.get(n, 0) + 1
            continue
        m = re.match(r"(" + _ID + r")\s+(" + _ID + r")\s*\((.*)\)\s*$", s, re.S)
        if not m:
            raise ValueError(f"Unsupported statement: {s[:80]}")
        ref, inst, conns = m.groups()
        if inst in flops:
            if not SEQ_CELL.match(ref):
                raise ValueError(f"Scan cell {inst} is a {ref}")
            removed.add(inst)
            continue
        if SEQ_CELL.match(ref):
            raise ValueError(f"Non-scan sequential cell {inst} ({ref})")
        kept.append(("raw", s))
        for net in re.findall(r"\.\w+\s*\(\s*([^()]*?)\s*\)", conns):
            base = re.sub(r"\[\d+\]$", "", net)
            uses[base] = uses.get(base, 0) + 1
    if removed != set(flops):
        raise ValueError(f"Scan cells missing from netlist: {sorted(set(flops) - removed)[:5]}")
    for clk in clock_ports:
        if uses.get(re.sub(r"\[\d+\]$", "", clk)):
            raise ValueError(f"Clock {clk} feeds non-flop logic")
    view = CutView(netlist="")
    tied = [p for p in ("test_si", "test_se") if uses.get(p)]
    view.tied = tied
    drop_ports = set(SCAN_PORTS) | set(clock_ports)
    lines = []
    new_ports = [p for p in ports if p not in drop_ports]
    for k, c in enumerate(sorted(scan_cells, key=lambda c: c["tmax_index"])):
        view.ppi[f"{PPI}{k}"] = c["QN"]
        view.ppo[f"{PPO}{k}"] = c["D"]
    for name in list(view.ppi) + list(view.ppo):
        if re.search(rf"(?<![\w$\\]){re.escape(name)}(?![\w$])", scan_netlist):
            raise ValueError(f"Synthetic name {name} already used")
    new_ports += list(view.ppi) + list(view.ppo)
    lines.append(f"module {top} ( {', '.join(new_ports)} );")
    # Declarations first (synthetic ones included), then cells and assigns.
    for kind, item in kept:
        if kind == "decl":
            dkind, rng, names = item
            names = [n for n in names if n not in drop_ports] if dkind in ("input", "output") else names
            if names:
                lines.append(f"  {dkind} {rng + ' ' if rng else ''}{', '.join(names)};")
    if view.ppi:
        lines.append(f"  input {', '.join(view.ppi)};")
        lines.append(f"  output {', '.join(view.ppo)};")
    if tied:
        lines.append(f"  wire {', '.join(tied)};")
    for kind, item in kept:
        if kind != "decl":
            lines.append(f"  {item};")
    if tied:
        for p in tied:
            lines.append(f"  {TIE} {SYNTH_PREFIX}tie_{p} ( .L({p}) );")
    for k, (p, qn) in enumerate(view.ppi.items()):
        lines.append(f"  {BUF} {SYNTH_PREFIX}ppi_buf_{k} ( .A({p}), .Y({qn}) );")
    for k, (p, d) in enumerate(view.ppo.items()):
        lines.append(f"  {BUF} {SYNTH_PREFIX}ppo_buf_{k} ( .A({d}), .Y({p}) );")
    lines.append("endmodule")
    view.netlist = "\n".join(lines) + "\n"
    return view


def chain_table(scan_cells: list[dict]) -> str:
    """Prompt table, in shift order from test_si (TetraMAX index 0 sits next to test_so)."""
    cells = sorted(scan_cells, key=lambda c: -c["tmax_index"])
    width = max(len(c["instance"]) for c in cells)
    rows = [f" {i:>2} {c['instance']:<{width}}  D={c['D']}  QN={c['QN']}" for i, c in enumerate(cells)]
    return "Scan chain (test_si -> test_so):\n" + "\n".join(rows)


SCAN_SYSTEM_HINT = (
    "This is a full-scan sequential circuit. Cells named SDFH*/SDFL* are mux-scan "
    "flip-flops (D data, SI scan-in, SE scan-enable, CLK clock, QN inverted stored "
    "value); a DFF* cell in the chain is loaded through its D input. All flip-flops "
    "form one scan chain from test_si to test_so, and test_se selects shift mode. A "
    "test loads every flip-flop through the chain, applies the primary inputs, pulses "
    "the clock once and shifts the captured values out. Control a flip-flop through its "
    "QN net and observe it through its D net. A QN net may also be a primary output; "
    "setting it loads the flip-flop that drives it. Never assign test_si, test_se, "
    "test_so or the clock: the scan procedure sets them."
)


# --------------------------------------------------------------------------- scan STIL

def _group(spf: str, name: str) -> list[str]:
    m = re.search(r'"' + re.escape(name) + r'"\s*=\s*\'([^\']*)\'', spf)
    if not m:
        raise ValueError(f"SPF has no {name} group")
    return re.findall(r'"((?:\\.|[^"\\])*)"', m.group(1))


XOR_SPECS = ("0", "1", "i0", "i1", "!i0", "!i1")


def _xor(spec: str, cell: dict) -> int:
    if spec in ("0", "1"):
        return int(spec)
    neg, idx = spec.startswith("!"), int(spec[-1])
    return int((cell["inv"][idx] == "I") != neg)


def scan_patterns(spf: str, scan_cells: list[dict], tests: list[tuple[dict, dict]], clock: str,
                  shift_first: str = "far", load_spec: str = "i0", unload_spec: str = "!i1") -> str:
    """Real scan STIL for model-view tests [(inputs PIs+QN, expected POs+D), ...].

    Load bit for a cell = (requested QN value) XOR load_spec(cell); unload bit =
    (expected D value) XOR unload_spec(cell). A spec is a constant ("0"/"1") or
    one character of TetraMAX's two-letter inversion flag ("i0"/"i1", "!" negates).
    ``shift_first`` = "far": the first STIL bit ends in TetraMAX index 0 (next to
    test_so). The conventions are calibrated against TetraMAX good-machine
    simulation on random fully specified vectors (calibrate_scan_conventions);
    never trust the defaults without that check.

    Calibrated 2026-11-10 (juno Slurm 506724, 3 circuits x 72 conventions x 8 random
    tests): exactly ("far", "i0", "!i1") passes on every circuit.
    """
    pi, po = _group(spf, "_pi"), _group(spf, "_po")
    cells = sorted(scan_cells, key=lambda c: c["tmax_index"])  # index 0 next to test_so
    order = cells if shift_first == "far" else list(reversed(cells))
    sym_in = {0: "0", 1: "1", "x": "N"}
    sym_out = {0: "L", 1: "H", "x": "X"}

    def val(v):
        return "x" if v in ("x", "X", None) else int(v)

    # TetraMAX already holds a "_burst_" after DRC with the SPF; use private names.
    if "PatternBurst" in spf:
        raise ValueError("SPF unexpectedly contains a PatternBurst")
    out = [spf.rstrip(), 'PatternBurst "v5_burst" { PatList { "v5_pattern" { } } }',
           'PatternExec { PatternBurst "v5_burst"; }', 'Pattern "v5_pattern" {',
           '   W "_multiclock_capture_WFT_";', '   Macro "test_setup";']
    prev_unload = None
    for n, (inputs, expected) in enumerate(tests):
        load = []
        for c in order:
            q = val(inputs.get(c["QN"], "x"))
            load.append(sym_in["x" if q == "x" else q ^ _xor(load_spec, c)])
        body = f'"test_si"={"".join(load)};'
        if prev_unload is not None:
            body = f'"test_so"={prev_unload}; ' + body
        out.append(f'   "pattern {n}": Call "load_unload" {{ {body} }}')
        bits_pi = []
        for s in pi:
            if s == clock:
                bits_pi.append("P")
            elif s == "test_se":
                bits_pi.append("0")
            elif s == "test_si":
                bits_pi.append("N")
            else:
                bits_pi.append(sym_in[val(inputs.get(s, "x"))])
        bits_po = ["X" if s == "test_so" else sym_out[val(expected.get(s, "x"))] for s in po]
        out.append(f'   Call "multiclock_capture" {{ "_pi"={"".join(bits_pi)}; "_po"={"".join(bits_po)}; }}')
        unload = []
        for c in order:
            d = val(expected.get(c["D"], "x"))
            unload.append(sym_out["x" if d == "x" else d ^ _xor(unload_spec, c)])
        prev_unload = "".join(unload)
    out.append(f'   "end {len(tests) - 1} unload": Call "load_unload" {{ "test_so"={prev_unload}; }}')
    out.append("}")
    return "\n".join(out) + "\n"


def load_info(path) -> dict:
    with open(path) as f:
        return json.load(f)
