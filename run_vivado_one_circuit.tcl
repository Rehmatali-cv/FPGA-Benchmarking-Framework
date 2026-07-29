set core_file    [lindex $argv 0]
set wrapper_file [lindex $argv 1]
set xdc_file     [lindex $argv 2]
set top_module   [lindex $argv 3]
set out_dir      [lindex $argv 4]
set part_name    [lindex $argv 5]

file mkdir $out_dir

puts "=================================================="
puts "Vivado run"
puts "Core file    : $core_file"
puts "Wrapper file : $wrapper_file"
puts "XDC file     : $xdc_file"
puts "Top module   : $top_module"
puts "Output dir   : $out_dir"
puts "Part         : $part_name"
puts "=================================================="

create_project -force vivado_proj "$out_dir/vivado_proj" -part $part_name

set_property target_language Verilog [current_project]

read_verilog $core_file
read_verilog $wrapper_file

update_compile_order -fileset sources_1

# Add a generic clock if a clk port exists.
# This avoids timing/report issues if the XDC does not contain a clock.
if {[llength [get_ports -quiet clk]] > 0} {
    puts "Creating default 10 ns clock on clk"
    create_clock -period 10.000 -name clk [get_ports clk]
}

puts "Running synthesis..."
if {[catch {synth_design -top $top_module -part $part_name} synth_err]} {
    puts "SYNTHESIS_FAILED"
    puts $synth_err
    exit 1
}

write_checkpoint -force "$out_dir/post_synth.dcp"
report_utilization -file "$out_dir/utilization_post_synth.rpt"
report_timing_summary -file "$out_dir/timing_post_synth.rpt"

# Apply generated constraints after synthesis.
# Your generated constraints may contain PBLOCK commands that require synthesized cells.
if {[file exists $xdc_file]} {
    puts "Applying constraints after synthesis..."
    if {[catch {read_xdc $xdc_file} xdc_err]} {
        puts "WARNING: XDC could not be fully applied."
        puts $xdc_err
        set fp [open "$out_dir/xdc_warning.txt" w]
        puts $fp $xdc_err
        close $fp
    }
}

puts "Running optimization..."
if {[catch {opt_design} opt_err]} {
    puts "OPT_FAILED"
    puts $opt_err
    exit 2
}

puts "Running placement..."
if {[catch {place_design} place_err]} {
    puts "PLACE_FAILED"
    puts $place_err

    catch {report_utilization -file "$out_dir/utilization_place_failed.rpt"}
    catch {report_design_analysis -congestion -file "$out_dir/congestion_place_failed.rpt"}
    catch {write_checkpoint -force "$out_dir/place_failed.dcp"}

    exit 3
}

write_checkpoint -force "$out_dir/post_place.dcp"
report_utilization -file "$out_dir/utilization_post_place.rpt"
report_timing_summary -file "$out_dir/timing_post_place.rpt"
report_design_analysis -congestion -file "$out_dir/congestion_post_place.rpt"

puts "Running physical optimization..."
catch {phys_opt_design}

puts "Running routing..."
set route_status 0
if {[catch {route_design} route_err]} {
    puts "ROUTE_FAILED"
    puts $route_err
    set route_status 4
} else {
    puts "ROUTE_COMPLETED"
}

# Always generate reports, even if routing failed.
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
