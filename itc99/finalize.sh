#!/bin/bash
# Merge the ITC'99 rows (both versions) and the ISCAS'85 rows into one test set, then the
# label table and the evaluation rows. The split is named "validation" only so the label
# and evaluation scripts run unchanged. The set is test only and never trained on.
#
#   bash itc99/finalize.sh
set -euo pipefail
M=/proj/trela/christos/transformers_atpg
T=${T:-$M/data/testsets/itc99_iscas85}
LIB=$M/libatpgllm_size-wiring
source /proj/trela/christos/myenv/bin/activate
umask 0002
rm -rf "$T/rows" "$T/labels" "$T/eval"
mkdir -p "$T/rows/validation"
chmod g+s "$T" "$T/rows" "$T/rows/validation"
cp "$M"/data/itc99/build/all/rows2/validation/*.parquet "$T/rows/validation/"
cp "$M"/data/iscas85/build/rows/validation/*.parquet "$T/rows/validation/"
cat "$M/data/itc99/build/all/rows2/circuits.jsonl" "$M/data/iscas85/build/rows/circuits.jsonl" > "$T/rows/circuits.jsonl"
cp "$M/data/iscas85/build/build/seq_source.jsonl" "$T/rows/iscas85_sources.jsonl"
cd "$LIB"
export PYTHONPATH="$LIB" FAULT_SIM_BACKEND=fast HF_HUB_OFFLINE=1
export DATA_PREPROCESSING_ROOT=$M/data_preprocessing_seq-v5
python -m atpgllm.graph.scripts.build_retest_labels --data "$T/rows" --out "$T/labels" --splits validation
python scripts/eval/hint_arms_eval.py rows --dataset "$T/rows" --out "$T/eval" --per-circuit 1000
cat > "$T/README.md" <<'EOF'
# ITC'99 and ISCAS'85 test set (built 2026-11-19, test only)

- ITC'99 (PoliTo I99T, EUPL 1.2; Corno, Sonza Reorda, Squillero, IEEE D&T 17(3), 2000):
  20 benchmarks (b01 to b22 without b12, which failed Formality, and b16, which is not in the
  repository), synthesized from VHDL with the v5 full-scan flow (DC and Formality W-2024.09-SP5,
  ASAP7 RVT TT, scan-patched SEQ library), asynchronous reset branch disabled. Each benchmark
  has a sequential version (scan view) and a combinational version (cut view without the
  cut's synthetic buffers).
- ISCAS'85 (Brglez and Fujiwara, ISCAS 1985; pld.ttu.ee mirror, c880 converted from its bench
  file): 11 circuits through the v4 combinational flow. c17 and c432 also appear in the v5
  training set and are reported apart.
- Faults: per circuit, 400 detected stem faults are labelled with the v5 difficulty analyzer
  and up to 12 per level are kept (itc99_level_weight reweights to a uniform draw), with at
  most 16 detecting TetraMAX patterns each. Every row is checked by TetraMAX and the fast
  simulator. snapshot is stored empty.
- Code: data_preprocessing branch itc99 (itc99/), evaluation in libatpgllm branch size-wiring
  (runs/itc99_eval).
EOF
chgrp -R trela "$T" 2>/dev/null || true
echo "[finalize] done $(date -Is)"
