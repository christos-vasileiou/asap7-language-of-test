# Dataset v5: v4 combinational + full-scan sequential

Status: plan, 2026-11-09. Branch `seq-v5` (dp worktree `data_preprocessing_seq-v5`, from develop ffafa20).
Run location: `/proj/txace/cxv200006/transformers_atpg/work3` on txace3 or txace2.

## Decisions (user, 2026-11-09)

| Topic | Choice |
|---|---|
| Test model | Full scan. Mux-scan flops in chains. TetraMAX scan ATPG (load, capture, unload). |
| Scan insertion | Patch the ASAP7 SEQ Liberty with `test_cell` groups (`scan_lib.py`), compile to .db with lc_shell, then `compile_ultra -scan` + `insert_dft` in DC. |
| Synthesis | Re-synthesize the sequential FreeSet RTL with Formality on. Do not reuse the April juno netlists. |
| Size cap | ≤300 cells, ≤32 flops, one clock. |
| Combinational half | v4 as built (3,281 circuits, dp 2f89cf0), unchanged. |
| Tasks | Explicit (vector per fault) and implicit (test program). |

## Why the existing flow cannot be rerun

- `scripts/syn.tcl` inserts no DFT. ASAP7 SDFH/SDFL have no `test_cell`, so DC cannot use them as scan cells.
- `scripts/tmax.tcl` runs `quit` right after `is_sequential_netlist` matches.
- `tetramax_backend.py`, `tetramax_service.py` and the per-pattern simulation all read the netlist with `-nosequential_modeling`.
- libatpgllm prompts, parsers, verifier and rewards assume a test is a PI assignment and a response is a PO assignment.
- Not one of the 4,975 netlists behind v4 contains a flop.

## Inputs

- Target list: 5,587 FreeSet example ids, taken from the April juno synthesis stats
  (`/home/cxv200006/work/transformers_atpg/data/freeset/work_*/example_*/results/*_info.json`, dp d4a7ee3).
  It keeps `has_sequential_logic`, ≤300 cells, ≤32 sequential cells and one name-matched clock.
  This is a prefilter only. The cap is applied again after scan synthesis.
- ASAP7 has no scan version of the async set/reset flop `DFFASRHQNx1`, and none of the latches (DHL, DLL).
  A design that keeps any non-scan sequential cell after `insert_dft` is not full scan, and it is dropped.
  The April netlists of the 5,587 targets break down as 3,206 (57%) with plain DFF/SDF flops only,
  2,272 (41%) using `DFFASRHQNx1`, and 109 (2%) using latches. Strict full scan therefore leaves about 3.2K designs
  before Formality, DRC and dedupe losses. Recovering the async designs is still open: AutoFix with partial scan
  is the fallback.

## Stages

0. **Access and probe.** Set up ssh to txace and create `work3` (group trela, setgid).
   - Compile the patched SEQ .db.
   - Run 1 to 3 small designs through DC scan, Formality (RTL vs pre-DFT netlist), and TetraMAX DRC plus ATPG with the written SPF.
   - Gate: chains traced in DRC, no S-rule or C-rule violations that block ATPG, and coverage near 100%.
1. **Scan synthesis.** syn.py gets a `--example_ids` list and a sequential mode. syn.tcl adds the following when flops are present:
   - `set_scan_configuration -style multiplexed_flip_flop -chain_count 1`
   - `compile_ultra -scan`
   - `set_dft_signal` for the clock, a new `test_se`, and the reset
   - `create_test_protocol`, `dft_drc`, `insert_dft`, `write_test_protocol`

   Outputs: netlist, `<top>.spf`, and an info.json with the scan chain length and the number of non-scan cells. Formality runs on every design.
2. **Uniquify and filter.**
   - Apply `uniquify_netlists.py` (the `_sequential` suffix).
   - Re-apply the cap.
   - Require one chain holding all sequential cells.
   - Dedupe by netlist hash and against the v4 netlists.
3. **TetraMAX scan ATPG and per-pattern fault simulation**, in a new `scripts/tmax_scan.tcl`. It reads the SPF, `-sequential_modeling` stays on, and scan loads and unloads are recorded per pattern. It queues on the shared `.runtime/tetramax` seat pool.
4. **Records.** Map each pattern to a v5 test:
   - **Inputs:** PI bits plus scan-in state, keyed by flop instance name.
   - **Outputs:** PO bits plus captured scan-out state.

   X stays X (v4 care-bit convention). Difficulty uses uniform random over PI and flop state (the same Monte Carlo definition, with flops as pseudo-inputs).
5. **Merge, then split.**
   - Concatenate the v4 per-circuit source with the sequential source, adding `circuit_kind` ∈ {combinational, sequential}.
   - Run `circuit_split` once over the union, so the 0% overlap guarantee holds for v5.
   - Write the v5 manifest with a new `mapping_version`.
6. **Implicit task.** Build a program dataset from the same circuits. A sequential program is a list of scan tests (load, PI, capture, unload).
7. **Consumer.** A same-name libatpgllm branch `seq-v5` adds the sequential prompt, parser, verifier and reward support. Per the repo rule, it lands before or together with the dp merge.

## Probe and pilot results (juno, 2026-11-10)

Everything runs on juno under `/work/cxv200006/transformers_atpg/work3`, because /proj/trela is 95% full.

- **Patched library.** lc_shell (W-2024.09, `LD_PRELOAD=/lib64/libk5crypto.so.3`) compiles it with 0 errors (`work3/scan_lib`).
- **DC settings** (`syn_scan.tcl`):
  - `compile_ultra -scan -no_autoungroup`, with register removal and merging turned off, so registers map 1:1 to the RTL.
  - Formality runs without SVF, holding `test_se=0`. SVF guidance (`guide_inv_push` on the QN-only flops) made designs fail that pass without it, and `-no_seq_output_inversion` made every design fail.
- **syn.py fix.** Formality echoes the sourced script, so the text `puts "Verification FAILED"` is always in stdout. The old check therefore marked every pass as a failure. It now requires the `Verification SUCCEEDED` line.
- **Pilot,** 48 random targets, 8 workers, 15.7 min:
  - 45 synthesized and verified within the cap.
  - TetraMAX: 28 are full scan (chain length equals flop count), with test coverage of 97.6–100%.
  - 2 are partial and 15 have no chain (async flops); 3 failed synthesis.
  - Full-scan yield is 58%, so about 3,250 of the 5,587 targets.
- **Rejected:** designs with tristates (unmapped `**TSGEN**`), negedge flops (they fail Formality with the original library too), and async set/reset flops.
- **Full-scan rule:** TetraMAX chain length equals the number of sequential cells. The SDF* name count is only a lower bound, because DFT also stitches plain DFFs through a discrete mux.

## Full run (juno, 2026-11-10)

- **Synthesis** (Slurm 505196, 16 workers, 11 h 9 min): of 5,587 targets, 4,851 were kept. Formality found 651 not equivalent, DC failed on 82, and Formality timed out on 1.
- **TetraMAX chain filter** (Slurm 506293, 31 min):
  - 2,624 full scan, 180 with a partial chain, 2,049 with no chain.
  - Median test coverage of the full-scan designs is 100%.
  - 70 exceed the cap after register-preserving synthesis, which leaves about 2,554.

## Staged sequential set (2026-11-10)

`seq_select.py` writes juno `work3/v5_seq`: `circuits/<id>_<top>/` holds the netlist, the SPF and an `info.json` with `scan_cells`. `manifest.jsonl` and `rejects.jsonl` sit beside it.

- **Rejects:** 2,229 not full scan, 81 duplicates after normalization (comments and DC header removed), 70 over the cap.
- **test_so as a functional net.** In 415 circuits the last flop's QN net was `test_so`. `seq_fix_scanout.py` renames it to `<inst>_QN` and adds `assign test_so = <inst>_QN`. Formality and TetraMAX were rerun on those circuits: 414 pass, and `060423_led7seg` was dropped because it fails Formality after the rename.
- **QN nets that are primary outputs** (60% of flops, from RTL `output reg`) are kept. The hint explains them.
- **Final:** 2,472 circuits, 30,222 flops, median 36 cells.

## Model view (user decision, 2026-11-10)

The model reads the real scan netlist (option a).

- **Inputs** (answers and tool calls): primary inputs plus the QN net of every scan flop. Loading a flop means setting its output net. The tool converts the vector to the chain load and handles chain order and QN inversion.
- **Responses:** primary outputs plus the D net of every scan flop, which is the captured value.
- **Hints:** a fixed system paragraph explains mux-scan cells, `test_si`/`test_se`/`test_so` and load, capture, unload. It also says to control a flop through its QN net, observe it through its D net, and never set `test_si`, `test_se` or `clk`. Every prompt adds a chain table listing position, instance, D net and QN net.
- **Per-circuit metadata:** `scan_cells` (instance, chain position, D, QN, SI, inversion) and the SPF.
- **Runtime:** libatpgllm needs a scan simulation mode in the TetraMAX backend and service. It takes the netlist, the SPF and a vector over primary inputs and QN nets, and returns primary outputs, D values and detection.
- **Build-time check:** convert a sample of tests to the cut (PPI/PPO) view and confirm that the combinational simulation agrees with the scan simulation.

## Clock patch clock-keys-v1 (2026-11-11)

A sweep of one row per sequential circuit through the runtime path (`prepare_netlist`, input and output names, detection of the row's own vector) found that the build had taken each clock from the DC `create_clock` port in `info.json`, not from the flop CLK pins.

- **One-bit bus clock** (`input [0:0] clk`, `.CLK(clk[0])`), 44 circuits. The cut view kept the port, so every row listed `"clk[0]": "x"`, and the runtime parser raised "Scan netlist without a clock port", which would have stopped the reward and the tool.
- **Clock pattern missed the clock**, 3 circuits. The flops are clocked by `midi_command_ready`, `conv_end2` and `p_clk_` (the SPF `ScanMasterClock`). The build kept that port as an always-x input, and in two of them dropped an unused port named `clk` instead.
- **Fix.** `scan_view.scan_cells_from_netlist` matches a CLK net to its port by base name, and `cut_view` drops the whole port of a bus-bit clock. `patch_v5_clock.py` rewrote `input_vector` and both snapshot machines (392,864 rows in 47 circuits), `atpg_patterns`, `num_inputs` and `input_bits_total` in the stats tables, and the per-shard sha256 in the manifest (`patches` records it). Only names changed: the dropped and added ports are dangling in the cut view.
- **Checks.** After the patch, all 4,904 sweep rows (2 per circuit) match the runtime model exactly and detect their faults, and real TetraMAX through the runtime model detects 282 of 282 sampled rows of the 47 patched circuits with no bit mismatch. The re-staged HF set has no clock key in any of its 7,413,911 rows. Uploaded as HF commit 9b35e57, with the card's "Not included" paragraph in bold.

## Open items

- How the explicit prompt presents the scan view to the model: flop names as pseudo-inputs, or an explicit chain order.
- Transition faults for sequential circuits in the implicit task (launch-on-capture needs a clock protocol).
