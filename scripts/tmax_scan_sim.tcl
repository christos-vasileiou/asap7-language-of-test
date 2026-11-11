# Real scan simulation of externally written patterns (dataset v5 equivalence gate).
# REQUEST_FILE sets: verilog_file top_module spf_file stil_file cell_libraries
#                    fault_net (optional, "" for good machine only) stuck_at
# Writes good_simulation.log, and with a fault: faults.txt + result.tsv (fault class).
proc canonical {name} {
    if {[string index $name 0] eq "/"} { set name [string range $name 1 end] }
    if {[string index $name 0] eq "\\"} { set name [string range $name 1 end] }
    return [string trim $name]
}
if {[catch {
    source $env(REQUEST_FILE)
    set_netlist -sequential_modeling
    foreach lib $cell_libraries { read_netlist $lib -library }
    read_netlist $verilog_file
    set_build -nonet_connections_change_netlist -nodelete_unused_gates
    run_build_model $top_module
    run_drc $spf_file
    set_patterns -delete
    set_patterns -external $stil_file
    run_simulation > good_simulation.log
    if {$fault_net ne ""} {
        # Map a net stem to its unique driver pin (never a sink branch).
        set drivers [dict create]
        foreach_in_collection pin [get_pins] {
            set gate [get_attribute $pin gate]
            set kind [get_attribute $gate cell_type]
            if {[get_attribute $pin direction] ne "OUT" || $kind eq "PO"} { continue }
            set path [get_attribute $pin pin_pathname]
            set net [canonical [get_attribute $pin net_name]]
            if {$net ne ""} { dict lappend drivers $net $path }
            if {$kind eq "PI"} { dict lappend drivers [canonical $path] $path }
        }
        set target [canonical $fault_net]
        if {![dict exists $drivers $target]} { error "No native driver for net $fault_net" }
        set paths [lsort -unique [dict get $drivers $target]]
        if {[llength $paths] != 1} { error "Ambiguous drivers for net $fault_net: $paths" }
        set_faults -model stuck -report uncollapsed
        remove_faults -all
        add_faults [list [lindex $paths 0]] -stuck $stuck_at
        # A fault on the scan path (a QN net feeding the next SI or test_so) is
        # classed DI (detected by implication: it breaks the shift). TetraMAX
        # O-2018.06 then returns an empty Tcl error from run_fault_sim; the class
        # is still reported below.
        if {[catch {run_fault_sim > fault_simulation.log} fs_error]} {
            set f [open fault_sim_error.txt w]; puts $f "run_fault_sim: $fs_error"; close $f
        }
        report_faults -all -uncollapsed > faults.txt
        set f [open result.tsv w]
        foreach_in_collection fault [get_faults -all] {
            puts $f "fault_status\t[get_attribute $fault class_behavior]"
        }
        close $f
    }
    set f [open done.txt w]; puts $f complete; close $f
} message]} {
    puts stderr "TMAX_REQUEST_ERROR: $message"
    set f [open error.txt w]; puts $f $message; close $f
    exit 1
}
quit
