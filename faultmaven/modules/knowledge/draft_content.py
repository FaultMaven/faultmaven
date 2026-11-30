"""The one bound on a runbook draft's text, and on a KB document's (#1950, #3155).

A draft's text is a database row (``conversion_drafts.content``), and a row a
user cannot save back is a draft they cannot edit. So every write of a draft's
own text is held to one bound: ``ConversionDraftModel``'s ``content`` validator
enforces it on every ORM write, and each writer that can see its input early
(the edit request, the template create, a conversion, the KB upload, the scan)
checks it first with this same guard, to refuse before work is spent.

Verify's rewrite is held to it too: verify writes the published text back into
the draft row. It adds ``status``, ``verified_by`` and ``scope``, and the
re-emission can grow a frontmatter several times over, so a draft near the
bound can be refused at verify, with both lengths and the remedy
(``verified_text_too_long_message``). Every write of KB document text holds the
same bound: ``KnowledgeService.ingest_runbook`` refuses a longer text first,
for every caller, and the document edit checks it before its own write.
"""

from faultmaven.exceptions import ValidationException

#: The longest draft text, in characters. Sized above every draft the system
#: makes or imports: a converted draft stops at ``RUNBOOK_MAX_TOKENS_CEILING``
#: (8192 tokens, some 33,000 characters), and the hand-written runbooks the scan
#: imports run longer — the largest shipped one is 48,354 bytes. Twice that,
#: rounded, leaves room to edit any of them.
DRAFT_CONTENT_MAX_CHARS = 100_000


def draft_content_too_long_message(length: int) -> str:
    """The refusal's sentence: the length and the bound, nothing of the text."""
    return (
        f"A runbook draft holds at most {DRAFT_CONTENT_MAX_CHARS} characters; "
        f"this one has {length}."
    )


def verified_text_too_long_message(draft_length: int, verified_length: int) -> str:
    """Verify's refusal (#3155): both lengths, the cause and the remedy, nothing
    of the text."""
    return (
        "Verifying rewrites this runbook's frontmatter: it adds the status, the "
        "verifier and the scope, and can re-format what is already there. The "
        f"verified runbook would be {verified_length} characters, over the "
        f"{DRAFT_CONTENT_MAX_CHARS}-character limit; the draft has "
        f"{draft_length}. Shorten the runbook or simplify its frontmatter, then "
        "verify again."
    )


def ensure_draft_content_within_bound(content: str) -> str:
    """Return ``content``, or raise ``ValidationException`` (422) when it is
    longer than ``DRAFT_CONTENT_MAX_CHARS``."""
    if content is not None and len(content) > DRAFT_CONTENT_MAX_CHARS:
        raise ValidationException(draft_content_too_long_message(len(content)))
    return content
