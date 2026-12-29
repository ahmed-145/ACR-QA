<div align="center">

# ACR-QA
### Deterministic security analysis for AI-written code — no LLM, no hallucinations

<!-- BEGIN REALVULN HEADLINE -->
*Deterministic security analysis at $0 in model fees, with identical static findings on repeated runs and 53.0% RealVuln recall on 16 held-out repositories.*
<!-- END REALVULN HEADLINE -->

[![CI Tests](https://github.com/ahmed-145/ACR-QA/actions/workflows/tests.yml/badge.svg)](https://github.com/ahmed-145/ACR-QA/actions/workflows/tests.yml)
[![RealVuln](https://img.shields.io/badge/RealVuln-deterministic%20scans-22c55e)](./docs/evaluation/REALVULN_PURE_STATIC_2026_06_22.md)
[![Deterministic](https://img.shields.io/badge/Deterministic-100%25%20reproducible-blue)](./TESTS/test_static_scanner_determinism.py)
[![Confirmed Precision](https://img.shields.io/badge/Confirmed%20Precision-96.4%25-22c55e)](./docs/evaluation/CONFIRMED_TIER.md)
[![SLSA](https://img.shields.io/badge/SLSA-Level%203-blueviolet)](https://slsa.dev/)
[![Signed](https://img.shields.io/badge/Cosign-signed-green?logo=sigstore&logoColor=white)](./.github/workflows/sign-images.yml)
[![Self-Scan](https://img.shields.io/badge/Self--Scan-0%20critical-22c55e)](./.github/workflows/self-scan.yml)
[![Tests](https://img.shields.io/badge/Tests-3149-22c55e?logo=pytest&logoColor=white)](./TESTS/)
[![Coverage](https://img.shields.io/badge/CI%20coverage%20floor-80%25-22c55e)](./.github/workflows/tests.yml)
[![License: AGPL v3](https://img.shields.io/badge/License-AGPL%20v3-blue.svg)](LICENSE)
[![Python 3.11+](https://img.shields.io/badge/Python-3.11+-3776ab?logo=python&logoColor=white)](https://www.python.org/)

[![Open in GitHub Codespaces](https://github.com/codespaces/badge.svg)](https://codespaces.new/ahmed-145/ACR-QA?quickstart=1)

</div>

---

## Try it in 60 seconds

Run from a checkout with Docker and Make. The image needs a release built with the demo included.

```sh
make demo-local
```

With Docker alone, run `docker run --rm --network none ghcr.io/ahmed-145/acrqa:latest python scripts/demo_local.py`.

```text
SARIF findings: 5
SQL finding: SECURITY-027 samples/local-scan/lookup.py:5
Confirmed Tier: SECURITY-001 samples/local-scan/lookup.py:9 (static gates passed)
Attestation valid against pinned ECDSA-P256 demo key
```

The demo runs a static scan without PostgreSQL, Redis, Celery, or live exploit verification.
It checks the parameterized control and verifies the findings attestation using a key generated
for that run. Docker downloads the image on first use, then runs the scan with networking disabled.

## What runs on a pull request

| Check | Workflow |
| --- | --- |
| Analyze Pull Request | [acr-qa.yml](.github/workflows/acr-qa.yml) |
| Run Test Suite | [tests.yml](.github/workflows/tests.yml) |
| Lint & Format Check | [tests.yml](.github/workflows/tests.yml) |
| Playwright E2E (≥10 flows) | [e2e.yml](.github/workflows/e2e.yml) |
| verification | [verify-attestation.yml](.github/workflows/verify-attestation.yml) |

## Where to start reading

- [Quick start](#quick-start)
- [Engine map](docs/architecture/ENGINE_MAP.md)
- [Threat model](docs/THREAT_MODEL.md)
- [Evaluation docs](docs/evaluation/README.md)
- [Test suite](TESTS/)

## The Problem

Traditional SAST tools produce **30–70% false positives**. Developers stop reading them; real
vulnerabilities hide in the noise. AI-generated code makes it worse — it introduces **1.88× more
flaws** than human code, and mean vulns-per-codebase jumped **107% YoY** in 2026.

So AppSec teams *can't* auto-block merges — they don't trust their own tooling. And auditors get
evidence that a scan "ran," not that it found anything real.

## The Answer

ACR-QA is the **trust layer**. It sits on top of your scanners (or runs standalone) and answers the
only question that matters at merge time: *is this finding real enough to block automatically?*

```
1,942 raw findings   →   30–70% are noise (industry baseline)
  219 security-tier  →   filtered by canonical rule set
  151 + taint gate   →   only findings with HTTP-source confirmation
   55 Confirmed Tier
```

Confirmed Tier findings fail the GitHub Actions **Analyze Pull Request** check, which GitHub
requires before a PR can merge into this repository’s `main` branch.

## The Proof — three reasons to trust it

**1. Sandbox verification**

The pipeline can collect exploitability evidence for selected findings in an isolated Docker
sandbox. Its verdict is `verified-exploitable`, `verified-unexploitable`, or `unverified`.
Confirmed Tier classification applies the static gates below and records any available
reachability evidence.

**2. Cryptographic attestation**

A scan signature protects the signed summary and any recorded findings digest. Verification against
a separately trusted key identifies the signer. Bundles carry an ECDSA-P256 signature and, when
available, a Dilithium3 signature.

Release CI signs the sample scan's findings and SARIF report and binds them to the exact
container image digest. The signed bundle and reports are published with the release workflow run.

Release signing key fingerprint `ebc176f89179dd98720a85a43b7fbfa3f67b13e937e77be2881e54c3b7ae3270` (SHA-256).

See the [public key and verification commands](docs/attestation-key.md).

The released **container image** is additionally **Cosign-signed with a Sigstore Rekor
transparency-log entry** and ships **SLSA L3 provenance**:

```bash
cosign verify ghcr.io/ahmed-145/acrqa:latest
```

**3. The Confirmed Tier** applies four gates.

| Gate | What it checks |
|------|---------------|
| **Severity** | `HIGH` only |
| **Rule set** | 22 curated rules with empirically ≥80% precision |
| **Production code** | Excludes tests, migrations, docs, vendor |
| **Tool confidence** | For Bandit: `issue_confidence == HIGH` (an *external*, non-tautological signal) |

---

## Competitive Position

Exploit-verified remediation became the 2026 vanguard. ACR-QA independently converges on the same
paradigm for **first-party application source, in CI, ECDSA-attested, at $0** — the one quadrant the
named vanguard (all closed or paid) doesn't occupy.

| Tool | Re-exploits to verify fix | Layer | Notes |
|---|:---:|---|---|
| **ACR-QA** | ✅ | First-party SAST in CI | ECDSA-signed, $0, 13 exploit categories |
| Qualys TruConfirm | ✅ | CVE / deployed-asset ETM | Re-detonates on deployed infra (Mar 2026) |
| ZeroPath | ✅ | AI-native SAST+DAST | Exploit proof + fix verification, closed source |
| Snyk / Semgrep / GHAS | ❌ | — | Static re-scan only: guesses if the fix worked |
| Checkmarx / SonarQube | ❌ | — | Static re-scan only |

| Feature | Snyk Code | Semgrep | GHAS/CodeQL | **ACR-QA** |
|--|:--:|:--:|:--:|:--:|
| Exploit verification (Docker) | ❌ | ❌ | ❌ | ✅ |
| Re-exploit to verify fix | ❌ | ❌ | ❌ | ✅ |
| Scan attestation (ECDSA) | ❌ | ❌ | ❌ | ✅ |
| SLSA L3 provenance | ❌ | ❌ | ❌ | ✅ |
| Confirmed Tier (CI check) | ❌ | ❌ | ❌ | ✅ |
| Optional gated LLM pass (deterministic by default) | partial | ❌ | ❌ | ✅ |
| Self-hosted / $0 recurring | ❌ | ❌ | ❌ | ✅ |

ACR-QA integrates *with* Semgrep and Snyk (not against them) — it adds the verification and
attestation layer their output is missing. Full pricing/positioning: [`docs/business/PRICING_POSITIONING.md`](docs/business/PRICING_POSITIONING.md).

---

## Key Numbers (v5.0.0rc2)

### RealVuln 2026

ACR-QA self-evaluated on the public RealVuln benchmark. These results are independent of the
benchmark’s published leaderboard. ACR-QA produces the same static findings across repeated runs,
with recall in the range of frontier
agent benchmark results and $0 in model fees. The historical held-out set consisted of repositories
excluded from detector tuning.

<!-- BEGIN REALVULN TABLES -->
| ACR-QA evaluation snapshot | Repositories | Recall |
|---|---:|---:|
| Full set, published single run | 22 | 58.8% |
| Held-out set, published single run | 16 | 53.0% |

Each agent row uses its own shared set of repositories with three stored agent runs
and one ACR-QA run. Stable share is the fraction of vulnerabilities detected by the
agent in any run that it detected in all three.

| Agent scanner | Shared repos | ACR-QA recall | Min recall | Mean recall | Max recall | Stable share |
|---|---:|---:|---:|---:|---:|---:|
| gpt-5.5-agentic-v1 | 21 | 62.5% | 54.4% | 57.4% | 58.9% | 72.1% |
| claude-opus-4-8-agentic-v1 | 22 | 61.3% | 50.5% | 51.5% | 52.1% | 75.0% |
| claude-opus-4-6-agentic-v1 | 9 | 77.0% | 68.6% | 71.2% | 73.0% | 76.2% |
| claude-sonnet-4-6-agentic-v1 | 13 | 63.4% | 51.7% | 53.7% | 55.0% | 76.4% |
| gemini-3.1-pro-agentic-v1 | 21 | 61.4% | 49.6% | 52.6% | 58.0% | 63.0% |
| deepseek-v4-pro-agentic-v1 | 18 | 55.6% | 48.7% | 49.7% | 51.3% | 65.5% |
| kimi-k2.6-agentic-v1 | 11 | 72.0% | 63.8% | 68.1% | 75.9% | 59.5% |
| glm-5-agentic-v1 | 12 | 66.3% | 51.5% | 51.9% | 52.3% | 61.8% |
| grok-4.20-reasoning-agentic-v1 | 21 | 61.4% | 25.4% | 29.4% | 36.6% | 50.0% |
| qwen-3.5-397b-agentic-v1 | 19 | 56.4% | 33.6% | 35.7% | 37.2% | 61.5% |
<!-- END REALVULN TABLES -->

The published corpus results and stored-run comparisons use different snapshots. See the
[benchmark methodology](docs/evaluation/REALVULN_PURE_STATIC_2026_06_22.md) and the
[table generator](scripts/build_readme_tables.py).

### Confirmed Tier — the precision operating point (adversarial corpus)

**Confirmed Tier snapshot.** **96.4% precision** (95% CI [90.9%, 100.0%]) and **8/8** on the statically detectable CVE corpus.

See the [Confirmed Tier evaluation](docs/evaluation/CONFIRMED_TIER.md) and
[security-tier comparison with Bandit and Semgrep](docs/evaluation/HEAD_TO_HEAD_BENCHMARK.md).

| Operating point | Use case |
|---|---|
| **Full output** | Developer triage and comprehensive review |
| **Confirmed Tier** | High-precision CI check |

**Optional `--llm` augmentation** adds a *gated* LLM pass on top of the deterministic core (off by
default — the headline numbers above are pure-deterministic).

**At a glance:** **3,149 Python tests collected** · **80% CI coverage floor** ·
[Pre-registered CVE results](docs/evaluation/CVE_RECALL.md) · ECDSA-P256 signed attestations ·
Verified Remediation

[Verified CI run](https://github.com/ahmed-145/ACR-QA/actions/runs/48161578481) — 3,149 collected = 3,058 passed + 11 skipped + 80 deselected by the `slow`, `exploit`, and `smoke` filters.

The coverage job excludes end-to-end tests,
tests marked slow, exploit, or smoke, and source under `samples/local-scan/`. PR Code Review
scans supported files changed in the PR and skips the standalone demo fixture.

---

## Engine Map

The pipeline is **36 engine modules across 7 orthogonal layers**. Of these, the **~19 detection
engines** (language adapters + core analysis) are what produce findings; the rest verify, attest,
explain, and prioritise. Every engine writes only `CanonicalFinding` objects, so adding one never
breaks another.

| Layer | Count | Engines | On by default? |
|-------|------:|---------|:----------:|
| **Language Adapters** (run tools via subprocess) | 10 | ruff · bandit · semgrep · vulture · radon · jscpd (Py); ESLint · semgrep-js (JS/TS); gosec · staticcheck (Go) | ✅ |
| **Core Pipeline** (normalise → score → gate) | 6 | `normalizer` · `severity_scorer` · `fingerprint` · `taint_analyzer` · `quality_gate` · `confirmed_tier` | ✅ |
| **Trust & Verification** | 4 | `exploit_verifier` (Docker, 13 categories) · `verified_remediation` · `attestation` (ECDSA) · `confidence_scorer` | ✅ per finding |
| **AI Augmentation** (optional) | 9 | `explainer` · `llm_detector` · `ai_code_detector` · `ai_code_diff` · `path_feasibility` · `second_opinion` · `triage_agent` · `triage_memory` · `ollama_provider` | `--llm` flag |
| **Supply Chain & SCA** | 6 | `sca_scanner` · `osv_offline` · `trivy_adapter` · `trufflehog_adapter` · `supply_chain` · `cbom_scanner` | ✅ |
| **Smart Triage & Risk** | 6 | `risk_predictor` · `pr_risk` · `review_bottleneck` · `learned_suppression` · `autofix` · `time_travel` | ✅ |
| **Cross-Cutting Analysis** | 4 | `reachability` · `dependency_reachability` · `cross_language_correlator` · `iac_scanner` | ✅ |

---

## Architecture

```mermaid
C4Container
    title ACR-QA — System Overview

    Person(dev, "Developer")

    Container_Boundary(sys, "ACR-QA") {
        Container(cli, "CLI / GitHub Action", "Python", "Entry point. Detects language, routes to adapter.")
        Container(core, "Analysis Engine", "Python 3.11", "~19 detection engines → normalise → score → dedup → verify → attest → quality gate")
        Container(api, "Async REST API", "FastAPI :8000", "52 /v1/ endpoints · JWT + API key auth · Swagger at /docs")
        Container(worker, "Background Worker", "Celery + Redis", "Async scan execution — POST /v1/scans returns 202 + job_id")
        ContainerDb(pg, "PostgreSQL 15", "", "Provenance: runs · findings · LLM calls · feedback · users · api_keys")
        ContainerDb(redis, "Redis 5.2", "", "Rate limiting · explanation cache · Celery broker + result backend")
    }

    Container_Ext(groq, "Groq API", "LLM", "Llama 3.3-70b explanations · Llama 3.1-8b feasibility · free tier")
    Container_Ext(gh, "GitHub / GitLab", "CI", "PR comments · SARIF upload · CI checks")

    Rel(dev, cli, "runs analysis")
    Rel(cli, core, "invokes pipeline")
    Rel(core, pg, "stores provenance")
    Rel(core, redis, "rate limit / cache")
    Rel(core, groq, "RAG explanations")
    Rel(core, gh, "PR comments + SARIF")
```

> Full C4 model: [C1 Context](docs/architecture/c1-context.md) · [C2 Containers](docs/architecture/c2-containers.md) · [C3 Components](docs/architecture/c3-components.md) · [C4 Code](docs/architecture/c4-code.md)

---

## Quick Start

**A — GHCR (one line, no clone):**
```bash
docker run --rm -v $(pwd):/scan -e GROQ_API_KEY_1=your_key \
  ghcr.io/ahmed-145/acrqa:latest python3 CORE/main.py --target-dir /scan --rich
```

**B — Docker Compose (full stack):**
```bash
git clone https://github.com/ahmed-145/ACR-QA.git && cd ACR-QA
cp .env.example .env          # add your GROQ_API_KEY_1..4
docker compose up -d          # FastAPI :8000/docs · Grafana :3005 · Prometheus :9091
```

**C — GitHub Codespaces:** click the badge above (devcontainer installs all tools, ~2 min).

**D — Local:**
```bash
pip install -r requirements.txt
createdb acrqa && psql -d acrqa -f DATABASE/schema.sql
cp .env.example .env && source .env
uvicorn FRONTEND.api.main:app --port 8000    # → http://localhost:8000/docs
```

**Run your first analysis:**
```bash
python3 CORE/main.py --target-dir ./myproject --rich          # Python, rich output
python3 CORE/main.py --target-dir ./my-express-app --lang javascript --no-ai
python3 CORE/main.py --target-dir ./my-go-api --lang go
python3 CORE/main.py --target-dir . --json --no-ai > findings.json   # CI-friendly
```

Key flags: `--diff-only` (changed files only) · `--auto-fix` · `--pr-number N` (post PR comment) ·
`--llm` (gated LLM pass) · `--no-ai` (no API key needed) · `--version`. Full CLI + the `.acrqa.yml`
policy reference: [`docs/POLICY_ENGINE.md`](docs/POLICY_ENGINE.md).

---

## How It Works

**Detection pipeline.** ~19 detection engines run in parallel; every output is normalised into one
`CanonicalFinding` schema (severity, canonical rule ID, file, line, fingerprint, evidence), then
deduplicated, scored, taint-gated, exploit-verified, and quality-gated.

| Tool | Language | Catches |
|------|----------|---------|
| Ruff · Bandit · Semgrep · Vulture · Radon | Python | style, security anti-patterns, OWASP patterns, dead code, complexity |
| Secrets Detector · SCA · CBoM | All / Python | leaked credentials, vulnerable deps, crypto misuse |
| ESLint · Semgrep-JS · npm audit | JS / TS | security plugin (20 rules), 56 mappings |
| gosec · staticcheck · Semgrep-Go | Go | Go vulns + static analysis, 45+ mappings |

**AI explanation (RAG-grounded, optional).** A 66-rule knowledge base grounds every LLM
explanation; the model is given the rule text and cannot invent advice it can't cite. Three runs
with varying temperature feed an N-gram-entropy consistency score; a second call (LLM4PFA) checks
whether a HIGH finding's path is reachable in production.

**Quality check (`.acrqa.yml`).** `mode: block` causes CI to report a failure (exit 1) when thresholds
are exceeded. Per-repository settings support rule disables, severity overrides, ignored paths,
and inline `# acr-qa:ignore` suppression.

```yaml
quality_gate: { mode: block, max_high: 0, max_medium: 5, max_security: 0 }
```

The repository's own scan sits inside those limits. The local gate run on the #71 branch reported
0 high, 9 medium and 3 security findings against a limit of 3, down from 14 medium and 10 security.
Two behaviour notes from that pass: explainer failures now return a generic message to callers and
log the detail server-side, and explanation cache keys are a 32-character SHA-256 digest instead of
MD5, so entries written under the old key are rebuilt once on first use.

**Dashboard** (`http://localhost:8000/docs` + static UI at `/ui/`): severity counters, finding cards
with AI explanations + confidence badges, trend charts, 👍/👎 false-positive feedback feeding triage
memory, and SARIF / provenance / Markdown export.

---

## CI/CD Integration

```yaml
# .github/workflows/acr-qa.yml (already in repo) — on every PR:
#  1. Runs detection engines on changed files (--diff-only)
#  2. Normalises, scores, generates AI explanations
#  3. Posts a severity-sorted PR comment with code suggestions
#  4. Uploads findings.sarif to the GitHub Security tab
#  5. Reports a failing check if a scan threshold is exceeded (exit 1)
```

Secrets: `GROQ_API_KEY_1..4` · `GITHUB_TOKEN` (auto). Comment `acr-qa review` to trigger manually.
GitLab CI (`.gitlab-ci.yml`) included. Prometheus scrapes `/metrics`; Grafana dashboard at `:3005`.

---

## Evaluation

**Layer A — historical ground-truth evaluation.** The repository-level results and methodology
are in the [evaluation report](docs/evaluation/EVALUATION.md).

**Layer B — 30-repo adversarial precision corpus** (top-20 PyPI + top-6 npm + top-4 Go).
The **six-track evaluation (X1–X6)** covers the live-CVE holdout,
Docker-sandbox exploit verification, AI-generated-code study (8–12× human baseline), time-travel
backtest, LLM-augmented detection, and a pre-registered robustness study (0.0% HIGH FPR on 7 mature
PyPI packages). Full provenance index: **[`docs/evaluation/README.md`](docs/evaluation/README.md)**.

**Research questions:** RQ1 RAG hallucination reduction · RQ2 PostgreSQL provenance · RQ3 label-free
confidence scoring · RQ4 precision/recall vs commercial SAST — see [`docs/evaluation/README.md`](docs/evaluation/README.md).

**Tests:** See the test collection count and coverage gate above. Run `make test-all` or
`.venv/bin/pytest TESTS/ -v`.

---

## Documentation

Start at the **[docs index](docs/README.md)**. Highlights:

| Doc | What |
|-----|------|
| [Architecture (C1–C4)](docs/architecture/) · [ADRs](docs/adr/) | System model + why each major choice was made |
| [Evaluation index](docs/evaluation/README.md) | Every headline number's provenance |
| [API Reference](docs/API_REFERENCE.md) | The 52 REST endpoints under `/v1/` |
| [Policy Engine](docs/POLICY_ENGINE.md) | `.acrqa.yml` full reference |
| [Pricing & Positioning](docs/business/PRICING_POSITIONING.md) · [Unit Economics](docs/business/UNIT_ECONOMICS.md) | Open-core model + TAM |
| [Changelog](docs/CHANGELOG.md) | Full version history |

**Architecture Decision Records** ([`docs/adr/`](docs/adr/)): 0001 scope · 0002 multi-tool adapter ·
0003 RAG over generic LLM · 0004 Groq provider · 0005 Postgres provenance ·
[0006 detection-engine architecture](docs/adr/0006-detection-engine-architecture.md) ·
[0007 Confirmed Tier gates](docs/adr/0007-confirmed-tier-gates.md) · 0008 exploit-verification
sandbox · 0009 taint design · 0010 benchmark methodology · 0011 verified remediation · 0012 language
adapter ABC · 0013 CanonicalFinding data-flow contract.

**Interactive demos** ([Marimo](https://marimo.io)): `notebooks/walkthrough.py` (full pipeline) +
`notebooks/engine_demos/` (taint · exploit · attestation · offline). Run with `marimo run <file>`.

---

## Technology Stack

Python 3.11+ · FastAPI 0.115 (async) · React 18 + TypeScript + Vite 5 + shadcn/ui · PostgreSQL 15 ·
Redis 7 · Groq Llama 3.3-70b (explanations) / 3.1-8b (feasibility) · Ruff · Semgrep · Bandit ·
Vulture · Radon · gosec · staticcheck · ESLint · Pydantic v2 · Docker Compose · Prometheus + Grafana ·
GitHub Actions + GitLab CI · SARIF v2.1.0 / Markdown / JSON export.

---

## Academic Context

| | |
|-|-|
| **Student** | Ahmed Mahmoud Abbas |
| **Supervisor** | Dr. Samy AbdelNabi |
| **Institution** | King Salman International University (KSIU) |
| **Timeline** | October 2025 – June 2026 |
| **Status** | Defense delivered 2026-06-19 · SLSA L3 · X1–X6 battery complete |

Distribution: GHCR image (Cosign-signed, SLSA L3) · GitHub Codespaces · Cloudflare Pages demo.

## Roadmap

- **Goal** — close the recall gap with frontier LLM agents and the top RealVuln entries while keeping the scanner deterministic and free of model fees.

---

## License

**GNU AGPL-3.0** — see [LICENSE](LICENSE). Copyright (c) 2025-2026 Ahmed Mahmoud Abbas.

Free and open source: use, study, modify, and share it. The AGPL's condition is **reciprocity** — if
you distribute it or run a modified version as a network service, you must make your **full source
available under the AGPL** too. This keeps every derivative open and prevents anyone from taking the
project closed-source.

**Dual licensing:** the author holds the copyright and offers **commercial licenses** for anyone who
wants to use ACR-QA in a proprietary/closed-source product or service without the AGPL's source-sharing
obligation. Contact ahmedabbass871@gmail.com. Provided as-is, without warranty.

<div align="center">

Built with ❤️ at King Salman International University · [⭐ Star this repo](https://github.com/ahmed-145/acr-qa)

</div>
