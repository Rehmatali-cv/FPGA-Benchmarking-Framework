"""
test_inverse_forward_loop_v2_fixed.py

Standalone fixed test for inverse + forward validation loop.

Fixes the error:
    AttributeError: module 'test_inverse_forward_loop' has no attribute 'INVERSE_MODEL_PATH'

This file does NOT import test_inverse_forward_loop.py as base, so it will not
break if you overwrite or rename the old file.

Run examples:
    python test_inverse_forward_loop_v2_fixed.py --levels 5 --per-level 3 --max-attempts 6
    python test_inverse_forward_loop_v2_fixed.py --levels 5 --per-level 10 --max-attempts 12
    python test_inverse_forward_loop_v2_fixed.py --levels 3,4,5,8 --per-level 5 --max-attempts 12

It does NOT run Vivado and does NOT generate final Verilog.
It only tests inverse proposal + forward model confirmation.
"""

import argparse
import contextlib
import io
import json
import math
import os
import random
import tempfile
import time
from pathlib import Path

import joblib
import numpy as np
import pandas as pd

from FPGA_netlist_generator import generate_adversarial_graph
from dataset_builder import (
    generate_pblock_constraint,
    extract_graph_features,
    extract_routing_complexity_features,
)

# -----------------------------------------------------------------------------
# Paths
# -----------------------------------------------------------------------------

INVERSE_MODEL_PATH = Path("model_outputs_inverse_training_v2/inverse_parameter_model_v2_bundle.joblib")
FORWARD_MODEL_PATH = Path("model_outputs_level5_aware/final_level5_aware_model_bundle.joblib")
OUTPUT_DIR = Path("model_outputs_inverse_forward_test_v2")

VALID_LEVELS = [3, 4, 5, 8]
RANDOM_STATE = 42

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


def to_builtin(obj):
    if isinstance(obj, dict):
        return {str(k): to_builtin(v) for k, v in obj.items()}
    if isinstance(obj, list):
        return [to_builtin(x) for x in obj]
    if isinstance(obj, tuple):
        return [to_builtin(x) for x in obj]
    if isinstance(obj, pd.DataFrame):
        return obj.to_dict(orient="records")
    if isinstance(obj, pd.Series):
        return obj.to_dict()
    if isinstance(obj, np.ndarray):
        return obj.tolist()
    if isinstance(obj, (np.integer,)):
        return int(obj)
    if isinstance(obj, (np.floating,)):
        return float(obj)
    try:
        if pd.isna(obj):
            return None
    except Exception:
        pass
    return obj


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


def clamp(x, lo, hi):
    return max(lo, min(hi, x))


def parse_levels(text):
    if text is None or str(text).strip() == "":
        return VALID_LEVELS
    levels = []
    for part in str(text).replace(" ", "").split(","):
        if not part:
            continue
        level = int(part)
        if level not in VALID_LEVELS:
            raise ValueError(f"Invalid level {level}. Allowed levels: {VALID_LEVELS}")
        levels.append(level)
    return levels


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


# -----------------------------------------------------------------------------
# Model loading
# -----------------------------------------------------------------------------


def load_inverse_model():
    if not INVERSE_MODEL_PATH.exists():
        raise FileNotFoundError(
            f"Cannot find inverse model: {INVERSE_MODEL_PATH}\n"
            f"First run: python train_inverse_parameter_model_v2.py"
        )
    bundle = joblib.load(INVERSE_MODEL_PATH)
    if "class_models" not in bundle:
        raise KeyError("Inverse model missing class_models")
    return bundle


def load_forward_model():
    if not FORWARD_MODEL_PATH.exists():
        raise FileNotFoundError(
            f"Cannot find forward model: {FORWARD_MODEL_PATH}\n"
            f"First run your Level-5-aware forward training script."
        )
    bundle = joblib.load(FORWARD_MODEL_PATH)
    model = bundle["model"]
    feature_columns = list(bundle["feature_columns"])
    if "classes_real" in bundle:
        classes_real = np.array(bundle["classes_real"], dtype=int)
    elif "label_encoder" in bundle:
        classes_real = bundle["label_encoder"].classes_.astype(int)
    elif "classes" in bundle:
        classes_real = np.array(bundle["classes"], dtype=int)
    else:
        raise KeyError("Forward model bundle missing classes_real/label_encoder/classes")
    return bundle, model, feature_columns, classes_real


# -----------------------------------------------------------------------------
# Inverse proposal
# -----------------------------------------------------------------------------


def inverse_propose_parameters(inverse_bundle, target_level, rng, jitter_strength=0.10, level5_upper_bias=True):
    class_model = get_class_model(inverse_bundle, int(target_level))
    rows = class_model["parameter_rows"].copy()
    stats = class_model["stats"]

    # Improvement for Level 5: use stronger upper part of Level-5 distribution.
    # This avoids very weak Level-5 examples that forward model sees as Level 4.
    if int(target_level) == 5 and level5_upper_bias:
        pressure_cols = [
            "Target_Gates",
            "Max_Fanout_Limit",
            "Target_Depth",
            "Hub_Probability",
            "Hub_Fanout_Max",
            "Long_Edge_Probability",
            "Cross_Region_Fraction",
            "Target_Pblock_Density",
        ]
        existing = [c for c in pressure_cols if c in rows.columns]
        if existing:
            score = np.zeros(len(rows), dtype=float)
            for col in existing:
                x = pd.to_numeric(rows[col], errors="coerce").astype(float)
                lo = float(x.quantile(0.10))
                hi = float(x.quantile(0.90))
                if hi > lo:
                    score += ((x - lo) / (hi - lo)).clip(0, 1).values
            rows = rows.assign(_level5_strength_score=score)
            cutoff = float(rows["_level5_strength_score"].quantile(0.40))
            strong_rows = rows[rows["_level5_strength_score"] >= cutoff].copy()
            if len(strong_rows) >= 5:
                rows = strong_rows.drop(columns=["_level5_strength_score"], errors="ignore")
            else:
                rows = rows.drop(columns=["_level5_strength_score"], errors="ignore")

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

        value = base_value + float(rng.normal(0.0, jitter_strength * spread))

        # For Level 5 pressure parameters, avoid very low samples.
        if int(target_level) == 5 and col in [
            "Target_Gates",
            "Max_Fanout_Limit",
            "Target_Depth",
            "Hub_Probability",
            "Hub_Fanout_Max",
            "Long_Edge_Probability",
            "Cross_Region_Fraction",
            "Target_Pblock_Density",
        ]:
            lo = float(s.get("q10", s["q05"]))
            hi = float(s["q95"])
        else:
            lo = float(s["q05"])
            hi = float(s["q95"])
        if hi <= lo:
            lo = float(s["min"])
            hi = float(s["max"])

        params[col] = clamp(value, lo, hi)

    return repair_parameter_vector(params), idx


# -----------------------------------------------------------------------------
# Graph + feature extraction
# -----------------------------------------------------------------------------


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


def generate_temp_graph_and_features(params, graph_seed, quiet=True):
    random.seed(int(graph_seed))

    def build():
        G = generate_adversarial_graph(**params_to_generator_args(params))
        old_cwd = os.getcwd()
        with tempfile.TemporaryDirectory() as tmpdir:
            os.chdir(tmpdir)
            try:
                pblock = generate_pblock_constraint(G, float(params["Target_Pblock_Density"]))
            finally:
                os.chdir(old_cwd)

        graph_features = extract_graph_features(G)
        routing_features = extract_routing_complexity_features(G, pblock)
        return pblock, graph_features, routing_features

    if quiet:
        with contextlib.redirect_stdout(io.StringIO()):
            return build()
    return build()


# -----------------------------------------------------------------------------
# Forward feature construction
# -----------------------------------------------------------------------------


def add_engineered_features_to_row(row):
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
        c("middle_pin_density") - 0.5 * (c("left_pin_density") + c("right_pin_density"))
    )
    row["eng_lr_cut_balance"] = abs(c("cut_edges_left_middle") - c("cut_edges_middle_right"))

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


def build_forward_feature_row(params, pblock, graph_features, routing_features):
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
        "Actual_Nodes": graph_features["actual_nodes"],
        "Actual_Edges": graph_features["actual_edges"],
        "Actual_Inputs": graph_features["actual_inputs"],
        "Actual_Outputs": graph_features["actual_outputs"],
        "Avg_Fanin": graph_features["avg_fanin"],
        "Max_Fanin": graph_features["max_fanin"],
        "Avg_Fanout": graph_features["avg_fanout"],
        "Max_Fanout": graph_features["max_fanout"],
        "Num_Hubs_GT_20": graph_features["num_hubs_gt_20"],
        "Num_Hubs_GT_50": graph_features["num_hubs_gt_50"],
        "Num_Hubs_GT_100": graph_features["num_hubs_gt_100"],
        "Actual_Longest_Path": graph_features["actual_longest_path"],
        "Avg_Edge_Span": graph_features["avg_edge_span"],
        "Max_Edge_Span": graph_features["max_edge_span"],
    }
    for k, v in routing_features.items():
        row[k] = v
    add_engineered_features_to_row(row)
    return row


def row_to_X(row, feature_columns):
    return pd.DataFrame([{col: safe_float(row.get(col, 0.0)) for col in feature_columns}], columns=feature_columns)


# -----------------------------------------------------------------------------
# Forward prediction and acceptance
# -----------------------------------------------------------------------------


def proba_to_dict(proba, classes_real):
    return {int(cls): float(proba[i]) for i, cls in enumerate(classes_real)}


def hard_prediction(proba, classes_real, forward_bundle):
    base_class = int(classes_real[int(np.argmax(proba))])

    # Apply Level-5-aware decision rule from forward bundle if available.
    if "p5_min" in forward_bundle and "margin" in forward_bundle and 5 in classes_real:
        idx5 = int(np.where(classes_real == 5)[0][0])
        p5 = float(proba[idx5])
        top = float(np.max(proba))
        if p5 >= float(forward_bundle["p5_min"]) and (top - p5) <= float(forward_bundle["margin"]):
            return 5
    return base_class


def accept_candidate(target_level, predicted_level, proba_dict, level5_pmin, level5_margin):
    if int(target_level) != 5:
        if int(predicted_level) == int(target_level):
            return True, "strict_class_match"
        return False, "strict_class_mismatch"

    p5 = float(proba_dict.get(5, 0.0))
    top = max(float(v) for v in proba_dict.values())
    gap = top - p5

    if int(predicted_level) == 5:
        return True, "strict_predicted_5"
    if p5 >= level5_pmin and gap <= level5_margin:
        return True, f"level5_boundary_accept_p5_{p5:.3f}_gap_{gap:.3f}"
    return False, f"reject_p5_{p5:.3f}_gap_{gap:.3f}"


def forward_validate(params, graph_seed, forward_bundle, forward_model, feature_columns, classes_real, quiet=True):
    pblock, graph_features, routing_features = generate_temp_graph_and_features(params, graph_seed, quiet=quiet)
    row = build_forward_feature_row(params, pblock, graph_features, routing_features)
    X = row_to_X(row, feature_columns)
    proba = forward_model.predict_proba(X)[0]
    proba_dict = proba_to_dict(proba, classes_real)
    pred = hard_prediction(proba, classes_real, forward_bundle)
    return pred, proba_dict, graph_features, routing_features


# -----------------------------------------------------------------------------
# Test loop
# -----------------------------------------------------------------------------


def run_one(target_level, request_index, max_attempts, inverse_bundle, forward_bundle, forward_model,
            feature_columns, classes_real, rng, jitter, quiet, print_attempts,
            level5_pmin, level5_margin, level5_upper_bias):
    attempts = []
    best = None
    first_accept = False

    for attempt in range(1, max_attempts + 1):
        params, source_idx = inverse_propose_parameters(
            inverse_bundle, target_level, rng, jitter_strength=jitter, level5_upper_bias=level5_upper_bias
        )
        graph_seed = int(rng.integers(1, 2_147_483_647))

        try:
            pred, proba, graph_f, routing_f = forward_validate(
                params, graph_seed, forward_bundle, forward_model, feature_columns, classes_real, quiet=quiet
            )
            accepted, reason = accept_candidate(target_level, pred, proba, level5_pmin, level5_margin)
            p3, p4, p5, p8 = proba.get(3, 0.0), proba.get(4, 0.0), proba.get(5, 0.0), proba.get(8, 0.0)
            ptarget = proba.get(int(target_level), 0.0)

            row = {
                "target_level": int(target_level),
                "request_index": int(request_index),
                "attempt": int(attempt),
                "status": "OK",
                "source_row_index_within_level": int(source_idx),
                "graph_seed": int(graph_seed),
                "forward_predicted_level": int(pred),
                "accepted_by_rule": int(accepted),
                "accept_reason": reason,
                "P_Level3": p3,
                "P_Level4": p4,
                "P_Level5": p5,
                "P_Level8": p8,
                "P_Target": ptarget,
                **params,
                "Actual_Nodes": graph_f.get("actual_nodes", np.nan),
                "Actual_Edges": graph_f.get("actual_edges", np.nan),
                "Actual_Longest_Path": graph_f.get("actual_longest_path", np.nan),
                "Max_Fanout_Actual": graph_f.get("max_fanout", np.nan),
                "Max_Middle_Routing_Demand": routing_f.get("max_middle_routing_demand", np.nan),
                "Localized_Routing_Demand_Score": routing_f.get("localized_routing_demand_score", np.nan),
            }
        except Exception as e:
            row = {
                "target_level": int(target_level),
                "request_index": int(request_index),
                "attempt": int(attempt),
                "status": "ERROR",
                "error": str(e),
                **params,
            }
            attempts.append(row)
            print(f"        attempt {attempt:02d}: ERROR: {e}")
            continue

        # Selection score for fallback.
        if int(target_level) == 5:
            top = max(p3, p4, p5, p8)
            score = p5 - 0.50 * max(0.0, top - p5)
        else:
            score = ptarget
        row["_selection_score"] = score

        attempts.append(row)
        if best is None or row["_selection_score"] > best["_selection_score"]:
            best = row

        if attempt == 1:
            first_accept = bool(accepted)

        if print_attempts or int(target_level) == 5:
            decision = "ACCEPT" if accepted else "reject"
            print(
                f"        attempt {attempt:02d}: pred={pred} | "
                f"P3={p3:.3f} P4={p4:.3f} P5={p5:.3f} P8={p8:.3f} | "
                f"{decision} | {reason}"
            )

        if accepted:
            summary = {
                "target_level": int(target_level),
                "request_index": int(request_index),
                "accepted": 1,
                "attempts_used": int(attempt),
                "first_attempt_accept": int(first_accept),
                "final_forward_predicted_level": int(pred),
                "final_accept_reason": reason,
                "final_P_Target": float(ptarget),
                "final_P_Level5": float(p5),
                "selected_attempt": int(attempt),
                "selection_reason": "accepted_by_forward_rule",
            }
            return summary, attempts

    # No accepted candidate.
    if best is None:
        summary = {
            "target_level": int(target_level),
            "request_index": int(request_index),
            "accepted": 0,
            "attempts_used": int(max_attempts),
            "first_attempt_accept": 0,
            "final_forward_predicted_level": -1,
            "final_accept_reason": "all_attempts_failed",
            "final_P_Target": 0.0,
            "final_P_Level5": 0.0,
            "selected_attempt": -1,
            "selection_reason": "all_attempts_failed",
        }
        return summary, attempts

    summary = {
        "target_level": int(target_level),
        "request_index": int(request_index),
        "accepted": 0,
        "attempts_used": int(max_attempts),
        "first_attempt_accept": int(first_accept),
        "final_forward_predicted_level": int(best["forward_predicted_level"]),
        "final_accept_reason": best["accept_reason"],
        "final_P_Target": float(best["P_Target"]),
        "final_P_Level5": float(best.get("P_Level5", 0.0)),
        "selected_attempt": int(best["attempt"]),
        "selection_reason": "fallback_best_not_accepted",
    }
    return summary, attempts


def run_test(levels, per_level, max_attempts, jitter, level5_pmin, level5_margin,
             level5_upper_bias, print_attempts, verbose):
    OUTPUT_DIR.mkdir(parents=True, exist_ok=True)
    quiet = not verbose

    print("=" * 80)
    print("Testing inverse + forward validation loop v2 fixed")
    print("=" * 80)
    print(f"Inverse model: {INVERSE_MODEL_PATH}")
    print(f"Forward model: {FORWARD_MODEL_PATH}")
    print(f"Levels: {levels}")
    print(f"Per level: {per_level}")
    print(f"Max attempts per requested circuit: {max_attempts}")
    print(f"Jitter strength: {jitter}")
    print(f"Level-5 boundary rule: P5 >= {level5_pmin} and top_gap <= {level5_margin}")
    print(f"Level-5 upper-bias sampling: {level5_upper_bias}")
    print("Vivado will NOT be run.")
    print("Final metric here is forward-model-acceptance rate, not Vivado hit-rate.")

    inverse_bundle = load_inverse_model()
    forward_bundle, forward_model, feature_columns, classes_real = load_forward_model()
    rng = np.random.default_rng(RANDOM_STATE + 2027)

    summaries = []
    attempts = []
    start = time.time()

    for target in levels:
        print("\n" + "-" * 80)
        print(f"Target Level {target}")
        print("-" * 80)
        for i in range(1, per_level + 1):
            print(f"Request {i}/{per_level} for Level {target}...")
            summary, att = run_one(
                target, i, max_attempts, inverse_bundle, forward_bundle, forward_model,
                feature_columns, classes_real, rng, jitter, quiet, print_attempts,
                level5_pmin, level5_margin, level5_upper_bias
            )
            summaries.append(summary)
            attempts.extend(att)
            if summary["accepted"]:
                print(
                    f"    RESULT: ACCEPTED in {summary['attempts_used']} attempt(s), "
                    f"P_target={summary['final_P_Target']:.3f}, reason={summary['final_accept_reason']}"
                )
            else:
                print(
                    f"    RESULT: NOT accepted; best pred={summary['final_forward_predicted_level']}, "
                    f"P_target={summary['final_P_Target']:.3f}, P5={summary['final_P_Level5']:.3f}"
                )

    elapsed = round(time.time() - start, 2)
    summary_df = pd.DataFrame(summaries)
    attempts_df = pd.DataFrame(attempts)

    selected_rows = []
    if not attempts_df.empty:
        for _, s in summary_df.iterrows():
            sel = int(s["selected_attempt"])
            if sel < 1:
                continue
            m = attempts_df[
                (attempts_df["target_level"].astype(int) == int(s["target_level"]))
                & (attempts_df["request_index"].astype(int) == int(s["request_index"]))
                & (attempts_df["attempt"].astype(int) == sel)
                & (attempts_df["status"] == "OK")
            ]
            if not m.empty:
                selected_rows.append(m.iloc[0].to_dict())
    selected_df = pd.DataFrame(selected_rows)

    if not attempts_df.empty and "P_Level5" in attempts_df.columns:
        level5_boundary_df = attempts_df[
            (attempts_df["target_level"].astype(str) == "5")
            & (attempts_df["status"] == "OK")
            & (attempts_df["P_Level5"] >= level5_pmin)
        ].copy()
    else:
        level5_boundary_df = pd.DataFrame()

    summary_df.to_csv(OUTPUT_DIR / "inverse_forward_test_summary.csv", index=False)
    attempts_df.to_csv(OUTPUT_DIR / "inverse_forward_test_attempts.csv", index=False)
    selected_df.to_csv(OUTPUT_DIR / "selected_best_candidates.csv", index=False)
    level5_boundary_df.to_csv(OUTPUT_DIR / "level5_boundary_candidates.csv", index=False)

    per_level_df = summary_df.groupby("target_level", as_index=False).agg(
        requests=("request_index", "count"),
        inverse_only_first_attempt_accept_rate=("first_attempt_accept", "mean"),
        inverse_forward_accept_rate=("accepted", "mean"),
        avg_attempts_used=("attempts_used", "mean"),
        avg_final_P_target=("final_P_Target", "mean"),
        avg_final_P_level5=("final_P_Level5", "mean"),
    )

    overall = {
        "levels": levels,
        "requests_total": int(len(summary_df)),
        "inverse_only_first_attempt_accept_rate": float(summary_df["first_attempt_accept"].mean()),
        "inverse_forward_accept_rate": float(summary_df["accepted"].mean()),
        "avg_attempts_used": float(summary_df["attempts_used"].mean()),
        "avg_final_P_target": float(summary_df["final_P_Target"].mean()),
        "elapsed_seconds": elapsed,
        "level5_boundary_rule": {
            "pmin": float(level5_pmin),
            "margin": float(level5_margin),
            "description": "Accept Level 5 if predicted 5 OR P_Level5 >= pmin and top_probability - P_Level5 <= margin.",
        },
        "per_level": per_level_df.to_dict(orient="records"),
        "important_note": "Model-level forward acceptance only; final truth requires Vivado verification.",
    }
    with open(OUTPUT_DIR / "inverse_forward_test_metrics.json", "w") as f:
        json.dump(to_builtin(overall), f, indent=4)

    print("\n" + "=" * 80)
    print("Test complete")
    print("=" * 80)
    print("\nPer-level results:")
    print(per_level_df.to_string(index=False))
    print("\nOverall:")
    print(f"Inverse-only first-attempt accept rate : {overall['inverse_only_first_attempt_accept_rate']:.4f}")
    print(f"Inverse + forward accept rate          : {overall['inverse_forward_accept_rate']:.4f}")
    print(f"Average attempts used                  : {overall['avg_attempts_used']:.2f}")
    print(f"Elapsed seconds                        : {elapsed}")
    print("\nSaved:")
    print(f"  {OUTPUT_DIR / 'inverse_forward_test_summary.csv'}")
    print(f"  {OUTPUT_DIR / 'inverse_forward_test_attempts.csv'}")
    print(f"  {OUTPUT_DIR / 'selected_best_candidates.csv'}")
    print(f"  {OUTPUT_DIR / 'level5_boundary_candidates.csv'}")
    print(f"  {OUTPUT_DIR / 'inverse_forward_test_metrics.json'}")


def main():
    parser = argparse.ArgumentParser()
    parser.add_argument("--levels", type=str, default="3,4,5,8", help="Example: --levels 5 or --levels 3,4,5,8")
    parser.add_argument("--per-level", type=int, default=5)
    parser.add_argument("--max-attempts", type=int, default=12)
    parser.add_argument("--jitter", type=float, default=0.10)
    parser.add_argument("--level5-pmin", type=float, default=0.34)
    parser.add_argument("--level5-margin", type=float, default=0.12)
    parser.add_argument("--no-level5-upper-bias", action="store_true")
    parser.add_argument("--print-attempts", action="store_true")
    parser.add_argument("--verbose", action="store_true")
    args = parser.parse_args()

    levels = parse_levels(args.levels)
    if args.per_level < 1:
        raise ValueError("--per-level must be >= 1")
    if args.max_attempts < 1:
        raise ValueError("--max-attempts must be >= 1")

    run_test(
        levels=levels,
        per_level=args.per_level,
        max_attempts=args.max_attempts,
        jitter=args.jitter,
        level5_pmin=args.level5_pmin,
        level5_margin=args.level5_margin,
        level5_upper_bias=(not args.no_level5_upper_bias),
        print_attempts=args.print_attempts,
        verbose=args.verbose,
    )


if __name__ == "__main__":
    main()
