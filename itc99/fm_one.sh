#!/bin/bash
# ITC'99 test set: rerun only Formality for one synthesized benchmark (after the
# FMR_ELAB-147/149 filters were added to scripts/formality_vhdl.tcl), and update
# verification_result in <top>_info.json. Same environment as syn_one.sh.
set -u
d=$(readlink -f "$1"); top=$(cat "$d/top.txt")
DP=$(dirname "$(dirname "$(readlink -f "$0")")")
W3=/work/cxv200006/transformers_atpg/work3
LIBDB=/work/cxv200006/transformers_atpg/data_preprocessing/lib/asap7sc7p5t_28/DB
export DBS="$LIBDB/asap7sc7p5t_AO_RVT_TT_ccs_211120.db $LIBDB/asap7sc7p5t_OA_RVT_TT_ccs_211120.db $LIBDB/asap7sc7p5t_INVBUF_RVT_TT_ccs_211120.db $LIBDB/asap7sc7p5t_SIMPLE_RVT_TT_ccs_211120.db $W3/scan_lib/asap7sc7p5t_SEQ_RVT_TT_ccs_220123_scan.db"
export DESIGN=$top RTL_PATH=$d REPORTS_DIR=$d/reports RESULTS_DIR=$d/results SYN_LANGUAGE=vhdl
cd "$d"; rm -rf "$d/FM_WORK"
t1=$(date +%s)
FM_IMPL_CONSTANTS=test_se=0 SYNTHESIZED_FILE="$d/results/$top.v" JSON_FILE="$d/results/${top}_info.json" \
    timeout "${FM_TIMEOUT:-36000}" fm_shell -work_path "$d" -file "$DP/scripts/formality_vhdl.tcl" \
    > "$d/formality_stdout.log" 2>&1
fm_rc=$?
verdict=failed
if [ $fm_rc -eq 0 ] && grep -q "^Verification SUCCEEDED" "$d/formality_stdout.log"; then verdict=succeed; fi
python3 - "$d/results/${top}_info.json" "$verdict" <<'PY'
import json, sys
p, verdict = sys.argv[1], sys.argv[2]
info = json.load(open(p)); info["verification_result"] = verdict; json.dump(info, open(p, "w"), indent=2)
PY
echo "FM $(basename "$(dirname "$d")")/$(basename "$d") $top fm_rc=$fm_rc fm_s=$(( $(date +%s) - t1 )) verification=$verdict"
