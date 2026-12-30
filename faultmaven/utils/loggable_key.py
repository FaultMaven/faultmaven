"""How a log line names what the user or the model gave: a stored object's key,
a reference, a content type, none with the text of a file's name (#3614)."""

import re
from typing import Optional

_ID = "[A-Za-z0-9_-]+"
# What ``FileStorageService._generate_storage_key`` mints; the last group is the
# uploaded file's name.
_MINTED = re.compile(
    f"({_ID}/{_ID}/[0-9]{{4}}-[0-9]{{2}}-[0-9]{{2}}/[0-9a-f]{{12}})_([^/]+)"
)
_ID_PREFIX = re.compile(f"{_ID}/(?:{_ID}/)?")
# An evidence or file id as our code mints it, a slot of this response, or the
# engine's value for a refused row's slot (``REFUSED_EVIDENCE_SLOT``).
_REF = re.compile("(?:ev|file)_[0-9a-f]{12}|new_index_[0-9]{1,3}|ev_refused")
_MEDIA_TYPE = re.compile("[A-Za-z0-9.+-]+/[A-Za-z0-9.+*-]+")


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


def loggable_ref(ref: object) -> str:
    """An evidence or file reference from the model or a client: an id or a slot
    as it is, any other text by its length."""
    text = str(ref)
    if _REF.fullmatch(text):
        return text
    return f"<unrecognized reference, {len(text)} characters>"


def loggable_media_type(content_type: Optional[str]) -> str:
    """The media type of a client's ``Content-Type``, never its parameters."""
    text = content_type or ""
    media_type = text.partition(";")[0].strip()
    if _MEDIA_TYPE.fullmatch(media_type):
        return media_type
    return f"<unrecognized content type, {len(text)} characters>"
