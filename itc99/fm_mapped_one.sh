#!/bin/bash
# Formality for one structure-preserving mapped netlist (itc99/bench_map.py) against the same
# bench file written in Verilog primitives (design.v), on juno. Sequential circuits hold test_se
# at 0 (mission mode), as for v5's scan netlists. Updates verification_result in <top>_info.json.
#   bash itc99/fm_mapped_one.sh <dir>
set -u
d=$(readlink -f "$1"); top=$(cat "$d/top.txt")
DP=$(dirname "$(dirname "$(readlink -f "$0")")")
W3=/work/cxv200006/transformers_atpg/work3
LIBDB=/work/cxv200006/transformers_atpg/data_preprocessing/lib/asap7sc7p5t_28/DB
export DBS="$LIBDB/asap7sc7p5t_AO_RVT_TT_ccs_211120.db $LIBDB/asap7sc7p5t_OA_RVT_TT_ccs_211120.db $LIBDB/asap7sc7p5t_INVBUF_RVT_TT_ccs_211120.db $LIBDB/asap7sc7p5t_SIMPLE_RVT_TT_ccs_211120.db $W3/scan_lib/asap7sc7p5t_SEQ_RVT_TT_ccs_220123_scan.db"
seq=$(python3 -c "import json;print(json.load(open('$d/results/${top}_info.json'))['sequential_cell_count'])")
# The reference describes the scan path (bench_map.reference), so test_se stays free in both designs.
consts=(); [ -f "$d/fm_match.tcl" ] && consts=(FM_MATCH=$d/fm_match.tcl)
cd "$d"; rm -rf "$d/FM_WORK"; mkdir -p "$d/FM_WORK"
t0=$(date +%s)
env ${consts[@]+"${consts[@]}"} RTL_PATH=$d DESIGN=$top SYNTHESIZED_FILE=$d/results/$top.v JSON_FILE=$d/results/${top}_info.json \
    timeout "${FM_TIMEOUT:-36000}" fm_shell -work_path "$d/FM_WORK" -file "$DP/scripts/formality_mapped.tcl" \
    > "$d/formality_stdout.log" 2>&1 < /dev/null
fm_rc=$?
verdict=failed
if [ $fm_rc -eq 0 ] && grep -q "^Verification SUCCEEDED" "$d/formality_stdout.log"; then verdict=succeed; fi
python3 - "$d/results/${top}_info.json" "$verdict" <<'PY'
import json, sys
p, verdict = sys.argv[1], sys.argv[2]
info = json.load(open(p)); info["verification_result"] = verdict; json.dump(info, open(p, "w"), indent=2)
PY
nc=$(grep -E "^ *Constant reg" "$d/formality_stdout.log" | tail -1 | awk '{print $NF}'); nc=${nc:-0}   # registers left uncompared
echo "FMMAP $(basename "$(dirname "$(dirname "$d")")")/$(basename "$d") $top seq=$seq fm_rc=$fm_rc fm_s=$(( $(date +%s) - t0 )) not_compared=$nc verification=$verdict"
