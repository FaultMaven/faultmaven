"""A stand-in for the KB vector store that ``kb_qa`` searches."""

from types import SimpleNamespace
from typing import Any
from unittest.mock import AsyncMock


def kb_store(*chunks: Any, error: Exception | None = None) -> SimpleNamespace:
    """A store whose hybrid search returns ``chunks``, or raises ``error``."""
    search = (
        AsyncMock(side_effect=error)
        if error is not None
        else AsyncMock(return_value=list(chunks))
    )
    return SimpleNamespace(hybrid_search=search)
