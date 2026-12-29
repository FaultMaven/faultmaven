"""JWT Token Generator Service for OAuth 2.0.

This module provides JWT token generation and validation for OAuth 2.0 flows.
Implements RS256 (RSA + SHA256) for asymmetric signing and stateless validation.

Design:
- Access tokens: Short-lived (15 minutes), stateless JWT tokens
- Refresh tokens: Long-lived (7 days), tracked for revocation
- Token rotation: One-time use refresh tokens (security best practice)
- Revocation tracking: one deployment-wide store, Redis in cloud and the
  ``token_revocations`` table in standalone (#828)
"""

import enum
import logging
import math
import uuid
from abc import ABC, abstractmethod
from datetime import datetime, timedelta, timezone
from typing import (
    Any,
    Awaitable,
    Callable,
    Dict,
    NamedTuple,
    Optional,
    Sequence,
    Tuple,
)

import jwt

from faultmaven.config.deployment_coherence import (
    DeploymentCoherenceError,
    local_auth_refusal_text,
)
from faultmaven.exceptions import EnterpriseUnavailableError, InactiveAccountError
from faultmaven.modules.auth.domain.models.user import User
from faultmaven.modules.auth.exceptions import TokenClientMismatchError
from faultmaven.utils.exception_name import exception_log_name

logger = logging.getLogger(__name__)


def max_revocation_entry_ttl() -> int:
    """Ceiling, in seconds, on how long a revocation entry is held.

    Read from the schema bound on token lifetime rather than restated here, so
    the two cannot drift: if the permitted lifetime grows, the ceiling grows
    with it and an entry still outlives the token it revokes.

    Public because BOTH revocation arms read it: the per-jti entries below, and
    the per-user watermark in ``AuthService._watermark_ttl_seconds`` (#828).
    One ceiling, so the two arms cannot come to disagree about how long a
    revocation lasts.

    Imported inside the call, not at module scope: this module is deliberately
    free of settings imports at import time (see ``resolve_enterprise_claim``).
    """
    from faultmaven.config.settings import MAX_TOKEN_LIFETIME_DAYS

    return MAX_TOKEN_LIFETIME_DAYS * 86400


#: How long a per-jti entry outlives the token it names (#2764). It covers
#: redis-py's retry and socket-timeout budget, which can land a claim after the
#: token's own ``exp``, and clock skew between pods: an entry that lapsed at
#: ``exp`` on one clock leaves the token valid on a lagging one.
REVOCATION_ENTRY_MARGIN_SECONDS = 300


def revocation_entry_ttl(claims: Dict) -> int:
    """Seconds a per-jti entry for these claims is held: the one rule.

    The token's remaining life, rounded up, plus
    ``REVOCATION_ENTRY_MARGIN_SECONDS``, and at least a second. Capped at
    ``max_revocation_entry_ttl()`` so a crafted exp cannot buy multi-year
    storage (#830). A token with no exp never expires on its own, so it gets
    the ceiling, the longest the store holds anything.
    """
    max_ttl = max_revocation_entry_ttl()
    exp = claims.get("exp")
    if not exp:
        return max_ttl
    expires_at = datetime.fromtimestamp(exp, tz=timezone.utc)
    remaining = (expires_at - datetime.now(timezone.utc)).total_seconds()
    return min(max(1, math.ceil(remaining) + REVOCATION_ENTRY_MARGIN_SECONDS), max_ttl)


#: Emitted for a user whose enterprise cannot be resolved under multi-tenant.
#: Falsy, so ``bind_request_enterprise_context`` refuses the request instead of
#: binding a tenant. There is no second chance downstream: ADR-017 forbids
#: deriving the enterprise from ``users.enterprise_id`` at bind time, so a token
#: minted with this value is a dead token by construction — which is the point.
_NO_ENTERPRISE_CLAIM = ""

#: Lifetime of a password-reset token. Declared here because this module is the
#: only thing that signs one; ``user_service`` imports it for the Redis TTL of
#: the matching single-use key, so the token and the key it is redeemed against
#: cannot expire at different times (#959).
PASSWORD_RESET_TOKEN_EXPIRY_HOURS = 1

#: ``type`` claim discriminating a reset token from access/refresh tokens.
PASSWORD_RESET_TOKEN_TYPE = "password_reset"

#: How far into the future a caller's ``state_read_at`` may sit before the
#: mint refuses it. Same-process NTP slew can step the clock back a few
#: hundred milliseconds between capture and mint; a genuinely miswired
#: argument (an expiry, a ``now + lifetime``) is minutes out. 2 seconds
#: separates the two cleanly.
STATE_READ_AT_FUTURE_TOLERANCE_SECONDS = 2


def capture_state_read_at() -> datetime:
    """Capture the pre-read basis for a mint path (#831). THE idiom, one name.

    Call at the ENTRY of the flow that will mint — before its first read of
    any state the claims derive from (the user row, a presented token, a
    hand-off artifact) — and pass the result to the ``generate_*`` mints as
    ``state_read_at``. A greppable symbol so every capture can be audited for
    placement; a caller that instead passes ``datetime.now()`` inline at the
    mint site defeats the straddle protection undetectably, which is why each
    mint path also carries a straddle placement test (see
    ``test_mint_state_read_straddle.py`` section 6).
    """
    return datetime.now(timezone.utc)


def _mint_instant(state_read_at: datetime) -> datetime:
    """Resolve the instant a token's ``iat`` is stamped from (#831).

    ``state_read_at`` is captured by the caller BEFORE its first read of any
    state the claims derive from — the user row, the presented refresh token,
    the basis carried by an authorization code or SSO login payload. Stamping
    ``iat`` from it (rather than from mint-time ``now``) is what ties the
    token to the state it was minted from: the watermark a revocation leaves
    once its write has landed (``AuthService.revoke_user_tokens``'s final
    stamp, #2050) is later than a ``state_read_at`` captured before that, so a
    mint that straddled the revocation carries a basis at or before the
    watermark and dies with it. An ``iat`` of "now" would postdate the
    watermark and survive it, carrying pre-revocation roles or claims.

    ``iat`` ONLY. ``exp`` is stamped from mint-time ``now`` at each mint site:
    revocation consumes nothing from ``exp``, and deriving it from the basis
    taxed every slowly-redeemed two-leg login's real lifetime while
    ``expires_in`` reported the nominal one — and could go negative (a token
    expired at birth, returned as success) under legal config. With the
    split, a token's remaining lifetime at the response is exactly the
    configured one, and a born-dead mint is impossible by construction.

    Returns ``min(state_read_at, now)``: a ``state_read_at`` marginally in
    the future (clock slew between capture and mint) degrades to ``now``,
    which is the *smaller*, more-revocable stamp in that ordering. Beyond
    ``STATE_READ_AT_FUTURE_TOLERANCE_SECONDS`` it refuses instead — a
    far-future value is a miswired caller, and minting from it would quietly
    reopen the straddle this exists to close.

    Raises:
        ValueError: ``state_read_at`` is naive (no tzinfo) or further in the
            future than the tolerance.
    """
    if state_read_at.tzinfo is None:
        raise ValueError(
            "state_read_at must be timezone-aware; capture it with "
            "datetime.now(timezone.utc) before the first auth-state read"
        )
    now = datetime.now(timezone.utc)
    ahead = (state_read_at - now).total_seconds()
    if ahead > STATE_READ_AT_FUTURE_TOLERANCE_SECONDS:
        raise ValueError(
            f"state_read_at is {ahead:.1f}s in the future. Either the caller "
            "passed a derived time (an expiry, now + lifetime) instead of a "
            "pre-read capture, or the wall clock stepped backwards by more "
            "than the tolerance mid-request (NTP step, VM resume) — the "
            "former is a code bug; the latter is transient (though a "
            "single-use flow may need to restart)"
        )
    return min(state_read_at, now)


#: The private claim carrying a token's basis — the instant ``iat`` is stamped
#: from — at full precision (#2050). ``iat`` is whole seconds, so it cannot say
#: whether a mint in the same second as a revocation began before or after it;
#: ``revocation_reason`` compares this instead whenever it is usable.
REVOCATION_BASIS_CLAIM = "fm_basis"


class PasswordResetMint(NamedTuple):
    """A minted reset token, plus what the caller needs to file it.

    ``jti`` and ``subject`` are returned rather than left to be read back out of
    the token, because the only two ways to read them are decoding without
    verifying (which puts a second, unverified claim reader into the codebase)
    or verifying a token this process signed microseconds ago (a mint path
    checking its own output on every request). Neither buys anything the minter
    does not already know.

    A decoy returns one of these too, and its ``subject`` is the random uuid4 it
    was minted with — never an account id. That is what lets the caller file a
    single-use key for every outcome without the store ever holding a row that
    names a real account (#959).
    """

    token: str
    jti: str
    subject: str


class SigningKeyUnavailableError(RuntimeError):
    """The deployment's configured signing key is missing.

    Raised by the builders below rather than deferring to PyJWT, whose error for
    a ``None`` key names neither the setting nor the mode that needed it.
    """


def _password_reset_claims(
    *,
    subject: str,
    email: str,
    issuer: str,
    audience: str,
    state_read_at: datetime,
) -> Dict:
    """Build the claim set for a password-reset token — one shape, one place.

    Shared by the real mint and the enumeration decoy, and by both algorithms.
    A JWT payload is base64, not ciphertext: whoever holds the token reads
    every claim in it, so "indistinguishable" has to mean indistinguishable to
    them. That rules out a marker value in the decoy — the caller supplies the
    address, the caller gets it back, in both cases.

    ``email`` is lowercased so the two paths cannot be told apart by it either:
    account lookup is case-insensitive, so a real token would otherwise carry
    the stored spelling while a decoy carried the submitted one, and the
    difference between them would answer the question the decoy exists to
    refuse. ``.lower()`` and not ``.casefold()`` deliberately — the repository
    matches on ``func.lower()`` in SQL and ``.lower()`` in memory, and
    casefolding would diverge from both on characters like ``ß``. Nothing reads
    this claim — ``reset_password`` uses ``sub`` and ``jti`` — so normalizing
    costs nothing.

    ``sub`` and ``jti`` are the claims that genuinely differ between a real
    token and a decoy (a real ``user_id`` and a tracked jti, vs two fresh
    uuid4s), and neither can distinguish them: all four are uuid4 strings, and
    an id the holder could recognise is one they already had.

    ``iat``/``exp`` are integers (not datetimes) because ``revocation_reason``
    compares ``iat`` against a Unix-timestamp watermark; ``fm_basis`` is the
    same instant at full precision, which it compares when usable (#2050).

    ``state_read_at`` is required on the decoy path too, and the caller passes
    the SAME captured instant to both: the two paths differ in how long the
    account lookup between capture and mint took, and a decoy stamped at mint
    time while a real token is stamped at capture time would let ``iat``
    answer the existence question the decoy refuses (#831). One caveat on the
    record: under a sub-tolerance backward clock step, ``_mint_instant``
    clamps to each branch's own mint-time ``now``, so the two branches stamp
    instants that differ by their post-lookup latency difference — at full
    precision in ``fm_basis``, and in ``iat`` when a second boundary falls
    inside it — a side channel requiring a mid-request clock step, accepted
    rather than engineered around.
    """
    issued_at = _mint_instant(state_read_at)
    # exp from mint-time now, iat from the basis — see _mint_instant.
    expire = datetime.now(timezone.utc) + timedelta(
        hours=PASSWORD_RESET_TOKEN_EXPIRY_HOURS
    )
    return {
        "sub": subject,
        "email": (email or "").strip().lower(),
        "type": PASSWORD_RESET_TOKEN_TYPE,
        "iss": issuer,
        "aud": audience,
        "iat": int(issued_at.timestamp()),
        REVOCATION_BASIS_CLAIM: issued_at.timestamp(),
        "exp": int(expire.timestamp()),
        "jti": str(uuid.uuid4()),
    }


def refuse_non_ascii_token(token: str) -> None:
    """Refuse a token that is not ASCII as malformed, before PyJWT reads it.

    A compact JWS is ASCII. PyJWT 2.15.1 encodes a ``str`` token to UTF-8
    outside its own ``try`` (``api_jws.py`` ``_load``), so a lone surrogate
    raises ``UnicodeEncodeError``, which no ``InvalidTokenError`` clause judges:
    an unauthenticated 500 on the refresh routes (#2165).

    Raises:
        jwt.DecodeError: The token is not ASCII.
    """
    if isinstance(token, str) and not token.isascii():
        raise jwt.DecodeError("Token is not ASCII")


def _require_password_reset_type(claims: Dict) -> Dict:
    """Refuse a verified token that was not minted as a reset token.

    Raises ``jwt.InvalidTokenError`` — the class every other rejection on this
    path already raises — so a caller has exactly one thing to catch and cannot
    accidentally treat "wrong type" as success.
    """
    token_type = claims.get("type")
    if token_type != PASSWORD_RESET_TOKEN_TYPE:
        raise jwt.InvalidTokenError(
            f"Expected a {PASSWORD_RESET_TOKEN_TYPE} token, got {token_type!r}"
        )
    return claims


def account_may_hold_credentials(user) -> bool:
    """Whether this account is allowed to hold live tokens. THE rule, one copy.

    Before this existed the rule was written six times across five modules in
    three different spellings — and two mint paths (``POST /auth/login`` and
    ``POST /auth/register``, via ``auth.py``) had no copy at all, so a
    deactivated account could log straight back in. That is the predictable end
    state of a rule with no home: each new mint path re-derives it, and one
    eventually does not.

    **Scope, stated precisely.** ``_refuse_if_deactivated`` enforces this at
    every ``IJWTTokenGenerator`` mint, which is every path that signs from a user
    object — and, since #853, every path that signs at all. ``AuthService`` used
    to carry a second, independent signing surface that took a subject id and
    never saw an account, which this predicate could not reach; it was dead and
    is gone, so the coverage claim here is now unqualified. It stays qualified in
    one direction only: a *new* mint that does not go through
    ``IJWTTokenGenerator`` would be outside it again.

    ``is_active`` alone is sufficient and complete for users.
    ``user_service.deactivate_user`` is the only writer of ``users.deleted_at``
    and it clears ``is_active`` in the same operation, so there is no state where
    a user is soft-deleted but still active. (``sso_login_service`` additionally
    tests ``deleted_at``; that stays as belt-and-braces, and it also guards
    *organizations*, which this does not cover.)

    **Absence refuses.** An earlier version permitted it, on the reasoning that
    every user type on a mint path declares ``is_active`` so absence must mean
    "not a user object". That premise was false: ``AuthenticatedUser`` — the auth
    module's own request-path type, carrying ``user_id``, ``organization_id`` and
    ``roles`` — has no such field, because it is rebuilt from JWT claims and
    genuinely does not know whether the account is still live. It is one refactor
    away from a mint call, where permit-on-absence would have signed silently.

    Adding the field to that type would be worse: it would assert liveness the
    token cannot know. So the flag must be *present and true*. The failure mode
    of refusing is a loud, immediate lockout on a path that forgot to load the
    account — which is the direction an auth gate should fail, and is detectable
    in a way a silently-minted credential is not.
    """
    return bool(getattr(user, "is_active", False))


def _refuse_if_deactivated(user, token_kind: str) -> None:
    """Chokepoint enforcement — every mint path in the process funnels here.

    Placed in the generator rather than asked of each caller for the reason in
    ``account_may_hold_credentials``: a rule that callers must remember is a rule
    that will eventually be forgotten. Callers keep their own checks so they can
    return protocol-correct errors, but correctness no longer depends on them
    having one. Access and refresh mints also refuse a retired enterprise, in
    ``_tenancy_claims`` (#3222).
    """
    if account_may_hold_credentials(user):
        return
    user_id = getattr(user, "user_id", "<unknown>")
    logger.warning(
        "Refusing to mint a token for a deactivated account",
        extra={"user_id": user_id, "token_kind": token_kind},
    )
    # The id stays in the log, not in the message. The 403 handler echoes
    # ``str(exc)`` to the client, and POST /auth/login reaches this while still
    # unauthenticated — interpolating the id would hand an anonymous caller the
    # internal UUID of an account it just guessed the credentials for.
    raise InactiveAccountError("This account is deactivated")


def resolve_enterprise_claim(user: User) -> str:
    """Resolve a user's ``enterprise_id`` claim — the token's ISOLATION input.

    Minted from ``users.enterprise_id``, which is NOT NULL and is the account's
    one anchor (ADR-017 D3). This is the only isolation input the request path
    has: ``bind_request_enterprise_context`` reads the claim and has no fallback
    to the user row, so a token minted without it is refused on every call.

    Single-tenant: an unanchored account *is* the Standalone deployment's sole
    tenant, so the sentinel enterprise is the correct claim.

    Multi-tenant: the Standalone sentinel is **not a tenant** — it identifies the
    single-tenant deployment, and the global-KB write policy keys on it. So under
    multi it is rejected wherever it appears, whether the account arrived with no
    enterprise at all or carrying a sentinel some upstream default invented
    (``DevUser.__post_init__`` stamps it on every user the ``DatabaseUserStore``
    loads). Either way the claim is left empty and the request fails closed
    rather than silently pooling tenants.

    Args:
        user: User the token is being minted for.

    Returns:
        The enterprise id to put in the claim, or ``""`` when the deployment is
        multi-tenant and the account carries no enterprise of its own.
    """
    # Deferred: tenancy config pulls in settings, which must not be imported at
    # auth-module import time.
    from faultmaven.config.constants import STANDALONE_ENTERPRISE_ID
    from faultmaven.config.tenant_context import usable_tenant_id
    from faultmaven.providers.tenancy.factory import (
        BUILTIN_MULTI,
        requested_tenant_provider,
    )

    enterprise_id = getattr(user, "enterprise_id", None)

    if requested_tenant_provider() != BUILTIN_MULTI:
        # Single-tenant: the sentinel is the right answer for an unanchored
        # account.
        return enterprise_id or STANDALONE_ENTERPRISE_ID

    # ``usable_tenant_id`` decides "is this a real tenant?" for the request
    # front door, the route dependency and every degrading read path. The mint
    # asked the same question with its own inline copy of the rule — two
    # spellings of one predicate, which is one more than can be kept in step.
    usable = usable_tenant_id(enterprise_id)
    if not usable:
        logger.warning(
            "Minting a token with no enterprise claim: user %s carries no "
            "enterprise under multi-tenant (%s); the request will be refused.",
            getattr(user, "user_id", "<unknown>"),
            "sentinel enterprise" if enterprise_id else "no enterprise",
        )
        return _NO_ENTERPRISE_CLAIM

    return usable


#: How the mint learns which organizations an account belongs to.
#:
#: ``(user_id, enterprise_id) -> organizations``. The enterprise is a parameter
#: because the read is tenant-scoped and **no mint path is authenticated**:
#: ``/auth/login``, ``/auth/refresh``, the OAuth token exchange and the SSO
#: exchange all arrive without an ``Authorization`` header, so the global
#: ``bind_request_enterprise_context`` dependency has bound the NON-tenant
#: sentinel by the time any of them mints. A membership read under that binding
#: matches no row PostgreSQL RLS would show, so whoever implements this has to
#: bind the enterprise itself — see the adapter in the composition root.
#:
#: Absent entirely means nothing is consulted, which is what keeps standalone
#: (no organization row exists there at all, ADR-017 D8) and every existing
#: construction site behaving exactly as they did before this existed.
OrganizationResolver = Callable[[str, str], Awaitable[Sequence[Any]]]


def resolve_billing_organization(
    user: User,
    *,
    enterprise_claim: str,
    organizations: Optional[Sequence[Any]] = None,
) -> Optional[str]:
    """Resolve the ``organization_id`` claim — BILLING context, nothing more.

    **The one place that decides what goes in the claim.** Every mint path goes
    through ``_tenancy_claims`` and every one of those goes through here, so a
    rule added here is a rule the whole deployment mints under. Resolving per
    call site instead would be the migration-with-many-writers mistake with
    thirteen writers.

    Under ADR-017 D2 the organization answers "who pays for this account?" and
    decides nothing about visibility. So this invents nothing and defaults to
    nothing: an account in no organization gets ``None``, the claim is omitted,
    and every consumer reads "no organization" rather than a sentinel it might
    later mistake for a tenant.

    **No usable enterprise, no organization** — checked first, and above both
    inputs below. It is a property of the *token*, not of either source, so
    neither a read nor an attached value can get past it.

    Two inputs, in strict precedence:

    * ``organizations`` — the account's memberships, as read from
      ``organization_members``. This is authoritative when present, **including
      when it is empty**: the table is where membership lives (D5), so "no rows"
      is the positive answer "nobody pays for this account", not a failure to
      find out.
    * the organization attached to ``user`` — consulted only when nothing was
      read (``organizations is None``), which is every deployment where an
      organization cannot exist (see ``create_billing_organization_resolver``).
      Nothing ever *originates* a value there; the OAuth token exchange and
      ``/auth/refresh`` re-attach what the previous token carried, which is how
      a claim survives a rotation.

    Rules on the authoritative arm, all of which omit rather than guess:

    1. **Same enterprise only**, applied *before* counting. The organization
       must belong to the enterprise whose id is going into the *same token*;
       ``tenant_scope._validated_billing_organization`` re-checks this when the
       token is presented, so a claim failing it would be minted only to be
       dropped at bind time — visible as nothing at all.
    2. **At most one organization** (D5), counted over what rule 1 left. More
       than one is a data defect, not a choice to make: logged and refused.
       Counting before scoping would instead refuse the *innocent* account that
       merely carries one stale row in another enterprise.
    3. **Active only.** A deactivated organization must not bill, and must not
       uncap: with no ``daily_turn_cap`` override an organization is uncapped,
       so minting its claim would make deactivation *raise* the members'
       ceiling. The repository's list filters ``deleted_at`` only, so this gate
       lives here.
    4. **Absence is the answer.** No membership omits the key. Never a sentinel,
       never an empty string.

    Args:
        user: User the token is being minted for.
        enterprise_claim: The ``enterprise_id`` going into the same token, which
            an organization must belong to. Required rather than defaulted: a
            caller that omitted it would silently take the falsy path and get
            ``None`` for every account.
        organizations: The account's memberships, or ``None`` when none were
            read. See the precedence above.

    Returns:
        The billing organization id, or ``None`` when the account is in none.
    """
    # FIRST, and above the attached-value arm: an account with no usable
    # enterprise gets no organization, whichever input it came from. Such an
    # account is already minting a dead token (see _NO_ENTERPRISE_CLAIM), and a
    # token naming an organization beside an empty enterprise is the exact
    # shape this contract forbids. Below the attached arm this rule was
    # unreachable, because a falsy enterprise also means nothing was read: the
    # re-attached value on a refresh then minted precisely that token.
    if not enterprise_claim:
        return None

    if organizations is None:
        return getattr(user, "organization_id", None) or None

    # SCOPE FIRST, THEN COUNT. Counting the raw result would let one stale
    # membership in another enterprise suppress a legitimate in-scope claim —
    # refusing the wrong account, which is still a refusal but not the one
    # ADR-017 D5 is about. What D5 bounds is how many organizations bill an
    # account *within its own enterprise*, so that is what is counted.
    owned = [
        organization
        for organization in organizations
        if getattr(organization, "organization_id", None)
        and getattr(organization, "enterprise_id", None) == enterprise_claim
    ]

    if not owned:
        if organizations:
            # Everything the account has is out of scope. Silence here would
            # lose the signal the pre-scoping order used to give: an account
            # whose only membership names another enterprise gets no claim, and
            # that is worth saying rather than looking like "no membership".
            logger.error(
                "Omitting the billing organization claim for user %s: all %d "
                "membership(s) name another enterprise than the one being "
                "minted (%s). The request binder would drop such a claim "
                "anyway.",
                getattr(user, "user_id", "<unknown>"),
                len(organizations),
                enterprise_claim,
            )
        return None

    if len(owned) > 1:
        logger.error(
            "Omitting the billing organization claim for user %s: %d "
            "memberships in enterprise %s, and ADR-017 D5 allows at most one. "
            "This is a data defect in organization_members; the mint will not "
            "guess which one pays.",
            getattr(user, "user_id", "<unknown>"),
            len(owned),
            enterprise_claim,
        )
        return None

    organization = owned[0]

    # A deactivated organization must not bill, and must not UNCAP either.
    # An organization with no ``daily_turn_cap`` override is uncapped
    # (SOURCE_COMPANY_UNCAPPED), so minting the claim for a deactivated
    # organization would remove its members' turn cap rather than stop them —
    # deactivation would raise the ceiling it is meant to lower. The
    # repository's list filters ``deleted_at`` only, so the gate belongs here.
    # Absent means refused: the domain model always carries the field, so a
    # missing one is an unknown, and the restrictive answer is the safe one.
    if not getattr(organization, "is_active", False):
        logger.warning(
            "Omitting the billing organization claim for user %s: "
            "organization %s is not active.",
            getattr(user, "user_id", "<unknown>"),
            getattr(organization, "organization_id", "<unknown>"),
        )
        return None

    return getattr(organization, "organization_id")


async def _resolve_memberships(
    user: User,
    enterprise_claim: str,
    resolve_organizations: Optional[OrganizationResolver],
) -> Optional[Sequence[Any]]:
    """Read the account's memberships, or answer that none were read.

    ``None`` means *nothing was consulted* — no resolver is wired, or there is
    no enterprise to scope the read to — and leaves
    ``resolve_billing_organization`` on its attached-value arm.

    A lookup that **raises** returns the empty sequence, not ``None``. The
    question was asked and did not answer, so the mint must neither fall back to
    a value riding on the user object nor let the failure reach the caller: this
    runs on every login and every refresh, and a token store blip must not take
    sign-in down. Omitting the claim meters the account to itself instead of to
    an organization, which is the restrictive direction and the one an operator
    can see — a capped account that should be pooled, rather than an uncapped
    pool nobody authorised.
    """
    if resolve_organizations is None or not enterprise_claim:
        return None

    user_id = getattr(user, "user_id", None)
    if not user_id:
        # Nothing was asked, so the answer is "not consulted" — not the
        # authoritative empty one. Returning () here would have contradicted
        # the contract three lines above and silently overridden an attached
        # value with a read that never happened.
        return None

    try:
        return await resolve_organizations(user_id, enterprise_claim)
    except Exception as exc:  # noqa: BLE001 - the direction is what matters
        logger.warning(
            "Omitting the billing organization claim for user %s: the "
            "membership lookup could not run (%s)",
            user_id,
            type(exc).__name__,
        )
        return ()


async def _refuse_if_enterprise_retired(user: User, enterprise_claim: str) -> None:
    """Refuse a mint into a retired enterprise: one row read, multi-tenant only.

    Single-tenant has no retirement and its claim is the sentinel, so it reads
    nothing. The predicate passes an empty claim and a failed lookup
    (``enterprise_id_is_usable``).

    Raises:
        EnterpriseUnavailableError: The enterprise row is soft-deleted or gone.
    """
    from faultmaven.infrastructure.persistence.enterprise_liveness import (
        enterprise_id_is_usable,
    )
    from faultmaven.providers.tenancy.factory import (
        BUILTIN_MULTI,
        requested_tenant_provider,
    )

    if requested_tenant_provider() != BUILTIN_MULTI:
        return
    if await enterprise_id_is_usable(enterprise_claim):
        return
    logger.warning(
        "Refusing to mint a token into a retired or missing enterprise",
        extra={"user_id": getattr(user, "user_id", "<unknown>")},
    )
    # No id in the message: the 403 handler echoes ``str(exc)``.
    raise EnterpriseUnavailableError(
        "The enterprise this account belongs to is no longer available."
    )


def _service_claims(user: User) -> Dict[str, str]:
    """The integration a service account serves, for an access token.

    Present only for an account that serves one (``users.service_channel``,
    ADR-017 D6), so a person's token is unchanged. The rate limiter reads it to
    size the account's allowance without a database read per request. It grants
    nothing: no authorization decision may read it.
    """
    channel = getattr(user, "service_channel", None)
    return {"service_channel": channel} if isinstance(channel, str) else {}


async def _tenancy_claims(
    user: User,
    resolve_organizations: Optional[OrganizationResolver] = None,
) -> Dict[str, str]:
    """The two tenancy claims, together, so no mint path can emit one alone.

    ``enterprise_id`` is always present (the binder refuses a token without it,
    and a mint that silently dropped it would be indistinguishable from a
    deactivated deployment). ``organization_id`` is present only when there is
    an organization: absence *is* the "no organization" answer.

    The enterprise claim is resolved first and handed to the organization
    resolution, so the two claims are consistent by construction: the token
    cannot name an organization of an enterprise it does not also name.

    It is also the enterprise-liveness chokepoint, beside
    ``_refuse_if_deactivated`` and for its reason (#3222): every access and
    refresh mint runs this step, so a retired enterprise mints nothing unless
    the liveness read fails, which allows the mint. It runs before
    ``_refuse_if_deactivated``, so a caller that does not translate it answers a
    deactivated account of a retired enterprise with the enterprise refusal.
    """
    enterprise_claim = resolve_enterprise_claim(user)
    await _refuse_if_enterprise_retired(user, enterprise_claim)
    claims: Dict[str, str] = {"enterprise_id": enterprise_claim}
    organizations = await _resolve_memberships(
        user, enterprise_claim, resolve_organizations
    )
    organization_id = resolve_billing_organization(
        user, enterprise_claim=enterprise_claim, organizations=organizations
    )
    if organization_id:
        claims["organization_id"] = organization_id
    return claims


class IJWTTokenGenerator(ABC):
    """Interface for JWT token generation and validation.

    This abstraction allows for different signing strategies (RS256, HS256)
    and different revocation backends (Redis, PostgreSQL, in-memory).
    """

    @abstractmethod
    async def generate_access_token(
        self, user: User, *, state_read_at: datetime
    ) -> str:
        """Generate short-lived access token (15 minutes).

        Args:
            user: User to generate token for
            state_read_at: Instant captured by the caller BEFORE its first
                read of any state these claims derive from (the user row, a
                presented token, an authorization code). ``iat`` and
                ``fm_basis`` are stamped from it (``exp`` from mint time), so
                a mint whose reads straddled a revocation carries a basis at or
                before the watermark and dies with it (#831, #2050). Required
                with no default: a mint path that forgets it fails loudly
                instead of silently reopening the straddle.

        Returns:
            JWT access token string
        """
        ...

    @abstractmethod
    async def generate_token_pair(
        self, user: User, *, state_read_at: datetime, client_id: Optional[str] = None
    ) -> Tuple[str, str]:
        """Mint an access + refresh token from ONE tenancy resolution.

        Callers minting BOTH tokens must use this rather than calling the two
        generators in sequence: sequential calls resolve the billing
        organization twice, and a membership write or a transient failure
        between them splits the pair irrecoverably. See the implementations.

        Args:
            user: User to mint the pair for.
            state_read_at: See ``generate_access_token`` (#831).
            client_id: The OAuth client the refresh half is bound to, written
                as its ``client_id`` claim only when it is a ``str`` (#2750).

        Returns:
            ``(access_token, refresh_token)``.
        """
        ...

    @abstractmethod
    async def generate_refresh_token(
        self, user: User, *, state_read_at: datetime, client_id: Optional[str] = None
    ) -> str:
        """Generate long-lived refresh token (7 days).

        Args:
            user: User to generate token for
            state_read_at: See ``generate_access_token`` — same contract,
                same reason (#831).
            client_id: See ``generate_token_pair`` (#2750).

        Returns:
            JWT refresh token string
        """
        ...

    @abstractmethod
    async def generate_password_reset_token(
        self, user: User, *, state_read_at: datetime
    ) -> PasswordResetMint:
        """Generate a single-use password-reset token (1 hour).

        Signed with the same key as every other token this deployment mints —
        the reason this method exists here at all. ``UserService`` used to sign
        reset tokens itself, reaching into ``AuthService._private_key`` and
        pairing it with the configured ``jwt_algorithm``; with
        ``JWT_ALGORITHM=HS256`` that is an RSA PEM handed to an HMAC signer,
        which PyJWT refuses outright (#959). An implementation holds its own
        key and cannot make that pairing.

        Args:
            user: Account the reset is for. A deactivated one is refused at the
                same chokepoint as an access-token mint.
            state_read_at: See ``generate_access_token``. Reset tokens are
                watermark-checked at redemption (#829), so a reset mint that
                straddles a revoke-all must die with it like any other token
                (#831).

        Returns:
            The signed token and its ``jti``, so the caller can file the
            single-use key without reading claims back off the token.

        Raises:
            InactiveAccountError: The account may not hold live credentials.
        """
        ...

    @abstractmethod
    async def generate_dummy_reset_token(
        self, email: str, *, state_read_at: datetime
    ) -> PasswordResetMint:
        """Generate an enumeration decoy for a request that mints nothing.

        Same claim shape, same claim VALUES bar ``sub``/``jti``, same key and
        same algorithm as a real reset token — so "this address has no
        account", "this account is deactivated" and "here is your link" are one
        observable to whoever receives the token. That is why the requested
        address is a parameter: a payload is base64, and a decoy carrying a
        marker address announces itself to anyone who decodes it.

        (No HTTP route reaches this flow today — ``request_password_reset`` has
        no endpoint and no caller outside tests. The property is maintained
        because the flow is maintained, not because a form is live.)

        The token verifies; it simply names a subject that does not exist, and
        is refused at redemption like any other unusable link.

        Returns a mint, not a bare token, so the caller can file a single-use
        key for a decoy exactly as it does for a real token. The alternative —
        writing to the store only on the real branch — makes a store outage an
        existence oracle, which is the enumeration the decoy exists to prevent.

        Args:
            email: The address the caller asked about, echoed into the claims.
            state_read_at: The SAME instant the caller would pass to the real
                mint — captured before the account lookup, on both branches.
                A decoy stamped at mint time while a real token is stamped at
                capture time would let ``iat`` carry the lookup's latency and
                answer the existence question (#831).

        Returns:
            The signed token, its ``jti``, and the random subject it names.
        """
        ...

    @abstractmethod
    async def verify_password_reset_token(self, token: str) -> Dict:
        """Verify a password-reset token's signature, issuer, audience and type.

        Revocation and single-use consumption are deliberately NOT checked here:
        both are storage-coupled policy owned by ``UserService`` (the shared
        revocation store and the one-time Redis key). This method answers only
        "did this deployment sign this, as a reset token, and is it still
        within its hour".

        Args:
            token: JWT reset token

        Returns:
            The verified claims.

        Raises:
            jwt.InvalidTokenError: Malformed (not ASCII included), bad
                signature, wrong issuer/audience, expired, or not a
                ``password_reset`` token.
        """
        ...

    @abstractmethod
    async def validate_access_token(self, token: str) -> Optional[Dict]:
        """Validate access token and return payload.

        Args:
            token: JWT access token

        Returns:
            Token payload if valid, None otherwise. A store read failure or
            any other unexpected exception propagates, never ``None`` (#2165).
        """
        ...

    @abstractmethod
    async def validate_refresh_token(self, token: str) -> Optional[Dict]:
        """Validate refresh token and check revocation status.

        Args:
            token: JWT refresh token

        Returns:
            Token payload if valid and not revoked, None otherwise. A store
            read failure or any other unexpected exception propagates, never
            ``None`` (#2165).
        """
        ...

    @abstractmethod
    async def revoke_access_token(
        self, token: str, *, client_id: Optional[str]
    ) -> None:
        """Revoke access token (add to revocation list).

        Implementations record nothing for a token this deployment did not
        sign: the OAuth revoke endpoint is unauthenticated (RFC 7009), so the
        signature is what stands between a caller and the store (#830).

        Args:
            token: JWT access token to revoke
            client_id: The requesting client, when the request names one. A
                token naming another client raises ``TokenClientMismatchError``
                and is not revoked (RFC 7009 §2.1, #2765).
        """
        ...

    @abstractmethod
    async def revoke_refresh_token(
        self, token: str, *, client_id: Optional[str]
    ) -> None:
        """Revoke refresh token (prevent future use).

        Implementations record nothing for a token this deployment did not
        sign — see ``revoke_access_token``, which also describes ``client_id``.

        Args:
            token: JWT refresh token to revoke
            client_id: See ``revoke_access_token`` (#2765).
        """
        ...

    @abstractmethod
    async def claim_refresh_token(self, claims: Dict) -> "RefreshClaim":
        """Redeem a refresh token once: revoke it only if nobody has (#2764).

        The rotation step of both refresh paths, after the new pair is minted.
        ``claims`` is what ``validate_refresh_token`` returned: the claim
        neither decodes nor checks expiry again, so a token that validated is
        claimable. Only the caller answered ``RefreshClaim.CLAIMED`` may
        deliver its pair; claims with no ``jti`` are never claimed.

        Raises:
            Exception: Store write failures propagate, as on the revoke path.
        """
        ...


class RS256JWTTokenGenerator(IJWTTokenGenerator):
    """JWT token generator using RS256 (RSA + SHA256).

    Uses asymmetric signing for stateless token validation:
    - Private key for signing (server-side only)
    - Public key for validation (any service can validate without the private key)

    Token Structure (identical to HS256):
    - Access Token: {sub, username, email, roles, scopes, enterprise_id,
      organization_id,
                     exp, iat, iss, aud, jti, type: "access", auth_mode: "oauth"}
    - Refresh Token: {sub, exp, iat, iss, aud, jti, type: "refresh"}
    """

    def __init__(
        self,
        private_key: str,
        public_key: str,
        revocation_store,  # ITokenRevocationStore
        access_token_expire_minutes: int,
        refresh_token_expire_days: int,
        issuer: str,
        audience: str,
        resolve_organizations: Optional[OrganizationResolver] = None,
    ):
        """Initialize JWT token generator.

        Lifetimes are explicit parameters rather than a settings object so that
        which settings half the caller holds can never decide a token's
        lifetime (#888). The same holds for ``issuer``/``audience`` (#938).
        None of the four has a local default to fall back to, so a construction
        site that forgets to wire the configured value fails at construction
        instead of minting a plausible-looking one.

        Args:
            private_key: RSA private key (PEM format) for signing
            public_key: RSA public key (PEM format) for validation
            revocation_store: Token revocation tracking storage
            access_token_expire_minutes: Access token lifetime, in minutes
                (``JWT_ACCESS_TOKEN_EXPIRY_MINUTES``)
            refresh_token_expire_days: Refresh token lifetime, in DAYS
                (``JWT_REFRESH_TOKEN_EXPIRY_DAYS``)
            issuer: JWT issuer (iss claim) — ``JWT_ISSUER``
            audience: JWT audience (aud claim) — ``JWT_AUDIENCE``
            resolve_organizations: How to read the account's organization
                memberships for the billing claim, or ``None`` to resolve no
                claim at all. Defaulted so that a generator built without one
                mints exactly what it minted before the resolver existed —
                which is the standalone path and every test that constructs a
                generator directly. See ``OrganizationResolver``.
        """
        self.private_key = private_key
        self.public_key = public_key
        self.revocation_store = revocation_store
        self.access_token_expire_minutes = access_token_expire_minutes
        self.refresh_token_expire_days = refresh_token_expire_days
        self.issuer = issuer
        self.audience = audience
        self._resolve_organizations = resolve_organizations

    async def generate_access_token(
        self, user: User, *, state_read_at: datetime
    ) -> str:
        """Generate RS256-signed access token.

        Token Claims (per iam-design.md):
        - sub: user_id (subject)
        - username: user's username
        - email: user's email
        - roles: user roles list
        - scopes: OAuth scopes
        - enterprise_id: the enterprise the account is anchored to (isolation)
        - organization_id: the organization that pays for the account (billing;
          omitted when the account is in none)
        - exp: expiration timestamp
        - iat: issued at timestamp
        - iss: the configured issuer (``JWT_ISSUER``)
        - aud: the configured audience (``JWT_AUDIENCE``)
        - jti: JWT ID (for revocation tracking)
        - type: "access" (token type discriminator)
        - auth_mode: "oauth" (authentication mode)

        Args:
            user: User to generate token for
            state_read_at: See interface (#831)

        Returns:
            JWT access token string
        """
        return self._sign_access_token(
            user,
            state_read_at,
            await _tenancy_claims(user, self._resolve_organizations),
        )

    async def generate_token_pair(
        self, user: User, *, state_read_at: datetime, client_id: Optional[str] = None
    ) -> Tuple[str, str]:
        """Mint an access + refresh token from ONE tenancy resolution.

        **The way to mint a pair.** Calling the two generators in sequence
        resolves the billing organization twice, in two transactions at two
        instants, and that is a correctness bug before it is a cost: a
        membership written between the two reads, or a transient failure
        hitting only one of them, splits the pair into an access token that
        names the organization and a refresh token that does not. The refresh
        token is the ONLY carrier of the claim across rotation, so the split
        does not heal — the next rotation mints from the half that lost it and
        the attribution is gone permanently and silently. Resolving once also
        halves the hot-path cost, but that is the smaller half of the reason.

        Args:
            user: User to mint the pair for.
            state_read_at: See interface (#831) — the SAME basis for both
                halves, which is the other thing a split pair loses.

        Returns:
            ``(access_token, refresh_token)``.
        """
        tenancy = await _tenancy_claims(user, self._resolve_organizations)
        return (
            self._sign_access_token(user, state_read_at, tenancy),
            self._sign_refresh_token(user, state_read_at, tenancy, client_id),
        )

    def _sign_access_token(
        self, user: User, state_read_at: datetime, tenancy: Dict[str, str]
    ) -> str:
        """Sign one access token from ALREADY-RESOLVED tenancy claims.

        Split from the public method so ``generate_token_pair`` can mint
        both halves from a single resolution — see its docstring for why
        resolving twice is a correctness bug and not merely a cost.
        """
        _refuse_if_deactivated(user, "access")

        issued_at = _mint_instant(state_read_at)
        # exp from mint-time now, iat from the basis — see _mint_instant.
        expires_at = datetime.now(timezone.utc) + timedelta(
            minutes=self.access_token_expire_minutes
        )

        jti = str(uuid.uuid4())

        payload = {
            "sub": user.user_id,
            "username": user.username,
            "email": user.email if hasattr(user, "email") else "",
            **tenancy,
            **_service_claims(user),
            "roles": user.roles if hasattr(user, "roles") else ["user"],
            "scopes": [
                "openid",
                "profile",
                "email",
                "cases:read",
                "cases:write",
                "knowledge:read",
            ],
            "exp": expires_at,
            "iat": issued_at,
            REVOCATION_BASIS_CLAIM: issued_at.timestamp(),
            "iss": self.issuer,
            "aud": self.audience,
            "jti": jti,
            "type": "access",
            "auth_mode": "oauth",
        }

        token = jwt.encode(
            payload,
            self.private_key,
            algorithm="RS256",
        )

        logger.info(
            "JWT access token generated",
            extra={
                "user_id": user.user_id,
                "username": user.username,
                "jti": jti,
                "expires_in_minutes": self.access_token_expire_minutes,
            },
        )
        return token

    async def generate_refresh_token(
        self, user: User, *, state_read_at: datetime, client_id: Optional[str] = None
    ) -> str:
        """Generate RS256-signed refresh token.

        Token Claims:
        - sub: user_id (subject)
        - exp: expiration timestamp (7 days)
        - iat: issued at timestamp
        - jti: JWT ID (for revocation tracking)
        - type: "refresh" (token type discriminator)
        - enterprise_id: the enterprise the refreshed session is isolated to
        - organization_id: the organization that pays for it (omitted when none)

        Both tenancy claims ride the refresh token because rotation is the only
        thing that carries them across an access token's lifetime: the user
        store's model has no organization column, so `/auth/refresh` would
        otherwise re-mint an org-less pair and lose the billing context (#869).
        The enterprise rides it for a stronger reason — it is the isolation
        input, and a refreshed pair without it is a dead credential.

        Args:
            user: User to generate token for
            state_read_at: See interface (#831)

        Returns:
            JWT refresh token string
        """
        return self._sign_refresh_token(
            user,
            state_read_at,
            await _tenancy_claims(user, self._resolve_organizations),
            client_id,
        )

    def _sign_refresh_token(
        self,
        user: User,
        state_read_at: datetime,
        tenancy: Dict[str, str],
        client_id: Optional[str] = None,
    ) -> str:
        """Sign one refresh token from ALREADY-RESOLVED tenancy claims.

        Split from the public method so ``generate_token_pair`` can mint
        both halves from a single resolution — see its docstring for why
        resolving twice is a correctness bug and not merely a cost.
        """
        _refuse_if_deactivated(user, "refresh")

        issued_at = _mint_instant(state_read_at)
        # exp from mint-time now, iat from the basis — see _mint_instant.
        expires_at = datetime.now(timezone.utc) + timedelta(
            days=self.refresh_token_expire_days
        )

        jti = str(uuid.uuid4())

        payload = {
            "sub": user.user_id,
            "exp": expires_at,
            "iat": issued_at,
            REVOCATION_BASIS_CLAIM: issued_at.timestamp(),
            "iss": self.issuer,
            "aud": self.audience,
            "jti": jti,
            "type": "refresh",
            **tenancy,
        }
        if isinstance(client_id, str):
            # The client this token was issued to (#2750), compared at the
            # OAuth refresh grant and carried by every rotation.
            payload["client_id"] = client_id

        token = jwt.encode(
            payload,
            self.private_key,
            algorithm="RS256",
        )

        logger.info(
            "JWT refresh token generated",
            extra={
                "user_id": user.user_id,
                "jti": jti,
                "expires_in_days": self.refresh_token_expire_days,
            },
        )
        return token

    async def generate_password_reset_token(
        self, user: User, *, state_read_at: datetime
    ) -> PasswordResetMint:
        """Generate an RS256-signed password-reset token (see interface).

        Args:
            user: Account the reset is for
            state_read_at: See interface (#831)

        Returns:
            The signed token and its ``jti``
        """
        _refuse_if_deactivated(user, PASSWORD_RESET_TOKEN_TYPE)

        claims = _password_reset_claims(
            subject=user.user_id,
            email=getattr(user, "email", "") or "",
            issuer=self.issuer,
            audience=self.audience,
            state_read_at=state_read_at,
        )
        token = jwt.encode(claims, self.private_key, algorithm="RS256")

        logger.info(
            "Password reset token generated",
            extra={"user_id": user.user_id, "jti": claims["jti"]},
        )
        return PasswordResetMint(token=token, jti=claims["jti"], subject=claims["sub"])

    async def generate_dummy_reset_token(
        self, email: str, *, state_read_at: datetime
    ) -> PasswordResetMint:
        """Generate an RS256-signed enumeration decoy (see interface).

        Args:
            email: The address the caller asked about
            state_read_at: See interface (#831)

        Returns:
            The signed token, its ``jti``, and the random subject it names
        """
        claims = _password_reset_claims(
            subject=str(uuid.uuid4()),
            email=email,
            issuer=self.issuer,
            audience=self.audience,
            state_read_at=state_read_at,
        )
        return PasswordResetMint(
            token=jwt.encode(claims, self.private_key, algorithm="RS256"),
            jti=claims["jti"],
            subject=claims["sub"],
        )

    async def verify_password_reset_token(self, token: str) -> Dict:
        """Verify an RS256-signed reset token using the public key.

        Args:
            token: JWT reset token

        Returns:
            The verified claims

        Raises:
            jwt.InvalidTokenError: Token is not a valid reset token.
        """
        refuse_non_ascii_token(token)
        claims = jwt.decode(
            token,
            self.public_key,
            algorithms=["RS256"],
            issuer=self.issuer,
            audience=self.audience,
        )
        return _require_password_reset_type(claims)

    async def validate_access_token(self, token: str) -> Optional[Dict]:
        """Validate access token using public key.

        Verification:
        1. Signature verification (RS256)
        2. Expiration check
        3. Token type check (must be "access")
        4. Revocation check (jti and per-user watermark)

        Args:
            token: JWT access token

        Returns:
            Token payload if valid, None otherwise.
            A store read failure or any other unexpected exception
            propagates, never ``None`` (#2165).
        """
        try:
            refuse_non_ascii_token(token)
            # Decode and verify token
            payload = jwt.decode(
                token,
                self.public_key,
                algorithms=["RS256"],
                audience=self.audience,
                issuer=self.issuer,
                options={"verify_exp": True},
            )

            # Verify token type
            if payload.get("type") != "access":
                logger.warning(
                    "JWT validation failed: invalid token type",
                    extra={
                        "expected_type": "access",
                        "actual_type": payload.get("type"),
                        "user_id": payload.get("sub"),
                    },
                )
                return None

            # Check revocation status (per-token jti and per-user watermark)
            jti = payload.get("jti")
            reason = await revocation_reason(self.revocation_store, payload)
            if reason:
                logger.info(
                    "JWT validation failed: token revoked",
                    extra={
                        "jti": jti,
                        "user_id": payload.get("sub"),
                        "reason": reason,
                    },
                )
                return None

            logger.debug(
                "JWT access token validated",
                extra={
                    "user_id": payload.get("sub"),
                    "username": payload.get("username"),
                    "jti": jti,
                },
            )
            return payload

        except jwt.ExpiredSignatureError:
            logger.info("JWT validation failed: token expired")
            return None
        except jwt.InvalidTokenError as e:
            logger.warning(
                "JWT validation failed: invalid token",
                extra={"error": exception_log_name(e)},
            )
            return None

    async def validate_refresh_token(self, token: str) -> Optional[Dict]:
        """Validate refresh token using public key.

        Verification:
        1. Signature verification (RS256)
        2. Expiration check
        3. Token type check (must be "refresh")
        4. Revocation check (jti and per-user watermark; CRITICAL for refresh)

        Args:
            token: JWT refresh token

        Returns:
            Token payload if valid and not revoked, None otherwise.
            A store read failure or any other unexpected exception
            propagates, never ``None`` (#2165).
        """
        try:
            refuse_non_ascii_token(token)
            # Decode and verify token
            payload = jwt.decode(
                token,
                self.public_key,
                algorithms=["RS256"],
                audience=self.audience,
                issuer=self.issuer,
                options={"verify_exp": True},
            )

            # Verify token type
            if payload.get("type") != "refresh":
                logger.warning(
                    "JWT validation failed: invalid token type",
                    extra={
                        "expected_type": "refresh",
                        "actual_type": payload.get("type"),
                        "user_id": payload.get("sub"),
                    },
                )
                return None

            # Check revocation status (CRITICAL for refresh tokens)
            jti = payload.get("jti")
            if not jti:
                logger.warning(
                    "JWT validation failed: refresh token missing jti",
                    extra={"user_id": payload.get("sub")},
                )
                return None

            reason = await revocation_reason(self.revocation_store, payload)
            if reason:
                logger.info(
                    "JWT validation failed: refresh token revoked",
                    extra={
                        "jti": jti,
                        "user_id": payload.get("sub"),
                        "reason": reason,
                    },
                )
                return None

            logger.debug(
                "JWT refresh token validated",
                extra={
                    "user_id": payload.get("sub"),
                    "jti": jti,
                },
            )
            return payload

        except jwt.ExpiredSignatureError:
            logger.info("JWT validation failed: refresh token expired")
            return None
        except jwt.InvalidTokenError as e:
            logger.warning(
                "JWT validation failed: invalid refresh token",
                extra={"error": exception_log_name(e)},
            )
            return None

    def _decode_for_revocation(self, token: str) -> Dict:
        """Decode a token for revocation, verifying it was issued here (#830).

        Audience, issuer and ``type`` are deliberately NOT checked: RFC 7009's
        ``token_type_hint`` is a hint, and any token this deployment signed is
        revocable whatever it was minted for. Expiry IS checked — an expired
        token has nothing left to revoke.

        Raises:
            jwt.InvalidTokenError: The token was not signed by this deployment,
                is malformed, or has already expired.
        """
        return jwt.decode(
            token,
            self.public_key,
            algorithms=["RS256"],
            options={"verify_exp": True, "verify_aud": False},
        )

    async def revoke_access_token(
        self, token: str, *, client_id: Optional[str]
    ) -> None:
        """Revoke access token by adding jti to the revocation store.

        Args:
            token: JWT access token to revoke
            client_id: The requesting client (#2765); see the interface.

        Raises:
            TokenClientMismatchError: The token names another client.
            Exception: Store write failures propagate — a caller must not
                report revocation success when the token remains usable.
        """
        await _revoke_token_by_jti(
            self.revocation_store,
            token,
            token_kind="access",
            decode_verified=self._decode_for_revocation,
            expected_client=client_id,
        )

    async def revoke_refresh_token(
        self, token: str, *, client_id: Optional[str]
    ) -> None:
        """Revoke refresh token by adding jti to the revocation store.

        Args:
            token: JWT refresh token to revoke
            client_id: The requesting client (#2765); see the interface.

        Raises:
            TokenClientMismatchError: The token names another client.
            Exception: Store write failures propagate — a caller must not
                report revocation success when the token remains usable.
        """
        await _revoke_token_by_jti(
            self.revocation_store,
            token,
            token_kind="refresh",
            decode_verified=self._decode_for_revocation,
            expected_client=client_id,
        )

    async def claim_refresh_token(self, claims: Dict) -> "RefreshClaim":
        """See ``IJWTTokenGenerator.claim_refresh_token``."""
        return await _claim_token_by_jti(self.revocation_store, claims)


async def _revoke_token_by_jti(
    revocation_store,
    token: str,
    *,
    token_kind: str,
    decode_verified: Callable[[str], Dict],
    expected_client: Optional[str] = None,
) -> None:
    """Record a token's jti in the revocation store (shared by both generators).

    ``decode_verified`` must VERIFY the token's signature before returning its
    claims. ``POST /auth/oauth/revoke`` is unauthenticated by design (RFC 7009),
    so without that check any caller could write a key of their choosing — with
    a TTL of their choosing, from a crafted ``exp`` — into the revocation store
    (#830). Nothing is recorded for a token this deployment did not sign.

    The entry's ceiling is ``MAX_TOKEN_LIFETIME_DAYS`` — the longest lifetime
    ANY permitted configuration can mint — not the currently configured lifetime
    for some token type. An entry that expires before the token it revokes
    resurrects that token, and three things can produce one: a token type with
    its own lifetime (``password_reset`` is signed with the same key and
    verifies here), a token minted before an operator lowered the setting, and
    a hint that routes a refresh token onto the access path (``token_type_hint``
    is optional in RFC 7009). An absolute bound is immune to all three while
    still keeping store memory bounded, which is the only thing the cap is for.

    ``token_kind`` only labels the log line with the path taken.

    Invalid input — unsigned/forged tokens, undecodable tokens, missing jti,
    malformed/overflowing exp claims — is tolerated (logged, no-op): RFC 7009
    treats revocation of an invalid token as success, and such a token has
    nothing to revoke. Only STORE WRITE failures propagate, so revoke endpoints
    cannot report success while a real token remains usable (#767).

    ``expected_client`` is the requesting client, when there is one. A verified
    token whose ``client_id`` claim is not a string or not equal to it raises
    ``TokenClientMismatchError`` and nothing is written (RFC 7009 §2.1, #2765).
    A token naming no client is revoked under any client. The check reads no
    revocation state, so an already-revoked token is refused the same way.
    """
    try:
        # The exp/TTL math shares this block with the decode: a crafted or
        # ms-precision exp (e.g. 9999999999999) overflows fromtimestamp and is
        # an invalid-token case, not a store failure.
        payload = decode_verified(token)

        jti = payload.get("jti")
        if not jti:
            logger.warning(
                "JWT revocation skipped: token missing jti",
                extra={"token_kind": token_kind, "user_id": payload.get("sub")},
            )
            return

        # The decode refused an expired token, so something is left to revoke.
        ttl = revocation_entry_ttl(payload)
    except jwt.ExpiredSignatureError:
        # Nothing left to revoke; the token is already unusable.
        logger.info(
            "JWT revocation skipped: token already expired",
            extra={"token_kind": token_kind},
        )
        return
    except Exception as e:
        logger.warning(
            "JWT revocation skipped: token could not be verified",
            extra={"token_kind": token_kind, "error": exception_log_name(e)},
        )
        return

    # Outside the try: its blanket arm would turn the refusal into a no-op.
    if expected_client is not None and "client_id" in payload:
        bound_client = payload["client_id"]
        if not isinstance(bound_client, str) or bound_client != expected_client:
            logger.warning(
                "JWT revocation refused: token issued to another client",
                extra={"token_kind": token_kind, "user_id": payload.get("sub")},
            )
            raise TokenClientMismatchError()

    await revocation_store.add_revoked_token(jti, ttl)
    logger.info(
        f"JWT {token_kind} token revoked",
        extra={
            "jti": jti,
            "user_id": payload.get("sub"),
            "ttl_seconds": ttl,
        },
    )


class RefreshClaim(str, enum.Enum):
    """What a claim found. Only ``CLAIMED`` delivers a pair."""

    CLAIMED = "claimed"
    #: Another claim of the same token holds the entry.
    ALREADY_REDEEMED = "already_redeemed"
    #: A revocation (logout, ``/revoke``) holds the entry.
    REVOKED = "revoked"
    NO_JTI = "no_jti"


async def _claim_token_by_jti(revocation_store, claims: Dict) -> RefreshClaim:
    """Write the entry for validated refresh claims only if none exists (#2764).

    The single-use step of refresh rotation, shared by both generators. Unlike
    ``_revoke_token_by_jti`` it fails CLOSED: claims it cannot claim are never
    "nothing to do", because the caller delivers a pair only on ``CLAIMED``.
    Store write failures propagate.
    """
    jti = claims.get("jti")
    if not jti:
        logger.warning(
            "JWT claim refused: refresh token missing jti",
            extra={"user_id": claims.get("sub")},
        )
        return RefreshClaim.NO_JTI
    ttl = revocation_entry_ttl(claims)
    outcome = await revocation_store.claim_token(jti, ttl)
    if outcome is RefreshClaim.CLAIMED:
        logger.info(
            "JWT refresh token claimed",
            extra={"jti": jti, "user_id": claims.get("sub"), "ttl_seconds": ttl},
        )
    return outcome


class RevocationBasis(NamedTuple):
    """What the per-user arm compares against a watermark (#2050).

    ``precise``: ``seconds`` is the token's ``fm_basis`` and is covered when
    ``seconds <= watermark`` at full precision. Otherwise ``seconds`` is the
    whole-second ``iat`` and is covered when ``iat <= floor(watermark)``.
    """

    seconds: float
    precise: bool


def _precise_basis(raw, issued_at: int) -> Optional[float]:
    """``fm_basis`` when usable: a finite non-bool number in ``iat``'s second.

    Anything else falls back to ``iat``, the stricter answer. ``10**400``
    overflows ``isfinite``, which counts as not finite.
    """
    if isinstance(raw, bool) or not isinstance(raw, (int, float)):
        return None
    try:
        if not math.isfinite(raw):
            return None
    except OverflowError:
        return None
    return float(raw) if int(raw) == issued_at else None


async def revocation_reason(revocation_store, payload: Dict) -> Optional[str]:
    """Return why a token's claims are revoked, or None if they are not.

    The single place the two revocation arms are combined, so no validate path
    can apply a different rule than another (the disagreement that #767 fixed
    for the per-token arm):

    - ``"token_revoked"`` — this specific jti was revoked.
    - ``"user_revoked"`` — the token's basis is at or before the user's
      watermark, i.e. the token predates a bulk per-user revocation (#769).

    A token missing ``sub``/``iat`` cannot be matched against a watermark, so
    only the jti arm applies to it. The basis is ``fm_basis`` at full
    precision when it is usable (``_precise_basis``), compared
    ``fm_basis <= watermark``; otherwise it is ``iat``, compared
    ``iat <= floor(watermark)`` — whole seconds, where honouring a token
    minted in the same second as a revocation is the more dangerous of the two
    rounding errors (#2050).
    """
    jti = payload.get("jti")
    user_id = payload.get("sub")
    raw_iat = payload.get("iat")
    issued_at = precise = None
    if user_id and raw_iat is not None:
        # Coerced INSIDE a try, and only for the watermark arm. A malformed
        # ``iat`` is a property of the watermark's inputs, not of the jti, and
        # letting it raise here turned a revoked-jti answer into an exception
        # that ``AuthService._is_revoked`` swallowed into "not revoked" — a
        # revoked token accepted because a DIFFERENT claim was malformed (#828
        # delta review). That check fails closed now (#1478), so the same
        # malformation would refuse the request instead; the coercion stays
        # inside the try either way, because refusing a request over a bad
        # ``iat`` on a token whose jti answers cleanly is still the wrong
        # answer. Nothing to match a watermark against is the same outcome as
        # a claim that cannot be read: only the jti arm applies.
        try:
            issued_at = int(raw_iat)
            precise = _precise_basis(payload.get(REVOCATION_BASIS_CLAIM), issued_at)
        except (TypeError, ValueError):
            issued_at = None
    basis = None
    if issued_at is None:
        user_id = None
    elif precise is None:
        basis = RevocationBasis(issued_at, precise=False)
    else:
        basis = RevocationBasis(precise, precise=True)

    # ONE call, so a store whose reads cost something can answer both arms in
    # one round trip (#828 review). Which answer WINS, and what a missing claim
    # means, stay here: the rule is what must not be duplicated per store.
    token_revoked, user_revoked = await revocation_store.revocation_state(
        jti, user_id, basis
    )
    if token_revoked:
        return "token_revoked"
    if user_revoked:
        return "user_revoked"
    return None


class HS256JWTTokenGenerator(IJWTTokenGenerator):
    """JWT token generator using HS256 (HMAC + SHA256).

    Uses symmetric signing for local development and single-user deployments:
    - Same secret key for signing and validation
    - Simpler key management (single JWT_SECRET_KEY environment variable)
    - Suitable for local/self-hosted deployments

    Token Structure (identical to RS256):
    - Access Token: {sub: user_id, username, email, roles, scopes, exp, iat, jti, type: access}
    - Refresh Token: {sub: user_id, exp, iat, jti, type: refresh}
    """

    def __init__(
        self,
        secret_key: str,
        revocation_store,  # ITokenRevocationStore
        access_token_expire_minutes: int,
        refresh_token_expire_days: int,
        issuer: str,
        audience: str,
        resolve_organizations: Optional[OrganizationResolver] = None,
    ):
        """Initialize JWT token generator.

        Lifetimes are explicit parameters rather than a settings object, and are
        the same two values the RS256 generator takes — one configured source
        for both auth modes (#888).

        ``issuer``/``audience`` are required for the same reason (#938). They
        used to default to ``"faultmaven"``/``"faultmaven-api"``, which are not
        the values ``JWT_ISSUER``/``JWT_AUDIENCE`` default to — so an omitting
        caller got a generator that disagreed with every other decoder in the
        deployment. There is no issuer or audience independent of settings;
        making them required means a caller cannot obtain the wrong pair by
        saying nothing.

        Args:
            secret_key: Secret key for HS256 signing/validation
            revocation_store: Token revocation tracking storage
            access_token_expire_minutes: Access token lifetime, in minutes
                (``JWT_ACCESS_TOKEN_EXPIRY_MINUTES``)
            refresh_token_expire_days: Refresh token lifetime, in DAYS
                (``JWT_REFRESH_TOKEN_EXPIRY_DAYS``)
            issuer: JWT issuer (iss claim) — ``JWT_ISSUER``
            audience: JWT audience (aud claim) — ``JWT_AUDIENCE``
            resolve_organizations: How to read the account's organization
                memberships for the billing claim, or ``None`` to resolve no
                claim at all — see the RS256 generator above, and
                ``OrganizationResolver``.
        """
        self.secret_key = secret_key
        self.revocation_store = revocation_store
        self.access_token_expire_minutes = access_token_expire_minutes
        self.refresh_token_expire_days = refresh_token_expire_days
        self.issuer = issuer
        self.audience = audience
        self._resolve_organizations = resolve_organizations

    async def generate_access_token(
        self, user: User, *, state_read_at: datetime
    ) -> str:
        """Generate HS256-signed access token.

        Token Claims (per iam-design.md):
        - sub: user_id (subject)
        - username: user's username
        - email: user's email
        - roles: user roles list
        - scopes: OAuth scopes (for compatibility)
        - enterprise_id: the enterprise the account is anchored to (isolation)
        - organization_id: the organization that pays for the account (billing;
          omitted when the account is in none)
        - exp: expiration timestamp
        - iat: issued at timestamp
        - iss: the configured issuer (``JWT_ISSUER``)
        - aud: the configured audience (``JWT_AUDIENCE``)
        - jti: JWT ID (for revocation tracking)
        - type: "access" (token type discriminator)
        - auth_mode: "local" (authentication mode)

        Args:
            user: User to generate token for
            state_read_at: See interface (#831)

        Returns:
            JWT access token string
        """
        return self._sign_access_token(
            user,
            state_read_at,
            await _tenancy_claims(user, self._resolve_organizations),
        )

    async def generate_token_pair(
        self, user: User, *, state_read_at: datetime, client_id: Optional[str] = None
    ) -> Tuple[str, str]:
        """Mint an access + refresh token from ONE tenancy resolution.

        **The way to mint a pair.** Calling the two generators in sequence
        resolves the billing organization twice, in two transactions at two
        instants, and that is a correctness bug before it is a cost: a
        membership written between the two reads, or a transient failure
        hitting only one of them, splits the pair into an access token that
        names the organization and a refresh token that does not. The refresh
        token is the ONLY carrier of the claim across rotation, so the split
        does not heal — the next rotation mints from the half that lost it and
        the attribution is gone permanently and silently. Resolving once also
        halves the hot-path cost, but that is the smaller half of the reason.

        Args:
            user: User to mint the pair for.
            state_read_at: See interface (#831) — the SAME basis for both
                halves, which is the other thing a split pair loses.

        Returns:
            ``(access_token, refresh_token)``.
        """
        tenancy = await _tenancy_claims(user, self._resolve_organizations)
        return (
            self._sign_access_token(user, state_read_at, tenancy),
            self._sign_refresh_token(user, state_read_at, tenancy, client_id),
        )

    def _sign_access_token(
        self, user: User, state_read_at: datetime, tenancy: Dict[str, str]
    ) -> str:
        """Sign one access token from ALREADY-RESOLVED tenancy claims.

        Split from the public method so ``generate_token_pair`` can mint
        both halves from a single resolution — see its docstring for why
        resolving twice is a correctness bug and not merely a cost.
        """
        _refuse_if_deactivated(user, "access")

        issued_at = _mint_instant(state_read_at)
        # exp from mint-time now, iat from the basis — see _mint_instant.
        expires_at = datetime.now(timezone.utc) + timedelta(
            minutes=self.access_token_expire_minutes
        )

        jti = str(uuid.uuid4())

        # Build payload matching iam-design.md spec
        payload = {
            "sub": user.user_id,  # Subject (user ID)
            "username": user.username,
            "email": user.email if hasattr(user, "email") else "",
            # enterprise_id = isolation (always present); organization_id =
            # billing (present only when an organization pays for this account).
            **tenancy,
            **_service_claims(user),
            "roles": user.roles if hasattr(user, "roles") else ["user"],
            "scopes": [
                "openid",
                "profile",
                "email",
                "cases:read",
                "cases:write",
                "knowledge:read",
            ],
            "exp": expires_at,  # Expiration time
            "iat": issued_at,  # Issued at
            REVOCATION_BASIS_CLAIM: issued_at.timestamp(),  # iat, unfloored
            "iss": self.issuer,  # Issuer
            "aud": self.audience,  # Audience
            "jti": jti,  # JWT ID (unique identifier)
            "type": "access",  # Token type
            "auth_mode": "local",  # Authentication mode
        }

        token = jwt.encode(
            payload,
            self.secret_key,
            algorithm="HS256",
        )

        logger.info(
            "JWT access token generated (HS256)",
            extra={
                "user_id": user.user_id,
                "username": user.username,
                "jti": jti,
                "expires_in_minutes": self.access_token_expire_minutes,
                "auth_mode": "local",
            },
        )
        return token

    async def generate_refresh_token(
        self, user: User, *, state_read_at: datetime, client_id: Optional[str] = None
    ) -> str:
        """Generate HS256-signed refresh token.

        Token Claims:
        - sub: user_id (subject)
        - exp: expiration timestamp (7 days)
        - iat: issued at timestamp
        - iss: the configured issuer (``JWT_ISSUER``)
        - aud: the configured audience (``JWT_AUDIENCE``)
        - jti: JWT ID (for revocation tracking)
        - type: "refresh" (token type discriminator)
        - enterprise_id: the enterprise the refreshed session is isolated to
        - organization_id: the organization that pays for it (omitted when none)

        Carried here for payload-shape parity with RS256 (#869): both
        algorithms mint the same refresh claims, so `/auth/refresh` has one
        re-attachment rule regardless of auth mode.

        Args:
            user: User to generate token for
            state_read_at: See interface (#831)

        Returns:
            JWT refresh token string
        """
        return self._sign_refresh_token(
            user,
            state_read_at,
            await _tenancy_claims(user, self._resolve_organizations),
            client_id,
        )

    def _sign_refresh_token(
        self,
        user: User,
        state_read_at: datetime,
        tenancy: Dict[str, str],
        client_id: Optional[str] = None,
    ) -> str:
        """Sign one refresh token from ALREADY-RESOLVED tenancy claims.

        Split from the public method so ``generate_token_pair`` can mint
        both halves from a single resolution — see its docstring for why
        resolving twice is a correctness bug and not merely a cost.
        """
        _refuse_if_deactivated(user, "refresh")

        issued_at = _mint_instant(state_read_at)
        # exp from mint-time now, iat from the basis — see _mint_instant.
        expires_at = datetime.now(timezone.utc) + timedelta(
            days=self.refresh_token_expire_days
        )

        jti = str(uuid.uuid4())

        payload = {
            "sub": user.user_id,  # Subject (user ID)
            "exp": expires_at,  # Expiration time
            "iat": issued_at,  # Issued at
            REVOCATION_BASIS_CLAIM: issued_at.timestamp(),  # iat, unfloored
            "iss": self.issuer,  # Issuer
            "aud": self.audience,  # Audience
            "jti": jti,  # JWT ID (unique identifier)
            "type": "refresh",  # Token type
            **tenancy,
        }
        if isinstance(client_id, str):
            payload["client_id"] = client_id  # the issuing client (#2750)

        token = jwt.encode(
            payload,
            self.secret_key,
            algorithm="HS256",
        )

        logger.info(
            "JWT refresh token generated (HS256)",
            extra={
                "user_id": user.user_id,
                "jti": jti,
                "expires_in_days": self.refresh_token_expire_days,
            },
        )
        return token

    async def generate_password_reset_token(
        self, user: User, *, state_read_at: datetime
    ) -> PasswordResetMint:
        """Generate an HS256-signed password-reset token (see interface).

        Args:
            user: Account the reset is for
            state_read_at: See interface (#831)

        Returns:
            The signed token and its ``jti``
        """
        _refuse_if_deactivated(user, PASSWORD_RESET_TOKEN_TYPE)

        claims = _password_reset_claims(
            subject=user.user_id,
            email=getattr(user, "email", "") or "",
            issuer=self.issuer,
            audience=self.audience,
            state_read_at=state_read_at,
        )
        token = jwt.encode(claims, self.secret_key, algorithm="HS256")

        logger.info(
            "Password reset token generated (HS256)",
            extra={"user_id": user.user_id, "jti": claims["jti"]},
        )
        return PasswordResetMint(token=token, jti=claims["jti"], subject=claims["sub"])

    async def generate_dummy_reset_token(
        self, email: str, *, state_read_at: datetime
    ) -> PasswordResetMint:
        """Generate an HS256-signed enumeration decoy (see interface).

        Args:
            email: The address the caller asked about
            state_read_at: See interface (#831)

        Returns:
            The signed token, its ``jti``, and the random subject it names
        """
        claims = _password_reset_claims(
            subject=str(uuid.uuid4()),
            email=email,
            issuer=self.issuer,
            audience=self.audience,
            state_read_at=state_read_at,
        )
        return PasswordResetMint(
            token=jwt.encode(claims, self.secret_key, algorithm="HS256"),
            jti=claims["jti"],
            subject=claims["sub"],
        )

    async def verify_password_reset_token(self, token: str) -> Dict:
        """Verify an HS256-signed reset token using the shared secret.

        Args:
            token: JWT reset token

        Returns:
            The verified claims

        Raises:
            jwt.InvalidTokenError: Token is not a valid reset token.
        """
        refuse_non_ascii_token(token)
        claims = jwt.decode(
            token,
            self.secret_key,
            algorithms=["HS256"],
            issuer=self.issuer,
            audience=self.audience,
        )
        return _require_password_reset_type(claims)

    async def validate_access_token(self, token: str) -> Optional[Dict]:
        """Validate access token using secret key.

        Verification:
        1. Signature verification (HS256)
        2. Expiration check
        3. Issuer/Audience check
        4. Token type check (must be "access")
        5. Revocation check (jti and per-user watermark)

        Args:
            token: JWT access token

        Returns:
            Token payload if valid, None otherwise.
            A store read failure or any other unexpected exception
            propagates, never ``None`` (#2165).
        """
        try:
            refuse_non_ascii_token(token)
            # Decode and verify token
            payload = jwt.decode(
                token,
                self.secret_key,
                algorithms=["HS256"],
                audience=self.audience,
                issuer=self.issuer,
                options={"verify_exp": True},
            )

            # Verify token type
            if payload.get("type") != "access":
                logger.warning(
                    "JWT validation failed: invalid token type",
                    extra={
                        "expected_type": "access",
                        "actual_type": payload.get("type"),
                        "user_id": payload.get("sub"),
                    },
                )
                return None

            # Check revocation status (per-token jti and per-user watermark)
            jti = payload.get("jti")
            reason = await revocation_reason(self.revocation_store, payload)
            if reason:
                logger.info(
                    "JWT validation failed: token revoked",
                    extra={
                        "jti": jti,
                        "user_id": payload.get("sub"),
                        "reason": reason,
                    },
                )
                return None

            logger.debug(
                "JWT access token validated (HS256)",
                extra={
                    "user_id": payload.get("sub"),
                    "jti": jti,
                },
            )
            return payload

        except jwt.ExpiredSignatureError:
            logger.info("JWT validation failed: access token expired")
            return None
        except jwt.InvalidTokenError as e:
            logger.warning(
                "JWT validation failed: invalid access token",
                extra={"error": exception_log_name(e)},
            )
            return None

    async def validate_refresh_token(self, token: str) -> Optional[Dict]:
        """Validate refresh token and check revocation status.

        Args:
            token: JWT refresh token

        Returns:
            Token payload if valid and not revoked, None otherwise.
            A store read failure or any other unexpected exception
            propagates, never ``None`` (#2165).
        """
        try:
            refuse_non_ascii_token(token)
            # Decode and verify token
            payload = jwt.decode(
                token,
                self.secret_key,
                algorithms=["HS256"],
                audience=self.audience,
                issuer=self.issuer,
                options={"verify_exp": True},
            )

            # Verify token type
            if payload.get("type") != "refresh":
                logger.warning(
                    "JWT validation failed: invalid token type",
                    extra={
                        "expected_type": "refresh",
                        "actual_type": payload.get("type"),
                        "user_id": payload.get("sub"),
                    },
                )
                return None

            # Check revocation status (per-token jti and per-user watermark).
            # A refresh token with no jti cannot be claimed or revoked, so it
            # would be redeemable without end: refused, as RS256 does (#2764).
            jti = payload.get("jti")
            if not jti:
                logger.warning(
                    "JWT validation failed: refresh token missing jti",
                    extra={"user_id": payload.get("sub")},
                )
                return None

            reason = await revocation_reason(self.revocation_store, payload)
            if reason:
                logger.info(
                    "JWT validation failed: refresh token revoked",
                    extra={
                        "jti": jti,
                        "user_id": payload.get("sub"),
                        "reason": reason,
                    },
                )
                return None

            logger.debug(
                "JWT refresh token validated (HS256)",
                extra={
                    "user_id": payload.get("sub"),
                    "jti": jti,
                },
            )
            return payload

        except jwt.ExpiredSignatureError:
            logger.info("JWT validation failed: refresh token expired")
            return None
        except jwt.InvalidTokenError as e:
            logger.warning(
                "JWT validation failed: invalid refresh token",
                extra={"error": exception_log_name(e)},
            )
            return None

    def _decode_for_revocation(self, token: str) -> Dict:
        """Decode a token for revocation, verifying it was issued here (#830).

        Audience, issuer and ``type`` are deliberately NOT checked: RFC 7009's
        ``token_type_hint`` is a hint, and any token this deployment signed is
        revocable whatever it was minted for. Expiry IS checked — an expired
        token has nothing left to revoke.

        Raises:
            jwt.InvalidTokenError: The token was not signed by this deployment,
                is malformed, or has already expired.
        """
        return jwt.decode(
            token,
            self.secret_key,
            algorithms=["HS256"],
            options={"verify_exp": True, "verify_aud": False},
        )

    async def revoke_access_token(
        self, token: str, *, client_id: Optional[str]
    ) -> None:
        """Revoke access token by adding jti to the revocation store.

        Args:
            token: JWT access token to revoke
            client_id: The requesting client (#2765); see the interface.

        Raises:
            TokenClientMismatchError: The token names another client.
            Exception: Store write failures propagate — a caller must not
                report revocation success when the token remains usable.
        """
        await _revoke_token_by_jti(
            self.revocation_store,
            token,
            token_kind="access",
            decode_verified=self._decode_for_revocation,
            expected_client=client_id,
        )

    async def revoke_refresh_token(
        self, token: str, *, client_id: Optional[str]
    ) -> None:
        """Revoke refresh token by adding jti to the revocation store.

        Args:
            token: JWT refresh token to revoke
            client_id: The requesting client (#2765); see the interface.

        Raises:
            TokenClientMismatchError: The token names another client.
            Exception: Store write failures propagate — a caller must not
                report revocation success when the token remains usable.
        """
        await _revoke_token_by_jti(
            self.revocation_store,
            token,
            token_kind="refresh",
            decode_verified=self._decode_for_revocation,
            expected_client=client_id,
        )

    async def claim_refresh_token(self, claims: Dict) -> "RefreshClaim":
        """See ``IJWTTokenGenerator.claim_refresh_token``."""
        return await _claim_token_by_jti(self.revocation_store, claims)


def _auth_mode_name(settings) -> str:
    """Return the configured auth mode as a plain lowercase name.

    ``AuthMode`` is a ``(str, Enum)``, so ``str(member)`` is ``'AuthMode.LOCAL'``
    — matching on that is how a mode check silently selects the wrong branch
    (#881). Read ``.value`` when present so a plain-string override matches too.
    """
    mode = getattr(getattr(settings, "auth", None), "auth_mode", None)
    if mode is None:
        return "local"
    return str(getattr(mode, "value", mode)).strip().lower()


def build_hs256_token_generator(
    settings,
    revocation_store,
    *,
    resolve_organizations: Optional[OrganizationResolver] = None,
) -> HS256JWTTokenGenerator:
    """Build the HS256 generator from settings (local-mode signing).

    Args:
        settings: FaultMavenSettings (or an equivalent) carrying ``auth`` and
            ``security`` sections.
        revocation_store: The deployment-wide revocation store (#767).
        resolve_organizations: Membership lookup for the billing claim, or
            ``None`` to resolve none. See ``OrganizationResolver``.

    Raises:
        SigningKeyUnavailableError: ``JWT_SECRET_KEY`` is unset. In local mode
            ``get_settings()`` generates and persists one, so this means the
            secret was explicitly cleared, the persist failed, or the coherence
            gate refuses the settings (none is minted for them, #2705).
    """
    secret = getattr(settings.security, "jwt_secret_key", None)
    if not secret:
        raise SigningKeyUnavailableError(
            "JWT_SECRET_KEY not configured for local mode authentication"
        )

    return HS256JWTTokenGenerator(
        secret_key=secret.get_secret_value(),
        revocation_store=revocation_store,
        # Lifetimes come from the single expiry source (#888); the security half
        # carries only the secret, issuer and audience.
        access_token_expire_minutes=settings.auth.jwt_access_token_expire_minutes,
        refresh_token_expire_days=settings.auth.jwt_refresh_token_expire_days,
        issuer=settings.security.jwt_issuer,
        audience=settings.security.jwt_audience,
        resolve_organizations=resolve_organizations,
    )


def build_rs256_token_generator(
    settings,
    revocation_store,
    *,
    private_key: Optional[str],
    public_key: Optional[str],
    resolve_organizations: Optional[OrganizationResolver] = None,
) -> RS256JWTTokenGenerator:
    """Build the RS256 generator (cloud/OAuth signing) from a RESOLVED pair.

    The pair is a parameter, never read from settings here. ``AuthService``
    resolves keys — direct value, file path, or deliberately-selected
    development pair, refusing a half-configured one — and a second resolver in
    this module would disagree with it in exactly the cases that matter: a
    path-configured install (settings alone yields ``None``) and an
    unconfigured one (two independent dev pairs in one process, so tokens
    minted by one fail verification by the other). One resolver, passed around.

    Args:
        settings: FaultMavenSettings (or an equivalent) carrying ``auth`` and
            ``security`` sections — read for lifetimes, issuer and audience.
        revocation_store: The deployment-wide revocation store (#767).
        private_key: Resolved RSA private key (PEM).
        public_key: Resolved RSA public key (PEM).
        resolve_organizations: Membership lookup for the billing claim, or
            ``None`` to resolve none. See ``OrganizationResolver``.

    Raises:
        SigningKeyUnavailableError: Either half is missing. This is a caller
            error, not a configuration state: ``AuthService`` always holds a
            complete pair by the time it can be asked for one, so on the
            container path it cannot fire. It exists so a keyless generator is
            refused at construction rather than discovered by PyJWT at the
            first mint, with a raw ``TypeError``.
    """
    if not private_key or not public_key:
        missing = " and ".join(
            name
            for name, value in (("private", private_key), ("public", public_key))
            if not value
        )
        raise SigningKeyUnavailableError(
            f"RS256 generator requested with no {missing} key. Keys are "
            "resolved by AuthService and passed in; nothing else resolves them."
        )

    return RS256JWTTokenGenerator(
        private_key=private_key,
        public_key=public_key,
        revocation_store=revocation_store,
        # Lifetimes come from the single expiry source on the auth half (#888) —
        # the same values the local HS256 generator is built with, so the
        # documented knob governs cloud tokens too. Keys, issuer and audience
        # remain the security half's, which is where they are declared.
        access_token_expire_minutes=settings.auth.jwt_access_token_expire_minutes,
        refresh_token_expire_days=settings.auth.jwt_refresh_token_expire_days,
        issuer=settings.security.jwt_issuer,
        audience=settings.security.jwt_audience,
        resolve_organizations=resolve_organizations,
    )


def build_jwt_token_generator(
    settings,
    revocation_store,
    *,
    private_key: Optional[str] = None,
    public_key: Optional[str] = None,
    resolve_organizations: Optional[OrganizationResolver] = None,
) -> IJWTTokenGenerator:
    """THE answer to "which generator does this deployment sign with" (#959).

    Selection is on ``AUTH_MODE``, not ``JWT_ALGORITHM``: ``jwt_algorithm``
    defaults to ``RS256`` and is left there by every standalone install, while
    local mode signs HS256 with the auto-generated secret — so keying off it
    would hand a standalone deployment an RS256 generator with no RSA key at
    all. ``AuthService._algorithm`` resolves the same way, from the same
    setting, which is what makes the two agree.

    Callers that are already gated to one mode (``/auth/login`` behind
    ``require_local_mode``, the OAuth service behind ``oauth_enabled``) may call
    the specific builder above; anything that must work in either mode calls
    this.

    Args:
        settings: FaultMavenSettings (or an equivalent).
        revocation_store: The deployment-wide revocation store (#767).
        private_key: RSA private key resolved by ``AuthService``. Ignored under
            local mode, which signs with the HMAC secret.
        public_key: RSA public key resolved by ``AuthService``. Ignored under
            local mode.
        resolve_organizations: Membership lookup for the billing claim, passed
            to whichever generator is selected, or ``None`` to resolve none.
            See ``OrganizationResolver``.

    Raises:
        SigningKeyUnavailableError: Local mode with no ``JWT_SECRET_KEY``
            (``get_settings()`` normally generates and persists one, so this
            means it was explicitly cleared or the persist failed), or OAuth
            mode called without the resolved RSA pair.
        DeploymentCoherenceError: Local mode on settings the coherence gate
            refuses, with its text for the rule (#2705).
    """
    if _auth_mode_name(settings) == "local":
        refusal = local_auth_refusal_text(settings)
        if refusal:
            logger.critical(refusal)
            raise DeploymentCoherenceError(refusal)
        return build_hs256_token_generator(
            settings,
            revocation_store,
            resolve_organizations=resolve_organizations,
        )
    return build_rs256_token_generator(
        settings,
        revocation_store,
        private_key=private_key,
        public_key=public_key,
        resolve_organizations=resolve_organizations,
    )


class CorruptRevocationEntry(Exception):
    """A stored revocation value could not be read as a value (#1478).

    Raised by a store at the ONE point where it turns a persisted watermark
    into a number, and nowhere else. It is the store saying "this row exists
    and I cannot interpret it", which is a **storage** finding — the purest
    case of "we could not find out whether this token is revoked" — and it is
    therefore classified alongside the driver errors in
    ``AuthService.STORE_READ_FAILURES``.

    **Why a type and not a wider catch.** The alternative was to put bare
    ``ValueError``/``TypeError`` in that tuple, which would have re-admitted
    every arithmetic or wrong-type bug in this package as "revocation state
    unknown" — the imprecision the narrow tuple exists to avoid. Here the
    precision comes from WHERE the catch is: at the parse of a value read from
    the store, the context proves the failure is a corrupt stored value rather
    than a bug in arithmetic somewhere else. The tuple cannot express that; a
    three-line `try` around the parse can.

    What it covers, and why both halves are needed:

    * ``ValueError`` — a non-numeric body, e.g. the literal ``"revoked"``
      written into a watermark key, or a text value in a float column on
      SQLite's dynamic typing;
    * ``TypeError`` — the same corruption arriving by a different route: a
      ``NULL`` column or a missing key gives ``int(float(None))``. Catching
      only ``ValueError`` would leave that half falling through unclassified,
      which is the bug this class was introduced to close.

    Its message carries the offending value's type and a truncated repr: on the
    Redis arm the raw body can be attacker-influenced. The log names it by class,
    and the request path answers a fixed sentence (``REVOCATION_STATE_UNKNOWN``).
    """

    def __init__(self, raw, *, field: str):
        self.field = field
        self.raw_type = type(raw).__name__
        super().__init__(
            f"Stored revocation {field} is not readable as a number "
            f"({self.raw_type}: {repr(raw)[:40]})"
        )


class ITokenRevocationStore(ABC):
    """Interface for token revocation tracking.

    Two revocation granularities, both served by the one deployment-wide store
    (#767):

    - **Per token** (``add_revoked_token``/``is_revoked``): a single JTI, used
      by logout and OAuth ``/revoke``. Refresh rotation writes the same entry
      through ``claim_token``, which writes only if no live entry exists. No
      write shortens a live entry.
    - **Per user** (``revoke_user_tokens_before``/``is_user_revoked``): a
      timestamp watermark, used by the admin revoke-tokens endpoint and the
      deactivate/delete/role-change flows (#769). Enumerating a user's
      outstanding JTIs is not possible — nothing indexes them — so per-user
      revocation records *when* the revocation happened and rejects every
      token whose basis is at or before that instant (``RevocationBasis``). It
      needs no bookkeeping at mint time, which is why it covers mint paths
      added later.

      **That coverage is conditional, not absolute:** matching is on ``sub`` +
      ``iat`` (and ``fm_basis`` where usable), so it holds only while every
      mint path emits them and keys
      ``sub`` to the same user_id the watermark is written under. A test pins
      this; the type system does not. A future minter that omits ``iat`` would
      under-revoke silently on the generator ``validate_*`` paths, which —
      unlike ``AuthService.verify_token`` — do not ``require`` it. See
      ``docs/architecture/security/iam-design.md`` for the full limits
      (clock skew, where revocation state lives, password-reset tokens).

    Every entry is written with a TTL and stops revoking when it runs out. The
    two granularities are held for different lifetimes:

    - a per-jti entry for the token's remaining life plus
      ``REVOCATION_ENTRY_MARGIN_SECONDS``, capped at
      ``max_revocation_entry_ttl()`` and given in full to a token with no
      ``exp`` (``revocation_entry_ttl``, the one rule for every writer);
    - a watermark for that ceiling plus ``MAX_MINT_BASIS_CARRY_SECONDS`` plus
      ``REVOCATION_CLOCK_ALLOWANCE`` rounded up to a second, whatever lifetime
      the user's tokens were minted with
      (``AuthService._watermark_ttl_seconds``). Each new watermark for the user
      restarts it.
    """

    @abstractmethod
    async def add_revoked_token(self, jti: str, ttl: int) -> None:
        """Add token JTI to revocation list.

        Never shortens a live entry for the JTI, and leaves a claim's entry a
        claim's (#2764): an unauthenticated ``/revoke`` must not cut short the
        entry that makes a redeemed refresh token single-use.

        Args:
            jti: JWT ID to revoke
            ttl: Time to live in seconds (``revocation_entry_ttl``)
        """
        ...

    @abstractmethod
    async def is_revoked(self, jti: str) -> bool:
        """Check if token JTI is revoked.

        Args:
            jti: JWT ID to check

        Returns:
            True if revoked, False otherwise
        """
        ...

    @abstractmethod
    async def claim_token(self, jti: str, ttl: int) -> "RefreshClaim":
        """Revoke a JTI only if no live entry has it: the single-use claim (#2764).

        Writing the entry and learning that nobody had written it are one
        step. While the entry stands, at most one claim of the JTI answers
        ``CLAIMED``; a claim whose write is lost answers none. After any claim
        ``is_revoked`` is True.

        Args:
            jti: JWT ID to claim
            ttl: Time to live in seconds (``revocation_entry_ttl``)

        Returns:
            ``CLAIMED`` for the caller whose write created the entry, else who
            holds it: ``ALREADY_REDEEMED`` (a claim) or ``REVOKED``.
        """
        ...

    @abstractmethod
    async def revoke_user_tokens_before(
        self, user_id: str, revoked_at: float, ttl: int, *, sweep: bool = True
    ) -> None:
        """Raise the user's revocation watermark to ``revoked_at``.

        Every token for this user whose basis is at or before ``revoked_at``
        becomes invalid. A stored watermark above ``revoked_at``, and no more
        than ``REVOCATION_MONOTONE_WINDOW`` ahead of the later of it and the
        store's own clock, is kept (#2050 —
        ``revoke_user_tokens``'s final stamp sits ahead of ``now``, and an
        overlapping revocation's first write must not lower it). One further
        ahead, or corrupt, is overwritten, not compared, so a revocation always
        lands and a far-future value cannot renew itself. Either way the entry
        takes the new ``ttl``.

        Args:
            user_id: User whose tokens are being revoked
            revoked_at: Revocation instant as a Unix timestamp (seconds, and
                the fraction is significant: a precise basis is compared
                against it unfloored)
            ttl: Time to live in seconds; must outlive the longest-lived token
                the deployment issues MEASURED FROM ITS BASIS — the schema
                CEILING on token lifetime (``MAX_TOKEN_LIFETIME_DAYS``) plus
                ``MAX_MINT_BASIS_CARRY_SECONDS``, since a token's basis (what
                the watermark compares against) can trail the mint by up to the
                hand-off artifact's TTL (#831), plus the final stamp's
                ``REVOCATION_CLOCK_ALLOWANCE`` rounded up to a second, since
                that stamp sits ahead of its write — or tokens could outlive
                the watermark that revokes them.

                **The ceiling, NOT the configured lifetime** (#828). Sizing
                against the current configuration covers every mint path, but
                only under the configuration in force at the moment of
                revocation: an operator lowering
                ``JWT_REFRESH_TOKEN_EXPIRY_DAYS`` while longer-lived tokens are
                outstanding gets a watermark that expires before them. At the
                shipped defaults the difference is 13x (7 days against 90), so
                an implementer sizing storage from the old rule would
                under-provision by that much. ``AuthService._watermark_ttl_seconds``
                is the one caller and computes it.
            sweep: Whether a store with an expiry sweep runs it on this write.
                ``revoke_user_tokens`` sweeps on its first write only.
        """
        ...

    @abstractmethod
    async def is_user_revoked(self, user_id: str, basis: "RevocationBasis") -> bool:
        """Check a token's basis against the user's revocation watermark.

        Args:
            user_id: User ID from the token's ``sub`` claim
            basis: ``fm_basis`` (precise) or ``iat`` (whole seconds), as
                ``revocation_reason`` resolved it

        Returns:
            True if the watermark covers the basis: ``basis <= watermark``
            when precise, ``iat <= floor(watermark)`` otherwise. A stored
            value that is not a finite number raises ``CorruptRevocationEntry``.
        """
        ...

    @abstractmethod
    async def revocation_state(
        self,
        jti: Optional[str],
        user_id: Optional[str],
        basis: Optional["RevocationBasis"],
    ) -> Tuple[bool, bool]:
        """Both arms' raw answers for one token: ``(token_revoked, user_revoked)``.

        Deliberately not a second revocation rule: it returns the two booleans
        and composes nothing. ``revocation_reason`` remains the one place that
        decides which answer wins and what a missing claim means, so a store
        implementing this cannot drift from the rule — only from the number of
        round trips it takes to answer.

        **Abstract, like every other method here.** It is the one the request
        path actually calls, so a store that does not implement it fails on
        every authenticated request — and before #1478 ``AuthService._is_revoked``
        turned that into "not revoked", so the symptom was revocation silently
        OFF rather than an error anybody saw. The check fails closed now, and
        the resulting ``AttributeError`` is a programming error rather than a
        store read failure, so it is deliberately NOT laundered into
        "revocation state unknown" — but an abstract method is still what stops
        the question arising. A concrete default on this class would let a
        subclass inherit an answer it never considered; instead the two shapes
        are offered explicitly and an implementer picks one:

        * :class:`SequentialRevocationState` — the obvious pair of calls, right
          for any store whose reads are free (Redis, the in-memory doubles);
        * a hand-written override — for a store whose reads each cost something.
          ``SqlTokenRevocationStore`` answers in one session and one query,
          because two cost 17.7ms per request against 9.3ms for one (#828).
        """
        ...

    @abstractmethod
    async def cleanup_expired(self) -> int:
        """Clean up expired revocation entries.

        Returns:
            Count of entries cleaned up
        """
        ...

    @abstractmethod
    async def count_user_watermarks(self) -> int:
        """Number of per-user watermarks that can still revoke something.

        Per-jti entries are not counted, and neither is a watermark whose TTL
        has elapsed. A measurement for the revocation-watermark gauge: no
        revocation decision reads it. It is deployment-wide, so every replica
        reading the same store reports the same value.

        Returns:
            Count of live per-user watermarks
        """
        ...


class SequentialRevocationState:
    """``revocation_state`` for a store whose reads are free.

    The obvious pair of calls, with the short-circuit the request path has
    always had: a revoked jti means the watermark is never consulted. Mixed in
    rather than defaulted on :class:`ITokenRevocationStore`, so that answering
    both arms in two round trips is a CHOICE a store records in its bases — a
    store that ought to batch cannot acquire this by forgetting to think about
    it, and `MagicMock(spec=ITokenRevocationStore)` covers the method because
    the interface declares it.

    Mix in BEFORE the interface, so this wins the MRO::

        class MyStore(SequentialRevocationState, ITokenRevocationStore): ...
    """

    async def revocation_state(
        self,
        jti: Optional[str],
        user_id: Optional[str],
        basis: Optional[RevocationBasis],
    ) -> Tuple[bool, bool]:
        if jti and await self.is_revoked(jti):
            return True, False
        if user_id and basis is not None:
            return False, await self.is_user_revoked(user_id, basis)
        return False, False
