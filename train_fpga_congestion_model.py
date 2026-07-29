"""
train_inverse_parameter_model_v2.py

Training-only inverse parameter model for FPGA congestion generation.

End goal
--------
Train a reverse model for:

    target congestion level -> suitable generator parameters

User later gives:
    1. Target congestion level: 3, 4, 5, or 8
    2. Number of circuits

This file ONLY trains and evaluates the inverse model.
It does NOT generate Verilog.
It does NOT generate constraints.
It does NOT run Vivado.

Why v2?
-------
The previous inverse model used GMM sampling. With a fixed GMM random_state,
example samples could repeat, and the learned distributions for Levels 4, 5,
and 8 overlapped strongly.

This v2 version is more suitable for your generator:

    - It learns class-wise real parameter distributions.
    - It stores real parameter rows per congestion level.
    - It creates diverse recommendations by bootstrap sampling one real row
      from the selected level and applying controlled jitter.
    - It evaluates how distinguishable the class-wise parameter distributions are.
    - It saves example parameter predictions that should be different.

This is closer to the practical goal:
    Level 5 -> Level-5-like parameter set
    Level 4 -> Level-4-like parameter set
    Level 8 -> Level-8-like parameter set

Required input
--------------
dataset.csv in the same folder.

Run
---
python train_inverse_parameter_model_v2.py

Outputs
-------
model_outputs_inverse_training_v2/
    inverse_parameter_model_v2_bundle.joblib
    metrics.json
    inverse_parameter_summary.csv
    example_parameter_predictions.csv
    cv_distribution_confusion_matrix.csv
    cv_distribution_classification_report.csv
    parameter_coverage_summary.csv
"""

import json
import math
import warnings
from pathlib import Path

import joblib
import numpy as np
import pandas as pd

from sklearn.model_selection import StratifiedKFold
from sklearn.metrics import (
    accuracy_score,
    balanced_accuracy_score,
    classification_report,
    confusion_matrix,
    f1_score,
)

warnings.filterwarnings("ignore")


# ============================================================
# Configuration
# ============================================================

DATASET_CSV = Path("dataset.csv")
OUTPUT_DIR = Path("model_outputs_inverse_training_v2")

LABEL_COLUMN = "Congestion_Class"
VALID_LEVELS = [3, 4, 5, 8]

RANDOM_STATE = 42
CV_SPLITS = 5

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

# Parameters that should generally increase from Level 3 -> 4 -> 5 -> 8.
# Used only for optional monotonic sanity in the report, not forced.
COMPLEXITY_DIRECTION_COLUMNS = [
    "Target_Gates",
    "Max_Fanout_Limit",
    "Target_Depth",
    "Hub_Probability",
    "Hub_Fanout_Min",
    "Hub_Fanout_Max",
    "Long_Edge_Probability",
    "Cross_Region_Fraction",
    "Target_Pblock_Density",
]


# ============================================================
# Utility helpers
# ============================================================

def to_builtin(obj):
    if isinstance(obj, dict):
        return {str(k): to_builtin(v) for k, v in obj.items()}
    if isinstance(obj, list):
        return [to_builtin(v) for v in obj]
    if isinstance(obj, tuple):
        return [to_builtin(v) for v in obj]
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


def clamp(x, lo, hi):
    return max(lo, min(hi, x))


def robust_scale_value(x, stats):
    """
    Convert one parameter value into a robust normalized coordinate.
    q50 -> 0
    q10 -> about -1
    q90 -> about +1
    """
    center = stats["q50"]
    scale = max(1e-9, stats["q90"] - stats["q10"])
    return (float(x) - center) / scale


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
# Dataset loading
# ============================================================

def load_dataset():
    if not DATASET_CSV.exists():
        raise FileNotFoundError("dataset.csv not found. Put this file in the same folder as dataset.csv.")

    df = pd.read_csv(DATASET_CSV)

    required = [LABEL_COLUMN] + PARAMETER_COLUMNS
    missing = [c for c in required if c not in df.columns]
    if missing:
        raise ValueError(f"dataset.csv is missing required columns: {missing}")

    df[LABEL_COLUMN] = pd.to_numeric(df[LABEL_COLUMN], errors="coerce")
    df = df[df[LABEL_COLUMN].isin(VALID_LEVELS)].copy()
    df[LABEL_COLUMN] = df[LABEL_COLUMN].astype(int)

    for col in PARAMETER_COLUMNS:
        df[col] = pd.to_numeric(df[col], errors="coerce")

    before = len(df)
    df = df.dropna(subset=[LABEL_COLUMN] + PARAMETER_COLUMNS).copy()
    after = len(df)

    # Shuffle is not required for the model itself, but it avoids accidental
    # ordering effects in saved examples and makes CV deterministic.
    df = df.sample(frac=1.0, random_state=RANDOM_STATE).reset_index(drop=True)

    print("=" * 80)
    print("1. Load dataset for inverse training v2")
    print("=" * 80)
    print(f"Dataset: {DATASET_CSV.resolve()}")
    print(f"Rows before parameter cleaning: {before}")
    print(f"Rows after parameter cleaning : {after}")
    print("\nClass distribution:")
    print(df[LABEL_COLUMN].value_counts().sort_index().to_string())

    return df


# ============================================================
# Class-wise empirical model
# ============================================================

def compute_stats(df_level):
    stats = {}

    for col in PARAMETER_COLUMNS:
        x = df_level[col].astype(float)

        stats[col] = {
            "min": float(x.min()),
            "q02": float(x.quantile(0.02)),
            "q05": float(x.quantile(0.05)),
            "q10": float(x.quantile(0.10)),
            "q20": float(x.quantile(0.20)),
            "q50": float(x.quantile(0.50)),
            "q80": float(x.quantile(0.80)),
            "q90": float(x.quantile(0.90)),
            "q95": float(x.quantile(0.95)),
            "q98": float(x.quantile(0.98)),
            "max": float(x.max()),
            "mean": float(x.mean()),
            "std": float(x.std(ddof=0)),
            "iqr": float(x.quantile(0.80) - x.quantile(0.20)),
        }

    return stats


def build_empirical_class_model(df_level):
    stats = compute_stats(df_level)

    # Keep real parameter rows to preserve correlations between parameters.
    rows = df_level[PARAMETER_COLUMNS].reset_index(drop=True).copy()

    # Class centroid in robust normalized coordinates.
    robust_rows = []
    for _, row in rows.iterrows():
        robust_rows.append([
            robust_scale_value(row[col], stats[col])
            for col in PARAMETER_COLUMNS
        ])

    robust_rows = np.array(robust_rows, dtype=float)
    centroid = robust_rows.mean(axis=0)
    inv_cov = None

    # Use diagonal covariance for stability on small data.
    var = robust_rows.var(axis=0) + 1e-6
    inv_var = 1.0 / var

    return {
        "n_rows": int(len(df_level)),
        "parameter_rows": rows,
        "stats": stats,
        "robust_centroid": centroid,
        "robust_inv_var": inv_var,
    }


def train_inverse_model(df):
    class_models = {}

    for level in VALID_LEVELS:
        df_level = df[df[LABEL_COLUMN] == level].copy()
        if df_level.empty:
            print(f"[WARN] No rows for Level {level}. Skipping.")
            continue
        class_models[int(level)] = build_empirical_class_model(df_level)

    if not class_models:
        raise RuntimeError("No class models were trained.")

    bundle = {
        "model_type": "inverse_empirical_parameter_distribution_v2",
        "goal": "target congestion level -> generator parameters",
        "description": (
            "Stores class-wise empirical parameter distributions. For generation, "
            "sample a real row from the requested level and apply controlled jitter."
        ),
        "valid_levels": sorted(class_models.keys()),
        "label_column": LABEL_COLUMN,
        "parameter_columns": PARAMETER_COLUMNS,
        "integer_parameter_columns": INTEGER_PARAMETER_COLUMNS,
        "float_parameter_columns": FLOAT_PARAMETER_COLUMNS,
        "class_models": class_models,
        "random_state": RANDOM_STATE,
    }

    return bundle


# ============================================================
# Prediction / sampling
# ============================================================

def empirical_distance_to_level(bundle, level, parameter_row):
    """
    Smaller distance means the row is more typical for that level.
    """
    model = bundle["class_models"][int(level)]
    stats = model["stats"]
    centroid = np.array(model["robust_centroid"], dtype=float)
    inv_var = np.array(model["robust_inv_var"], dtype=float)

    x = np.array([
        robust_scale_value(parameter_row[col], stats[col])
        for col in PARAMETER_COLUMNS
    ], dtype=float)

    diff = x - centroid
    dist = float(np.sum(diff * diff * inv_var))
    return dist


def predict_level_by_distribution(bundle, parameter_row):
    levels = sorted(int(x) for x in bundle["class_models"].keys())

    distances = {
        level: empirical_distance_to_level(bundle, level, parameter_row)
        for level in levels
    }

    # The closest class-wise parameter distribution wins.
    pred_level = min(distances, key=distances.get)
    return int(pred_level), distances


def sample_parameters_for_level(bundle, level, rng, jitter_strength=0.10):
    """
    Reverse prediction:
        target congestion level -> generator parameters

    This is the function that the later integrated generator should call.

    It chooses one real training row from the selected level, then applies small
    jitter based on the learned q20-q80 range. This produces different circuits
    while keeping parameters inside the learned class distribution.
    """
    model = bundle["class_models"][int(level)]
    rows = model["parameter_rows"]
    stats = model["stats"]

    idx = int(rng.integers(0, len(rows)))
    base = rows.iloc[idx]

    params = {}
    for col in PARAMETER_COLUMNS:
        base_value = float(base[col])
        s = stats[col]

        # Jitter based on q20-q80 range; if zero, fall back to std or value scale.
        spread = float(s.get("iqr", 0.0))
        if spread <= 1e-9:
            spread = float(s.get("std", 0.0))
        if spread <= 1e-9:
            spread = max(1.0, abs(base_value) * 0.03)

        value = base_value + float(rng.normal(0.0, jitter_strength * spread))

        # Keep inside robust real range, not extrapolated.
        lo = s["q05"]
        hi = s["q95"]
        value = clamp(value, lo, hi)

        params[col] = value

    params = repair_parameter_vector(params)
    return params, idx


# ============================================================
# Evaluation
# ============================================================

def evaluate_inverse_cv(df):
    y = df[LABEL_COLUMN].astype(int).values
    cv = StratifiedKFold(n_splits=CV_SPLITS, shuffle=True, random_state=RANDOM_STATE)

    y_true = []
    y_pred = []
    distance_rows = []
    coverage_rows = []

    for fold, (train_idx, test_idx) in enumerate(cv.split(df[PARAMETER_COLUMNS], y), start=1):
        df_train = df.iloc[train_idx].copy()
        df_test = df.iloc[test_idx].copy()

        bundle_fold = train_inverse_model(df_train)

        for idx, row in df_test.iterrows():
            true_level = int(row[LABEL_COLUMN])
            pred_level, distances = predict_level_by_distribution(bundle_fold, row)

            y_true.append(true_level)
            y_pred.append(pred_level)

            dist_row = {
                "fold": fold,
                "row_index": int(idx),
                "true_level": true_level,
                "predicted_level_by_distribution": pred_level,
            }
            for level, dist in distances.items():
                dist_row[f"distance_level_{level}"] = dist
            distance_rows.append(dist_row)

            # Coverage: does the real validation parameter fall inside the learned
            # class range of its true level?
            if true_level in bundle_fold["class_models"]:
                stats = bundle_fold["class_models"][true_level]["stats"]
                for col in PARAMETER_COLUMNS:
                    actual = float(row[col])
                    coverage_rows.append({
                        "fold": fold,
                        "row_index": int(idx),
                        "true_level": true_level,
                        "parameter": col,
                        "inside_q10_q90": int(stats[col]["q10"] <= actual <= stats[col]["q90"]),
                        "inside_q05_q95": int(stats[col]["q05"] <= actual <= stats[col]["q95"]),
                    })

    labels = [c for c in VALID_LEVELS if c in set(y_true)]

    cm = confusion_matrix(y_true, y_pred, labels=labels)
    cm_df = pd.DataFrame(
        cm,
        index=[f"true_{x}" for x in labels],
        columns=[f"pred_{x}" for x in labels],
    )

    report_df = pd.DataFrame(
        classification_report(
            y_true,
            y_pred,
            labels=labels,
            output_dict=True,
            zero_division=0,
        )
    ).transpose()

    metrics = {
        "cv_distribution_accuracy": float(accuracy_score(y_true, y_pred)),
        "cv_distribution_balanced_accuracy": float(balanced_accuracy_score(y_true, y_pred)),
        "cv_distribution_macro_f1": float(f1_score(y_true, y_pred, average="macro", zero_division=0)),
        "cv_distribution_weighted_f1": float(f1_score(y_true, y_pred, average="weighted", zero_division=0)),
    }

    coverage_df = pd.DataFrame(coverage_rows)
    coverage_summary = (
        coverage_df
        .groupby(["true_level", "parameter"], as_index=False)
        .agg(
            q10_q90_coverage=("inside_q10_q90", "mean"),
            q05_q95_coverage=("inside_q05_q95", "mean"),
        )
    )

    compact_coverage = (
        coverage_summary
        .groupby("true_level", as_index=False)
        .agg(
            mean_q10_q90_coverage=("q10_q90_coverage", "mean"),
            mean_q05_q95_coverage=("q05_q95_coverage", "mean"),
        )
    )

    return {
        "metrics": metrics,
        "confusion_matrix": cm_df,
        "classification_report": report_df,
        "distance_rows": pd.DataFrame(distance_rows),
        "coverage_summary": coverage_summary,
        "compact_coverage": compact_coverage,
    }


# ============================================================
# Summaries and examples
# ============================================================

def make_parameter_summary(bundle):
    rows = []

    for level in sorted(bundle["class_models"].keys()):
        model = bundle["class_models"][level]
        stats = model["stats"]

        for col in PARAMETER_COLUMNS:
            s = stats[col]
            rows.append({
                "Congestion_Class": int(level),
                "Parameter": col,
                "n_rows": int(model["n_rows"]),
                "min": s["min"],
                "q05": s["q05"],
                "q10": s["q10"],
                "q20": s["q20"],
                "median_q50": s["q50"],
                "q80": s["q80"],
                "q90": s["q90"],
                "q95": s["q95"],
                "max": s["max"],
                "mean": s["mean"],
                "std": s["std"],
            })

    return pd.DataFrame(rows)


def make_example_predictions(bundle, n_per_level=8):
    rng = np.random.default_rng(RANDOM_STATE + 999)
    rows = []

    for level in sorted(bundle["class_models"].keys()):
        for i in range(1, n_per_level + 1):
            params, source_idx = sample_parameters_for_level(bundle, level, rng, jitter_strength=0.10)
            rows.append({
                "Target_Congestion_Level": int(level),
                "Example_ID": i,
                "Source_Row_Index_Within_Level": int(source_idx),
                **params,
            })

    return pd.DataFrame(rows)


def monotonic_sanity_report(bundle):
    rows = []
    levels = sorted(bundle["class_models"].keys())

    for col in COMPLEXITY_DIRECTION_COLUMNS:
        medians = []
        for level in levels:
            stats = bundle["class_models"][level]["stats"]
            medians.append(stats[col]["q50"])

        # Count adjacent violations where higher level has lower median.
        violations = 0
        for a, b in zip(medians[:-1], medians[1:]):
            if b < a:
                violations += 1

        rows.append({
            "Parameter": col,
            "Level_Medians": str({int(level): float(med) for level, med in zip(levels, medians)}),
            "Adjacent_Monotonic_Violations": int(violations),
        })

    return pd.DataFrame(rows)


# ============================================================
# Main
# ============================================================

def main():
    OUTPUT_DIR.mkdir(parents=True, exist_ok=True)

    df = load_dataset()

    print("\n" + "=" * 80)
    print("2. Evaluate inverse model with cross-validation")
    print("=" * 80)
    print("This evaluates target-level parameter distributions, not Vivado output.")
    print("Dataset is shuffled internally; StratifiedKFold also uses shuffle=True.")

    cv_result = evaluate_inverse_cv(df)

    print("\nInverse distribution CV metrics:")
    for k, v in cv_result["metrics"].items():
        print(f"{k}: {v:.4f}")

    print("\nInverse distribution confusion matrix:")
    print(cv_result["confusion_matrix"].to_string())

    print("\nParameter coverage by level:")
    print(cv_result["compact_coverage"].to_string(index=False))

    print("\n" + "=" * 80)
    print("3. Train final inverse model on all data")
    print("=" * 80)

    bundle = train_inverse_model(df)

    joblib.dump(bundle, OUTPUT_DIR / "inverse_parameter_model_v2_bundle.joblib")

    summary_df = make_parameter_summary(bundle)
    example_df = make_example_predictions(bundle, n_per_level=8)
    monotonic_df = monotonic_sanity_report(bundle)

    summary_df.to_csv(OUTPUT_DIR / "inverse_parameter_summary.csv", index=False)
    example_df.to_csv(OUTPUT_DIR / "example_parameter_predictions.csv", index=False)
    monotonic_df.to_csv(OUTPUT_DIR / "monotonic_sanity_report.csv", index=False)

    cv_result["confusion_matrix"].to_csv(OUTPUT_DIR / "cv_distribution_confusion_matrix.csv")
    cv_result["classification_report"].to_csv(OUTPUT_DIR / "cv_distribution_classification_report.csv")
    cv_result["distance_rows"].to_csv(OUTPUT_DIR / "cv_distribution_distance_rows.csv", index=False)
    cv_result["coverage_summary"].to_csv(OUTPUT_DIR / "parameter_coverage_summary.csv", index=False)

    metrics = {
        "model_type": "inverse_empirical_parameter_distribution_v2",
        "goal": "target congestion level -> generator parameters",
        "n_rows": int(len(df)),
        "class_distribution": {
            str(int(k)): int(v)
            for k, v in df[LABEL_COLUMN].value_counts().sort_index().items()
        },
        "parameter_columns": PARAMETER_COLUMNS,
        "cv_metrics": cv_result["metrics"],
        "coverage_by_level": cv_result["compact_coverage"].to_dict(orient="records"),
        "important_note": (
            "This is an inverse parameter distribution model, not a forward classifier. "
            "The key deliverable is sampling realistic generator parameters for a requested level. "
            "CV distribution accuracy measures separability of level-wise parameter distributions only."
        ),
    }

    with open(OUTPUT_DIR / "metrics.json", "w") as f:
        json.dump(to_builtin(metrics), f, indent=4)

    print("\nExample predicted parameter sets:")
    print(example_df.to_string(index=False))

    print("\n" + "=" * 80)
    print("Done")
    print("=" * 80)
    print(f"Saved output folder: {OUTPUT_DIR.resolve()}")
    print("Main trained inverse model:")
    print(f"  {OUTPUT_DIR / 'inverse_parameter_model_v2_bundle.joblib'}")
    print("\nUseful files:")
    print(f"  {OUTPUT_DIR / 'metrics.json'}")
    print(f"  {OUTPUT_DIR / 'inverse_parameter_summary.csv'}")
    print(f"  {OUTPUT_DIR / 'example_parameter_predictions.csv'}")
    print(f"  {OUTPUT_DIR / 'cv_distribution_confusion_matrix.csv'}")
    print(f"  {OUTPUT_DIR / 'parameter_coverage_summary.csv'}")
    print(f"  {OUTPUT_DIR / 'monotonic_sanity_report.csv'}")
    print("\nThis is training only. No Verilog, constraints, or Vivado run were produced.")


if __name__ == "__main__":
    main()
