"""The answer of an operator route whose token revocation did not finish (#3220).

The role and deactivation routes save their change before they revoke, so their
answer names the saved change. The time and the exception's name go to the log
only.
"""

import logging
from typing import Any, Dict

from fastapi import HTTPException

from faultmaven.modules.auth.exceptions import (
    TokenRevocationIncomplete,
    revocation_outcome,
    revocation_watermark,
)
from faultmaven.utils.loggable_key import loggable_id

logger = logging.getLogger(__name__)

#: ``x-error-code`` when a watermark is in force: earlier tokens are refused,
#: but one minted shortly before or during the request may survive.
REVOCATION_UNCONFIRMED = "REVOCATION_UNCONFIRMED"
#: ``x-error-code`` when none is known: every existing token may be valid.
REVOCATION_NOT_IN_FORCE = "REVOCATION_NOT_IN_FORCE"

REVOCATION_INCOMPLETE_RESPONSES: Dict[int | str, Dict[str, Any]] = {
    500: {
        "description": (
            "With `x-error-code`, the token revocation did not finish. "
            f"`{REVOCATION_UNCONFIRMED}`: earlier tokens are refused, but a "
            "session started shortly before or during the request may still be "
            f"active. `{REVOCATION_NOT_IN_FORCE}`: no revocation was confirmed; "
            "treat the user's existing tokens as valid until they expire. With "
            "either code a role change or deactivation was saved: do not repeat "
            "it; finish with `POST /api/v1/auth/users/{user_id}/revoke-tokens`, "
            "which is safe to repeat. Without a code, the answer says nothing "
            "about what was saved."
        ),
        "headers": {
            "x-error-code": {
                "description": "What the unfinished revocation left, when sent.",
                "schema": {
                    "type": "string",
                    "enum": [REVOCATION_UNCONFIRMED, REVOCATION_NOT_IN_FORCE],
                },
            }
        },
    }
}

_REFUSED = (
    "are refused, but a session started shortly before or during this request "
    "may still be active."
)


def revocation_incomplete(
    exc: TokenRevocationIncomplete, user_id: str, saved: str = "", none_known: str = ""
) -> HTTPException:
    """Log the outcome and build the 500.

    ``saved`` names the change that landed and ``none_known`` what holds of the
    tokens when no watermark is known; the revoke-tokens route, which saves
    nothing and answers before the id is looked up, passes neither. No
    ``Retry-After``: repeating a saved change is refused."""
    logger.error(
        "Token revocation did not finish: "
        + revocation_outcome(exc, "Their outstanding tokens may still be valid."),
        extra={"target_user_id": loggable_id(user_id)},
        exc_info=exc,
    )
    if saved:
        in_force = f"{saved} Tokens issued earlier {_REFUSED}"
        none_known = f"{saved} {none_known}"
        remedy = (
            "Do not repeat this request. To finish, revoke the user's tokens with "
            f"POST /api/v1/auth/users/{user_id}/revoke-tokens. This is an API call; "
            "the dashboard has no control for it. Reload the list to see the saved "
            "change."
        )
    else:
        in_force = f"Tokens issued earlier to '{user_id}' {_REFUSED}"
        none_known = (
            f"No revocation was confirmed for '{user_id}': treat that account's "
            "existing tokens as valid until they expire."
        )
        remedy = (
            "This answer does not confirm that the id names an account. Send this "
            "request again to finish."
        )
    code, tokens = REVOCATION_NOT_IN_FORCE, none_known
    if revocation_watermark(exc) is not None:
        code, tokens = REVOCATION_UNCONFIRMED, in_force
    return HTTPException(
        status_code=500, detail=f"{tokens} {remedy}", headers={"x-error-code": code}
    )
