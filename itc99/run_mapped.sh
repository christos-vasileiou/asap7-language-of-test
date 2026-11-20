#!/bin/bash
# Structure-preserving ITC'99 and ISCAS'85 test sets (user decision 2026-11-19): from the mapped,
# Formality-verified netlists (itc99/bench_map.py, itc99/fm_mapped_one.sh) to rows.
#
#   KIND=seq        bash itc99/run_mapped.sh   # ITC'99 bNN.bench, scan view (v5 sequential row path)
#   KIND=comb_itc99 bash itc99/run_mapped.sh   # ITC'99 bNN_C.bench, combinational
#   KIND=iscas85    bash itc99/run_mapped.sh   # ISCAS'85, combinational
#
# ATPG (tmax.tcl blocks 1 to 9) and rows run in lanes with their own directories: the largest
# circuits each in a lane, the rest together.
set -euo pipefail
M=/proj/trela/christos/transformers_atpg
O=${O:-$M/data/testsets/mapped}
KIND=${KIND:?set KIND to seq, comb_itc99 or iscas85}
T=$O/build_$KIND
DP=$M/data_preprocessing_itc99
source /proj/trela/christos/myenv/bin/activate
umask 0002
export TMAX_LOCK_DIR=$M/.runtime/tetramax TMAX_TIMEOUT_S=36000
cd "$DP"
echo "[mapped-$KIND] start $(date -Is) $(hostname) dp=$(git rev-parse --short HEAD)"
rm -rf "$T"; mkdir -p "$T"
case $KIND in
    seq)
        python itc99/mapped_seq_stage.py --mapped "$O/itc99_seq" --out "$T/seq"
        python dataset_v5.py prepare --v5-seq "$T/seq" --build "$T/build" --atpg-shards 1
        rowflags=(--seq-only) ;;
    comb_itc99)
        python itc99/iscas85_stage.py --syn "$O/itc99_comb" --build "$T/build"
        rowflags=(--tag itc99c_) ;;
    iscas85)
        python itc99/iscas85_stage.py --syn "$O/iscas85" --build "$T/build" \
            --v5-train $M/data/freeset/retest_labels_v5/circuits_train.jsonl
        rowflags=(--tag iscas85_) ;;
esac
python itc99/wrap_lines.py "$T"/build/cut_netlists/shard_*/*.v
names=$(python3 -c "import json;print(' '.join(json.loads(l)['module_name'] for l in open('$T/build/seq_source.jsonl')))")
lanes=(); rest=""
for n in $names; do case $n in *_b19|*_b18|*_b17|*_b22) lanes+=("$n") ;; *) rest="$rest $n" ;; esac; done
[ -n "$rest" ] && lanes+=("$rest")

k=0
for lane in "${lanes[@]}"; do
    in=$T/atpg_in_$k; mkdir -p "$in"
    for n in $lane; do ln -sf "$(ls "$T"/build/cut_netlists/*/"$n".v)" "$in/$n.v"; done
    python tmax.py --verilog-files "$in" --output-dir "$T/tmax_out_$k" \
        --tcl-script "$DP/scripts/tmax_atpg_only.tcl" > "$T/atpg_$k.log" 2>&1 &
    k=$((k + 1))
done
wait
mkdir -p "$T/tmax_out"
for d in "$T"/tmax_out_*/*/; do mv "$d" "$T/tmax_out/"; done
for n in $names; do [ -s "$T/tmax_out/$n/simulation.stil" ] || echo "[mapped-$KIND] no ATPG patterns for $n"; done
echo "[mapped-$KIND] atpg done $(date -Is)"
python dataset_v5.py csv --build "$T/build" --tetramax-folder "$T/tmax_out"

k=0
for lane in "${lanes[@]}"; do
    python itc99/build_rows.py --build "$T/build" --tetramax-folder "$T/tmax_out" --out "$T/rows_$k" \
        "${rowflags[@]}" --only $lane > "$T/rows_$k.log" 2>&1 &
    k=$((k + 1))
done
wait
mkdir -p "$T/rows/validation"
for d in "$T"/rows_[0-9]*/; do
    cp "$d"/validation/*.parquet "$T/rows/validation/" 2>/dev/null || true
    cat "$d/circuits.jsonl" >> "$T/rows/circuits.jsonl"
done
cp "$T/build/seq_source.jsonl" "$T/rows/sources.jsonl"
chgrp -R trela "$T" 2>/dev/null || true
echo "[mapped-$KIND] done $(date -Is)"
