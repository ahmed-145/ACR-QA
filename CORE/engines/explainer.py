"""
Groq API Integration for Natural Language Explanations
Evidence-grounded prompt engineering for code quality issues
with automatic API key rotation across multiple accounts.
"""

import asyncio
import hashlib
import json
import logging
import os
import re
import time

import httpx
import yaml
from dotenv import load_dotenv
from groq import Groq
from tenacity import retry, stop_after_attempt, wait_exponential

load_dotenv()

logger = logging.getLogger(__name__)


class KeyPool:
    """Round-robin API key rotation across multiple Groq accounts.

    Loads keys from GROQ_API_KEY_1, GROQ_API_KEY_2, ... environment variables.
    Falls back to a single GROQ_API_KEY if numbered keys are not found.
    Automatically rotates to the next key on each request to distribute
    load across multiple accounts and avoid per-account rate limits.
    """

    def __init__(self, byo_api_key: str | None = None):
        """
        byo_api_key: Bring-your-own LLM key override. When set, it takes priority
        over all environment variables. Enables Team-tier BYO-key for enterprise
        customers who want their own Groq / compatible API key so their code never
        touches ACR-QA's shared keys.
        """
        self._keys: list[str] = []
        self._provider = os.getenv("ACRQA_LLM_PROVIDER", "groq")
        # BYO-key: env var LLM_API_KEY overrides everything, constructor arg overrides both
        _byo_env = os.getenv("LLM_API_KEY") or os.getenv("ACRQA_BYO_KEY")
        self._byo_key: str | None = byo_api_key or _byo_env

        # Declare typed attributes before branching to satisfy mypy
        self._model_override: str | None = None
        self._clients: list = []

        if self._provider == "ollama":
            from CORE.engines.ollama_provider import OllamaClient, ollama_model

            self._ollama_client = OllamaClient()
            self._clients = [self._ollama_client]
            self._keys = ["ollama"]
            self.base_url = f"{self._ollama_client._base_url}/v1/chat/completions"
            self._model_override = ollama_model()
        elif self._provider == "none":
            self._clients = []
            self.base_url = ""
            self._model_override = None
        elif self._provider == "agentrouter":
            key = os.getenv("AGENTROUTER_API_KEY")
            if key:
                self._keys.append(key)
            if not self._keys:
                raise ValueError("No AGENTROUTER_API_KEY found in environment.")
            self._clients = [Groq(api_key=k, base_url="https://agentrouter.org/v1") for k in self._keys]
            self.base_url = "https://agentrouter.org/v1/chat/completions"
            self._model_override = None
        else:  # groq (default)
            # BYO-key takes priority over all env-var keys
            if self._byo_key:
                self._keys = [self._byo_key]
            else:
                i = 1
                while True:
                    key = os.getenv(f"GROQ_API_KEY_{i}")
                    if key:
                        self._keys.append(key)
                        i += 1
                    else:
                        break
                if not self._keys:
                    single = os.getenv("GROQ_API_KEY")
                    if single:
                        self._keys.append(single)
            if not self._keys:
                logger.warning(
                    "No GROQ_API_KEY found in environment. "
                    "Explanation engine will be unavailable. "
                    "Set GROQ_API_KEY_1, GROQ_API_KEY_2, ... or a single GROQ_API_KEY. "
                    "Team-tier users: set LLM_API_KEY=<your_key> to use your own key."
                )
            self._clients = [Groq(api_key=k) for k in self._keys]
            self.base_url = "https://api.groq.com/openai/v1/chat/completions"
            self._model_override = None
        self._index = 0

    def next_client(self):
        """Return next client (round-robin). Returns Groq or OllamaClient."""
        if not self._clients:
            raise RuntimeError("No LLM provider configured — cannot create client.")
        client = self._clients[self._index % len(self._clients)]
        self._index += 1
        return client

    def next_key(self) -> str:
        """Return next raw API key string (for async httpx calls)."""
        if not self._keys:
            raise RuntimeError("No LLM provider configured — cannot return API key.")
        key = self._keys[self._index % len(self._keys)]
        self._index += 1
        return key

    @property
    def provider(self) -> str:
        return self._provider

    @property
    def pool_size(self) -> int:
        """Number of API keys / clients in the pool."""
        return len(self._keys)

    @property
    def has_keys(self) -> bool:
        return bool(self._keys)


class ExplanationEngine:
    def __init__(self, redis_client=None):
        # Initialize LLM key pool (round-robin; supports groq / agentrouter / ollama / none)
        self.key_pool = KeyPool()
        self.model = self.key_pool._model_override or "llama-3.3-70b-versatile"
        self.temperature = 0.3
        self.max_tokens = 300

        # Redis caching (Phase 2 feature)
        self.redis = redis_client
        self.cache_ttl = 604800  # 7 days in seconds
        self.cache_hits = 0
        self.cache_misses = 0

        # Load rules catalog for RAG
        try:
            with open("config/rules.yml") as f:
                self.rules_catalog = yaml.safe_load(f)
        except FileNotFoundError:
            logger.info("⚠️  Warning: rules.yml not found, using empty catalog")
            self.rules_catalog = {}

    def _normalize_snippet(self, snippet):
        if not snippet:
            return ""
        norm = re.sub(r"[a-zA-Z_]\w*", "VAR", snippet)
        norm = re.sub(r"\s+", " ", norm).strip()
        return norm

    def _get_cached_explanation(self, cache_key: str):
        """Return cached explanation bytes/dict for key, or None on miss/error."""
        if not self.redis:
            return None
        try:
            raw = self.redis.get(cache_key)
            if raw is None:
                return None
            import json as _json

            return _json.loads(raw)
        except Exception:
            return None

    def _get_cache_key(self, finding, code_snippet):
        """Generate cache key from finding characteristics"""
        canonical_id = finding.get("canonical_rule_id", finding.get("rule_id", "UNKNOWN"))
        category = finding.get("category", "unknown")
        normalized = self._normalize_snippet(code_snippet)
        key_data = f"{canonical_id}:{category}:{normalized[:150]}"
        # This cache key is not a security boundary. Keep the 32-character digest length.
        hash_key = hashlib.sha256(key_data.encode()).hexdigest()[:32]
        return f"explanation:{hash_key}"

    def _build_evidence_grounded_prompt(self, finding, code_snippet):
        """
        Construct evidence-grounded prompt using rule definition
        This is the RAG approach that reduces hallucinations
        """
        # Get canonical rule definition
        canonical_id = finding.get("canonical_rule_id", finding.get("rule_id", "UNKNOWN"))
        rule_def = self.rules_catalog.get(canonical_id, {})

        # For unmapped CUSTOM-* rules: use the tool's raw message as the rationale
        # This prevents generic filler like "because it matters" in AI explanations
        tool_message = finding.get("message", "")
        rationale = rule_def.get("rationale") or (
            tool_message if tool_message else "This pattern should be avoided in production code."
        )
        remediation = rule_def.get("remediation") or (
            "Review the flagged code and apply the fix shown in the issue message."
        )
        rule_name = rule_def.get("name") or (canonical_id.replace("CUSTOM-", "").replace("-", " ").title())

        # Build structured prompt with evidence
        prompt = f"""You are a code quality expert. Explain this code issue using ONLY the provided rule definition.

**Rule: {canonical_id}**
Name: {rule_name}
Category: {rule_def.get("category", finding.get("category", "unknown"))}
Severity: {rule_def.get("severity", finding.get("canonical_severity", "medium"))}

**Why This Matters:**
{rationale}

**How to Fix:**
{remediation}

**Good Example:**
```python
{rule_def.get("example_good", "# See fix below")}
```

**Bad Example:**
```python
{rule_def.get("example_bad", "# See detected issue below")}
```

**Detected Issue:**
File: {finding.get("file", "unknown")}:{finding.get("line", 0)}
```python
{code_snippet}
```

Provide a concise explanation in this format:
1. WHAT: One sentence on what the issue is (cite the rule ID)
2. WHY: One sentence on why it matters (cite the rule rationale)
3. FIX: Show a corrected code snippet that fixes the issue

Start with: "This code violates {canonical_id}..." and end with a ```python code block showing the fix.
"""
        return prompt

    @retry(stop=stop_after_attempt(3), wait=wait_exponential(multiplier=1, min=2, max=10))
    def generate_explanation(self, finding, code_snippet=""):
        """
        Generate RAG-enhanced explanation for a finding

        Args:
            finding: Dict with canonical_rule_id, severity, file, line, message
            code_snippet: String of code context

        Returns:
            Dict with explanation metadata (prompt, response, latency, cost, etc.)
        """
        start_time = time.time()

        # Phase 2: Check cache first
        cache_key = self._get_cache_key(finding, code_snippet)
        if self.redis:
            try:
                cached = self.redis.get(cache_key)
                if cached:
                    self.cache_hits += 1
                    cached_data = json.loads(cached)
                    cached_data["cache_hit"] = True
                    cached_data["latency_ms"] = int((time.time() - start_time) * 1000)
                    return cached_data
            except Exception as e:
                logger.error(f"Cache read error: {e}")

        self.cache_misses += 1

        # Build evidence-grounded prompt
        prompt_filled = self._build_evidence_grounded_prompt(finding, code_snippet)

        try:
            # Call Groq API (round-robin key rotation)
            client = self.key_pool.next_client()
            completion = client.chat.completions.create(
                messages=[{"role": "user", "content": prompt_filled}],
                model=self.model,
                max_tokens=self.max_tokens,
                temperature=self.temperature,
            )

            latency_ms = int((time.time() - start_time) * 1000)
            response_text = completion.choices[0].message.content.strip()

            # Extract token usage
            tokens_used = None
            if hasattr(completion, "usage") and completion.usage:
                tokens_used = completion.usage.total_tokens

            # Validate: Check if response cites the rule_id
            canonical_id = finding.get("canonical_rule_id", finding.get("rule_id", "UNKNOWN"))
            cites_rule = canonical_id in response_text

            entropy_res = self.compute_semantic_entropy(finding, code_snippet)
            eval_res = self.self_evaluate_explanation(response_text, finding)

            result = {
                "model_name": self.model,
                "prompt_filled": prompt_filled,
                "response_text": response_text,
                "temperature": self.temperature,
                "max_tokens": self.max_tokens,
                "tokens_used": tokens_used,
                "latency_ms": latency_ms,
                "cost_usd": self._calculate_cost(tokens_used),
                "status": "success",
                "cites_rule": cites_rule,
                "confidence": 0.9 if cites_rule else 0.6,
                "cache_hit": False,
                "consistency_score": entropy_res.get("consistency_score"),
                "self_eval_score": eval_res.get("overall"),
            }

            # Phase 2: Store in cache
            if self.redis:
                try:
                    self.redis.setex(cache_key, self.cache_ttl, json.dumps(result))
                except Exception as e:
                    logger.error(f"Cache write error: {e}")

            return result

        except Exception as e:
            logger.error("Explanation generation failed: %s", e)
            latency_ms = int((time.time() - start_time) * 1000)

            # Fallback to template-based explanation
            fallback_text = self.get_fallback_explanation(finding)

            return {
                "model_name": self.model,
                "prompt_filled": prompt_filled,
                "response_text": fallback_text,
                "temperature": self.temperature,
                "max_tokens": self.max_tokens,
                "tokens_used": None,
                "latency_ms": latency_ms,
                "cost_usd": 0,
                "status": "fallback",
                "error": "Explanation generation failed.",
                "cites_rule": False,
                "confidence": 0.5,
                "consistency_score": None,
                "self_eval_score": None,
            }

    async def _explain_one_async(
        self, client: httpx.AsyncClient, finding: dict, code_snippet: str, api_key: str
    ) -> dict:
        start_time = time.time()

        # Check cache
        cache_key = self._get_cache_key(finding, code_snippet)
        if self.redis:
            try:
                cached = self.redis.get(cache_key)
                if cached:
                    self.cache_hits += 1
                    cached_data = json.loads(cached)
                    cached_data["cache_hit"] = True
                    cached_data["latency_ms"] = int((time.time() - start_time) * 1000)
                    return cached_data
            except Exception as e:
                logger.error(f"Cache read error: {e}")

        self.cache_misses += 1
        prompt_filled = self._build_evidence_grounded_prompt(finding, code_snippet)

        payload = {
            "model": self.model,
            "max_tokens": self.max_tokens,
            "temperature": self.temperature,
            "messages": [{"role": "user", "content": prompt_filled}],
        }

        try:
            response = await client.post(
                self.key_pool.base_url,
                json=payload,
                headers={"Authorization": f"Bearer {api_key}"},
            )
            response.raise_for_status()
            data = response.json()

            latency_ms = int((time.time() - start_time) * 1000)
            response_text = data["choices"][0]["message"]["content"].strip()

            tokens_used = data.get("usage", {}).get("total_tokens")

            canonical_id = finding.get("canonical_rule_id", finding.get("rule_id", "UNKNOWN"))
            cites_rule = canonical_id in response_text

            import asyncio

            entropy_res = await asyncio.to_thread(self.compute_semantic_entropy, finding, code_snippet)
            eval_res = await asyncio.to_thread(self.self_evaluate_explanation, response_text, finding)

            result = {
                "model_name": self.model,
                "prompt_filled": prompt_filled,
                "response_text": response_text,
                "temperature": self.temperature,
                "max_tokens": self.max_tokens,
                "tokens_used": tokens_used,
                "latency_ms": latency_ms,
                "cost_usd": self._calculate_cost(tokens_used),
                "status": "success",
                "cites_rule": cites_rule,
                "confidence": 0.9 if cites_rule else 0.6,
                "cache_hit": False,
                "consistency_score": entropy_res.get("consistency_score"),
                "self_eval_score": eval_res.get("overall"),
            }

            # --- Feature 1: Validated Autofix Loop ---
            # Extract the first ```...``` code block from the AI response and
            # validate it with the appropriate linter before surfacing the fix.
            try:
                import re as _re

                from CORE.engines.autofix import validate_fix

                code_match = _re.search(
                    r"```(?:python|javascript|js|ts|typescript)?\s*\n(.*?)```",
                    response_text,
                    _re.DOTALL,
                )
                fix_code = code_match.group(1).strip() if code_match else None

                if fix_code:
                    lang = finding.get("language", "python")
                    rule_id = finding.get("canonical_rule_id", finding.get("rule_id", ""))
                    validation = validate_fix(
                        original_code=code_snippet,
                        fixed_code=fix_code,
                        language=lang,
                        rule_id=rule_id,
                    )
                    result["fix_validated"] = validation["valid"]
                    result["fix_confidence"] = validation["confidence"]
                    result["fix_validation_note"] = validation["validation_note"]
                    result["validated_fix"] = validation.get("validated_fix")
                    if not validation["valid"]:
                        result["fix_warning"] = f"⚠️ AI fix requires review: {validation['validation_note']}"
                else:
                    result["fix_validated"] = None
                    result["fix_confidence"] = None
                    result["fix_validation_note"] = "No code block in AI response"
            except Exception:
                # Never let validation crash the explanation pipeline
                result["fix_validated"] = None
                result["fix_confidence"] = None
                result["fix_validation_note"] = "Validation unavailable"
            # -----------------------------------------

            # --- Feature 7: Path Feasibility Validation ---
            # Requires GROQ key; skip cleanly if key is absent or flag is off.
            _pf_has_key = self.key_pool.has_keys
            _pf_enabled = _pf_has_key and os.getenv("ACRQA_PATH_FEASIBILITY", "1") != "0"
            if _pf_enabled:
                try:
                    from CORE.engines.path_feasibility import PathFeasibilityValidator

                    _pf_validator = PathFeasibilityValidator(
                        model="llama-3.1-8b-instant",
                        max_tokens=150,
                        temperature=0.1,
                    )
                    if _pf_validator.is_eligible(finding):
                        pf_key = self.key_pool.next_key()
                        _pf_result = await _pf_validator.validate_async(client, finding, code_snippet, pf_key)
                        result["feasibility_verdict"] = _pf_result.verdict
                        result["feasibility_confidence"] = _pf_result.confidence
                        result["feasibility_reasoning"] = _pf_result.reasoning
                        result["feasibility_latency_ms"] = _pf_result.latency_ms
                        result["feasibility_penalty"] = _pf_result.confidence_penalty
                        result["feasibility_checked"] = True
                    else:
                        result["feasibility_verdict"] = None
                        result["feasibility_checked"] = False
                except Exception:
                    result["feasibility_verdict"] = None
                    result["feasibility_checked"] = False
            else:
                result["feasibility_verdict"] = None
                result["feasibility_checked"] = False
                result["feasibility_skip_reason"] = "no_groq_key" if not _pf_has_key else "disabled"
            # ------------------------------------------------

            if self.redis:
                try:
                    self.redis.setex(cache_key, self.cache_ttl, json.dumps(result))
                except Exception as e:
                    logger.error(f"Cache write error: {e}")

            return result

        except Exception as e:
            logger.error("Async explanation generation failed: %s", e)
            latency_ms = int((time.time() - start_time) * 1000)
            fallback_text = self.get_fallback_explanation(finding)
            return {
                "model_name": self.model,
                "prompt_filled": prompt_filled,
                "response_text": fallback_text,
                "temperature": self.temperature,
                "max_tokens": self.max_tokens,
                "tokens_used": None,
                "latency_ms": latency_ms,
                "cost_usd": 0,
                "status": "fallback",
                "error": "Async explanation generation failed.",
                "cites_rule": False,
                "confidence": 0.5,
                "consistency_score": None,
                "self_eval_score": None,
            }

    async def _explain_batch_async(self, findings_with_snippets: list, api_key: str) -> list:
        async with httpx.AsyncClient(timeout=30.0) as client:
            tasks = [
                self._explain_one_async(client, f["finding"], f["snippet"], api_key) for f in findings_with_snippets
            ]
            return await asyncio.gather(*tasks, return_exceptions=True)

    def generate_explanation_batch(self, findings_with_snippets: list) -> list:
        """Generate explanations for a batch of findings using async Groq API."""
        if not findings_with_snippets:
            return []
        api_key = self.key_pool.next_key()
        return asyncio.run(self._explain_batch_async(findings_with_snippets, api_key))

    def compute_semantic_entropy(self, finding, code_snippet="", num_samples=3):
        """
        N1: Semantic Entropy for Hallucination Detection

        Runs the prompt multiple times with temperature=0.5 and computes
        the consistency score across responses using n-gram similarity.
        Low consistency → likely hallucination.

        Returns:
            Dict with consistency_score (0.0-1.0), individual responses, variance info
        """
        prompt = self._build_evidence_grounded_prompt(finding, code_snippet)
        responses = []

        for _ in range(num_samples):
            try:
                client = self.key_pool.next_client()
                completion = client.chat.completions.create(
                    messages=[{"role": "user", "content": prompt}],
                    model=self.model,
                    max_tokens=self.max_tokens,
                    temperature=0.5,  # Slightly higher temp for variance detection
                )
                responses.append(completion.choices[0].message.content.strip())
            except Exception as e:
                responses.append(f"[Error: {e}]")

        if len(responses) < 2:
            return {
                "consistency_score": None,
                "responses": responses,
                "status": "insufficient_samples",
            }

        # Compute pairwise n-gram similarity
        scores = []
        for i in range(len(responses)):
            for j in range(i + 1, len(responses)):
                score = self._ngram_similarity(responses[i], responses[j])
                scores.append(score)

        consistency = sum(scores) / len(scores) if scores else 0.0

        return {
            "consistency_score": round(consistency, 3),
            "num_samples": len(responses),
            "pairwise_scores": [round(s, 3) for s in scores],
            "responses": responses,
            "is_likely_hallucination": consistency < 0.5,
            "status": "success",
        }

    def _ngram_similarity(self, text_a, text_b, n=3):
        """Compute n-gram (trigram) Jaccard similarity between two texts."""

        def get_ngrams(text, n):
            words = text.lower().split()
            return set(tuple(words[i : i + n]) for i in range(len(words) - n + 1))

        ngrams_a = get_ngrams(text_a, n)
        ngrams_b = get_ngrams(text_b, n)

        if not ngrams_a and not ngrams_b:
            return 1.0
        if not ngrams_a or not ngrams_b:
            return 0.0

        intersection = ngrams_a & ngrams_b
        union = ngrams_a | ngrams_b
        return len(intersection) / len(union)

    def self_evaluate_explanation(self, explanation_text, finding):
        """
        N2: Explanation Quality Self-Evaluation

        Asks the LLM to rate its own explanation on three criteria:
        - Relevance (1-5): Does it address the actual code issue?
        - Accuracy (1-5): Is the information technically correct?
        - Clarity (1-5): Is it easy to understand?

        Returns:
            Dict with scores and overall average
        """
        canonical_id = finding.get("canonical_rule_id", finding.get("rule_id", "UNKNOWN"))

        eval_prompt = f"""Rate this code review explanation on a scale of 1-5 for each criterion.

**Explanation to evaluate:**
{explanation_text}

**Original issue:** {canonical_id} - {finding.get("message", "")}

Rate each criterion (1=poor, 5=excellent):
1. Relevance: Does this explanation directly address the code issue?
2. Accuracy: Is the technical information correct?
3. Clarity: Is the explanation clear and easy to understand?

Respond ONLY in this exact format:
Relevance: X
Accuracy: X
Clarity: X"""

        try:
            client = self.key_pool.next_client()
            completion = client.chat.completions.create(
                messages=[{"role": "user", "content": eval_prompt}],
                model=self.model,
                max_tokens=50,
                temperature=0.1,
            )
            response = completion.choices[0].message.content.strip()

            # Parse scores
            scores = {}
            for line in response.split("\n"):
                for key in ["Relevance", "Accuracy", "Clarity"]:
                    if key.lower() in line.lower():
                        try:
                            val = int("".join(c for c in line.split(":")[-1] if c.isdigit())[:1])
                            scores[key.lower()] = min(max(val, 1), 5)
                        except (ValueError, IndexError):
                            scores[key.lower()] = 3  # Default

            avg_score = round(sum(scores.values()) / len(scores), 1) if scores else 3.0
            return {
                "scores": scores,
                "overall": avg_score,
                "raw_response": response,
                "status": "success",
            }

        except Exception as e:
            logger.error("Explanation scoring failed: %s", e)
            return {"scores": {}, "overall": None, "status": "error", "error": "Explanation scoring failed."}

    def _calculate_cost(self, tokens):
        """
        Calculate cost based on Groq pricing
        Current rate: Free tier (Llama models)
        """
        if not tokens:
            return 0

        # Groq free tier: $0 for open-source models
        # Paid tier: ~$0.59 per 1M tokens for llama-3.3-70b
        cost_per_million = 0.59
        return (tokens / 1_000_000) * cost_per_million

    def generate_counterfactual(self, finding: dict) -> dict:
        """Generate a counterfactual explanation: what minimal change makes this NOT a vulnerability?

        The counterfactual is separate from the standard AI explanation.  The standard
        explanation describes *what* the vulnerability is; the counterfactual describes
        the *minimal code change* that would eliminate it.  This is the developer-facing
        "just tell me what to fix" answer.

        Returns a dict with keys:
            counterfactual   — plain-English description of the minimal fix
            patched_snippet  — diff-style suggestion (may be empty if no snippet available)
            confidence       — "high" | "medium" | "low"
            reasoning        — why the fix is sufficient
            status           — "success" | "error"
        """
        rule_id = finding.get("canonical_rule_id", finding.get("rule_id", "UNKNOWN"))
        message = finding.get("message", "")
        snippet = ""
        evidence = finding.get("evidence", {})
        if isinstance(evidence, dict):
            snippet = evidence.get("snippet", "")

        rule_def = self.rules_catalog.get(rule_id, {})
        rule_context = ""
        if rule_def:
            rule_context = (
                f"Rule: {rule_def.get('name', rule_id)}\n"
                f"Rationale: {rule_def.get('rationale', '')}\n"
                f"Standard remediation: {rule_def.get('remediation', '')}\n"
            )

        prompt = f"""You are a security engineer explaining how to fix a specific code vulnerability.

{rule_context}
Finding: {rule_id} — {message}
{f"Vulnerable code snippet:{chr(10)}```{chr(10)}{snippet}{chr(10)}```" if snippet else ""}

Answer EXACTLY in this JSON format (no markdown, no extra text):
{{
  "counterfactual": "<one or two sentences: what is the MINIMAL change that removes the vulnerability>",
  "patched_snippet": "<the fixed version of the snippet above, or empty string if no snippet>",
  "confidence": "<high|medium|low depending on how certain you are the fix is complete>",
  "reasoning": "<one sentence: why this change is sufficient to eliminate the vulnerability>"
}}"""

        try:
            import json as _json

            client = self.key_pool.next_client()
            completion = client.chat.completions.create(
                messages=[{"role": "user", "content": prompt}],
                model=self.model,
                max_tokens=400,
                temperature=0.1,
            )
            raw = completion.choices[0].message.content.strip()
            # Strip markdown fences if present
            if raw.startswith("```"):
                raw = raw.split("```")[1].lstrip("json").strip()
            parsed = _json.loads(raw)
            return {
                "counterfactual": parsed.get("counterfactual", ""),
                "patched_snippet": parsed.get("patched_snippet", ""),
                "confidence": parsed.get("confidence", "medium"),
                "reasoning": parsed.get("reasoning", ""),
                "status": "success",
            }
        except Exception as exc:
            logger.error("Counterfactual generation failed: %s", exc)
            # Fallback: use rule catalog remediation
            fallback = rule_def.get("remediation", "") if rule_def else ""
            return {
                "counterfactual": fallback or f"Fix the {rule_id} issue in this code.",
                "patched_snippet": "",
                "confidence": "low",
                "reasoning": "Generated from rule catalog (LLM unavailable).",
                "status": "error",
                "error": "Counterfactual generation failed.",
            }

    def get_fallback_explanation(self, finding):
        """
        Template-based fallback when LLM fails
        Uses rule catalog if available
        """
        canonical_id = finding.get("canonical_rule_id", finding.get("rule_id", "UNKNOWN"))
        rule_def = self.rules_catalog.get(canonical_id, {})

        if rule_def:
            # Use rule-based template
            return (
                f"This code violates {canonical_id} ({rule_def.get('name', 'Code Issue')}). "
                f"{rule_def.get('rationale', 'This pattern should be avoided.')} "
                f"Fix: {rule_def.get('remediation', 'Review and refactor.')}"
            )

        # Generic fallback by category
        category = finding.get("category", "unknown")
        templates = {
            "security": (
                f"Security issue detected: {finding.get('message', 'Unknown issue')}. "
                "This could lead to vulnerabilities. Review and fix using secure coding practices."
            ),
            "best-practice": (
                f"Code quality issue: {finding.get('message', 'Unknown issue')}. "
                "Following best practices improves maintainability and reduces bugs."
            ),
            "style": (
                f"Style violation: {finding.get('message', 'Unknown issue')}. "
                "Following style guidelines makes code more consistent and readable."
            ),
            "dead-code": (
                f"Unused code detected: {finding.get('message', 'Unknown issue')}. "
                "Remove unused code to reduce maintenance burden."
            ),
            "duplication": (
                f"Code duplication found: {finding.get('message', 'Unknown issue')}. "
                "Extract common logic into a shared function to follow DRY principle."
            ),
        }

        return templates.get(
            category,
            f"Issue detected: {finding.get('message', 'Unknown issue')}. Review and address.",
        )


# Test function
if __name__ == "__main__":
    engine = ExplanationEngine()

    # Test finding
    test_finding = {
        "canonical_rule_id": "SOLID-001",
        "rule_id": "PLR0913",
        "severity": "medium",
        "category": "design",
        "file": "test.py",
        "line": 42,
        "message": "Too many arguments",
    }

    test_snippet = "def authenticate(user, password, token, session, db, cache):"

    logger.info(f"🔑 Key pool size: {engine.key_pool.pool_size}")
    logger.info(f"🤖 Model: {engine.model}")
    logger.info("Testing explanation generation...")
    result = engine.generate_explanation(test_finding, test_snippet)

    logger.info(f"\nStatus: {result['status']}")
    logger.info(f"Latency: {result['latency_ms']}ms")
    logger.info(f"Cost: ${result['cost_usd']:.6f}")
    logger.info(f"\nExplanation:\n{result['response_text']}")
