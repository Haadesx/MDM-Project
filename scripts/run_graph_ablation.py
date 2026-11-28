"""Compare history-only and history-plus-graph logistic models on the accepted run."""

import argparse
from importlib.metadata import version
from pathlib import Path
from statistics import mean

import numpy as np
import pandas as pd

from cooperalink.artifacts import atomic_path, file_hash, read_json, write_json
from cooperalink.domain import Prediction
from cooperalink.metrics import average_precision
from cooperalink.models import _fit, _pipeline


ROOT = Path(__file__).resolve().parents[1]
RUN = ROOT / "outputs/research_top30_final"
OUTPUT = ROOT / "outputs/research_top30_graph_ablation"
PAIR_COLUMNS = ["country_a", "country_b"]
GRAPH_COLUMNS = ["jaccard", "common_neighbors", "preferential_attachment", "min_degree", "max_degree"]
INPUTS = ("candidate_pairs.parquet", "daily_counts.parquet", "daily_graph_features.parquet",
          "labels.parquet", "origins.csv")
SLICES = ("all_pairs", "active_last_30", "inactive_last_30")


def history_features(counts, origin):
    days = pd.date_range(end=origin, periods=90).strftime("%Y-%m-%d")
    window = counts.reindex(days).to_numpy()
    if not np.isfinite(window).all():
        raise ValueError(f"Incomplete 90-day history at {origin}")
    recent = window[-30:].sum(axis=0)
    seen = window[::-1] > 0
    recency = np.where(seen.any(axis=0), seen.argmax(axis=0), 90)
    return np.column_stack((np.log1p(recent), np.log1p(window.sum(axis=0)), recency)), recent > 0


def run_ablation(run, output):
    if output.resolve().is_relative_to(run.resolve()):
        raise ValueError("Store the ablation outside the accepted run directory")
    manifest = read_json(run / "run_manifest.json")
    if manifest["synthetic"] or not read_json(run / "completion.json")["research_complete"]:
        raise ValueError("Expected a completed real research run")
    published_hashes = {item["path"]: item["sha256"] for item in manifest["artifact_index"]}
    input_hashes = {name: file_hash(run / name) for name in INPUTS}
    for name, sha256 in input_hashes.items():
        if sha256 != published_hashes.get(name):
            raise ValueError(f"Run fingerprint mismatch for {name}")

    pairs = pd.MultiIndex.from_frame(pd.read_parquet(run / "candidate_pairs.parquet")[PAIR_COLUMNS]).sort_values()
    counts = pd.read_parquet(run / "daily_counts.parquet").pivot(index="day", columns=PAIR_COLUMNS, values="count")
    if len(pairs) != 435 or not pairs.is_unique or not counts.columns.sort_values().equals(pairs):
        raise ValueError("Expected the complete 435-pair candidate panel")
    counts = counts.reindex(columns=pairs)
    graph = pd.read_parquet(run / "daily_graph_features.parquet").set_index(["day", *PAIR_COLUMNS])
    labels = pd.read_parquet(run / "labels.parquet").set_index(["origin", *PAIR_COLUMNS])
    origins = pd.read_csv(run / "origins.csv")
    fit_origins = origins.loc[origins["role"].isin(["train", "validation"]), "origin"]
    test_origins = origins.loc[origins["role"] == "test", "origin"]
    if len(fit_origins) != 24 or len(test_origins) != 12:
        raise ValueError("Expected 24 fitting and 12 test origins")

    def design(origin):
        history, active = history_features(counts, origin)
        topology = graph.loc[origin, GRAPH_COLUMNS].reindex(pairs).to_numpy(dtype=float, copy=True)
        if not np.isfinite(topology).all():
            raise ValueError(f"Incomplete topology at {origin}")
        topology[:, 2] = np.log1p(topology[:, 2])
        return history, np.column_stack((history, topology)), active

    def truth(origin):
        values = labels.loc[origin, "label"].reindex(pairs).to_numpy()
        if not np.isin(values, [0, 1]).all():
            raise ValueError(f"Incomplete binary labels at {origin}")
        return values.astype(int)

    fit_history, fit_graph, _ = zip(*(design(origin) for origin in fit_origins), strict=True)
    fit_labels = np.concatenate([truth(origin) for origin in fit_origins])
    history_model = _fit(_pipeline(1), np.concatenate(fit_history), fit_labels)
    graph_model = _fit(_pipeline(1), np.concatenate(fit_graph), fit_labels)
    paired = []
    for origin in test_origins:
        history, topology, active = design(origin)
        history_scores = history_model.predict_proba(history)[:, 1]
        graph_scores = graph_model.predict_proba(topology)[:, 1]
        labels_at_origin = truth(origin)
        for name, mask in zip(SLICES, (np.ones(len(pairs), dtype=bool), active, ~active), strict=True):
            history_ap, graph_ap = (
                average_precision([Prediction(pair, score, label) for pair, score, label in
                                   zip(pairs[mask], scores[mask], labels_at_origin[mask], strict=True)])
                for scores in (history_scores, graph_scores)
            )
            paired.append({"origin": origin, "slice": name, "candidates": int(mask.sum()),
                           "positives": int(labels_at_origin[mask].sum()), "history_ap": history_ap.value,
                           "history_graph_ap": graph_ap.value,
                           "graph_delta": None if history_ap.value is None else graph_ap.value - history_ap.value,
                           "undefined_reason": history_ap.reason or ""})

    summary = []
    for name in SLICES:
        rows = [row for row in paired if row["slice"] == name]
        valid = [row for row in rows if row["graph_delta"] is not None]
        summary.append({"slice": name, "windows": len(rows), "valid_windows": len(valid),
                        "candidates": sum(row["candidates"] for row in rows),
                        "positives": sum(row["positives"] for row in rows),
                        **{key: mean(row[key] for row in valid) if valid else None
                           for key in ("history_ap", "history_graph_ap", "graph_delta")},
                        "windows_graph_improved": sum(row["graph_delta"] > 0 for row in valid)})

    for filename, rows in (("paired_by_origin.csv", paired), ("summary.csv", summary)):
        with atomic_path(output / filename) as path:
            pd.DataFrame(rows).to_csv(path, index=False, lineterminator="\n")
    write_json(output / "method.json", {"source_run": manifest["run_id"], "input_sha256": input_hashes,
                "script_sha256": file_hash(Path(__file__)), "exploratory": True, "fit_years": [2021, 2022],
                "test_year": 2024, "logistic_c": 1, "sklearn": version("scikit-learn")})


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--output", type=Path, default=OUTPUT)
    args = parser.parse_args()
    run_ablation(RUN, args.output)
    print(args.output.resolve())


if __name__ == "__main__":
    main()
