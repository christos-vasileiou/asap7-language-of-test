# Formality verification script for the structure-preserving mapped ITC'99 and ISCAS'85 netlists.
# A copy of formality.tcl with one addition: the optional user matches in FM_MATCH.
# Compares synthesized netlist (implementation) with RTL (reference)
# Environment variables:
#   RTL_PATH: Directory containing the original RTL design (reference/golden)
#             The RTL file is assumed to be at $env(RTL_PATH)/design.v
#   SYNTHESIZED_FILE: Synthesized netlist (implementation to verify)
#   DESIGN: Top-level module name
#   DBS: Space-separated list of .db library files

remove_container r
remove_container i

# Optional DC guidance (SVF_FILE), used by the scan flow (syn_scan.tcl writes <top>.svf).
if { [info exists env(SVF_FILE)] && [file exists $env(SVF_FILE)] } {
    set_svf $env(SVF_FILE)
}

# Read original RTL as reference (r = reference, the golden design)
set rtl_file [file join $env(RTL_PATH) design.v]
if { [catch { read_verilog -container r -libname WORK -05 $rtl_file } err_msg] } {
    puts "Error: Failed to read reference RTL: $err_msg"
    exit 1
}
set_top r:/WORK/$env(DESIGN)
read_db [ split $env(DBS) ]

# Read synthesized netlist as implementation (i = implementation, to verify against reference)
if { [catch { read_verilog -container i -libname WORK -05 $env(SYNTHESIZED_FILE) } err_msg] } {
    puts "Error: Failed to read synthesized netlist: $err_msg"
    exit 1
}
set_top i:/WORK/$env(DESIGN)

# Optional: hold implementation-only test ports constant (scan netlists, v5).
# FM_IMPL_CONSTANTS is a space-separated list of port=value, e.g. "test_se=0".
if { [info exists env(FM_IMPL_CONSTANTS)] } {
    foreach pv [split [string trim $env(FM_IMPL_CONSTANTS)] " "] {
        if { $pv eq "" } { continue }
        lassign [split $pv "="] port value
        set_constant -type port i:/WORK/$env(DESIGN)/$port $value
    }
}

# Mapped scan netlists (itc99/bench_map.py): every flop paired with its reference register as
# inverted (the ASAP7 scan flop stores QN), from <dir>/fm_match.tcl.
if { [info exists env(FM_MATCH)] && [file exists $env(FM_MATCH)] } {
    source $env(FM_MATCH)
}

set verification_failing_point_limit 1

match

set verify_status [verify]
cputime

if { $verify_status != 1 } {
    puts "Verification FAILED"
    exit 1
}

exit
