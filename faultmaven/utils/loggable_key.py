"""How a log line names a stored object: its key without the file's name (#3614)."""

import re
from typing import Optional

_ID = "[A-Za-z0-9_-]+"
# What ``FileStorageService._generate_storage_key`` mints; the last group is the
# uploaded file's name.
_MINTED = re.compile(
    f"({_ID}/{_ID}/[0-9]{{4}}-[0-9]{{2}}-[0-9]{{2}}/[0-9a-f]{{12}})_([^/]+)"
)
_ID_PREFIX = re.compile(f"{_ID}/(?:{_ID}/)?")


def loggable_key(key: Optional[str]) -> str:
    """``key`` up to its generated id, a prefix of ids as it is, and any other
    text by its length: it was not minted here, so it may say anything."""
    key = key or ""
    if minted := _MINTED.fullmatch(key):
        sidecar = " (sidecar)" if minted[2].endswith(".meta.json") else ""
        return f"{minted[1]}{sidecar}"
    if _ID_PREFIX.fullmatch(key):
        return key
    return f"<unrecognized storage key, {len(key)} characters>"
