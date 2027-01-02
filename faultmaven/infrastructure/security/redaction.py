"""redaction.py

Purpose: Sanitize sensitive information

Requirements:
--------------------------------------------------------------------------------
• Implement DataSanitizer class
• Use K8s Presidio microservice for PII detection
• Find secrets in-process

Key Components:
--------------------------------------------------------------------------------
  class DataSanitizer: sanitize(text: str) -> str
  Its secrets half reads with ``secrets.reading``, the single-pass finder

Technology Stack:
--------------------------------------------------------------------------------
K8s Presidio microservice, HTTP requests, the secret finder

Core Design Principles:
--------------------------------------------------------------------------------
• Privacy-First: Sanitize all external-bound data
• Resilience: Implement retries and fallbacks
• Extensibility: Use interfaces for pluggable components
• Observability: Add tracing spans for key operations
"""

import asyncio
import contextvars
import hashlib
import hmac
import re
from concurrent.futures import ThreadPoolExecutor
from typing import Any, Callable, Dict, List, Optional, TypeVar

import requests

from faultmaven.exceptions import REDACTION_LIMIT
from faultmaven.infrastructure.base_client import BaseExternalClient
from faultmaven.infrastructure.security.pseudonym_key import resolve_pseudonym_key
from faultmaven.infrastructure.security.redaction_limits import count_limit
from faultmaven.infrastructure.security.secrets import reading, values
from faultmaven.infrastructure.security.secrets.keys import key_info, words
from faultmaven.models.interfaces import ISanitizer
from faultmaven.utils.exception_name import exception_log_name

T = TypeVar("T")

#: Where every ``async`` caller redacts: its own threads, so that a redaction
#: waiting for a slot below or for the analyzer holds none of the default
#: pool's.
_POOL = ThreadPoolExecutor(8, thread_name_prefix="redaction")
#: The same for a call that may read a long text, and so wait for a slot: no
#: short one waits behind it.
_LONG_POOL = ThreadPoolExecutor(8, thread_name_prefix="redaction-long")
#: Two long texts are read at once in the process: one of any usual length, and
#: one past ``_HUGE_CHARS``, so that those, which can take many seconds each,
#: hold up only one another. The readers share one interpreter lock: more of
#: them finish no sooner, and each more slows the event loop (eight at once held
#: a step of it 540 ms at p99, two 101 ms).
_READING = reading.Slot()
_READING_HUGE = reading.Slot()
#: A text no longer than this is read without a slot.
_SHORT_CHARS = 20_000
_HUGE_CHARS = 200_000
_KEY_WORDS = frozenset(("key", "keys"))
_UNKNOWN = object()
#: What ``_for_analyzer`` reads as JSON: ``{"`` to the end of its line.
_JSON_RE = re.compile(r'\{"[^\n]*')
#: An escape in it: the two characters of an escaped backslash are one.
_ESCAPE_RE = re.compile(r"\\(?:([bfnrt])|u([0-9a-fA-F]{4})|.)")


async def in_redaction_pool(
    func: Callable[..., T], *args: Any, reads: Any = _UNKNOWN
) -> T:
    """``func(*args)`` on a redaction thread, in the caller's context: its
    turn's allowance (``reading.turn_allowance``) is charged from there.
    ``reads``: what it redacts; a caller that cannot say may read a long text."""
    context = contextvars.copy_context()
    pool = _LONG_POOL if _may_be_long(reads) else _POOL
    return await asyncio.get_running_loop().run_in_executor(
        pool, context.run, func, *args
    )


def _may_be_long(data: Any) -> bool:
    """Whether a text in ``data`` is long, or ``data`` holds what is redacted
    as the text ``str`` makes of it."""
    if isinstance(data, str):
        return len(data) > _SHORT_CHARS
    if isinstance(data, dict):
        return any(map(_may_be_long, data)) or any(map(_may_be_long, data.values()))
    if isinstance(data, list):
        return any(map(_may_be_long, data))
    return not (data is None or isinstance(data, (int, float)))


def _for_analyzer(text: str) -> str:
    """``text`` for the analyzer to read, every character at its own offset.

    To the analyzer, the ``t`` of an escaped tab is a letter of the word after
    it, and a card number in that word is none. So in JSON text, line breaks
    stand for an escape, unless it writes a letter or a digit, which is part of
    the word, or a quote, a backslash or a slash, whose own character is there.
    Not spaces: two phone numbers with spaces between them can be read as one.
    """

    def blank(escape: re.Match[str]) -> str:
        control, code = escape.groups()
        if control or (code and not chr(int(code, 16)).isalnum()):
            return "\n" * len(escape[0])
        return escape[0]

    return _JSON_RE.sub(lambda line: _ESCAPE_RE.sub(blank, line[0]), text)


class RedactionUnavailableError(RuntimeError):
    """Raised when PII redaction is required (``sanitize_pii=True``) but the
    Presidio analyzer is unavailable and the posture is fail-closed
    (``PROTECTION_FAIL_OPEN=false``). Refusing to pass un-analyzed text to an
    external provider is the privacy-preserving default (#654).
    """


class RedactionLimitReached(RedactionUnavailableError):
    """A text was too costly to read for secrets within its time limit
    (``limit``: ``reading.WHOLE``), so none of it is given back.

    Not an outage: the same text meets the limit again, and a shorter one does
    not. ``error_code`` is what the API answers by.
    """

    error_code = REDACTION_LIMIT

    def __init__(self, limit: str) -> None:
        super().__init__(
            f"Reading a text for secrets met its {limit} limit; the text is "
            "withheld whole. The analyzer is not involved."
        )
        self.limit = limit


class RedactionBusyError(RedactionUnavailableError):
    """A long text waited too long for its turn to be read for secrets, so none
    of it is given back. It says nothing of the text: sent again, it can pass."""


class DataSanitizer(BaseExternalClient, ISanitizer):
    """Sanitizes sensitive information from text data

    Implements ISanitizer interface for privacy-first data processing.
    Finds secrets in-process, and PII with Presidio where it is configured.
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
                self.logger.info("📝 Falling back to secrets-only sanitization")

        # Presidio detection config from settings
        self._presidio_entities = list(settings.protection.entities_to_protect)
        self._presidio_score_threshold = settings.protection.min_score_threshold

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

        Runs the CPU-bound reading AND the blocking Presidio HTTP round-trip on
        a redaction thread (:func:`in_redaction_pool`), so the event loop is
        NEVER blocked. Any ``async`` caller MUST use this instead of ``sanitize()`` —
        a synchronous ``sanitize()`` on the loop stalls it and, on k8s, starves
        the liveness probe (the same class as inline embedding, #654).
        """
        if data is None:
            return data
        return await in_redaction_pool(self.sanitize, data, reads=data)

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
        detection path (secrets, then Presidio) — with a throwaway registry.
        """
        return self.sanitize_text_with_registry(text, {})

    def redact_secrets(
        self,
        text: str,
        entity_registry: Dict[str, Dict[str, str]],
        keep: Optional[int] = None,
    ) -> str:
        """The secrets half of detection, on its own — never touches Presidio.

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

        ``keep``: give back the redaction of the first ``keep`` characters
        only, read with what follows them, which is what names a secret whose
        kind comes late. Of a text past ``reading.WINDOW_CHARS`` no more than
        ``reading.head`` is given back.

        A record past the finder's cap is one ``<WITHHELD_digest>``, and is
        NOT registered: it was not read, it can be megabytes, and the registry
        is stored. The limits are counted (``redaction_limits``).

        Raises:
            RedactionLimitReached: the text met a time limit.
            RedactionBusyError: it waited too long to be read.
        """
        if not text or not isinstance(text, str):
            return text

        if keep is not None:
            keep = min(keep, reading.head(text))
        read = text if keep is None else text[: reading.WINDOW_CHARS]
        slot = _READING_HUGE if len(read) > _HUGE_CHARS else _READING
        slot = slot if len(read) > _SHORT_CHARS else None
        found = reading.read(read, slot=slot)
        if found.limit is not None:
            count_limit("sanitizer", found.limit)
            self.logger.warning(
                "Redaction met a limit; the text it did not read is withheld",
                extra={"redaction_limit": found.limit, "text_length": len(read)},
            )
            if found.limit == "busy":
                raise RedactionBusyError(
                    "Too many long texts are being read for secrets; this one "
                    "was not read and is withheld. It can be sent again."
                )
            if found.limit in reading.WHOLE:
                raise RedactionLimitReached(found.limit)

        def placeholder(span: reading.Span, value: str) -> str:
            if span.type == "WITHHELD":
                return self._hashed_placeholder(span.type, value)
            type_map = entity_registry.setdefault(span.type, {})
            if value not in type_map:
                type_map[value] = self._hashed_placeholder(span.type, value)
            return type_map[value]

        return reading.splice(read, found.spans, placeholder, keep)

    def sanitize_text_with_registry(
        self,
        text: str,
        entity_registry: Dict[str, Dict[str, str]],
        keep: Optional[int] = None,
    ) -> str:
        """Sanitize text using an externally-provided entity registry.

        THE single text-detection path: secrets first, then the Presidio
        analyzer. Each unique sensitive value maps to a stable ``<TYPE_hash>``
        placeholder via the shared registry, so the same value is consistent
        across calls (the registry is mutated in place). ``keep``: as
        :meth:`redact_secrets` takes it.

        Raises:
            RedactionUnavailableError: when redaction is required and the
                Presidio analyzer is unavailable under a fail-closed posture,
                or the text met a time limit (``RedactionLimitReached``) or
                waited too long to be read.
        """
        if not text or not isinstance(text, str):
            return text

        # In-process, so it cannot fail open — always applied.
        sanitized_text = self.redact_secrets(text, entity_registry, keep)

        # Presidio (cards/emails/SSNs) — gated on the analyzer only (the
        # anonymizer service is unused; we replace in-process). When the analyzer
        # was never established (not configured, health-check skipped in
        # tests/dev, or down at startup), we find secrets only — this is NOT the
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

            sanitized[sanitized_key] = self._sanitize_under(key, value)
        return sanitized

    def _sanitize_under(self, key: Any, value: Any) -> Any:
        """``value`` as a dict key's: ``[TYPE_REDACTED]`` when the key names a
        secret and the value is one, by the finder's own rules for a key and
        its value (``values.judge``), and sanitized otherwise. A number is
        judged as it is written, a list by each element, and a dict is walked
        by its own keys. No such value enters a registry.

        A key that says only `key` (`unseal_key`, `deploy_key`) names one when
        the value reads as a random token (``values.opaque``). In a text it
        names none.
        """
        if isinstance(value, list) and key_info(key) is not None:
            return [self._sanitize_under(key, item) for item in value]
        if isinstance(value, (str, int, float)) and not isinstance(value, bool):
            if key_info(key):
                kind = values.judge(key, str(value))
            else:
                half = isinstance(key, str) and not _KEY_WORDS.isdisjoint(words(key))
                kind = "KEY" if half and values.opaque(str(value)) else None
            if kind is not None:
                return f"[{kind}_REDACTED]"
        return self.sanitize(value)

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
        unique entity value gets a distinct, stable placeholder. The analyzer
        reads a copy (:func:`_for_analyzer`); every value and every returned
        character is taken from ``text``.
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
                    "text": _for_analyzer(text),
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
            # un-analyzed text through (secrets are already redacted upstream).
            if self._fail_closed_active():
                raise RedactionUnavailableError(
                    "Presidio analyzer errored; refusing to pass un-analyzed text "
                    "to an external provider (fail-closed). Set "
                    "PROTECTION_FAIL_OPEN=true to override."
                ) from e
            return text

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
