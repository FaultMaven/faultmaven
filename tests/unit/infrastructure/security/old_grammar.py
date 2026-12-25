"""The two consumers the pattern grammar (``secret_patterns``) had when its
tests were written, over the grammar itself. The sanitizer and the document
preparation read with the single-pass finder now, and the grammar still serves
the extractors, the runbook gate and the log renderer: its tests drive it
through these."""

from collections import Counter

from faultmaven.infrastructure.security.redaction import DataSanitizer
from faultmaven.infrastructure.security.secret_patterns import (
    SANITIZER_PATTERNS,
    SECRET_PATTERNS,
    redact_spans,
)


class GrammarSanitizer(DataSanitizer):
    """The sanitizer, its secrets half read by the grammar."""

    def redact_secrets(self, text, entity_registry, keep=None):
        def placeholder(span, value):
            type_map = entity_registry.setdefault(span.entity_type, {})
            return type_map.setdefault(
                value, self._hashed_placeholder(span.entity_type, value)
            )

        return redact_spans(text[:keep], SANITIZER_PATTERNS, placeholder)


def grammar_document(text: str) -> tuple[str, dict]:
    """A document redacted as the preparation marks one, and its report's
    counts."""
    counts: Counter[str] = Counter()

    def marker(span, _value):
        counts[span.entity_type.lower()] += 1
        return f"[REDACTED:{span.entity_type.lower()}]"

    redacted = redact_spans(text, SECRET_PATTERNS, marker)
    return redacted, {
        "redactions": [{"type": t, "count": n} for t, n in counts.items()],
        "total_redacted": counts.total(),
    }
