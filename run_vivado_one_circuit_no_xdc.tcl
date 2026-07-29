set core_file    [file normalize [lindex $argv 0]]
set wrapper_file [file normalize [lindex $argv 1]]
set top_module   [lindex $argv 2]
set out_dir      [file normalize [lindex $argv 3]]
set part_name    [lindex $argv 4]

file mkdir $out_dir

set fp [open "$out_dir/vivado_status.txt" w]
puts $fp "STARTED"
close $fp

puts "=================================================="
puts "Vivado run without generated XDC"
puts "Core file    : $core_file"
puts "Wrapper file : $wrapper_file"
puts "Top module   : $top_module"
puts "Output dir   : $out_dir"
puts "Part         : $part_name"
puts "=================================================="

create_project -force vivado_proj "$out_dir/vivado_proj" -part $part_name
set_property target_language Verilog [current_project]

read_verilog [list $core_file]
read_verilog [list $wrapper_file]
update_compile_order -fileset sources_1

puts "Running synthesis..."
if {[catch {synth_design -top $top_module -part $part_name} synth_err]} {
    puts "SYNTHESIS_FAILED"
    puts $synth_err
    set fp [open "$out_dir/vivado_status.txt" w]
    puts $fp "SYNTHESIS_FAILED"
    close $fp
    exit 1
}

write_checkpoint -force "$out_dir/post_synth.dcp"
report_utilization -file "$out_dir/utilization_post_synth.rpt"
report_timing_summary -file "$out_dir/timing_post_synth.rpt"

puts "Running opt_design..."
if {[catch {opt_design} opt_err]} {
    puts "OPT_FAILED"
    puts $opt_err
    set fp [open "$out_dir/vivado_status.txt" w]
    puts $fp "OPT_FAILED"
    close $fp
    exit 2
}

puts "Running placement..."
if {[catch {place_design} place_err]} {
    puts "PLACE_FAILED"
    puts $place_err
    catch {report_utilization -file "$out_dir/utilization_place_failed.rpt"}
    catch {report_design_analysis -congestion -file "$out_dir/congestion_place_failed.rpt"}
    catch {write_checkpoint -force "$out_dir/place_failed.dcp"}

    set fp [open "$out_dir/vivado_status.txt" w]
    puts $fp "PLACE_FAILED"
    close $fp
    exit 3
}

write_checkpoint -force "$out_dir/post_place.dcp"
report_utilization -file "$out_dir/utilization_post_place.rpt"
report_timing_summary -file "$out_dir/timing_post_place.rpt"
report_design_analysis -congestion -file "$out_dir/congestion_post_place.rpt"

puts "Running phys_opt_design..."
catch {phys_opt_design}

puts "Running routing..."
if {[catch {route_design} route_err]} {
    puts "ROUTE_FAILED"
    puts $route_err
    set route_status 4
} else {
    puts "ROUTE_COMPLETED"
    set route_status 0
}

catch {write_checkpoint -force "$out_dir/post_route.dcp"}
catch {report_route_status -file "$out_dir/route_status.rpt"}
catch {report_utilization -file "$out_dir/utilization_post_route.rpt"}
catch {report_timing_summary -file "$out_dir/timing_post_route.rpt"}
catch {report_design_analysis -congestion -file "$out_dir/congestion_post_route.rpt"}
catch {report_qor_summary -file "$out_dir/qor_summary.rpt"}
catch {report_drc -file "$out_dir/drc_post_route.rpt"}

set fp [open "$out_dir/vivado_status.txt" w]
if {$route_status == 0} {
    puts $fp "ROUTE_COMPLETED"
} else {
    puts $fp "ROUTE_FAILED"
}
close $fp

exit $route_status
