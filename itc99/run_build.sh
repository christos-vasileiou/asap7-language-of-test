#!/bin/bash
# ITC'99 test set, from the synthesized benchmarks to the label table and evaluation rows (eng-tamale).
# Inputs: <B>/syn (copied from juno work3/itc99/syn) and <B>/syn/chain_all_res.txt (the RES lines).
#
#   B=/proj/trela/christos/transformers_atpg/data/itc99/build bash itc99/run_build.sh
set -euo pipefail
B=${B:-/proj/trela/christos/transformers_atpg/data/itc99/build}
DP=/proj/trela/christos/transformers_atpg/data_preprocessing_itc99
LIB=/proj/trela/christos/transformers_atpg/libatpgllm_size-wiring
source /proj/trela/christos/myenv/bin/activate
umask 0002
export TMAX_LOCK_DIR=/proj/trela/christos/transformers_atpg/.runtime/tetramax
cd "$DP"
echo "[itc99] start $(date -Is) dp=$(git rev-parse --short HEAD)"

# 1. Full-scan, verified circuits (v5 keep rule, size caps lifted).
[ -d "$B/all/seq" ] || python seq_select.py --syn-out "$B/syn" --chain-report "$B/syn/chain_all_res.txt" \
    --out "$B/all/seq" --max-cells 1000000000 --max-flops 1000000000
cat "$B/all/seq/rejects.jsonl"

# 2. Cut views, four ATPG shards.
[ -d "$B/all/build/cut_netlists" ] || python dataset_v5.py prepare --v5-seq "$B/all/seq" --build "$B/all/build" --atpg-shards 4

# 3. ATPG (tmax.tcl blocks 1 to 9), shards in parallel.
for s in 0 1 2 3; do
    python tmax.py --verilog-files "$B/all/build/cut_netlists/shard_0$s" --output-dir "$B/all/tmax_out" \
        --tcl-script "$DP/scripts/tmax_atpg_only.tcl" > "$B/all/atpg_shard_$s.log" 2>&1 &
done
wait
echo "[itc99] atpg done $(date -Is)"
python dataset_v5.py csv --build "$B/all/build" --tetramax-folder "$B/all/tmax_out"

# 4. Rows: the two largest circuits each in their own process, the rest in a third.
python itc99/build_rows.py --build "$B/all/build" --tetramax-folder "$B/all/tmax_out" --out "$B/all/rows_b19" \
    --only s990019_b19 > "$B/all/rows_b19.log" 2>&1 &
python itc99/build_rows.py --build "$B/all/build" --tetramax-folder "$B/all/tmax_out" --out "$B/all/rows_b18" \
    --only s990018_b18 > "$B/all/rows_b18.log" 2>&1 &
rest=$(python3 -c "
import json
names=[json.loads(l)['module_name'] for l in open('$B/all/build/seq_source.jsonl')]
print(' '.join(n for n in names if n not in ('s990019_b19','s990018_b18')))")
python itc99/build_rows.py --build "$B/all/build" --tetramax-folder "$B/all/tmax_out" --out "$B/all/rows_rest" \
    --only $rest > "$B/all/rows_rest.log" 2>&1 &
wait
echo "[itc99] rows done $(date -Is)"

# 5. Merge, labels, evaluation rows.
R=$B/all/rows; mkdir -p "$R/validation"
for p in rows_rest rows_b18 rows_b19; do
    cp "$B/all/$p"/validation/*.parquet "$R/validation/" 2>/dev/null || true
    cat "$B/all/$p/circuits.jsonl" >> "$R/circuits.jsonl"
done
cd "$LIB"
export PYTHONPATH="$LIB" FAULT_SIM_BACKEND=fast HF_HUB_OFFLINE=1
export DATA_PREPROCESSING_ROOT=/proj/trela/christos/transformers_atpg/data_preprocessing_seq-v5
python -m atpgllm.graph.scripts.build_retest_labels --data "$R" --out "$B/all/labels" --splits validation
python scripts/eval/hint_arms_eval.py rows --dataset "$R" --out "$B/all/eval" --per-circuit 1000
chgrp -R trela "$B/all" 2>/dev/null || true
echo "[itc99] done $(date -Is)"
