#!/bin/bash
# ITC'99 test set, one benchmark through the v5 full-scan flow (run on juno).
#
#   bash itc99/syn_one.sh <syn_root>/work_0/example_9900NN
#
# Same tools, libraries and steps as dataset v5's sequential half (juno work3/syn_full):
#   1. Design Compiler W-2024.09-SP5, scripts/syn_scan_vhdl.tcl (syn_scan.tcl with a VHDL read),
#      the four ASAP7 RVT TT .db files and the scan-patched SEQ .db (work3/scan_lib)
#   2. Formality W-2024.09-SP5, scripts/formality_vhdl.tcl, test_se held at 0, sets
#      verification_result in <top>_info.json as syn.py does
#   3. the TetraMAX chain check of work3/syn_full/tmax_one.sh (probe_scan/tmax_scan_probe.tcl),
#      which prints the RES line seq_select.py reads
# Only the timeouts differ, because ITC'99 runs to 225k gates (DC_TIMEOUT, FM_TIMEOUT, TMAX_TIMEOUT).
set -u
d=$(readlink -f "$1")
top=$(cat "$d/top.txt")
DP=$(dirname "$(dirname "$(readlink -f "$0")")")
W3=/work/cxv200006/transformers_atpg/work3
LIBDB=/work/cxv200006/transformers_atpg/data_preprocessing/lib/asap7sc7p5t_28/DB
export DBS="$LIBDB/asap7sc7p5t_AO_RVT_TT_ccs_211120.db $LIBDB/asap7sc7p5t_OA_RVT_TT_ccs_211120.db $LIBDB/asap7sc7p5t_INVBUF_RVT_TT_ccs_211120.db $LIBDB/asap7sc7p5t_SIMPLE_RVT_TT_ccs_211120.db $W3/scan_lib/asap7sc7p5t_SEQ_RVT_TT_ccs_220123_scan.db"
export DESIGN=$top RTL_PATH=$d REPORTS_DIR=$d/reports RESULTS_DIR=$d/results SYN_LANGUAGE=vhdl
L=/work/cxv200006/transformers_atpg/data_preprocessing/lib/asap7sc7p5t_28
export CELL_LIBS_VERILOG="$(ls $L/Verilog/asap7sc7p5t_*_RVT_TT_*.v | tr '\n' ' ')"
cd "$d"
t0=$(date +%s)
timeout "${DC_TIMEOUT:-7200}" dc_shell -no_gui -output_log_file "$d/dc_shell_run.log" \
    -f "$DP/scripts/syn_scan_vhdl.tcl" > "$d/dc_stdout.log" 2>&1
dc_rc=$?
t1=$(date +%s)
if [ ! -s "$d/results/$top.v" ]; then
    echo "SYN $(basename "$(dirname "$d")")/$(basename "$d") $top dc_rc=$dc_rc dc_s=$((t1 - t0)) netlist=none"
    exit 0
fi
FM_IMPL_CONSTANTS=test_se=0 SYNTHESIZED_FILE="$d/results/$top.v" JSON_FILE="$d/results/${top}_info.json" \
    timeout "${FM_TIMEOUT:-7200}" fm_shell -work_path "$d" -file "$DP/scripts/formality_vhdl.tcl" \
    > "$d/formality_stdout.log" 2>&1
fm_rc=$?
t2=$(date +%s)
verdict=failed
if [ $fm_rc -eq 0 ] && grep -q "^Verification SUCCEEDED" "$d/formality_stdout.log"; then verdict=succeed; fi
python3 - "$d/results/${top}_info.json" "$verdict" <<'EOF'
import json, sys
p, verdict = sys.argv[1], sys.argv[2]
info = json.load(open(p))
info["verification_result"] = verdict
json.dump(info, open(p, "w"), indent=2)
EOF
echo "SYN $(basename "$(dirname "$d")")/$(basename "$d") $top dc_rc=$dc_rc dc_s=$((t1 - t0)) fm_rc=$fm_rc fm_s=$((t2 - t1)) verification=$verdict"
# Chain check: tmax_one.sh with a longer timeout.
T=$d/tmax; rm -rf "$T"; mkdir -p "$T"; cd "$T"
j=$d/results/${top}_info.json
NETLIST=$d/results/$top.v SPF=$d/results/$top.spf DESIGN=$top timeout "${TMAX_TIMEOUT:-7200}" \
    "$SYNOPSYS_TMAX/bin/tmax" -shell -tcl $W3/probe_scan/tmax_scan_probe.tcl > tmax.log 2>&1 < /dev/null
rc=$?
read nseq ncell <<<"$(python3 -c "import json;j=json.load(open('$j'));print(j['sequential_cell_count'],j['total_cell_count'])")"
clen=$(grep -E "^ *chain0 +sg0" tmax.log | head -1 | awk '{print $3}')
cov=$(grep "test coverage" tmax.log | tail -1 | awk '{print $3}' | tr -d %)
npat=$(grep -E "^ *#patterns" -A3 tmax.log | grep -oE "^ +[0-9]+ " | tail -1 | tr -d ' ')
echo "RES $(basename "$(dirname "$d")")/$(basename "$d") $top rc=$rc cells=$ncell seq=$nseq chain=${clen:-0} cov=${cov:-NA} pats=${npat:-NA} tmax_s=$(( $(date +%s) - t2 ))"
