#!/bin/bash
# ITC'99 build, second pass (2026-11-19), after three fixes found in the first pass:
#   * seq_fix_scanout.py (as in v5) on b05, b18, b19, b20, b21, b22: the last chain cell's
#     QN net was named test_so; Formality and the chain check rerun on juno (itc99/recheck_one.sh)
#   * itc99/wrap_lines.py: cut-view lines over 50,000 characters, which TetraMAX refuses (M18)
#   * ATPG lanes with their own output directory (tmax.tcl writes .temp files in its cwd, so
#     parallel runs in one directory collide) and TMAX_TIMEOUT_S raised from its 120 s default
# The 13 circuits whose cut view did not change keep their first-pass ATPG (copied to tmax_out2).
#
#   B=/proj/trela/christos/transformers_atpg/data/itc99/build/all bash itc99/run_build2.sh s990005_b05 ...
set -euo pipefail
B=${B:-/proj/trela/christos/transformers_atpg/data/itc99/build/all}
DP=/proj/trela/christos/transformers_atpg/data_preprocessing_itc99
LIB=/proj/trela/christos/transformers_atpg/libatpgllm_size-wiring
source /proj/trela/christos/myenv/bin/activate
umask 0002
export TMAX_LOCK_DIR=/proj/trela/christos/transformers_atpg/.runtime/tetramax TMAX_TIMEOUT_S=36000
cd "$DP"
echo "[itc99-2] start $(date -Is) dp=$(git rev-parse --short HEAD) redo: $*"

atpg_lane() {   # atpg_lane <lane> <circuit>...
    local lane=$1; shift
    local in=$B/atpg_in_$lane out=$B/tmax_out2_$lane
    mkdir -p "$in" "$out"
    for n in "$@"; do ln -sf "$(ls "$B"/build2/cut_netlists/*/"$n".v)" "$in/$n.v"; done
    python tmax.py --verilog-files "$in" --output-dir "$out" --tcl-script "$DP/scripts/tmax_atpg_only.tcl" \
        > "$B/atpg2_$lane.log" 2>&1
}
big=(); rest=()
for n in "$@"; do case $n in s990019_b19|s990018_b18) big+=("$n") ;; *) rest+=("$n") ;; esac; done
lane=0
for n in "${big[@]}"; do atpg_lane $lane "$n" & lane=$((lane + 1)); done
[ ${#rest[@]} -gt 0 ] && { atpg_lane $lane "${rest[@]}" & }
wait
for d in "$B"/tmax_out2_*/*/; do mv "$d" "$B/tmax_out2/"; done
for n in "$@"; do [ -s "$B/tmax_out2/$n/simulation.stil" ] || echo "[itc99-2] no ATPG patterns for $n"; done
echo "[itc99-2] atpg done $(date -Is)"
python dataset_v5.py csv --build "$B/build2" --tetramax-folder "$B/tmax_out2"

names=$(python3 -c "import json;print(' '.join(json.loads(l)['module_name'] for l in open('$B/build2/seq_source.jsonl')))")
others=""; for n in $names; do case $n in s990019_b19|s990018_b18) ;; *) others="$others $n" ;; esac; done
python itc99/build_rows.py --build "$B/build2" --tetramax-folder "$B/tmax_out2" --out "$B/rows2_b19" \
    --only s990019_b19 > "$B/rows2_b19.log" 2>&1 &
python itc99/build_rows.py --build "$B/build2" --tetramax-folder "$B/tmax_out2" --out "$B/rows2_b18" \
    --only s990018_b18 > "$B/rows2_b18.log" 2>&1 &
python itc99/build_rows.py --build "$B/build2" --tetramax-folder "$B/tmax_out2" --out "$B/rows2_rest" \
    --only $others > "$B/rows2_rest.log" 2>&1 &
wait
echo "[itc99-2] rows done $(date -Is)"
R=$B/rows2; rm -rf "$R"; mkdir -p "$R/validation"
for p in rows2_rest rows2_b18 rows2_b19; do
    cp "$B/$p"/validation/*.parquet "$R/validation/" 2>/dev/null || true
    cat "$B/$p/circuits.jsonl" >> "$R/circuits.jsonl"
done
cd "$LIB"
export PYTHONPATH="$LIB" FAULT_SIM_BACKEND=fast HF_HUB_OFFLINE=1
export DATA_PREPROCESSING_ROOT=/proj/trela/christos/transformers_atpg/data_preprocessing_seq-v5
rm -rf "$B/labels" "$B/eval"
python -m atpgllm.graph.scripts.build_retest_labels --data "$R" --out "$B/labels" --splits validation
python scripts/eval/hint_arms_eval.py rows --dataset "$R" --out "$B/eval" --per-circuit 1000
chgrp -R trela "$B" 2>/dev/null || true
echo "[itc99-2] done $(date -Is)"
