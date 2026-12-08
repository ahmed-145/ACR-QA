#!/usr/bin/env python3
"""
ACR-QA v5.0.0rc2 - Main Analysis Pipeline
Orchestrates: Detection → Normalization → Config Filtering → Quality Gate → Explanation → Storage
"""

import argparse
import json
import logging
import os
import shutil
import subprocess
import sys
import tempfile
import time
from pathlib import Path


def setup_logging(verbose=False, quiet=False, json_output=False):
    level = logging.INFO
    if verbose:
        level = logging.DEBUG
    elif quiet:
        level = logging.WARNING

    root_logger = logging.getLogger()
    root_logger.setLevel(level)

    # Remove existing handlers to avoid duplicates, except pytest caplog
    for handler in root_logger.handlers[:]:
        if "LogCapture" not in type(handler).__name__:
            root_logger.removeHandler(handler)

    handler = logging.StreamHandler(sys.stderr if json_output else sys.stdout)
    if os.getenv("ACRQA_JSON_LOGS") == "1":

        class JsonFormatter(logging.Formatter):
            def format(self, record):
                log_record = {
                    "timestamp": self.formatTime(record, self.datefmt),
                    "level": record.levelname,
                    "module": record.module,
                    "message": record.getMessage(),
                }
                import json

                return json.dumps(log_record)

        handler.setFormatter(JsonFormatter())
    else:
        handler.setFormatter(logging.Formatter("%(message)s"))

    root_logger.addHandler(handler)


logger = logging.getLogger(__name__)

sys.path.insert(0, str(Path(__file__).parent.parent))

from CORE.config_loader import ConfigLoader  # noqa: E402
from CORE.engines.explainer import ExplanationEngine  # noqa: E402
from CORE.engines.quality_gate import QualityGate  # noqa: E402
from CORE.utils.code_extractor import extract_code_snippet  # noqa: E402
from CORE.utils.rate_limiter import get_rate_limiter  # noqa: E402
from DATABASE.database import Database, NullDatabase  # noqa: E402


def _apply_acrqa_mode() -> None:
    """Map ACRQA_MODE single-knob to individual provider/guard env vars if not already set."""
    mode = os.getenv("ACRQA_MODE", "cloud").lower()
    if mode == "offline":
        os.environ.setdefault("ACRQA_LLM_PROVIDER", "ollama")
        os.environ.setdefault("ACRQA_OFFLINE", "1")
        from CORE.utils.egress_guard import maybe_install

        maybe_install()
    elif mode == "hybrid":
        # Cloud LLM + local OSV snapshot — no egress block
        os.environ.setdefault("ACRQA_LLM_PROVIDER", "groq")
    # cloud (default): nothing to override


class AnalysisPipeline:
    def __init__(self, target_dir="samples/realistic-issues", files=None, *, standalone=False):
        _apply_acrqa_mode()
        self.target_dir = target_dir
        self.db = NullDatabase() if standalone else Database()
        if not standalone and not self.db.available():
            logger.warning(
                "⚠️  PostgreSQL unavailable — running standalone (results not persisted). "
                "Start the DB to enable history, triage memory, and the dashboard."
            )
            self.db = NullDatabase()
        self.explainer = ExplanationEngine()
        self.files = files
        # Load per-repo config (.acrqa.yml)
        self.config = ConfigLoader(project_dir=target_dir).load()

    def run(
        self,
        repo_name="local",
        pr_number=None,
        limit=None,
        files=None,
        rich_output=False,
        baseline_run_id=None,
        json_output=False,
    ):
        """Run full analysis pipeline."""
        self.repo_name = repo_name
        logger.info("🚀 ACR-QA v5.0.0rc2 Analysis Pipeline")
        logger.info("=" * 50)

        # Step 0: Check rate limit
        logger.info("\n[0/5] Checking rate limit...")
        redis_host = os.getenv("REDIS_HOST", "localhost")
        redis_port = int(os.getenv("REDIS_PORT", 6379))

        rate_limiter = get_rate_limiter(redis_host=redis_host, redis_port=redis_port)
        allowed, retry_after = rate_limiter.check_rate_limit(repo_name, pr_number)

        if not allowed:
            logger.error("      ✗ RATE LIMITED!")
            logger.info(f"      Repository: {repo_name}")
            if pr_number:
                logger.info(f"      PR Number: {pr_number}")
            logger.info(f"      Retry after: {retry_after:.1f} seconds")
            logger.info("\n⚠️  Rate limit: ≤1 analysis per repo per minute")
            logger.info(f"    Please wait {retry_after:.1f}s before retrying.")
            return None

        logger.info("      ✓ Rate limit OK")

        # Step 1: Create analysis run
        logger.info("\n[1/5] Creating analysis run in database...")
        run_id = self.db.create_analysis_run(repo_name=repo_name, pr_number=pr_number)
        logger.info(f"      ✓ Run ID: {run_id}")

        # Step 2: Run detection tools
        logger.info("\n[2/5] Running detection tools...")
        logger.info("      - Ruff (style & practices)")
        logger.info("      - Semgrep (security & patterns)")
        logger.info("      - Vulture (unused code)")
        logger.info("      - jscpd (duplication)")

        # Check if analyzing specific files or entire directory
        if files:
            # Only analyze specific files (for PR diffs)
            logger.info(f"      - Analyzing {len(files)} changed files")
            analysis_dir = tempfile.mkdtemp(prefix="acrqa_diff_")
            try:
                for f in files:
                    src = Path(f)
                    if src.exists():
                        dest = Path(analysis_dir) / src.name
                        shutil.copy2(str(src), str(dest))
                subprocess.run(
                    ["bash", "TOOLS/run_checks.sh", analysis_dir],
                    check=True,
                    stdout=subprocess.DEVNULL if json_output else None,
                )
            finally:
                shutil.rmtree(analysis_dir, ignore_errors=True)
        else:
            subprocess.run(
                ["bash", "TOOLS/run_checks.sh", self.target_dir],
                check=True,
                stdout=subprocess.DEVNULL if json_output else None,
            )

        logger.info("      ✓ Detection complete")

        # Step 2b: Run extra scanners (secrets + SCA)
        logger.info("\n[2b/5] Running extra scanners...")
        target = analysis_dir if files and "analysis_dir" in dir() else self.target_dir
        extra_findings = self.run_extra_scanners(target)
        logger.info(f"      ✓ {len(extra_findings)} extra findings from secrets/SCA")

        # Step 3: Load and filter findings
        logger.info("\n[3/5] Loading normalized findings...")
        findings = self._load_findings()

        # Step 3a: Deep AST security pass — the deterministic engine behind the project's RealVuln
        # results, now the product's primary security detector. The legacy tool pass (Ruff/Semgrep/
        # Bandit) is strong on style/quality but produced almost no real security recall (≈1 finding on
        # a repo with dozens of real vulns); this closes that gap. Default-on; set ACRQA_DEEP_SCAN=0 to
        # disable. Additive + deduplicated; downstream exploit-verification is cost-capped (below) so
        # the extra volume stays within budget.
        if os.environ.get("ACRQA_DEEP_SCAN", "1") == "1":
            try:
                from CORE.engines.deep_scanner import run_deep_scan

                _deep = run_deep_scan(str(self.target_dir))
                _existing_keys = {
                    (str(f.get("file", "")), str(f.get("canonical_rule_id", "")), (f.get("line") or 0) // 5)
                    for f in findings
                }
                _deep_added = [
                    d
                    for d in _deep
                    if (str(d.get("file", "")), str(d.get("canonical_rule_id", "")), (d.get("line") or 0) // 5)
                    not in _existing_keys
                ]
                findings.extend(_deep_added)
                logger.info(
                    f"      ✓ Deep AST scan: {len(_deep)} security findings → {len(_deep_added)} new (additive)"
                )
            except Exception as _deep_err:
                logger.warning(f"Deep AST scan skipped: {_deep_err}")

        # Step 3b: LLM-augmented additive detection (--llm flag)
        # LLM finds what rules miss; gating holds precision ≥89%.
        # Union lift on RealVuln: +7.4pp recall (held-out: +5.2pp at 89.5% precision).
        if os.environ.get("ACRQA_LLM_DETECT") == "1":
            try:
                from CORE.engines.llm_detector import LLMDetector

                _llm_det = LLMDetector(use_cache=True)
                if _llm_det.available():
                    logger.info("      ✨ LLM detection pass (Groq llama-3.3-70b)...")
                    _llm_raw = _llm_det.detect_repo(str(self.target_dir))
                    _llm_gated = _llm_det.gate_findings(_llm_raw, str(self.target_dir))
                    _llm_dicts = [f.to_canonical_dict() for f in _llm_gated]
                    # Deduplicate against existing rule findings by (file, cwe-approx, line±5)
                    _existing_keys = {
                        (str(f.get("file", "")), str(f.get("canonical_rule_id", "")), (f.get("line") or 0) // 5)
                        for f in findings
                    }
                    _added = [
                        d
                        for d in _llm_dicts
                        if (str(d.get("file", "")), str(d.get("canonical_rule_id", "")), (d.get("line") or 0) // 5)
                        not in _existing_keys
                    ]
                    findings.extend(_added)
                    logger.info(
                        f"      ✓ LLM: {len(_llm_raw)} raw → {len(_llm_gated)} gated "
                        f"→ {len(_added)} new findings added (additive, gated)"
                    )
                else:
                    logger.warning("LLM detection: no Groq keys found, skipping")
            except Exception as _llm_err:
                logger.warning(f"LLM detection skipped: {_llm_err}")

        # Apply config filters: disabled rules, ignored paths, min severity
        findings = self._apply_config_filters(findings)

        # Triage Memory: suppress findings that match learned FP rules (Feature 6)
        from CORE.engines.triage_memory import TriageMemory

        findings, suppressed = TriageMemory().suppress_findings(findings, self.db)
        if suppressed:
            logger.info(f"      - Triage Memory: suppressed {suppressed} known false positive(s)")

        # Learned Suppression: semantic embedding-based FP suppression (Feature 10)
        try:
            from CORE.engines.learned_suppression import LearnedSuppressionEngine

            findings, sem_suppressed = LearnedSuppressionEngine().suppress(findings, self.db)
            if sem_suppressed:
                logger.info(f"      - Learned Suppression: {sem_suppressed} finding(s) zeroed by embedding similarity")
        except Exception as _ls_err:
            logger.warning(f"Learned suppression skipped: {_ls_err}")

        # Deduplicate findings (same file+line+rule from different tools)
        findings = self._deduplicate_findings(findings)

        # Global pre-processing cap: keep top findings by severity before running
        # expensive engines (taint, reachability, exploit).  The per-rule cap of 5
        # runs later but only after all DB/taint work is done — on intentionally-
        # vulnerable repos like bandit-test-cases (544 findings) this blows past
        # 900s.  500 is generous; real codebases rarely exceed this post-dedup.
        _SEV_RANK = {"high": 0, "critical": 0, "medium": 1, "low": 2, "info": 3}
        _GLOBAL_CAP = 500
        if len(findings) > _GLOBAL_CAP:
            findings = sorted(findings, key=lambda f: _SEV_RANK.get((f.get("severity") or "low").lower(), 3))
            logger.info(
                "Global findings cap: keeping top %d of %d (sorted by severity)",
                _GLOBAL_CAP,
                len(findings) + (len(findings) - _GLOBAL_CAP),
            )
            findings = findings[:_GLOBAL_CAP]

        # ── Per-finding enrichment, bounded by cost ──────────────────────────────────
        # Sort by severity so the most important findings get the (capped) expensive analysis first.
        # Taint + reachability are pure-Python and cheap; exploit-verification spins a Docker sandbox
        # per HIGH finding (~seconds each) and is the real cost. The legacy tool pass produced a
        # handful of security findings so this never mattered; the deep AST engine emits dozens, so we
        # bound each tier. For normal scans (few findings) both caps are no-ops — behavior unchanged.
        _sev_rank = {"high": 0, "critical": 0, "medium": 1, "low": 2, "info": 3}
        _ENRICH_CAP = int(os.environ.get("ACRQA_ENRICH_CAP", "150"))  # taint/reachability window
        _EXPLOIT_CAP = int(os.environ.get("ACRQA_EXPLOIT_CAP", "10"))  # Docker exploit-verify budget
        findings = sorted(findings, key=lambda f: _sev_rank.get((f.get("severity") or "low").lower(), 3))
        enrich_set, enrich_rest = findings[:_ENRICH_CAP], findings[_ENRICH_CAP:]

        # Taint Analyzer: detect user-input → dangerous-sink flows (Feature Phase-1)
        try:
            from CORE.engines.taint_analyzer import TaintAnalyzer

            enrich_set = TaintAnalyzer().enrich_findings(enrich_set, str(self.target_dir))
        except Exception as _ta_err:
            logger.warning(f"Taint analysis skipped: {_ta_err}")

        # Call Graph Reachability: penalise findings in dead-code functions (Feature 9)
        try:
            from CORE.engines.reachability import CallGraphReachability

            enrich_set = CallGraphReachability().enrich_findings(enrich_set, str(self.target_dir))
            dead = sum(1 for f in enrich_set if f.get("reachability_status") == "UNREACHABLE")
            if dead:
                logger.info(f"      - Reachability: {dead} finding(s) in unreachable functions (−20 confidence)")
        except Exception as _reach_err:
            logger.warning(f"Reachability enrichment skipped: {_reach_err}")

        # Proof-of-Exploit: Docker-based DAST verification — capped to the top HIGH findings since each
        # spins a sandbox. enrich_set is severity-sorted, so the slice is the highest-priority findings.
        if _EXPLOIT_CAP > 0:
            try:
                from CORE.engines.exploit_verifier import ExploitVerifier

                exploit_set, exploit_rest = enrich_set[:_EXPLOIT_CAP], enrich_set[_EXPLOIT_CAP:]
                exploit_set = ExploitVerifier().enrich_findings(
                    exploit_set, str(self.target_dir), db=self.db, target_repo=self.repo_name
                )
                enrich_set = exploit_set + exploit_rest
                verified = sum(1 for f in enrich_set if f.get("exploit_tier") == "verified-exploitable")
                if verified:
                    logger.info(f"      - Exploit Verifier: {verified} finding(s) confirmed exploitable via Docker PoC")
            except Exception as _ev_err:
                logger.warning(f"Exploit verification skipped: {_ev_err}")

        findings = enrich_set + enrich_rest

        # Confirmed Tier: classify each finding against the 4-criterion + reachability gate
        try:
            from CORE.engines.confirmed_tier import ConfirmedTierEngine

            findings = ConfirmedTierEngine().enrich_findings(findings)
            confirmed = sum(1 for f in findings if f.get("confirmed_tier"))
            if confirmed:
                logger.info(f"      - Confirmed Tier: {confirmed} finding(s) meet the 96.4%-precision gate")
        except Exception as _ct_err:
            logger.warning(f"Confirmed Tier classification skipped: {_ct_err}")

        # Cap findings per rule (max 5 per rule to prevent flooding)
        findings = self._cap_per_rule(findings, max_per_rule=5)

        # Sort findings: security/high first so they get explained within the limit
        findings = self._sort_by_priority(findings)

        total_findings = len(findings)
        logger.info(f"      ✓ {total_findings} issues after filtering & dedup")

        # Baseline comparison
        if baseline_run_id:
            logger.info(f"\n[3.5/5] Comparing against baseline run ID {baseline_run_id}...")
            baseline_findings = self.db.get_findings(run_id=baseline_run_id, limit=10000)
            baseline_fingerprints = set()
            for bf in baseline_findings:
                # Use DB fingerprint if added later, else recalculate
                fp = bf.get("fingerprint")
                if not fp:
                    import hashlib

                    evidence = bf.get("evidence", {})
                    if isinstance(evidence, str):
                        import json

                        try:
                            evidence = json.loads(evidence)
                        except:
                            evidence = {}
                    snippet = evidence.get("snippet", "")[:200]
                    raw = f"{bf.get('canonical_rule_id')}:{bf.get('file_path')}:{snippet}"
                    fp = hashlib.sha256(raw.encode("utf-8")).hexdigest()[:16]
                baseline_fingerprints.add(fp)

            new_findings_count = 0
            for f in findings:
                f_fp = f.get("fingerprint")
                if not f_fp:
                    import hashlib

                    snippet = f.get("evidence", {}).get("snippet", "")[:200]
                    raw = f"{f.get('canonical_rule_id')}:{f.get('file_path', f.get('file', ''))}:{snippet}"
                    f_fp = hashlib.sha256(raw.encode("utf-8")).hexdigest()[:16]
                    f["fingerprint"] = f_fp

                if f_fp in baseline_fingerprints:
                    f["is_new"] = False
                else:
                    f["is_new"] = True
                    new_findings_count += 1

            logger.info(
                f"      ✓ Delta summary: {new_findings_count} new findings, {len(findings) - new_findings_count} existing."
            )
        else:
            for f in findings:
                f["is_new"] = True

        # Step 4: Generate AI explanations (with caching)
        logger.info("[4/5] Generating AI explanations (Groq API)...")

        redis_client = rate_limiter.redis if rate_limiter and rate_limiter.redis else None
        self.explainer = ExplanationEngine(redis_client=redis_client)

        # Cap explanations using config.  DB inserts always happen for every
        # finding; only AI-explanation calls are gated by the limit so that
        # --no-ai (limit=0) still persists findings to the database.
        max_explanations = self.config.get("ai", {}).get("max_explanations", 50)
        if limit == 0:
            effective_limit = 0
        else:
            effective_limit = min(limit, max_explanations) if limit is not None else max_explanations

        # Insert ALL findings into DB regardless of explanation limit.
        findings_with_snippets = []
        for f in findings:
            f["_db_id"] = self.db.insert_finding(run_id, f)
            # Persist reachability result when available
            if f.get("reachability_status") and f["_db_id"]:
                try:
                    self.db.update_finding_reachability(
                        f["_db_id"],
                        f["reachability_status"],
                        f.get("reachability_penalty", 0),
                    )
                except Exception:
                    pass
            # Persist exploit verification result when available
            if f.get("exploit_tier") and f["_db_id"]:
                try:
                    self.db.update_finding_exploit_status(
                        f["_db_id"],
                        f["exploit_tier"],
                        f.get("exploit_proof"),
                        f.get("exploit_verified", False),
                    )
                except Exception:
                    pass

        # Only request AI explanations for the capped subset.
        findings_to_explain = findings[:effective_limit] if effective_limit else []
        for f in findings_to_explain:
            snippet = extract_code_snippet(
                f["file_path"] if "file_path" in f else f["file"], f["line"], context_lines=3
            )
            findings_with_snippets.append({"finding": f, "snippet": snippet})

        logger.info(f"      Batching {len(findings_with_snippets)} explanations...")

        start_time = time.time()
        explanations = self.explainer.generate_explanation_batch(findings_with_snippets)
        total_time = int((time.time() - start_time) * 1000)

        logger.info(f"✓ ({total_time}ms total)")

        for i, (f_data, expl) in enumerate(zip(findings_with_snippets, explanations, strict=False), 1):
            f = f_data["finding"]
            rule_id = f.get("canonical_rule_id", f.get("rule_id", "UNKNOWN"))

            # If gather caught an exception, it might be an Exception object
            if isinstance(expl, Exception):
                logger.error(f"      [{i}/{len(findings_to_explain)}] {rule_id} ✗ Error: {expl}")
                # Provide a fallback
                fallback_expl = {
                    "model_name": self.explainer.model,
                    "prompt_filled": "",
                    "response_text": self.explainer.get_fallback_explanation(f),
                    "temperature": self.explainer.temperature,
                    "max_tokens": self.explainer.max_tokens,
                    "tokens_used": None,
                    "latency_ms": 0,
                    "cost_usd": 0,
                    "status": "fallback",
                    "error": str(expl),
                }
                self.db.insert_explanation(f["_db_id"], fallback_expl)
            else:
                latency = expl.get("latency_ms", 0)
                logger.info(f"      [{i}/{len(findings_to_explain)}] {rule_id} ✓ ({latency}ms)")
                self.db.insert_explanation(f["_db_id"], expl)

        # Triage Agent: multi-step LLM reasoning on HIGH/CRITICAL findings (Phase 3)
        # Skip when limit=0 (--no-ai mode) to avoid Groq API calls in eval/CI contexts.
        try:
            from CORE.engines.triage_agent import TriageAgent

            agent = TriageAgent()
            if agent.is_available and effective_limit != 0:
                findings = agent.enrich_findings(findings, target_dir=str(self.target_dir))
                for f in findings:
                    if "_db_id" in f and f.get("triage_verdict"):
                        self.db.update_finding_triage(
                            f["_db_id"],
                            f["triage_verdict"],
                            f.get("triage_reasoning", ""),
                            f.get("triage_confidence_delta", 0.0),
                        )
            else:
                logger.debug("Triage agent skipped: no LLM key")
        except Exception as _ta_err:
            logger.warning(f"Triage agent skipped: {_ta_err}")

        # FinOps: aggregate token cost across all explanations (task 12.32)
        try:
            total_tokens = sum((e.get("tokens_used") or 0) for e in explanations if isinstance(e, dict))
            total_cost = sum((e.get("cost_usd") or 0.0) for e in explanations if isinstance(e, dict))
            groq_reqs = sum(
                1 for e in explanations if isinstance(e, dict) and e.get("status") not in ("fallback", "cached")
            )
            if total_tokens > 0:
                self.db.update_run_cost(run_id, total_tokens, total_cost, groq_reqs)
                logger.info(f"   FinOps: {total_tokens} tokens · ${total_cost:.6f} · {groq_reqs} requests")
        except Exception as _cost_err:
            logger.debug(f"Cost telemetry skipped: {_cost_err}")

        # Mark run as complete
        self.db.complete_analysis_run(run_id, total_findings)

        # Save run ID for GitHub Actions
        try:
            with open(".acr_run_id.txt", "w") as f:
                f.write(str(run_id))
        except OSError:
            pass

        # Step 5: Quality Gate
        logger.info("\n[5/5] Quality Gate evaluation...")
        gate = QualityGate(config=self.config)
        gate_result = gate.evaluate(findings)

        if rich_output:
            self._print_rich_output(findings, gate_result, run_id, len(findings_to_explain))
        else:
            gate.print_report(gate_result)
            logger.info(f"\n   Run ID: {run_id}")
            logger.info(f"   Explanations Generated: {len(findings_to_explain)}")
            logger.info("\nNext Steps:")
            logger.info("   View dashboard: uvicorn FRONTEND.api.main:app --port 8000")
            logger.info(f"   Generate report: python3 scripts/generate_report.py {run_id}")
            logger.info(f"   Export SARIF: python3 scripts/export_sarif.py --run-id {run_id}")

        # Return exit code info
        # Feature 9: Cross-language correlation
        try:
            from CORE.engines.cross_language_correlator import CrossLanguageCorrelator

            correlator = CrossLanguageCorrelator(str(self.target_dir))
            findings, corr_groups = correlator.enrich_findings(findings)
            if corr_groups:
                logger.info(f"\n[+] Cross-language correlations: {len(corr_groups)} chain(s) detected")
                for g in corr_groups:
                    logger.info(f"    [{g.combined_severity.upper()}] {g.correlation_type}: {g.chain_description[:80]}")

                # Save correlation results to the database
                for f in findings:
                    if "_db_id" in f and "correlation_chain" in f:
                        evidence = f.get("evidence", {})
                        if isinstance(evidence, str):
                            import json

                            try:
                                evidence = json.loads(evidence)
                            except Exception:
                                evidence = {}
                        evidence["correlation_chain"] = f["correlation_chain"]
                        evidence["correlation_severity"] = f.get("correlation_severity", "high")

                        self.db.update_finding_correlation(
                            finding_id=f["_db_id"], confidence_score=f.get("confidence_score"), evidence=evidence
                        )
        except Exception as e:
            logger.error(f"Cross-language correlation error: {e}")

        self._gate_passed = not gate.should_block(gate_result)
        self._gate_comment = gate.format_gate_comment(gate_result)

        # Persist FINAL filtered/deduped/capped findings.
        # Per-PID filename mitigates `findings.json` collisions when scans run
        # concurrently, but does NOT fix the deeper issue: intermediate tool
        # outputs (ruff.json, bandit.json, semgrep.json, etc.) in DATA/outputs/
        # are also shared across processes. Run scans sequentially for correct
        # results until per-process workspaces are implemented.
        import json as _json
        import os as _os

        output_path = Path("DATA/outputs")
        output_path.mkdir(parents=True, exist_ok=True)
        with open(output_path / "findings.json", "w") as _fp:
            _json.dump(findings, _fp, indent=2, default=str)
        with open(output_path / f"findings_pid{_os.getpid()}.json", "w") as _fp:
            _json.dump(findings, _fp, indent=2, default=str)

        # Provenance Attestation: sign scan metadata (Feature 13)
        try:
            from CORE.engines.attestation import AttestationEngine

            scan_summary = {
                "repo_name": str(self.target_dir),
                "total_findings": len(findings),
                "findings": _json.loads(_json.dumps(findings, default=str)),
                "high_count": sum(1 for f in findings if f.get("canonical_severity") == "high"),
                "medium_count": sum(1 for f in findings if f.get("canonical_severity") == "medium"),
                "low_count": sum(1 for f in findings if f.get("canonical_severity") == "low"),
                "reachability_enabled": True,
                "verified_exploitable": sum(1 for f in findings if f.get("exploit_tier") == "verified-exploitable"),
                "suppressed_by_embedding": sum(1 for f in findings if f.get("suppressed_by_embedding")),
            }
            AttestationEngine().attest_scan(run_id, scan_summary, self.db)
        except Exception as _att_err:
            logger.warning(f"Attestation skipped: {_att_err}")

        return run_id

    def _print_rich_output(self, findings, gate_result, run_id, num_explained):
        """Display findings using Rich library for beautiful terminal output."""
        from rich.console import Console
        from rich.panel import Panel
        from rich.table import Table

        console = Console()

        # ── Findings Table ──
        table = Table(
            title="🔍 ACR-QA Analysis Results",
            show_lines=True,
            title_style="bold cyan",
            border_style="dim",
        )
        table.add_column("#", style="dim", width=4, justify="right")
        table.add_column("Severity", width=10, justify="center")
        table.add_column("Rule", style="cyan", width=16)
        table.add_column("Category", width=12)
        table.add_column("File", style="blue")
        table.add_column("Line", width=6, justify="right")
        table.add_column("Message", style="white", max_width=50)

        severity_colors = {"high": "red bold", "medium": "yellow", "low": "green"}
        severity_icons = {"high": "🔴", "medium": "🟡", "low": "🟢"}

        for i, f in enumerate(findings[:50], 1):
            sev = f.get("canonical_severity", f.get("severity", "low")).lower()
            rule = f.get("canonical_rule_id", f.get("rule_id", "UNKNOWN"))
            cat = f.get("category", "unknown")
            filepath = f.get("file", "unknown")
            # Shorten file path for display
            if len(filepath) > 35:
                filepath = "..." + filepath[-32:]
            line = str(f.get("line", "?"))
            msg = f.get("message", f.get("description", ""))[:50]

            icon = severity_icons.get(sev, "⚪")
            color = severity_colors.get(sev, "white")

            table.add_row(
                str(i),
                f"[{color}]{icon} {sev.upper()}[/{color}]",
                rule,
                cat,
                filepath,
                line,
                msg,
            )

        if len(findings) > 50:
            table.add_row(
                "...",
                "",
                f"[dim]+{len(findings) - 50} more[/dim]",
                "",
                "",
                "",
                "",
            )

        console.print()
        console.print(table)

        # ── Quality Gate Panel ──
        counts = gate_result["counts"]
        status = "[green bold]✅ PASSED[/green bold]" if gate_result["passed"] else "[red bold]❌ FAILED[/red bold]"
        checks_text = ""
        for check in gate_result["checks"]:
            icon = "✅" if check["passed"] else "❌"
            checks_text += f"  {icon} {check['message']}\n"

        gate_content = (
            f"  Status: {status}\n"
            f"  Total: {counts['total']}  │  "
            f"🔴 High: {counts['high']}  │  "
            f"🟡 Medium: {counts['medium']}  │  "
            f"🟢 Low: {counts['low']}\n\n"
            f"{checks_text}\n"
            f"  [dim]Run ID: {run_id}  │  Explanations: {num_explained}[/dim]\n"
            f"  [dim]Dashboard: uvicorn FRONTEND.api.main:app --port 8000[/dim]\n"
            f"  [dim]Report: python3 scripts/generate_report.py {run_id}[/dim]\n"
            f"  [dim]SARIF: python3 scripts/export_sarif.py --run-id {run_id}[/dim]"
        )

        panel = Panel(
            gate_content,
            title="🚦 Quality Gate",
            border_style="green" if gate_result["passed"] else "red",
            padding=(1, 2),
        )
        console.print(panel)

    def _apply_config_filters(self, findings):
        """Filter findings based on .acrqa.yml configuration."""
        loader = ConfigLoader.__new__(ConfigLoader)
        loader.project_dir = Path(self.target_dir)
        loader._config = self.config

        filtered = []
        removed_rules = 0
        removed_paths = 0
        removed_severity = 0

        min_sev = self.config.get("reporting", {}).get("min_severity", "low")
        sev_order = {"high": 3, "medium": 2, "low": 1}
        min_sev_level = sev_order.get(min_sev, 1)

        for f in findings:
            rule_id = f.get("canonical_rule_id", f.get("rule_id", ""))

            # Check if rule is disabled
            if not loader.is_rule_enabled(rule_id):
                removed_rules += 1
                continue

            # Check if file path is ignored
            file_path = f.get("file_path", f.get("file", ""))
            if loader.should_ignore_path(file_path):
                removed_paths += 1
                continue

            # Check minimum severity
            sev = f.get("canonical_severity", f.get("severity", "low")).lower()
            if sev_order.get(sev, 1) < min_sev_level:
                removed_severity += 1
                continue

            # Apply severity overrides
            override = loader.get_severity_override(rule_id)
            if override:
                f["canonical_severity"] = override
                f["severity"] = override

            filtered.append(f)

        if removed_rules or removed_paths or removed_severity:
            logger.info(
                f"      - Config filters: removed {removed_rules} disabled rules, "
                f"{removed_paths} ignored paths, {removed_severity} below min severity"
            )

        return filtered

    def _deduplicate_findings(self, findings):
        """Remove duplicate findings from multiple tools on the same line.

        Two-pass approach:
        1. Exact dedup: same file + line + canonical rule → keep higher-priority tool
        2. Cross-tool dedup: same file + line + same security category → keep higher-priority tool
           This catches Semgrep CUSTOM-shell-injection + Bandit SECURITY-024 on the same line.
        """
        # Tool priority: prefer Bandit/Semgrep over general linters
        tool_priority = {
            "bandit": 3,
            "semgrep": 3,
            "secrets": 3,
            "vulture": 2,
            "radon": 2,
            "ruff": 1,
            "jscpd": 1,
        }

        # Cross-tool category groups — rules that detect the same class of issue
        CROSS_TOOL_GROUPS = {
            "shell-injection": {
                "SECURITY-020",
                "SECURITY-021",
                "SECURITY-024",
                "SECURITY-025",
                "CUSTOM-shell-injection",
                "CUSTOM-command-injection",
            },
            "pickle-unsafe": {"SECURITY-008", "CUSTOM-unsafe-pickle"},
            "eval-exec": {"SECURITY-001", "CUSTOM-dangerous-eval-usage"},
            "hardcoded-password": {"SECURITY-005", "CUSTOM-hardcoded-password", "HARDCODE-001"},
            "sql-injection": {"SECURITY-027", "CUSTOM-sql-injection"},
            "weak-hash-md5": {"SECURITY-009", "CRYPTO-001"},
            "bare-except": {"EXCEPT-001", "CUSTOM-bare-except"},
        }

        # Build reverse lookup: rule_id → group_name
        rule_to_group = {}
        for group_name, rule_ids in CROSS_TOOL_GROUPS.items():
            for rid in rule_ids:
                rule_to_group[rid] = group_name

        def _get_tool_priority(f):
            return tool_priority.get(f.get("tool", ""), 0)

        # Pass 1: Exact dedup (same file + line + rule)
        seen_exact = {}
        for f in findings:
            file_path = f.get("file_path", f.get("file", ""))
            line = f.get("line_number", f.get("line", 0))
            rule = f.get("canonical_rule_id", f.get("rule_id", ""))
            key = (file_path, line, rule)

            if key not in seen_exact:
                seen_exact[key] = f
            elif _get_tool_priority(f) > _get_tool_priority(seen_exact[key]):
                seen_exact[key] = f

        after_exact = list(seen_exact.values())

        # Pass 2: Cross-tool dedup (same file + line + same category group)
        seen_cross = {}
        final = []
        for f in after_exact:
            file_path = f.get("file_path", f.get("file", ""))
            line = f.get("line_number", f.get("line", 0))
            rule = f.get("canonical_rule_id", f.get("rule_id", ""))
            group = rule_to_group.get(rule)

            if group:
                cross_key = (file_path, line, group)
                if cross_key not in seen_cross:
                    seen_cross[cross_key] = f
                elif _get_tool_priority(f) > _get_tool_priority(seen_cross[cross_key]):
                    seen_cross[cross_key] = f
                # Skip — will add from seen_cross later
            else:
                final.append(f)

        final.extend(seen_cross.values())

        removed = len(findings) - len(final)
        if removed:
            logger.info(f"      - Dedup: removed {removed} duplicate findings")
        return final

    def _cap_per_rule(self, findings, max_per_rule=5):
        """Cap findings per rule ID to prevent a single noisy rule from flooding results."""
        rule_counts = {}
        capped = []
        removed = 0

        for f in findings:
            rule = f.get("canonical_rule_id", f.get("rule_id", ""))
            rule_counts[rule] = rule_counts.get(rule, 0) + 1
            if rule_counts[rule] <= max_per_rule:
                capped.append(f)
            else:
                removed += 1

        if removed:
            logger.info(f"      - Per-rule cap: removed {removed} excess findings (max {max_per_rule}/rule)")
        return capped

    def _sort_by_priority(self, findings):
        """Sort findings so high-severity and security findings come first.
        This ensures they get AI explanations within the explanation limit."""
        severity_order = {"high": 0, "medium": 1, "low": 2}
        category_order = {"security": 0, "design": 1, "best-practice": 2, "dead-code": 3, "style": 4, "duplication": 5}

        def sort_key(f):
            sev = f.get("canonical_severity", f.get("severity", "low")).lower()
            cat = f.get("category", "style").lower()
            return (severity_order.get(sev, 3), category_order.get(cat, 6))

        return sorted(findings, key=sort_key)

    def run_js(self, repo_name="local", pr_number=None, limit=None, rich_output=False) -> int | None:
        """
        Run the full JS/TS analysis pipeline through AnalysisPipeline.
        Mirrors run() but uses JavaScriptAdapter instead of shell-based Python tools.
        Goes through the same pipeline steps: extra scanners, config filters,
        dedup, cap, sort, AI explanations, quality gate.
        """
        self.repo_name = repo_name
        import dataclasses

        from CORE.adapters.js_adapter import JavaScriptAdapter

        logger.info(f"\n🟨 ACR-QA JS/TS Adapter — analyzing {self.target_dir}")
        logger.info("=" * 50)

        # Step 0: Rate limit
        import os

        from CORE.utils.rate_limiter import get_rate_limiter

        redis_host = os.getenv("REDIS_HOST", "localhost")
        redis_port = int(os.getenv("REDIS_PORT", 6379))
        rate_limiter = get_rate_limiter(redis_host=redis_host, redis_port=redis_port)
        allowed, retry_after = rate_limiter.check_rate_limit(repo_name, pr_number)
        if not allowed:
            logger.error(f"      ✗ RATE LIMITED — retry after {retry_after:.1f}s")
            return None

        # Step 1: Create analysis run
        run_id = self.db.create_analysis_run(repo_name=repo_name, pr_number=pr_number)
        logger.info(f"\n[1/5] Created database run ID: {run_id}")

        # Step 2: Run JS tools
        logger.info("\n[2/5] Running JS/TS detection tools...")
        js_adapter = JavaScriptAdapter(target_dir=self.target_dir)

        tools_status = js_adapter.check_tools_available()
        if not tools_status.get("npm"):
            logger.error(
                "      ✗ ERROR: 'npm' is missing from the environment. Please install Node.js/npm to analyze JS/TS projects."
            )
            return None

        results = js_adapter.run_tools()
        findings_obj = js_adapter.get_all_findings(results)

        # Convert to dicts and set canonical field aliases
        findings = [dataclasses.asdict(f) if hasattr(f, "__dataclass_fields__") else vars(f) for f in findings_obj]
        for f in findings:
            f.setdefault("canonical_rule_id", f.get("rule_id", "UNKNOWN"))
            f.setdefault("canonical_severity", f.get("severity", "low"))
            f.setdefault("file_path", f.get("file", ""))
            f.setdefault("line_number", f.get("line", 0))

        logger.info(f"      ✓ {len(findings)} raw findings from JS tools")

        # Step 2b: Extra scanners (CBoM — secrets/SCA not applicable for JS targets)
        logger.info("\n[2b/5] Running extra scanners...")
        try:
            from CORE.engines.cbom_scanner import CBoMScanner

            cbom = CBoMScanner(target_dir=str(self.target_dir))
            cbom_report = cbom.scan()
            cbom_findings = cbom.to_findings(cbom_report)
            findings.extend(cbom_findings)
            logger.info(
                f"      - CBoM: {cbom_report.total_usages} crypto usages — "
                f"🔴{cbom_report.unsafe_count} unsafe  "
                f"🟡{cbom_report.warn_count} warn  "
                f"🟢{cbom_report.safe_count} safe"
            )
        except Exception as e:
            logger.error(f"      - CBoM scan error: {e}")

        # Dependency reachability enrichment
        try:
            from CORE.engines.dependency_reachability import DependencyReachabilityChecker

            checker = DependencyReachabilityChecker(str(self.target_dir))
            findings = checker.enrich_findings(findings)
            # Count how many npm findings got reachability data
            enriched = [f for f in findings if "reachability_level" in f]
            if enriched:
                direct = sum(1 for f in enriched if f.get("reachability_level") == "DIRECT")
                transitive = sum(1 for f in enriched if f.get("reachability_level") == "TRANSITIVE")
                unknown = sum(1 for f in enriched if f.get("reachability_level") == "UNKNOWN")
                logger.info(
                    f"      - Reachability: {len(enriched)} npm findings — "
                    f"🔴{direct} direct  🟡{transitive} transitive  ⚪{unknown} unknown"
                )
        except Exception as e:
            logger.error(f"      - Reachability check error: {e}")

        # Step 3: Apply same pipeline filters as Python path
        logger.info("\n[3/5] Filtering and normalizing findings...")
        findings = self._apply_config_filters(findings)

        # Triage Memory: suppress findings that match learned FP rules (Feature 6)
        from CORE.engines.triage_memory import TriageMemory

        findings, suppressed = TriageMemory().suppress_findings(findings, self.db)
        if suppressed:
            logger.info(f"      - Triage Memory: suppressed {suppressed} known false positive(s)")

        # Learned Suppression: semantic embedding-based FP suppression (Feature 10)
        try:
            from CORE.engines.learned_suppression import LearnedSuppressionEngine

            findings, sem_suppressed = LearnedSuppressionEngine().suppress(findings, self.db)
            if sem_suppressed:
                logger.info(f"      - Learned Suppression: {sem_suppressed} finding(s) zeroed by embedding similarity")
        except Exception as _ls_err:
            logger.warning(f"Learned suppression skipped: {_ls_err}")

        findings = self._deduplicate_findings(findings)

        # Call Graph Reachability for any Python files in JS repo (Feature 9)
        try:
            from CORE.engines.reachability import CallGraphReachability

            findings = CallGraphReachability().enrich_findings(findings, str(self.target_dir))
            dead = sum(1 for f in findings if f.get("reachability_status") == "UNREACHABLE")
            if dead:
                logger.info(f"      - Reachability: {dead} finding(s) in unreachable functions (−20 confidence)")
        except Exception as _reach_err:
            logger.warning(f"Reachability enrichment skipped: {_reach_err}")

        # Proof-of-Exploit: Docker-based DAST verification for HIGH findings (Feature 12)
        try:
            from CORE.engines.exploit_verifier import ExploitVerifier

            findings = ExploitVerifier().enrich_findings(
                findings, str(self.target_dir), db=self.db, target_repo=self.repo_name
            )
            verified = sum(1 for f in findings if f.get("exploit_tier") == "verified-exploitable")
            if verified:
                logger.info(f"      - Exploit Verifier: {verified} finding(s) confirmed exploitable via Docker PoC")
        except Exception as _ev_err:
            logger.warning(f"Exploit verification skipped: {_ev_err}")

        # Confirmed Tier: classify each finding against the 4-criterion + reachability gate
        try:
            from CORE.engines.confirmed_tier import ConfirmedTierEngine

            findings = ConfirmedTierEngine().enrich_findings(findings)
            confirmed = sum(1 for f in findings if f.get("confirmed_tier"))
            if confirmed:
                logger.info(f"      - Confirmed Tier: {confirmed} finding(s) meet the 96.4%-precision gate")
        except Exception as _ct_err:
            logger.warning(f"Confirmed Tier classification skipped: {_ct_err}")

        findings = self._sort_by_priority(findings)
        total_findings = len(findings)
        logger.info(f"      ✓ {total_findings} issues after filtering & dedup")

        # Step 4: AI explanations
        logger.info("\n[4/5] Generating AI explanations (Groq API)...")
        redis_client = rate_limiter.redis if rate_limiter and rate_limiter.redis else None
        self.explainer = ExplanationEngine(redis_client=redis_client)

        max_explanations = self.config.get("ai", {}).get("max_explanations", 50)
        effective_limit = min(limit, max_explanations) if limit is not None else max_explanations

        # If limit is explicitly 0 (no-ai), don't explain anything
        if limit == 0:
            findings_to_explain = []
            logger.info("      - AI explanations disabled (--no-ai)")
        else:
            # For JS: only explain HIGH findings by default to keep latency low
            high_findings = [f for f in findings if f.get("canonical_severity") == "high"]
            findings_to_explain = high_findings[:effective_limit] if effective_limit else high_findings

        findings_with_snippets = []
        for f in findings:
            f["_db_id"] = self.db.insert_finding(run_id, f)
            # Persist exploit verification result when available
            if f.get("exploit_tier") and f["_db_id"]:
                try:
                    self.db.update_finding_exploit_status(
                        f["_db_id"],
                        f["exploit_tier"],
                        f.get("exploit_proof"),
                        f.get("exploit_verified", False),
                    )
                except Exception:
                    pass
            if f in findings_to_explain:
                snippet = extract_code_snippet(
                    f.get("file_path", f.get("file", "")),
                    f.get("line", 0),
                    context_lines=3,
                )
                findings_with_snippets.append({"finding": f, "snippet": snippet})

        if findings_with_snippets:
            logger.info(f"      Batching {len(findings_with_snippets)} HIGH explanations...")
            import time as _time

            start_time = _time.time()
            explanations = self.explainer.generate_explanation_batch(findings_with_snippets)
            total_time = int((_time.time() - start_time) * 1000)
            logger.info(f"✓ ({total_time}ms total)")
            for f_data, expl in zip(findings_with_snippets, explanations, strict=False):
                f = f_data["finding"]
                rule_id = f.get("canonical_rule_id", "UNKNOWN")
                if isinstance(expl, Exception):
                    logger.error(f"      ✗ {rule_id}: {expl}")
                else:
                    self.db.insert_explanation(f["_db_id"], expl)
        else:
            logger.info("      (no HIGH findings to explain)")

        # Mark run complete
        self.db.complete_analysis_run(run_id, total_findings)

        # Save run ID for GitHub Actions
        try:
            with open(".acr_run_id.txt", "w") as fh:
                fh.write(str(run_id))
        except OSError:
            pass

        # Step 5: Quality gate
        logger.info("\n[5/5] Quality Gate evaluation...")
        gate = QualityGate(config=self.config)
        gate_result = gate.evaluate(findings)

        if rich_output:
            self._print_rich_output(findings, gate_result, run_id, len(findings_with_snippets))
        else:
            gate.print_report(gate_result)
            logger.info(f"\n   Run ID: {run_id}")
            logger.info(f"   Explanations Generated: {len(findings_with_snippets)}")
            logger.info("\nNext Steps:")
            logger.info("   View dashboard: uvicorn FRONTEND.api.main:app --port 8000")
            logger.info(f"   Generate report: python3 scripts/generate_report.py {run_id}")

        # Feature 9: Cross-language correlation
        try:
            from CORE.engines.cross_language_correlator import CrossLanguageCorrelator

            correlator = CrossLanguageCorrelator(str(self.target_dir))
            findings, corr_groups = correlator.enrich_findings(findings)
            if corr_groups:
                logger.info(f"\n[+] Cross-language correlations: {len(corr_groups)} chain(s) detected")
                for g in corr_groups:
                    logger.info(f"    [{g.combined_severity.upper()}] {g.correlation_type}: {g.chain_description[:80]}")

                # Save correlation results to the database
                for f in findings:
                    if "_db_id" in f and "correlation_chain" in f:
                        evidence = f.get("evidence", {})
                        if isinstance(evidence, str):
                            import json

                            try:
                                evidence = json.loads(evidence)
                            except Exception:
                                evidence = {}
                        evidence["correlation_chain"] = f["correlation_chain"]
                        evidence["correlation_severity"] = f.get("correlation_severity", "high")

                        self.db.update_finding_correlation(
                            finding_id=f["_db_id"], confidence_score=f.get("confidence_score"), evidence=evidence
                        )
        except Exception as e:
            logger.error(f"Cross-language correlation error: {e}")

        self._gate_passed = not gate.should_block(gate_result)
        self._gate_comment = gate.format_gate_comment(gate_result)

        # Print summary
        high = sum(1 for f in findings if f.get("canonical_severity") == "high")
        med = sum(1 for f in findings if f.get("canonical_severity") == "medium")
        low = sum(1 for f in findings if f.get("canonical_severity") == "low")
        logger.info(f"\n  Total findings: {total_findings}")
        logger.info(f"  🔴 High: {high}  🟡 Medium: {med}  🟢 Low: {low}")
        for err in results.get("errors", []):
            logger.info(f"  ⚠️  {err}")

        # Write findings.json so --json flag can read it.
        # Per-PID filename prevents collisions when multiple scans run concurrently
        # (run_id may be None if DB is unavailable; PID is always defined).
        # Legacy `findings.json` kept for backward-compat with helper scripts.
        import json as _json
        import os as _os

        output_path = Path("DATA/outputs")
        output_path.mkdir(parents=True, exist_ok=True)
        with open(output_path / "findings.json", "w") as _fp:
            _json.dump(findings, _fp, indent=2, default=str)
        with open(output_path / f"findings_pid{_os.getpid()}.json", "w") as _fp:
            _json.dump(findings, _fp, indent=2, default=str)

        # Provenance Attestation: sign scan metadata (Feature 13)
        try:
            from CORE.engines.attestation import AttestationEngine

            scan_summary = {
                "repo_name": str(self.target_dir),
                "total_findings": len(findings),
                "findings": _json.loads(_json.dumps(findings, default=str)),
                "high_count": sum(1 for f in findings if f.get("canonical_severity") == "high"),
                "medium_count": sum(1 for f in findings if f.get("canonical_severity") == "medium"),
                "low_count": sum(1 for f in findings if f.get("canonical_severity") == "low"),
                "reachability_enabled": True,
                "verified_exploitable": sum(1 for f in findings if f.get("exploit_tier") == "verified-exploitable"),
                "suppressed_by_embedding": sum(1 for f in findings if f.get("suppressed_by_embedding")),
            }
            AttestationEngine().attest_scan(run_id, scan_summary, self.db)
        except Exception as _att_err:
            logger.warning(f"Attestation skipped: {_att_err}")

        return run_id

    def run_extra_scanners(self, target_dir):
        """Run secrets detection, SCA scanning, and CBoM as part of the pipeline."""
        extra_findings = []

        try:
            from CORE.engines.secrets_detector import SecretsDetector

            logger.info("      - Secrets Detector (hardcoded credentials)")
            detector = SecretsDetector()
            results = detector.scan_directory(target_dir)
            if results.get("findings"):
                canonical = detector.to_canonical_findings(results["findings"])
                extra_findings.extend(canonical)
                logger.info(f"        → {len(results['findings'])} secrets found")
            else:
                logger.info("        → Clean (no secrets)")
        except Exception as e:
            logger.error(f"        ✗ Secrets scan error: {e}")

        try:
            from CORE.engines.sca_scanner import SCAScanner

            logger.info("      - SCA Scanner (dependency vulnerabilities)")
            scanner = SCAScanner(project_dir=target_dir)
            results = scanner.scan()
            if results.get("vulnerabilities"):
                extra_findings.extend(results.get("findings", []))
                logger.info(f"        → {len(results['vulnerabilities'])} vulnerabilities found")
            else:
                logger.info("        → Clean (no known vulnerabilities)")
        except Exception as e:
            logger.error(f"        ✗ SCA scan error: {e}")

        try:
            from CORE.engines.cbom_scanner import CBoMScanner

            logger.info("      - CBoM Scanner (cryptographic bill of materials)")
            cbom = CBoMScanner(target_dir=target_dir)
            report = cbom.scan()
            cbom_findings = cbom.to_findings(report)
            extra_findings.extend(cbom_findings)
            unsafe = report.unsafe_count
            warn = report.warn_count
            safe = report.safe_count
            algos = ", ".join(f"{k}×{v}" for k, v in report.algorithms_found.items()) or "none"
            logger.info(
                f"        → {report.total_usages} crypto usages: 🔴{unsafe} unsafe  🟡{warn} warn  🟢{safe} safe"
            )
            logger.info(f"        → Algorithms: {algos}")
        except Exception as e:
            logger.error(f"        ✗ CBoM scan error: {e}")

        try:
            from CORE.engines.trivy_adapter import TrivyAdapter

            adapter = TrivyAdapter()
            if adapter.available:
                logger.info("      - Trivy (container/IaC/dependency scan)")
                trivy_findings = adapter.scan_directory(target_dir)
                extra_findings.extend(trivy_findings)
                logger.info(f"        → {len(trivy_findings)} finding(s)")
            else:
                logger.debug("Trivy not installed — skipping")
        except Exception as e:
            logger.error(f"        ✗ Trivy scan error: {e}")

        try:
            from CORE.engines.trufflehog_adapter import TruffleHogAdapter

            adapter = TruffleHogAdapter()
            if adapter.available:
                logger.info("      - TruffleHog (verified secrets detection)")
                th_findings = adapter.scan_directory(target_dir)
                extra_findings.extend(th_findings)
                logger.info(f"        → {len(th_findings)} secret(s)")
            else:
                logger.debug("TruffleHog not installed — regex secrets detector active")
        except Exception as e:
            logger.error(f"        ✗ TruffleHog scan error: {e}")

        return extra_findings

    def _load_findings(self):
        from CORE.engines.normalizer import normalize_all

        logger.info("      - Normalizing tool outputs...")
        findings = normalize_all("DATA/outputs")

        with open("DATA/outputs/findings.json", "w") as f:
            json.dump([f.to_dict() for f in findings], f, indent=2)

        return [f.to_dict() for f in findings]


def get_diff_files(base_branch: str = "main") -> list:
    """Get changed Python files from git diff against base branch."""
    try:
        result = subprocess.run(
            ["git", "diff", "--name-only", "--diff-filter=ACM", base_branch],
            capture_output=True,
            text=True,
            check=True,
        )
        files = [f.strip() for f in result.stdout.strip().split("\n") if f.strip()]
        py_files = [f for f in files if f.endswith(".py")]
        return py_files
    except subprocess.CalledProcessError:
        logger.info("⚠️ Could not get git diff. Analyzing full directory instead.")
        return []


def _publish_run_id(path: Path | None, run_id: int | None) -> None:
    if path is not None:
        if not isinstance(run_id, int) or run_id < 1:
            raise SystemExit("A durable scan run is required to publish a run ID")
        path.write_text(f"{run_id}\n")


def main():
    parser = argparse.ArgumentParser(
        description="ACR-QA v5.0.0rc2 Analysis Pipeline",
        formatter_class=argparse.RawDescriptionHelpFormatter,
        epilog="""examples:
  python -m CORE --target-dir ./myproject
  python -m CORE --target-dir ./myproject --limit 0 --no-ai
  python -m CORE --target-dir ./myproject --json > results.json
  python -m CORE --target-dir ./myproject --rich --auto-fix""",
    )
    parser.add_argument("--target-dir", default="samples/realistic-issues", help="Directory to analyze")
    parser.add_argument("--repo-name", default="local", help="Repository name")
    parser.add_argument("--standalone", action="store_true", help="Run without PostgreSQL persistence")
    parser.add_argument("--run-id-file", type=Path, help="Write the completed database run ID to this file")
    parser.add_argument("--pr-number", type=int, help="Pull request number")
    parser.add_argument("--limit", type=int, default=None, help="Limit explanations (for speed)")
    parser.add_argument(
        "--diff-only",
        action="store_true",
        help="Only analyze files changed in git diff (PR diff mode)",
    )
    parser.add_argument(
        "--diff-base",
        default="main",
        help="Base branch for diff comparison (default: main)",
    )
    parser.add_argument(
        "--baseline",
        type=int,
        dest="baseline_run_id",
        help="Baseline Run ID to compare against and mark new findings",
    )
    parser.add_argument(
        "--auto-fix",
        action="store_true",
        help="Generate auto-fix suggestions for fixable issues",
    )
    parser.add_argument(
        "--rich",
        action="store_true",
        help="Use Rich library for beautiful terminal output (tables, colors, panels)",
    )
    parser.add_argument(
        "--version",
        action="version",
        version="ACR-QA v5.0.0rc2",
        help="Show program's version number and exit.",
    )
    parser.add_argument(
        "--no-ai",
        action="store_false",
        dest="ai",
        help="Skip AI explanation step (faster; useful for CI or large repos)",
    )
    parser.add_argument(
        "--verbose",
        action="store_true",
        help="Enable verbose DEBUG logging",
    )
    parser.add_argument(
        "--quiet",
        action="store_true",
        help="Enable quiet WARNING logging",
    )
    parser.add_argument(
        "--ai",
        action="store_true",
        dest="ai",
        default=True,
        help="Force AI explanation step",
    )
    parser.add_argument(
        "--json",
        action="store_true",
        dest="json_output",
        help="Output findings as JSON to stdout (pipe-friendly, for JS consumers)",
    )

    parser.add_argument(
        "--lang",
        choices=["auto", "python", "javascript", "typescript", "go"],
        default="auto",
        dest="language",
        help=(
            "Language to analyze: 'auto' detects from project files (default), "
            "'python', 'javascript'/'typescript' (alias: js/ts support)"
        ),
    )

    parser.add_argument(
        "--llm-key",
        default=None,
        dest="llm_key",
        metavar="KEY",
        help=(
            "Bring-your-own LLM API key (Team tier). Overrides GROQ_API_KEY_* env vars. "
            "Equivalent to setting LLM_API_KEY=<key> in your environment."
        ),
    )

    parser.add_argument(
        "--ai-code-diff",
        action="store_true",
        dest="ai_code_diff",
        help=(
            "AI-code differential mode: surface only findings introduced in code that matches "
            "AI-assistant commit patterns (Copilot/Cursor/Claude Code). "
            "Requires git history. Ideal for repos with heavy AI-assisted development."
        ),
    )

    parser.add_argument(
        "--sarif",
        metavar="PATH",
        default=None,
        help=(
            "Write findings as SARIF v2.1.0 to PATH (works standalone, no DB). "
            "Upload to GitHub code-scanning: gh api .../code-scanning/sarifs --input PATH"
        ),
    )

    parser.add_argument(
        "--confirmed-only",
        action="store_true",
        dest="confirmed_only",
        help=(
            "With --sarif: export only Confirmed Tier findings (the high-precision gate) — "
            "a zero-noise upload for GitHub Advanced Security / the Security tab."
        ),
    )

    parser.add_argument(
        "--fast",
        action="store_true",
        dest="fast",
        help=(
            "Fast mode: skip slow engines (taint analysis, AI explanations, supply-chain, "
            "cross-language correlation, reachability) and return only Confirmed Tier findings. "
            "Target: <30s on a typical project. Ideal for pre-commit hooks and CI inner loops."
        ),
    )

    parser.add_argument(
        "--llm",
        action="store_true",
        dest="llm_detect",
        help=(
            "LLM-augmented detection: adds Groq llama-3.3-70b as an additive detection source "
            "on top of rules (Bandit/Semgrep). Gated through second-opinion LLM confirm call. "
            "Lift: +7.4pp recall on RealVuln (held-out: +5.2pp at 89.5%% precision). "
            "Requires GROQ_API_KEY_* in environment or .env. ~2–5 min on typical projects."
        ),
    )

    args = parser.parse_args()

    # BYO-key: inject into environment so the explainer's KeyPool picks it up
    if args.llm_key:
        import os as _os

        _os.environ["LLM_API_KEY"] = args.llm_key
    setup_logging(args.verbose, args.quiet, json_output=args.json_output)

    # Determine files to analyze
    files = None
    if args.diff_only:
        files = get_diff_files(args.diff_base)
        if files:
            logger.info(f"📝 Diff-only mode: {len(files)} changed Python files")
            for f in files:
                logger.info(f"   • {f}")
        else:
            logger.info("📝 No changed Python files found. Running full analysis.")

    pipeline = AnalysisPipeline(target_dir=args.target_dir, files=files, standalone=args.standalone)

    # --lang: Route to JS adapter when JS/TS project is detected or specified
    language = args.language
    if language == "auto":
        from CORE.adapters.js_adapter import JavaScriptAdapter

        language = JavaScriptAdapter.detect_language(args.target_dir)
        if language == "unknown":
            from CORE.adapters.go_adapter import GoAdapter

            if GoAdapter.detect_language(args.target_dir) == "go":
                language = "go"
        if language != "python":
            logger.info(f"🔍 Auto-detected language: {language}")

    if language == "go":
        import dataclasses

        from CORE.adapters.go_adapter import GoAdapter

        logger.info(f"\n🟦 ACR-QA Go Adapter — analyzing {args.target_dir}")
        logger.info("=" * 50)
        go_adapter = GoAdapter(target_dir=args.target_dir)
        tools_ok = go_adapter.check_tools_available()
        logger.info(
            f"      gosec: {'✓' if tools_ok['gosec'] else '✗'}  staticcheck: {'✓' if tools_ok['staticcheck'] else '✗'}"
        )
        results = go_adapter.run_tools()
        for err in results.get("errors", []):
            logger.info(f"      ⚠ {err}")
        findings_obj = go_adapter.get_all_findings(results)
        findings = [dataclasses.asdict(f) if hasattr(f, "__dataclass_fields__") else vars(f) for f in findings_obj]
        for f in findings:
            f.setdefault("canonical_rule_id", f.get("rule_id", "UNKNOWN"))
            f.setdefault("canonical_severity", f.get("severity", "low"))
            f.setdefault("file_path", f.get("file", ""))
            f.setdefault("line_number", f.get("line", 0))
        logger.info(f"      ✓ {len(findings)} findings from Go tools")

        # Save to findings.json (legacy) + per-PID file (concurrency-safe).
        output_path = Path("DATA/outputs")
        output_path.mkdir(parents=True, exist_ok=True)
        import json as _json
        import os as _os

        with open(output_path / "findings.json", "w") as _fp:
            _json.dump(findings, _fp, indent=2, default=str)
        with open(output_path / f"findings_pid{_os.getpid()}.json", "w") as _fp:
            _json.dump(findings, _fp, indent=2, default=str)

        if args.json_output:
            import sys as _sys

            _sys.stdout.write(_json.dumps(findings, indent=2, default=str))
            _sys.stdout.flush()
        else:
            # Print findings summary
            high_f = [f for f in findings if f.get("canonical_severity") == "high"]
            medium_f = [f for f in findings if f.get("canonical_severity") == "medium"]
            low_f = [f for f in findings if f.get("canonical_severity") == "low"]
            logger.info(f"\n  🔴 High: {len(high_f)}  🟡 Medium: {len(medium_f)}  🟢 Low: {len(low_f)}")
            logger.info("\n  Top findings:")
            for f in sorted(
                findings, key=lambda x: {"high": 0, "medium": 1, "low": 2}.get(x.get("canonical_severity", "low"), 2)
            )[:10]:
                logger.info(
                    f"    [{f.get('canonical_severity','?').upper()}] {f.get('canonical_rule_id')} — {f.get('file_path','').split('/')[-1]}:{f.get('line_number',0)} — {f.get('message','')[:60]}"
                )

        # Quality Gate for Go
        from CORE.engines.quality_gate import QualityGate

        gate = QualityGate(config=pipeline.config)
        gate_result = gate.evaluate(findings)
        if not args.json_output:
            gate.print_report(gate_result)

        if args.run_id_file:
            run_id = pipeline.db.create_analysis_run(repo_name=args.repo_name, pr_number=args.pr_number)
            for finding in findings:
                pipeline.db.insert_finding(run_id, finding)
            pipeline.db.complete_analysis_run(run_id, len(findings))
            _publish_run_id(args.run_id_file, run_id)

        if gate.should_block(gate_result):
            logger.error("\n❌ Exiting with code 1 (quality gate failed)")
            sys.exit(1)
        return

    if language in ("javascript", "typescript"):
        run_id = pipeline.run_js(
            repo_name=args.repo_name,
            pr_number=args.pr_number,
            limit=args.limit if args.ai else 0,
            rich_output=args.rich,
        )
        if args.json_output and run_id:
            # Per-PID path avoids collisions when scans run concurrently
            import os as _os

            per_run_path = Path(f"DATA/outputs/findings_pid{_os.getpid()}.json")
            findings_path = per_run_path if per_run_path.exists() else Path("DATA/outputs/findings.json")
            if findings_path.exists():
                with open(findings_path) as fp:  # NOSONAR
                    import sys as _sys

                    _sys.stdout.write(fp.read())
                    _sys.stdout.flush()
            else:
                logger.info("[]")
        _publish_run_id(args.run_id_file, run_id)
        if run_id and hasattr(pipeline, "_gate_passed") and not pipeline._gate_passed:
            logger.error("\n❌ Exiting with code 1 (quality gate failed)")
            sys.exit(1)
        return

    # --ai-code-diff: restrict files to those touched by AI assistants
    if getattr(args, "ai_code_diff", False):
        try:
            from CORE.engines.ai_code_diff import AiCodeDiffFilter

            ai_filter = AiCodeDiffFilter(repo_dir=args.target_dir)
            ai_files = ai_filter.get_ai_touched_files()
            summary = ai_filter.summary()
            if ai_files:
                logger.info(f"🤖 AI-code diff mode: {summary['ai_touched_count']} AI-touched file(s) detected")
                for af in sorted(ai_files)[:10]:
                    logger.info(f"   • {af}")
                if len(ai_files) > 10:
                    logger.info(f"   … and {len(ai_files) - 10} more")
                files = sorted(ai_files) if files is None else [f for f in files if f in ai_files]
            else:
                logger.warning("🤖 AI-code diff mode: no AI-touched files detected — running full analysis")
        except Exception as _acd_err:
            logger.warning(f"AI-code diff detection skipped: {_acd_err}")

    # --fast: skip slow engines, return Confirmed Tier only in <30s
    if getattr(args, "fast", False):
        # Internal mode flag — not sensitive data, used only within this process.
        os.environ["ACRQA_FAST_MODE"] = "1"
        logger.info("⚡ Fast mode: skipping taint, AI explanations, supply-chain, reachability")
        args.ai = False  # skip LLM explanations

    # --llm: enable LLM-augmented detection (additive, gated)
    if getattr(args, "llm_detect", False):
        os.environ["ACRQA_LLM_DETECT"] = "1"
        logger.info("✨ LLM-augmented detection enabled (Groq llama-3.3-70b, gated)")

    # --no-ai: override limit to 0 to skip AI explanation step entirely
    effective_limit = 0 if not args.ai else args.limit

    run_id = pipeline.run(
        repo_name=args.repo_name,
        pr_number=args.pr_number,
        limit=effective_limit,
        files=files,
        rich_output=args.rich,
        baseline_run_id=args.baseline_run_id,
        json_output=args.json_output,
    )

    # --json: dump findings as JSON to stdout (pipe-friendly, for JS consumers)
    if args.json_output:
        # Per-PID path avoids collisions when scans run concurrently
        import os as _os

        per_run_path = Path(f"DATA/outputs/findings_pid{_os.getpid()}.json")
        findings_path = per_run_path if per_run_path.exists() else Path("DATA/outputs/findings.json")
        if findings_path.exists():
            with open(findings_path) as fp:  # NOSONAR
                import sys as _sys

                _sys.stdout.write(fp.read())
                _sys.stdout.flush()
        else:
            logger.info("[]")

    # --sarif: write SARIF v2.1.0 from the in-memory findings (standalone, no DB)
    if args.sarif:
        import os as _os

        per_run_path = Path(f"DATA/outputs/findings_pid{_os.getpid()}.json")
        findings_path = per_run_path if per_run_path.exists() else Path("DATA/outputs/findings.json")
        if findings_path.exists():
            from scripts.export_sarif import build_sarif

            with open(findings_path) as fp:  # NOSONAR
                _sarif_findings = json.load(fp)
            out = build_sarif(
                _sarif_findings,
                output_file=args.sarif,
                run_id=str(run_id),
                confirmed_only=args.confirmed_only,
            )
            if out:
                _tier = " (Confirmed Tier only)" if args.confirmed_only else ""
                logger.info(f"✅ SARIF written: {out}{_tier}")
        else:
            logger.warning("⚠️  --sarif: no findings file produced; nothing to export")

    # Run auto-fix if requested
    if args.auto_fix and run_id:
        findings_path = Path("DATA/outputs/findings.json")
        if findings_path.exists():
            from CORE.engines.autofix import AutoFixEngine, apply_fixes

            with open(findings_path) as fp:  # NOSONAR
                raw_findings = json.load(fp)
            engine = AutoFixEngine()
            # autofix engine uses "file_path" key; canonical findings use "file"
            for f in raw_findings:
                if "file_path" not in f and "file" in f:
                    f["file_path"] = f["file"]
            fixes = [engine.generate_fix(f) for f in raw_findings if engine.can_fix(f.get("canonical_rule_id", ""))]
            fixes = [f for f in fixes if f]
            if fixes:
                results = apply_fixes(fixes)
                logger.info(f"Auto-fix applied {len(fixes)} fixes across {len(results)} files")

    _publish_run_id(args.run_id_file, run_id)

    # Exit with non-zero code if quality gate failed
    if run_id and hasattr(pipeline, "_gate_passed") and not pipeline._gate_passed:
        logger.error("\n❌ Exiting with code 1 (quality gate failed)")
        sys.exit(1)


if __name__ == "__main__":
    main()
