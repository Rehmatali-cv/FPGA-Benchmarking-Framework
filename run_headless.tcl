# run_headless.tcl
# Robust Vivado batch flow for FPGA congestion dataset generation.
# PBLOCK constraints are applied AFTER synthesis using apply_pblock_after_synth.tcl.
# Stage tracking is added so you can see where Vivado is spending time.

set PART_NAME "xc7a200tfbg676-2"

# Keep this disabled for large stress circuits.
# report_design_analysis -congestion has caused EXCEPTION_ACCESS_VIOLATION
# after successful routing. The Python parser extracts congestion levels from vivado_run.log instead.
set RUN_DESIGN_ANALYSIS_CONGESTION 0

# ------------------------------------------------------------
# Clean old report/debug files
# ------------------------------------------------------------
foreach f {
    congestion_report.txt
    placement_congestion_report.txt
    route_status.txt
    route_exit_status.txt
    utilization_report.txt
    timing_summary.txt
    pblock_status.txt
    cell_debug.txt
    stage_progress.txt
    congestion_report_status.txt
} {
    if {[file exists $f]} {
        file delete -force $f
    }
}

# ------------------------------------------------------------
# Helper: write progress stage
# ------------------------------------------------------------
proc mark_stage {msg} {
    set fp [open stage_progress.txt a]
    puts $fp "[clock format [clock seconds] -format {%Y-%m-%d %H:%M:%S}] $msg"
    close $fp
    puts "STAGE: $msg"
}

# ------------------------------------------------------------
# Helper: write status and exit safely
# ------------------------------------------------------------
proc write_status_and_exit {status msg} {
    mark_stage $status

    set fp [open route_exit_status.txt w]
    puts $fp $status
    puts $fp $msg
    close $fp

    exit 0
}

mark_stage "START_VIVADO_BATCH"

# ------------------------------------------------------------
# 1. Read generated Verilog files
# ------------------------------------------------------------
mark_stage "START_READ_VERILOG"

puts "INFO: Reading adversarial_5k_test.v..."
set read_core_result [catch {read_verilog adversarial_5k_test.v} read_core_msg]
if {$read_core_result != 0} {
    write_status_and_exit "READ_CORE_VERILOG_FAILED" $read_core_msg
}

puts "INFO: Reading test_circuit_wrapper.v..."
set read_wrap_result [catch {read_verilog test_circuit_wrapper.v} read_wrap_msg]
if {$read_wrap_result != 0} {
    write_status_and_exit "READ_WRAPPER_VERILOG_FAILED" $read_wrap_msg
}

mark_stage "END_READ_VERILOG"

# ------------------------------------------------------------
# 2. Set top module
# ------------------------------------------------------------
set_property top test_circuit_wrapper [current_fileset]

# ------------------------------------------------------------
# 3. Synthesis
# ------------------------------------------------------------
mark_stage "START_SYNTH"

puts "INFO: Running synthesis..."

set synth_result [catch {
    synth_design \
        -top test_circuit_wrapper \
        -part $PART_NAME \
        -mode out_of_context \
        -flatten_hierarchy none \
        -fanout_limit 10000
} synth_msg]

catch {report_utilization -file utilization_report.txt}

if {$synth_result != 0} {
    write_status_and_exit "SYNTH_DESIGN_FAILED" $synth_msg
}

puts "INFO: Synthesis completed."
mark_stage "END_SYNTH"

# ------------------------------------------------------------
# 4. Optional XDC read
# ------------------------------------------------------------
mark_stage "START_READ_XDC"

# constraints.xdc is now only a placeholder or optional constraint file.
# The real PBLOCK cell selection is applied after synthesis.
if {[file exists "constraints.xdc"]} {
    puts "INFO: Reading optional constraints.xdc..."
    set xdc_result [catch {read_xdc constraints.xdc} xdc_msg]
    if {$xdc_result != 0} {
        write_status_and_exit "READ_XDC_FAILED" $xdc_msg
    }
} else {
    puts "WARNING: constraints.xdc not found. Continuing without it."
}

mark_stage "END_READ_XDC"

# ------------------------------------------------------------
# 5. Apply PBLOCK after synthesis
# ------------------------------------------------------------
mark_stage "START_PBLOCK"

# This is critical.
# Before synthesis, get_cells may return 0 because DUT/LUT cells do not exist.
# Therefore, PBLOCK must be applied here.
if {[file exists "apply_pblock_after_synth.tcl"]} {
    puts "INFO: Applying PBLOCK constraints after synthesis..."
    set pblock_result [catch {source apply_pblock_after_synth.tcl} pblock_msg]

    if {$pblock_result != 0} {
        set fp [open pblock_status.txt w]
        puts $fp "PBLOCK_CELL_COUNT: 0"
        puts $fp "PBLOCK_ERROR: $pblock_msg"
        puts $fp "TOTAL_CELL_COUNT: [llength [get_cells -hierarchical -quiet]]"
        close $fp

        write_status_and_exit "PBLOCK_APPLY_FAILED" $pblock_msg
    }
} else {
    puts "WARNING: apply_pblock_after_synth.tcl not found. PBLOCK will not be applied."

    set fp [open pblock_status.txt w]
    puts $fp "PBLOCK_CELL_COUNT: 0"
    puts $fp "PBLOCK_ERROR: apply_pblock_after_synth.tcl not found"
    puts $fp "TOTAL_CELL_COUNT: [llength [get_cells -hierarchical -quiet]]"
    close $fp
}

mark_stage "END_PBLOCK"

# ------------------------------------------------------------
# 6. Extra PBLOCK verification
# ------------------------------------------------------------
mark_stage "START_PBLOCK_VERIFY"

# Verify all generated Y-band PBLOCKs: pblock_LEFT_B0, pblock_MIDDLE_B1, etc.
# The previous check looked only for pblock_left/pblock_middle/pblock_right,
# which does not match the current Y-band PBLOCK names.
set fp [open pblock_status.txt a]

set total_verify_cells 0
set all_pblocks [get_pblocks -quiet pblock_*]

puts $fp "PBLOCK_VERIFY_PBLOCK_COUNT: [llength $all_pblocks]"

foreach pb $all_pblocks {
    set pb_cells [get_cells -quiet -of_objects $pb]
    puts $fp "PBLOCK_VERIFY_[get_property NAME $pb]_CELL_COUNT: [llength $pb_cells]"
    set total_verify_cells [expr {$total_verify_cells + [llength $pb_cells]}]
}

puts $fp "PBLOCK_VERIFY_CELL_COUNT: $total_verify_cells"
puts $fp "TOTAL_CELL_COUNT: [llength [get_cells -hierarchical -quiet]]"
close $fp

puts "INFO: PBLOCK verify pblock count = [llength $all_pblocks]"
puts "INFO: PBLOCK verify cell count = $total_verify_cells"
mark_stage "END_PBLOCK_VERIFY"

# ------------------------------------------------------------
# 7. Placement
# ------------------------------------------------------------
mark_stage "START_PLACE"

puts "INFO: Running placement..."

set place_result [catch {place_design} place_msg]

catch {report_utilization -file utilization_report.txt}

if {$place_result != 0} {
    write_status_and_exit "PLACE_DESIGN_FAILED" $place_msg
}

puts "INFO: Placement completed."
mark_stage "END_PLACE"

# ------------------------------------------------------------
# 8. Routing
# ------------------------------------------------------------
mark_stage "START_ROUTE"

puts "INFO: Running routing..."

set route_result [catch {route_design} route_msg]

set fp [open route_exit_status.txt w]
if {$route_result != 0} {
    puts $fp "ROUTE_DESIGN_FAILED"
    puts $fp $route_msg
} else {
    puts $fp "ROUTE_DESIGN_OK"
}
close $fp

mark_stage "END_ROUTE"

# ------------------------------------------------------------
# 9. Final reports
# ------------------------------------------------------------
mark_stage "START_FINAL_REPORTS"

# IMPORTANT:
# For large congestion stress designs, report_design_analysis -congestion can crash
# after route_design has already completed successfully. To keep the dataset run stable,
# we skip this command by default and parse congestion levels from vivado_run.log
# using router messages such as "Effective congestion level: 5".
mark_stage "START_CONGESTION_REPORT"

set fp [open congestion_report_status.txt w]
if {$RUN_DESIGN_ANALYSIS_CONGESTION} {
    set cong_result [catch {
        report_design_analysis -congestion -min_congestion_level 3 -file congestion_report.txt
    } cong_msg]

    if {$cong_result != 0} {
        puts $fp "CONGESTION_REPORT_FAILED"
        puts $fp $cong_msg
    } else {
        puts $fp "CONGESTION_REPORT_OK"
    }
} else {
    puts $fp "CONGESTION_REPORT_SKIPPED"
    puts $fp "Reason: report_design_analysis disabled to avoid Vivado crash; parse vivado_run.log instead."
}
close $fp

mark_stage "END_CONGESTION_REPORT"

mark_stage "START_ROUTE_STATUS_REPORT"
catch {report_route_status -file route_status.txt}
mark_stage "END_ROUTE_STATUS_REPORT"

mark_stage "START_TIMING_REPORT"
catch {report_timing_summary -file timing_summary.txt}
mark_stage "END_TIMING_REPORT"

mark_stage "START_UTILIZATION_REPORT"
catch {report_utilization -file utilization_report.txt}
mark_stage "END_UTILIZATION_REPORT"

mark_stage "END_FINAL_REPORTS"

puts "INFO: Vivado batch run completed."
mark_stage "END_VIVADO_BATCH"

exit 0
