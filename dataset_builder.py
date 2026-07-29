import os
import csv
import random
import subprocess
import re
import time
import math
import statistics
import networkx as nx

from FPGA_netlist_generator import (
    generate_adversarial_graph,
    emit_xilinx_verilog,
    emit_wrapper_verilog,
)

# --- Configuration ---

CSV_FILENAME = "level6_grid_test_dataset.csv"

# Reproducibility controls.
# Leave FIXED_CIRCUIT_SEED=None for normal random dataset generation.
# Set FIXED_CIRCUIT_SEED to a saved Circuit_Seed to regenerate one exact circuit.
FIXED_CIRCUIT_SEED = None

# Run only 2 circuits first. This is a Level-6 structural test, not a full dataset run.
BATCH_SIZE = 2

# Always use the Level-6 grid mode in this test.
LEVEL6_TEST_RATIO = 1.0

# No Python-side Vivado timeout for golden labels.
VIVADO_PATH = r"C:\AMDDesignTools\2025.2\Vivado\bin\vivado.bat"

# Candidate prefilter.
ENABLE_PREFILTER = True
MAX_PREFILTER_ATTEMPTS = 80

# Level-6 grid test band.
# The previous narrow-middle design created either Level-5 or route failure.
# This band uses moderate gate count but expects the generator/PBLOCK to spread
# demand across a 4x4 physical grid, which is the missing condition for Level 6.
LEVEL6_TEST_CONFIG = {
    "GATE_RANGE": (7200, 9200),
    "TARGET_FANIN_RANGE": (5, 6),
    "MAX_FANOUT_RANGE": (240, 460),
    "DEPTH_RANGE": (135, 185),
    "HUB_PROB_RANGE": (0.12, 0.22),
    "HUB_FANOUT_MIN_RANGE": (120, 260),
    "HUB_FANOUT_MAX_RANGE": (320, 720),
    "LONG_EDGE_PROB_RANGE": (0.84, 0.95),
    "CROSS_REGION_FRACTION_RANGE": (0.84, 0.97),
    "PBLOCK_DENSITY_CHOICES": [0.70, 0.76, 0.82],
    "EDGE_TARGET_RANGE": (38000, 56000),
    "MAX_MIDDLE_DEMAND_RANGE": (21000, 39000),
}

LEVEL6_TEST_CONFIG = LEVEL6_TEST_CONFIG.copy()


# ------------------------------------------------------------
# PBLOCK generation
# ------------------------------------------------------------

def generate_pblock_constraint(G, target_density):
    """
    Generates a 4x4 grid PBLOCK over a Level-6-scale window.

    Why this version:
    - The previous design used one narrow MIDDLE corridor. It made local congestion
      strong, but the router still reported Level 4/5 or failed routing.
    - Level 6 needs congestion over a 64x64-style window, so this version divides
      the full 128-slice x 64-row region into 4 x-zones and 4 y-bands.
    - Cells are constrained into 16 grid PBLOCKs. The generator creates long
      diagonal/bridge edges between these grid cells, spreading routing demand.
    """

    layers = nx.get_node_attributes(G, "layer")
    if not layers:
        raise RuntimeError("Graph has no 'layer' attributes. Cannot create grid PBLOCKs.")

    lut_nodes = [n for n in G.nodes() if G.in_degree(n) > 0]

    # 128 SLICE columns ~= 64 CLB columns in 7-series style reporting.
    # Keep height exactly 64 rows to target the Level-6 window scale.
    total_span_width = 128
    pblock_height = 64

    # Four cell-carrying x-zones with small gaps between them.
    # The gaps act as routing pressure, but there is no single narrow middle choke.
    x_ranges = {
        0: (0, 27),
        1: (34, 61),
        2: (66, 93),
        3: (100, 127),
    }

    # Four y-bands of 16 rows each.
    band_ranges = {
        0: (0, 15),
        1: (16, 31),
        2: (32, 47),
        3: (48, 63),
    }

    buckets = {(xz, b): [] for xz in x_ranges for b in band_ranges}

    max_layer = max(layers.values()) if layers else 1

    def fallback_xzone(n):
        region = G.nodes[n].get("region", None)
        if region == "LEFT":
            return 0
        if region == "RIGHT":
            return 3
        if region == "MIDDLE":
            return 1 if (int(n) % 2 == 0) else 2
        layer_ratio = layers[n] / max_layer if max_layer > 0 else 0
        if layer_ratio < 0.25:
            return 0
        if layer_ratio < 0.50:
            return 1
        if layer_ratio < 0.75:
            return 2
        return 3

    for n in lut_nodes:
        xz = int(G.nodes[n].get("xzone", fallback_xzone(n)))
        if xz not in x_ranges:
            xz = xz % 4

        band = int(G.nodes[n].get("band", 0))
        if band not in band_ranges:
            band = band % 4

        buckets[(xz, band)].append(n)

    left_nodes = [n for (xz, _), nodes in buckets.items() if xz == 0 for n in nodes]
    middle_nodes = [n for (xz, _), nodes in buckets.items() if xz in {1, 2} for n in nodes]
    right_nodes = [n for (xz, _), nodes in buckets.items() if xz == 3 for n in nodes]

    total_luts = len(lut_nodes)
    required_slices = max(1, math.ceil(total_luts / 4.0))
    effective_cell_width = sum(xmax - xmin + 1 for xmin, xmax in x_ranges.values())
    pblock_area = total_span_width * pblock_height
    effective_cell_area = effective_cell_width * pblock_height
    estimated_density = required_slices / max(1, effective_cell_area)

    def tcl_list(nodes):
        return " ".join(str(n) for n in nodes)

    with open("constraints.xdc", "w") as f:
        f.write("# Level-6 grid PBLOCK constraints are applied after synthesis.\n")
        f.write("# See apply_pblock_after_synth.tcl\n")

    tcl_lines = []
    tcl_lines.append("# ============================================================")
    tcl_lines.append("# Level-6 4x4 Grid PBLOCK Constraint")
    tcl_lines.append("# Applied After Synthesis")
    tcl_lines.append("# ============================================================")
    tcl_lines.append('puts "============================================================"')
    tcl_lines.append('puts "GRID PBLOCK DEBUG: Applying 4 x-zones x 4 y-bands"')
    tcl_lines.append('puts "============================================================"')
    tcl_lines.append('foreach pb [get_pblocks -quiet pblock_*] { delete_pblock $pb }')

    for xz, (x_min, x_max) in x_ranges.items():
        for b, (y_min, y_max) in band_ranges.items():
            pb = f"pblock_X{xz}_B{b}"
            rng = f"SLICE_X{x_min}Y{y_min}:SLICE_X{x_max}Y{y_max}"
            ids = tcl_list(buckets[(xz, b)])

            tcl_lines.append(f"create_pblock {pb}")
            tcl_lines.append(f"resize_pblock [get_pblocks {pb}] -add {{{rng}}}")
            tcl_lines.append(f"set ids_X{xz}_B{b} {{{ids}}}")
            tcl_lines.append(f"set cells_X{xz}_B{b} {{}}")
            tcl_lines.append(f"foreach n $ids_X{xz}_B{b} {{")
            tcl_lines.append('    set c [get_cells -hierarchical -quiet -filter "NAME =~ *DUT/LUT_inst_$n"]')
            tcl_lines.append('    if {[llength $c] == 0} {')
            tcl_lines.append('        set c [get_cells -hierarchical -quiet -filter "NAME =~ *LUT_inst_$n"]')
            tcl_lines.append('    }')
            tcl_lines.append('    if {[llength $c] > 0} {')
            tcl_lines.append(f"        set cells_X{xz}_B{b} [concat $cells_X{xz}_B{b} $c]")
            tcl_lines.append('    }')
            tcl_lines.append('}')
            tcl_lines.append(f"puts \"GRID PBLOCK DEBUG: {pb} cells = [llength $cells_X{xz}_B{b}]\"")
            tcl_lines.append(f"if {{[llength $cells_X{xz}_B{b}] > 0}} {{ add_cells_to_pblock [get_pblocks {pb}] $cells_X{xz}_B{b} }}")

    # Totals
    for xz in x_ranges:
        expr_terms = " + ".join([f"[llength $cells_X{xz}_B{b}]" for b in band_ranges])
        tcl_lines.append(f"set total_X{xz} [expr {{{expr_terms}}}]")

    tcl_lines.append("set total_LEFT $total_X0")
    tcl_lines.append("set total_MIDDLE [expr {$total_X1 + $total_X2}]")
    tcl_lines.append("set total_RIGHT $total_X3")
    tcl_lines.append("set total_region_cells [expr {$total_LEFT + $total_MIDDLE + $total_RIGHT}]")

    tcl_lines.append('set fp [open "pblock_status.txt" "w"]')
    tcl_lines.append('puts $fp "PBLOCK_CELL_COUNT: $total_region_cells"')
    tcl_lines.append('puts $fp "PBLOCK_LEFT_CELL_COUNT: $total_LEFT"')
    tcl_lines.append('puts $fp "PBLOCK_MIDDLE_CELL_COUNT: $total_MIDDLE"')
    tcl_lines.append('puts $fp "PBLOCK_RIGHT_CELL_COUNT: $total_RIGHT"')
    for xz in x_ranges:
        tcl_lines.append(f'puts $fp "PBLOCK_X{xz}_CELL_COUNT: $total_X{xz}"')
    for xz in x_ranges:
        for b in band_ranges:
            tcl_lines.append(f'puts $fp "PBLOCK_X{xz}_B{b}_CELL_COUNT: [llength $cells_X{xz}_B{b}]"')
    tcl_lines.append(f'puts $fp "PBLOCK_HEIGHT: {pblock_height}"')
    tcl_lines.append(f'puts $fp "PBLOCK_TOTAL_AREA: {pblock_area}"')
    tcl_lines.append(f'puts $fp "PBLOCK_EFFECTIVE_CELL_AREA: {effective_cell_area}"')
    tcl_lines.append(f'puts $fp "ESTIMATED_DENSITY: {round(estimated_density, 4)}"')
    tcl_lines.append('puts $fp "TOTAL_CELL_COUNT: [llength [get_cells -hierarchical -quiet]]"')
    tcl_lines.append('close $fp')
    tcl_lines.append('puts "GRID PBLOCK DEBUG: TOTAL REGION CELLS = $total_region_cells"')
    tcl_lines.append('puts "============================================================"')

    with open("apply_pblock_after_synth.tcl", "w") as f:
        f.write("\n".join(tcl_lines) + "\n")

    x_centers = {xz: (x_min + x_max) / 2.0 for xz, (x_min, x_max) in x_ranges.items()}
    band_y_centers = {b: (y_min + y_max) / 2.0 for b, (y_min, y_max) in band_ranges.items()}
    band_heights = {b: (y_max - y_min + 1) for b, (y_min, y_max) in band_ranges.items()}

    left_width = x_ranges[0][1] - x_ranges[0][0] + 1
    middle_width = (x_ranges[1][1] - x_ranges[1][0] + 1) + (x_ranges[2][1] - x_ranges[2][0] + 1)
    right_width = x_ranges[3][1] - x_ranges[3][0] + 1

    return {
        "pblock_width": total_span_width,
        "pblock_height": pblock_height,
        "pblock_area": pblock_area,
        "estimated_density": round(estimated_density, 4),
        "left_nodes": len(left_nodes),
        "middle_nodes": len(middle_nodes),
        "right_nodes": len(right_nodes),
        "left_width": left_width,
        "middle_width": middle_width,
        "right_width": right_width,
        "left_area": left_width * pblock_height,
        "middle_area": middle_width * pblock_height,
        "right_area": right_width * pblock_height,
        "left_x_min": x_ranges[0][0],
        "left_x_max": x_ranges[0][1],
        "middle_x_min": x_ranges[1][0],
        "middle_x_max": x_ranges[2][1],
        "right_x_min": x_ranges[3][0],
        "right_x_max": x_ranges[3][1],
        "left_x_center": x_centers[0],
        "middle_x_center": (x_centers[1] + x_centers[2]) / 2.0,
        "right_x_center": x_centers[3],
        "num_y_bands": len(band_ranges),
        "band_y_centers": band_y_centers,
        "band_heights": band_heights,
    }


# ------------------------------------------------------------
# Graph/topology features
# ------------------------------------------------------------

def _safe_mean(values, default=0.0):
    return float(sum(values) / len(values)) if values else default


def _safe_median(values, default=0.0):
    return float(statistics.median(values)) if values else default


def _percentile(values, percentile, default=0.0):
    if not values:
        return default
    values = sorted(values)
    if len(values) == 1:
        return float(values[0])
    k = (len(values) - 1) * (percentile / 100.0)
    f = math.floor(k)
    c = math.ceil(k)
    if f == c:
        return float(values[int(k)])
    return float(values[f] * (c - k) + values[c] * (k - f))


def extract_graph_features(G):
    indegrees = [d for _, d in G.in_degree()]
    outdegrees = [d for _, d in G.out_degree()]
    layers = nx.get_node_attributes(G, "layer")

    edge_spans = [
        layers[v] - layers[u]
        for u, v in G.edges()
        if u in layers and v in layers
    ]

    return {
        "actual_nodes": G.number_of_nodes(),
        "actual_edges": G.number_of_edges(),
        "actual_inputs": sum(1 for d in indegrees if d == 0),
        "actual_outputs": sum(1 for d in outdegrees if d == 0),
        "avg_fanin": round(_safe_mean(indegrees), 4),
        "max_fanin": max(indegrees) if indegrees else 0,
        "avg_fanout": round(_safe_mean(outdegrees), 4),
        "max_fanout": max(outdegrees) if outdegrees else 0,
        "num_hubs_gt_20": sum(1 for d in outdegrees if d > 20),
        "num_hubs_gt_50": sum(1 for d in outdegrees if d > 50),
        "num_hubs_gt_100": sum(1 for d in outdegrees if d > 100),
        "actual_longest_path": nx.dag_longest_path_length(G),
        "avg_edge_span": round(_safe_mean(edge_spans), 4),
        "max_edge_span": max(edge_spans) if edge_spans else 0,
    }


def estimate_rent_exponent(G):
    """
    Approximate Rent exponent using region, stage, and prefix-stage partitions.

    For each partition:
        N = cells inside partition
        T = edges crossing partition boundary
    Fit log(T) = log(k) + p log(N), where p is the Rent-like exponent.
    """

    def boundary_edges(node_set):
        node_set = set(node_set)
        return sum(1 for u, v in G.edges() if (u in node_set) != (v in node_set))

    samples = []

    for region in ["LEFT", "MIDDLE", "RIGHT"]:
        nodes = [n for n in G.nodes() if G.nodes[n].get("region") == region]
        if 10 < len(nodes) < G.number_of_nodes():
            T = boundary_edges(nodes)
            if T > 0:
                samples.append((len(nodes), T))

    stages = sorted(set(G.nodes[n].get("stage", G.nodes[n].get("layer", 0)) for n in G.nodes()))

    for s in stages:
        nodes = [n for n in G.nodes() if G.nodes[n].get("stage", G.nodes[n].get("layer", 0)) == s]
        if 10 < len(nodes) < G.number_of_nodes():
            T = boundary_edges(nodes)
            if T > 0:
                samples.append((len(nodes), T))

    for s in stages[1:-1]:
        nodes = [n for n in G.nodes() if G.nodes[n].get("stage", G.nodes[n].get("layer", 0)) <= s]
        if 10 < len(nodes) < G.number_of_nodes():
            T = boundary_edges(nodes)
            if T > 0:
                samples.append((len(nodes), T))

    if len(samples) < 2:
        return 0.0, len(samples)

    xs = [math.log(n) for n, _ in samples if n > 0]
    ys = [math.log(t) for _, t in samples if t > 0]

    if len(xs) < 2 or len(xs) != len(ys):
        return 0.0, len(samples)

    mean_x = _safe_mean(xs)
    mean_y = _safe_mean(ys)
    numerator = sum((x - mean_x) * (y - mean_y) for x, y in zip(xs, ys))
    denominator = sum((x - mean_x) ** 2 for x in xs)

    if denominator == 0:
        return 0.0, len(samples)

    return round(numerator / denominator, 4), len(samples)


def extract_routing_complexity_features(G, pblock):
    """
    Pre-Vivado routing-complexity estimates.

    These features measure whether a graph is likely to create routing pressure:
    Rent exponent, region-crossing cuts, estimated bounding boxes, pin density,
    middle-channel crossings, fanout distribution, wirelength distribution, and
    localized routing demand.
    """

    region_x = {
        "LEFT": pblock["left_x_center"],
        "MIDDLE": pblock["middle_x_center"],
        "RIGHT": pblock["right_x_center"],
    }

    region_area = {
        "LEFT": pblock["left_area"],
        "MIDDLE": pblock["middle_area"],
        "RIGHT": pblock["right_area"],
    }

    nodes_by_region = {
        "LEFT": [n for n in G.nodes() if G.nodes[n].get("region") == "LEFT"],
        "MIDDLE": [n for n in G.nodes() if G.nodes[n].get("region") == "MIDDLE"],
        "RIGHT": [n for n in G.nodes() if G.nodes[n].get("region") == "RIGHT"],
    }

    def node_region(n):
        return G.nodes[n].get("region", "UNKNOWN")

    def node_x(n):
        return region_x.get(node_region(n), pblock["middle_x_center"])

    def node_y(n):
        band = int(G.nodes[n].get("band", 0))
        return float(pblock.get("band_y_centers", {}).get(band, G.nodes[n].get("stage", G.nodes[n].get("layer", 0))))

    # ------------------------------------------------------------
    # Cut-crossing edges between regions
    # ------------------------------------------------------------
    cut_lm = cut_mr = cut_lr = cut_total = middle_channel_edges = 0
    edge_wirelengths = []

    for u, v in G.edges():
        ru, rv = node_region(u), node_region(v)
        unordered = {ru, rv}

        if ru != rv:
            cut_total += 1

        if unordered == {"LEFT", "MIDDLE"}:
            cut_lm += 1
        elif unordered == {"MIDDLE", "RIGHT"}:
            cut_mr += 1
        elif unordered == {"LEFT", "RIGHT"}:
            cut_lr += 1

        x1, x2 = node_x(u), node_x(v)
        y1, y2 = node_y(u), node_y(v)
        wl = abs(x2 - x1) + abs(y2 - y1)
        edge_wirelengths.append(wl)

        # Any edge whose x-bounding box intersects the narrow middle channel.
        if min(x1, x2) <= pblock["middle_x_max"] and max(x1, x2) >= pblock["middle_x_min"]:
            middle_channel_edges += 1

    edge_count = max(1, G.number_of_edges())

    # ------------------------------------------------------------
    # Fanout distribution
    # ------------------------------------------------------------
    fanouts = [d for _, d in G.out_degree()]

    # ------------------------------------------------------------
    # Net bounding-box estimates
    # Treat each driver node as one net with all fanout sinks.
    # ------------------------------------------------------------
    bbox_widths = []
    bbox_heights = []
    bbox_hpwl = []
    bbox_area = []

    for u in G.nodes():
        sinks = list(G.successors(u))
        if not sinks:
            continue
        xs = [node_x(u)] + [node_x(v) for v in sinks]
        ys = [node_y(u)] + [node_y(v) for v in sinks]
        width = max(xs) - min(xs)
        height = max(ys) - min(ys)
        hpwl = width + height
        area = max(1.0, width) * max(1.0, height)
        bbox_widths.append(width)
        bbox_heights.append(height)
        bbox_hpwl.append(hpwl)
        bbox_area.append(area)

    # ------------------------------------------------------------
    # Pin density per PBLOCK
    # pins = input pins + output pins around nodes in that region
    # ------------------------------------------------------------
    pin_counts = {}
    lut_densities = {}
    pin_densities = {}

    for region, nodes in nodes_by_region.items():
        pins = sum(G.in_degree(n) + G.out_degree(n) for n in nodes)
        area = max(1, region_area[region])
        pin_counts[region] = pins
        lut_densities[region] = len(nodes) / area
        pin_densities[region] = pins / area

    # ------------------------------------------------------------
    # Localized routing demand map
    # Coarse 2D grid over x columns and stage/layer bins. Each edge adds demand
    # to cells inside its estimated bounding box.
    # ------------------------------------------------------------
    max_stage = max((G.nodes[n].get("stage", G.nodes[n].get("layer", 0)) for n in G.nodes()), default=1)
    y_bins = max(1, int(pblock.get("pblock_height", int(max_stage) + 1)))
    x_bins = int(pblock["right_x_max"] + 1)
    demand = [[0 for _ in range(y_bins)] for _ in range(x_bins)]

    for u, v in G.edges():
        x1, x2 = sorted([int(round(node_x(u))), int(round(node_x(v)))])
        y1, y2 = sorted([int(round(node_y(u))), int(round(node_y(v)))])
        x1 = max(0, min(x_bins - 1, x1))
        x2 = max(0, min(x_bins - 1, x2))
        y1 = max(0, min(y_bins - 1, y1))
        y2 = max(0, min(y_bins - 1, y2))
        for x in range(x1, x2 + 1):
            for y in range(y1, y2 + 1):
                demand[x][y] += 1

    demand_values = [d for col in demand for d in col]
    max_local_demand = max(demand_values) if demand_values else 0
    avg_local_demand = _safe_mean(demand_values)
    p95_local_demand = _percentile(demand_values, 95)

    # Focus specifically on the narrow middle channel.
    middle_x_min = max(0, int(pblock["middle_x_min"]))
    middle_x_max = min(x_bins - 1, int(pblock["middle_x_max"]))
    middle_values = [demand[x][y] for x in range(middle_x_min, middle_x_max + 1) for y in range(y_bins)]
    max_middle_demand = max(middle_values) if middle_values else 0
    avg_middle_demand = _safe_mean(middle_values)
    p95_middle_demand = _percentile(middle_values, 95)

    # A single scalar score for ranking candidate circuits before Vivado.
    # It intentionally emphasizes middle-channel pressure and cross-region cuts.
    rent_p, rent_samples = estimate_rent_exponent(G)
    max_possible_wl = max(1.0, pblock["right_x_center"] - pblock["left_x_center"] + pblock.get("pblock_height", max_stage))
    avg_wl_norm = _safe_mean(edge_wirelengths) / max_possible_wl
    cut_ratio = cut_total / edge_count
    middle_cross_ratio = middle_channel_edges / edge_count
    demand_ratio = max_middle_demand / max(1.0, avg_local_demand)

    localized_routing_demand_score = (
        0.30 * cut_ratio +
        0.25 * middle_cross_ratio +
        0.20 * min(1.0, avg_wl_norm) +
        0.15 * min(1.0, demand_ratio / 10.0) +
        0.10 * max(0.0, min(1.0, rent_p))
    )

    return {
        # Rent / partition complexity
        "rent_exponent_est": round(rent_p, 4),
        "rent_sample_count": rent_samples,

        # Region cut crossings
        "cut_edges_left_middle": cut_lm,
        "cut_edges_middle_right": cut_mr,
        "cut_edges_left_right": cut_lr,
        "total_cross_region_edges": cut_total,
        "cross_region_edge_ratio": round(cut_ratio, 6),

        # Middle channel
        "middle_channel_crossing_edges": middle_channel_edges,
        "middle_channel_crossing_ratio": round(middle_cross_ratio, 6),

        # Net bounding boxes
        "avg_net_bbox_width": round(_safe_mean(bbox_widths), 4),
        "max_net_bbox_width": round(max(bbox_widths) if bbox_widths else 0, 4),
        "avg_net_bbox_height": round(_safe_mean(bbox_heights), 4),
        "max_net_bbox_height": round(max(bbox_heights) if bbox_heights else 0, 4),
        "avg_net_bbox_hpwl": round(_safe_mean(bbox_hpwl), 4),
        "max_net_bbox_hpwl": round(max(bbox_hpwl) if bbox_hpwl else 0, 4),
        "avg_net_bbox_area": round(_safe_mean(bbox_area), 4),
        "max_net_bbox_area": round(max(bbox_area) if bbox_area else 0, 4),

        # Pin density per PBLOCK
        "left_pin_count": pin_counts["LEFT"],
        "middle_pin_count": pin_counts["MIDDLE"],
        "right_pin_count": pin_counts["RIGHT"],
        "left_pin_density": round(pin_densities["LEFT"], 6),
        "middle_pin_density": round(pin_densities["MIDDLE"], 6),
        "right_pin_density": round(pin_densities["RIGHT"], 6),
        "left_lut_density_est": round(lut_densities["LEFT"], 6),
        "middle_lut_density_est": round(lut_densities["MIDDLE"], 6),
        "right_lut_density_est": round(lut_densities["RIGHT"], 6),

        # Fanout distribution
        "fanout_mean": round(_safe_mean(fanouts), 4),
        "fanout_median": round(_safe_median(fanouts), 4),
        "fanout_p90": round(_percentile(fanouts, 90), 4),
        "fanout_p95": round(_percentile(fanouts, 95), 4),
        "fanout_max": max(fanouts) if fanouts else 0,
        "fanout_std": round(statistics.pstdev(fanouts), 4) if fanouts else 0,

        # Wirelength distribution estimate
        "wirelength_mean_est": round(_safe_mean(edge_wirelengths), 4),
        "wirelength_median_est": round(_safe_median(edge_wirelengths), 4),
        "wirelength_p90_est": round(_percentile(edge_wirelengths, 90), 4),
        "wirelength_p95_est": round(_percentile(edge_wirelengths, 95), 4),
        "wirelength_max_est": round(max(edge_wirelengths) if edge_wirelengths else 0, 4),

        # Localized routing demand score/map summaries
        "avg_local_routing_demand": round(avg_local_demand, 4),
        "max_local_routing_demand": round(max_local_demand, 4),
        "p95_local_routing_demand": round(p95_local_demand, 4),
        "avg_middle_routing_demand": round(avg_middle_demand, 4),
        "max_middle_routing_demand": round(max_middle_demand, 4),
        "p95_middle_routing_demand": round(p95_middle_demand, 4),
        "localized_routing_demand_score": round(localized_routing_demand_score, 6),
    }


# ------------------------------------------------------------
# Vivado report parsing
# ------------------------------------------------------------

def read_text_file(path):
    if not os.path.exists(path):
        return ""
    with open(path, "r", errors="ignore") as f:
        return f.read()


def first_int(pattern, text, default=0, flags=re.IGNORECASE):
    match = re.search(pattern, text, flags)
    if not match:
        return default
    return int(match.group(1).replace(",", ""))


def _extract_congestion_levels_from_text(text, source_name=""):
    """Extract congestion levels from either congestion_report.txt or vivado_run.log."""
    levels = []
    debug_lines = []

    for line in text.splitlines():
        lower = line.lower()
        if (
            "congestion" in lower
            or "level" in lower
            or ("dir" in lower and "area" in lower)
            or re.search(r"\|\s*[3-8]\s*\|", line)
            or re.match(r"^\s*[3-8]\s+", line)
        ):
            debug_lines.append(f"[{source_name}] {line}")

        if "no congestion windows" in lower or "above level" in lower:
            continue

        # report_design_analysis table style: | North | Short | 5 | ...
        for m in re.findall(r"\|\s*([3-8])\s*\|", line):
            levels.append(int(m))

        # Text style: Level 5 / Level: 5 / Level = 5
        for m in re.findall(r"\bLevel\s*[:=]?\s*([3-8])\b", line, flags=re.IGNORECASE):
            levels.append(int(m))

        # Router log style: Effective congestion level: 5
        for m in re.findall(r"\bEffective\s+congestion\s+level\s*[:=]?\s*([3-8])\b", line, flags=re.IGNORECASE):
            levels.append(int(m))

        # Router log style: Congested clusters found at Level 4
        for m in re.findall(r"\bCongested\s+clusters\s+found\s+at\s+Level\s*([3-8])\b", line, flags=re.IGNORECASE):
            levels.append(int(m))

        # General style: Congestion Level: 5 / congestion_level 5
        for m in re.findall(r"\bcongestion[_\s-]*level\s*[:=]?\s*([3-8])\b", line, flags=re.IGNORECASE):
            levels.append(int(m))

        # Router log area style: North Dir 64x64 Area -> Level 6 by AMD mapping.
        # AMD mapping used in UG949: 8x8/16x16 -> 3/4, 32x32 -> 5, 64x64 -> 6, 128x128/256x256 -> 7/8.
        m = re.search(r"\b(8|16|32|64|128|256)x\1\s+Area\b", line, flags=re.IGNORECASE)
        if m:
            size = int(m.group(1))
            if size >= 256:
                levels.append(8)
            elif size >= 128:
                levels.append(7)
            elif size >= 64:
                levels.append(6)
            elif size >= 32:
                levels.append(5)
            elif size >= 16:
                levels.append(4)
            elif size >= 8:
                levels.append(3)

    return levels, debug_lines


def parse_vivado_reports():
    """Parses Vivado reports into stable raw label columns.

    Important update:
    If report_design_analysis crashes after routing, congestion_report.txt may be missing.
    In that case this parser falls back to vivado_run.log and extracts lines such as:
      - Effective congestion level: 5
      - Congested clusters found at Level 4
      - North Dir 64x64 Area ...
    """
    congestion_text = read_text_file("congestion_report.txt")
    vivado_log_text = read_text_file("vivado_run.log")

    congestion_report_exists = int(os.path.exists("congestion_report.txt"))
    congestion_report_size = os.path.getsize("congestion_report.txt") if congestion_report_exists else 0

    route_text = read_text_file("route_status.txt")
    route_exit_text = read_text_file("route_exit_status.txt")
    util_text = read_text_file("utilization_report.txt")
    pblock_text = read_text_file("pblock_status.txt")

    unrouted_nets = first_int(r"Unrouted\s+Nets\s*:\s*([0-9,]+)", route_text, default=0)

    route_failed = int(
        unrouted_nets > 0
        or "ROUTE_DESIGN_FAILED" in route_exit_text
        or "Routing failed" in route_text
        or "route_design failed" in route_exit_text.lower()
    )

    no_high_congestion = int("No congestion windows" in congestion_text)

    levels_report, debug_report = _extract_congestion_levels_from_text(congestion_text, "congestion_report")
    levels_log, debug_log = _extract_congestion_levels_from_text(vivado_log_text, "vivado_run_log")

    reported_levels = []
    if not no_high_congestion:
        reported_levels.extend(levels_report)
    reported_levels.extend(levels_log)

    # Fallback: if report exists and is non-empty, but no level was parsed, mark at least level 3.
    if not reported_levels:
        if congestion_report_exists and congestion_report_size > 2500 and not no_high_congestion:
            reported_levels.append(3)

    with open("congestion_parser_debug.txt", "w", errors="ignore") as f:
        f.write("\n".join(debug_report + debug_log))

    reported_levels = sorted(set(reported_levels))
    max_reported_congestion_level = max(reported_levels) if reported_levels else 0

    implementation_status = "OK"
    if "SYNTH_DESIGN_FAILED" in route_exit_text:
        implementation_status = "SYNTH_FAILED"
    elif "READ_XDC_FAILED" in route_exit_text:
        implementation_status = "XDC_FAILED"
    elif "PLACE_DESIGN_FAILED" in route_exit_text:
        implementation_status = "PLACE_FAILED"
    elif "ROUTE_DESIGN_FAILED" in route_exit_text:
        implementation_status = "ROUTE_FAILED"

    route_failed = int(route_failed or implementation_status in {"SYNTH_FAILED", "XDC_FAILED", "PLACE_FAILED", "ROUTE_FAILED"})

    if route_failed:
        congestion_class = 8
    elif no_high_congestion and max_reported_congestion_level == 0:
        congestion_class = 0
    elif max_reported_congestion_level > 0:
        congestion_class = max_reported_congestion_level
    else:
        congestion_class = -1

    used_slice_luts = first_int(r"\|\s*Slice LUTs\s*\|\s*([0-9,]+)\s*\|", util_text, default=0)
    used_slices = first_int(r"\|\s*Slice\s*\|\s*([0-9,]+)\s*\|", util_text, default=0)
    pblock_cell_count = first_int(r"PBLOCK_CELL_COUNT\s*:\s*([0-9,]+)", pblock_text, default=0)
    pblock_left_cell_count = first_int(r"PBLOCK_LEFT_CELL_COUNT\s*:\s*([0-9,]+)", pblock_text, default=0)
    pblock_middle_cell_count = first_int(r"PBLOCK_MIDDLE_CELL_COUNT\s*:\s*([0-9,]+)", pblock_text, default=0)
    pblock_right_cell_count = first_int(r"PBLOCK_RIGHT_CELL_COUNT\s*:\s*([0-9,]+)", pblock_text, default=0)

    return {
        "implementation_status": implementation_status,
        "route_failed": route_failed,
        "unrouted_nets": unrouted_nets,
        "max_reported_congestion_level": max_reported_congestion_level,
        "no_high_congestion": no_high_congestion,
        "congestion_class": congestion_class,
        "used_slice_luts": used_slice_luts,
        "used_slices": used_slices,
        "pblock_cell_count": pblock_cell_count,
        "pblock_left_cell_count": pblock_left_cell_count,
        "pblock_middle_cell_count": pblock_middle_cell_count,
        "pblock_right_cell_count": pblock_right_cell_count,
        "congestion_report_exists": congestion_report_exists,
        "congestion_report_size": congestion_report_size,
    }

# ------------------------------------------------------------
# CSV schema
# ------------------------------------------------------------

def routing_feature_keys():
    return [
        "rent_exponent_est",
        "rent_sample_count",
        "cut_edges_left_middle",
        "cut_edges_middle_right",
        "cut_edges_left_right",
        "total_cross_region_edges",
        "cross_region_edge_ratio",
        "middle_channel_crossing_edges",
        "middle_channel_crossing_ratio",
        "avg_net_bbox_width",
        "max_net_bbox_width",
        "avg_net_bbox_height",
        "max_net_bbox_height",
        "avg_net_bbox_hpwl",
        "max_net_bbox_hpwl",
        "avg_net_bbox_area",
        "max_net_bbox_area",
        "left_pin_count",
        "middle_pin_count",
        "right_pin_count",
        "left_pin_density",
        "middle_pin_density",
        "right_pin_density",
        "left_lut_density_est",
        "middle_lut_density_est",
        "right_lut_density_est",
        "fanout_mean",
        "fanout_median",
        "fanout_p90",
        "fanout_p95",
        "fanout_max",
        "fanout_std",
        "wirelength_mean_est",
        "wirelength_median_est",
        "wirelength_p90_est",
        "wirelength_p95_est",
        "wirelength_max_est",
        "avg_local_routing_demand",
        "max_local_routing_demand",
        "p95_local_routing_demand",
        "avg_middle_routing_demand",
        "max_middle_routing_demand",
        "p95_middle_routing_demand",
        "localized_routing_demand_score",
    ]


def csv_header():
    return [
        "Circuit_ID",
        "Circuit_Seed",
        "Generation_Mode",
        "Target_Gates",
        "Target_Fanin",
        "Max_Fanout_Limit",
        "Target_Depth",
        "Hub_Probability",
        "Hub_Fanout_Min",
        "Hub_Fanout_Max",
        "Long_Edge_Probability",
        "Cross_Region_Fraction",
        "Target_Pblock_Density",
        "Pblock_Width",
        "Pblock_Height",
        "Pblock_Area",
        "Estimated_Density",
        "Pblock_Left_Nodes",
        "Pblock_Middle_Nodes",
        "Pblock_Right_Nodes",
        "Actual_Nodes",
        "Actual_Edges",
        "Actual_Inputs",
        "Actual_Outputs",
        "Avg_Fanin",
        "Max_Fanin",
        "Avg_Fanout",
        "Max_Fanout",
        "Num_Hubs_GT_20",
        "Num_Hubs_GT_50",
        "Num_Hubs_GT_100",
        "Actual_Longest_Path",
        "Avg_Edge_Span",
        "Max_Edge_Span",
        *routing_feature_keys(),
        "Elapsed_Time_s",
        "Implementation_Status",
        "Pblock_Cell_Count",
        "Pblock_Left_Cell_Count",
        "Pblock_Middle_Cell_Count",
        "Pblock_Right_Cell_Count",
        "Route_Failed",
        "Unrouted_Nets",
        "Max_Reported_Congestion_Level",
        "No_High_Congestion",
        "Used_Slice_LUTs",
        "Used_Slices",
        "Congestion_Report_Exists",
        "Congestion_Report_Size",
        "Congestion_Class",
    ]


# ------------------------------------------------------------
# Main loop
# ------------------------------------------------------------

# ------------------------------------------------------------
# Main loop
# ------------------------------------------------------------

def _choose_generation_mode():
    """Choose which dataset band to sample from."""
    if random.random() < LEVEL6_TEST_RATIO:
        return "LEVEL6_TEST_OK"
    return "LEVEL6_TEST_BOUNDARY"


def _config_for_mode(mode):
    if mode == "LEVEL6_TEST_BOUNDARY":
        return LEVEL6_TEST_CONFIG
    return LEVEL6_TEST_CONFIG


def _sample_parameters(mode):
    cfg = _config_for_mode(mode)

    gates = random.randint(*cfg["GATE_RANGE"])
    target_fanin = random.randint(*cfg["TARGET_FANIN_RANGE"])
    max_fanout = random.randint(*cfg["MAX_FANOUT_RANGE"])
    depth = random.randint(*cfg["DEPTH_RANGE"])
    hub_probability = round(random.uniform(*cfg["HUB_PROB_RANGE"]), 4)
    hub_fanout_min = random.randint(*cfg["HUB_FANOUT_MIN_RANGE"])
    hub_fanout_max = random.randint(
        max(hub_fanout_min + 1, cfg["HUB_FANOUT_MAX_RANGE"][0]),
        cfg["HUB_FANOUT_MAX_RANGE"][1],
    )
    long_edge_probability = round(random.uniform(*cfg["LONG_EDGE_PROB_RANGE"]), 4)
    cross_region_fraction = round(random.uniform(*cfg["CROSS_REGION_FRACTION_RANGE"]), 4)
    target_density = random.choice(cfg["PBLOCK_DENSITY_CHOICES"])

    return {
        "gates": gates,
        "target_fanin": target_fanin,
        "max_fanout": max_fanout,
        "depth": depth,
        "hub_probability": hub_probability,
        "hub_fanout_min": hub_fanout_min,
        "hub_fanout_max": hub_fanout_max,
        "long_edge_probability": long_edge_probability,
        "cross_region_fraction": cross_region_fraction,
        "target_density": target_density,
    }


def _candidate_is_acceptable(graph, routing, mode):
    """Return (accepted, reason) before launching Vivado."""
    if not ENABLE_PREFILTER:
        return True, "prefilter disabled"

    cfg = _config_for_mode(mode)
    edge_range = cfg["EDGE_TARGET_RANGE"]
    demand_range = cfg["MAX_MIDDLE_DEMAND_RANGE"]

    edges = graph["actual_edges"]
    max_mid = routing["max_middle_routing_demand"]

    if edges < edge_range[0]:
        return False, f"too soft for {mode}: edges={edges} < {edge_range[0]}"
    if edges > edge_range[1]:
        return False, f"too hard for {mode}: edges={edges} > {edge_range[1]}"

    if max_mid < demand_range[0]:
        return False, f"too soft for {mode}: max_mid_demand={max_mid} < {demand_range[0]}"
    if max_mid > demand_range[1]:
        return False, f"too hard for {mode}: max_mid_demand={max_mid} > {demand_range[1]}"

    return True, f"accepted for {mode}: edges={edges}, max_mid_demand={max_mid}"


def _run_vivado_batch(cmd_string, log_path="vivado_run.log"):
    """
    Run Vivado in batch mode without a Python-side timeout.

    This is preferred for final golden dataset generation because a circuit
    that finishes after many hours is still a valid Vivado-labelled sample.

    Returns: returncode, timed_out
    timed_out is always False in this no-timeout version.
    """
    with open(log_path, "w", errors="ignore") as log_file:
        proc = subprocess.Popen(
            cmd_string,
            shell=True,
            stdout=log_file,
            stderr=subprocess.STDOUT,
            text=True,
        )
        returncode = proc.wait()

    return returncode, False


def main():
    print("Starting FPGA congestion dataset generation...")
    print(f"[*] Level-6 test mode: BATCH_SIZE={BATCH_SIZE}, prefilter={ENABLE_PREFILTER}")
    print(f"[*] Output CSV: {CSV_FILENAME}")
    print(f"[*] LEVEL6_TEST ratio: {LEVEL6_TEST_RATIO}, Vivado timeout: disabled (final golden dataset mode)")
    print(f"[*] LEVEL6_TEST target edges: {LEVEL6_TEST_CONFIG['EDGE_TARGET_RANGE']}, target max_mid_demand: {LEVEL6_TEST_CONFIG['MAX_MIDDLE_DEMAND_RANGE']}")
    print(f"[*] LEVEL6_TEST  target edges: {LEVEL6_TEST_CONFIG['EDGE_TARGET_RANGE']}, target max_mid_demand: {LEVEL6_TEST_CONFIG['MAX_MIDDLE_DEMAND_RANGE']}")
    print("[*] Vivado command uses batch mode: vivado.bat -mode batch -source run_headless.tcl")

    file_exists = os.path.isfile(CSV_FILENAME)
    start_index = 1
    if file_exists:
        with open(CSV_FILENAME, "r") as f:
            lines = f.readlines()
            if len(lines) > 1:
                start_index = len(lines)

    with open(CSV_FILENAME, mode="a", newline="") as csv_file:
        writer = csv.writer(csv_file)
        if not file_exists:
            writer.writerow(csv_header())

        circuit_id = start_index
        while circuit_id <= BATCH_SIZE:
            print("\n========================================")
            print(f"[*] Processing Circuit {circuit_id} / {BATCH_SIZE}")

            accepted = False
            attempts = 0

            # Choose a target band once per circuit row.
            generation_mode = _choose_generation_mode()
            print(f"[*] Generation mode: {generation_mode}")

            while not accepted and attempts < MAX_PREFILTER_ATTEMPTS:
                attempts += 1

                if FIXED_CIRCUIT_SEED is not None:
                    circuit_seed = int(FIXED_CIRCUIT_SEED)
                else:
                    circuit_seed = random.randint(1, 2_147_483_647)

                random.seed(circuit_seed)
                params = _sample_parameters(generation_mode)

                print(f"[*] Candidate attempt {attempts}/{MAX_PREFILTER_ATTEMPTS} | seed={circuit_seed}")
                print(
                    f"[*] Params: gates={params['gates']}, fanin={params['target_fanin']}, "
                    f"max_fanout={params['max_fanout']}, depth={params['depth']}, "
                    f"hub_prob={params['hub_probability']}, long_edge_prob={params['long_edge_probability']}, "
                    f"density={params['target_density']}, cross_region={params['cross_region_fraction']}"
                )

                circuit_graph = generate_adversarial_graph(
                    params["gates"],
                    params["max_fanout"],
                    params["depth"],
                    target_fanin=params["target_fanin"],
                    hub_probability=params["hub_probability"],
                    hub_fanout_min=params["hub_fanout_min"],
                    hub_fanout_max=params["hub_fanout_max"],
                    long_edge_probability=params["long_edge_probability"],
                    cross_region_fraction=params["cross_region_fraction"],
                    middle_blocker_fraction=0.20,
                    num_y_bands=2,
                )

                pblock = generate_pblock_constraint(circuit_graph, params["target_density"])
                graph = extract_graph_features(circuit_graph)
                routing = extract_routing_complexity_features(circuit_graph, pblock)

                print(
                    f"[*] Pre-Vivado complexity: Rent={routing['rent_exponent_est']} | "
                    f"edges={graph['actual_edges']} | "
                    f"middle_cross={routing['middle_channel_crossing_edges']} | "
                    f"max_mid_demand={routing['max_middle_routing_demand']} | "
                    f"score={routing['localized_routing_demand_score']}"
                )

                accepted, reason = _candidate_is_acceptable(graph, routing, generation_mode)
                if not accepted:
                    print(f"[SKIP] {reason}")
                    continue

                print(f"[ACCEPT] {reason}")

            if not accepted:
                print("[!] Could not find an acceptable candidate after prefilter attempts.")
                print("[!] Skipping this circuit ID instead of running an uncontrolled candidate.")
                continue

            emit_xilinx_verilog(circuit_graph, "adversarial_5k_test.v")
            emit_wrapper_verilog(circuit_graph, "test_circuit_wrapper.v")

            print("[*] Running Vivado synthesis, placement, routing, and reports...")
            start_time = time.time()
            cmd_string = f'"{VIVADO_PATH}" -mode batch -source run_headless.tcl'

            returncode, _ = _run_vivado_batch(cmd_string)
            elapsed = round(time.time() - start_time, 2)

            if returncode != 0:
                print("[!] Vivado process returned non-zero code. Check vivado_run.log for details.")

            vivado = parse_vivado_reports()
            pblock_cells = vivado.get("pblock_cell_count", -1)

            print(
                f"[*] Finished in {elapsed}s | "
                f"mode={generation_mode} | "
                f"class={vivado['congestion_class']} | "
                f"route_failed={vivado['route_failed']} | "
                f"unrouted={vivado['unrouted_nets']} | "
                f"max_level={vivado['max_reported_congestion_level']} | "
                f"pblock_cells={pblock_cells} | "
                f"status={vivado['implementation_status']} | "
                f"cong_report_exists={vivado['congestion_report_exists']} | "
                f"cong_report_size={vivado['congestion_report_size']}"
            )

            if pblock_cells == 0:
                print("[!] WARNING: PBLOCK_CELL_COUNT is 0. PBLOCK may not be constraining the DUT cells.")
            elif pblock_cells == -1:
                print("[!] WARNING: Could not parse PBLOCK_CELL_COUNT from pblock_status.txt.")
            else:
                print(f"[*] PBLOCK is active. Cells constrained inside PBLOCK: {pblock_cells}")

            row = [
                circuit_id,
                circuit_seed,
                generation_mode,
                params["gates"],
                params["target_fanin"],
                params["max_fanout"],
                params["depth"],
                params["hub_probability"],
                params["hub_fanout_min"],
                params["hub_fanout_max"],
                params["long_edge_probability"],
                params["cross_region_fraction"],
                params["target_density"],
                pblock["pblock_width"],
                pblock["pblock_height"],
                pblock["pblock_area"],
                pblock["estimated_density"],
                pblock["left_nodes"],
                pblock["middle_nodes"],
                pblock["right_nodes"],
                graph["actual_nodes"],
                graph["actual_edges"],
                graph["actual_inputs"],
                graph["actual_outputs"],
                graph["avg_fanin"],
                graph["max_fanin"],
                graph["avg_fanout"],
                graph["max_fanout"],
                graph["num_hubs_gt_20"],
                graph["num_hubs_gt_50"],
                graph["num_hubs_gt_100"],
                graph["actual_longest_path"],
                graph["avg_edge_span"],
                graph["max_edge_span"],
            ]

            row.extend(routing[k] for k in routing_feature_keys())

            row.extend([
                elapsed,
                vivado["implementation_status"],
                vivado["pblock_cell_count"],
                vivado["pblock_left_cell_count"],
                vivado["pblock_middle_cell_count"],
                vivado["pblock_right_cell_count"],
                vivado["route_failed"],
                vivado["unrouted_nets"],
                vivado["max_reported_congestion_level"],
                vivado["no_high_congestion"],
                vivado["used_slice_luts"],
                vivado["used_slices"],
                vivado["congestion_report_exists"],
                vivado["congestion_report_size"],
                vivado["congestion_class"],
            ])

            writer.writerow(row)
            csv_file.flush()
            circuit_id += 1

    print("\nDataset generation complete:", CSV_FILENAME)


if __name__ == "__main__":
    main()
