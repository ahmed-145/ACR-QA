# Scan attestation keys

## Project release signing key

- Algorithm ECDSA P-256
- Key ID `ebc176f89179dd98`
- SHA-256 fingerprint `ebc176f89179dd98720a85a43b7fbfa3f67b13e937e77be2881e54c3b7ae3270`
- Provisioned 8 December 2026

```pem
-----BEGIN PUBLIC KEY-----
MFkwEwYHKoZIzj0CAQYIKoZIzj0DAQcDQgAE//SKw4wY91V+D0wrDZVPXjjAo2lF
FgMBmLZZm8Fx6oNdgd8GX//8nB1WaDhbzB42vITYaZ1SGJz+WMm4KgsDlw==
-----END PUBLIC KEY-----
```

The image release workflow publishes `acrqa-release-scan` with `attestation.json`,
`findings.json`, and `scan.sarif`. The signed predicate records the source commit and Actions run
ID. The signed subject records the container repository and exact OCI digest.

Verify the downloaded artifact from a trusted checkout. Set `IMAGE_REF` to the release image
reference including its SHA-256 digest.

```sh
sed -n '/^-----BEGIN PUBLIC KEY-----$/,/^-----END PUBLIC KEY-----$/p' docs/attestation-key.md > release-public.pem
python scripts/verify_attestation.py --bundle attestation.json \
  --public-key release-public.pem --image "$IMAGE_REF" \
  --findings findings.json --sarif scan.sarif
```

Release CI reads the private key from the encrypted `ACRQA_RELEASE_SIGNING_KEY` repository
secret. Key rotation requires updating the secret, public PEM and published fingerprint together.
Retain the old public key for verification of artifacts issued before rotation.

## Scan verification

For other scans, obtain the signer's public key or fingerprint through a trusted channel.
Configure persistent signing keys on the signer with `ACRQA_SIGNING_KEY` and optionally
`ACRQA_DILITHIUM_KEY`.

The ECDSA P-256 fingerprint is the SHA-256 digest of the public key encoded as DER
SubjectPublicKeyInfo. The key ID is the first 16 hex characters of the fingerprint. The Dilithium3
fingerprint is the SHA-256 digest of the raw public-key bytes.

```sh
python scripts/verify_attestation.py --bundle scan.json --public-key signer.pem
python scripts/verify_attestation.py --bundle scan.json --fingerprint "$ECDSA_SHA256" --dilithium-fingerprint "$DILITHIUM_SHA256"
```

Use `--run-id` in place of `--bundle` to read a stored bundle from PostgreSQL. The verifier checks
all supported signatures in the bundle, including any signature declared in the signed predicate.
An ECDSA pin also binds the Dilithium3 key in new dual-signed bundles through the signed predicate.
Supply a Dilithium3 pin to require an independently trusted post-quantum key. Older bundles can omit
the signed key metadata.

Use `--findings findings.json` to compare an exported findings list with the signed
`findings_sha256` value. Serialize the parsed list with `json.dumps(findings, sort_keys=True,
separators=(",", ":")).encode()` before hashing. Bundles that predate this field cover the signed
scan summary only.

The local demo generates its own key and keeps the fingerprint separately in memory. The
container image has its own Cosign and Rekor verification path.
