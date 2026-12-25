"""How often redaction met a limit (``secrets.reading.LIMITS``) and withheld
text it had not read, since this process started: a metric, and the counts
``GET /admin/config/status`` reports."""

import threading

from faultmaven.infrastructure.security.secrets.reading import LIMITS
from faultmaven.infrastructure.shims.metrics import Counter

CONSUMERS = ("sanitizer", "preparation", "upload")

redaction_limits_total = Counter(
    "faultmaven_redaction_limits_total",
    "Readings for secrets that met a limit and withheld text unread",
    ["consumer", "limit"],
    label_values={"consumer": CONSUMERS, "limit": LIMITS},
)

_counts: dict[tuple[str, str], int] = {}
_lock = threading.Lock()


def count_limit(consumer: str, limit: str) -> None:
    """Record that ``consumer`` met ``limit``."""
    redaction_limits_total.labels(consumer=consumer, limit=limit).inc()
    with _lock:
        _counts[consumer, limit] = _counts.get((consumer, limit), 0) + 1


def limit_counts() -> dict[tuple[str, str], int]:
    """The counts by ``(consumer, limit)`` since this process started."""
    with _lock:
        return dict(_counts)
