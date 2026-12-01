# Fault simulation of one view of a complete test program (program_sim.py).
# REQUEST_FILE sets: verilog_file top_module cell_libraries model stil_file
# pattern_count update write_pins atpg_fill request_id. All words are hex
# encoded by program_sim.tcl_word.
#
# Rules measured on O-2018.06-SP1 (docs/proposals/TEST_PROGRAM_GENERATION.md, 2.2):
#   * the fault model and set_delay -launch_cycle any are set BEFORE patterns
#     are read, or every transition pair fails the good machine check;
#   * per-pattern fault lists come from remove/add_faults around each pattern,
#     and a final whole-program run cross-checks their union.
#   * with atpg_fill set, ATPG then tops off the faults the patterns left.
if {[catch {
    source $env(REQUEST_FILE)
    set_netlist -nosequential_modeling
    foreach lib $cell_libraries { read_netlist $lib -library -noabort > /dev/null }
    read_netlist $verilog_file
    set_build -nonet_connections_change_netlist -nodelete_unused_gates
    run_build_model $top_module
    foreach_in_collection cell [get_cells -all] {
        set kind [get_attribute $cell cell_type]
        if {$kind in {DFF DLAT MEMORY PIO}} { error "Unsupported design primitive: $kind" }
    }
    run_drc
    if {$write_pins} {
        set f [open pins.tsv w]
        foreach_in_collection pin [get_pins] {
            set gate [get_attribute $pin gate]
            puts $f "[get_attribute $pin pin_pathname]\t[get_attribute $pin net_name]\t[get_attribute $pin direction]\t[get_attribute $gate cell_type]"
        }
        close $f
    }
    set_faults -model $model -report uncollapsed
    if {$model eq "transition"} { set_delay -launch_cycle any }
    add_faults -all
    report_faults -all -uncollapsed > universe.txt
    # run_fault_sim errors out when every fault is undetectable (e.g. outputs tied
    # to constants); then there is nothing to simulate and nothing to top off.
    report_summaries faults > universe_summary.txt
    set f [open universe_summary.txt r]; set summary [read $f]; close $f
    set testable 0
    foreach code {DT PT AU ND} {
        if {[regexp "\\m$code\\M\\s+(\\d+)" $summary all n]} { incr testable $n }
    }
    if {$testable == 0} {
        set f [open all_undetectable.tsv w]; puts $f "0"; close $f
    }
    if {$pattern_count > 0} {
        set_patterns -delete
        set_patterns -external $stil_file -sensitive
        if {$update} {
            run_simulation -update > good_simulation.log
            write_patterns updated.stil -replace -format stil -external
        } else {
            run_simulation > good_simulation.log
        }
        if {$testable > 0} {
            for {set k 0} {$k < $pattern_count} {incr k} {
                remove_faults -all
                add_faults -all
                run_fault_sim -first_pattern $k -last_pattern $k > fault_simulation_$k.log
                report_faults -all -uncollapsed > faults_$k.txt
            }
            remove_faults -all
            add_faults -all
            run_fault_sim > fault_simulation_all.log
            report_faults -all -uncollapsed > faults_all.txt
        }
    }
    # ATPG errors out when no fault is left to target, so count them first.
    set remaining 0
    if {$atpg_fill ne "" && $testable > 0} {
        report_summaries faults > fault_summary.txt
        set f [open fault_summary.txt r]; set summary [read $f]; close $f
        foreach code {PT AU ND} {
            if {[regexp "\\m$code\\M\\s+(\\d+)" $summary all n]} { incr remaining $n }
        }
    }
    if {$atpg_fill ne "" && $remaining > 0} {
        set_patterns -internal
        set_atpg -fill $atpg_fill
        run_atpg -auto > atpg.log
        report_faults -all -uncollapsed > faults_atpg.txt
        report_summaries patterns > atpg_patterns.txt
        set f [open atpg_patterns.txt r]; set summary [read $f]; close $f
        if {![regexp {#internal patterns\s+(\d+)} $summary all internal]} { set internal 0 }
        if {$internal > 0} {
            write_patterns topoff.stil -replace -internal -format stil -nocompaction -nocycle_count -nopatinfo -serial
        }
    }
    set f [open result.tsv w]
    puts $f "complete\t$request_id"
    close $f
} message]} {
    puts stderr "TMAX_REQUEST_ERROR: $message"
    set f [open error.txt w]; puts $f $message; close $f
    exit 1
}
quit
