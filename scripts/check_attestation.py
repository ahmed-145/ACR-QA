#!/usr/bin/env python3
"""Exercise the public verifier against a sample scan with real signing keys."""

from __future__ import annotations

import copy
import hashlib
import json
import os
import subprocess
import sys
from pathlib import Path
from tempfile import TemporaryDirectory

from cryptography.hazmat.primitives import serialization

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT))

from CORE.engines.attestation import AttestationEngine, build_attestation, public_key_fingerprint  # noqa: E402
from CORE.engines.deep_scanner import run_deep_scan  # noqa: E402


def main() -> None:
    os.environ.pop("ACRQA_SIGNING_KEY", None)
    os.environ.pop("ACRQA_DILITHIUM_KEY", None)
    signer = AttestationEngine()
    findings = run_deep_scan(str(ROOT / "samples/local-scan"))
    if not findings:
        raise SystemExit("Sample scan produced no findings")
    envelope = build_attestation("ci", {"repo_name": "sample", "findings": findings, "total_findings": len(findings)})
    bundle = signer.sign(envelope)
    pq_key = signer.pq_public_key_hex()
    if pq_key is None:
        raise SystemExit("Dilithium3 unavailable in verification CI")

    with TemporaryDirectory() as directory:
        work = Path(directory)
        pem = work / "public.pem"
        pem.write_text(signer.public_key_pem())
        key = serialization.load_pem_public_key(pem.read_bytes())
        pin = public_key_fingerprint(key)
        pq_pin = hashlib.sha256(bytes.fromhex(pq_key)).hexdigest()
        artifact = work / "bundle.json"
        export = work / "findings.json"

        def check(label: str, candidate: dict, expected: int, *pins: str, exported: list[dict] = findings) -> None:
            artifact.write_text(json.dumps(candidate))
            export.write_text(json.dumps(exported))
            result = subprocess.run(
                [
                    sys.executable,
                    str(ROOT / "scripts/verify_attestation.py"),
                    "--bundle",
                    str(artifact),
                    "--findings",
                    str(export),
                    *pins,
                ],
                capture_output=True,
                text=True,
            )
            if result.returncode != expected:
                raise SystemExit(
                    f"{label}: exit {result.returncode}, expected {expected}\n{result.stdout}{result.stderr}"
                )
            print(f"{label}: {result.stdout.strip() or result.stderr.strip()}")

        check("Trusted public key", bundle, 0, "--public-key", str(pem))
        check("Both fingerprints", bundle, 0, "--fingerprint", pin, "--dilithium-fingerprint", pq_pin)
        # Check the ECDSA pin alone so the stripped signature must be detected via the signed predicate.
        check("Different signing key", AttestationEngine().sign(envelope), 1, "--fingerprint", pin)
        tampered = copy.deepcopy(bundle)
        tampered["attestation"]["predicate"]["findings_count"] += 1
        check("Tampered payload", tampered, 1, "--fingerprint", pin)
        check("Tampered findings", bundle, 1, "--fingerprint", pin, exported=[])
        stripped = {
            **bundle,
            "signatures": [entry for entry in bundle["signatures"] if entry["algorithm"] != "Dilithium3"],
        }
        check("Removed Dilithium3 signature", stripped, 1, "--fingerprint", pin)


if __name__ == "__main__":
    main()
