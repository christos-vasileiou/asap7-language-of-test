#!/bin/bash
# ISCAS'85 test set (user request 2026-11-19): from the synthesized circuits (copied from juno
# work3/iscas85/syn) to rows, with the ITC'99 tools: ATPG (tmax.tcl blocks 1 to 9), the pattern
# CSV, then itc99/build_rows.py, which treats these sources as purely combinational.
#
#   B=/proj/trela/christos/transformers_atpg/data/iscas85/build bash itc99/run_iscas85.sh
set -euo pipefail
B=${B:-/proj/trela/christos/transformers_atpg/data/iscas85/build}
DP=/proj/trela/christos/transformers_atpg/data_preprocessing_itc99
source /proj/trela/christos/myenv/bin/activate
umask 0002
export TMAX_LOCK_DIR=/proj/trela/christos/transformers_atpg/.runtime/tetramax TMAX_TIMEOUT_S=36000
cd "$DP"
echo "[iscas85] start $(date -Is) dp=$(git rev-parse --short HEAD)"
rm -rf "$B/build" "$B/tmax_out" "$B/rows"
python itc99/iscas85_stage.py --syn "$B/syn" --build "$B/build" \
    --v5-train /proj/trela/christos/transformers_atpg/data/freeset/retest_labels_v5/circuits_train.jsonl
python tmax.py --verilog-files "$B/build/cut_netlists/shard_00" --output-dir "$B/tmax_out" \
    --tcl-script "$DP/scripts/tmax_atpg_only.tcl" > "$B/atpg.log" 2>&1
python dataset_v5.py csv --build "$B/build" --tetramax-folder "$B/tmax_out"
python itc99/build_rows.py --build "$B/build" --tetramax-folder "$B/tmax_out" --out "$B/rows" --tag iscas85_
chgrp -R trela "$B" 2>/dev/null || true
echo "[iscas85] done $(date -Is)"
