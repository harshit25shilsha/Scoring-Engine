import argparse
import asyncio
import csv
import json
import sys
from pathlib import Path

from sqlalchemy import select, tuple_

from app.database.models import CandidateJobScore
from app.database.postgres import PostgresSessionLocal


DEFAULT_DATASET = Path(__file__).with_name("validation_candidates.csv")


def load_validation_data(dataset_path: Path) -> list[dict]:
    required_columns = {"job_id", "candidate_id", "human_label", "min", "max"}
    entries = []
    seen_pairs = set()

    with dataset_path.open("r", newline="", encoding="utf-8") as file:
        reader = csv.DictReader(file)
        missing_columns = required_columns.difference(reader.fieldnames or [])
        if missing_columns:
            raise ValueError(
                f"Dataset is missing columns: {', '.join(sorted(missing_columns))}"
            )

        for line_number, row in enumerate(reader, start=2):
            try:
                entry = {
                    "job_id": int(row["job_id"]),
                    "candidate_id": int(row["candidate_id"]),
                    "human_label": row["human_label"].strip().lower(),
                    "min": float(row["min"]),
                    "max": float(row["max"]),
                }
            except (TypeError, ValueError) as exc:
                raise ValueError(
                    f"Invalid value in {dataset_path} at line {line_number}"
                ) from exc

            pair = (entry["job_id"], entry["candidate_id"])
            if pair in seen_pairs:
                raise ValueError(
                    f"Duplicate job/candidate pair in dataset: {pair}"
                )
            seen_pairs.add(pair)

            if not entry["human_label"]:
                raise ValueError(
                    f"Human label is required at line {line_number}"
                )
            if entry["min"] > entry["max"]:
                raise ValueError(
                    f"Invalid range {entry['min']}-{entry['max']} at line {line_number}"
                )

            entries.append(entry)

    if not entries:
        raise ValueError("Validation dataset contains no entries")

    return entries


def evaluate_entry(entry: dict, row: CandidateJobScore | None) -> dict:
    result = {
        "job_id": entry["job_id"],
        "candidate_id": entry["candidate_id"],
        "human_label": entry["human_label"],
        "expected_range": f"{entry['min']:g}-{entry['max']:g}",
        "system_score": None,
        "within_range": False,
        "status": "missing_row",
        "gap": None,
        "predicted_label": None,
        "rule_score": None,
        "semantic_score": None,
        "skills_score": None,
        "experience_score": None,
        "education_score": None,
        "location_score": None,
    }

    if row is None:
        return result
    if row.overall_score is None:
        result["status"] = "not_scored"
        for field in (
            "rule_score",
            "semantic_score",
            "skills_score",
            "experience_score",
            "education_score",
            "location_score",
        ):
            value = getattr(row, field, None)
            result[field] = None if value is None else round(float(value), 2)
        return result

    system_score = float(row.overall_score)
    within_range = entry["min"] <= system_score <= entry["max"]

    if system_score > entry["max"]:
        gap = round(system_score - entry["max"], 1)
    elif system_score < entry["min"]:
        gap = round(entry["min"] - system_score, 1)
    else:
        gap = 0

    result.update({
        "system_score": system_score,
        "within_range": within_range,
        "status": "match" if within_range else "out_of_range",
        "gap": gap,
    })
    for field in (
        "rule_score",
        "semantic_score",
        "skills_score",
        "experience_score",
        "education_score",
        "location_score",
    ):
        value = getattr(row, field, None)
        result[field] = None if value is None else round(float(value), 2)
    return result


async def validate_scores(dataset_path: Path) -> list[dict]:
    entries = load_validation_data(dataset_path)
    pairs = [(entry["job_id"], entry["candidate_id"]) for entry in entries]

    async with PostgresSessionLocal() as db:
        result = await db.execute(
            select(CandidateJobScore).where(
                tuple_(
                    CandidateJobScore.job_id,
                    CandidateJobScore.candidate_id,
                ).in_(pairs)
            )
        )
        rows = result.scalars().all()

    rows_by_pair = {
        (row.job_id, row.candidate_id): row
        for row in rows
    }
    return [
        evaluate_entry(entry, rows_by_pair.get(
            (entry["job_id"], entry["candidate_id"])
        ))
        for entry in entries
    ]


def print_report(results: list[dict]) -> None:
    print(
        f"\n{'Job':<7} "
        f"{'ID':<6} "
        f"{'Human':<10} "
        f"{'Expected':<10} "
        f"{'System':<8} "
        f"{'Status':<15} "
        f"{'Gap'}"
    )
    print("-" * 78)

    for result in results:
        system_score = (
            f"{result['system_score']:.2f}"
            if result["system_score"] is not None
            else "-"
        )
        gap = "-" if result["gap"] is None else result["gap"]
        print(
            f"{result['job_id']:<7} "
            f"{result['candidate_id']:<6} "
            f"{result['human_label']:<10} "
            f"{result['expected_range']:<10} "
            f"{system_score:<8} "
            f"{result['status']:<15} "
            f"{gap}"
        )

    matched = sum(result["within_range"] for result in results)
    scored = sum(result["system_score"] is not None for result in results)
    missing = sum(result["status"] == "missing_row" for result in results)
    not_scored = sum(result["status"] == "not_scored" for result in results)

    print(
        f"\nOverall: {matched}/{scored} scored candidates "
        f"within expected range "
        f"({round(matched / scored * 100, 1) if scored else 0}% of scored)"
    )
    summary = calculate_summary(results, 80)
    if summary["mae_from_expected_midpoint"] is not None:
        print(
            "Distance metrics: "
            f"MAE from expected midpoint={summary['mae_from_expected_midpoint']}; "
            "mean range gap="
            f"{summary['mean_absolute_range_gap']}"
        )
    print(
        f"Dataset coverage: {scored}/{len(results)} scored "
        f"({missing} missing rows, {not_scored} with null overall_score)"
    )
    mismatch_analysis = calculate_mismatch_analysis(results)
    print(
        "\n--- Mismatch component comparison ---"
    )
    print(
        f"Mismatches: {mismatch_analysis['count']} "
        f"(above range: {mismatch_analysis['above_range']}, "
        f"below range: {mismatch_analysis['below_range']})"
    )
    component_scores = mismatch_analysis["average_component_scores"]
    print(
        "Average mismatch components: "
        + ", ".join(
            f"{field}={value if value is not None else '-'}"
            for field, value in component_scores.items()
        )
    )
    for label, label_data in mismatch_analysis["by_human_label"].items():
        print(
            f"{label}: {label_data['count']} mismatches "
            f"({label_data['above_range']} above, "
            f"{label_data['below_range']} below)"
        )

    classification = calculate_classification_metrics(results)
    if classification["accuracy"] is not None:
        print(
            "\n--- Label classification ---"
        )
        print(f"Accuracy: {classification['accuracy']:.3f}")
        for label, metrics in classification["labels"].items():
            print(
                f"{label}: precision={metrics['precision']:.3f}, "
                f"recall={metrics['recall']:.3f}, "
                f"f1={metrics['f1']:.3f}, "
                f"support={metrics['support']}"
            )
        print("Confusion matrix:")
        labels = list(classification["confusion_matrix"])
        print("            " + " ".join(f"{label:>8}" for label in labels))
        for actual in labels:
            counts = " ".join(
                f"{classification['confusion_matrix'][actual][predicted]:>8}"
                for predicted in labels
            )
            print(f"{actual:>11} {counts}")

    print("\n--- Per-job summary ---")
    job_ids = sorted({result["job_id"] for result in results})
    for job_id in job_ids:
        job_results = [
            result for result in results
            if result["job_id"] == job_id
        ]
        job_scored = [
            result for result in job_results
            if result["system_score"] is not None
        ]
        job_matched = sum(
            result["within_range"] for result in job_scored
        )
        job_missing = sum(
            result["status"] == "missing_row" for result in job_results
        )
        job_not_scored = sum(
            result["status"] == "not_scored" for result in job_results
        )
        percentage = (
            round(job_matched / len(job_scored) * 100, 1)
            if job_scored
            else 0
        )
        print(
            f"Job {job_id}: {job_matched}/{len(job_scored)} scored "
            f"within expected range ({percentage}%; "
            f"{job_missing} missing, {job_not_scored} not scored)"
        )

    for job_id in job_ids:
        print(
            f"\n--- Job {job_id}: "
            "System ranking (highest to lowest) ---"
        )
        job_results = [
            result for result in results
            if result["job_id"] == job_id
            and result["system_score"] is not None
        ]
        job_midpoints = [
            (
                float(result["expected_range"].split("-", 1)[0])
                + float(result["expected_range"].split("-", 1)[1])
            ) / 2
            for result in job_results
        ]
        correlation = spearman_correlation(
            job_midpoints,
            [result["system_score"] for result in job_results],
        )
        print(
            f"  Rank correlation vs. expected midpoint: "
            f"{correlation if correlation is not None else 'N/A'}"
        )
        for result in sorted(
            job_results,
            key=lambda item: item["system_score"],
            reverse=True,
        ):
            print(
                f"  {result['candidate_id']} "
                f"({result['system_score']:.2f}) "
                f"- human said: {result['human_label']}"
            )

        for result in job_results:
            if result["status"] == "out_of_range":
                component_scores = ", ".join(
                    f"{field}={result[field] if result[field] is not None else '-'}"
                    for field in (
                        "rule_score",
                        "semantic_score",
                        "skills_score",
                        "experience_score",
                        "education_score",
                        "location_score",
                    )
                )
                print(
                    f"  Candidate {result['candidate_id']} component scores: "
                    f"{component_scores}"
                )


def average_ranks(values: list[float]) -> list[float]:
    ranked = [0.0] * len(values)
    for index, value in enumerate(sorted(set(values))):
        positions = [
            position
            for position, candidate_value in enumerate(values)
            if candidate_value == value
        ]
        average_rank = sum(position + 1 for position in positions) / len(positions)
        for position in positions:
            ranked[position] = average_rank
    return ranked


def spearman_correlation(left: list[float], right: list[float]) -> float | None:
    if len(left) < 2:
        return None
    left_ranks = average_ranks(left)
    right_ranks = average_ranks(right)
    left_mean = sum(left_ranks) / len(left_ranks)
    right_mean = sum(right_ranks) / len(right_ranks)

    numerator = sum(
        (left_rank - left_mean) * (right_rank - right_mean)
        for left_rank, right_rank in zip(left_ranks, right_ranks)
    )
    left_variance = sum(
        (left_rank - left_mean) ** 2
        for left_rank in left_ranks
    )
    right_variance = sum(
        (right_rank - right_mean) ** 2
        for right_rank in right_ranks
    )
    denominator = (left_variance * right_variance) ** 0.5
    return round(numerator / denominator, 3) if denominator else None


def expected_midpoint(result: dict) -> float | None:
    expected_range = result.get("expected_range")
    if not expected_range:
        return None
    try:
        minimum, maximum = expected_range.split("-", 1)
        return (float(minimum) + float(maximum)) / 2
    except (TypeError, ValueError):
        return None


def calculate_mismatch_analysis(results: list[dict]) -> dict:
    mismatches = [
        result for result in results
        if result["status"] == "out_of_range"
    ]
    above = [
        result for result in mismatches
        if result["system_score"] is not None
        and result["gap"] is not None
        and result["system_score"]
        > float(result["expected_range"].split("-", 1)[1])
    ]
    below = [
        result for result in mismatches
        if result["system_score"] is not None
        and result["gap"] is not None
        and result["system_score"]
        < float(result["expected_range"].split("-", 1)[0])
    ]

    component_fields = (
        "rule_score",
        "semantic_score",
        "skills_score",
        "experience_score",
        "education_score",
        "location_score",
    )
    averages = {}
    for field in component_fields:
        values = [
            result[field]
            for result in mismatches
            if result.get(field) is not None
        ]
        averages[field] = (
            round(sum(values) / len(values), 2)
            if values
            else None
        )

    by_label = {}
    for label in sorted({result["human_label"] for result in mismatches}):
        label_mismatches = [
            result for result in mismatches
            if result["human_label"] == label
        ]
        label_above = sum(
            result["system_score"]
            > float(result["expected_range"].split("-", 1)[1])
            for result in label_mismatches
        )
        by_label[label] = {
            "count": len(label_mismatches),
            "above_range": label_above,
            "below_range": len(label_mismatches) - label_above,
        }

    return {
        "count": len(mismatches),
        "above_range": len(above),
        "below_range": len(below),
        "average_component_scores": averages,
        "by_human_label": by_label,
    }


def calculate_classification_metrics(results: list[dict]) -> dict:
    scored = [
        result for result in results
        if result["system_score"] is not None
        and result.get("human_label")
        and result.get("expected_range")
    ]
    if not scored:
        return {
            "accuracy": None,
            "labels": {},
            "confusion_matrix": {},
        }

    label_centers = {}
    for job_id in sorted({result["job_id"] for result in scored}):
        job_results = [
            result for result in scored
            if result["job_id"] == job_id
        ]
        centers = {}
        for label in sorted({result["human_label"] for result in job_results}):
            midpoints = [
                expected_midpoint(result)
                for result in job_results
                if result["human_label"] == label
            ]
            midpoints = [
                midpoint for midpoint in midpoints
                if midpoint is not None
            ]
            if midpoints:
                centers[label] = sum(midpoints) / len(midpoints)
        label_centers[job_id] = centers

    labels = sorted({
        result["human_label"]
        for result in scored
    })
    confusion = {
        actual: {predicted: 0 for predicted in labels}
        for actual in labels
    }

    for result in scored:
        centers = label_centers.get(result["job_id"], {})
        if not centers:
            continue
        predicted = min(
            centers,
            key=lambda label: abs(
                result["system_score"] - centers[label]
            ),
        )
        actual = result["human_label"]
        result["predicted_label"] = predicted
        confusion[actual][predicted] += 1

    label_metrics = {}
    correct = 0
    for label in labels:
        true_positive = confusion[label][label]
        actual_count = sum(confusion[label].values())
        predicted_count = sum(confusion[actual][label] for actual in labels)
        precision = (
            true_positive / predicted_count
            if predicted_count
            else 0
        )
        recall = (
            true_positive / actual_count
            if actual_count
            else 0
        )
        f1 = (
            2 * precision * recall / (precision + recall)
            if precision + recall
            else 0
        )
        correct += true_positive
        label_metrics[label] = {
            "precision": round(precision, 3),
            "recall": round(recall, 3),
            "f1": round(f1, 3),
            "support": actual_count,
        }

    return {
        "accuracy": round(correct / len(scored), 3),
        "labels": label_metrics,
        "confusion_matrix": confusion,
    }


def calculate_summary(results: list[dict], threshold: float) -> dict:
    scored = [
        result for result in results
        if result["system_score"] is not None
    ]
    matched = sum(result["within_range"] for result in scored)
    percentage = round(matched / len(scored) * 100, 1) if scored else 0
    missing = sum(result["status"] == "missing_row" for result in results)
    not_scored = sum(result["status"] == "not_scored" for result in results)

    per_job = []
    mae_values = []
    absolute_gaps = []
    for job_id in sorted({result["job_id"] for result in results}):
        job_results = [
            result for result in results
            if result["job_id"] == job_id
        ]
        job_scored = [
            result for result in job_results
            if result["system_score"] is not None
        ]
        job_matched = sum(result["within_range"] for result in job_scored)
        expected_midpoints = [
            midpoint
            for result in job_scored
            if (midpoint := expected_midpoint(result)) is not None
        ]
        midpoint_pairs = [
            (result, midpoint)
            for result in job_scored
            if (midpoint := expected_midpoint(result)) is not None
        ]
        mae_values.extend(
            abs(result["system_score"] - midpoint)
            for result, midpoint in midpoint_pairs
        )
        absolute_gaps.extend(
            result.get("gap") or 0
            for result in job_scored
        )
        rank_correlation = spearman_correlation(
            expected_midpoints,
            [
                result["system_score"]
                for result, _ in midpoint_pairs
            ],
        )
        per_job.append({
            "job_id": job_id,
            "matched": job_matched,
            "scored": len(job_scored),
            "percentage": (
                round(job_matched / len(job_scored) * 100, 1)
                if job_scored
                else 0
            ),
            "missing_rows": sum(
                result["status"] == "missing_row"
                for result in job_results
            ),
            "not_scored": sum(
                result["status"] == "not_scored"
                for result in job_results
            ),
            "rank_correlation": rank_correlation,
        })

    mae = round(sum(mae_values) / len(mae_values), 2) if mae_values else None
    mean_absolute_gap = (
        round(sum(absolute_gaps) / len(absolute_gaps), 2)
        if absolute_gaps
        else None
    )
    mismatch_analysis = calculate_mismatch_analysis(results)
    classification_metrics = calculate_classification_metrics(results)

    return {
        "threshold": threshold,
        "matched": matched,
        "scored": len(scored),
        "total": len(results),
        "percentage": percentage,
        "mae_from_expected_midpoint": mae,
        "mean_absolute_range_gap": mean_absolute_gap,
        "mismatch_analysis": mismatch_analysis,
        "classification_metrics": classification_metrics,
        "missing_rows": missing,
        "not_scored": not_scored,
        "passed": (
            len(scored) > 0
            and percentage >= threshold
            and missing == 0
            and not_scored == 0
        ),
        "per_job": per_job,
    }


def write_json_output(
    results: list[dict],
    summary: dict,
    output_path: Path | None,
) -> None:
    rendered = json.dumps(
        {"summary": summary, "results": results},
        indent=2,
    )
    if output_path:
        output_path.write_text(rendered + "\n", encoding="utf-8")
    else:
        print(rendered)


def write_csv_output(
    results: list[dict],
    summary: dict,
    output_path: Path | None,
) -> None:
    stream = (
        output_path.open("w", newline="", encoding="utf-8")
        if output_path
        else sys.stdout
    )
    try:
        fieldnames = [
            "job_id",
            "candidate_id",
            "human_label",
            "expected_range",
            "system_score",
            "within_range",
            "status",
            "gap",
            "predicted_label",
            "rule_score",
            "semantic_score",
            "skills_score",
            "experience_score",
            "education_score",
            "location_score",
        ]
        writer = csv.DictWriter(stream, fieldnames=fieldnames)
        writer.writeheader()
        writer.writerows(results)

        writer.writerow({})
        writer.writerow({"job_id": "SUMMARY"})
        for key in (
            "threshold",
            "matched",
            "scored",
            "total",
            "percentage",
            "missing_rows",
            "not_scored",
            "passed",
            "mae_from_expected_midpoint",
            "mean_absolute_range_gap",
            "mismatch_analysis",
            "classification_metrics",
        ):
            writer.writerow({"job_id": key, "candidate_id": summary[key]})
    finally:
        if output_path:
            stream.close()


def parse_args(argv: list[str] | None = None) -> argparse.Namespace:
    parser = argparse.ArgumentParser(
        description="Validate persisted candidate-job scores against human labels."
    )
    parser.add_argument(
        "--dataset",
        type=Path,
        default=DEFAULT_DATASET,
        help=f"CSV dataset path (default: {DEFAULT_DATASET})",
    )
    parser.add_argument(
        "--threshold",
        type=float,
        default=80.0,
        help="Minimum percentage of scored candidates within range (default: 80)",
    )
    parser.add_argument(
        "--format",
        choices=("console", "json", "csv"),
        default="console",
        help="Output format (default: console)",
    )
    parser.add_argument(
        "--output",
        type=Path,
        help="Write machine-readable output to this file",
    )
    args = parser.parse_args(argv)
    if not 0 <= args.threshold <= 100:
        parser.error("--threshold must be between 0 and 100")
    if args.output and args.format == "console":
        parser.error("--output requires --format json or --format csv")
    return args


def run(argv: list[str] | None = None) -> int:
    args = parse_args(argv)
    results = asyncio.run(validate_scores(args.dataset))
    summary = calculate_summary(results, args.threshold)

    if args.format == "json":
        write_json_output(results, summary, args.output)
    elif args.format == "csv":
        write_csv_output(results, summary, args.output)
    else:
        print_report(results)

    if summary["passed"]:
        print(
            f"\nVALIDATION PASSED: "
            f"{summary['percentage']}% >= {summary['threshold']}%"
        )
        return 0

    print(
        f"\nVALIDATION FAILED: "
        f"{summary['matched']}/{summary['scored']} scored candidates matched "
        f"({summary['percentage']}%, required {summary['threshold']}%); "
        f"{summary['missing_rows']} missing rows; "
        f"{summary['not_scored']} not scored",
        file=sys.stderr,
    )
    return 1


if __name__ == "__main__":
    raise SystemExit(run())