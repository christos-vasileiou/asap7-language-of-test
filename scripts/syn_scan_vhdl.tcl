# Design Compiler synthesis with full-scan insertion, VHDL source (ITC'99 test set).
# A copy of syn_scan.tcl (dataset v5, sequential half) with only the RTL read step changed.
#
# Same inputs as syn.tcl (DBS, RTL_PATH, DESIGN, SYN_LANGUAGE, REPORTS_DIR, RESULTS_DIR).
# DBS must contain the scan-patched SEQ .db (scan_lib.py), otherwise DC finds no scan cells.
#
# Flow: read, link, flatten, define clocks, compile_ultra -scan, one mux-scan chain on
# dedicated ports test_si / test_so / test_se, insert_dft, write the netlist and the
# STIL protocol (<top>.spf) for TetraMAX.
#
# Outputs in RESULTS_DIR:
#   <top>.v          scan netlist
#   <top>.spf        test protocol (scan chain, clocks, constraints) for TetraMAX
#   <top>_info.json  cell counts plus scan fields (scan_cell_count, nonscan_seq_count, ...)
# Reports in REPORTS_DIR: dft_drc_pre.rpt, dft_drc_post.rpt, scan_path.rpt

set target_library [split $env(DBS)]
set link_library [concat "*" $target_library]
set symbol_library $target_library

set rtl_path $env(RTL_PATH)
file mkdir $env(REPORTS_DIR)
file mkdir $env(RESULTS_DIR)
define_design_lib WORK -path $rtl_path/WORK

if { ![info exists env(DESIGN)] || $env(DESIGN) eq "" } {
    puts "Error: Please set properly DESIGN environment variable "
    exit 1
}
set top_design $env(DESIGN)

# Per-design Formality guidance. Sequential optimizations (constant or merged
# registers, OPT-1206) and scan insertion fail Formality without it.
# Without set_svf DC writes ./default.svf, which parallel workers would share.
set_svf $env(RESULTS_DIR)/${top_design}.svf

# ITC'99: the RT-level source is VHDL (itc99/prepare_rtl.py writes design.vhd).
set vhdl_files [glob -nocomplain -directory $rtl_path "*.vhd"]
if { [catch { analyze -format vhdl -library WORK $vhdl_files } err_msg] } {
    puts "Error: analyze -format vhdl failed: $err_msg"
    exit 1
}
if { [catch { elaborate $top_design -library WORK } err_msg] } {
    puts "Error: elaborate failed: $err_msg"
    exit 1
}
current_design $top_design
if { [catch { link } err_msg] } {
    puts "Error: link failed: $err_msg"
    exit 1
}
if { [catch { check_design } err_msg] } {
    puts "Warning: check_design raised: $err_msg"
}
uniquify
ungroup -all -flatten

# ------------------------------------------------------------------
# Clocks: same name rule as syn.tcl (*clk* / *clock*, case-insensitive)
# ------------------------------------------------------------------
set clock_ports [list]
foreach_in_collection port [get_ports -quiet *] {
    set port_name [get_object_name $port]
    set lower [string tolower $port_name]
    if { ([string match "*clk*" $lower] || [string match "*clock*" $lower])
         && [get_attribute $port direction] eq "in" } {
        if { [lsearch -exact $clock_ports $port_name] == -1 } {
            lappend clock_ports $port_name
        }
    }
}
if { [llength $clock_ports] == 0 } {
    puts "Error: no clock port found; scan flow needs exactly one clock"
    exit 1
}
set CLK_PERIOD 1000
foreach clk_port $clock_ports {
    create_clock [get_ports $clk_port] -period $CLK_PERIOD -name [join [list "clk" $clk_port] "_"]
}

# ------------------------------------------------------------------
# Scan configuration: one mux-scan chain, dedicated test ports
# ------------------------------------------------------------------
set test_default_period 100
set_scan_configuration -style multiplexed_flip_flop -chain_count 1 -clock_mixing mix_clocks
foreach clk_port $clock_ports {
    set_dft_signal -view existing_dft -type ScanClock -port $clk_port -timing {45 55}
}

# Keep a 1:1 register correspondence with the RTL so Formality matches by name
# without SVF guidance. Probe 2026-11-10: constant-register removal (OPT-1206)
# failed Formality without SVF, while SVF guidance (guide_inv_push on the QN-only
# ASAP7 flops) failed it on designs that pass without SVF. -no_seq_output_inversion
# made every design fail. Constant registers stay in the scan chain.
set compile_seqmap_propagate_constants false
set compile_seqmap_propagate_high_effort false
set compile_delete_unloaded_sequential_cells false
set compile_enable_register_merging false
if { [catch { compile_ultra -scan -no_autoungroup } err_msg] } {
    puts "Error: compile_ultra -scan failed: $err_msg"
    exit 1
}

# ASAP7 has no tristate or bidirectional cells. Such designs keep **TSGEN** /
# unmapped cells, insert_dft refuses them (TEST-269), and TetraMAX cannot read them.
set unmapped [get_cells -hier -quiet -filter {is_unmapped==true}]
if { [sizeof_collection $unmapped] > 0 } {
    puts "Error: unmapped cells after compile (tristate or unsupported logic): [sizeof_collection $unmapped]"
    exit 1
}

foreach p {test_si test_se} {
    create_port -direction in $p
}
create_port -direction out test_so
set_dft_signal -view spec -type ScanDataIn  -port test_si
set_dft_signal -view spec -type ScanDataOut -port test_so
set_dft_signal -view spec -type ScanEnable  -port test_se -active_state 1
set_scan_path chain0 -view spec -scan_data_in test_si -scan_data_out test_so

if { [catch { create_test_protocol -infer_asynch -infer_clock } err_msg] } {
    puts "Error: create_test_protocol failed: $err_msg"
    exit 1
}
dft_drc -verbose > $env(REPORTS_DIR)/dft_drc_pre.rpt
preview_dft >> $env(REPORTS_DIR)/dft_drc_pre.rpt

if { [catch { insert_dft } err_msg] } {
    puts "Error: insert_dft failed: $err_msg"
    exit 1
}
dft_drc -coverage_estimate > $env(REPORTS_DIR)/dft_drc_post.rpt
report_scan_path -view existing_dft -chain all > $env(REPORTS_DIR)/scan_path.rpt
report_scan_path -view existing_dft -cell all >> $env(REPORTS_DIR)/scan_path.rpt

change_names -rules verilog -hierarchy
if { [catch { write -format verilog -hierarchy -output $env(RESULTS_DIR)/${top_design}.v } err_msg] } {
    puts "Error: write netlist failed: $err_msg"
    exit 1
}
if { [catch { write_test_protocol -output $env(RESULTS_DIR)/${top_design}.spf } err_msg] } {
    puts "Error: write_test_protocol failed: $err_msg"
    exit 1
}

# ------------------------------------------------------------------
# Design info JSON (syn.tcl fields + scan fields)
# ------------------------------------------------------------------
set seq_cells [get_cells -hier -filter {is_sequential==true}]
set n_seq [sizeof_collection $seq_cells]
# Cells named SDF* (mux-scan flops). DFT can also stitch a plain DFF through a
# discrete mux (probe 198102: 20 SDFH + 3 DFFHQN, chain length 23), so this is a
# lower bound. Full scan is decided later from TetraMAX (chain length vs. DFFs).
set n_scan 0
foreach_in_collection c $seq_cells {
    if { [string match "SDF*" [get_attribute $c ref_name]] } { incr n_scan }
}
set total_cells [sizeof_collection [get_cells -hier]]
set total_ports [sizeof_collection [get_ports -hier]]

set json_file [open "$env(RESULTS_DIR)/${top_design}_info.json" w]
puts $json_file "\{"
puts $json_file "  \"design_name\": \"$top_design\","
puts $json_file "  \"has_sequential_logic\": [expr {$n_seq > 0 ? "true" : "false"}],"
puts $json_file "  \"sequential_cell_count\": $n_seq,"
puts $json_file "  \"sdf_cell_count\": $n_scan,"
puts $json_file "  \"non_sdf_seq_count\": [expr {$n_seq - $n_scan}],"
puts $json_file "  \"scan_chain_count\": 1,"
puts $json_file "  \"scan_ports\": {\"scan_in\": \"test_si\", \"scan_out\": \"test_so\", \"scan_enable\": \"test_se\"},"
puts $json_file "  \"combinational_cell_count\": [expr {$total_cells - $n_seq}],"
puts $json_file "  \"total_cell_count\": $total_cells,"
puts $json_file "  \"total_port_count\": $total_ports,"
puts -nonewline $json_file "  \"clock_ports\": \["
set first 1
foreach clk_port $clock_ports {
    if { !$first } { puts -nonewline $json_file ", " }
    puts -nonewline $json_file "\"$clk_port\""
    set first 0
}
puts $json_file "\],"
puts $json_file "  \"clock_port_count\": [llength $clock_ports]"
puts $json_file "\}"
close $json_file

exit
