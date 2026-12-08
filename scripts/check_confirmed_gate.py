#!/usr/bin/env python3
"""Require a completed scan and its persisted findings before passing the PR gate."""

import argparse
import logging
import sys
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

from CORE.engines.confirmed_tier import ConfirmedTierEngine
from DATABASE.database import Database


def count_confirmed(db, run_id, repo, pr_number):
    if run_id < 1:
        raise ValueError("Expected a positive analysis run ID")
    if not db.execute("SELECT to_regclass('verification_log') AS evidence_table", fetch=True)[0]["evidence_table"]:
        raise ValueError("Verification evidence table is missing. Apply the database migrations.")
    run = db.get_analysis_run(run_id)
    if not run or run["status"] != "completed" or (run["repo_name"], run["pr_number"]) != (repo, pr_number):
        raise ValueError(f"Run {run_id} is not a completed scan for {repo} PR #{pr_number}")
    expected = run["total_findings"]
    if not isinstance(expected, int) or expected < 0:
        raise ValueError(f"Run {run_id} has an invalid findings count")
    findings = db.get_findings(run_id=run_id, limit=expected + 1)
    if len(findings) != expected:
        raise ValueError(f"Run {run_id} recorded {expected} findings but stored {len(findings)}")
    engine = ConfirmedTierEngine()
    return sum(
        engine.classify(
            {
                **finding,
                "file": finding["file_path"],
                "tool_raw": {"tool_name": finding["tool"], **(finding["raw_output"] or {})},
            }
        ).in_confirmed_tier
        for finding in findings
    )


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--run-id-file", required=True, type=Path)
    parser.add_argument("--repo", required=True)
    parser.add_argument("--pr-number", required=True, type=int)
    args = parser.parse_args()
    try:
        run_id = int(args.run_id_file.read_text().strip())
        count = count_confirmed(Database(), run_id, args.repo, args.pr_number)
    except Exception as exc:
        logging.error("Unable to verify scan evidence: %s", exc)
        print("::error title=ACR-QA Merge Gate::Unable to verify scan evidence.", file=sys.stderr)
        return 1
    if count:
        print(f"::error title=ACR-QA Merge Gate::{count} Confirmed Tier finding(s) must be fixed before merge.")
        return 1
    print(f"Confirmed Tier gate passed for run {run_id}: zero Confirmed Tier findings.")
    return 0


if __name__ == "__main__":
    sys.exit(main())
