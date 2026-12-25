"""Token shapes (plan 7 §3, SH): credentials recognised by their own form,
with no key. Read once over the whole text.

Each shape states:

- ``type``: what its span is recorded as;
- ``regex``: a linear-time expression (possessive and atomic where a run
  could be re-split);
- ``span``: ``"secret"`` (the named group), ``"match"`` (the whole match) or
  ``"userinfo"``: of a URL's userinfo (the named group, to its last `@`) the
  password, or all of it when it has no password or its user is a key
  (`https://<key>:x@host`, ``_opaque``). The scheme, the user and the host
  stay visible: they say what failed to connect to what;
- ``prefix``: a fixed-prefix token's prefix, read case-blind by the runbook
  gate (``TOKEN_PREFIX_RE``), which judges only what follows it;
- ``trigger`` and ``window``: what lets the pass give ``regex`` only the
  lines where a match can be.
"""

from __future__ import annotations

import base64
import re
from dataclasses import dataclass
from typing import Optional


@dataclass(frozen=True)
class Shape:
    type: str
    regex: "re.Pattern[str]"
    #: What every match holds, lower case, read case-blind: a record
    #: holding none is never given to ``regex``. A tuple of literals, or an
    #: expression for a shape with no literal of its own.
    trigger: "tuple[str, ...] | re.Pattern[str]"
    span: str = "match"
    prefix: Optional[str] = None
    #: ``"record"``: a match lies on its trigger's line, or (``"two"``) on it
    #: and the next; ``"block"``: from its trigger's line on (a key block).
    window: str = "record"
    #: A character every match holds after its trigger: a stretch without it
    #: is not searched. A URL's expression is tried at every character.
    holds: str = ""

    def extent(self, m: "re.Match[str]") -> tuple[int, int]:
        """The secret in a match of ``regex``."""
        if self.span == "match":
            return m.span()
        start, end = m.span("secret")
        if self.span == "userinfo":
            end -= 1  # its `@`
            colon = m.string.find(":", start, end)
            if start <= colon < end - 1 and not _opaque(m.string[start:colon]):
                start = colon + 1
        return start, end


def _on(*literals: str) -> tuple[str, ...]:
    return tuple(literal.lower() for literal in literals)


_I = re.IGNORECASE

#: An escaped newline, tab or return (`"line one\nghp_…"` in a JSON log
#: field), or a percent-encoded byte (`%3Dsk-…`), before a token: a boundary,
#: as the character it encodes would be. Case-sensitive: `\N` escapes nothing.
ESCAPED_CONTROL = r"(?-i:\\[ntr])"
ESCAPE_BOUNDARY = rf"(?<={ESCAPED_CONTROL})|(?<=%[0-9A-Fa-f]{{2}})"

_AUTHORIZATION = rf"(?:(?<![A-Za-z0-9_-])|{ESCAPE_BOUNDARY})(?:proxy-)?authorization"
#: What stands between a header's name and its value: a sign, or, where the
#: two are a name and a value of their own, what leads to the second.
_PAIR_SEP = (
    r"\\?[\"']?(?:[ \t]*+[:=]|[ \t\r\n,]{1,64}+\\?[\"']?value\\?[\"']?[ \t]*+[:=])"
    r"[ \t]*+\\?[\"']?"
)

# --- private keys ------------------------------------------------------------

_PEM_BEGIN = r"-----BEGIN[A-Z0-9 ]*PRIVATE KEY(?: BLOCK)?-----"
_PEM_END = r"-----END[A-Z0-9 ]*PRIVATE KEY(?: BLOCK)?-----"
#: A whole block: its body never holds `-----`, so a BEGIN with no END ahead
#: costs only the run to the next `-----`, not the rest of the text.
_PEM_BLOCK = _PEM_BEGIN + r"(?:(?!-----)[\s\S])*+" + _PEM_END
#: A key block with no END line (a truncated paste): the BEGIN line and every
#: line after it that is still key material: a base64 line, a PEM header
#: (`Proc-Type:`/`DEK-Info:`), a blank line, the same run flattened onto one
#: line, or JSON-escaped `\n`s. It stops at the first line that is not, so
#: the log lines after a truncated key stay visible.
_PEM_TRUNCATED_BODY = (
    r"(?:[ \t]++[A-Za-z0-9+/=]{16,}+"
    r"|(?:\\r)?\\n[A-Za-z0-9+/=]*+"
    r"|\r?\n[ \t]*+(?:(?:[A-Za-z0-9+/=]++|(?:Proc-Type|DEK-Info|Comment):[^\r\n]*+)"
    r"[ \t]*+)?(?=\r?\n|\Z))*+"
)

# --- URLs --------------------------------------------------------------------

#: The spellings of a URL's `://`: literal, with both `/` escaped as JSON and
#: sed write them (`:\/\/`), and with the first escaped (`:\//`).
URL_SEPARATORS = ("://", ":\\/\\/", ":\\//")
#: A user that is itself a key holds a run of 16 letters and digits (and a
#: digit).
_KEY_RUN = re.compile(r"[A-Za-z\d]{16}")


def _opaque(user: str) -> bool:
    return _KEY_RUN.search(user) is not None and any(c.isdigit() for c in user)


#: What may be glued before a URL's scheme and stay visible (`-https://`).
URL_GLUE = "+.-"
_URL_SEPARATOR = "(?:" + "|".join(map(re.escape, URL_SEPARATORS)) + ")"
_CREDENTIAL_SCHEMES = r"(?:postgres(?:ql)?|mysql|mariadb|mongodb|redis|rediss|amqps?)"
#: A userinfo character: not `@` or a blank, and not where a separator
#: starts, so a userinfo ends where the next URL begins (linear).
_USERINFO_CHAR = rf"(?:(?!{_URL_SEPARATOR})[^@\s])"
#: A URL's whole userinfo after its separator, to its last `@`.
URL_USERINFO = rf"(?:{_USERINFO_CHAR}*+@)++"
_URL_SLASH = r"\\?/"
#: What a runbook writes as a port: digits or a reference, then a `/` or a
#: host list's `,`. A password never starts with one.
_URL_PORT = (
    r"(?:[0-9]*+|\$\{[^\s{}]++\}|\$(?-i:[A-Z_][A-Z0-9_]*+|[a-z_][a-z0-9_]*+)"
    r"|\{\{[^\s{}]++\}\}|\{\w+\}|<\w+>|%\w+%)"
)

#: A private key block's first line in base64, by the words before
#: `PRIVATE KEY`, as far as whole groups of it go.
_PEM_BASE64 = "|".join(
    re.escape(base64.b64encode(head[: len(head) // 3 * 3]).decode())
    for kind in ("", "RSA ", "EC ", "DSA ", "OPENSSH ", "ENCRYPTED ")
    for head in [f"-----BEGIN {kind}PRIVATE KEY".encode()]
)

#: A bearer token's character: a `$` inside it too, but for `${` and `$(`.
_BEARER = r"(?:[A-Za-z0-9._~+/-]|\$(?![{(]))"

SHAPES: tuple[Shape, ...] = (
    # Private keys: a whole block, else a truncated one (no END line).
    Shape(
        "PRIVATE_KEY", re.compile(_PEM_BLOCK, _I), _on("private key"), window="block"
    ),
    Shape(
        "PRIVATE_KEY",
        re.compile(_PEM_BEGIN + _PEM_TRUNCATED_BODY, _I),
        _on("private key"),
        window="block",
    ),
    # A database URL's scheme, separator and userinfo, to its last `@`
    # before a blank or the next URL: a password holding `@` and `/` is read
    # whole, and the host after it stays visible.
    Shape(
        "DATABASE_URL",
        re.compile(
            rf"{_CREDENTIAL_SCHEMES}(?:\+[A-Za-z0-9]+)?{_URL_SEPARATOR}"
            rf"(?P<secret>{URL_USERINFO})",
            _I,
        ),
        _on(*URL_SEPARATORS),
        "userinfo",
        holds="@",
    ),
    # Any other URL that carries `user:password@`. A scheme follows a glued
    # run of `+.-` that stays visible, never a digit, nor the letter of a
    # `\n`, `\t` or `\r` escape: its scheme starts after the escape
    # (``ESCAPE_BOUNDARY``; `\npostgres://`). A password holding `/` is read
    # to the first `@`, unless it starts with a port and a `/`
    # (`localhost:3000/@vite`) or the user opens a bracket (an IPv6 literal,
    # or a mark).
    Shape(
        "CREDENTIAL_URL",
        re.compile(
            rf"(?:(?<![\\A-Za-z0-9{URL_GLUE}])|(?<=\\)(?![ntr])|{ESCAPE_BOUNDARY})"
            rf"[{URL_GLUE}]*+"
            rf"[A-Za-z][A-Za-z0-9+.-]*+{_URL_SEPARATOR}"
            r"(?P<secret>(?:[^\s:/?#@]*+:[^\s/?#@]++@(?:[^\s/?#@]*+@)*+"
            rf"|(?!\[)[^\s:/?#@]*+:(?!{_URL_PORT}(?:{_URL_SLASH}|,))"
            rf"(?:(?!{_URL_SEPARATOR})[^\s?#@])+@))",
            _I,
        ),
        _on(*URL_SEPARATORS),
        "userinfo",
        holds="@",
    ),
    # Provider tokens with a fixed prefix.
    Shape(
        "GITHUB_TOKEN",
        re.compile(
            rf"(?:(?<![A-Za-z0-9_])|{ESCAPE_BOUNDARY})"
            r"(?:gh[pousr]_[A-Za-z0-9]{20,}|github_pat_[A-Za-z0-9_]{20,})"
        ),
        _on("ghp_", "gho_", "ghu_", "ghs_", "ghr_", "github_pat_"),
        prefix=r"gh[pousr]_|github_pat_",
    ),
    Shape(
        "SLACK_TOKEN",
        re.compile(
            rf"(?:(?<![A-Za-z0-9_-])|{ESCAPE_BOUNDARY})"
            r"(?:xox[a-z]-[A-Za-z0-9-]{10,}|xapp-[0-9]-[A-Za-z0-9-]{10,})"
        ),
        _on("xox", "xapp-"),
        prefix=r"xox[a-z]-|xapp-",
    ),
    # GitLab access tokens: `glpat-`, 20 characters, longer when routable.
    Shape(
        "GITLAB_TOKEN",
        re.compile(
            rf"(?:(?<![A-Za-z0-9_])|{ESCAPE_BOUNDARY})glpat-[0-9A-Za-z_-]{{20,}}+"
        ),
        _on("glpat-"),
        prefix="glpat-",
    ),
    # Stripe secret, restricted and webhook signing keys; not after a letter.
    Shape(
        "API_KEY",
        re.compile(
            rf"(?:(?<![A-Za-z0-9])|{ESCAPE_BOUNDARY})(?:[rs]k_(?:live|test)_"
            r"[A-Za-z0-9]{20,}+|whsec_(?:[A-Za-z0-9]|[+/](?!whsec_)){20,}+={0,2})"
        ),
        _on("rk_live_", "rk_test_", "sk_live_", "sk_test_", "whsec_"),
        prefix=r"[rs]k_(?:live|test)_|whsec_",
    ),
    # SendGrid: `SG.`, 22 and 43 characters.
    Shape(
        "API_KEY",
        re.compile(
            rf"(?:(?<![A-Za-z0-9_.-])|{ESCAPE_BOUNDARY})"
            r"SG\.[\w-]{22}\.[\w-]{43}(?![\w-])",
            re.ASCII,
        ),
        _on("sg."),
        prefix=r"SG\.",
    ),
    # Square access tokens and application secrets.
    Shape(
        "API_KEY",
        re.compile(
            rf"(?:(?<![A-Za-z0-9])|{ESCAPE_BOUNDARY})sq0(?:atp|csp)-[\w-]{{20,}}+",
            re.ASCII,
        ),
        _on("sq0atp-", "sq0csp-"),
        prefix="sq0(?:atp|csp)-",
    ),
    # Azure keys in a connection string, base64 to the `;`.
    Shape(
        "API_KEY",
        re.compile(
            r"(?:accountkey=(?=[A-Za-z0-9+/]{86}==(?![\w+/=]))"
            r"|sharedaccesskey=(?=[A-Za-z0-9+/]{43}=(?![\w+/=])))"
            r"(?P<secret>[\w+/=]++)",
            _I | re.ASCII,
        ),
        _on("accountkey", "sharedaccesskey"),
        "secret",
    ),
    # An incoming webhook's URL: its last part is the credential.
    Shape(
        "API_KEY",
        re.compile(
            r"hooks\.slack(?:-gov)?\.com/(?:services|workflows|triggers)/[A-Z0-9]++/"
            r"(?:[A-Z0-9]++/){1,3}+(?P<secret>[A-Za-z0-9]{8,}+)",
            _I | re.ASCII,
        ),
        _on("hooks.slack"),
        "secret",
    ),
    Shape(
        "API_KEY",
        re.compile(
            r"(?:webhook\.office\.com|outlook\.office(?:365)?\.com)/webhook(?:b2)?+/"
            r"[0-9a-f@\-]{36,}+/IncomingWebhook/(?P<secret>[0-9a-f]{32}(?:/[0-9a-f\-]{36})?+)",
            _I | re.ASCII,
        ),
        _on("/incomingwebhook/"),
        "secret",
    ),
    # A private key's block in base64 (a kubeconfig's `client-key-data`): its
    # first line says which block it is.
    Shape(
        "PRIVATE_KEY",
        re.compile(rf"(?<![A-Za-z0-9+/])(?:{_PEM_BASE64})[A-Za-z0-9+/\-_]*+={{0,2}}"),
        _on("ls0tls1crudjti"),
    ),
    # A Discord webhook URL's token.
    Shape(
        "API_KEY",
        re.compile(
            r"discord(?:app)?\.com/api(?:/v[0-9]++)?/webhooks/[0-9]++/"
            r"(?P<secret>[\w-]{20,}+)",
            _I | re.ASCII,
        ),
        _on("discord.com/api", "discordapp.com/api"),
        "secret",
    ),
    # OpenAI-style keys, and `pk-` keys; not after a letter.
    Shape(
        "API_KEY",
        re.compile(
            rf"(?:(?<![A-Za-z])|{ESCAPE_BOUNDARY})sk-(?:[A-Za-z0-9]{{32,}}"
            r"|(?=[A-Za-z_-]{0,64}+[0-9])[A-Za-z0-9_-]{20,})",
            _I,
        ),
        _on("sk-"),
        prefix="sk-",
    ),
    Shape(
        "API_KEY",
        re.compile(rf"(?:(?<![A-Za-z])|{ESCAPE_BOUNDARY})pk-[A-Za-z0-9]{{32,}}", _I),
        _on("pk-"),
        prefix="pk-",
    ),
    # Google API keys: `AIza` and 35 characters
    # (cloud.google.com/docs/authentication/api-keys).
    Shape(
        "API_KEY",
        re.compile(
            rf"(?:(?<![A-Za-z0-9_-])|{ESCAPE_BOUNDARY})AIza[\w-]{{35}}(?![\w-])",
            re.ASCII,
        ),
        _on("aiza"),
        prefix="AIza",
    ),
    # Hugging Face user access tokens: `hf_` and 34 or more characters
    # (huggingface.co/docs/hub/security-tokens).
    Shape(
        "API_KEY",
        re.compile(
            rf"(?:(?<![A-Za-z0-9_])|{ESCAPE_BOUNDARY})hf_[A-Za-z0-9]{{34,}}+(?![\w-])",
            re.ASCII,
        ),
        _on("hf_"),
        prefix="hf_",
    ),
    # JFrog Artifactory API keys: `AKCp` and 69 characters.
    Shape(
        "API_KEY",
        re.compile(
            rf"(?:(?<![A-Za-z0-9_])|{ESCAPE_BOUNDARY})AKCp[A-Za-z0-9]{{40,}}+(?![\w-])",
            re.ASCII,
        ),
        _on("akcp"),
        prefix="AKCp",
    ),
    # Docker Hub access tokens (docs.docker.com/security/access-tokens) and
    # SonarQube's: a user's, a project's, an analysis's
    # (docs.sonarsource.com, "Managing your tokens").
    Shape(
        "API_KEY",
        re.compile(
            rf"(?:(?<![A-Za-z0-9_])|{ESCAPE_BOUNDARY})"
            r"(?:dckr_(?:pat|oat)_[\w-]{20,}+|sq[uap]_[0-9a-f]{40}(?!\w))",
            re.ASCII,
        ),
        _on("dckr_", "squ_", "sqa_", "sqp_"),
        prefix=r"dckr_[po]at_|sq[uap]_",
    ),
    # jasypt's encrypted property: base64 of a salt and the text sealed with a
    # passphrase. Its default, and jasypt-spring-boot's before 3.0, is DES, whose
    # 56-bit key a search finds whatever the passphrase; the text does not say
    # which cipher made it.
    Shape(
        "SECRET",
        re.compile(
            rf"(?:(?<![A-Za-z0-9_])|{ESCAPE_BOUNDARY})ENC\([A-Za-z0-9+/]{{22,}}+={{0,2}}\)"
        ),
        _on("enc("),
    ),
    # Telegram bot tokens: the bot's numeric id, `:`, then 35 characters
    # starting `AA` (core.telegram.org/bots/api#authorizing-your-bot).
    Shape(
        "API_KEY",
        re.compile(r"(?<![\w:])[0-9]{8,10}:AA[\w-]{33}(?![\w-])", re.ASCII),
        _on(":aa"),
    ),
    # Discord bot tokens: the base64 user id (starting `M`, `N` or `O`), a
    # 6-character timestamp and an HMAC, joined by `.`
    # (discord.com/developers/docs/reference#authentication).
    Shape(
        "API_KEY",
        re.compile(
            r"(?<![\w.-])[MNO][\w-]{23,25}\.[\w-]{6}\.[\w-]{27,38}(?![\w.-])",
            re.ASCII,
        ),
        re.compile(r"\.[\w-]{6}\.", re.ASCII),  # its timestamp
    ),
    # Mailchimp API keys: 32 hex characters, `-`, the data centre
    # (mailchimp.com/developer/marketing/guides/quick-start/).
    Shape(
        "API_KEY",
        re.compile(r"(?<![\w-])[0-9a-f]{32}-us[0-9]{1,2}(?![\w-])", re.ASCII),
        _on("-us"),
    ),
    # AWS access key ids, upper case as issued.
    Shape(
        "AWS_ACCESS_KEY",
        re.compile(r"(?:AKIA|ASIA)[0-9A-Z]{16}"),
        _on("akia", "asia"),
        prefix="AKIA|ASIA",
    ),
    # An AWS secret access key is 40 base64 characters, like any hash, so it
    # is read only after its own `aws_secret_access_key =`, which may end
    # its line.
    Shape(
        "AWS_SECRET_KEY",
        re.compile(
            r"aws[_-]?secret[_-]?access[_-]?key['\"]?\s*+[=:]\s*+['\"]?"
            r"(?P<secret>[0-9a-zA-Z/+]{40})",
            _I,
        ),
        _on("aws"),
        "secret",
        window="two",
    ),
    # JWTs: each run of JWT characters is tried once, from its first `eyJ`.
    Shape(
        "JWT_TOKEN",
        re.compile(
            r"(?<![A-Za-z0-9_=-])(?>[A-Za-z0-9_=-]*?(?=eyJ))"
            r"(?P<secret>eyJ[A-Za-z0-9_=-]++\.[A-Za-z0-9_=-]++\.?[A-Za-z0-9_.+/=-]*+)",
            _I,
        ),
        _on("eyj"),
        "secret",
    ),
    # `Bearer <token>`: eight or more token characters with a digit, an inner
    # `.`/`_`/`~`/`+`/`/`, or a capital after a lower-case letter; never
    # "the bearer of bad news" or what a `$` opens: a variable, whatever its
    # name (`$oauth2Token`, so `$uperS3cret` too).
    Shape(
        "BEARER_TOKEN",
        re.compile(
            rf"(?:(?<![A-Za-z0-9_])|{ESCAPE_BOUNDARY})bearer[ \t]++(?!HTTP/[0-9])(?P<secret>"
            r"(?!\$[a-z_.$])"
            rf"(?={_BEARER}*?(?:[0-9]|[._~+/](?=[A-Za-z0-9])|(?-i:[a-z][A-Z])))"
            rf"{_BEARER}{{8,}}=*)",
            _I,
        ),
        _on("bearer"),
        "secret",
    ),
    # `Authorization: Basic <base64 user:password>`, and the other schemes a
    # credential follows; the same written as a name and its value (`name:
    # Authorization`, `value: …`).
    Shape(
        "BASIC_AUTH",
        re.compile(
            rf"{_AUTHORIZATION}(?:{_PAIR_SEP}|[ \t]++[\"'])"
            r"(?:basic|token|api-?key)[ \t]++(?P<secret>"
            r"(?=[A-Za-z0-9+/._~-]*(?:[0-9+/]|(?-i:[a-z][A-Z])))"
            r"[A-Za-z0-9+/._~-]{8,}+=*+)",
            _I,
        ),
        _on("authorization"),
        "secret",
        window="two",
    ),
    # The same with no scheme: a value that is one word to its end.
    Shape(
        "BASIC_AUTH",
        re.compile(
            rf"{_AUTHORIZATION}{_PAIR_SEP}(?P<secret>(?=[A-Za-z0-9+/_~-]*[0-9])"
            r"[A-Za-z0-9+/_~-]{8,}+=*+)(?=\\?[\"']|[ \t]*+(?:[\r\n},]|$))",
            _I | re.MULTILINE,
        ),
        _on("authorization"),
        "secret",
        window="two",
    ),
    Shape(
        "K8S_SECRET",
        re.compile(r"k8s[_-]?secret[_-]?[0-9a-fA-F]{32,}", _I),
        _on("k8s"),
        prefix="k8s[_-]?secret[_-]?",
    ),
    # `apikey<hex>` with no separator.
    Shape(
        "API_KEY",
        re.compile(r"api[_-]?key[_-]?[0-9a-fA-F]{32,}", _I),
        _on("api"),
        prefix="api[_-]?key[_-]?",
    ),
)

#: Every fixed-prefix token's prefix, read case-blind: the runbook gate judges
#: what follows the one a span starts with.
TOKEN_PREFIX_RE = re.compile(
    "|".join(dict.fromkeys(s.prefix for s in SHAPES if s.prefix)), re.IGNORECASE
)
