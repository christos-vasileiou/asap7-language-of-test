#!/bin/bash
# Merge the structure-preserving test sets (user decision 2026-11-19: published netlists mapped
# 1:1 to ASAP7, no synthesis) into one test-only set: rows, label table, one evaluation row per
# (netlist, fault). The split is named "validation" only so the label and evaluation scripts
# run unchanged. Never trained on.
#
#   bash itc99/finalize_mapped.sh            # after run_mapped.sh for seq, comb_itc99 and iscas85
set -euo pipefail
M=/proj/trela/christos/transformers_atpg
S=$M/data/testsets/mapped
T=${T:-$S/all}
LIB=$M/libatpgllm_size-wiring
source /proj/trela/christos/myenv/bin/activate
umask 0002
rm -rf "$T/rows" "$T/labels" "$T/eval"
mkdir -p "$T/rows/validation"
chmod g+s "$T" "$T/rows" "$T/rows/validation"
: > "$T/rows/circuits.jsonl"
for kind in seq comb_itc99 iscas85; do
    n=0
    for d in "$S/build_$kind"/rows_[0-9]*/; do        # the lanes, not the earlier merge
        cp "$d"/validation/*.parquet "$T/rows/validation/"
        cat "$d/circuits.jsonl" >> "$T/rows/circuits.jsonl"
        n=$((n + $(wc -l < "$d/circuits.jsonl")))
    done
    cp "$S/build_$kind/build/seq_source.jsonl" "$T/rows/sources_$kind.jsonl"
    echo "[finalize-mapped] $kind: $n circuits"
done
cd "$LIB"
export PYTHONPATH="$LIB" FAULT_SIM_BACKEND=fast HF_HUB_OFFLINE=1
export DATA_PREPROCESSING_ROOT=$M/data_preprocessing_seq-v5
python -m atpgllm.graph.scripts.build_retest_labels --data "$T/rows" --out "$T/labels" --splits validation
python scripts/eval/hint_arms_eval.py rows --dataset "$T/rows" --out "$T/eval" --all-problems
cat > "$T/README.md" <<'EOR'
# Mapped ITC'99 and ISCAS'85 test set (structure kept, test only)

- ITC'99 (PoliTo I99T, EUPL 1.2) bNN.bench (sequential, scan view) and bNN_C.bench
  (combinational), 21 benchmarks each (b01 to b22, b16 is not in the repository). ISCAS'85
  bench files, 11 circuits. Every gate mapped 1:1 to the ASAP7 cell of the same function and
  fan-in (itc99/bench_map.py), no synthesis, each netlist checked by Formality against its
  bench file (21/21 sequential with scan, all combinational).
- c17 and c432 also appear in the v5 training set and are reported apart.
- Faults: per circuit, 400 detected stem faults labelled with the v5 difficulty analyzer, up to
  12 kept per level, at most 16 detecting TetraMAX patterns each. One evaluation row per
  (netlist, fault).
- Code: data_preprocessing branch itc99 (itc99/), evaluation in libatpgllm branch size-wiring.
EOR
chgrp -R trela "$T" 2>/dev/null || true
echo "[finalize-mapped] done $(date -Is): $(wc -l < "$T/eval/rows.jsonl") rows"
