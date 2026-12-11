#!/usr/bin/env python3
"""Run a static scan on the bundled fixture and attest the exported findings."""

from __future__ import annotations

import argparse
import json
import os
import subprocess
import sys
from pathlib import Path
from tempfile import TemporaryDirectory

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT))

from cryptography.hazmat.primitives import serialization  # noqa: E402

from CORE.engines.attestation import AttestationEngine, build_attestation, public_key_fingerprint  # noqa: E402
from CORE.engines.confirmed_tier import ConfirmedTierEngine  # noqa: E402

SAMPLE = "samples/local-scan"


def main() -> None:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--output-dir", type=Path, help="Directory for the findings JSON and SARIF")
    args = parser.parse_args()
    env = {**os.environ, "ACRQA_LLM_DETECT": "0", "ACRQA_EXPLOIT_CAP": "0", "SEMGREP_SEND_METRICS": "off"}
    env.pop("ACRQA_SIGNING_KEY", None)
    env.pop("ACRQA_DILITHIUM_KEY", None)
    with TemporaryDirectory() as temp:
        sarif = Path(temp) / "scan.sarif"
        scan = subprocess.run(
            [
                sys.executable,
                "-m",
                "CORE",
                "--target-dir",
                SAMPLE,
                "--lang",
                "python",
                "--standalone",
                "--no-ai",
                "--fast",
                "--json",
                "--sarif",
                str(sarif),
            ],
            cwd=ROOT,
            env=env,
            capture_output=True,
            text=True,
        )
        if scan.returncode not in (0, 1) or not sarif.is_file():
            raise SystemExit(f"Sample scan failed:\n{scan.stderr}")
        findings = json.loads(scan.stdout)
        results = json.loads(sarif.read_text())["runs"][0]["results"]
        sql = next(
            (
                item
                for item in findings
                if item["file"] == f"{SAMPLE}/lookup.py" and item["canonical_rule_id"] == "SECURITY-027"
            ),
            None,
        )
        tier = ConfirmedTierEngine()
        confirmed = next(
            (
                item
                for item in findings
                if item["file"] == f"{SAMPLE}/lookup.py" and tier.classify(item).in_confirmed_tier
            ),
            None,
        )
        if sql is None or confirmed is None or len(results) != len(findings):
            raise SystemExit(f"Expected SQL finding, Confirmed Tier finding, and matching SARIF count:\n{scan.stderr}")
        if any(item["file"] == f"{SAMPLE}/parameterized.py" and item["category"] == "security" for item in findings):
            raise SystemExit("The parameterized control unexpectedly produced a security finding")

        os.environ.pop("ACRQA_SIGNING_KEY", None)
        os.environ.pop("ACRQA_DILITHIUM_KEY", None)
        signer = AttestationEngine()
        key = serialization.load_pem_public_key(signer.public_key_pem().encode())
        pin = public_key_fingerprint(key)
        bundle = signer.sign(
            build_attestation(
                "local-demo",
                {
                    "repo_name": SAMPLE,
                    "total_findings": len(findings),
                    "findings": findings,
                },
            )
        )
        if not AttestationEngine().verify(bundle, fingerprints={"ECDSA-P256": pin}):
            raise SystemExit("Demo attestation failed verification")

        if args.output_dir:
            args.output_dir.mkdir(parents=True, exist_ok=True)
            (args.output_dir / "findings.json").write_text(scan.stdout)
            (args.output_dir / "scan.sarif").write_bytes(sarif.read_bytes())

        print(f"SARIF findings: {len(results)}")
        print(f"SQL finding: {sql['canonical_rule_id']} {sql['file']}:{sql['line']}")
        print(
            f"Confirmed Tier: {confirmed['canonical_rule_id']} {confirmed['file']}:{confirmed['line']} (static gates passed)"
        )
        print("Attestation valid against pinned ECDSA-P256 demo key")


if __name__ == "__main__":
    main()
