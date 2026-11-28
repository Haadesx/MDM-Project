"""Verify the completed pilot export and certify separate history and label inputs."""

import argparse
import csv
from collections import Counter
from datetime import date, datetime, timedelta
from pathlib import Path

from cooperalink.artifacts import atomic_path, file_hash, read_json, write_csv, write_json


FIELDS = ("GlobalEventID", "SQLDATE", "DATEADDED", "Actor1CountryCode", "Actor2CountryCode", "EventCode")


def certify_export(source, receipt, output, history_origin=None):
    origin = date.fromisoformat(receipt["origin"])
    start = origin - timedelta(days=118)
    split = origin + timedelta(days=1)
    end = origin + timedelta(days=31)
    if (receipt["status"] != "Query completed" or receipt["start"] != str(start)
            or receipt["end_exclusive"] != str(end) or not receipt["job_id"] or not receipt["query"]):
        raise ValueError("A completed query receipt for the entire 149-day interval is required")
    finished = datetime.fromisoformat(receipt["finished_at_utc"])
    if finished.utcoffset() != timedelta(0) or finished.date() < end:
        raise ValueError("Query must have completed in UTC after the requested dates matured")
    if file_hash(source) != receipt["csv_sha256"]:
        raise ValueError("Downloaded CSV SHA-256 differs from the recorded snapshot")

    windows = {"history": (start, split), "labels": (split, end)}
    if history_origin is not None:
        history_start, history_end = history_origin - timedelta(days=118), history_origin + timedelta(days=1)
        if not start <= history_start < history_end <= end:
            raise ValueError("Requested history extends outside the certified query interval")
        windows = {"history": (history_start, history_end)}

    parts = {name: [] for name in windows}
    counts = Counter()
    with source.open(newline="", encoding="utf-8-sig") as stream:
        reader = csv.DictReader(stream)
        if tuple(reader.fieldnames or ()) != FIELDS:
            raise ValueError("Unexpected GDELT query result columns")
        for row in reader:
            stamp = row.get("DATEADDED") or ""
            if row.keys() != set(FIELDS) or None in row.values() or row["EventCode"] != "061" or len(stamp) != 14:
                raise ValueError(f"Invalid extract record on line {reader.line_num}")
            day = datetime.strptime(stamp, "%Y%m%d%H%M%S").date()
            if not start <= day < end:
                raise ValueError(f"DATEADDED outside the completed query interval on line {reader.line_num}")
            counts[day] += 1
            for name, (first, last) in windows.items():
                if first <= day < last:
                    parts[name].append(row)
    total = counts.total()
    if total != receipt["result_rows"]:
        raise ValueError(f"CSV has {total} rows, completed job reports {receipt['result_rows']}")
    if file_hash(source) != receipt["csv_sha256"]:
        raise ValueError("Downloaded CSV changed during certification")

    snapshot = f"bigquery:{receipt['job_id']}"
    for name, (first, last) in windows.items():
        directory = output / name
        export = directory / "events.csv"
        with atomic_path(export) as path, path.open("w", newline="", encoding="utf-8") as stream:
            writer = csv.DictWriter(stream, FIELDS, lineterminator="\n")
            writer.writeheader()
            writer.writerows(parts[name])
        write_csv(directory / "coverage.csv", [
            {"date": str(day), "status": "complete", "evidence_kind": "bigquery_completed_query_full_result",
             "evidence_id": receipt["job_id"], "extraction_start_utc": f"{start}T00:00:00Z",
             "extraction_end_utc": f"{end}T00:00:00Z", "source_row_count": counts[day],
             "eligible_row_count": "", "expected_parts": "", "received_parts": "",
             "source_snapshot_id": snapshot, "notes": "Complete relative to the queried GDELT 2.0 table."}
            for offset in range((last - first).days) for day in (first + timedelta(days=offset),)
        ])
        write_json(directory / "source.json", {
            "dataset": "GDELT 2.0 Events", "synthetic": False, "snapshot": snapshot,
            "start": str(first), "end_exclusive": str(last), "extracted_at_utc": receipt["finished_at_utc"],
            "extraction_scope": f"{receipt['query']}\nLocal partition by UTC DATEADDED in [{first}, {last}).",
            "coverage": "coverage.csv", "job_receipt": receipt,
            "files": [{"path": export.name, "delimiter": ",", "sha256": file_hash(export)}],
        })
    return {f"{name}_rows": len(rows) for name, rows in parts.items()}


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--csv", type=Path, required=True)
    parser.add_argument("--receipt", type=Path, required=True)
    parser.add_argument("--output", type=Path, required=True)
    parser.add_argument("--history-origin", type=date.fromisoformat,
                        help="Certify history only for a cutoff within the downloaded interval.")
    args = parser.parse_args()
    print(certify_export(args.csv, read_json(args.receipt), args.output, args.history_origin))


if __name__ == "__main__":
    main()
