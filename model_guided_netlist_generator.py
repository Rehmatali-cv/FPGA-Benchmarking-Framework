r"""
generate_final_inverse_forward_circuits.py

Final integrated generator using BOTH models:

    User input:
        1. Target congestion level: 3, 4, 5, or 8
        2. Number of circuits

    Internal process:
        target level
        -> inverse model proposes generator parameters
        -> temporary graph is generated
        -> pre-Vivado features are extracted
        -> forward model verifies the proposal
        -> accepted/best proposal is used
        -> final Verilog + wrapper + constraints are saved

This script does NOT run Vivado.

Final output:
    C:\Users\ALLAH IS GREAT\OneDrive\Desktop\files\Generated circuits

For each circuit, ONLY these three files are saved:

    1. adversarial_inverse_forward_circuit_XXX.v
    2. circuit_wrapper.v
    3. constraints.xdc

Required files in the same folder:
    FPGA_netlist_generator.py
    dataset_builder.py

Required trained models:
    model_outputs_inverse_training_v2/inverse_parameter_model_v2_bundle.joblib
    model_outputs_level5_aware/final_level5_aware_model_bundle.joblib
"""

import contextlib
import io
import math
import os
import random
import shutil
import tempfile
import time
from pathlib import Path

import joblib
import numpy as np
import pandas as pd

from FPGA_netlist_generator import (
    generate_adversarial_graph,
    emit_xilinx_verilog,
    emit_wrapper_verilog,
)

from dataset_builder import (
    generate_pblock_constraint,
    extract_graph_features,
    extract_routing_complexity_features,
)


# ============================================================
# Paths
# ============================================================

INVERSE_MODEL_PATH = Path("model_outputs_inverse_training_v2/inverse_parameter_model_v2_bundle.joblib")
FORWARD_MODEL_PATH = Path("model_outputs_level5_aware/final_level5_aware_model_bundle.joblib")

# User requested output folder
OUTPUT_ROOT = Path("C:/Users/ALLAH IS GREAT/OneDrive/Desktop/files/Generated circuits")

VALID_LEVELS = [3, 4, 5, 8]
RANDOM_STATE = 42

# Internal maximum attempts per requested circuit.
# This is not asked from the user.
MAX_ATTEMPTS_PER_CIRCUIT = 6

# Level-5 is a boundary class. These relaxed thresholds avoid rejecting all
# near-Level-5 boundary candidates.
LEVEL5_PMIN = 0.30
LEVEL5_MARGIN = 0.20

# For Level 5, do not use too-aggressive upper bias because it was pushing
# many candidates to Level 8.
LEVEL5_SAMPLING_MODE = "middle"   # options internally: "middle" or "soft"
JITTER_STRENGTH = 0.06

PARAMETER_COLUMNS = [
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
]

INTEGER_PARAMETER_COLUMNS = [
    "Target_Gates",
    "Target_Fanin",
    "Max_Fanout_Limit",
    "Target_Depth",
    "Hub_Fanout_Min",
    "Hub_Fanout_Max",
]

FLOAT_PARAMETER_COLUMNS = [
    "Hub_Probability",
    "Long_Edge_Probability",
    "Cross_Region_Fraction",
    "Target_Pblock_Density",
]


# ============================================================
# User input
# ============================================================

def ask_int(prompt, valid_values=None, min_value=None):
    while True:
        raw = input(prompt).strip()
        try:
            value = int(raw)
        except ValueError:
            print("[!] Please enter an integer.")
            continue

        if valid_values is not None and value not in valid_values:
            print(f"[!] Allowed values: {valid_values}")
            continue

        if min_value is not None and value < min_value:
            print(f"[!] Value must be >= {min_value}")
            continue

        return value


# ============================================================
# Utilities
# ============================================================

def clamp(x, lo, hi):
    return max(lo, min(hi, x))


def safe_float(x, default=0.0):
    try:
        if x is None:
            return default
        x = float(x)
        if math.isnan(x) or math.isinf(x):
            return default
        return x
    except Exception:
        return default


def get_class_model(bundle, level):
    class_models = bundle["class_models"]

    if level in class_models:
        return class_models[level]

    if str(level) in class_models:
        return class_models[str(level)]

    raise KeyError(f"Level {level} not found in inverse model. Available: {list(class_models.keys())}")


def repair_parameter_vector(params):
    out = dict(params)

    for col in INTEGER_PARAMETER_COLUMNS:
        out[col] = int(round(float(out[col])))

    for col in FLOAT_PARAMETER_COLUMNS:
        out[col] = round(float(out[col]), 5)

    out["Target_Gates"] = int(max(10, out["Target_Gates"]))
    out["Target_Fanin"] = int(max(2, min(6, out["Target_Fanin"])))
    out["Max_Fanout_Limit"] = int(max(1, out["Max_Fanout_Limit"]))
    out["Target_Depth"] = int(max(2, out["Target_Depth"]))

    out["Hub_Fanout_Min"] = int(max(1, out["Hub_Fanout_Min"]))
    out["Hub_Fanout_Max"] = int(max(out["Hub_Fanout_Min"] + 1, out["Hub_Fanout_Max"]))

    out["Hub_Probability"] = round(clamp(out["Hub_Probability"], 0.0, 1.0), 5)
    out["Long_Edge_Probability"] = round(clamp(out["Long_Edge_Probability"], 0.0, 1.0), 5)
    out["Cross_Region_Fraction"] = round(clamp(out["Cross_Region_Fraction"], 0.0, 1.0), 5)
    out["Target_Pblock_Density"] = round(max(0.05, out["Target_Pblock_Density"]), 5)

    return out


# ============================================================
# Model loading
# ============================================================

def load_inverse_model():
    if not INVERSE_MODEL_PATH.exists():
        raise FileNotFoundError(
            f"\nCannot find inverse model:\n"
            f"  {INVERSE_MODEL_PATH}\n\n"
            f"First run:\n"
            f"  python train_inverse_parameter_model_v2.py\n"
        )

    bundle = joblib.load(INVERSE_MODEL_PATH)

    if "class_models" not in bundle:
        raise KeyError("Inverse model bundle missing class_models.")

    return bundle


def load_forward_model():
    if not FORWARD_MODEL_PATH.exists():
        raise FileNotFoundError(
            f"\nCannot find forward model:\n"
            f"  {FORWARD_MODEL_PATH}\n\n"
            f"First train your Level-5-aware forward model.\n"
        )

    bundle = joblib.load(FORWARD_MODEL_PATH)

    if "model" not in bundle:
        raise KeyError("Forward bundle missing model.")
    if "feature_columns" not in bundle:
        raise KeyError("Forward bundle missing feature_columns.")

    model = bundle["model"]
    feature_columns = list(bundle["feature_columns"])

    if "classes_real" in bundle:
        classes_real = np.array(bundle["classes_real"], dtype=int)
    elif "label_encoder" in bundle:
        classes_real = bundle["label_encoder"].classes_.astype(int)
    elif "classes" in bundle:
        classes_real = np.array(bundle["classes"], dtype=int)
    else:
        raise KeyError("Forward bundle missing class mapping.")

    return bundle, model, feature_columns, classes_real


# ============================================================
# Inverse model proposal
# ============================================================

def score_level5_row(row, stats):
    """
    Score Level-5 row strength.

    We use middle-band Level-5 rows. Previous aggressive sampling pushed many
    candidates to Level 8, so this avoids the strongest extreme rows.
    """
    cols = [
        "Target_Gates",
        "Max_Fanout_Limit",
        "Target_Depth",
        "Hub_Probability",
        "Hub_Fanout_Max",
        "Long_Edge_Probability",
        "Cross_Region_Fraction",
        "Target_Pblock_Density",
    ]

    score = 0.0
    count = 0

    for col in cols:
        if col not in row.index or col not in stats:
            continue

        s = stats[col]
        q10, q90 = float(s["q10"]), float(s["q90"])
        if q90 <= q10:
            continue

        z = (float(row[col]) - q10) / (q90 - q10)
        z = clamp(z, 0.0, 1.0)
        score += z
        count += 1

    return score / max(1, count)


def inverse_propose_parameters(inverse_bundle, target_level, rng):
    """
    Reverse step:
        target congestion level -> proposed generator parameters
    """
    class_model = get_class_model(inverse_bundle, int(target_level))
    rows = class_model["parameter_rows"].copy()
    stats = class_model["stats"]

    # Level-5 improvement: sample middle-band rows, not extreme rows.
    if int(target_level) == 5:
        strengths = []
        for _, r in rows.iterrows():
            strengths.append(score_level5_row(r, stats))

        rows = rows.assign(_strength=np.array(strengths))

        if LEVEL5_SAMPLING_MODE == "middle":
            lo = float(rows["_strength"].quantile(0.25))
            hi = float(rows["_strength"].quantile(0.75))
        else:
            lo = float(rows["_strength"].quantile(0.15))
            hi = float(rows["_strength"].quantile(0.65))

        filtered = rows[(rows["_strength"] >= lo) & (rows["_strength"] <= hi)].copy()
        if len(filtered) >= 5:
            rows = filtered.drop(columns=["_strength"], errors="ignore")
        else:
            rows = rows.drop(columns=["_strength"], errors="ignore")

    idx = int(rng.integers(0, len(rows)))
    base = rows.iloc[idx]

    params = {}

    for col in PARAMETER_COLUMNS:
        base_value = float(base[col])
        s = stats[col]

        spread = float(s.get("iqr", 0.0))
        if spread <= 1e-9:
            spread = float(s.get("std", 0.0))
        if spread <= 1e-9:
            spread = max(1.0, abs(base_value) * 0.03)

        value = base_value + float(rng.normal(0.0, JITTER_STRENGTH * spread))

        # Level-5 clamping avoids too-strong Level-8-like samples.
        if int(target_level) == 5:
            lo = float(s.get("q10", s["q05"]))
            hi = float(s.get("q90", s["q95"]))
        else:
            lo = float(s["q05"])
            hi = float(s["q95"])

        if hi <= lo:
            lo = float(s["min"])
            hi = float(s["max"])

        params[col] = clamp(value, lo, hi)

    return repair_parameter_vector(params)


# ============================================================
# Generator + features
# ============================================================

def params_to_generator_args(params):
    return {
        "num_nodes": int(params["Target_Gates"]),
        "max_fan_out": int(params["Max_Fanout_Limit"]),
        "max_depth": int(params["Target_Depth"]),
        "target_fanin": int(params["Target_Fanin"]),
        "hub_probability": float(params["Hub_Probability"]),
        "hub_fanout_min": int(params["Hub_Fanout_Min"]),
        "hub_fanout_max": int(params["Hub_Fanout_Max"]),
        "long_edge_probability": float(params["Long_Edge_Probability"]),
        "cross_region_fraction": float(params["Cross_Region_Fraction"]),
        "middle_blocker_fraction": 0.20,
        "num_y_bands": 4,
    }


def generate_graph_from_params(params, graph_seed, quiet=True):
    random.seed(int(graph_seed))

    def build():
        return generate_adversarial_graph(**params_to_generator_args(params))

    if quiet:
        with contextlib.redirect_stdout(io.StringIO()):
            return build()

    return build()


def get_pblock_and_features_for_forward(G, target_density):
    """
    Extract pre-Vivado features without polluting current folder.
    """
    old_cwd = os.getcwd()

    with tempfile.TemporaryDirectory() as tmp:
        os.chdir(tmp)
        try:
            pblock = generate_pblock_constraint(G, float(target_density))
        finally:
            os.chdir(old_cwd)

    graph_features = extract_graph_features(G)
    routing_features = extract_routing_complexity_features(G, pblock)

    return pblock, graph_features, routing_features


# ============================================================
# Forward model feature row
# ============================================================

def add_engineered_features(row):
    """
    Same engineered features as the forward model training.
    """
    def c(name, default=0.0):
        return safe_float(row.get(name, default), default)

    def div(a, b):
        den = c(b)
        if abs(den) < 1e-12:
            return 0.0
        return c(a) / den

    row["eng_edges_per_node"] = div("Actual_Edges", "Actual_Nodes")
    row["eng_edges_per_area"] = div("Actual_Edges", "Pblock_Area")
    row["eng_nodes_per_area"] = div("Actual_Nodes", "Pblock_Area")
    row["eng_middle_demand_per_area"] = div("max_middle_routing_demand", "Pblock_Area")
    row["eng_local_demand_per_area"] = div("max_local_routing_demand", "Pblock_Area")
    row["eng_cross_edges_per_node"] = div("total_cross_region_edges", "Actual_Nodes")
    row["eng_middle_cross_per_node"] = div("middle_channel_crossing_edges", "Actual_Nodes")

    row["eng_fanout_pressure"] = (
        c("fanout_mean") * 0.30
        + c("fanout_p90") * 0.25
        + c("fanout_p95") * 0.25
        + c("fanout_max") * 0.20
    )

    row["eng_hub_pressure"] = (
        c("Num_Hubs_GT_20") * 0.20
        + c("Num_Hubs_GT_50") * 0.30
        + c("Num_Hubs_GT_100") * 0.50
    )

    row["eng_density_pressure"] = (
        0.50 * c("Estimated_Density") + 0.50 * c("Target_Pblock_Density")
    ) * div("Actual_Edges", "Pblock_Area")

    row["eng_pin_imbalance"] = (
        c("middle_pin_density")
        - 0.5 * (c("left_pin_density") + c("right_pin_density"))
    )

    row["eng_lr_cut_balance"] = abs(
        c("cut_edges_left_middle") - c("cut_edges_middle_right")
    )

    row["eng_long_wire_pressure"] = (
        c("wirelength_p95_est") * 0.35
        + c("wirelength_max_est") * 0.35
        + c("Max_Edge_Span") * 0.30
    )

    row["eng_complexity_score"] = (
        0.20 * c("eng_edges_per_node")
        + 0.20 * c("cross_region_edge_ratio")
        + 0.20 * c("middle_channel_crossing_ratio")
        + 0.20 * c("eng_middle_demand_per_area")
        + 0.20 * c("eng_fanout_pressure")
    )

    row["eng_level5_boundary_score"] = (
        0.30 * c("eng_middle_demand_per_area")
        + 0.25 * c("eng_density_pressure")
        + 0.20 * c("middle_channel_crossing_ratio")
        + 0.15 * c("eng_fanout_pressure")
        + 0.10 * c("eng_long_wire_pressure")
    )

    row["eng_route_failure_pressure"] = (
        0.35 * c("eng_middle_demand_per_area")
        + 0.25 * c("fanout_max")
        + 0.20 * c("eng_hub_pressure")
        + 0.20 * c("Target_Pblock_Density")
    )


def build_forward_feature_row(params, pblock, graph, routing):
    row = {
        "Target_Gates": params["Target_Gates"],
        "Target_Fanin": params["Target_Fanin"],
        "Max_Fanout_Limit": params["Max_Fanout_Limit"],
        "Target_Depth": params["Target_Depth"],
        "Hub_Probability": params["Hub_Probability"],
        "Hub_Fanout_Min": params["Hub_Fanout_Min"],
        "Hub_Fanout_Max": params["Hub_Fanout_Max"],
        "Long_Edge_Probability": params["Long_Edge_Probability"],
        "Cross_Region_Fraction": params["Cross_Region_Fraction"],
        "Target_Pblock_Density": params["Target_Pblock_Density"],

        "Pblock_Width": pblock["pblock_width"],
        "Pblock_Height": pblock["pblock_height"],
        "Pblock_Area": pblock["pblock_area"],
        "Estimated_Density": pblock["estimated_density"],
        "Pblock_Left_Nodes": pblock["left_nodes"],
        "Pblock_Middle_Nodes": pblock["middle_nodes"],
        "Pblock_Right_Nodes": pblock["right_nodes"],

        "Actual_Nodes": graph["actual_nodes"],
        "Actual_Edges": graph["actual_edges"],
        "Actual_Inputs": graph["actual_inputs"],
        "Actual_Outputs": graph["actual_outputs"],
        "Avg_Fanin": graph["avg_fanin"],
        "Max_Fanin": graph["max_fanin"],
        "Avg_Fanout": graph["avg_fanout"],
        "Max_Fanout": graph["max_fanout"],
        "Num_Hubs_GT_20": graph["num_hubs_gt_20"],
        "Num_Hubs_GT_50": graph["num_hubs_gt_50"],
        "Num_Hubs_GT_100": graph["num_hubs_gt_100"],
        "Actual_Longest_Path": graph["actual_longest_path"],
        "Avg_Edge_Span": graph["avg_edge_span"],
        "Max_Edge_Span": graph["max_edge_span"],
    }

    row.update(routing)
    add_engineered_features(row)

    return row


def forward_predict(params, G, forward_bundle, forward_model, feature_columns, classes_real):
    pblock, graph, routing = get_pblock_and_features_for_forward(
        G,
        params["Target_Pblock_Density"],
    )

    row = build_forward_feature_row(params, pblock, graph, routing)

    X = pd.DataFrame(
        [{col: safe_float(row.get(col, 0.0), 0.0) for col in feature_columns}],
        columns=feature_columns,
    )

    proba = forward_model.predict_proba(X)[0]
    proba_dict = {int(cls): float(proba[i]) for i, cls in enumerate(classes_real)}

    base_pred = int(classes_real[int(np.argmax(proba))])
    pred = base_pred

    # Apply saved Level-5-aware rule from forward model if available.
    if "p5_min" in forward_bundle and "margin" in forward_bundle and 5 in classes_real:
        idx5 = int(np.where(classes_real == 5)[0][0])
        p5 = float(proba[idx5])
        top = float(np.max(proba))
        if p5 >= float(forward_bundle["p5_min"]) and (top - p5) <= float(forward_bundle["margin"]):
            pred = 5

    return pred, proba_dict, row, pblock


# ============================================================
# Acceptance and candidate selection
# ============================================================

def accept_candidate(target_level, predicted_level, proba):
    """
    Strict for 3/4/8.
    Boundary-aware for 5.
    """
    if int(target_level) != 5:
        if int(predicted_level) == int(target_level):
            return True, "strict_class_match"
        return False, "strict_class_mismatch"

    p5 = float(proba.get(5, 0.0))
    top = max(float(v) for v in proba.values())
    gap = top - p5

    if int(predicted_level) == 5:
        return True, "strict_predicted_5"

    if p5 >= LEVEL5_PMIN and gap <= LEVEL5_MARGIN:
        return True, f"level5_boundary_accept_p5_{p5:.3f}_gap_{gap:.3f}"

    return False, f"reject_p5_{p5:.3f}_gap_{gap:.3f}"


def selection_score(target_level, predicted_level, proba):
    p_target = float(proba.get(int(target_level), 0.0))

    if int(target_level) == 5:
        p5 = float(proba.get(5, 0.0))
        top = max(float(v) for v in proba.values())
        gap = top - p5
        return p5 - 0.50 * max(0.0, gap)

    return p_target


def find_best_candidate_for_circuit(
    target_level,
    circuit_index,
    inverse_bundle,
    forward_bundle,
    forward_model,
    feature_columns,
    classes_real,
    rng,
):
    best = None

    print(f"\n[*] Circuit {circuit_index:03d}: target Level {target_level}")

    for attempt in range(1, MAX_ATTEMPTS_PER_CIRCUIT + 1):
        params = inverse_propose_parameters(inverse_bundle, target_level, rng)
        graph_seed = int(rng.integers(1, 2_147_483_647))

        print(f"    Attempt {attempt}/{MAX_ATTEMPTS_PER_CIRCUIT}...", end=" ")

        G = generate_graph_from_params(params, graph_seed, quiet=True)

        pred, proba, feature_row, pblock = forward_predict(
            params=params,
            G=G,
            forward_bundle=forward_bundle,
            forward_model=forward_model,
            feature_columns=feature_columns,
            classes_real=classes_real,
        )

        accepted, reason = accept_candidate(target_level, pred, proba)
        score = selection_score(target_level, pred, proba)

        p3 = proba.get(3, 0.0)
        p4 = proba.get(4, 0.0)
        p5 = proba.get(5, 0.0)
        p8 = proba.get(8, 0.0)

        print(
            f"pred={pred} | "
            f"P3={p3:.3f} P4={p4:.3f} P5={p5:.3f} P8={p8:.3f} | "
            f"{'ACCEPT' if accepted else 'reject'} | {reason}"
        )

        candidate = {
            "accepted": accepted,
            "reason": reason,
            "attempt": attempt,
            "score": score,
            "target_level": target_level,
            "predicted_level": pred,
            "probabilities": proba,
            "params": params,
            "graph_seed": graph_seed,
            "graph": G,
            "feature_row": feature_row,
            "pblock": pblock,
        }

        if best is None or candidate["score"] > best["score"]:
            best = candidate

        if accepted:
            return candidate

    print("    [WARNING] No accepted candidate found. Using best closest candidate.")
    return best


# ============================================================
# Final file generation
# ============================================================

def write_final_constraints_using_dataset_builder(G, target_density, output_dir):
    """
    dataset_builder.generate_pblock_constraint writes:
        constraints.xdc
        apply_pblock_after_synth.tcl

    User requested ONLY constraints.xdc, no extra apply_pblock file.

    Therefore:
        - run generate_pblock_constraint in output_dir
        - if apply_pblock_after_synth.tcl exists, move its real contents into constraints.xdc
        - delete apply_pblock_after_synth.tcl
    """
    old_cwd = os.getcwd()
    output_dir.mkdir(parents=True, exist_ok=True)

    os.chdir(output_dir)
    try:
        generate_pblock_constraint(G, float(target_density))

        tcl_file = output_dir / "apply_pblock_after_synth.tcl"
        xdc_file = output_dir / "constraints.xdc"

        if tcl_file.exists():
            tcl_text = tcl_file.read_text(errors="ignore")
            xdc_file.write_text(
                "# Auto-generated constraints for model-selected circuit.\n"
                "# Source this constraints.xdc after synthesis if PBLOCK cell objects are required.\n"
                "# This file contains the PBLOCK commands that were previously placed in apply_pblock_after_synth.tcl.\n\n"
                + tcl_text,
                errors="ignore",
            )
            tcl_file.unlink()

        # Remove any other accidental support files created during PBLOCK generation.
        for extra in ["pblock_status.txt"]:
            p = output_dir / extra
            if p.exists():
                p.unlink()

    finally:
        os.chdir(old_cwd)


def save_final_circuit(candidate, circuit_dir, circuit_index):
    circuit_dir.mkdir(parents=True, exist_ok=True)

    G = candidate["graph"]
    params = candidate["params"]

    old_cwd = os.getcwd()
    os.chdir(circuit_dir)

    try:
        main_v = f"adversarial_inverse_forward_circuit_{circuit_index:03d}.v"

        # Final wrapper filename requested by user
        wrapper_v = "circuit_wrapper.v"

        emit_xilinx_verilog(G, main_v)
        emit_wrapper_verilog(G, wrapper_v)

    finally:
        os.chdir(old_cwd)

    write_final_constraints_using_dataset_builder(
        G,
        params["Target_Pblock_Density"],
        circuit_dir,
    )

    # Enforce "only three files" in final circuit folder.
    allowed = {
        f"adversarial_inverse_forward_circuit_{circuit_index:03d}.v",
        "circuit_wrapper.v",
        "constraints.xdc",
    }

    for p in circuit_dir.iterdir():
        if p.is_file() and p.name not in allowed:
            p.unlink()

    print(f"[*] Saved final files in: {circuit_dir.resolve()}")
# ============================================================
# Main
# ============================================================

def main():
    print("=" * 80)
    print("Final Inverse + Forward Model Circuit Generator")
    print("=" * 80)
    print("This script asks only two inputs:")
    print("  1. Target congestion level")
    print("  2. Number of circuits")
    print("\nIt generates ONLY:")
    print("  - main Verilog")
    print("  - wrapper Verilog")
    print("  - constraints.xdc")
    print("\nVivado will NOT be run.")
    print("=" * 80)

    target_level = ask_int(
        "\n1. Target congestion level (3, 4, 5, or 8): ",
        valid_values=VALID_LEVELS,
    )

    num_circuits = ask_int(
        "2. Number of circuits to generate: ",
        min_value=1,
    )

    print("\n[*] Loading inverse and forward models...")
    inverse_bundle = load_inverse_model()
    forward_bundle, forward_model, feature_columns, classes_real = load_forward_model()

    print(f"[*] Inverse model: {INVERSE_MODEL_PATH}")
    print(f"[*] Forward model: {FORWARD_MODEL_PATH}")
    print(f"[*] Forward model classes: {classes_real.tolist()}")

    OUTPUT_ROOT.mkdir(parents=True, exist_ok=True)

    timestamp = time.strftime("%Y%m%d_%H%M%S")
    run_dir = OUTPUT_ROOT / f"level_{target_level}_{timestamp}"
    run_dir.mkdir(parents=True, exist_ok=True)

    print(f"\n[*] Output folder:")
    print(f"    {run_dir.resolve()}")

    rng = np.random.default_rng(RANDOM_STATE + int(time.time()) % 100000)

    for i in range(1, num_circuits + 1):
        candidate = find_best_candidate_for_circuit(
            target_level=target_level,
            circuit_index=i,
            inverse_bundle=inverse_bundle,
            forward_bundle=forward_bundle,
            forward_model=forward_model,
            feature_columns=feature_columns,
            classes_real=classes_real,
            rng=rng,
        )

        circuit_dir = run_dir / f"circuit_{i:03d}"
        save_final_circuit(candidate, circuit_dir, i)

        if not candidate["accepted"]:
            print(
                f"[WARNING] Circuit {i:03d} was saved using best fallback candidate. "
                f"Forward predicted Level {candidate['predicted_level']}, requested Level {target_level}."
            )

    print("\n" + "=" * 80)
    print("Generation complete")
    print("=" * 80)
    print(f"Requested target level: {target_level}")
    print(f"Generated circuits: {num_circuits}")
    print(f"Output folder: {run_dir.resolve()}")
    print("\nEach circuit folder contains only:")
    print("  1. adversarial_inverse_forward_circuit_XXX.v")
    print("  2. circuit_wrapper.v")
    print("  3. constraints.xdc")
    print("\nVivado was not run.")


if __name__ == "__main__":
    main()
