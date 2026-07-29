import networkx as nx
import random
import os


def generate_adversarial_graph(
    num_nodes,
    max_fan_out,
    max_depth,
    target_fanin=5,
    hub_probability=0.16,
    hub_fanout_min=120,
    hub_fanout_max=520,
    long_edge_probability=0.88,
    cross_region_fraction=0.90,
    middle_blocker_fraction=0.0,
    num_y_bands=4,
):
    """
    Level-6 grid/ribbon generator.

    Key idea:
    Level 5 was easy because we could create one strong local 32x32 hotspot.
    Level 6 needs the congestion to occupy a larger 64x64-style window.

    This generator therefore avoids one narrow middle bottleneck. Instead it:
      - splits the 64x64 physical test region into a 4 x 4 grid,
      - moves logic diagonally through all grid cells,
      - adds moderate long diagonal bridge nets across the full window,
      - distributes hubs across many zones instead of one single corridor.

    The objective is a large-area routing-demand field, not a tiny local jam.
    """

    print(
        f"[*] Generating {num_nodes}-node LEVEL-6 GRID graph "
        f"(target_fanin={target_fanin}, max_fan_out={max_fan_out}, "
        f"hub_prob={hub_probability:.3f}, cross_region={cross_region_fraction:.3f})..."
    )

    G = nx.DiGraph()
    G.add_nodes_from(range(num_nodes))

    num_x_zones = 4
    num_y_bands = 4

    # 16 stages maps naturally to a 4x4 grid.
    num_stages = max(16, min(20, max_depth // 8))
    stage_nodes = []
    base_width = num_nodes // num_stages
    remainder = num_nodes % num_stages

    idx = 0
    for s in range(num_stages):
        width = base_width + (1 if s < remainder else 0)
        nodes = list(range(idx, idx + width))
        idx += width
        stage_nodes.append(nodes)

    # Diagonal/snake walk through the 4x4 grid. This intentionally spreads
    # dependencies across the whole 64x64 window.
    grid_sequence = [
        (0, 0), (1, 1), (2, 2), (3, 3),
        (0, 1), (1, 2), (2, 3), (3, 0),
        (0, 2), (1, 3), (2, 0), (3, 1),
        (0, 3), (1, 0), (2, 1), (3, 2),
        (0, 0), (3, 1), (1, 2), (2, 3),
    ]

    layers = {}
    regions = {}
    bands = {}
    xzones = {}

    def region_from_xzone(xz):
        if xz == 0:
            return "LEFT"
        if xz == 3:
            return "RIGHT"
        return "MIDDLE"

    for s, nodes in enumerate(stage_nodes):
        xz, band = grid_sequence[s % len(grid_sequence)]
        for n in nodes:
            G.nodes[n]["stage"] = s
            G.nodes[n]["layer"] = s
            G.nodes[n]["xzone"] = xz
            G.nodes[n]["band"] = band
            G.nodes[n]["region"] = region_from_xzone(xz)
            G.nodes[n]["kind"] = "GRID"
            layers[n] = s
            regions[n] = G.nodes[n]["region"]
            bands[n] = band
            xzones[n] = xz

    nx.set_node_attributes(G, layers, "layer")
    nx.set_node_attributes(G, regions, "region")
    nx.set_node_attributes(G, bands, "band")
    nx.set_node_attributes(G, xzones, "xzone")

    def add_edge_if_legal(u, v):
        if u == v:
            return False
        if G.nodes[u]["stage"] >= G.nodes[v]["stage"]:
            return False
        if G.in_degree(v) >= 6:
            return False
        if G.has_edge(u, v):
            return False
        G.add_edge(u, v)
        return True

    def manhattan_cell_distance(u, v):
        return abs(G.nodes[u]["xzone"] - G.nodes[v]["xzone"]) + abs(G.nodes[u]["band"] - G.nodes[v]["band"])

    def choose_sources_for(v, source_pool, count):
        if not source_pool:
            return []
        # Prefer far grid-cell sources, not local sources. This creates large-area demand.
        far = [u for u in source_pool if manhattan_cell_distance(u, v) >= 3]
        medium = [u for u in source_pool if manhattan_cell_distance(u, v) >= 2]
        pool = far if far else (medium if medium else source_pool)
        random.shuffle(pool)
        return pool[:count]

    # ------------------------------------------------------------
    # 1. Stage-to-stage / skip-stage diagonal routing
    # ------------------------------------------------------------
    for s in range(1, num_stages):
        curr = stage_nodes[s]

        # Sources from several older stages encourage large bounding boxes.
        recent_sources = []
        for back in (1, 2, 3, 4):
            if s - back >= 0:
                recent_sources.extend(stage_nodes[s - back])

        older_sources = []
        for old_s in range(0, max(0, s - 4)):
            older_sources.extend(stage_nodes[old_s])

        for v in curr:
            # Keep one input free for bridge/hub pressure.
            desired = max(3, min(5, int(target_fanin)))

            # Main deterministic far connections.
            sources = choose_sources_for(v, recent_sources, desired)
            for u in sources:
                add_edge_if_legal(u, v)

            # Long skip connection across the grid.
            if G.in_degree(v) < 6 and older_sources and random.random() < long_edge_probability:
                long_sources = choose_sources_for(v, older_sources, 8)
                if long_sources:
                    add_edge_if_legal(random.choice(long_sources), v)

            # Fill if still short.
            tries = 0
            while G.in_degree(v) < desired and recent_sources and tries < 80:
                u = random.choice(recent_sources)
                add_edge_if_legal(u, v)
                tries += 1

    # ------------------------------------------------------------
    # 2. Diagonal bridge nets between opposite half-windows
    # ------------------------------------------------------------
    bridge_sources = [n for n in G.nodes() if G.nodes[n]["stage"] < num_stages - 3]
    random.shuffle(bridge_sources)

    for u in bridge_sources:
        if random.random() > cross_region_fraction * 0.12:
            continue

        sx, sb, ss = G.nodes[u]["xzone"], G.nodes[u]["band"], G.nodes[u]["stage"]
        # Opposite side and different vertical band.
        targets = [
            v for v in G.nodes()
            if G.nodes[v]["stage"] > ss + 2
            and G.in_degree(v) < 6
            and abs(G.nodes[v]["xzone"] - sx) >= 2
            and G.nodes[v]["band"] != sb
            and not G.has_edge(u, v)
        ]
        if not targets:
            continue

        random.shuffle(targets)
        fanout_target = min(random.randint(12, 48), max_fan_out, len(targets))
        added = 0
        for v in targets:
            if added >= fanout_target:
                break
            if add_edge_if_legal(u, v):
                added += 1

    # ------------------------------------------------------------
    # 3. Moderate distributed hubs.
    #    These are intentionally less extreme than the failed Level-8 runs.
    # ------------------------------------------------------------
    hub_sources = [n for n in G.nodes() if G.nodes[n]["stage"] < num_stages - 2]
    random.shuffle(hub_sources)

    for u in hub_sources:
        if random.random() > hub_probability:
            continue

        sx, sb, ss = G.nodes[u]["xzone"], G.nodes[u]["band"], G.nodes[u]["stage"]
        possible_targets = [
            v for v in G.nodes()
            if G.nodes[v]["stage"] > ss
            and G.in_degree(v) < 6
            and not G.has_edge(u, v)
            and (
                abs(G.nodes[v]["xzone"] - sx) >= 2
                or G.nodes[v]["band"] != sb
            )
        ]
        if not possible_targets:
            continue

        random.shuffle(possible_targets)
        fanout_target = min(
            random.randint(hub_fanout_min, hub_fanout_max),
            max_fan_out,
            len(possible_targets),
        )

        added = 0
        for v in possible_targets:
            if added >= fanout_target:
                break
            if add_edge_if_legal(u, v):
                added += 1

    assert nx.is_directed_acyclic_graph(G), "FATAL: Combinational loop detected!"

    region_counts = {
        r: sum(1 for n in G.nodes() if G.nodes[n]["region"] == r)
        for r in ["LEFT", "MIDDLE", "RIGHT"]
    }
    band_counts = {b: sum(1 for n in G.nodes() if G.nodes[n].get("band") == b) for b in range(num_y_bands)}
    xzone_counts = {x: sum(1 for n in G.nodes() if G.nodes[n].get("xzone") == x) for x in range(num_x_zones)}

    print(
        f"[*] Level-6 GRID summary: stages={num_stages}, "
        f"XZones={xzone_counts}, Bands={band_counts}, Regions={region_counts}, "
        f"Edges={G.number_of_edges()}"
    )

    return G


def emit_xilinx_verilog(G, filepath):
    """
    Translates the graph into pure Xilinx LUT6 primitives.
    """
    print(f"[*] Translating graph to Xilinx Verilog: {os.path.basename(filepath)}...")

    with open(filepath, "w") as f:
        f.write("`timescale 1ns / 1ps\n\n")
        f.write("(* DONT_TOUCH = \"TRUE\" *)\n")
        f.write("module test_circuit (\n")

        inputs = [n for n in G.nodes() if G.in_degree(n) == 0]
        outputs = [n for n in G.nodes() if G.out_degree(n) == 0]

        io_ports = [f"    input wire pin_in_{n}" for n in inputs] + \
                   [f"    output wire pin_out_{n}" for n in outputs]
        f.write(",\n".join(io_ports) + "\n);\n\n")

        f.write("    // --- Internal Routing Tracks ---\n")
        for n in G.nodes():
            if n not in inputs and n not in outputs:
                f.write(f"    (* DONT_TOUCH = \"TRUE\", KEEP = \"TRUE\" *) wire net_{n};\n")
        f.write("\n")

        f.write("    // --- Xilinx LUT6 Primitives ---\n")
        for n in G.nodes():
            if n in inputs:
                continue

            incoming_edges = list(G.predecessors(n))
            num_inputs = len(incoming_edges)
            out_wire = f"pin_out_{n}" if n in outputs else f"net_{n}"

            f.write("    (* DONT_TOUCH = \"TRUE\" *) LUT6 #(\n")
            f.write("        .INIT(64'h6996966969969669)\n")
            f.write(f"    ) LUT_inst_{n} (\n")
            f.write(f"        .O({out_wire}),\n")

            for i in range(6):
                if i < num_inputs:
                    in_node = incoming_edges[i]
                    in_wire = f"pin_in_{in_node}" if in_node in inputs else f"net_{in_node}"
                    f.write(f"        .I{i}({in_wire})")
                else:
                    f.write(f"        .I{i}(1'b0)")
                f.write(",\n" if i < 5 else "\n")

            f.write("    );\n\n")

        f.write("endmodule\n")
    print(f"[*] Success! File saved to: {filepath}")


def emit_wrapper_verilog(G, filepath):
    """
    Generates a wrapper around the custom circuit.
    """
    print(f"[*] Generating Wrapper Module: {os.path.basename(filepath)}...")

    inputs = [n for n in G.nodes() if G.in_degree(n) == 0]
    outputs = [n for n in G.nodes() if G.out_degree(n) == 0]

    with open(filepath, "w") as f:
        f.write("`timescale 1ns / 1ps\n\n")
        f.write("module test_circuit_wrapper (\n")
        f.write("    input wire clk,\n")
        f.write("    output wire led_out\n")
        f.write(");\n\n")

        f.write("    (* DONT_TOUCH = \"TRUE\", KEEP = \"TRUE\" *) reg [255:0] prng = 256'hACE1_1234_DEAD_BEEF_55AA_33CC_7788_9900_F00D_CAFE_0123_4567_89AB_CDEF_1357_2468;\n")
        f.write("    always @(posedge clk) begin\n")
        f.write("        prng <= {prng[254:0], prng[255] ^ prng[251] ^ prng[203] ^ prng[127] ^ prng[63]};\n")
        f.write("    end\n\n")

        for i, n in enumerate(inputs):
            f.write(f"    wire pin_in_{n} = prng[{(i * 37) % 256}];\n")
        f.write("\n")

        for n in outputs:
            f.write(f"    wire pin_out_{n};\n")

        if outputs:
            f.write(f"    (* DONT_TOUCH = \"TRUE\", KEEP = \"TRUE\" *) wire [{len(outputs)-1}:0] all_outputs_bus;\n")
            for i, n in enumerate(outputs):
                f.write(f"    assign all_outputs_bus[{i}] = pin_out_{n};\n")
        f.write("\n")

        f.write("    (* DONT_TOUCH = \"TRUE\" *) test_circuit DUT (\n")
        port_maps = [f"        .pin_in_{n}(pin_in_{n})" for n in inputs] + \
                    [f"        .pin_out_{n}(pin_out_{n})" for n in outputs]
        f.write(",\n".join(port_maps) + "\n")
        f.write("    );\n\n")

        if outputs:
            f.write("    assign led_out = ^all_outputs_bus;\n")
        else:
            f.write("    assign led_out = 1'b0;\n")

        f.write("\nendmodule\n")
    print(f"[*] Success! Wrapper saved to: {filepath}")


if __name__ == "__main__":
    circuit_graph = generate_adversarial_graph(7800, 360, 160)
    current_folder = os.path.dirname(os.path.abspath(__file__))
    emit_xilinx_verilog(circuit_graph, os.path.join(current_folder, "adversarial_5k_test.v"))
    emit_wrapper_verilog(circuit_graph, os.path.join(current_folder, "test_circuit_wrapper.v"))
