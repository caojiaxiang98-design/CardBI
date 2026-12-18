"""Explicit, source-free report recovery from retained local export observations.

No database connection, receipt, task status mutation or CLI launch exists here.
"""

import argparse
from datetime import UTC, datetime
import hashlib
import json
from pathlib import Path

from cardbi.local_validation.observed_export import load_observed_export
from cardbi.local_validation.observed_rendering import render_observed_report
from cardbi.local_validation.observed_report import build_observed_report


def recover_observed_report(
    evidence_directory: Path, *, expected_output: Path, destination: Path
) -> Path:
    """Write a new review artifact, leaving original evidence and reports intact."""
    observed = load_observed_export(evidence_directory, expected_output=expected_output)
    classified = observed.classification
    model = build_observed_report(
        classified.accepted_records, observed.batch, raw_sha256=observed.raw_sha256,
        attempt_id=observed.attempt_id, raw_count=observed.returned_rows,
        duplicate_count=classified.duplicate_count, conflict_count=classified.conflict_count,
        quarantined_count=classified.quarantined_count,
    )
    model["generated_at_utc"] = datetime.now(UTC).isoformat()
    html = render_observed_report(model)
    payload = json.dumps(model, ensure_ascii=False, allow_nan=False, sort_keys=True).encode()
    if len(html) > 32 * 1024 * 1024 or len(payload) > 16 * 1024 * 1024:
        raise ValueError("OBSERVED_REPORT_TOO_LARGE")
    # An exclusive new directory is the only write target. No retry or overwriting.
    destination.mkdir(parents=False, exist_ok=False)
    for name, data in (("report.html", html), ("observations.json", payload)):
        with (destination / name).open("xb") as stream:
            stream.write(data)
    manifest = {"schema": "cardbi.observed-report-artifact.v1", "coverage": "unverified",
                "review_contract": "cardbi.observed-report-reviewed.v1",
                "nonformal": True, "raw_sha256": observed.raw_sha256,
                "report_sha256": hashlib.sha256(html).hexdigest(),
                "observations_sha256": hashlib.sha256(payload).hexdigest()}
    with (destination / "manifest.json").open("x", encoding="utf-8") as stream:
        json.dump(manifest, stream, ensure_ascii=False, sort_keys=True)
    return destination / "report.html"


def main() -> None:
    parser = argparse.ArgumentParser(description="Generate a nonformal observed-record HTML only")
    parser.add_argument("--evidence-directory", required=True, type=Path)
    parser.add_argument("--requested-output", required=True, type=Path)
    parser.add_argument("--destination", required=True, type=Path)
    args = parser.parse_args()
    recover_observed_report(args.evidence_directory, expected_output=args.requested_output,
                            destination=args.destination)
    print("OBSERVED_REPORT_CREATED_COVERAGE_UNVERIFIED")


if __name__ == "__main__":
    main()
