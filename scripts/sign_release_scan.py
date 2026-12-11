#!/usr/bin/env python3
"""Sign release-scan artifacts and bind them to an immutable OCI image reference."""

from __future__ import annotations

import argparse
import hashlib
import json
import os
import sys
from pathlib import Path

from cryptography.hazmat.primitives import serialization
from cryptography.hazmat.primitives.asymmetric import ec

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT))

from CORE.engines.attestation import AttestationEngine, build_attestation, public_key_fingerprint  # noqa: E402


def main() -> None:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--directory", required=True, type=Path)
    parser.add_argument("--image", required=True)
    parser.add_argument("--commit", required=True)
    parser.add_argument("--run-id", required=True)
    parser.add_argument("--public-key", type=Path, required=True)
    args = parser.parse_args()
    image_name, separator, digest = args.image.partition("@sha256:")
    if not (image_name and separator and len(digest) == 64) or "@" in image_name:
        parser.error("--image requires a reference with a SHA-256 digest")
    if any(char not in "0123456789abcdef" for char in digest):
        parser.error("--image requires a reference with a SHA-256 digest")
    if not os.environ.get("ACRQA_SIGNING_KEY", "").strip():
        parser.error("ACRQA_SIGNING_KEY is required")

    key = serialization.load_pem_public_key(args.public_key.read_bytes())
    if not isinstance(key, ec.EllipticCurvePublicKey) or not isinstance(key.curve, ec.SECP256R1):
        parser.error("--public-key must be an ECDSA P-256 key")
    pin = public_key_fingerprint(key)
    signer = AttestationEngine()
    if (
        signer.public_key_pem()
        != key.public_bytes(serialization.Encoding.PEM, serialization.PublicFormat.SubjectPublicKeyInfo).decode()
    ):
        parser.error("Signing key does not match the published release key")

    findings = json.loads((args.directory / "findings.json").read_text())
    if not isinstance(findings, list) or not findings:
        parser.error("Expected a nonempty release findings list")
    sarif = (args.directory / "scan.sarif").read_bytes()
    envelope = build_attestation(
        args.run_id,
        {
            "repo_name": "samples/local-scan",
            "commit_sha": args.commit,
            "findings": findings,
            "total_findings": len(findings),
        },
    )
    envelope["subject"] = {"name": image_name, "digest": {"sha256": digest}}
    envelope["predicate"]["sarif_sha256"] = hashlib.sha256(sarif).hexdigest()
    bundle = signer.sign(envelope)
    if not signer.verify(bundle, fingerprints={"ECDSA-P256": pin}):
        raise SystemExit("Signed release bundle failed verification")
    (args.directory / "attestation.json").write_text(json.dumps(bundle, indent=2) + "\n")
    print(f"Release scan signed with ECDSA P-256 key {pin[:16]}")


if __name__ == "__main__":
    main()
