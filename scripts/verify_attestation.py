#!/usr/bin/env python3
"""Verify a stored scan attestation using an optional independently trusted key."""

from __future__ import annotations

import argparse
import hashlib
import json
import re
import sys
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))


def fingerprint(value: str) -> str:
    if not re.fullmatch(r"[0-9a-fA-F]{64}", value):
        raise argparse.ArgumentTypeError("expected a 64-character SHA-256 fingerprint")
    return value.lower()


def trusted_pins(args):
    from cryptography.hazmat.primitives import serialization
    from cryptography.hazmat.primitives.asymmetric import ec

    from CORE.engines.attestation import public_key_fingerprint

    pins = {}
    if args.fingerprint:
        pins["ECDSA-P256"] = args.fingerprint
    if args.public_key:
        key = serialization.load_pem_public_key(args.public_key.read_bytes())
        if not isinstance(key, ec.EllipticCurvePublicKey) or not isinstance(key.curve, ec.SECP256R1):
            raise ValueError("--public-key must be ECDSA P-256")
        expected = public_key_fingerprint(key)
        if args.fingerprint and args.fingerprint != expected:
            raise ValueError("--public-key and --fingerprint disagree")
        pins["ECDSA-P256"] = expected
    if args.dilithium_fingerprint:
        pins["Dilithium3"] = args.dilithium_fingerprint
    return pins


def verify_artifacts(args, attestation):
    from CORE.engines.attestation import findings_fingerprint

    predicate = attestation.get("predicate", {})
    if args.findings:
        findings = json.loads(args.findings.read_text())
        if not isinstance(findings, list) or findings_fingerprint(findings) != predicate.get("findings_sha256"):
            raise ValueError("Exported findings do not match the signed digest")
    if args.sarif and hashlib.sha256(args.sarif.read_bytes()).hexdigest() != predicate.get("sarif_sha256"):
        raise ValueError("SARIF report does not match the signed digest")
    if args.image:
        name, separator, digest = args.image.partition("@sha256:")
        if not separator or attestation.get("subject") != {"name": name, "digest": {"sha256": digest}}:
            raise ValueError("Image reference does not match the signed subject")
    return predicate


def report_verification_error(args, reason):
    if args.json:
        print(json.dumps({"valid": False, "error": str(reason)}))
    else:
        print(str(reason), file=sys.stderr)


def main() -> int:
    from CORE.engines.attestation import AttestationEngine, load_bundle_from_db

    parser = argparse.ArgumentParser(description=__doc__)
    source = parser.add_mutually_exclusive_group(required=True)
    source.add_argument("--run-id", type=int)
    source.add_argument("--bundle", type=Path)
    parser.add_argument("--public-key", type=Path, help="Trusted ECDSA P-256 public key PEM")
    parser.add_argument("--fingerprint", type=fingerprint, help="Trusted ECDSA P-256 fingerprint")
    parser.add_argument("--dilithium-fingerprint", type=fingerprint, help="Trusted Dilithium3 fingerprint")
    parser.add_argument("--findings", type=Path, help="Check an exported JSON findings list against its signed digest")
    parser.add_argument("--sarif", type=Path, help="Check the SARIF report against its signed digest")
    parser.add_argument("--image", help="Check the signed OCI image reference, including its digest")
    parser.add_argument("--json", action="store_true")
    args = parser.parse_args()

    try:
        pins = trusted_pins(args)

        if args.bundle:
            bundle = json.loads(args.bundle.read_text())
        else:
            from DATABASE.database import Database

            bundle = load_bundle_from_db(args.run_id, Database())
        if bundle is None:
            raise ValueError(f"No attestation found for run {args.run_id}")

        if not pins:
            print("Warning: verification trusts the bundle's embedded keys when present.", file=sys.stderr)
        if not AttestationEngine().verify(bundle, fingerprints=pins):
            raise ValueError("Signature invalid, required signature missing, or signing key does not match the pin")

        predicate = verify_artifacts(args, bundle["attestation"])
        algorithms = [entry["algorithm"] for entry in bundle["signatures"]]
        result = {
            **predicate,
            "run_id": args.run_id if args.run_id is not None else predicate.get("run_id"),
            "valid": True,
            "signature_algorithms": algorithms,
            "post_quantum": "Dilithium3" in algorithms,
            "pinned_algorithms": sorted(pins),
        }
        if args.json:
            print(json.dumps(result, indent=2))
        else:
            print("Attestation valid" + (f" against pinned {', '.join(sorted(pins))}" if pins else ""))
        return 0
    except ValueError as exc:
        report_verification_error(args, exc)
        return 1
    except Exception as exc:
        report_verification_error(args, f"Could not read or validate the attestation ({type(exc).__name__})")
        return 1


if __name__ == "__main__":
    sys.exit(main())
