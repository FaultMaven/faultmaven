"""Inline runbook validation and quality scoring (v4 causal-chain schema).

Replicated from faultmaven-kb-toolkit to avoid cross-repo dependency. Each
`### Cause` declares one ROOT with sub-fields **Statement** / optional **Chain** /
**Indicators** / quadrant-tagged **Interventions**.

Cause validation is anchored on the SHARED parse grammar (`runbook_grammar`) — the
same section, heading, and sub-field regexes the toolkit parser
and the upstream pack builder consume — so a draft this gate PASSES is exactly one
the toolkit parser can parse into per-Cause records. The gate can no longer
be looser than the parser it fronts.

The cause-level ERRORS mirror the KB Toolkit's `RunbookValidator`
(`kb_toolkit/core/validator.py`): strict `### Cause X:` heading; unique letters;
Cause Z reserved for the `[Default]` fallback; exactly one fallback; a parseable
Chain when present; quadrant-tagged Interventions; token-anchored Indicators whose
`[Step N]` references resolve. Only the message-oriented MISSING-vs-EMPTY wording is
validator-private. Behavioral parity is guarded by the identical test cases in each
repo's suite (the repos cannot import one another).
"""

import bisect
import functools
import re
from datetime import date
from pathlib import Path
from typing import Any, Callable, Dict, Iterable, Iterator, List, Optional, Set, Tuple

from faultmaven.infrastructure.security.secret_patterns import (
    SECRET_PATTERNS,
    RedactionSpan,
    decoding_kept,
    find_redaction_spans,
    is_reference,
    json_unescaped,
)
from faultmaven.modules.knowledge.domain.models.validation import (
    QualityScore,
    ValidationResult,
)
from faultmaven.modules.knowledge.domain.services.cause_grammar import (
    FALLBACK_CAUSE_LETTER,
    FALLBACK_INDICATOR_TOKEN,
    INTERVENTION_QUADRANTS,
    LEGACY_V3_CAUSE_SUBFIELDS,
    OPTIONAL_CAUSE_SUBFIELDS,
    QUADRANT_ALTERNATION,
    REQUIRED_CAUSE_SUBFIELDS,
)

# Same-package sibling (knowledge domain service): the chunk bounds and the split
# boundary are imported, never re-declared, so the one-cause-per-chunk gate can
# never drift from the chunker that actually splits the runbook for retrieval.
from faultmaven.modules.knowledge.domain.services.content_chunker import (
    HEADER_SPLIT_BOUNDARY_RE,
    ContentChunker,
)

# Shared v4 parse grammar — the SAME regexes + sub-field parser the upstream
# pack builder consumes. Anchoring
# the validator's cause enumeration here is what keeps the gate from being looser
# than the parser it fronts (a draft the gate passes must be one the toolkit can
# parse into the exact per-Cause records the toolkit emits).
from faultmaven.modules.knowledge.domain.services.runbook_grammar import (
    CAUSE_HEADING_RE,
    CHAIN_RUNG_RE,
    CONVERGES_REF,
    INDICATOR_TOKEN_RE,
    INTERVENTION_RE,
    STEP_HEADING_RE,
    STEP_REF_RE,
    causes_section,
    iter_cause_blocks,
    parse_cause_subfields,
)
from faultmaven.modules.knowledge.exceptions import RunbookQualityError
from faultmaven.modules.knowledge.taxonomy import (
    KnowledgeScope,
    RunbookDifficulty,
    RunbookDomain,
    RunbookSeverity,
    RunbookStatus,
    SymptomClass,
    render_vocabulary,
    vocabulary,
)
from faultmaven.utils.frontmatter import (
    FrontmatterRefused,
    load_frontmatter_yaml,
    match_frontmatter,
    parse_frontmatter,
    strip_frontmatter,
)
from faultmaven.utils.line_endings import normalize_line_endings

# =============================================================================
# Security hazard detection (same shape as kb-toolkit's validator). Hazards
# BLOCK (errors). A secret value that is WHOLLY a placeholder / template-or-shell
# var, or is built only of references (#3015), stays non-blocking (warning). NOTE: duplicated cross-repo; Phase 1 extracts
# a shared module. The shape-detected secrets (``_SHAPE_PATTERNS``, #2012) are
# FaultMaven's own: the sanitizer's pattern set, which the toolkit cannot import.
# =============================================================================

#: A bare ``$name`` read (#3015, the ruled rule): upper-case letters, digits
#: and underscores, or letters and underscores in any case, ending at a word
#: boundary. So ``$DB_PASSWORD2`` and ``$SuperSecret`` are reads, and
#: ``$uperS3cret`` and ``$dbPassword2`` are not (a stated cost). One spelling
#: for the whole value, the composite reading and a default's operand.
_BARE_NAME = r"\$(?-i:[A-Z_][A-Z0-9_]*+|[A-Za-z_]++)(?!\w)"

# Anchored: the WHOLE value must BE a placeholder form, so a real secret that
# merely contains '$' or 'example' (e.g. ``P@$$w0rd``, ``...EXAMPLE``) still blocks.
# A placeholder word holds no digit (``examplehunter2`` is a secret).
_PLACEHOLDER_VALUE_RE = re.compile(
    r"""^\s*(?:
        <[^>]*>              # <repl_password>
      | \$\{[^}]*+\}         # ${VAR}
      | \{\{[^}]*\}\}        # {{ password }}
      | """
    + _BARE_NAME
    + r"""[})]?  # $HOME, $TOKEN (opt. trailing } / ) from shell/awk)
      | \$\d+[})]?           # $3, $3} (positional, opt. shell/awk closer)
      | your[-_][A-Za-z_-]*  # your-key
      | change[-_]?me
      | example[A-Za-z_-]*
      | placeholder[A-Za-z_-]*
      | redacted
      | x{3,}
      | todo
      | \.\.\.
      | \*+
    )\s*$""",
    re.IGNORECASE | re.VERBOSE,
)

_SECRET_PATTERNS = [
    (
        re.compile(r"password\s*=\s*['\"]([^'\"]+)['\"]", re.IGNORECASE),
        "Potential hardcoded password",
    ),
    (
        re.compile(r"api[_-]?key\s*=\s*['\"]([^'\"]+)['\"]", re.IGNORECASE),
        "Potential hardcoded API key",
    ),
    (
        re.compile(r"secret\s*=\s*['\"]([^'\"]+)['\"]", re.IGNORECASE),
        "Potential hardcoded secret",
    ),
    (
        re.compile(r"token\s*=\s*['\"]([^'\"]+)['\"]", re.IGNORECASE),
        "Potential hardcoded token",
    ),
]

# The remedy each legacy-pattern credential and destructive-command error ends
# with (#2391), so a refused author is told what to do.
_CREDENTIAL_REMEDY = "Replace it with a placeholder, and rotate the credential."
_DESTRUCTIVE_REMEDY = "Remove it, or replace it with a safe form."

_RM_SEGMENT_RE = re.compile(r"(?im)\brm\b([^\n|;&]*)")
_FORK_BOMB_RE = re.compile(r":\s*\(\s*\)\s*\{\s*:\s*\|\s*:\s*&?\s*\}\s*;\s*:")
_DD_DEVICE_RE = re.compile(
    r"\bdd\b[^\n|;&]*\bof=/dev/(?:sd|nvme|hd|vd|xvd|mapper|disk|loop|md)\w*",
    re.IGNORECASE,
)


#: A composite keyed value's references (#3015), possessive and each class
#: excluding its opener (linear time). An operand's take the whole-value
#: ``$Name`` and a one-digit ``$1`` too (``$12`` is ``$1`` then ``2``), never
#: after a ``$`` or ``\`` (``$$x``, ``\$x``).
_CLOSED_REFERENCES = (
    r"\$\{[^{}]*+\}|\$?\{\{[^{}]*+\}\}|<[^<>]*+>|\$\((?:[^()]|\([^()]*+\))*+\)"
)
_REFERENCE_RE = re.compile(_CLOSED_REFERENCES + rf"|(?P<bare>{_BARE_NAME})")
_OPERAND_REFERENCE_RE = re.compile(
    rf"(?<![$\\])(?:{_CLOSED_REFERENCES}|(?P<bare>{_BARE_NAME}|\$\d(?!\d)))"
)
#: ``${X:-…}``, ``${1=…}``, ``${ARR[0]:+…}``, ``${!X-…}``, ``${?:-…}`` and the
#: pattern substitutions ``${X/pat/…}`` (``//``, ``/#``, ``/%``): the operand,
#: a default or a replacement, is the value. It may hold ``{``.
_BRACED_DEFAULT_RE = re.compile(
    r"\$\{!?(?:[A-Za-z_][A-Za-z0-9_]*+|\d++|[@*#?$!-])(?:\[[^\]{}]*+\])?"
    r"(?::?[-=+]|/[/#%]?[^/}]*+/)([^}]*+)\}"
)
#: What makes a text able to print a literal (#3015, the ruled rule), judged
#: after the plain pairwise unescape (``\x`` is ``x``, an escaped blank stays a
#: blank, a backslash-newline is removed: ``_UNESCAPED``): with a ``$(`` in
#: it, ``echo`` or ``printf`` as a whole word in any case, ``<<`` or ``$((``.
#: A ``-`` is part of a word only between word characters, and a braced
#: parameter's operator characters (the ``-`` of ``${E-``, the ``:=`` of
#: ``${A[0]:=``: ``_PARAMETER_OPERATOR_RE``) are a blank; its name and
#: subscript stay and are scanned. So ``/bin/echo``, ``Echo``, ``${E-printf}``,
#: ``${echo:-x}`` and ``cat echo.txt`` count (a refusal, never a clear), and
#: ``echo-server`` and ``my-echo`` do not.
_PRINTS_A_LITERAL_RE = re.compile(
    r"<<|\$\(\(|(?<!\w)(?<!\w-)(?:echo|printf)(?!\w)(?!-\w)", re.IGNORECASE
)
_PARAMETER_OPERATOR_RE = re.compile(r"(\$\{[!#]?\w++(?:\[[^\]{}]*+\])?):?[-=+?]")
_UNESCAPED = {"\n": ""}
_SCHEME_RE = re.compile(r"\s*+(?:bearer|basic)\s", re.IGNORECASE)
_SEPARATORS_RE = re.compile(r"[\s:@/.,;=-]*+")
_WORD_RE = re.compile(r"\w")


def _prints_a_literal(text: str) -> bool:
    """Whether ``text`` holds a backtick, or a ``$(`` and what can print a
    literal (``_PRINTS_A_LITERAL_RE``), whatever reference it sits in."""
    text = re.sub(r"\\(.)", lambda m: _UNESCAPED.get(m[1], m[1]), text, flags=re.S)
    if "`" in text:
        return True
    text = _PARAMETER_OPERATOR_RE.sub(r"\1 ", text) if "$(" in text else ""
    return _PRINTS_A_LITERAL_RE.search(text) is not None


def _split_references(text: str, pattern: re.Pattern) -> Optional[Tuple[list, str]]:
    """``text``'s references and what lies between them, or None when a bare
    ``$NAME`` touches the next reference."""
    found = list(pattern.finditer(text))
    gaps, position = [], 0
    for reference, following in zip(found, found[1:] + [None]):
        touches = following is not None and following.start() == reference.end()
        if reference.group("bare") and touches:
            return None
        gaps.append(text[position : reference.start()])
        position = reference.end()
    gaps.append(text[position:])
    return [r.group() for r in found], " ".join(gaps)


def _braced_default_holds_literal(reference: str) -> bool:
    """Whether ``reference`` is a braced default or a pattern substitution
    whose operand holds a literal (#3015): ``${X:-hunter2}``,
    ``${X//?/hunter2}`` or ``${X:-$(echo x)}``, not ``${X:-$Fallback}``,
    ``${X:-changeme}`` (a whole-value placeholder word) or ``${X:?unset}``.

    The operand is read as a keyed value is: it holds a literal when it prints
    one (``_prints_a_literal``), holds a word outside its references, or a bare
    read touches the next (``${X:-$PREFIX$SUFFIX}``, as at the top level). A
    ``$`` read is never cleared by the whole-value shortcut (``${X:-$12}``)."""
    default = _BRACED_DEFAULT_RE.fullmatch(reference)
    if default is None:
        return False
    operand = default.group(1)
    if _prints_a_literal(operand):
        return True
    if not operand.lstrip().startswith("$") and _PLACEHOLDER_VALUE_RE.match(operand):
        return False
    split = _split_references(operand, _OPERAND_REFERENCE_RE)
    return split is None or _WORD_RE.search(split[1]) is not None


def _holds_only_references(value: str) -> bool:
    """Whether a keyed value is built only of references (#3015): after one
    leading ``Bearer``/``Basic``, at least one reference, no bare ``$NAME``
    touching the next, no braced default holding a literal, and only
    separators between."""
    scheme = _SCHEME_RE.match(value)
    split = _split_references(value[scheme.end() :] if scheme else value, _REFERENCE_RE)
    if split is None or not split[0]:
        return False
    if any(_braced_default_holds_literal(r) for r in split[0]):
        return False
    return _SEPARATORS_RE.fullmatch(split[1]) is not None


def _value_is_placeholder(value: str) -> bool:
    """Whether a keyed value is wholly one placeholder form (not a braced
    default holding a literal) or built only of references.

    Refused first, whatever reference it sits in: a value that can print a
    literal (``_prints_a_literal``: a backtick anywhere, or a ``$(`` and
    ``echo`` or ``printf`` as a word, ``<<`` or ``$((``). So ``Bearer
    <$(echo x)>`` and ``$(`cat f`)`` are refused.

    The rule is lexical: it judges the text, not what a shell runs, and is a
    heuristic for the accidental leak, not a boundary. Any other closed
    ``$(…)`` is a reference, ``$(hunter2)`` included. Out of scope, so
    cleared: assembled spellings (``$(e$()cho …)``, ``$(e${Z}cho …)``, globs
    such as ``$(/bin/ech? …)``), text a command re-evaluates
    (``$(eval e\\\\cho …)``) and other printing commands (``print``, ``yes``,
    ``expr``, ``basename``). Still refused: a backtick anywhere, an unclosed
    ``$(``, a substitution nested three deep and the inner-quote form
    (``jsonpath='{…}'``: the keyed capture stops at the quote).
    """
    if _prints_a_literal(value):
        return False
    if _PLACEHOLDER_VALUE_RE.match(value):
        return not _braced_default_holds_literal(value.strip())
    return _holds_only_references(value)


# --- Secrets detected by their shape (#2012) ---------------------------------
#
# A runbook body is authored procedure text and is never rewritten. A body
# holding a live credential is refused instead (``enforce_runbook_security``),
# and the credential is found by the sanitizer's own shapes: every
# ``SECRET_PATTERNS`` entry that does not name a value (``names_a_value`` is
# False) — private keys, credential URLs, provider tokens, AWS keys, JWTs,
# bearer and basic credentials. Selected by that attribute, so a pattern added
# to the set later is covered here too. The keyed families (``password: x``,
# ``--token x``) are NOT used on bodies: on the 91 shipped runbooks 16 of their
# 17 spans were false positives (CLI flags, ``\`` continuations, ``$VAR"``).
#
# Each detection is filtered by its SECRET PORTION before it becomes an error:
# a portion that is a placeholder (``_is_placeholder``) or a reference
# (``is_reference``) is a warning, so ``postgres://user:<password>@db``,
# ``ghp_XXXX…`` and a ``-----BEGIN PRIVATE KEY-----`` line in prose do not
# block. A message names the line and the type, never the matched text.
_SHAPE_PATTERNS = tuple(p for p in SECRET_PATTERNS if not p.names_a_value)
#: Each shape on its own, so a detection keeps its own type, and its own
#: portion is judged, where another shape's span overlaps it (an AWS key id as
#: a URL's user, a token as its password).
_EACH_SHAPE = tuple((p,) for p in _SHAPE_PATTERNS)

#: What a refusal calls each type, and the placeholder it suggests.
_SHAPE_NAMES: Dict[str, Tuple[str, str]] = {
    "PRIVATE_KEY": ("a private key", "<PRIVATE_KEY>"),
    "DATABASE_URL": ("a database URL with credentials", "<DB_PASSWORD>"),
    "CREDENTIAL_URL": ("a URL with a password", "<PASSWORD>"),
    "GITHUB_TOKEN": ("a GitHub token", "<GITHUB_TOKEN>"),
    "GITLAB_TOKEN": ("a GitLab token", "<GITLAB_TOKEN>"),
    "SLACK_TOKEN": ("a Slack token", "<SLACK_TOKEN>"),
    "API_KEY": ("an API key", "<API_KEY>"),
    "AWS_ACCESS_KEY": ("an AWS access key ID", "<AWS_ACCESS_KEY_ID>"),
    "AWS_SECRET_KEY": ("an AWS secret access key", "<AWS_SECRET_ACCESS_KEY>"),
    "JWT_TOKEN": ("a JWT", "<JWT>"),
    "BEARER_TOKEN": ("a bearer token", "<TOKEN>"),
    "BASIC_AUTH": ("basic-auth credentials", "<BASE64_CREDENTIALS>"),
    "K8S_SECRET": ("a Kubernetes secret", "<K8S_SECRET>"),
}
#: A fixed-prefix token's prefix: its secret is what follows.
_TOKEN_PREFIX_RE = re.compile(
    r"gh[pousr]_|github_pat_|glpat-|xox[a-z]-|xapp-|sk-|pk-|akia|asia"
    r"|k8s[_-]?secret[_-]?|api[_-]?key[_-]?"
    r"|[rs]k_(?:live|test)_|whsec_|sq0(?:atp|csp)-|sg\.",
    re.IGNORECASE,
)
#: A provider token written as a placeholder in a URL's password (#3288): the
#: prefix as its provider spells it, then filler and nothing else. Its own
#: set, not ``_TOKEN_PREFIX_RE``: case-sensitive, and without the AWS key id
#: and keyed-word prefixes, which no URL password carries as a token prefix
#: (``Asia$unrise`` is a password), and with the multi-part prefixes
#: (``xapp-N-``, ``sk-proj-``, ``sk-svcacct-``, ``sk-ant-``, ``sk-ant-apiNN-``).
#: The filler is never a ``$name`` read or a star run: a literal glued before
#: one is a password. A token shape that fires inside the same URL is judged by
#: ``_TOKEN_PREFIX_RE`` (#3293), so a long-filler ``xapp-1-…`` URL errors.
_URL_TOKEN_PLACEHOLDER_RE = re.compile(
    r"(?:gh[pousr]_|github_pat_|glpat-|xox[a-z]-|xapp-(?:[0-9]-)?"
    r"|sk-(?:proj-|svcacct-|ant-(?:api[0-9][0-9]-)?)?|pk-"
    r"|[rs]k_(?:live|test)_|whsec_|sq0(?:atp|csp)-|SG\.)"
    r"(?P<filler>(?i:x{3,}(?:\.[xy]{3,})?={0,2})|<[^<>]*>"
    r"|your[-_][A-Za-z_-]*|example[A-Za-z_-]*|\.\.\.)"
)
#: The run glued after a token's span (#3293), read by ``_token_is_placeholder``:
#: a token shape stops at ``$``, ``:`` and the like, so
#: ``Bearer ghp_xxxxxxxx$uperS3cret`` would be judged on its filler alone. The
#: run is pieces: references, each at most 64 characters inside (a ``<…>``, not
#: a ``</…>`` closing tag; ``${…}``; ``{{ … }}``; ``[…]``), ``:`` separators and
#: literals. It stops at a blank, a quote, a backtick, ``, ; ) ] } >``,
#: ``& @ / \ <``, any character outside ASCII (no provider token holds one, and
#: CJK prose has no blanks), a ``?`` that starts ``name=`` and a ``#`` before a
#: lowercase slug that ends the run. A bare prefix with nothing glued
#: (``Bearer github_pat_``) leaves no piece, so it is real. The read stops
#: ``2 * _RUN_BOUND`` characters after the span, and a run of ``_RUN_BOUND`` or
#: more is real. Stated costs, judged as on main: a tail starting ``@ / \ &``,
#: a ``</``, or a ``<`` that closes nothing within 64 characters is not judged;
#: nor is a query value (``?p=<literal>``, as after ``&``), a lowercase slug
#: after ``#`` (``#hunter2``) or a tail outside ASCII (``é<literal>``,
#: ``:пароль123``).
_RUN_BOUND = 256
_RUN_STOP = r"""\s"'`,;)\]}>&@/\\<\x80-\U0010ffff"""
_RUN_PIECE_RE = re.compile(
    r"""(?P<ref><(?!/)(?=[^<>\n]{0,64}>)[^<>\s]*(?:[ \t][^<>\s]+)*>"""
    r"""|\$\{[^}\n]{0,64}\}|\{\{[^}\n]{0,64}\}\}|\[[^\]\s]{0,64}\])"""
    r"""|(?P<sep>:)"""
    rf"""|(?P<lit>[^{_RUN_STOP}:?#$\[{{]++|[$\[{{]"""
    r"""|\?(?![A-Za-z_][A-Za-z0-9_.\[\]-]{0,63}=)"""
    rf"""|\#(?![a-z][a-z0-9-]{{0,63}}(?:[{_RUN_STOP}]|\Z)))"""
)
_RUN_TRAILER = ".:!?*|"


def _run_pieces(text: str, start: int = 0) -> Tuple[List[str], List[str], int]:
    """The run at ``text[start:]``, read at most twice ``_RUN_BOUND`` on: its
    literal pieces (split at each reference and ``:``), its references, and
    where it ends."""
    literals: List[str] = [""]
    references: List[str] = []
    at, limit = start, start + 2 * _RUN_BOUND
    while (piece := _RUN_PIECE_RE.match(text, at, limit)) is not None:
        at = piece.end()
        if piece.lastgroup == "lit":
            literals[-1] += piece.group()
            continue
        if piece.lastgroup == "ref":
            references.append(piece.group())
        literals.append("")
    return literals, references, at


def _token_is_placeholder(portion: str, content: str, start: int) -> bool:
    """Whether a token is a placeholder, read with the run glued after its
    span (#3293): every literal piece is one (the first with the span's own
    ``portion``), every reference is one, and there is at least one of
    either; judged with and without trailing ``_RUN_TRAILER``. A run of
    ``_RUN_BOUND`` characters or more is not read to its end, so it is real."""
    end = _run_pieces(content, start)[2]
    if end - start >= _RUN_BOUND:
        return False
    tail = content[start:end]
    stripped = tail.rstrip(_RUN_TRAILER)
    for head, run in (
        (portion, tail),
        (portion, stripped) if stripped else (portion.rstrip(_RUN_TRAILER), ""),
    ):
        literals, references, _ = _run_pieces(run)
        literals[0] = head + literals[0]
        pieces = [piece for piece in literals if piece] + references
        if pieces and all(_is_placeholder(piece) for piece in pieces):
            return True
    return False


#: The end of a PEM marker line (``-{5}`` rather than five literal dashes: a
#: dash run is the frontmatter grammar's, and lives in one place).
_PEM_MARKER_END_RE = re.compile(r"PRIVATE KEY(?: BLOCK)?-{5}", re.IGNORECASE)
#: Key material: the base64 runs of 16 or more characters, summed (#2012
#: review F4), so a key wrapped at any width, split into spaced groups or
#: written with JSON ``\n`` escapes is counted whole. A real key holds
#: hundreds; the illustrative ``MIIEpAIBAAKCAQEA...`` sums to 16.
_KEY_RUN_RE = re.compile(r"[A-Za-z0-9+/=]{16,}")
_ESCAPED_LINE_BREAK_RE = re.compile(r"\\[nr]")
_KEY_MATERIAL_MIN = 40
#: A markdown blockquote's markers at the start of a line (``> > ``).
_BLOCKQUOTE_RE = re.compile(r"^[ \t]*(?:>[ \t]?)+")
#: What a JWT's last part runs on through: JWT characters, ``<…>``
#: placeholders included, and no ``.`` — the detected span already holds the
#: dotted parts, and a walk over ``.`` read every token of a chain glued by
#: ``<``/``>`` to the end of the text (quadratic, #2012 delta N3). A query
#: string's ``&`` and a JSON ``"`` end it.
_JWT_TAIL_RE = re.compile(r"[A-Za-z0-9_=<>-]*+")
#: A line after a BEGIN marker that is wholly key material: base64 runs of 16
#: or more, JSON ``\n`` escapes and spaces, and nothing else (#2012 delta N2:
#: a path, a hash or a long word on a prose line is not key material).
_KEY_LINE_RE = re.compile(r"[ \t]*+(?:(?:\\[nr]|[A-Za-z0-9+/=]{16,}+)++[ \t]*+)++")
#: What a shape's secret portion may be and still be a placeholder (#2012
#: review F3). Stricter than ``_PLACEHOLDER_VALUE_RE``, which judges a quoted
#: keyed value: a shell variable only as ``$UPPER_NAME`` or an all-letter
#: ``$lower_name`` (``$user:$password@`` is the shell idiom), never
#: ``$SuperSecret``; and of the references only the closed forms
#: (``_CLOSED_REFERENCE_RE``). As there, the ``your-``, ``example`` and
#: ``placeholder`` words hold no digit. So ``$SuperSecret``, ``$uperS3cret``,
#: ``example-Pr0d-pass``, ``:hunter2x`` and ``$(s3cretpw`` are
#: secrets: a real secret can start with ``$`` (#1980). A braced default's
#: operand is judged by the keyed spelling (``_braced_default_holds_literal``),
#: so ``${X:-$SuperSecret}`` is a placeholder here.
_SHAPE_PLACEHOLDER_RE = re.compile(
    r"""^\s*(?:
        <[^>]*>
      | \$\{[^}]*+\}
      | \{\{[^}]*\}\}
      | (?-i:\$[A-Z_][A-Z0-9_]*|\$[a-z_][a-z_]*)
      | your[-_][A-Za-z_-]*
      | change[-_]?me
      | example[A-Za-z_-]*
      | placeholder[A-Za-z_-]*
      | redacted
      | x{3,}(?:\.[xy]{3,})?={0,2}  # SendGrid's two parts; base64 padding
      | todo
      | \.\.\.
      | \*+
    )\s*$""",
    re.IGNORECASE | re.VERBOSE,
)
_CLOSED_REFERENCE_RE = re.compile(r"<[^<>]*>|\$\{[^}]*\}|\{\{[^}]*\}\}|\[[^\]]*\]")
#: How many line numbers one message lists before it says how many more.
_MAX_LINES_LISTED = 10
_URL_SHAPES = {
    p.entity_type: p for p in _SHAPE_PATTERNS if p.entity_type.endswith("_URL")
}
#: A masking regex's userinfo (#3240), ``USER:PASS`` or ``:PASS``. PASS is
#: tokens: ``[^C]`` over 1-4 of ``@:/`` then ``+``/``*``, ``.*``/``.+`` (each
#: optionally lazy), ``\1``-``\9``, or one of them in a group; so no letter or
#: digit outside a backreference. USER is tokens or a plain name. Tokens start
#: with distinct characters and repeats are possessive: linear.
_RX_TOKEN = r"(?:\[\^[@:/]{1,4}\][*+]\??|\.[*+]\??|\\[1-9])"
_RX_TOKENS = rf"(?:{_RX_TOKEN}|\({_RX_TOKEN}\))++"
_MASKING_USERINFO_RE = re.compile(rf"(?:{_RX_TOKENS}|[A-Za-z0-9._-]++)?:{_RX_TOKENS}")
_NOT_BACKREFERENCE_RE = re.compile(r"\\(?![1-9])")
#: A URL's ``://`` in any JSON spelling; one URL's window ends at the next.
_SEPARATOR = r"(?::|(?<!\\)\\+u003[aA])(?:\\*/|\\+u002[fF]){2}"
_SEPARATOR_RE = re.compile(_SEPARATOR)
_WINDOW_END_RE = re.compile(rf"\s|{_SEPARATOR}")
#: A backslash another URL's window may keep past JSON decoding (which takes
#: the JSON escapes) beside a masking regex (#3279): a grep's ``\s \S \d \w
#: \.`` or a backreference. Any other may hide a ``:`` or ``@``, so it blocks.
#: Stated limits: the set stays closed to what a grep beside a masking regex
#: needs, so another BRE or PCRE escape (``\+``, ``\(``, ``\W``) blocks; and a
#: JSON-escaped URL whose path or query percent-encodes a ``:``, ``@`` or ``/``
#: (``group%2Fproj``) blocks; other percent escapes warn.
_UNSAFE_BACKSLASH_RE = re.compile(r"\\(?![sSdw.1-9])")
_PERCENT_DELIMITER_RE = re.compile(r"%(?:3a|40|2f)", re.IGNORECASE)


def _secret_portion(entity_type: str, content: str, span: RedactionSpan) -> str:
    """The part of a detection that is the credential itself.

    A credential URL's userinfo password (between the first ``:`` after
    ``//`` and the last ``@``; empty when there is none), or only its filler
    when it is a provider token's placeholder
    (``_URL_TOKEN_PLACEHOLDER_RE``; a bare prefix, or a prefix before
    anything but filler, is judged whole); the value after an AWS secret
    key's separator; a fixed-prefix token's text after its prefix
    (``_token_is_placeholder`` reads it with the run glued after its span, as
    a bearer or basic credential's and an AWS secret key's value); a JWT's
    first three dot-separated parts, its last part read on through
    ``_JWT_TAIL_RE`` so a ``<signature>`` glued to it is its own (and a
    query string's ``&``, a JSON ``"`` or a trailing ``.xxx`` is not). A
    bearer or basic credential's span is the credential already, as is any
    type this does not know (a pattern added later). Judged as written, its
    JSON escapes decoded: the grammar reads a JSON string's content too
    (#3212).
    """
    text = json_unescaped(content[span.start : span.end])
    if entity_type in ("DATABASE_URL", "CREDENTIAL_URL"):
        userinfo = text.split("//", 1)[-1]
        userinfo = userinfo[: userinfo.rfind("@")]
        password = userinfo.split(":", 1)[1] if ":" in userinfo else ""
        token = _URL_TOKEN_PLACEHOLDER_RE.fullmatch(password)
        return token.group("filler") if token else password
    if entity_type == "AWS_SECRET_KEY":
        return re.split(r"[=:]", text, maxsplit=1)[-1].strip().strip("'\"")
    if entity_type == "JWT_TOKEN":
        end = _JWT_TAIL_RE.match(content, span.end).end()
        return ".".join(content[span.start : end].split(".")[:3])
    prefix = _TOKEN_PREFIX_RE.match(text)
    return text[prefix.end() :] if prefix else text


def _is_placeholder(value: str) -> bool:
    """Whether a shape's secret portion is a placeholder (F3): one of the
    strict spellings, or a closed reference (``<…>``, ``${…}``, ``{{…}}``, a
    ``[…]`` marker) that the sanitizer reads as one, never ``${X:-hunter2}``."""
    stripped = value.strip()
    if _braced_default_holds_literal(stripped):
        return False
    return _SHAPE_PLACEHOLDER_RE.match(value) is not None or (
        _CLOSED_REFERENCE_RE.fullmatch(stripped) is not None and is_reference(stripped)
    )


def _key_material(text: str) -> int:
    """How much base64 ``text`` holds as key material (``_KEY_RUN_RE``)."""
    text = _ESCAPED_LINE_BREAK_RE.sub(" ", text)
    return sum(len(run) for run in _KEY_RUN_RE.findall(text))


def _key_material_after_begin(content: str, position: int) -> int:
    """The key material from ``position`` (the end of a BEGIN marker) on: the
    rest of its line, then each line after it, up to the END line or the first
    line that is not wholly key material (``_KEY_LINE_RE``; #2012 review F9,
    delta N2). A blockquote's ``>`` markers are stripped and a ``#`` comment
    line skipped, so a truncated key quoted in markdown or carrying a comment
    is read past the BEGIN line the sanitizer stops at. A line holding another
    BEGIN marker, commented or not, ends the walk, so a run of markers is read
    once each, not to the end of the text (delta N1). Stops once there is
    enough to decide."""
    total = 0
    first = True
    while True:
        newline = content.find("\n", position)
        line_end = len(content) if newline == -1 else newline
        line = content[position:line_end]
        if not first:
            line = _BLOCKQUOTE_RE.sub("", line, count=1)
            if "-----BEGIN" in line:
                return total
            if line.lstrip().startswith("#"):
                if newline == -1:
                    return total
                position = newline + 1
                continue
        end_marker = line.find("-----END")
        if end_marker != -1:
            line = line[:end_marker]
        if line.strip() and not _KEY_LINE_RE.fullmatch(line):
            return total
        material = _key_material(line)
        if material == 0 and not first:
            return total
        total += material
        if total >= _KEY_MATERIAL_MIN or newline == -1 or end_marker != -1:
            return total
        first = False
        position = newline + 1


def _masks(entity_type: str, content: str, start: int) -> bool:
    """Whether the URL the shape reads raw at ``start`` has a masking regex for
    its userinfo (#3240): main's own reading, not what the view glued on."""
    first = _URL_SHAPES[entity_type].regex.match(content, start)
    userinfo = (first.group() if first else "").split("//", 1)[-1]
    return _MASKING_USERINFO_RE.fullmatch(userinfo[: userinfo.rfind("@")]) is not None


def _window_is_real(window: str) -> bool:
    """Whether a URL read raw past its ``//`` under a stand-in scheme holds one."""
    if ":" not in window[: max(window.rfind("@"), 0)]:
        return False  # no password before its last ``@``: none to hold
    window = "postgres://" + window
    for p in _URL_SHAPES.values():
        for m in p.regex.finditer(window):
            if _masks(p.entity_type, window, m.start()):
                continue
            span = RedactionSpan(m.start(), m.end(), p.entity_type)
            portion = _secret_portion(p.entity_type, window, span)
            if portion and not _is_placeholder(portion):
                return True
    return False


def _url_windows(content: str, start: int, end: int) -> Iterator[Tuple[str, str]]:
    """Each ``://`` in ``content[start:end]`` and the URL window after it."""
    for here in _SEPARATOR_RE.finditer(content, start, end):
        stop = _WINDOW_END_RE.search(content, here.end())
        # Up to the next ``://``'s colon: an empty host (``@://``) ends a URL.
        cut = stop.start() + (stop.group()[0] == ":") if stop else None
        yield here.group(), content[here.end() : cut]


@functools.lru_cache(maxsize=1)
def _holds_a_real_url(content: str) -> bool:
    """Whether a URL window of ``content`` may hold a credential: a masking
    regex may be all ``main`` blocked it by, as a glued scheme (``-https:``)
    hides it (#3240). A window written with a backslash is read JSON-decoded,
    and blocks if that keeps a backslash outside the benign set or a
    percent-encoded ``:``, ``@`` or ``/`` (#3279)."""
    for separator, window in _url_windows(content, 0, len(content)):
        if _window_is_real(window):
            return True
        if "\\" in separator or "\\" in window:
            decoded = json_unescaped(window)
            if (
                _window_is_real(decoded)
                or _UNSAFE_BACKSLASH_RE.search(decoded)
                or _PERCENT_DELIMITER_RE.search(decoded)
            ):
                return True
    return False


def _escapes_its_url(content: str, span: RedactionSpan) -> bool:
    """Whether a URL window of this detection, not of another line (#3279),
    holds a backslash but a backreference, or a separator spelled with one."""
    return any(
        "\\" in separator or _NOT_BACKREFERENCE_RE.search(window)
        for separator, window in _url_windows(content, span.start, span.end)
    )


def _shape_is_real(entity_type: str, content: str, span: RedactionSpan) -> bool:
    """Whether a shape detection holds a credential, not a placeholder."""
    if entity_type in _URL_SHAPES:
        portion = _secret_portion(entity_type, content, span)
        if not portion or _is_placeholder(portion):
            return False
        return (
            not _masks(entity_type, content, span.start)
            or _escapes_its_url(content, span)
            or _holds_a_real_url(content)
        )
    if entity_type == "PRIVATE_KEY":
        # Key material between the BEGIN line and the END line (or the end of
        # the span), and on the lines a truncated key runs on through (F9): a
        # BEGIN line alone, ``...`` or ``<base64 key material>`` is
        # documentation.
        text = content[span.start : span.end]
        begin = _PEM_MARKER_END_RE.search(text)
        body_start = begin.end() if begin else 0
        body_end = text.find("-----END", body_start)
        body = text[body_start : body_end if body_end != -1 else len(text)]
        if _key_material(body) >= _KEY_MATERIAL_MIN:
            return True
        return (
            begin is not None
            and _key_material_after_begin(content, span.start + begin.end())
            >= _KEY_MATERIAL_MIN
        )
    portion = _secret_portion(entity_type, content, span)
    if entity_type == "JWT_TOKEN":
        # A ``<payload>``/``<signature>`` part is an illustration.
        return not any(_is_placeholder(part) for part in portion.split(".") if part)
    return not _token_is_placeholder(portion, content, span.end)


def _shape_findings(content: str) -> Dict[Tuple[str, bool], Set[int]]:
    """``{(entity_type, real): {line numbers}}`` for every shape detection.

    The shapes together give the spans the sanitizer would redact, merged, as
    its own rounds find them (a token glued to another once that one is
    masked). Each shape on its own gives the detections inside them, each
    judged by its own type: a URL's placeholder password does not excuse an
    AWS key id written as its user. A merged span is reported once, under its
    own type, unless that detection is a placeholder and another inside it is
    real: then under the real one's type, on the real one's line.
    """
    with decoding_kept():
        return _shape_findings_read(content)


def _shape_findings_read(content: str) -> Dict[Tuple[str, bool], Set[int]]:
    merged = find_redaction_spans(content, _SHAPE_PATTERNS)
    if not merged:
        # Nothing for any shape alone either: a shape's own spans all grow
        # from a first-round match, and the set's first round holds it too.
        # So a clean body costs one pass, not one per shape.
        return {}
    ends = [span.end for span in merged]
    members: List[List[Tuple[str, RedactionSpan]]] = [[] for _ in merged]
    loose: List[Tuple[str, RedactionSpan]] = []
    for single in _EACH_SHAPE:
        for span in find_redaction_spans(content, single):
            index = bisect.bisect_right(ends, span.start)
            if index < len(merged) and merged[index].start < span.end:
                members[index].append((single[0].entity_type, span))
            else:  # a shape's own masked rounds found one the set's did not
                loose.append((single[0].entity_type, span))
    newlines = [m.start() for m in re.finditer("\n", content)]
    findings: Dict[Tuple[str, bool], Set[int]] = {}

    def record(entity_type: str, real: bool, start: int) -> None:
        line = bisect.bisect_left(newlines, start) + 1
        findings.setdefault((entity_type, real), set()).add(line)

    for head, inside in zip(merged, members):
        real_at: Dict[str, int] = {}
        judged = set()
        for entity_type, span in inside:
            judged.add(entity_type)
            if _shape_is_real(entity_type, content, span):
                real_at[entity_type] = min(
                    real_at.get(entity_type, span.start), span.start
                )
        if head.entity_type not in judged and _shape_is_real(
            head.entity_type, content, head
        ):
            real_at[head.entity_type] = head.start
        if head.entity_type in real_at:
            record(head.entity_type, True, head.start)
        elif real_at:
            for entity_type, start in real_at.items():
                record(entity_type, True, start)
        else:
            record(head.entity_type, False, head.start)
    for entity_type, span in loose:
        record(entity_type, _shape_is_real(entity_type, content, span), span.start)
    return findings


def _line_list(lines: Iterable[int]) -> str:
    """``line 4`` / ``lines 4, 9 and 12`` / ``lines 1, 2, … and 40 more``."""
    ordered = sorted(lines)
    if len(ordered) == 1:
        return f"line {ordered[0]}"
    shown = [str(n) for n in ordered[:_MAX_LINES_LISTED]]
    more = len(ordered) - len(shown)
    if more:
        return f"lines {', '.join(shown)} and {more} more"
    return f"lines {', '.join(shown[:-1])} and {shown[-1]}"


# --- Bounded frontmatter refusals (#2690) --------------------------------------
#
# A refusal names an invalid frontmatter value, never the whole of it, and names
# each distinct value once: a YAML alias repeats one value at the cost of a few
# characters, so a refusal sized by the items or by the value grows past the
# document it answers. A value is rendered only for the sentence that shows it.

#: How many distinct invalid values one field names before it counts the rest.
_MAX_VALUES_NAMED = 10
#: How many characters of one invalid value a refusal shows: a value whose whole
#: rendering is longer shows its first 38 and last 39 characters around "...".
_MAX_VALUE_CHARS = 80
_HEAD_CHARS, _TAIL_CHARS = 38, 39
#: Every int of at most 80 decimal digits has at most 266 bits (10**80 - 1 has
#: 266), and every int of more than 266 bits has at least 81. So past this many
#: bits an int is shown by its size and never rendered; a 266-bit int of 81
#: digits renders as head and tail. ``str`` of one past about 14,000 bits raises
#: ``ValueError``.
_MAX_INT_BITS = 266


def _leaf_chunk(x: Any, rev: bool) -> str:
    """``repr(x)`` of a non-container, or its head (``rev``: its tail) for a long
    str or bytes, which is never rendered whole."""
    if isinstance(x, (str, bytes)):
        if len(x) <= _MAX_VALUE_CHARS + 1:
            return repr(x)
        # repr's own quote rule, applied to the whole value, not to the slice.
        sq, dq = ("'", '"') if isinstance(x, str) else (b"'", b'"')
        quote = '"' if sq in x and dq not in x else "'"
        piece = repr(x[-_TAIL_CHARS:] if rev else x[: _MAX_VALUE_CHARS + 1])
        inner = piece[piece.index(piece[-1]) + 1 : -1]
        if quote == "'" and piece[-1] == '"':
            inner = inner.replace("'", "\\'")
        prefix = "b" if isinstance(x, bytes) else ""
        return inner + quote if rev else prefix + quote + inner
    if (
        isinstance(x, int)
        and not isinstance(x, bool)
        and x.bit_length() > _MAX_INT_BITS
    ):
        return f"<int of {x.bit_length()} bits>"
    return repr(x)


def _emit(x: Any, path: Set[int], rev: bool) -> Iterator[str]:
    """``repr(x)`` in chunks, front to back (``rev``: back to front), lazily: a
    reader that stops early renders only what it read. A container already on
    ``path`` renders as ``repr`` renders a recursive one."""
    if not isinstance(x, (list, tuple, dict, set)):
        yield _leaf_chunk(x, rev)
        return
    if isinstance(x, list):
        opener, closer = "[", "]"
    elif isinstance(x, tuple):
        opener, closer = "(", ")"
    else:
        opener, closer = "{", "}"
    if id(x) in path:
        yield opener + "..." + closer
        return
    if not x:
        yield "set()" if isinstance(x, set) else opener + closer
        return
    path.add(id(x))
    items: Iterable[Any] = x.items() if isinstance(x, dict) else x
    if rev:
        items = reversed(list(items) if isinstance(x, set) else items)
    yield closer if rev else opener
    if rev and isinstance(x, tuple) and len(x) == 1:
        yield ","
    for n, item in enumerate(items):
        if n:
            yield ", "
        if isinstance(x, dict):
            first, second = (item[1], item[0]) if rev else item
            yield from _emit(first, path, rev)
            yield ": "
            yield from _emit(second, path, rev)
        else:
            yield from _emit(item, path, rev)
    if not rev and isinstance(x, tuple) and len(x) == 1:
        yield ","
    yield opener if rev else closer
    path.discard(id(x))


def _read(chunks: Iterator[str], enough: int) -> List[str]:
    read: List[str] = []
    size = 0
    for chunk in chunks:
        read.append(chunk)
        size += len(chunk)
        if size >= enough:
            break
    return read


def _shown(value: Any, as_repr: bool = False) -> str:
    """``value`` as a refusal renders it, ``str`` (``as_repr``: ``repr``), exactly
    when that is at most 80 characters, and otherwise its first 38 and last 39
    characters around "...". Only a bounded head and tail are rendered."""
    if not as_repr and isinstance(value, (str, date)):
        text = value if isinstance(value, str) else str(value)
        if len(text) <= _MAX_VALUE_CHARS:
            return text
        return text[:_HEAD_CHARS] + "..." + text[-_TAIL_CHARS:]
    # str() of every other value YAML gives equals its repr().
    head = "".join(_read(_emit(value, set(), False), _MAX_VALUE_CHARS + 1))
    if len(head) <= _MAX_VALUE_CHARS:
        return head
    tail = "".join(reversed(_read(_emit(value, set(), True), _TAIL_CHARS)))
    return head[:_HEAD_CHARS] + "..." + tail[-_TAIL_CHARS:]


def _capped_refusals(
    items: Iterable[Any],
    refusal: Callable[[Any], Optional[Tuple[str, str, bool]]],
    more: str,
) -> List[str]:
    """One refusal per distinct invalid item, in item order, at most ten, then
    ``more`` formatted with the count of the other distinct invalid items.

    ``refusal`` checks an item without rendering it: ``None`` when it is valid,
    else the sentence around the value and whether the value shows by ``repr``.
    Only an invalid item is keyed, a str by its value and anything else by its
    identity (a YAML alias repeats one object), and only a new one is rendered.
    A str already refused is skipped before ``refusal`` scans it again.
    """
    refused: List[str] = []
    seen: Set[Any] = set()
    for item in items:
        if isinstance(item, str) and item in seen:
            continue
        found = refusal(item)
        if found is None:
            continue
        key = item if isinstance(item, str) else (id(item),)
        if key in seen:
            continue
        seen.add(key)
        if len(seen) <= _MAX_VALUES_NAMED:
            before, after, as_repr = found
            refused.append(before + _shown(item, as_repr) + after)
    if len(seen) > _MAX_VALUES_NAMED:
        refused.append(more.format(len(seen) - _MAX_VALUES_NAMED))
    return refused


def _symptom_class_refusal(item: Any) -> Optional[Tuple[str, str, bool]]:
    if not isinstance(item, str):
        return "symptom_class items must be strings: ", "", True
    if not re.match(r"^[a-z0-9_-]+$", item):
        return "symptom_class must be lowercase with hyphens/underscores: ", "", False
    if item not in vocabulary(SymptomClass):
        return (
            "Invalid symptom_class '",
            f"'. Must be one of the controlled vocabulary "
            f"({render_vocabulary(SymptomClass)}), or move it to `tags` if it is a "
            f"long-tail symptom.",
            False,
        )
    return None


def _tag_refusal(tag: Any) -> Optional[Tuple[str, str, bool]]:
    if isinstance(tag, str) and not re.match(r"^[a-z0-9-]+$", tag):
        return "Tag must be lowercase alphanumeric with hyphens: ", "", False
    return None


def _rm_target_is_catastrophic(target: str) -> bool:
    """True for the filesystem root, a whole top-level dir, home, or a var — NOT a
    scoped deeper path like /var/lib/app/* (legitimate cleanup)."""
    target = target.strip()
    if target in ("~", "/", "/*", "//"):
        return True
    if re.fullmatch(r"\$\{?\w+\}?", target):  # $HOME, ${HOME}
        return True
    return bool(re.fullmatch(r"/+([\w.-]+)?/?\*?", target))  # /, /etc, /etc/, /etc/*


# --- Cause-Statement invariants (the symptom-level match surface; #545) -------
#
# Post-#545 the cause Statement (not the per-rung Indicators) is the load-bearing
# match surface, matched holistically per cause. Two authoring invariants follow.
# Bias is hard toward WARN: a mis-authored Statement only degrades the matcher to
# abstention (verdict 'multiple') or a capped-0.5 CANDIDATE prior that can't
# conclude without real evidence (M5 + never-VALIDATED) — it cannot cause an
# incorrect conclusion. So a false BLOCK is the only real harm; we block ONLY
# unambiguous mechanical tells (verified never to fire on the 91 shipped runbooks)
# and warn on the rest. True "is this symptom-level prose" judgment is the
# build-time generator's job (a separate LLM rule), not this lexical gate.
#
# The block below (constants + helpers + check_cause_statement_invariants) is
# mirrored BYTE-IDENTICAL in the other repo (faultmaven runbook_validator.py
# <-> kb_toolkit/core/validator.py) — the repos can't import each other. The
# identical behavioral test cases in each repo's suite are the drift backstop;
# keep both the code and those cases in sync. Both PRs of a change paste the
# block diff (FaultMaven/faultmaven#2661), which must be empty.

_STEP_MARKER_RE = re.compile(r"\[step\s*\d+\]", re.IGNORECASE)
_SIBLING_NEAR_DUP_JACCARD = 0.6
# Near-duplicate pairs named one warning each; the rest are counted in one line.
_NEAR_DUP_PAIRS_NAMED = 20


def _norm_statement(s: str) -> str:
    # Same word sequence, ignoring case / punctuation / whitespace — so two
    # Statements that differ only by a trailing period count as identical, and an
    # all-punctuation Statement normalizes to "" (skipped, never a false dup).
    return " ".join(re.findall(r"[a-z0-9]+", s.lower()))


def _statement_jaccard(a: str, b: str) -> float:
    ta = set(re.findall(r"[a-z0-9]+", a.lower()))
    tb = set(re.findall(r"[a-z0-9]+", b.lower()))
    union = ta | tb
    return len(ta & tb) / len(union) if union else 0.0


def check_cause_statement_invariants(
    statements: List[tuple],
) -> tuple[List[str], List[str]]:
    """Invariants on NON-FALLBACK cause Statements (the match surface).

    Args:
        statements: list of ``(cause_letter, statement)`` for non-fallback causes.

    Returns ``(errors, warnings)``:
      (i)  BLOCK a Statement carrying an operator-step marker (``[Step N]``) — an
           Indicator leaking into the symptom-level match surface.
      (ii) BLOCK exact-duplicate sibling Statements (one error per duplicate set);
           WARN on near-duplicates (lexical Jaccard >= 0.6) — sibling causes must
           be mutually discriminative (MECE) or holistic matching returns
           'multiple' and the matcher abstains. Pairs are taken over the first
           Statement with words of each letter; the first 20 are named, one
           warning each, and one more warning counts the rest.
    """
    errors: List[str] = []
    warnings: List[str] = []
    for letter, stmt in statements:
        if _STEP_MARKER_RE.search(stmt or ""):
            errors.append(
                f"Cause {letter}: Statement contains an operator-step marker "
                f"([Step N]). The Statement is the symptom-level match surface — "
                f"describe the observable condition; keep step references in Indicators."
            )
    # Exact duplicates: group by normalized form, one error per duplicate set (not
    # C(n,2) messages). Statements with no alphanumeric content normalize to "" and
    # are skipped so they can't collide as spurious duplicates.
    norms = [(letter, _norm_statement(stmt)) for letter, stmt in statements]
    groups: Dict[str, List[str]] = {}
    for letter, norm in norms:
        if norm:
            groups.setdefault(norm, []).append(letter)
    for letters in groups.values():
        if len(letters) > 1:
            errors.append(
                f"Causes {', '.join(letters)} have identical Statements; sibling "
                f"causes must be mutually discriminative (MECE) or the matcher abstains."
            )
    # Near-duplicates (high lexical overlap but not identical): pairwise warn,
    # over the first Statement with words of each cause letter, so at most 26
    # whatever a document repeats; a reused letter is refused on its own
    # (FaultMaven/faultmaven#2661).
    firsts: List[int] = []
    seen_letters: Set[str] = set()
    for i, (letter, norm) in enumerate(norms):
        if norm and letter not in seen_letters:
            seen_letters.add(letter)
            firsts.append(i)
    near = 0
    for n, i in enumerate(firsts):
        li, si = statements[i]
        for j in firsts[n + 1 :]:
            lj, sj = statements[j]
            if norms[i][1] == norms[j][1]:
                continue
            if _statement_jaccard(si, sj) >= _SIBLING_NEAR_DUP_JACCARD:
                near += 1
                if near <= _NEAR_DUP_PAIRS_NAMED:
                    warnings.append(
                        f"Causes {li} and {lj} have near-duplicate Statements "
                        f"(lexical overlap >= {_SIBLING_NEAR_DUP_JACCARD:.0%}); make "
                        f"them discriminative or holistic matching may return "
                        f"'multiple'."
                    )
    if near > _NEAR_DUP_PAIRS_NAMED:
        more = near - _NEAR_DUP_PAIRS_NAMED
        warnings.append(
            f"And {more} more {'pair' if more == 1 else 'pairs'} of causes have "
            f"near-duplicate Statements."
        )
    return errors, warnings


def find_security_hazards(content: str) -> tuple[list[str], list[str]]:
    """Return (blocking_errors, non_blocking_warnings) for security hazards.

    Hardcoded credentials and destructive commands are errors; a secret whose
    value is wholly a placeholder/template-var, or built only of references
    (``_value_is_placeholder``), is a warning. One message per
    pattern (deduped), so N identical matches don't produce N messages.

    A shape-detected secret (``_SHAPE_PATTERNS``, #2012) is one message per
    type, naming its line numbers and never its text, and an error only when
    its secret portion is not a placeholder. The errors are exactly what
    :func:`enforce_runbook_security` refuses. Every error ends with what to do
    about it (#2391); a warning names nothing to do.
    """
    errors: List[str] = []
    warnings: List[str] = []

    findings = _shape_findings(content)
    for (entity_type, real), lines in sorted(
        findings.items(), key=lambda item: (min(item[1]), item[0][0])
    ):
        name, placeholder = _SHAPE_NAMES.get(
            entity_type, (f"a {entity_type} secret", f"<{entity_type}>")
        )
        where = f"{name} on {_line_list(lines)} ({entity_type})"
        if real:
            errors.append(
                f"Security: hardcoded credential: {where}. Replace it with a "
                f"placeholder such as {placeholder}, and rotate the credential."
            )
        else:
            warnings.append(
                f"Security: {where} is a placeholder or holds no credential "
                f"(not blocking)"
            )

    for rx, message in _SECRET_PATTERNS:
        values = [m.group(1) for m in rx.finditer(content)]
        if not values:
            continue
        if any(not _value_is_placeholder(v) for v in values):
            errors.append(
                f"Security: {message} (hardcoded credential). {_CREDENTIAL_REMEDY}"
            )
        else:
            warnings.append(f"Security: {message} (placeholder — not blocking)")

    for seg in _RM_SEGMENT_RE.finditer(content):
        args = seg.group(1)
        flags = " " + " ".join(re.findall(r"(?<!\S)-{1,2}[A-Za-z][A-Za-z-]*", args))
        recursive = re.search(r"-[A-Za-z]*r|--recursive", flags, re.IGNORECASE)
        force = re.search(r"-[A-Za-z]*f|--force", flags, re.IGNORECASE)
        if not (recursive and force):
            continue
        positionals = [t for t in args.split() if not t.startswith("-")]
        if positionals and _rm_target_is_catastrophic(positionals[0]):
            errors.append(
                "Security: Dangerous command: recursive force-remove of a "
                f"root/top-level/home path (rm -rf). {_DESTRUCTIVE_REMEDY}"
            )
            break

    if _FORK_BOMB_RE.search(content):
        errors.append(f"Security: Dangerous: fork bomb. {_DESTRUCTIVE_REMEDY}")
    if _DD_DEVICE_RE.search(content):
        errors.append(
            "Security: Potentially destructive: dd writing to a block device. "
            f"{_DESTRUCTIVE_REMEDY}"
        )

    return errors, warnings


# =============================================================================
# Validation Constants (aligned with KB Toolkit config defaults)
# =============================================================================

REQUIRED_METADATA = [
    "id",
    "title",
    "domain",
    "service",
    "symptom_class",
    "severity",
    "scope",
    "version",
    "last_updated",
    "verified_by",
    "status",
]

REQUIRED_SECTIONS = [
    "Symptom Recognition",
    "Applicability",
    "Diagnostic Steps",
    "Causes",
    "Prevention",
    "Sources",
]

# The closed frontmatter vocabularies (domain, symptom_class, severity, scope,
# difficulty, status) are NOT defined here: they are the enums in
# ``faultmaven.modules.knowledge.taxonomy``, the one copy in code of
# runbook-content-architecture.md §Taxonomy Schema. This gate checks against
# them, so a value it passes is one every other reader — the ORM CHECKs, the
# reranker, the published request schema — also accepts (#1886).

MAX_TITLE_LENGTH = 100
MIN_CONTENT_LENGTH = 500

#: Caps on the markdown-link matcher below. Named, not inline in the regex, so
#: the guard that pins them can import them instead of scraping the source.
#:
#: ‼ The URL cap bounds the portion AFTER the scheme -- the pattern spells
#: `https?://` literally and applies the cap to what follows -- so a matched
#: URL is up to `MAX_LINK_URL_AFTER_SCHEME_CHARS` plus the scheme. Naming it
#: for the whole URL cost a test its boundary: `2048 - len("https://")` looks
#: like the edge and is 8 characters inside it.
MAX_LINK_TEXT_CHARS = 500
MAX_LINK_URL_AFTER_SCHEME_CHARS = 2048

#: External-reference detector, used only to decide whether a runbook cites
#: anything (`_validate_quality`). It runs on CALLER-SUPPLIED content up to
#: MAX_UPLOAD_SIZE_MB (default 10), synchronously inside an async handler, so
#: its cost is an availability property, not a nicety (py/polynomial-redos,
#: #1405).
#:
#: ‼ Two things about the spelling, both measured on `"[" * n`, the worst shape:
#:
#: * The character classes are EXACTLY the unbounded original's -- `[^\]]` and
#:   `[^\)]`. Narrowing them to exclude newline and whitespace looked right
#:   (link text does not span lines, URLs contain no whitespace) and was wrong
#:   twice over: it made the hostile payload slower, and it silently stopped
#:   matching titled links `[text](url "Title")`, a standard CommonMark form,
#:   because the title sits inside the parens behind a space.
#: * The POSSESSIVE quantifiers (`{1,n}+`, Python 3.11+) are what removes the
#:   backtracking. Once a scan has consumed its run it never gives characters
#:   back, so a `[` with no closing `)` after it fails at once instead of
#:   retrying every length. A plain `{1,n}` cap bounds each attempt but still
#:   makes n of them.
#:
#: 192 KB of `"["`:  unbounded 257s · plain cap 1.55s · possessive 0.054s.
#: All three match the same links in real content; only this one is affordable.
#:
#: Which quantifier carries the weight is asymmetric, and the mutation control
#: is what established it rather than the reasoning above: dropping `+` from
#: the TEXT cap puts 192 KB of brackets back over the one-second budget, while
#: dropping it from the URL cap leaves the pattern linear and costs about 3x a
#: constant factor. The URL one stays because it is free and the asymmetry is a
#: property of the payloads reached today, not of the grammar — but there is
#: deliberately no test asserting it, because inventing a guard for something
#: measured not to be a risk is how a suite fills with tests that pass for the
#: wrong reason.
EXTERNAL_LINK_RE = re.compile(
    rf"\[([^\]]{{1,{MAX_LINK_TEXT_CHARS}}}+)\]\(https?://[^\)]{{1,{MAX_LINK_URL_AFTER_SCHEME_CHARS}}}+\)"
)
MAX_TAG_COUNT = 10
# Hard limit on a Cause **Statement** (the match surface). Mirrors the kb-toolkit
# generator/validator (``config.validation.cause_statement_max_chars``) and the
# Template Compliance Rules (runbook-content-architecture.md §3, rule 5). Kept a
# local literal here — it is a scalar limit, NOT part of the cross-repo authoring
# VOCABULARY guarded by ``cause_grammar``/``check_vocab_cross_repo.py``.
MAX_CAUSE_STATEMENT_LENGTH = 300
# Hard limit on a single Chain **rung** statement. Mirrors the kb-toolkit
# validator (``config.validation.rung_statement_max_chars``). A local scalar
# literal, like the Statement limit above — not part of the cross-repo VOCABULARY.
MAX_CHAIN_RUNG_LENGTH = 300


# =============================================================================
# Cause-block parsing — anchored on the SHARED grammar (``runbook_grammar``)
#
# The section scope (``CAUSES_SECTION_RE``), the ``### Cause X:`` heading
# (``CAUSE_HEADING_RE``), and the sub-field split (``parse_cause_subfields``) are
# the EXACT ones the upstream pack builder use. So a draft the gate
# passes is one the toolkit parser can parse into the same per-Cause
# records — the gate can no longer accept a Cause shape the toolkit parser silently
# drops (a stricter heading, a stray-bold-truncated Statement, an out-of-section
# heading that the gate counts but the parser does not).
# =============================================================================

# A near-miss cause heading — anything that reads like a Cause heading but is not
# the strict ``### Cause X: <name>`` form. Used to flag (not silently drop) an
# ``#### Cause`` / ``### Cause AA`` / ``### Cause A :`` an author likely intended
# as a Cause. Deliberately loose; ``Cause\b`` will NOT match the ``## Causes``
# section header itself ("Causes" has no word boundary after "Cause").
_LOOSE_CAUSE_HEADING_RE = re.compile(r"^[ \t]*#{2,}[ \t]*Cause\b.*$", re.MULTILINE)

# Fenced code block (```...```), stripped before the loose malformed-heading scan
# so an illustrative heading inside a command example is not a false near-miss.
_CODE_FENCE_RE = re.compile(r"```.*?```", re.DOTALL)

# Sub-field boundary set — the schema's required + optional labels, identical to
# the toolkit's, so a Statement the gate length-checks is byte-for-byte the one
# the pack builder parses.
_CAUSE_SUBFIELDS: List[str] = list(REQUIRED_CAUSE_SUBFIELDS) + list(
    OPTIONAL_CAUSE_SUBFIELDS
)


def _causes_section_body(content: str) -> str:
    """Comment-MASKED body of the ``## Causes`` H2 section, or "".

    Uses the shared ``causes_section`` so the gate scopes causes to exactly the
    span the toolkit parser does: a ``### Cause``-style heading in ANOTHER section stays
    out of cause validation, and the LAST cause's block cannot bleed into
    ``## Prevention`` / ``## Sources`` (which would let a whole-body sub-field scan
    find a required label in a trailing section and mask a genuinely-missing one).

    Masked, and the section itself located in the masked document (#1241): a
    comment opening BEFORE the ``## Causes`` heading otherwise leaves the whole
    section live, which measured as a full gate bypass.
    """
    return causes_section(content)[1]


def _section_body(content: str, heading: str) -> Optional[str]:
    """Body of an arbitrary ``## <heading>`` H2 section (up to the next H2 or EOF),
    or ``None`` if the section is absent. Used to resolve ``[Step N]`` references
    against ``## Diagnostic Steps``."""
    m = re.search(
        rf"^##\s+{re.escape(heading)}\s*\n(.*?)(?=^##\s+|\Z)",
        content,
        re.MULTILINE | re.DOTALL,
    )
    return m.group(1) if m else None


def _cause_fields(body: str) -> Dict[str, str]:
    """Parse one Cause block's ``**Field:**`` sub-fields with the shared parser.

    Returns ``{label: value}`` for every label PRESENT in the block (value stripped;
    ``""`` when present-but-empty). A missing label is simply absent from the dict —
    so the caller keeps the message-oriented MISSING-vs-EMPTY distinction while the
    field boundaries match the toolkit parser exactly (splitting only on the four schema
    labels, so a stray ``**Note:**`` no longer truncates a Statement before the
    length gate)."""
    return parse_cause_subfields(body, _CAUSE_SUBFIELDS)


def _iter_cause_blocks(content: str, include_heading: bool = False):
    """Yield ``(letter, name, text)`` for each strict ``### Cause X:`` block, from
    the SHARED walk (``runbook_grammar.iter_cause_blocks``) the toolkit parser uses —
    so the gate can never accept a Cause shape the toolkit parser silently drops.

    By default ``text`` is the comment-MASKED post-heading BODY (what the
    sub-field parser consumes); with ``include_heading=True`` it is the RAW span
    ``ContentChunker`` sees — the heading line THROUGH the block terminus,
    comments included — so a length measured on it matches the chunker's
    per-section length. A heading that is not the strict form (``#### Cause``,
    ``### Cause AA``, ``### Cause A :``) is NOT yielded here — the toolkit parser drops
    it too; it is surfaced separately by ``_flag_malformed_cause_headings``."""
    for cause in iter_cause_blocks(content):
        yield (
            cause.letter,
            cause.name,
            cause.raw_block if include_heading else cause.body,
        )


def _cause_is_fallback(fields: Dict[str, str]) -> bool:
    """The fallback Cause is the one whose **Indicators** carry ``[Default]`` — the
    SAME key the toolkit parser uses to set ``is_fallback_cause`` (``[Default]`` only,
    NOT the letter Z). Keying on ``[Default]`` alone is what lets the validator
    catch a ``### Cause Z:`` that OMITS ``[Default]`` (which the toolkit parser would seed
    as a real candidate root, not a fallback)."""
    return FALLBACK_INDICATOR_TOKEN in fields.get("Indicators", "")


# =============================================================================
# Runbook Validator
# =============================================================================


class RunbookValidator:
    """Validates runbook markdown files against quality standards."""

    def validate_file(self, file_path: Path) -> ValidationResult:
        """Validate a runbook file on disk."""
        try:
            content = file_path.read_text(encoding="utf-8")
        except Exception as e:
            return ValidationResult(passed=False, errors=[f"Failed to read file: {e}"])

        return self.validate_content(content)

    def validate_content(self, content: str) -> ValidationResult:
        """Validate runbook markdown content.

        Line endings are normalised FIRST (#1403). Every structural check below
        is ``^...$`` under ``re.MULTILINE``, and ``$`` does not reach across the
        ``\\r`` of a CRLF line ending, so a Windows-authored runbook reported all
        six required sections missing while carrying every one of them.

        Normalised here and not only at the request boundaries because most of
        this method's call sites never pass through one. The boundaries own what
        gets STORED; this owns what the gate SEES, and the two are different
        contracts.
        """
        content = normalize_line_endings(content)
        errors: List[str] = []
        warnings: List[str] = []

        # Security first (#3016, ruling (a)): a refusal whose message is cut
        # still names the credential to replace and rotate.
        self._validate_security(content, errors, warnings)

        # Gate 1: YAML frontmatter metadata
        try:
            metadata = self._extract_metadata(content)
        except FrontmatterRefused as refused:
            errors.append(str(refused))
        else:
            if metadata is None:
                errors.append("No YAML frontmatter found")
            else:
                self._validate_metadata(metadata, errors, warnings)

        # Gate 2: Structural linting
        self._validate_structure(content, errors, warnings)

        # Gate 2a: per-Cause required sub-fields + Statement length (per-cause
        # ERROR — parity with the kb-toolkit generator/validator)
        self._validate_cause_subfields(content, errors, warnings)

        # Gate 2b: per-Cause Statement invariants (the match surface; #545)
        self._validate_cause_statements(content, errors, warnings)

        # Gate 2c: per-Cause graph shape (heading form, duplicate/reserved letters,
        # exactly-one fallback, parseable Chain, quadrant-tagged Interventions,
        # token-anchored Indicators) — ERROR parity with the kb-toolkit validator so
        # a passing draft parses into the same per-Cause records the toolkit emits.
        self._validate_cause_graph(content, errors, warnings)

        # Gate 2d: per-Cause retrieval-chunk guard (bounds/boundary imported FROM
        # the chunker) — no ### Cause block is CUT by ContentChunker (oversize
        # line-split, embedded heading-boundary line) or whole-MERGED with a
        # neighboring Cause (undersize).
        self._validate_cause_chunk_boundaries(content, errors, warnings)

        # Content quality checks
        self._validate_quality(content, warnings)

        return ValidationResult(
            passed=len(errors) == 0, errors=errors, warnings=warnings
        )

    def _extract_metadata(self, content: str) -> Optional[Dict[str, Any]]:
        match = match_frontmatter(content)
        if not match:
            return None
        try:
            loaded = load_frontmatter_yaml(match.group(1))
        except (MemoryError, FrontmatterRefused):
            # The memory limit's own end (exit 3, the 422 ruled 2026-11-15),
            # never a verdict about the frontmatter; an anchor, alias or nesting
            # past the bound has its own refusal (#2674).
            raise
        except Exception:
            # Unparseable frontmatter, whatever PyYAML raised, as
            # ``parse_frontmatter`` treats it: a syntax error (nesting deep
            # enough to exhaust PyYAML's recursion, #2838, is refused by depth
            # first since #2674), or a constructor's own
            # error on a scalar it resolved (``last_updated: 2026-11-31`` is a
            # timestamp with no such day, ``x: !!bool abc`` a bool with no
            # such value).
            return None
        # None distinguishes "no frontmatter" from "empty frontmatter" here, so
        # this cannot just call parse_frontmatter. A non-mapping body is still
        # refused rather than returned: `_validate_metadata` subscripts it.
        return loaded if isinstance(loaded, dict) else None

    def _validate_metadata(
        self, metadata: Dict[str, Any], errors: List[str], warnings: List[str]
    ) -> None:
        # Required fields
        for field in REQUIRED_METADATA:
            if field not in metadata:
                errors.append(f"Missing required metadata field: {field}")
            elif metadata[field] is None or (
                isinstance(metadata[field], str) and not metadata[field].strip()
            ):
                # verified_by is allowed to be empty for drafts
                if field == "verified_by":
                    continue
                errors.append(f"Empty required metadata field: {field}")

        # ID format
        if "id" in metadata and isinstance(metadata["id"], str):
            if not re.match(r"^[a-z0-9]+(-[a-z0-9]+)*$", metadata["id"]):
                errors.append(
                    f"ID must be kebab-case (lowercase, hyphen-separated): {metadata['id']}"
                )

        # Title length
        if "title" in metadata and isinstance(metadata["title"], str):
            if len(metadata["title"]) > MAX_TITLE_LENGTH:
                errors.append(
                    f"Title exceeds maximum length ({len(metadata['title'])} > {MAX_TITLE_LENGTH})"
                )
            if len(metadata["title"]) < 10:
                warnings.append("Title is very short (< 10 characters)")

        # Closed scalar vocabularies. Matched EXACTLY, not case-folded: the
        # value is stored as written (``conversion_drafts.severity``, the
        # vector-store metadata the reranker reads), and those readers match
        # it exactly, so a gate that passed ``High`` passed a runbook verify
        # could not store (#1886). ``difficulty`` is optional and checked
        # only when present. A non-string (``severity: 3``) is refused too:
        # it used to skip the check, and the stored ``str()`` of it then
        # failed the column's CHECK at verify. Absent and empty values are the
        # required-field check's to report, above.
        for field, enum_cls in (
            ("severity", RunbookSeverity),
            ("domain", RunbookDomain),
            ("scope", KnowledgeScope),
            ("status", RunbookStatus),
            ("difficulty", RunbookDifficulty),
        ):
            value = metadata.get(field)
            if value is None or (isinstance(value, str) and not value.strip()):
                continue
            if not isinstance(value, str) or value not in vocabulary(enum_cls):
                errors.append(
                    f"Invalid {field} '{_shown(value)}'. "
                    f"Must be one of: {render_vocabulary(enum_cls)}"
                )

        # Tags
        if "tags" in metadata:
            tags = metadata["tags"]
            if isinstance(tags, list):
                if len(tags) > MAX_TAG_COUNT:
                    warnings.append(f"Too many tags ({len(tags)} > {MAX_TAG_COUNT})")
                errors.extend(
                    _capped_refusals(tags, _tag_refusal, "And {} more invalid tags.")
                )

        # Symptom class — controlled vocabulary (faithfully mirrors kb-toolkit
        # RunbookValidator._validate_symptom_class): shape, then format, then a
        # hard error on any value outside ``SymptomClass``. The vocab check
        # subsumes the old format-only gate — every off-vocab value (including a
        # hyphenated one like `throughput-degradation`) is now rejected. The shape
        # check matters: a YAML scalar (``symptom_class: unknown``) or a non-string
        # item would otherwise slip past a list-only gate and persist unchecked —
        # the exact drift this vocabulary exists to prevent, through the front door.
        if "symptom_class" in metadata:
            sc = metadata["symptom_class"]
            if not isinstance(sc, list):
                errors.append(f"symptom_class must be a list, got {type(sc).__name__}")
            elif not sc:
                warnings.append("No symptom classes specified")
            else:
                errors.extend(
                    _capped_refusals(
                        sc,
                        _symptom_class_refusal,
                        "And {} more invalid symptom_class values.",
                    )
                )

        # Version
        if "version" in metadata and isinstance(metadata["version"], str):
            if not re.match(r"^\d+\.\d+\.\d+$", metadata["version"]):
                errors.append(
                    f"Version must be semantic version (X.Y.Z): {metadata['version']}"
                )

    def _validate_structure(
        self, content: str, errors: List[str], warnings: List[str]
    ) -> None:
        for section in REQUIRED_SECTIONS:
            # Exact-anchored (``^## Section$``), matching kb-toolkit and the
            # ``_CAUSES_SECTION_RE`` used for per-Cause scoping. A prefix match
            # (``## Causes (RCA)``, ``### Causes``) would otherwise pass this gate
            # yet be skipped by the exact-anchored section-body parse — silently
            # dropping every per-Cause sub-field ERROR for that runbook.
            pattern = rf"^##[ \t]+{re.escape(section)}[ \t]*$"
            if not re.search(pattern, content, re.MULTILINE):
                errors.append(f"Missing required section: {section}")

        # ## Causes must have at least one ### Cause subsection. Scanned
        # SECTION-SCOPED with the shared strict ``CAUSE_HEADING_RE`` (not a loose
        # whole-content scan) so an example ``### Cause`` heading in another section
        # cannot satisfy this gate while the toolkit parser parses zero causes. Comments
        # are masked for the same reason (#1241): a section holding only a
        # commented-out example Cause parses to zero causes, so it must fail here.
        if re.search(r"^##[ \t]+Causes[ \t]*$", content, re.MULTILINE):
            if not iter_cause_blocks(content):
                errors.append(
                    "## Causes section must contain at least one ### Cause subsection"
                )
            # NOTE: the fallback-Cause requirement is now an ERROR in
            # _validate_cause_graph (Gate 2c), not a warning here.
            # v4: each ### Cause carries Statement / Indicators / Interventions
            # (Chain optional); interventions are quadrant-tagged. Per-Cause
            # presence/emptiness is enforced (as ERRORs) in _validate_cause_subfields
            # (Gate 2a); here only the document-level quadrant + legacy-v3 tells.
            if re.search(r"\*\*Interventions:\*\*", content) and not re.search(
                rf"\*\*({QUADRANT_ALTERNATION})\*\*", content
            ):
                warnings.append(
                    "Interventions present but no quadrant tag "
                    f"({QUADRANT_ALTERNATION.replace('|', ' / ')})"
                )
            # v4 has no AND-sets in authored runbooks; flag legacy v3 sub-fields.
            _legacy = "|".join(LEGACY_V3_CAUSE_SUBFIELDS)
            if re.search(rf"\*\*({_legacy}):\*\*", content):
                warnings.append(
                    f"Found v3 Cause sub-field(s) ({_legacy.replace('|', '/')}) — "
                    "v4 uses Statement / Chain / Indicators / quadrant-tagged Interventions"
                )

    def _validate_cause_subfields(
        self, content: str, errors: List[str], warnings: List[str]
    ) -> None:
        """Per-Cause required sub-fields + Statement length (per-cause **ERROR**).

        Parity with the kb-toolkit generator/validator: every ``### Cause`` — the
        fallback included — must carry a non-empty ``**Statement:**`` /
        ``**Indicators:**`` / ``**Interventions:**`` (``**Chain:**`` is optional),
        and the Statement must be within the hard char limit. A missing sub-field
        and a present-but-empty one are distinguished. Coarse, document-level parse.
        Previously these were a single document-level WARNING (a Cause missing
        ``Interventions`` passed if any *other* Cause had one) — now blocked per
        Cause, matching the generation path that authors the corpus.
        """
        for letter, _name, body in _iter_cause_blocks(content):
            label = f"Cause {letter}"
            fields = _cause_fields(body)
            for sub in REQUIRED_CAUSE_SUBFIELDS:
                if sub not in fields:
                    errors.append(f"{label}: missing required **{sub}:** sub-field")
                    continue
                value = fields[sub]
                if not value:
                    errors.append(f"{label}: **{sub}:** sub-field is empty")
                elif sub == "Statement" and len(value) > MAX_CAUSE_STATEMENT_LENGTH:
                    errors.append(
                        f"{label}: Statement is {len(value)} chars "
                        f"(>{MAX_CAUSE_STATEMENT_LENGTH})"
                    )

    def _validate_cause_statements(
        self, content: str, errors: List[str], warnings: List[str]
    ) -> None:
        """Match-surface invariants (#545) on NON-FALLBACK Cause Statements.

        Drop the fallback Cause (``[Default]`` in its *Indicators* — the SAME key
        the toolkit parser uses, NOT the letter Z, so a mis-lettered ``### Cause Z:``
        without ``[Default]`` is still checked), collect each remaining Cause's
        non-empty ``**Statement:**``, and run the shared
        ``check_cause_statement_invariants`` (no ``[Step N]`` leak; siblings mutually
        discriminative). Missing/empty Statements are owned by
        ``_validate_cause_subfields`` (Gate 2a); an empty one is simply skipped here
        (a non-empty Statement is needed for the check).
        """
        statements: List[tuple] = []
        for letter, _name, body in _iter_cause_blocks(content):
            fields = _cause_fields(body)
            if _cause_is_fallback(fields):
                continue  # fallback Cause — not a match surface
            stmt = fields.get("Statement", "")
            if stmt:
                statements.append((letter, stmt))
        errs, warns = check_cause_statement_invariants(statements)
        errors.extend(errs)
        warnings.extend(warns)

    def _validate_cause_graph(
        self, content: str, errors: List[str], warnings: List[str]
    ) -> None:
        """Per-Cause graph-shape checks (Gate 2c) — ERROR parity with kb-toolkit.

        Ports the structural errors the backend gate was missing, each guarding a
        way a runbook could pass validation yet parse into wrong/zero causes for the
        toolkit parser: a malformed heading the toolkit parser drops; a duplicate letter; a
        real Cause on the reserved letter Z (which the toolkit parser would seed as a
        candidate root); a missing/duplicate ``[Default]`` fallback; a Chain present
        but unparseable; an Intervention with no/invalid quadrant tag; an Indicator
        entry with no ``[Step N]``/``[Symptom]``/``[Default]`` token or an unresolved
        ``[Step N]``. Coarse, section-scoped parse (same span as the toolkit parser).
        """
        body = _causes_section_body(content)
        if not body:
            return  # a missing ## Causes section is flagged by _validate_structure

        # Near-miss headings the toolkit parser silently drops (surfaced, not skipped).
        self._flag_malformed_cause_headings(body, errors)

        causes = list(_iter_cause_blocks(content))
        if not causes:
            return  # "no ### Cause subsection" is flagged by _validate_structure

        diagnostic_steps = self._collect_step_numbers(content)
        letters_seen: Dict[str, str] = {}
        real_count = 0
        fallback_count = 0
        for letter, name, cbody in causes:
            label = f"Cause {letter}"
            if letter in letters_seen:
                errors.append(
                    f"Duplicate Cause letter '{letter}' "
                    f"(already used for: {letters_seen[letter]})"
                )
            letters_seen[letter] = name

            fields = _cause_fields(cbody)
            indicator_text = fields.get("Indicators", "")
            is_fallback = _cause_is_fallback(fields)
            if is_fallback:
                fallback_count += 1
                if letter.upper() != FALLBACK_CAUSE_LETTER:
                    warnings.append(
                        f"{label}: fallback Cause (uses {FALLBACK_INDICATOR_TOKEN}) "
                        f"should be named 'Cause {FALLBACK_CAUSE_LETTER}' for convention"
                    )
            else:
                real_count += 1
                if letter.upper() == FALLBACK_CAUSE_LETTER:
                    errors.append(
                        f"{label}: Cause {FALLBACK_CAUSE_LETTER} is reserved for the "
                        f"{FALLBACK_INDICATOR_TOKEN} fallback; real Causes must use A-Y"
                    )

            valid_refs = self._validate_chain(
                label, fields.get("Chain", ""), errors, warnings
            )
            self._validate_interventions(
                label, fields.get("Interventions", ""), valid_refs, errors, warnings
            )
            self._validate_indicator_field(
                label, indicator_text, diagnostic_steps, is_fallback, errors, warnings
            )

        if real_count == 0:
            errors.append(
                "## Causes must contain at least one real ### Cause (A-Y) in "
                f"addition to the {FALLBACK_INDICATOR_TOKEN} fallback"
            )
        if fallback_count == 0:
            errors.append(
                "## Causes must contain a fallback Cause whose Indicator includes "
                f"{FALLBACK_INDICATOR_TOKEN} (conventionally "
                f"### Cause {FALLBACK_CAUSE_LETTER}: Unidentified)"
            )
        elif fallback_count > 1:
            errors.append(
                f"## Causes contains {fallback_count} Causes with "
                f"{FALLBACK_INDICATOR_TOKEN}; exactly one fallback is required"
            )

    def _validate_cause_chunk_boundaries(
        self, content: str, errors: List[str], warnings: List[str]
    ) -> None:
        """Per-Cause retrieval-chunk guard (Gate 2d) — **ERROR** on any Cause
        block that would not survive chunking as its own clean retrieval unit:
        one the ``ContentChunker`` would CUT, or one so small the chunker
        whole-MERGES it into a neighboring Cause.

        Two hard properties of a passing Cause: it is never CUT (retrieval never
        returns it split mid-chain or mid-interventions), and it is never so
        small the chunker fuses it whole into a neighbor (two Causes in one
        chunk). The chunker splits the document on markdown heading boundaries,
        then merges any section below ``MIN_CHUNK_CHARS`` into a neighbor and
        line-splits any section above ``MAX_CHUNK_CHARS``. Three authoring shapes
        are blocked, per Cause:

          1. **Oversized** (block > ``MAX_CHUNK_CHARS``): line-split mid-block
             (a CUT).
          2. **Undersized** (block < ``MIN_CHUNK_CHARS``): fused WHOLE into a
             neighboring section — not cut, but two Causes land in one chunk.
          3. **Internal heading boundary**: any body line matching the chunker's
             split pattern (``#{1,4}\\s+\\S`` at line start) — including a bash
             ``# comment`` inside a fenced code block, which the chunker does not
             parse — splits the Cause at that line regardless of size.

        (What the gate deliberately does NOT claim: literal one-Cause-per-chunk.
        The chunker's small-section merge can still FUSE whole in-bounds Causes
        behind a tiny preceding section — e.g. the bare ``## Causes`` heading
        line, a section of its own — into one chunk. Fusion dilutes a chunk but
        never cuts a Cause, and is not preventable from the authoring side; the
        undersize check only removes Causes that would themselves seed a merge.)

        Bounds and the boundary regex are imported FROM the chunker
        (``ContentChunker.MAX_CHUNK_CHARS`` / ``MIN_CHUNK_CHARS`` /
        ``HEADER_SPLIT_BOUNDARY_RE``), so the gate can never drift from the code that
        actually chunks the runbook. The block is measured exactly as the chunker
        sees it: the heading line through the block terminus, ``.strip()``-ed.
        """
        max_chars = ContentChunker.MAX_CHUNK_CHARS
        min_chars = ContentChunker.MIN_CHUNK_CHARS
        for letter, _name, block in _iter_cause_blocks(content, include_heading=True):
            size = len(block.strip())
            if size > max_chars:
                errors.append(
                    f"Cause {letter}: retrieval-chunk oversize — the block is "
                    f"{size} chars (> {max_chars} chunk max), so retrieval would "
                    f"line-split it into multiple chunks, cutting the Cause "
                    f"mid-chain or mid-interventions. Split this failure mode into "
                    f"separate Causes or trim the block."
                )
            elif size < min_chars:
                errors.append(
                    f"Cause {letter}: retrieval-chunk undersize — the block is "
                    f"{size} chars (< {min_chars} chunk min), so retrieval would "
                    f"merge it with a neighboring section, putting two Causes in one "
                    f"chunk. Expand the Cause so it stands alone as a retrieval chunk."
                )
            # Internal heading-boundary lines. The block starts with the ``### Cause``
            # heading (no leading newline within the span), so searching the split
            # boundary finds only lines AFTER it — the extra split points.
            for m in HEADER_SPLIT_BOUNDARY_RE.finditer(block):
                offending = block[m.end() :].split("\n", 1)[0].strip()
                errors.append(
                    f"Cause {letter}: retrieval-chunk split — the line "
                    f"{offending!r} matches a chunk-split boundary (a line starting "
                    f"with '#'–'####' then text) inside the Cause body, so retrieval "
                    f"would split the Cause at this line regardless of size. Indent "
                    f"the line by one space so it no longer starts at column 0 and "
                    f"the boundary pattern (anchored at line start) no longer matches."
                )

    def _flag_malformed_cause_headings(
        self, causes_body: str, errors: List[str]
    ) -> None:
        """ERROR on a heading that reads like a Cause but is not the strict
        ``### Cause X: <name>`` form (``#### Cause``, ``### Cause AA``,
        ``### Cause A :``, lowercase/numeric letter, empty name). The toolkit parser
        matches ONLY the strict form, so any near-miss is silently dropped — this
        converts that silent drop into an actionable error.

        Fenced code blocks are stripped first so an illustrative ``#### Cause`` in
        an Intervention's command example is not mistaken for a malformed heading
        (a false block); a genuine ``### Cause`` in a fence is parsed as a cause by
        the toolkit parser anyway, so it is not a near-miss to flag."""
        # ``causes_body`` arrives comment-MASKED from ``_causes_section_body``,
        # so this must NOT strip comments again — and above all must not DELETE
        # them. Deleting splices the lines either side together, which measurably
        # stopped a heading being a heading: the enumerator dropped the Cause and
        # this guard, the one that exists to turn a silent drop into an error,
        # could not see it either (#1241). Fences are still removed, for their
        # own reason: an illustrative ``#### Cause`` in a command example.
        scan = _CODE_FENCE_RE.sub("", causes_body)
        for m in _LOOSE_CAUSE_HEADING_RE.finditer(scan):
            # Compare with LEADING whitespace preserved: the strict grammar (and the
            # toolkit parser) anchor the heading at column 0, so an INDENTED ``### Cause``
            # is a near-miss the toolkit parser drops too — stripping first would hide it.
            raw = m.group(0).rstrip()
            if not CAUSE_HEADING_RE.match(raw):
                errors.append(
                    f"Malformed Cause heading {raw.strip()!r}: expected "
                    f"'### Cause X: <name>' (H3 '###', a single uppercase letter A-Z, "
                    f"then ':' immediately after the letter, then a non-empty name). "
                    f"The toolkit parser silently drops any other form."
                )

    def _validate_chain(
        self,
        label: str,
        chain_text: str,
        errors: List[str],
        warnings: List[str],
    ) -> set:
        """Tolerant validation of an optional **Chain** ladder (root -> ... -> D).

        Returns the node refs this Cause declares (chain rungs plus the always-valid
        ``root``/``D``) for cross-checking intervention targets. Absence is legal (a
        degenerate root->D chain). When present it must parse to ``<ref>:`` rungs — a
        Chain with none is a hard error (the pack builder would drop it); softer
        issues (missing root/D, overlong rung) warn."""
        valid_refs = {"root", "D"}
        if not chain_text.strip():
            return valid_refs
        rungs = CHAIN_RUNG_RE.findall(chain_text)
        if not rungs:
            errors.append(
                f"{label}: **Chain** is present but has no `<ref>:` rungs "
                "(use `root:`, `s1:`, ... `D:`); omit Chain for a degenerate chain"
            )
            return valid_refs
        refs = []
        for ref, stmt in rungs:
            if ref == CONVERGES_REF:
                continue  # convergence directive, not a node
            refs.append(ref)
            if len(stmt.strip()) > MAX_CHAIN_RUNG_LENGTH:
                warnings.append(
                    f"{label}: Chain rung '{ref}' is {len(stmt.strip())} chars "
                    f"(>{MAX_CHAIN_RUNG_LENGTH})"
                )
        valid_refs.update(refs)
        if "root" not in refs:
            warnings.append(f"{label}: **Chain** has no `root:` rung")
        if "D" not in refs:
            warnings.append(
                f"{label}: **Chain** has no `D:` terminal rung "
                "(points at Symptom Recognition)"
            )
        return valid_refs

    def _validate_interventions(
        self,
        label: str,
        interventions_text: str,
        valid_refs: set,
        errors: List[str],
        warnings: List[str],
    ) -> None:
        """Each intervention bullet must carry a valid quadrant tag and target a
        node the Cause declares. Missing/invalid quadrant is a hard error; an
        off-chain target ref, or a missing per-fix Verification/Risk/Duration, warns.
        Emptiness is already owned by the required-sub-field check (Gate 2a)."""
        if not interventions_text.strip():
            return
        marks = list(INTERVENTION_RE.finditer(interventions_text))
        if not marks:
            errors.append(
                f"{label}: **Interventions** has no quadrant-tagged entry "
                f"(`- **<quadrant>** (<ref>): ...`; quadrants: "
                f"{', '.join(sorted(INTERVENTION_QUADRANTS))})"
            )
            return
        for m in marks:
            quadrant, ref = m.group(1), m.group(2).strip()
            if quadrant not in INTERVENTION_QUADRANTS:
                errors.append(
                    f"{label}: intervention quadrant '{quadrant}' is not valid "
                    f"({', '.join(sorted(INTERVENTION_QUADRANTS))})"
                )
            if ref and ref != CONVERGES_REF and ref not in valid_refs:
                warnings.append(
                    f"{label}: intervention targets node '{ref}', which is not a "
                    "Chain rung or `root`/`D`"
                )
        # Per-intervention: each fix carries its own Verification; a `mitigation`
        # declares Risk + Duration. Slice the field at each bullet so one fix's
        # fields don't satisfy the check for another.
        for i, m in enumerate(marks):
            end = (
                marks[i + 1].start() if i + 1 < len(marks) else len(interventions_text)
            )
            block = interventions_text[m.start() : end]
            if "**Verification:**" not in block:
                warnings.append(
                    f"{label}: a `{m.group(1)}` intervention has no **Verification:**"
                )
            if m.group(1) == "mitigation":
                for needed in ("Risk", "Duration"):
                    if f"**{needed}:**" not in block:
                        warnings.append(
                            f"{label}: a `mitigation` intervention should declare "
                            f"**{needed}:**"
                        )
        if "```" not in interventions_text and self._looks_command_based(
            interventions_text
        ):
            warnings.append(
                f"{label}: **Interventions** has no fenced code block; fixes are "
                "usually command-based"
            )

    def _validate_indicator_field(
        self,
        label: str,
        indicator_text: str,
        diagnostic_steps: set,
        is_fallback: bool,
        errors: List[str],
        warnings: List[str],
    ) -> None:
        """Each Indicator entry must carry a ``[Step N]``/``[Symptom]``/``[Default]``
        token, and a ``[Step N]`` must resolve to a real ``## Diagnostic Steps``
        step. The fallback Cause's entries should be ``[Default]``. Emptiness is
        owned by the required-sub-field check (Gate 2a)."""
        entries = self._indicator_lines(indicator_text)
        if not entries:
            text = indicator_text.strip()
            if text:
                entries = [text]
        for entry in entries:
            if not INDICATOR_TOKEN_RE.findall(entry):
                errors.append(
                    f"{label}: Indicator entry has no [Step N] / [Symptom] / "
                    f"[Default] token: {entry!r}"
                )
                continue
            for step_ref in STEP_REF_RE.findall(entry):
                step_num = int(step_ref)
                if step_num not in diagnostic_steps:
                    errors.append(
                        f"{label}: Indicator references [Step {step_num}] which does "
                        "not exist in ## Diagnostic Steps"
                    )
        if is_fallback:
            for entry in entries:
                if FALLBACK_INDICATOR_TOKEN not in entry:
                    warnings.append(
                        f"{label}: fallback Cause Indicator entries should be "
                        f"{FALLBACK_INDICATOR_TOKEN}; got: {entry!r}"
                    )

    def _collect_step_numbers(self, content: str) -> set:
        """The set of ``### Step N:`` numbers declared in ## Diagnostic Steps."""
        body = _section_body(content, "Diagnostic Steps")
        if body is None:
            return set()
        return {int(m.group(1)) for m in STEP_HEADING_RE.finditer(body)}

    @staticmethod
    def _indicator_lines(indicator_text: str) -> List[str]:
        """Bullet entries of an Indicators field, leading bullet markers removed —
        the same lines the pack builder sees. Comments are already gone: the
        value came from a comment-masked Cause body (#1241)."""
        lines: List[str] = []
        for raw in indicator_text.splitlines():
            stripped = raw.strip()
            if not stripped:
                continue
            if stripped[:2] in {"- ", "* ", "+ "}:
                stripped = stripped[2:].strip()
            elif (
                stripped[0] in {"-", "*", "+"}
                and len(stripped) > 1
                and stripped[1] == " "
            ):
                stripped = stripped[2:].strip()
            lines.append(stripped)
        return lines

    @staticmethod
    def _looks_command_based(body: str) -> bool:
        """Cheap heuristic to suppress the no-code-block warning when a fix is
        genuinely procedural ("escalate to vendor", "failover")."""
        non_command_phrases = (
            "escalate",
            "contact",
            "failover",
            "out of scope",
            "out of runbook scope",
            "n/a",
            "diagnostic only",
            "manual",
        )
        body_lower = body.lower()
        return not any(p in body_lower for p in non_command_phrases)

    def _validate_quality(self, content: str, warnings: List[str]) -> None:
        content_body = strip_frontmatter(content)

        if len(content_body) < MIN_CONTENT_LENGTH:
            warnings.append(
                f"Content is short ({len(content_body)} < {MIN_CONTENT_LENGTH} characters)"
            )

        code_blocks = re.findall(r"```.*?```", content, re.DOTALL)
        if len(code_blocks) == 0:
            warnings.append("No code blocks found - consider adding examples")

        if not re.search(r"```(?:bash|shell|sh)", content):
            warnings.append("No shell command examples found")

        links = EXTERNAL_LINK_RE.findall(content)
        if len(links) == 0:
            warnings.append("No external references found")

    def _validate_security(
        self, content: str, errors: List[str], warnings: List[str]
    ) -> None:
        # Security hazards BLOCK (errors): a draft must not promote a leaked
        # credential or a destructive command into the KB. See module-level
        # find_security_hazards for the placeholder-aware secret + destructive
        # command detection.
        sec_errors, sec_warnings = find_security_hazards(content)
        errors.extend(sec_errors)
        warnings.extend(sec_warnings)


# =============================================================================
# The publication gate (#1214)
# =============================================================================
#
# The gate above used to be enforced only at the ``POST /knowledge/documents``
# ROUTE. Everything published to the KB becomes a
# ``KnowledgeItemType.RUNBOOK`` (``ingest_runbook`` hard-codes it) and
# ``upload_document`` writes a ``ConversionDraftModel`` with
# ``validation_passed=True`` — a claim the method itself never checked, and a
# caller that reached the service directly would have published markdown with
# the claim attached and none of the frontmatter the retrieval side filters on.
#
# So the gate moves DOWN to the service, and the route keeps its own richer 422
# (errors + warnings + authoring help). The route's copy is now a better message
# for the same decision rather than the only place the decision is made.


def enforce_runbook_quality(content: str) -> None:
    """Refuse content that would not pass the runbook quality gate.

    The single enforcement point of the FULL gate, for
    :meth:`KnowledgeService.upload_document`, whose caller is the
    ``POST /knowledge/documents`` upload route. The full gate is deliberately
    not run where every write converges: ``ingest_runbook`` sits one level
    below, reached by paths that each bring their own structural guarantee —
    the KB pack bootstrap and the ``kb_seed`` maintenance job (validated at
    pack BUILD time in kb-toolkit, and made cheap by shipping pre-chunked
    vectors, so re-validating 91 runbooks on every boot would be paid for
    nothing) and conversion ``verify_draft`` (which validates the draft before
    promoting it).

    Its SECURITY half is different, and is enforced at the convergence point
    (#2012): :func:`enforce_runbook_security` runs in ``ingest_runbook`` for
    every non-shipped write and in ``update_document_metadata`` for every new
    body, because a draft validated before a secret check existed, or an edit
    that no gate validates, must not publish a credential.

    Raises:
        RunbookQualityError: the content fails structural validation. Nothing is
            written — the gate runs before the first side effect.
    """
    result = RunbookValidator().validate_content(content)
    if not result.passed:
        raise RunbookQualityError(errors=result.errors, warnings=result.warnings)


def enforce_runbook_security(content: str) -> None:
    """Refuse a runbook body that holds a secret or a destructive command:
    exactly what :func:`find_security_hazards` reports as errors (#2012).

    A body is authored procedure text, and no path rewrites it by redaction:
    redacting the 91 shipped bodies rewrote 20 of them, cutting commands
    (``get-login-password --region`` became ``get-login-password <PASSWORD_…>``).
    So a body holding a live credential is refused, never published and never
    rewritten, and the author replaces it with a placeholder. The refusal
    names each credential's line and type and never its text. Placeholders
    (``<password>``, ``${DB_PASS}``, ``ghp_XXXX…``) are warnings and never
    block.

    Called before the first write by ``KnowledgeService.ingest_runbook`` for
    every non-shipped runbook (upload, ``verify_draft`` and the drafts it
    publishes: template, conversion and case drafts) and by
    ``update_document_metadata`` for a new body. The shipped pack is exempt
    (``shipped=True``, ``bootstrap/kb_init.py`` only): vendored, reviewed
    source, and its 91 bodies hold no error here (pinned).

    Line endings are normalised for the check only, so a line number is the
    one the author sees.

    Raises:
        RunbookQualityError: the body holds a hazard (422). Nothing is written.
    """
    errors, warnings = find_security_hazards(normalize_line_endings(content))
    if errors:
        raise RunbookQualityError(errors=errors, warnings=warnings)


# =============================================================================
# Quality Scorer
# =============================================================================


class QualityScorer:
    """Score runbook quality across 4 dimensions."""

    def __init__(self):
        self._validator = RunbookValidator()

    def score_file(self, file_path: Path) -> QualityScore:
        """Score a runbook file on disk."""
        content = file_path.read_text(encoding="utf-8")
        return self.score_content(content)

    def score_content(self, content: str) -> QualityScore:
        """Score runbook markdown content.

        Normalised for the same reason as ``validate_content`` (#1403), and
        independently of it: the score is persisted to
        ``conversion_drafts.quality_score`` and drives the
        ``< QUALITY_WARNING_THRESHOLD`` warning, so a CRLF document scoring 75.8
        where its LF twin scores 90.5 is a durable, user-visible wrong answer —
        a whole grade band — not just a failed gate. The
        ``validate_content`` call below re-normalises, which is a ``memchr`` on
        text this line has already converted.
        """
        content = normalize_line_endings(content)
        return self.score_validated(content, self._validator.validate_content(content))

    def score_validated(
        self, content: str, validation: ValidationResult
    ) -> QualityScore:
        """Score content whose ``ValidationResult`` the caller already has.

        ``score_content`` validates internally, so a caller that wants BOTH
        results used to pay for the validation pass twice — measured at 30% of
        the combined cost on 1 MB and 22% on 10 MB. Every such caller now goes
        through :func:`validate_and_score`, which validates once and calls this.

        Split out rather than adding an optional parameter so the two entry
        points state their contract in their signatures: this one REQUIRES the
        result to belong to ``content``. Passing a mismatched pair scores a
        document against another document's errors, which is silent —
        ``_score_completeness`` only reads ``passed`` and ``len(errors)``.

        Normalises too, rather than trusting its callers to (#1403). Both
        in-repo callers already do, so this is a ``memchr`` for them — but it
        was the ONLY gate entry point that did not, which made "the score is
        computed over LF text" an invariant held by the callers instead of by
        the scorer. A third caller passing raw CRLF would score ~15 points low,
        persisted to ``conversion_drafts.quality_score`` and driving the
        user-visible warning, with nothing raised. Same silence argument as the
        mismatched-pair one above.
        """
        content = normalize_line_endings(content)
        completeness = self._score_completeness(content, validation)
        clarity = self._score_clarity(content)
        actionability = self._score_actionability(content)
        comprehensiveness = self._score_comprehensiveness(content)

        overall = (
            completeness * 0.30
            + clarity * 0.25
            + actionability * 0.25
            + comprehensiveness * 0.20
        )

        grade = self._calculate_grade(overall)

        return QualityScore(
            overall=round(overall, 1),
            grade=grade,
            completeness=round(completeness, 1),
            clarity=round(clarity, 1),
            actionability=round(actionability, 1),
            comprehensiveness=round(comprehensiveness, 1),
        )

    def _score_completeness(self, content: str, validation: ValidationResult) -> float:
        score = 100.0
        if not validation.passed:
            score -= len(validation.errors) * 10

        metadata = self._extract_metadata(content)
        required_meta = [
            "id",
            "title",
            "domain",
            "service",
            "symptom_class",
            "severity",
            "tags",
        ]
        missing = [m for m in required_meta if m not in metadata]
        score -= len(missing) * 5

        optional_meta = [
            "difficulty",
            "version",
            "last_updated",
            "verified_by",
            "scope",
        ]
        present_optional = [m for m in optional_meta if m in metadata]
        score += len(present_optional) * 2.5

        return max(0.0, min(100.0, score))

    def _score_clarity(self, content: str) -> float:
        score = 50.0

        headings = re.findall(r"^#{1,4}\s+.+$", content, re.MULTILINE)
        if len(headings) >= 5:
            score += 10
        elif len(headings) >= 3:
            score += 5

        code_blocks = re.findall(r"```\w+", content)
        if len(code_blocks) >= 3:
            score += 10
        elif len(code_blocks) >= 1:
            score += 5

        lists = re.findall(r"^[-*]\s+.+$|^\d+\.\s+.+$", content, re.MULTILINE)
        if len(lists) >= 10:
            score += 10
        elif len(lists) >= 5:
            score += 5

        steps = re.findall(r"(?:Step \d+|^\d+\.)", content, re.MULTILINE)
        if len(steps) >= 5:
            score += 10
        elif len(steps) >= 3:
            score += 5

        paragraphs = content.split("\n\n")
        long_paragraphs = [p for p in paragraphs if len(p) > 500]
        score -= len(long_paragraphs) * 2

        return max(0.0, min(100.0, score))

    def _score_actionability(self, content: str) -> float:
        score = 40.0

        shell_commands = re.findall(r"```(?:bash|sh)\n(.+?)```", content, re.DOTALL)
        if len(shell_commands) >= 5:
            score += 15
        elif len(shell_commands) >= 3:
            score += 10
        elif len(shell_commands) >= 1:
            score += 5

        tools = re.findall(r"(?:kubectl|docker|systemctl|journalctl|grep|awk)", content)
        if len(tools) >= 5:
            score += 10
        elif len(tools) >= 3:
            score += 5

        diagnostic_keywords = re.findall(
            r"(?i)(check|verify|examine|inspect|test|debug)", content
        )
        if len(diagnostic_keywords) >= 10:
            score += 10
        elif len(diagnostic_keywords) >= 5:
            score += 5

        # v4: fixes are quadrant-tagged Interventions per Cause, not top-level sections
        causes_section = re.search(r"(?i)^#{1,4}\s*Causes", content, re.MULTILINE)
        if causes_section:
            score += 10

        # `[ \t]*` not `\s*`, for the reason in utils.frontmatter: `\s` matches
        # `\n`, so under MULTILINE `^\s*` can run past the line it anchored to
        # and rescan the rest of the document from every line start -- quadratic
        # on caller-supplied content. Measured on the pre-fix code, a body of
        # nothing but alternating newline and space (no fences at all) cost
        # 1.4s at 24 KB and 28s at 100 KB of event-loop-blocking CPU, which is
        # most of what `score_content` spent. Semantics are unchanged: `^` under
        # MULTILINE already matches at every line start, so a `-` reachable by
        # crossing newlines is equally reachable anchored to its own line.
        #
        # Only the ANCHOR is tightened. The separator between `-` and the bold
        # quadrant stays `\s*`, because narrowing that one is NOT
        # semantics-preserving -- it stops matching a bullet whose quadrant sits
        # on the following line -- and it buys nothing: with the anchor fixed,
        # the hostile body costs 0.0052s either way. Measured: main 7.62s,
        # both-narrowed 0.0052s, anchor-only 0.0052s.
        has_fix = re.search(
            r"(?im)^[ \t]*\*\*Interventions:\*\*"
            rf"|^[ \t]*-\s*\*\*({QUADRANT_ALTERNATION})\*\*",
            content,
        )
        if has_fix:
            score += 5

        # Tempered rather than `.*?` under DOTALL: the lazy form rescans forward
        # across every other fence in the document, which is quadratic in fence
        # count -- 18 KB of ````` ``` ```` repeats took 5.4s of event-loop-blocking
        # CPU, on CALLER-SUPPLIED content up to MAX_UPLOAD_SIZE_MB
        # (py/polynomial-redos).
        #
        # `(?:[^`]|`(?!``))*` and NOT the simpler `[^`]*`: that excludes EVERY
        # backtick, not just the triple that would end the fence, so a bash
        # fence containing shell command substitution -- `` echo `date` `` --
        # or any inline code stopped counting. That is idiomatic runbook
        # content, not a malformed fence. The tempered form stops only at a
        # backtick that begins a closing fence, which is also what bounds each
        # star run by the distance to the next fence and keeps it linear.
        #
        # `\r?\n` so a CRLF-authored runbook still matches.
        command_explanations = re.findall(
            r"```(?:[^`]|`(?!``))*```[ \t]*\r?\n\s*[A-Z]", content
        )
        if len(command_explanations) >= 3:
            score += 10

        return max(0.0, min(100.0, score))

    def _score_comprehensiveness(self, content: str) -> float:
        score = 30.0

        word_count = len(content.split())
        if word_count >= 1500:
            score += 20
        elif word_count >= 1000:
            score += 15
        elif word_count >= 500:
            score += 10
        elif word_count >= 300:
            score += 5

        root_cause = re.findall(
            r"(?i)(?:root cause|why this happens|underlying issue|permanent fix"
            r"|\*\*Statement:\*\*|\*\*Chain:\*\*)",
            content,
        )
        if len(root_cause) >= 1:
            score += 15

        prevention = re.findall(
            r"(?i)(?:prevention|avoid|best practice|recommendation)", content
        )
        if len(prevention) >= 3:
            score += 10
        elif len(prevention) >= 1:
            score += 5

        has_sources = bool(re.search(r"(?i)^#{1,4}\s*Sources", content, re.MULTILINE))
        if has_sources:
            score += 10

        # v3: Verification is a per-Cause sub-field
        verification = re.search(
            r"(?i)(?:\*\*Verification:\*\*|how to confirm)",
            content,
        )
        if verification:
            score += 10

        return max(0.0, min(100.0, score))

    def _calculate_grade(self, score: float) -> str:
        if score >= 90:
            return "A"
        elif score >= 80:
            return "B"
        elif score >= 70:
            return "C"
        elif score >= 60:
            return "D"
        else:
            return "F"

    def _extract_metadata(self, content: str) -> Dict:
        return parse_frontmatter(content)


# =============================================================================
# Validating and scoring once (#1417)
# =============================================================================


def validate_and_score(content: str) -> tuple[ValidationResult, QualityScore]:
    """Validate and score ``content``, doing the validation pass ONCE.

    ``score_content`` validates internally, so the four call sites that wanted
    both results were paying for that pass twice — 30% of the combined cost on
    1 MB, 22% on 10 MB. Everything a caller needs comes back together.

    Synchronous and CPU-bound. The API process calls it only through
    ``runbook_gate.avalidate_and_score``, in a worker its deadline stops.
    """
    validator, scorer = RunbookValidator(), QualityScorer()
    # No normalisation HERE. Both callees own it — ``validate_content`` since
    # #1403 and ``score_validated`` as of the #1417 review — so a third call
    # would be a live line that no mutation can kill: removing it changes
    # nothing observable, which a mutation run proved. The cost of leaving it
    # out is two `memchr`s instead of one on a body that is already LF, and the
    # benefit is that each remaining normalisation is load-bearing and therefore
    # testable. Normalising is idempotent, so the two agree by construction.
    validation = validator.validate_content(content)
    return validation, scorer.score_validated(content, validation)
