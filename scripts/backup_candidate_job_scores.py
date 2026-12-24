import argparse
import asyncio
import csv
from pathlib import Path

import asyncpg

from app.config.settings import get_settings


async def backup(output_path: Path) -> int:
    postgres_url = get_settings().postgres_url.replace(
        "postgresql+asyncpg://",
        "postgresql://",
        1,
    )
    connection = await asyncpg.connect(postgres_url)
    try:
        columns = [
            row["column_name"]
            for row in await connection.fetch(
                """
                SELECT column_name
                FROM information_schema.columns
                WHERE table_schema = 'public'
                  AND table_name = 'candidate_job_scores'
                ORDER BY ordinal_position
                """
            )
        ]
        rows = await connection.fetch("SELECT * FROM candidate_job_scores")
    finally:
        await connection.close()

    output_path.parent.mkdir(parents=True, exist_ok=True)
    with output_path.open("w", encoding="utf-8", newline="") as backup_file:
        writer = csv.writer(backup_file)
        writer.writerow(columns)
        writer.writerows(rows)

    return len(rows)


def parse_args() -> argparse.Namespace:
    parser = argparse.ArgumentParser(
        description="Back up candidate_job_scores to a CSV file."
    )
    parser.add_argument(
        "--output",
        type=Path,
        default=Path("backups") / "candidate_job_scores.csv",
        help="Output CSV path (default: backups/candidate_job_scores.csv).",
    )
    return parser.parse_args()


def main() -> None:
    args = parse_args()
    row_count = asyncio.run(backup(args.output))
    print(f"Backed up {row_count} rows to {args.output.resolve()}")


if __name__ == "__main__":
    main()
