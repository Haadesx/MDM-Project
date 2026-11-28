#!/usr/bin/env python3
"""Standalone post-release forecast/evaluation runner for the frozen study.

The runner never edits config/research.json. It copies the registered config,
replaces only the extraction interval, and reuses the published cohort, fitted
heads, and pinned Timestral checkpoint.

Examples:
    PYTHONPATH=src python scripts/run_post_release_pilot.py forecast \
        --input data/post_release/history --origin 2026-10-15 --output outputs/post_release
    PYTHONPATH=src python scripts/run_post_release_pilot.py evaluate \
        --input data/post_release/labels --origin 2026-10-15 --output outputs/post_release
"""

from __future__ import annotations

import argparse
import csv
import json
import re
import sys
from datetime import date, datetime, timedelta, timezone
from math import isfinite
from pathlib import Path
from time import perf_counter
from typing import NamedTuple

ROOT = Path(__file__).resolve().parents[1]
if str(ROOT / "src") not in sys.path:
    sys.path.insert(0, str(ROOT / "src"))

from cooperalink.artifacts import (  # noqa: E402
    atomic_path,
    digest,
    file_hash,
    read_json,
    read_parquet,
    write_json,
    write_parquet,
)
from cooperalink.domain import CoverageError, DataContractError  # noqa: E402
from cooperalink.evaluation import (  # noqa: E402
    FORECAST_MODELS,
    RESEARCH_MODELS,
    TOPOLOGY_MODEL,
    _measure,
    _paired,
    _summarize,
)
from cooperalink.features import FeaturePanel  # noqa: E402
from cooperalink.models import forecast_classical, load_timestral  # noqa: E402
from cooperalink.pipeline import DIRECT, STATIC, apply_head  # noqa: E402
from cooperalink.source import local_input  # noqa: E402
from cooperalink.temporal import date_window  # noqa: E402
from cooperalink.universe import candidate_pairs  # noqa: E402

FIRST_ORIGIN = date(2026, 10, 15)
HISTORY_DAYS = 119
HORIZON = 30
PUBLISHED = ROOT / "outputs/research_top30_final"
PROBABILITY_MODELS = (STATIC, *FORECAST_MODELS)
FITTED_MODELS = (STATIC, *FORECAST_MODELS)
HASH = re.compile(r"[0-9a-f]{64}")


class Published(NamedTuple):
    root: Path
    manifest: dict
    manifest_sha256: str
    countries: tuple[str, ...]
    pairs: tuple[tuple[str, str], ...]
    heads: dict[str, dict]
    head_files: dict[str, str]
    timestral_backend: dict


def parse_origin(value: str) -> date:
    try:
        origin = date.fromisoformat(value)
    except ValueError as exc:
        raise DataContractError(f"Origin must be YYYY-MM-DD: {value!r}") from exc
    if origin < FIRST_ORIGIN:
        raise DataContractError(
            f"First post-release checkpoint is {FIRST_ORIGIN}; got {origin}"
        )
    return origin


def history_window(origin: date) -> tuple[date, ...]:
    days = date_window(origin, HISTORY_DAYS)
    if days[0] != origin - timedelta(days=HISTORY_DAYS - 1) or days[-1] != origin:
        raise AssertionError("history window construction drift")
    return days


def label_window(origin: date) -> tuple[date, ...]:
    days = date_window(origin + timedelta(days=HORIZON), HORIZON)
    if days[0] != origin + timedelta(days=1) or days[-1] != origin + timedelta(days=HORIZON):
        raise AssertionError("label window construction drift")
    return days


def require_exact_coverage(complete, days, label: str) -> None:
    missing = sorted(set(days).difference(complete))
    if missing:
        raise CoverageError(
            f"Incomplete certified {label} coverage: {missing[0]} "
            f"({len(missing)} missing days)"
        )


def config_for_window(start: date, end_exclusive: date) -> dict:
    config = read_json(ROOT / "config/research.json")
    config["data"]["start"] = start.isoformat()
    config["data"]["end_exclusive"] = end_exclusive.isoformat()
    return config


def verify_artifact_hashes(root: Path, expected: dict[str, str]) -> None:
    for name, sha in expected.items():
        path = root / name
        if not path.is_file() or file_hash(path) != sha:
            raise DataContractError(f"Artifact hash mismatch or missing: {name}")


def verify_manifest_file(root: Path, entry: dict) -> None:
    path = root / entry["path"]
    if (
        not path.is_file()
        or path.stat().st_size != entry["bytes"]
        or file_hash(path) != entry["sha256"]
    ):
        raise DataContractError(f"Published artifact disagrees with manifest: {entry['path']}")


def load_published(root: Path = PUBLISHED) -> Published:
    manifest_path = root / "run_manifest.json"
    manifest = read_json(manifest_path)
    if manifest.get("profile") != "research_top30" or manifest.get("synthetic") is not False:
        raise DataContractError("Published run is not the fixed research_top30 profile")
    if manifest.get("candidate_count") != 435:
        raise DataContractError("Published run does not contain 435 candidate pairs")
    base_config = read_json(ROOT / "config/research.json")
    if digest(base_config) != manifest.get("config_sha256"):
        raise DataContractError("config/research.json no longer matches the published run")

    index = {entry["path"]: entry for entry in manifest["artifact_index"]}
    required = (
        "prepared.json",
        "data_fingerprints.json",
        "cohort.csv",
        "candidate_pairs.parquet",
        "fit_status.json",
        "timestral_backend.json",
        *(f"fitted/{model}.json" for model in FITTED_MODELS),
    )
    for name in required:
        if name not in index:
            raise DataContractError(f"Published manifest lacks {name}")
        verify_manifest_file(root, index[name])

    prepared = read_json(root / "prepared.json")
    fingerprints = read_json(root / "data_fingerprints.json")
    if prepared["cohort_hash"] != manifest["cohort_sha256"]:
        raise DataContractError("Published cohort hash disagrees with manifest")
    if prepared["data_hash"] != manifest["data_sha256"]:
        raise DataContractError("Published data hash disagrees with manifest")

    with (root / "cohort.csv").open(newline="", encoding="utf-8") as stream:
        selected = [
            row["country_code"]
            for row in csv.DictReader(stream)
            if row["selected"] == "True"
        ]
    countries = tuple(sorted(selected))
    if len(countries) != 30 or countries != tuple(sorted(prepared["countries"])):
        raise DataContractError("Published cohort is not the frozen 30-country roster")

    pairs = tuple(candidate_pairs(countries))
    if len(pairs) != 435:
        raise DataContractError("Frozen cohort does not produce 435 candidate pairs")
    published_pairs = tuple(
        (row["country_a"], row["country_b"])
        for row in read_parquet(root / "candidate_pairs.parquet")
    )
    if published_pairs != pairs or digest(pairs) != fingerprints["candidate_sha256"]:
        raise DataContractError("Published candidate panel disagrees with the frozen cohort")

    fit_status = read_json(root / "fit_status.json")
    if set(fit_status.get("completed", {})) != set(FITTED_MODELS):
        raise DataContractError("Published fit status is not the required frozen head set")
    by_model = {entry["model_id"]: entry for entry in manifest["models"]}
    heads, head_files = {}, {}
    for model in FITTED_MODELS:
        path = root / f"fitted/{model}.json"
        head = read_json(path)
        if head.get("model_id") != model:
            raise DataContractError(f"Fitted head has wrong model id: {model}")
        if head.get("id") != digest({k: v for k, v in head.items() if k != "id"}):
            raise DataContractError(f"Fitted head content hash is invalid: {model}")
        if fit_status["completed"].get(model) != head["id"]:
            raise DataContractError(f"Fitted head disagrees with fit status: {model}")
        if by_model.get(model, {}).get("fitted_id") != head["id"]:
            raise DataContractError(f"Fitted head disagrees with manifest: {model}")
        if by_model[model].get("status") != "complete":
            raise DataContractError(f"Published model is not complete: {model}")
        years = head["provenance"].get("years")
        expected_years = [2021, 2022] if model == STATIC else [2023]
        if years != expected_years:
            raise DataContractError(f"Fitted head used the wrong years: {model}")
        heads[model] = head
        head_files[model] = file_hash(path)

    backend = read_json(root / "timestral_backend.json")
    for model in ("timestral_count_only", "timestral_graph"):
        fitted_backend = heads[model]["provenance"]["backend"]
        for key in (
            "checkpoint",
            "source_revision",
            "weights_revision",
            "sha256",
            "symmetric_averaging",
            "clip_nonnegative",
            "dtype",
        ):
            if fitted_backend.get(key) != backend.get(key):
                raise DataContractError(f"Timestral head checkpoint mismatch: {model}/{key}")

    return Published(
        root=root,
        manifest=manifest,
        manifest_sha256=file_hash(manifest_path),
        countries=countries,
        pairs=pairs,
        heads=heads,
        head_files=head_files,
        timestral_backend=backend,
    )


def load_verified_timestral(published: Published):
    adapter, actual = load_timestral()
    for key in (
        "checkpoint",
        "source_revision",
        "weights_revision",
        "sha256",
        "symmetric_averaging",
        "clip_nonnegative",
        "dtype",
    ):
        if actual.get(key) != published.timestral_backend.get(key):
            raise DataContractError(f"Installed Timestral checkpoint mismatch: {key}")
    return adapter, actual


def load_history(input_dir: Path, origin: date):
    config = config_for_window(origin - timedelta(days=HISTORY_DAYS - 1), origin + timedelta(days=1))
    events, complete, _coverage, _registry, _audit, _directions, provenance = local_input(
        input_dir, config, ROOT
    )
    source = provenance["source"]
    expected = history_window(origin)
    if source["start"] != expected[0].isoformat() or source["end_exclusive"] != (origin + timedelta(days=1)).isoformat():
        raise DataContractError(
            f"History source must cover exactly [{expected[0]}, {origin + timedelta(days=1)})"
        )
    require_exact_coverage(complete, expected, "history")
    return config, events, complete, provenance


def load_labels(input_dir: Path, origin: date, countries):
    config = config_for_window(origin + timedelta(days=1), origin + timedelta(days=HORIZON + 1))
    events, complete, _coverage, _registry, _audit, _directions, provenance = local_input(
        input_dir, config, ROOT
    )
    source = provenance["source"]
    expected = label_window(origin)
    if source["start"] != expected[0].isoformat() or source["end_exclusive"] != (origin + timedelta(days=HORIZON + 1)).isoformat():
        raise DataContractError(
            f"Label source must cover exactly [{expected[0]}, {origin + timedelta(days=HORIZON + 1)})"
        )
    if datetime.fromisoformat(source["extracted_at_utc"]).date() <= expected[-1]:
        raise CoverageError("Label extraction completed before the last target day matured")
    require_exact_coverage(complete, expected, "label")
    panel = FeaturePanel(events, countries, complete, 90, 30, HORIZON)
    return panel, provenance


def _timestral_forecasts(adapter, model, history, config):
    batch_size = config["models"]["timestral"]["batch_size"]
    rows = {"forecast": [], "raw": [], "status": [], "error": [], "n_values_clipped": [], "min_raw": []}
    for start in range(0, len(history.pairs), batch_size):
        end = min(start + batch_size, len(history.pairs))
        covariates = history.covariates[start:end] if model == "timestral_graph" else None
        result = adapter.forecast(history.counts[start:end], covariates)
        for key in rows:
            rows[key].extend(result[key])
    return rows


def _require_success(model, result):
    import numpy as np

    vectors = np.asarray(result["forecast"], dtype=float)
    if vectors.shape != (435, HORIZON):
        raise DataContractError(f"{model} returned the wrong forecast shape: {vectors.shape}")
    allowed = {"ok"} if model.startswith("timestral_") else {"ok", "constant_series"}
    bad = [
        (index, result["status"][index], result["error"][index])
        for index in range(len(vectors))
        if result["status"][index] not in allowed
        or not np.isfinite(vectors[index]).all()
        or (vectors[index] < 0).any()
    ]
    if bad:
        raise DataContractError(
            f"{model} did not produce genuine successful forecasts for {len(bad)} pairs; "
            f"first={bad[0]}"
        )
    return vectors


def build_predictions(config, published: Published, history, origin: date, run_id: str):
    models = tuple(config["models"]["required"])
    if models != tuple(RESEARCH_MODELS):
        raise DataContractError("Fixed model inventory is not the required ten models")
    config_hash = digest(config)
    direct = {
        "persistence_binary": history.recent > 0,
        "recent_count30": history.recent,
        "jaccard": history.topology[:, 0],
        "common_neighbors": history.topology[:, 1],
        "preferential_attachment": history.covariates[:, -1, 1],
    }
    activity = [
        {
            "origin": str(origin),
            "country_a": a,
            "country_b": b,
            "recent_count30": int(count),
            "active_last_30": bool(count),
        }
        for (a, b), count in zip(history.pairs, history.recent, strict=True)
    ]
    predictions, forecast_artifacts = [], {}
    adapter = checkpoint = None
    for model in models:
        elapsed = 0.0
        if model in DIRECT:
            fields = [
                {"score": float(value), "probability": None, "status": "ok",
                 "error_reason": None, "mapper_id": None, "runtime_seconds": 0.0}
                for value in direct[model]
            ]
        elif model == STATIC:
            head = published.heads[model]
            values = apply_head(head, history.topology)
            fields = [
                {"score": float(value), "probability": float(value), "status": "ok",
                 "error_reason": None, "mapper_id": None, "runtime_seconds": 0.0}
                for value in values
            ]
        else:
            head = published.heads[model]
            before = perf_counter()
            if model in ("arima", "prophet"):
                result = forecast_classical(
                    model, history.counts, history.origin, seed=config["random_seed"]
                )
            else:
                if adapter is None:
                    adapter, checkpoint = load_verified_timestral(published)
                result = _timestral_forecasts(adapter, model, history, config)
            elapsed = perf_counter() - before
            vectors = _require_success(model, result)
            values = apply_head(head, vectors)
            fields = [
                {
                    "score": float(value),
                    "probability": float(value),
                    "status": result["status"][index],
                    "error_reason": result["error"][index],
                    "mapper_id": head["id"],
                    "runtime_seconds": elapsed / len(vectors),
                }
                for index, value in enumerate(values)
            ]
            forecast_artifacts[model] = [
                {
                    "origin": str(origin),
                    "model_id": model,
                    "country_a": a,
                    "country_b": b,
                    "input_hash": history.hash,
                    "synthetic": False,
                    "status": result["status"][index],
                    "raw_forecast": result["raw"][index].tolist(),
                    "forecast": vectors[index].tolist(),
                    "n_values_clipped": int(result["n_values_clipped"][index]),
                    "min_raw": result["min_raw"][index],
                    "runtime_seconds": elapsed / len(vectors),
                    "error_reason": result["error"][index],
                    "mapper_id": head["id"],
                    "raw_forecast_scope": (
                        "returned_after_backend_clipping"
                        if model.startswith("timestral_")
                        else "returned_before_adapter_clipping"
                    ),
                }
                for index, (a, b) in enumerate(history.pairs)
            ]
        for (a, b), field in zip(history.pairs, fields, strict=True):
            predictions.append(
                {
                    "schema_version": "1.0.0",
                    "run_id": run_id,
                    "origin": str(origin),
                    "model_id": model,
                    "country_a": a,
                    "country_b": b,
                    "synthetic": False,
                    "score": field["score"],
                    "probability": field["probability"],
                    "status": field["status"],
                    "error_reason": field["error_reason"],
                    "mapper_id": field["mapper_id"],
                    "runtime_seconds": field["runtime_seconds"],
                    "input_hash": history.hash,
                    "configuration_hash": config_hash,
                }
            )
    return predictions, activity, forecast_artifacts, checkpoint


def validate_prediction_panel(rows, receipt, published: Published) -> None:
    models = tuple(receipt["models"])
    if models != tuple(RESEARCH_MODELS):
        raise DataContractError("Forecast receipt must list all ten registered models")
    origin = receipt["origin"]
    expected = {(model, pair) for model in models for pair in published.pairs}
    seen = set()
    for row in rows:
        model = row.get("model_id")
        pair = (row.get("country_a"), row.get("country_b"))
        key = (model, pair)
        if key not in expected or key in seen:
            raise DataContractError(f"Unexpected or duplicate prediction key: {key}")
        if (
            row.get("schema_version") != "1.0.0"
            or row.get("synthetic") is not False
            or row.get("origin") != origin
            or row.get("run_id") != receipt["run_id"]
            or row.get("configuration_hash") != receipt["configuration_sha256"]
        ):
            raise DataContractError(f"Prediction provenance mismatch for {key}")
        for field in ("input_hash", "configuration_hash"):
            if not isinstance(row.get(field), str) or not HASH.fullmatch(row[field]):
                raise DataContractError(f"Invalid prediction {field} for {key}")
        status = row.get("status")
        if status != "ok" and not (status == "constant_series" and model in ("arima", "prophet")):
            raise DataContractError(f"Unsuccessful saved prediction for {key}: {status}")
        score = row.get("score")
        if not isinstance(score, (int, float)) or isinstance(score, bool) or not isfinite(score):
            raise DataContractError(f"Invalid saved score for {key}")
        probability = row.get("probability")
        if model in PROBABILITY_MODELS:
            if (
                not isinstance(probability, (int, float))
                or isinstance(probability, bool)
                or not 0 <= probability <= 1
                or not 0 <= score <= 1
                or abs(score - probability) > 1e-12
            ):
                raise DataContractError(f"Probability contract failed for {key}")
            if model in FORECAST_MODELS and row.get("mapper_id") != published.heads[model]["id"]:
                raise DataContractError(f"Forecast mapper identity disagrees with the frozen head for {key}")
        elif probability is not None or row.get("mapper_id") is not None:
            raise DataContractError(f"Direct model reported a probability for {key}")
        seen.add(key)
    if seen != expected or len(rows) != len(expected):
        raise DataContractError("Saved forecast is not the complete 10-model x 435-pair panel")


def validate_activity(rows, receipt, published: Published) -> None:
    if tuple((row.get("country_a"), row.get("country_b")) for row in rows) != published.pairs:
        raise DataContractError("Saved activity does not match the frozen pair order")
    for row in rows:
        count = row.get("recent_count30")
        if (row.get("origin") != receipt["origin"] or type(count) is not int
                or count < 0 or row.get("active_last_30") is not bool(count)):
            raise DataContractError(f"Invalid activity record for {row.get('country_a')}, {row.get('country_b')}")


def verify_forecast_receipt(output: Path, origin: date, published_root: Path = PUBLISHED):
    path = output / "forecast_receipt.json"
    if not path.is_file():
        raise DataContractError("Existing predictions have no forecast_receipt.json")
    receipt = read_json(path)
    if receipt.get("mode") != "post_release_forecast" or receipt.get("origin") != str(origin):
        raise DataContractError("Existing forecast receipt is for a different run or origin")
    if receipt.get("first_allowed_origin") != str(FIRST_ORIGIN):
        raise DataContractError("Existing forecast receipt has the wrong origin floor")
    published = load_published(published_root)
    if receipt["published"]["manifest_sha256"] != published.manifest_sha256:
        raise DataContractError("Existing forecast used a different published manifest")
    verify_artifact_hashes(output, receipt["artifacts"])
    for model, record in receipt["heads"].items():
        if published.heads[model]["id"] != record["id"]:
            raise DataContractError(f"Existing forecast head changed: {model}")
    predictions = read_parquet(output / "predictions.parquet")
    activity = read_parquet(output / "activity.parquet")
    validate_prediction_panel(predictions, receipt, published)
    validate_activity(activity, receipt, published)
    return receipt, predictions, activity, published


def run_forecast(input_dir: Path, origin: date, output: Path, published_root: Path) -> dict:
    if (output / "predictions.parquet").exists():
        receipt, _rows, _activity, _published = verify_forecast_receipt(
            output, origin, published_root
        )
        return {
            "status": "existing",
            "origin": str(origin),
            "output": str(output),
            "predictions_sha256": receipt["artifacts"]["predictions.parquet"],
        }

    published = load_published(published_root)
    config, events, complete, provenance = load_history(input_dir, origin)
    panel = FeaturePanel(events, published.countries, complete, 90, 30, HORIZON)
    if panel.pairs != published.pairs:
        raise DataContractError("History input produced a different candidate panel")
    history = panel.history(origin)

    run_id = output.name
    predictions, activity, forecast_artifacts, checkpoint = build_predictions(
        config, published, history, origin, run_id
    )

    output.mkdir(parents=True, exist_ok=True)
    write_json(output / "resolved_config.json", config)
    write_parquet(output / "predictions.parquet", predictions)
    write_parquet(output / "activity.parquet", activity)
    for model, rows in forecast_artifacts.items():
        write_parquet(output / f"forecasts/test_{model}.parquet", rows)

    artifacts = {
        "resolved_config.json": file_hash(output / "resolved_config.json"),
        "predictions.parquet": file_hash(output / "predictions.parquet"),
        "activity.parquet": file_hash(output / "activity.parquet"),
    }
    for model in forecast_artifacts:
        name = f"forecasts/test_{model}.parquet"
        artifacts[name] = file_hash(output / name)

    receipt = {
        "schema_version": "1.0.0",
        "mode": "post_release_forecast",
        "run_id": run_id,
        "origin": str(origin),
        "first_allowed_origin": str(FIRST_ORIGIN),
        "created_at": datetime.now(timezone.utc).isoformat(),
        "history": {
            "start": str(history_window(origin)[0]),
            "end_exclusive": str(origin + timedelta(days=1)),
            "days": HISTORY_DAYS,
            "sha256": history.hash,
            "source": provenance["source"],
            "files": provenance["files"],
            "registry": provenance["registry"],
        },
        "labels": {
            "start": str(origin + timedelta(days=1)),
            "end_exclusive": str(origin + timedelta(days=HORIZON + 1)),
            "days": HORIZON,
        },
        "published": {
            "manifest_sha256": published.manifest_sha256,
            "base_config_sha256": published.manifest["config_sha256"],
            "cohort_sha256": published.manifest["cohort_sha256"],
            "candidate_count": len(published.pairs),
        },
        "configuration_sha256": digest(config),
        "cohort": list(published.countries),
        "models": list(config["models"]["required"]),
        "pair_count": len(published.pairs),
        "row_count": len(predictions),
        "heads": {
            model: {
                "id": published.heads[model]["id"],
                "file_sha256": published.head_files[model],
                "provenance": published.heads[model]["provenance"],
            }
            for model in FITTED_MODELS
        },
        "checkpoint": checkpoint,
        "artifacts": artifacts,
    }
    write_json(output / "forecast_receipt.json", receipt)
    return {
        "status": "complete",
        "origin": str(origin),
        "output": str(output),
        "rows": len(predictions),
        "models": len(receipt["models"]),
        "pairs": len(published.pairs),
        "predictions_sha256": artifacts["predictions.parquet"],
    }


def score_panel(rows, activity, labels, origin: date, published: Published, config, run_id):
    models = tuple(config["models"]["required"])
    k_values = tuple(config["evaluation"]["k_values"])
    label_by_pair = dict(zip(published.pairs, labels, strict=True))
    active_by_pair = {
        (row["country_a"], row["country_b"]): bool(row["active_last_30"])
        for row in activity
    }
    joined = [
        row
        | {
            "label": int(label_by_pair[(row["country_a"], row["country_b"])]),
            "active_last_30": active_by_pair[(row["country_a"], row["country_b"])],
        }
        for row in rows
    ]

    metrics = []
    for model in models:
        group = [row for row in joined if row["model_id"] == model]
        for name, selected in (
            ("all_pairs", group),
            ("active_last_30", [row for row in group if row["active_last_30"]]),
            ("inactive_last_30", [row for row in group if not row["active_last_30"]]),
        ):
            common = {"run_id": run_id, "model_id": model, "origin": str(origin), "slice": name}
            metrics.extend(
                _measure(
                    selected,
                    common,
                    k_values,
                    published.countries,
                    model in PROBABILITY_MODELS,
                )
            )

    primary = [row for row in metrics if row["slice"] == "all_pairs"]
    positive = int(sum(labels))
    active = int(sum(row["active_last_30"] for row in activity))
    origin_activity = [
        {
            "run_id": run_id,
            "origin": str(origin),
            "candidate_count": len(published.pairs),
            "positive_count": positive,
            "negative_count": len(published.pairs) - positive,
            "positive_prevalence": positive / len(published.pairs),
            "active_count": active,
            "activity_rate": active / len(published.pairs),
        }
    ]
    return {
        "metrics_by_origin": primary,
        "conditional_slices": [row for row in metrics if row["slice"] != "all_pairs"],
        "metrics_summary": _summarize(metrics),
        "paired_comparisons": _paired(primary, models, [str(origin)], run_id),
        "origin_activity": origin_activity,
    }, joined


def run_evaluate(input_dir: Path, origin: date, output: Path, published_root: Path) -> dict:
    receipt, rows, activity, published = verify_forecast_receipt(
        output, origin, published_root
    )
    panel, provenance = load_labels(input_dir, origin, published.countries)
    if panel.pairs != published.pairs:
        raise DataContractError("Label input produced a different candidate panel")
    counts = panel.future_counts(origin)
    labels = (counts > 0).astype(int).tolist()

    config = read_json(ROOT / "config/research.json")
    tables, joined = score_panel(rows, activity, labels, origin, published, config, receipt["run_id"])

    label_rows = [
        {
            "origin": str(origin),
            "country_a": a,
            "country_b": b,
            "future_count": int(count),
            "label": int(label),
            "active_last_30": bool(active_row["active_last_30"]),
            "synthetic": False,
        }
        for (a, b), count, label, active_row in zip(
            published.pairs, counts, labels, activity, strict=True
        )
    ]
    write_parquet(output / "labels.parquet", label_rows)
    names = {
        "metrics_by_origin.csv": tables["metrics_by_origin"],
        "conditional_slices.csv": tables["conditional_slices"],
        "metrics_summary.csv": tables["metrics_summary"],
        "paired_comparisons.csv": tables["paired_comparisons"],
        "origin_activity.csv": tables["origin_activity"],
    }
    for name, table in names.items():
        with atomic_path(output / name) as path, path.open("w", newline="", encoding="utf-8") as stream:
            writer = csv.DictWriter(stream, table[0], lineterminator="\n")
            writer.writeheader()
            writer.writerows(table)

    artifacts = {
        "labels.parquet": file_hash(output / "labels.parquet"),
        **{name: file_hash(output / name) for name in names},
    }
    evaluation = {
        "schema_version": "1.0.0",
        "mode": "post_release_evaluation",
        "run_id": receipt["run_id"],
        "origin": str(origin),
        "created_at": datetime.now(timezone.utc).isoformat(),
        "forecast_receipt_sha256": file_hash(output / "forecast_receipt.json"),
        "forecast": {
            "predictions_sha256": receipt["artifacts"]["predictions.parquet"],
            "activity_sha256": receipt["artifacts"]["activity.parquet"],
            "artifacts": receipt["artifacts"],
        },
        "labels": {
            "start": str(label_window(origin)[0]),
            "end_exclusive": str(origin + timedelta(days=HORIZON + 1)),
            "days": HORIZON,
            "sha256": digest(labels),
            "source": provenance["source"],
            "files": provenance["files"],
            "registry": provenance["registry"],
        },
        "counts": {
            "candidate_count": len(published.pairs),
            "positive_count": int(sum(labels)),
            "negative_count": len(published.pairs) - int(sum(labels)),
            "active_count": int(sum(row["active_last_30"] for row in activity)),
            "row_count": len(joined),
            "models": len(receipt["models"]),
        },
        "artifacts": artifacts,
    }
    write_json(output / "post_release_evaluation.json", evaluation)
    return {
        "status": "complete",
        "origin": str(origin),
        "output": str(output),
        "rows": len(joined),
        "positive_count": evaluation["counts"]["positive_count"],
        "candidate_count": len(published.pairs),
        "metrics": artifacts,
    }


def main(argv=None) -> int:
    parser = argparse.ArgumentParser(prog="run_post_release_pilot")
    commands = parser.add_subparsers(dest="command", required=True)
    for name in ("forecast", "evaluate"):
        sub = commands.add_parser(name)
        sub.add_argument("--input", type=Path, required=True)
        sub.add_argument("--origin", default=str(FIRST_ORIGIN))
        sub.add_argument("--output", type=Path, required=True)
        sub.add_argument("--published", type=Path, default=PUBLISHED)
    args = parser.parse_args(argv)
    try:
        origin = parse_origin(args.origin)
        if args.command == "forecast":
            result = run_forecast(args.input, origin, args.output, args.published)
        else:
            result = run_evaluate(args.input, origin, args.output, args.published)
    except (DataContractError, CoverageError, RuntimeError, OSError, ValueError, ImportError) as exc:
        print(json.dumps({"status": "blocked", "detail": str(exc), "error_type": type(exc).__name__}))
        return 1
    print(json.dumps(result, sort_keys=True))
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
