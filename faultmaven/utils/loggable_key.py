"""How a log line names what the user or the model gave: a stored object's key,
a reference, a content type, none with the text of a file's name (#3614), an id,
only when it has the shape of one we mint (#3621), and a value of a closed set,
only when it is in the set (#3635)."""

import re
from typing import Collection, Optional

_ID = "[A-Za-z0-9_-]+"
# What ``FileStorageService._generate_storage_key`` mints; the last group is the
# uploaded file's name.
_MINTED = re.compile(
    f"({_ID}/{_ID}/[0-9]{{4}}-[0-9]{{2}}-[0-9]{{2}}/[0-9a-f]{{12}})_([^/]+)"
)
_ID_PREFIX = re.compile(f"{_ID}/(?:{_ID}/)?")
_HEX12 = "[0-9a-f]{12}"
UUID = f"[0-9a-f]{{8}}-(?:[0-9a-f]{{4}}-){{3}}{_HEX12}"
# Every id our code mints: a UUID, or one of our prefixes and 12 or 16 hex
# characters. The prefixes are listed, not "any word", so that a name such as
# ``ann_deadbeefcafe`` is not an id.
_MINTED_ID = re.compile(
    f"{UUID}|(?:act|att|case|cdo|ce|cn|conv|doc|draft|eneed|ev|file|hyp|job|kb|msg"
    f"|sol|tmp)_{_HEX12}(?:[0-9a-f]{{4}})?"
)
# An evidence or file id as our code mints it, a slot of this response, or the
# engine's value for a refused row's slot (``REFUSED_EVIDENCE_SLOT``). Narrower
# than ``_MINTED_ID``: no other kind of id belongs in a reference.
_REF = re.compile(f"(?:ev|file)_{_HEX12}|new_index_[0-9]{{1,3}}|ev_refused")
#: The media types a line names: what the upload and conversion routes accept,
#: and what clients declare for the files users attach. The list decides what is
#: readable on a line, never what is accepted.
MEDIA_TYPES = frozenset(
    f"{family}/{name}"
    for family, names in {
        "text": "plain markdown html csv tab-separated-values xml yaml x-yaml css"
        " javascript x-log x-python x-sh",
        "image": "png jpeg gif webp bmp tiff svg+xml x-icon heic",
        "audio": "mpeg wav x-wav flac ogg mp4 webm",
        "video": "mp4 mpeg webm quicktime x-msvideo",
        "application": "octet-stream pdf msword rtf json x-ndjson xml yaml x-yaml"
        " toml sql javascript x-javascript x-sh zip gzip x-gzip x-bzip2 x-xz x-tar"
        " x-7z-compressed x-rar-compressed x-zip-compressed x-msdownload"
        " x-msdos-program x-executable x-sharedlib vnd.ms-excel vnd.ms-powerpoint"
        " vnd.tcpdump.pcap x-faultmaven-case"
        " vnd.openxmlformats-officedocument.wordprocessingml.document"
        " vnd.openxmlformats-officedocument.spreadsheetml.sheet"
        " vnd.openxmlformats-officedocument.presentationml.presentation",
    }.items()
    for name in names.split()
)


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


def is_minted_id(value: str) -> bool:
    """Whether ``value`` has the shape of an id our code mints."""
    return _MINTED_ID.fullmatch(value) is not None


def loggable_id(value: object) -> str:
    """What a client or the model gave where one of our ids belongs: an id of a
    shape we mint as it is, any other text by its length, any other value by its
    type."""
    if not isinstance(value, str):
        return f"<{type(value).__name__} in place of an id>"
    if is_minted_id(value):
        return value
    return f"<unrecognized id, {len(value)} characters>"


def loggable_member(value: object, known: Collection[str]) -> str:
    """``value`` where it is one of ``known``, a set our code declares, any other
    by its length."""
    text = str(value)
    return text if text in known else f"<unrecognized value, {len(text)} characters>"


def loggable_media_type(content_type: Optional[str]) -> str:
    """The media type of a client's ``Content-Type`` where it is one of
    :data:`MEDIA_TYPES`, never its parameters, any other by its length."""
    text = content_type or ""
    media_type = text.partition(";")[0].strip().lower()
    if media_type in MEDIA_TYPES:
        return media_type
    return f"<unrecognized content type, {len(text)} characters>"
