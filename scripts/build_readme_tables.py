#!/usr/bin/env python3
"""Render README RealVuln tables from the checked-in evaluation snapshot."""

from __future__ import annotations

import argparse
import json
import re
from pathlib import Path
from statistics import mean

ROOT = Path(__file__).resolve().parents[1]
SNAPSHOT = ROOT / "docs/evaluation/REALVULN_README_SNAPSHOT.json"
START = "<!-- BEGIN REALVULN TABLES -->"
END = "<!-- END REALVULN TABLES -->"


def capture() -> dict:
    """Refresh pairwise counts from the local RealVuln scorer and stored runs."""
    from realvuln_reliable_recall import ACR, LLMS, RV, per_run_sets, runs, total_gt

    all_repos = sorted(path.parent.name for path in (RV / "ground-truth").glob("*/ground-truth.json"))
    pairs = {}
    for scanner in LLMS:
        repos = [repo for repo in all_repos if runs(repo, ACR) and len(runs(repo, scanner)) >= 3]
        if not repos:
            raise ValueError(f"No shared runs for {scanner}")
        tp, _ = per_run_sets(scanner, repos)
        static_tp, _ = per_run_sets(ACR, repos, n=1)
        pairs[scanner] = {
            "repos": repos,
            "ground_truth": total_gt(repos),
            "acr_qa_tp": len(static_tp[0]),
            "run_tp": [len(run) for run in tp],
            "stable_tp": len(set.intersection(*tp)),
            "union_tp": len(set.union(*tp)),
        }
    return pairs


def render_tables(snapshot: dict) -> str:
    lines = [
        "| ACR-QA evaluation snapshot | Repositories | Recall |",
        "|---|---:|---:|",
    ]
    for result in snapshot["published_results"]:
        lines.append(f"| {result['label']} | {result['repositories']} | {result['recall']:.1%} |")
    lines += [
        "",
        "Each agent row uses its own shared set of repositories with three stored agent runs",
        "and one ACR-QA run. Stable share is the fraction of vulnerabilities detected by the",
        "agent in any run that it detected in all three.",
        "",
        "| Agent scanner | Shared repos | ACR-QA recall | Min recall | Mean recall | Max recall | Stable share |",
        "|---|---:|---:|---:|---:|---:|---:|",
    ]
    for scanner, row in snapshot["pairwise"].items():
        total = row["ground_truth"]
        counts = row["run_tp"]
        stable = f"{row['stable_tp'] / row['union_tp']:.1%}" if row["union_tp"] else "—"
        lines.append(
            f"| {scanner} | {len(row['repos'])} | {row['acr_qa_tp'] / total:.1%} | "
            f"{min(counts) / total:.1%} | {mean(counts) / total:.1%} | {max(counts) / total:.1%} | {stable} |"
        )
    return "\n".join(lines)


def update_readme(readme: str) -> str:
    before, rest = readme.split(START, 1)
    _, after = rest.split(END, 1)
    snapshot = json.loads(SNAPSHOT.read_text())
    held_out = snapshot["published_results"][1]
    headline = (
        "*Deterministic security analysis at $0 in model fees, with identical static findings "
        f"on repeated runs and {held_out['recall']:.1%} RealVuln recall on "
        f"{held_out['repositories']} held-out repositories.*"
        "\n\nACR-QA self-evaluated on the public RealVuln benchmark. The result is unofficial."
    )
    before, matches = re.subn(
        r"(?m)(^<!-- BEGIN REALVULN HEADLINE -->\n).*?(^<!-- END REALVULN HEADLINE -->$)",
        lambda match: match[1] + headline + "\n" + match[2],
        before,
        flags=re.DOTALL,
    )
    if matches != 1:
        raise ValueError("README RealVuln headline marker missing or duplicated")
    return f"{before}{START}\n{render_tables(snapshot)}\n{END}{after}"


def main() -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--check", action="store_true")
    parser.add_argument("--refresh-runs", action="store_true", help="Refresh counts from the local RealVuln checkout")
    args = parser.parse_args()
    if args.refresh_runs:
        snapshot = json.loads(SNAPSHOT.read_text())
        snapshot["pairwise"] = capture()
        SNAPSHOT.write_text(json.dumps(snapshot, indent=2) + "\n")
    path = ROOT / "README.md"
    original = path.read_text()
    updated = update_readme(original)
    if args.check:
        if original != updated:
            print("README RealVuln tables differ from the snapshot. Run make eval-tables.")
        return int(original != updated)
    path.write_text(updated)
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
