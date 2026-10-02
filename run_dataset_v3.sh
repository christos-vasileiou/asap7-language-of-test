#!/bin/bash
# v3 build (dataset_v3.py). Circuits stage as an array, then one assemble job:
#   jid=$(sbatch --parsable --array=0-$((NUM_SHARDS-1)) run_dataset_v3.sh circuits)
#   sbatch --dependency=afterok:$jid run_dataset_v3.sh assemble
# Total TetraMAX processes = array tasks running at once x WORKERS; keep it within the license seats.
# X-fill (don't-care) build: see x_fill_source.py, then set CSV_DATASET, TETRAMAX_FOLDER and a new OUTPUT_DIR.
#SBATCH --job-name=atpg_v3
#SBATCH --partition=normal
#SBATCH --nodes=1
#SBATCH --cpus-per-task=16
#SBATCH --mem=64G
#SBATCH --time=2-00:00:00
#SBATCH --output=logs/atpg_v3_%A_%a.out
set -euo pipefail
cd "$(dirname "$(readlink -f "$0")")"
export DATA_PATH=/work/cxv200006/transformers_atpg/data DATASET=freeset LIBRARY=asap7sc7p5t_28 LIB_VARIANT=RVT PVT_CORNER=TT
export TMAX_BIN=${TMAX_BIN:-$HOME/tmax_vO-2018.06-SP1/bin/tmax} OMP_NUM_THREADS=1
OUTPUT_DIR=${OUTPUT_DIR:-$DATA_PATH/freeset/dataset.freeset.asap7sc7p5t_28.rvt.tt.v3}
args=(--sim_config sim_config.json --output_dir "$OUTPUT_DIR" --seed 20260929 --workers "${WORKERS:-4}"
      ${CSV_DATASET:+--csv_dataset "$CSV_DATASET"} ${TETRAMAX_FOLDER:+--tetramax_folder "$TETRAMAX_FOLDER"}
      --num_shards "${NUM_SHARDS:-4}" --shard "${SLURM_ARRAY_TASK_ID:-0}"
      --validation_fraction "${VALIDATION_FRACTION:-0.05}" --test_fraction "${TEST_FRACTION:-0.10}")
/work/cxv200006/myenv/bin/python final_dataset_creation.py "${args[@]}" --v3_stage "$1"
