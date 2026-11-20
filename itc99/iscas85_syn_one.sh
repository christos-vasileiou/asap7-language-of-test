#!/bin/bash
# ISCAS'85 test set (user request 2026-11-19), one circuit through the v4 combinational flow (run on juno).
#
#   bash itc99/iscas85_syn_one.sh <syn_root>/work_0/example_98NNNN
#
# Source: the ISCAS'85 gate-level Verilog (Brglez and Fujiwara, ISCAS 1985), mirror at
# pld.ttu.ee/~maksim/benchmarks/iscas85. design.v uses Verilog gate primitives, which DC
# reads as RTL and maps to ASAP7 like any FreeSet design.
# Steps as syn.py without SYN_SCAN: Design Compiler W-2024.09-SP5 with scripts/syn.tcl and the
# five ASAP7 RVT TT .db files (standard SEQ library, no scan), then Formality W-2024.09-SP5
# with scripts/formality.tcl, which sets verification_result in <top>_info.json.
set -u
d=$(readlink -f "$1")
top=$(cat "$d/top.txt")
DP=$(dirname "$(dirname "$(readlink -f "$0")")")
LIBDB=/work/cxv200006/transformers_atpg/data_preprocessing/lib/asap7sc7p5t_28/DB
export DBS="$LIBDB/asap7sc7p5t_AO_RVT_TT_ccs_211120.db $LIBDB/asap7sc7p5t_OA_RVT_TT_ccs_211120.db $LIBDB/asap7sc7p5t_INVBUF_RVT_TT_ccs_211120.db $LIBDB/asap7sc7p5t_SEQ_RVT_TT_ccs_220123.db $LIBDB/asap7sc7p5t_SIMPLE_RVT_TT_ccs_211120.db"
export DESIGN=$top RTL_PATH=$d REPORTS_DIR=$d/reports RESULTS_DIR=$d/results SYN_LANGUAGE=verilog
cd "$d"
t0=$(date +%s)
timeout "${DC_TIMEOUT:-7200}" dc_shell -no_gui -output_log_file "$d/dc_shell_run.log" -f "$DP/scripts/syn.tcl" \
    > "$d/dc_stdout.log" 2>&1
dc_rc=$?
t1=$(date +%s)
if [ ! -s "$d/results/$top.v" ]; then
    echo "SYN $(basename "$d") $top dc_rc=$dc_rc dc_s=$((t1 - t0)) netlist=none"; exit 0
fi
SYNTHESIZED_FILE="$d/results/$top.v" JSON_FILE="$d/results/${top}_info.json" \
    timeout "${FM_TIMEOUT:-7200}" fm_shell -work_path "$d" -file "$DP/scripts/formality.tcl" \
    > "$d/formality_stdout.log" 2>&1
fm_rc=$?
verdict=failed
if [ $fm_rc -eq 0 ] && grep -q "^Verification SUCCEEDED" "$d/formality_stdout.log"; then verdict=succeed; fi
python3 - "$d/results/${top}_info.json" "$verdict" <<'EOF'
import json, sys
p, verdict = sys.argv[1], sys.argv[2]
info = json.load(open(p)); info["verification_result"] = verdict; json.dump(info, open(p, "w"), indent=2)
EOF
cells=$(python3 -c "import json;print(json.load(open('$d/results/${top}_info.json'))['total_cell_count'])")
seq=$(python3 -c "import json;print(json.load(open('$d/results/${top}_info.json')).get('sequential_cell_count', 'NA'))")
echo "SYN $(basename "$d") $top dc_rc=$dc_rc dc_s=$((t1 - t0)) fm_rc=$fm_rc verification=$verdict cells=$cells seq=$seq"
