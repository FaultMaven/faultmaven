"""redaction.py

Purpose: Sanitize sensitive information

Requirements:
--------------------------------------------------------------------------------
• Implement DataSanitizer class
• Use K8s Presidio microservice for PII detection
• Apply custom regex patterns for secrets

Key Components:
--------------------------------------------------------------------------------
  class DataSanitizer: sanitize(text: str) -> str
  Its regex half detects with ``secret_patterns.SANITIZER_PATTERNS`` (#1980)

Technology Stack:
--------------------------------------------------------------------------------
K8s Presidio microservice, HTTP requests, regex

Core Design Principles:
--------------------------------------------------------------------------------
• Privacy-First: Sanitize all external-bound data
• Resilience: Implement retries and fallbacks
• Extensibility: Use interfaces for pluggable components
• Observability: Add tracing spans for key operations
"""

import asyncio
import hashlib
import hmac
import re
from typing import (
    Any,
    Dict,
    List,
    Optional,
    Sequence,
    Set,
)

import requests

from faultmaven.infrastructure.base_client import BaseExternalClient
from faultmaven.infrastructure.security.pseudonym_key import resolve_pseudonym_key
from faultmaven.infrastructure.security.secret_patterns import (
    API_KEY_DESCRIPTIVE,
    OTHER_KEY_WORDS,
    PASSWORD_DESCRIPTIVE,
    SANITIZER_PATTERNS,
    SECRET_DESCRIPTIVE,
    TOKEN_DESCRIPTIVE,
    RedactionPattern,
    RedactionSpan,
    find_redaction_spans,
    is_path,
    key_rule,
    redact_spans,
)
from faultmaven.models.interfaces import ISanitizer
from faultmaven.utils.exception_name import exception_log_name


class RedactionUnavailableError(RuntimeError):
    """Raised when PII redaction is required (``sanitize_pii=True``) but the
    Presidio analyzer is unavailable and the posture is fail-closed
    (``PROTECTION_FAIL_OPEN=false``). Refusing to pass un-analyzed text to an
    external provider is the privacy-preserving default (#654).
    """


class DataSanitizer(BaseExternalClient, ISanitizer):
    """Sanitizes sensitive information from text data

    Implements ISanitizer interface for privacy-first data processing.
    Supports both Presidio-based PII detection and custom regex patterns.
    """

    def __init__(self, settings: Optional["FaultMavenSettings"] = None):  # noqa: F821
        """Initialize the DataSanitizer with optional unified settings.

        If settings are provided and indicate skip_service_checks, external
        connectivity tests are skipped to avoid network calls during tests.
        """
        # Initialize BaseExternalClient
        super().__init__(
            client_name="data_sanitizer",
            service_name="Presidio_Services",
            enable_circuit_breaker=True,
            circuit_breaker_threshold=3,  # Lower threshold for privacy-critical service
            circuit_breaker_timeout=30,  # Shorter timeout for privacy service recovery
        )

        # Resolve settings — use injected settings or fall back to global
        if settings is None:
            from faultmaven.config.settings import get_settings

            settings = get_settings()
        self._settings = settings

        # Resolved on first redaction, not here — see the _pseudonym_key property.
        self.__key: Optional[bytes] = None

        # Presidio service endpoints
        analyzer_url = settings.protection.presidio_analyzer_url
        anonymizer_url = settings.protection.presidio_anonymizer_url

        self.analyzer_url = analyzer_url
        self.anonymizer_url = anonymizer_url

        # HTTP client configuration
        self.request_timeout = 10.0  # seconds
        self.session = requests.Session()
        self.session.headers.update(
            {
                "Content-Type": "application/json",
                "User-Agent": "FaultMaven-DataSanitizer/1.0",
            }
        )

        # Determine whether to skip external checks
        # Skip when: tests (skip_service_checks), or protection is disabled (local deployment)
        skip_checks = getattr(settings.server, "skip_service_checks", False)
        protection_disabled = (
            not settings.protection.protection_enabled
            and not settings.protection.sanitize_pii
        )

        # Whether Presidio was actually REACHED FOR, recorded here rather than
        # re-derived by consumers. `analyzer_available = False` collapses two
        # unrelated states — "we never tried, by configuration" and "we tried
        # and it did not answer" — and only the second is a fault. The health
        # probe needs to tell them apart or it reports every standalone
        # deployment as degraded forever, which is how a signal gets ignored.
        self.presidio_probed = not (skip_checks or protection_disabled)

        # Test service connectivity only when protection is enabled
        if skip_checks or protection_disabled:
            self.analyzer_available = False
            self.anonymizer_available = False
            if skip_checks:
                self.logger.info(
                    "Skipping Presidio health checks (SKIP_SERVICE_CHECKS=True)"
                )
            else:
                self.logger.info(
                    "Skipping Presidio health checks (protection disabled)"
                )
        else:
            self.analyzer_available = self._test_service_health(self.analyzer_url)
            self.anonymizer_available = self._test_service_health(self.anonymizer_url)
            if self.analyzer_available and self.anonymizer_available:
                self.logger.info("✅ Connected to K8s Presidio services")
            else:
                self.logger.warning(
                    f"⚠️ Limited Presidio connectivity - Analyzer: {self.analyzer_available}, Anonymizer: {self.anonymizer_available}"
                )
                self.logger.info("📝 Falling back to regex-only sanitization")

        # Presidio detection config from settings
        self._presidio_entities = list(settings.protection.entities_to_protect)
        self._presidio_score_threshold = settings.protection.min_score_threshold

        # The regex half of detection: the module's one pattern set (#1980),
        # held here so a test can stand in a broken one.
        self.regex_patterns: Sequence[RedactionPattern] = SANITIZER_PATTERNS

        # Dict keys whose values are opaque model/provider artifacts (base64
        # reasoning signatures, provider round-trip metadata). They carry no
        # user data and MUST pass through verbatim — redacting them corrupts the
        # bytes and breaks the provider's decode on the next call (#654).
        self._opaque_artifact_keys = frozenset(
            {
                "provider_metadata",
                "assistant_parts",
                "thoughtsignature",
                "thought_signature",
            }
        )

    def sanitize(self, data: Any) -> Any:
        """
        ISanitizer interface implementation

        Sanitize sensitive information from data of various types.

        Args:
            data: Data to sanitize (can be string, dict, list, etc.)

        Returns:
            Sanitized data of the same type
        """
        if data is None:
            return data

        if isinstance(data, str):
            return self._sanitize_text(data)
        elif isinstance(data, dict):
            return self._sanitize_dict(data)
        elif isinstance(data, list):
            return self._sanitize_list(data)
        elif isinstance(data, (int, float, bool)):
            # Primitive types that don't contain sensitive data
            return data
        else:
            # For other types, convert to string, sanitize, and return as string
            return self._sanitize_text(str(data))

    async def asanitize(self, data: Any) -> Any:
        """Async boundary for :meth:`sanitize`.

        Runs the CPU-bound regex passes AND the blocking Presidio HTTP round-trip
        on a worker thread via ``asyncio.to_thread``, so the event loop is NEVER
        blocked. Any ``async`` caller MUST use this instead of ``sanitize()`` —
        a synchronous ``sanitize()`` on the loop stalls it and, on k8s, starves
        the liveness probe (the same class as inline embedding, #654).
        """
        if data is None:
            return data
        return await asyncio.to_thread(self.sanitize, data)

    def _fail_closed_active(self) -> bool:
        """True when PII redaction is required but must not silently degrade.

        Redaction is only enforced when the operator turned it on
        (``sanitize_pii``); when on, ``fail_open=False`` (the default) means a
        Presidio outage must raise rather than pass un-analyzed text through.
        Standalone / log-only sanitize calls (``sanitize_pii=False``) are never
        affected.
        """
        prot = self._settings.protection
        return bool(prot.sanitize_pii) and not bool(prot.fail_open)

    @property
    def _pseudonym_key(self) -> bytes:
        """The deployment's pseudonym key, resolved once per sanitizer.

        Resolved lazily rather than in ``__init__`` so that constructing a
        sanitizer — which happens all over the codebase and in every test —
        never touches the filesystem or fails; only actually redacting
        something requires a key.
        """
        if self.__key is None:
            self.__key = resolve_pseudonym_key(self._settings)
        return self.__key

    def _hashed_placeholder(self, entity_type: str, value: str) -> str:
        """Stable ``<TYPE_digest>`` placeholder for a value.

        ``HMAC-SHA256(deployment key, value)`` truncated to 64 bits. Keyed, not
        bare: an unkeyed digest — the ``md5(value)[:12]`` this replaced — is a
        commitment to the plaintext, and the spaces redaction protects run
        10^7–10^10 candidates (internal IPs, SSNs, phone numbers), all
        trivially enumerated offline by anyone holding the redacted text
        (#971). With the key withheld there is nothing to enumerate against.

        Still *deterministic*, deliberately. The same value must land on the
        same placeholder across separately-sanitized artifacts — evidence files
        are redacted one at a time and persisted, the KB at ingestion, prompts
        per turn — or one host reads as two and the investigation loses the
        co-reference it exists to find. That is why this is a keyed hash and
        not a random token: a random token satisfies the secrecy half and
        destroys this half.

        Truncated to 64 bits, wider than the 48 this replaced. A collision
        maps two distinct values onto one placeholder, and the reverse map then
        resolves one of them to the WRONG original — a wrong value handed back
        to the user, not merely a lost one. The redaction registry is
        unbounded, so the size to plan for is however
        many distinct entities a large log has: at 48 bits the birthday bound
        over 10^5 entries is ~2e-5, at 64 bits it is ~3e-10.
        """
        digest = hmac.new(
            self._pseudonym_key, value.encode("utf-8"), hashlib.sha256
        ).hexdigest()[:16]
        return f"<{entity_type}_{digest}>"

    def _sanitize_text(self, text: str) -> str:
        """Sanitize text with a fresh, call-local entity registry.

        Thin wrapper over :meth:`sanitize_text_with_registry` — the single
        detection path (regex patterns + Presidio) — with a throwaway registry.
        """
        return self.sanitize_text_with_registry(text, {})

    def apply_regex_redaction(
        self,
        text: str,
        entity_registry: Dict[str, Dict[str, str]],
    ) -> str:
        """The regex half of detection, on its own — never touches Presidio.

        Split out of :meth:`sanitize_text_with_registry` so that a caller
        needing redaction it can *prove* stays in-process has one to call. The
        health probe is that caller: reaching Presidio from a probe means an
        HTTP round trip every ten seconds through ``call_external_sync``,
        which records on the circuit breaker that gates real redaction — probe
        successes reset the failure count so three consecutive real failures
        are never observed, and a hung analyzer opens the breaker with no user
        traffic at all. Under a fail-closed posture that turns every turn into
        a ``RedactionUnavailableError``.

        A structural guarantee, not a convention: there is no call into
        ``_apply_presidio`` from here, so no configuration can route this
        through the network.
        """
        if not text or not isinstance(text, str):
            return text

        def _get_placeholder(span: RedactionSpan, value: str) -> str:
            type_map = entity_registry.setdefault(span.entity_type, {})
            if value not in type_map:
                type_map[value] = self._hashed_placeholder(span.entity_type, value)
            return type_map[value]

        return redact_spans(text, self.regex_patterns, _get_placeholder)

    def sanitize_text_with_registry(
        self,
        text: str,
        entity_registry: Dict[str, Dict[str, str]],
    ) -> str:
        """Sanitize text using an externally-provided entity registry.

        THE single text-detection path: regex patterns first, then the Presidio
        analyzer. Each unique sensitive value maps to a stable ``<TYPE_hash>``
        placeholder via the shared registry, so the same value is consistent
        across calls (the registry is mutated in place).

        Raises:
            RedactionUnavailableError: when redaction is required and the
                Presidio analyzer is unavailable under a fail-closed posture.
        """
        if not text or not isinstance(text, str):
            return text

        # Regex patterns are local and cannot fail-open — always applied.
        sanitized_text = self.apply_regex_redaction(text, entity_registry)

        # Presidio (cards/emails/SSNs) — gated on the analyzer only (the
        # anonymizer service is unused; we replace in-process). When the analyzer
        # was never established (not configured, health-check skipped in
        # tests/dev, or down at startup), we run regex-only — this is NOT the
        # fail-closed trigger. Fail-closed applies to a RUNTIME Presidio error
        # (analyzer was working, then failed mid-operation), handled in
        # _apply_presidio; raising here would make every call fail whenever
        # Presidio simply isn't wired up.
        if self.analyzer_available:
            sanitized_text = self._apply_presidio(sanitized_text, entity_registry)

        return sanitized_text

    def _sanitize_dict(self, data: Dict[str, Any]) -> Dict[str, Any]:
        """
        Sanitize dictionary data recursively

        Args:
            data: Dictionary to sanitize

        Returns:
            Sanitized dictionary
        """
        sanitized = {}
        for key, value in data.items():
            # Opaque model/provider artifacts pass through verbatim — never walk
            # them (redacting reasoning signatures corrupts them, #654).
            if isinstance(key, str) and key.lower() in self._opaque_artifact_keys:
                sanitized[key] = value
                continue

            # Sanitize the key itself
            sanitized_key = self.sanitize(key)

            # If the key names a secret, redact its whole value.
            key_redaction = self._sensitive_key_redaction(key, value)
            if key_redaction is not None and isinstance(value, str):
                sanitized_value = key_redaction
            else:
                # Normal sanitization for non-sensitive keys
                sanitized_value = self.sanitize(value)

            sanitized[sanitized_key] = sanitized_value
        return sanitized

    # Secret-naming key words → the placeholder for their value. Ordered:
    # first category with a matching word wins. The base words are matched as
    # whole tokens (split on separators AND camelCase, see _key_tokens), so
    # "monkey"/"tokenizer"/"secretary"/"keyboard" are NOT flagged while
    # "apiKey"/"access_token"/"SecretAccessKey" are. The extra all-lowercase
    # concatenations catch common forms that don't split (e.g. "apikey") without
    # matching benign words like "monkey"/"turnkey" (#654).
    _SENSITIVE_KEY_CATEGORIES = (
        ("[PASSWORD_REDACTED]", frozenset({"password", "passwd", "pwd"})),
        (
            "[SECRET_REDACTED]",
            frozenset({"secret", "apisecret", "secretkey", "secretaccesskey"}),
        ),
        ("[TOKEN_REDACTED]", frozenset({"token", "accesstoken", "authtoken"})),
        (
            "[KEY_REDACTED]",
            frozenset({"key", "apikey", "accesskey", "privatekey"}),
        ),
    )
    # Then each category's grammar words, read by the grammar's suffix rule
    # (#3201, ``key_rule``): a key ending in one, or in one and a suffix
    # (`password2`, `api_key2`, `private_key_old`), unless the suffix ends in
    # a descriptive segment; the key words the grammar lacks (`credentials`,
    # `access_key`, …) read as the config extractor reads them. The bare word
    # `key` takes no suffix. `pwd` is also the working directory: last, a
    # path under a key only `pwd` reads (`OLDPWD=/home/app`) is kept, as the
    # grammar's path guard keeps it; a key the words above name, or any other
    # rule reads, is redacted whatever its value.
    _SUFFIXED_KEY_RULES = (
        key_rule({"password|passwd|passphrase": PASSWORD_DESCRIPTIVE}),
        key_rule({r"secret(?:[_-]?key)?": SECRET_DESCRIPTIVE}),
        key_rule({"token": TOKEN_DESCRIPTIVE}),
        key_rule({r"api[_-]?key": API_KEY_DESCRIPTIVE, **OTHER_KEY_WORDS}),
    )
    _PWD_RULE = key_rule({"pwd": PASSWORD_DESCRIPTIVE})

    @staticmethod
    def _key_tokens(key: str) -> set:
        """Lowercased word tokens of a key, split on separators AND camelCase
        boundaries: 'apiKey' → {'api','key'}, 'SecretAccessKey' → {'secret',
        'access','key'}, 'api_key' → {'api','key'}, 'monkey' → {'monkey'}."""
        spaced = re.sub(r"(?<=[a-z0-9])(?=[A-Z])", " ", key)
        return {t.lower() for t in re.split(r"[^A-Za-z0-9]+", spaced) if t}

    @classmethod
    def _sensitive_key_redaction(cls, key: Any, value: Any = None) -> Optional[str]:
        """Return the placeholder for a secret-naming dict key, else None; a
        path under a key only `pwd`'s suffix rule reads is kept."""
        tokens = cls._key_tokens(str(key))
        categories = zip(
            cls._SENSITIVE_KEY_CATEGORIES, cls._SUFFIXED_KEY_RULES, strict=True
        )
        for (placeholder, words), rule in categories:
            if tokens & words or rule.search(str(key)):
                return placeholder
        if cls._PWD_RULE.search(str(key)) and not (
            isinstance(value, str) and is_path(value)
        ):
            return "[PASSWORD_REDACTED]"
        return None

    def _sanitize_list(self, data: List[Any]) -> List[Any]:
        """
        Sanitize list data recursively

        Args:
            data: List to sanitize

        Returns:
            Sanitized list
        """
        return [self.sanitize(item) for item in data]

    def _test_service_health(self, service_url: str) -> bool:
        """Test if a Presidio service is available with external call wrapping"""

        def health_check():
            health_url = f"{service_url}/health"
            response = self.session.get(health_url, timeout=5.0)
            return response.status_code == 200

        try:
            return self.call_external_sync(
                operation_name="health_check",
                call_func=health_check,
                retries=1,
                retry_delay=1.0,
            )
        except Exception as e:
            self.logger.debug(
                f"Health check failed for {service_url}: {exception_log_name(e)}"
            )
            return False

    def _apply_presidio(
        self, text: str, entity_registry: Dict[str, Dict[str, str]] | None = None
    ) -> str:
        """Apply K8s Presidio PII detection with consistent pseudonymization.

        Uses the Presidio *analyzer* to detect entities, then performs our own
        indexed replacement (skipping the Presidio anonymizer) so that each
        unique entity value gets a distinct, stable placeholder.
        """
        if not self.analyzer_available:
            self.logger.debug("Presidio analyzer not available, skipping PII detection")
            return text

        if entity_registry is None:
            entity_registry = {}

        try:
            # Step 1: Analyze text for PII entities using K8s analyzer service
            def analyze_text():
                analyze_payload = {
                    "text": text,
                    "language": "en",
                    "entities": self._presidio_entities,
                    "score_threshold": self._presidio_score_threshold,
                }

                analyze_response = self.session.post(
                    f"{self.analyzer_url}/analyze",
                    json=analyze_payload,
                    timeout=self.request_timeout,
                )

                if analyze_response.status_code != 200:
                    raise RuntimeError(
                        f"Presidio analyzer failed with status {analyze_response.status_code}"
                    )

                return analyze_response.json()

            analyzer_results = self.call_external_sync(
                operation_name="analyze_pii",
                call_func=analyze_text,
                retries=1,
                retry_delay=1.0,
            )

            if not analyzer_results:
                return text

            # Step 2: one pass over the spans, linear in the text and their
            # count (#3116 B3). By start, the longest first at an equal start;
            # a span overlapping the region before it joins that region, typed
            # by the region's first span, and the region's whole text is its
            # registry value. A span missing a key, or with an offset that is
            # not an int (a float or a bool included), is the analyzer's error
            # (below); an offset outside the text is clamped to it, and an
            # empty span replaces nothing. Regions are registered in
            # descending start order, as the per-span splice did.
            def clamped(r: Dict[str, Any]) -> tuple:
                start, end = r["start"], r["end"]
                if type(start) is not int or type(end) is not int:
                    raise TypeError("a Presidio span offset is not an int")
                return max(0, start), min(end, len(text)), r["entity_type"]

            spans = sorted(
                map(clamped, analyzer_results), key=lambda span: (span[0], -span[1])
            )
            regions: List[List[Any]] = []
            for start, end, entity_type in spans:
                if regions and start < regions[-1][1]:
                    regions[-1][1] = max(regions[-1][1], end)
                elif start < end:
                    regions.append([start, end, entity_type])
            for region in reversed(regions):
                start, end, entity_type = region
                value = text[start:end]
                type_map = entity_registry.setdefault(entity_type, {})
                if value not in type_map:
                    type_map[value] = self._hashed_placeholder(entity_type, value)
                region.append(type_map[value])
            pieces, position = [], 0
            for start, end, _entity_type, placeholder in regions:
                pieces += (text[position:start], placeholder)
                position = end
            pieces.append(text[position:])
            return "".join(pieces)

        except Exception as e:
            self.logger.warning(f"Presidio K8s service error: {exception_log_name(e)}")
            # NB: do NOT latch self.analyzer_available=False here. That flag is
            # only ever set True at startup, so latching it off on a transient
            # blip would permanently disable Presidio (and, under fail-closed,
            # permanently fail every turn) until process restart. The
            # BaseExternalClient circuit breaker already backs off on repeated
            # failures and recovers automatically, so transient errors self-heal.
            #
            # Fail-closed: if redaction is required, refuse rather than pass
            # un-analyzed text through (regex redaction already applied upstream).
            if self._fail_closed_active():
                raise RedactionUnavailableError(
                    "Presidio analyzer errored; refusing to pass un-analyzed text "
                    "to an external provider (fail-closed). Set "
                    "PROTECTION_FAIL_OPEN=true to override."
                ) from e
            return text

    def is_sensitive(self, data: Any) -> bool:
        """
        Check if data contains sensitive information

        Args:
            data: Data to check (string, dict, list, etc.)

        Returns:
            True if sensitive information is detected
        """
        if data is None:
            return False

        if isinstance(data, str):
            return self._is_text_sensitive(data)
        elif isinstance(data, dict):
            return any(
                self.is_sensitive(key) or self.is_sensitive(value)
                for key, value in data.items()
            )
        elif isinstance(data, list):
            return any(self.is_sensitive(item) for item in data)
        elif isinstance(data, (int, float, bool)):
            # Primitive types typically don't contain sensitive data
            return False
        else:
            # For other types, convert to string and check
            return self._is_text_sensitive(str(data))

    def _is_text_sensitive(self, text: str) -> bool:
        """
        Check if text contains sensitive information with external call wrapping

        Args:
            text: Text to check

        Returns:
            True if sensitive information is detected
        """
        if not text:
            return False

        # The regex half.
        if find_redaction_spans(text, self.regex_patterns):
            return True

        # Check with K8s Presidio analyzer if available
        if self.analyzer_available:
            try:

                def check_sensitivity():
                    analyze_payload = {
                        "text": text,
                        "language": "en",
                        "entities": self._presidio_entities,
                        "score_threshold": self._presidio_score_threshold,
                    }

                    analyze_response = self.session.post(
                        f"{self.analyzer_url}/analyze",
                        json=analyze_payload,
                        timeout=self.request_timeout,
                    )

                    if analyze_response.status_code == 200:
                        analyzer_results = analyze_response.json()
                        return len(analyzer_results) > 0
                    return False

                return self.call_external_sync(
                    operation_name="check_sensitivity",
                    call_func=check_sensitivity,
                    retries=1,
                    retry_delay=0.5,
                )

            except Exception as e:
                self.logger.warning(
                    f"Presidio K8s sensitivity check failed: {exception_log_name(e)}"
                )

        return False

    async def health_check(self) -> Dict[str, Any]:
        """
        Perform comprehensive health check for DataSanitizer.

        Returns:
            Dictionary containing health status and metrics
        """
        base_health = await super().health_check()

        # Add sanitizer-specific health data
        try:
            # Test service connectivity
            analyzer_health = self._test_service_health(self.analyzer_url)
            anonymizer_health = self._test_service_health(self.anonymizer_url)

            sanitizer_health = {
                "analyzer_available": analyzer_health,
                "anonymizer_available": anonymizer_health,
                "presidio_services": {
                    "analyzer_url": self.analyzer_url,
                    "anonymizer_url": self.anonymizer_url,
                },
                "regex_patterns_count": len(self.regex_patterns),
            }

            # Determine overall status
            if analyzer_health and anonymizer_health:
                status = "healthy"
            elif analyzer_health or anonymizer_health:
                status = "degraded"  # Partial functionality
            else:
                status = "degraded"  # Custom patterns still work

            base_health.update(
                {"sanitizer_specific": sanitizer_health, "status": status}
            )

        except Exception as e:
            base_health.update(
                {"sanitizer_specific": {"error": str(e)}, "status": "unhealthy"}
            )

        return base_health
