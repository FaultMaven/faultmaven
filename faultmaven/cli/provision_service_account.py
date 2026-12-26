"""Provision a service account an OAuth refresh-token credential (ADR-012 D10).

Under AUTH_MODE=oauth the passwordless dev-login endpoints are not mounted, so
the Slack agent — which authenticates via dev-login today — has no credential.
This script mints it one: an initial refresh token that the agent presents to
POST /api/v1/auth/oauth/token (grant_type=refresh_token) to obtain access
tokens, receiving a rotated refresh token each time.

The refresh window slides: every refresh issues a fresh token, so a running
agent never needs a human again. Re-run this script to recover if the agent
loses its rotated token or stays down past the window (JWT_REFRESH_TOKEN_EXPIRY_DAYS,
default 7 days).

The token is printed ONCE and is not recoverable afterwards — nothing stores it
server-side. Treat the output as a secret.

Usage (``fm-provision-service-account``, installed with the package):
    # Interim single global Slack service account
    fm-provision-service-account --username slack-agent

    # Multi-tenant (TENANT_PROVIDER=multi): the ENTERPRISE is REQUIRED — the
    # credential's enterprise is the account's, and one without an enterprise is
    # refused on every request it makes (ADR-017 D1/D6). A username serves one
    # enterprise. ``-o`` is the short form of ``--enterprise-id``; read the id
    # from ``enterprises``.
    fm-provision-service-account -u slack-agent \
        --enterprise-id <enterprise uuid>

    # Bind it to the OAuth client the agent refreshes under (default:
    # faultmaven-slack-agent, the Slack agent's FAULTMAVEN_OAUTH_CLIENT_ID)
    fm-provision-service-account -u slack-agent --client-id faultmaven-slack-agent

    # Capture straight into a file without it reaching the terminal/scrollback
    fm-provision-service-account -u slack-agent --token-only > token.txt

In a Kubernetes deployment, run it in the API pod:
    kubectl exec -it deploy/faultmaven-api -- \
        fm-provision-service-account -u slack-agent --token-only
"""

# First: the process outputs go through the log chain from here on (#2888).
from faultmaven.cli import _log_chain  # isort: skip

import argparse
import sys

from faultmaven.cli._container import run_with_container
from faultmaven.cli._database_gate import require_persistent_database_or_exit
from faultmaven.config.settings import AuthMode, get_settings
from faultmaven.config.tls_root_set import apply_root_set
from faultmaven.container import container
from faultmaven.modules.auth.domain.services.service_account_provisioning import (
    SERVICE_ACCOUNT_KIND,
    SERVICE_CLIENT_ID,
    SLACK_SERVICE_CHANNEL,
    VALID_ACCOUNT_KINDS,
    VALID_SERVICE_CHANNELS,
    ServiceAccountProvisioningError,
    provision_service_account_credential,
)


async def provision(
    username: str,
    account_kind: str,
    service_channel: str | None,
    token_only: bool,
    enterprise_id: str | None = None,
    client_id: str = SERVICE_CLIENT_ID,
) -> bool:
    """Provision the account and print its credential."""

    def status(*args) -> None:
        """Print progress to stderr so --token-only leaves stdout pure.

        Flushed on every call: the token goes to stdout and the surrounding
        banner to stderr, and unflushed buffers would reorder them.
        """
        print(*args, file=sys.stderr, flush=True)

    def emit_token(token: str) -> None:
        print(token, flush=True)

    settings = get_settings()
    if settings.auth.auth_mode != AuthMode.OAUTH:
        status(
            f"❌ AUTH_MODE is '{settings.auth.auth_mode.value}', not 'oauth'.\n"
            "   Service-account credentials exist because oauth mode drops "
            "dev-login.\n"
            "   In local mode the agent should keep using dev-login."
        )
        return False

    if not token_only:
        status("=" * 80)
        status("Provision Service Account Credential")
        status("=" * 80)

    status("\nInitializing...")
    await container.initialize()

    user_store = container.get_user_store()
    if not user_store:
        status("❌ Failed to get user store from container")
        return False

    # The RS256 generator registered for oauth mode — the same instance the
    # request path validates with.
    token_generator = getattr(container, "jwt_token_generator", None)

    try:
        credential = await provision_service_account_credential(
            username=username,
            user_store=user_store,
            token_generator=token_generator,
            account_kind=account_kind,
            service_channel=service_channel,
            enterprise_id=enterprise_id,
            client_id=client_id,
        )
    except ServiceAccountProvisioningError as e:
        status(f"❌ {e}")
        return False
    except Exception as e:  # pragma: no cover - defensive
        status(f"❌ Failed to provision '{username}': {e}")
        return False

    user = credential.user
    if credential.account_created:
        status(f"\n✅ Created service account '{user.username}'")
    else:
        status(f"\n✅ Found existing account '{user.username}'")
    if credential.account_kind_corrected:
        status(
            f"   Corrected account_kind → '{account_kind}', "
            f"service_channel → {service_channel!r}, "
            f"enterprise → '{user.enterprise_id}'"
        )
    status(f"   Bound to OAuth client: {client_id}")

    if token_only:
        emit_token(credential.refresh_token)
        status("\n⚠️  Refresh token written to stdout. Store it as a secret.")
        return True

    expires = credential.expires_at.isoformat() if credential.expires_at else "unknown"
    status("")
    status("Account:")
    status(f"  User ID:      {user.user_id}")
    status(f"  Username:     {user.username}")
    status(f"  Account kind: {user.account_kind}")
    status(f"  Serves:       {getattr(user, 'service_channel', None) or '—'}")
    status(f"  Roles:        {user.roles}")
    if enterprise_id:
        # Only under multi-tenant is an enterprise named; showing it makes
        # the credential's tenant visible to the operator minting it.
        status(f"  Enterprise:   {getattr(user, 'enterprise_id', enterprise_id)}")
    status("")
    status("=" * 80)
    status("REFRESH TOKEN — shown once, not recoverable. Store it as a secret.")
    status("=" * 80)
    emit_token(credential.refresh_token)
    status("=" * 80)
    status(f"  Unused, this token expires: {expires}")
    status("")
    status("Next steps:")
    status("  1. Store it where the agent reads its credential from")
    status("     (faultmaven-slack-agent: FAULTMAVEN_REFRESH_TOKEN).")
    status("  2. The agent refreshes before expiry and persists each rotated")
    status("     token; no further human action is needed.")
    status("  3. Lost token or an outage longer than the refresh window?")
    status("     Re-run this script to issue a new one.")
    status("")
    return True


def main():
    _log_chain.install_command_logging()
    apply_root_set()
    parser = argparse.ArgumentParser(
        description="Mint an OAuth refresh-token credential for a service account",
        formatter_class=argparse.RawDescriptionHelpFormatter,
    )
    parser.add_argument(
        "--username",
        "-u",
        required=True,
        help="Service account username (interim: slack-agent)",
    )
    parser.add_argument(
        "--account-kind",
        "-k",
        default=SERVICE_ACCOUNT_KIND,
        choices=sorted(VALID_ACCOUNT_KINDS),
        help=f"ADR-017 D6 account kind to enforce (default: {SERVICE_ACCOUNT_KIND})",
    )
    parser.add_argument(
        "--service-channel",
        "-c",
        default=SLACK_SERVICE_CHANNEL,
        choices=sorted(VALID_SERVICE_CHANNELS),
        help=(
            "Which integration this service account serves (default: "
            f"{SLACK_SERVICE_CHANNEL}). Ignored for --account-kind individual, "
            "which serves none"
        ),
    )
    parser.add_argument(
        "--enterprise-id",
        "-o",
        default=None,
        help=(
            "FaultMaven enterprise the credential acts within. Required under "
            "TENANT_PROVIDER=multi; omit on a single-tenant deployment"
        ),
    )
    parser.add_argument(
        "--client-id",
        default=SERVICE_CLIENT_ID,
        help=(
            "OAuth client the credential is bound to; the agent must refresh "
            f"under it (default: {SERVICE_CLIENT_ID})"
        ),
    )
    parser.add_argument(
        "--token-only",
        action="store_true",
        help="Print only the token on stdout (progress goes to stderr)",
    )
    args = parser.parse_args()

    require_persistent_database_or_exit()

    success = run_with_container(
        provision(
            args.username,
            args.account_kind,
            args.service_channel,
            args.token_only,
            args.enterprise_id,
            args.client_id,
        ),
        container=container,
    )
    sys.exit(0 if success else 1)


if __name__ == "__main__":
    main()
