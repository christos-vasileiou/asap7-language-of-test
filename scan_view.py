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
# Same declaration/name regexes as final_dataset_creation and libatpgllm's RewardFunctionFactory.
DECL_RE = re.compile(r"""^\s*(?P<kind>input|output|inout|wire|reg)\b\s*(?P<packed>\[\s*\d+\s*:\s*\d+\s*\])?\s*(?P<rest>[^;]+);""",
                     re.VERBOSE | re.MULTILINE)
NAME_RE = re.compile(r"""^\s*(?P<name>(?:\\[^\s]+)|(?:[A-Za-z_]\w*))\s*(?P<unpacked>\[\s*\d+\s*:\s*\d+\s*\])?\s*$""", re.VERBOSE)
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
    # A clock declared as a one-bit bus (input [0:0] clk; .CLK(clk[0])) drops the
    # whole port: the check above guarantees no other bit of it feeds logic.
    drop_ports = set(SCAN_PORTS) | {re.sub(r"\[\d+\]$", "", c) for c in clock_ports}
    lines = []
    new_ports = [p for p in ports if p not in drop_ports]
    for k, c in enumerate(sorted(scan_cells, key=lambda c: c["tmax_index"])):
        view.ppi[f"{PPI}{k}"] = c["QN"]
        view.ppo[f"{PPO}{k}"] = c["D"]
    # One pass over the netlist finds every synthetic name it already uses, with the
    # same match rule as a search per name. A search per name took about 2 hours on
    # b19 (6,642 flops, 30 MB of netlist), on every parse.
    used = set(re.findall(rf"(?<![\w$\\])(?:{re.escape(PPI)}|{re.escape(PPO)})\d+(?![\w$])", scan_netlist))
    for name in list(view.ppi) + list(view.ppo):
        if name in used:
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


# --------------------------------------------------------------------------- runtime

def is_scan_netlist(text: str) -> bool:
    """A netlist with sequential cells (the v5 full-scan half); v4 netlists have none."""
    body = re.sub(r"/\*.*?\*/|//[^\n]*", " ", text, flags=re.S)
    return re.search(r"^\s*(SDF|DFF|DHL|DLL|ICG)\w*\s+(" + _ID + r")\s*\(", body, re.M) is not None


def scan_cells_from_netlist(text: str) -> tuple[list[dict], list[str]]:
    """(scan cells, clock ports) from the netlist alone, for runtime use.

    The order of cells here only names synthetic cut nets, which never leave the
    simulator, so it need not match TetraMAX's chain order.
    """
    _, ports, stmts = _statements(text)
    cells, clocks = [], []
    for s in stmts:
        m = re.match(r"(" + _ID + r")\s+(" + _ID + r")\s*\((.*)\)\s*$", s, re.S)
        if not m or not SEQ_CELL.match(m.group(1)):
            continue
        pins = {p: n.strip() for p, n in re.findall(r"\.(\w+)\s*\(\s*([^()]*?)\s*\)", m.group(3))}
        if not pins.get("D") or not pins.get("QN") or not pins.get("CLK"):
            raise ValueError(f"Unsupported sequential cell {m.group(2)} ({m.group(1)}): needs D, QN and CLK")
        cells.append({"instance": m.group(2), "cell": m.group(1), "D": pins["D"], "QN": pins["QN"],
                      "tmax_index": len(cells)})
        # A bus-bit clock (clk[0] of input [0:0] clk) is named by its bit, as in info.json.
        if re.sub(r"\[\d+\]$", "", pins["CLK"]) in ports and pins["CLK"] not in clocks:
            clocks.append(pins["CLK"])
    if not clocks:
        raise ValueError("Scan netlist without a clock port")
    return cells, clocks


class ScanModel:
    """Prepared model of a scan netlist, in the model's names.

    ``input_nets`` are the primary inputs (scan ports and clock excluded) plus every
    flop's QN net; ``output_nets`` are the primary outputs (test_so excluded) plus
    every flop's D net. Simulation runs on ``inner``, a prepared model of the cut view.
    """

    def __init__(self, text: str, prepare_inner):
        cells, clocks = scan_cells_from_netlist(text)
        self.netlist = text
        self.cut = cut_view(text, cells, clocks)
        self.inner = prepare_inner(self.cut.netlist)
        qn = list(dict.fromkeys(c["QN"] for c in cells))
        d = list(dict.fromkeys(c["D"] for c in cells))
        pis = [n for n in self.inner.input_nets if not self.cut.synthetic(n) and n not in qn]
        pos = [n for n in self.inner.output_nets if not self.cut.synthetic(n) and n not in d]
        self.input_nets = pis + qn
        self.output_nets = pos + d
        self.scan_cells, self.clock_ports = cells, clocks

    @property
    def instructions(self):
        """Compiled gates of the cut view without the synthetic cut cells.

        Consumers that walk structure (libatpgllm propagation_signals.SignalGraph)
        then see QN nets as sources and D nets as sinks, as in the scan test, and
        never a path through a flop. Compiled once, from the cut netlist.
        """
        cached = self.__dict__.get("_instructions")
        if cached is None:
            inner = self.inner.__dict__.get("instructions")
            if not inner:
                from pathlib import Path as _P
                from fault_sim import OptimizedNetlist
                inner = OptimizedNetlist(self.cut.netlist, str(_P(__file__).with_name("sim_config.json")),
                                         DECL_RE, NAME_RE).instructions
            qn = set(self.cut.ppi.values())
            keep = []
            for ins in inner:
                out = ins[1] if len(ins) > 1 else None
                srcs = list(ins[4].values()) if ins[0] == "gate" else ([ins[2]] if ins[0] == "assign_net" else [])
                if out is not None and (self.cut.synthetic(str(out)) or (out in qn and any(self.cut.synthetic(str(s)) for s in srcs))):
                    continue
                keep.append(ins)
            self.__dict__["_instructions"] = cached = keep
        return cached

    def __getattr__(self, name):  # remaining metadata (all_nets, net_aliases, ...) from the cut model
        if name in ("inner", "cut"):
            raise AttributeError(name)
        return getattr(self.inner, name)


def run_on_cut(runner, inputs, expected, fault, model: ScanModel, args=(), kwargs=None):
    """Run a combinational fault-sim runner on the cut view, return results in model names."""
    import pandas as pd
    from tetramax_backend import assignment
    kwargs = dict(kwargs or {})
    want_rewards = kwargs.get("return_rewards", False)
    cut = model.cut
    try:
        iv = assignment(inputs, model.input_nets, allow_x=True)
        try:
            ev = assignment(expected, model.output_nets, allow_x=True)
        except ValueError:
            ev = {n: 0 for n in model.output_nets}
        m = re.fullmatch(r"(sa[01])\s+(.+)", str(fault).strip())
        if m is None:
            raise ValueError("Expected one sa0/sa1 fault")
        net = m.group(2).strip()
        if net.startswith("pin:") or net in SCAN_PORTS or net in model.clock_ports or cut.synthetic(net):
            raise ValueError(f"{net} is not a fault site of the scan test (scan ports, clock and flop pins are set by the scan procedure)")
        ci = cut.to_cut_inputs(iv)
        ce = {}
        for n in model.inner.output_nets:
            ce[n] = ev.get(cut.ppo[n], 0) if n in cut.ppo else ev.get(n, 0)
    except (ValueError, TypeError, SyntaxError) as exc:
        frame = pd.DataFrame([{"error": str(exc)}])
        return (frame, {"invalid_request": True}) if want_rewards else frame
    result = runner(ci, ce, fault, model.inner, *args, **kwargs)
    frame, rewards = result if want_rewards else (result, None)
    if isinstance(frame, pd.DataFrame) and "error" not in frame.columns:
        attrs = dict(frame.attrs)
        frame = frame[[not cut.synthetic(str(i)) for i in frame.index]].copy()
        frame.attrs.update(attrs)
        if "PIs" in frame.columns:
            frame["PIs"] = frame.index.isin(model.input_nets)
        if "POs" in frame.columns:
            frame["POs"] = frame.index.isin(model.output_nets)
        sim = (rewards or {}).get("simulation_result") or frame.attrs.get("simulation_result")
        if isinstance(sim, dict) and "values" in sim:
            sim = dict(sim, values={k: v for k, v in sim["values"].items() if not cut.synthetic(k)},
                       inputs=list(model.input_nets), outputs=list(model.output_nets))
            frame.attrs["simulation_result"] = sim
            if rewards is not None and "simulation_result" in rewards:
                rewards = dict(rewards, simulation_result=sim)
    return (frame, rewards) if want_rewards else frame
