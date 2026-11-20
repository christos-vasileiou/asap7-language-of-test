#!/bin/bash
# ITC'99: v5's recheck_one.sh (work3/v5_seq) for a circuit changed by seq_fix_scanout.py:
# Formality of the changed netlist against the VHDL, then the TetraMAX chain check. Run on juno.
#   bash itc99/recheck_one.sh <circuit dir>      (prints one RECHK line)
c=$(readlink -f "$1"); R=/work/cxv200006/transformers_atpg
DP=$(dirname "$(dirname "$(readlink -f "$0")")")
top=$(python3 -c "import json;print(json.load(open('$c/info.json'))['design_name'])")
ex=$(basename "$c" | cut -d_ -f1); src=$R/work3/itc99/syn/work_0/example_$ex
L=$R/data_preprocessing/lib/asap7sc7p5t_28
export DBS="$(ls $L/DB/asap7sc7p5t_{AO,OA,INVBUF,SIMPLE}_RVT_TT_ccs_211120.db | tr '\n' ' ')$R/work3/scan_lib/asap7sc7p5t_SEQ_RVT_TT_ccs_220123_scan.db"
export CELL_LIBS_VERILOG="$(ls $L/Verilog/asap7sc7p5t_*_RVT_TT_*.v | tr '\n' ' ')"
rm -rf "$c/fm_rerun" "$c/tmax_rerun"; mkdir -p "$c/fm_rerun" "$c/tmax_rerun"
RTL_PATH=$src DESIGN=$top SYNTHESIZED_FILE=$c/$top.v FM_IMPL_CONSTANTS=test_se=0 timeout 36000 fm_shell \
    -work_path "$c/fm_rerun" -file "$DP/scripts/formality_vhdl.tcl" > "$c/fm_rerun.log" 2>&1 < /dev/null
fm=$(grep -q "^Verification SUCCEEDED" "$c/fm_rerun.log" && echo ok || echo fail)
cd "$c/tmax_rerun"; NETLIST=$c/$top.v SPF=$c/$top.spf DESIGN=$top timeout 36000 "$SYNOPSYS_TMAX/bin/tmax" -shell \
    -tcl $R/work3/probe_scan/tmax_scan_probe.tcl > tmax.log 2>&1 < /dev/null
nseq=$(python3 -c "import json;print(len(json.load(open('$c/info.json'))['scan_cells']))")
clen=$(grep -E "^ *chain0 +sg0" tmax.log | head -1 | awk '{print $3}'); cov=$(grep "test coverage" tmax.log | tail -1 | awk '{print $3}' | tr -d %)
echo "RECHK $(basename "$c") fm=$fm seq=$nseq chain=${clen:-0} cov=${cov:-NA}"
