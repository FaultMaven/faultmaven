# Service Account Credentials

How a non-human actor — today the Slack agent — authenticates to the FaultMaven
API. Implements ADR-012 D10.

> For the surrounding procedure — choosing between a human and a service
> account, and provisioning the tenant this credential names — see
> [`../account-provisioning.md`](../account-provisioning.md).

## Why this exists

At `AUTH_MODE=local`, the Slack agent authenticates with passwordless dev-login
(`POST /api/v1/auth/dev-login`, username `slack-agent`). At `AUTH_MODE=oauth`
that endpoint is not mounted and returns 404, so the agent needs a credential of
its own.

FaultMaven does not have a client-credentials/M2M grant, and does not need one:
the existing `refresh_token` grant is already headless. An operator mints one
initial refresh token; the agent exchanges it for access tokens and receives a
rotated refresh token each time. No human interaction after the bootstrap.

The human sign-in path (WorkOS AuthKit, ADR-015) is unrelated — WorkOS is never
in the service account's path. FaultMaven mints and owns these tokens.

## Minting a credential

`fm-provision-service-account` is a console entrypoint shipped with the
installed package (`faultmaven/cli/provision_service_account.py`), so it is on
`PATH` in the API pod and in any environment where `pip install -e .` has been
run.

Run it in the API environment (it reads the same settings and signing keys the
API verifies tokens with):

```bash
fm-provision-service-account --username slack-agent
```

In Kubernetes:

```bash
kubectl exec -it deploy/faultmaven-api -- \
    fm-provision-service-account -u slack-agent --token-only
```

The script:

1. Creates the account if it is missing, with `account_kind='service'` and
   `service_channel='slack'` (ADR-017 D6), or reuses the existing account —
   keeping its `user_id`, so historical Slack cases stay attached to it. It
   creates no account whose username contains `@`, whatever the kind: that
   account's email would be the address, and its owner's sign-in would be refused.
2. Corrects **both** fields if the account exists with either one wrong. Both,
   because they answer different questions and only the second decides the
   derived `cases.source`: an account carrying the right kind and a NULL channel
   opens cases stamped `copilot`, permanently — `cases.source` is immutable.
   A person's or an administrator's account is refused instead. That is an
   `individual` one with a password, an SSO identity, the `admin` or
   `platform_admin` role, or an email address that is neither generated
   (`<username>@faultmaven.example`) nor on `local.faultmaven`. Use another
   username.
3. Mints an initial refresh token and prints it **once**.

There are exactly two account kinds — `individual` (a human) and `service` (an
agent acting for an integration) — and which integration a service account
serves is the separate `service_channel` column. That separation is what lets a
second integration be a new channel rather than a third account kind.
`--service-channel` selects it (default `slack`); `--account-kind individual`
serves none and the channel is forced to NULL.

`--token-only` puts the token alone on stdout and all progress on stderr, so it
can be redirected straight into a secret without touching the terminal.

The token is not recoverable afterwards. Nothing stores it server-side —
refresh tokens are stateless JWTs; only *revocations* are stored (in Redis).

Requires `AUTH_MODE=oauth`. In local mode the script refuses and tells you to
keep using dev-login.

## Multi-tenant: the credential names its tenant

Under `TENANT_PROVIDER=multi` (Cloud), `--enterprise-id` is **required**:

```bash
fm-provision-service-account \
    -u slack-agent --enterprise-id 22222222-2222-2222-2222-222222222222
```

The tenant is the **enterprise** (ADR-017 D1), and it is a column:
`users.enterprise_id`, NOT NULL, one per account. The script writes it to the
ROW as well as stamping it on the object it signs — the refresh paths mint the
`enterprise_id` claim from the row, so a credential whose row was never moved
works exactly once and is refused from its first refresh onward.

The enterprise id is the FaultMaven enterprise UUID — `fm-provision-sso-org`
reports it when it provisions the tenant, and it is what your operator records
should hold. It is *not* the IdP's `org_01H…` identifier. No **organization** is
involved: an organization is a billing target created by payment (ADR-017 D5),
and a service account is metered against whatever organization its installer is
in, or the personal allowance if none.

The script refuses, before touching the account:

| Refusal | Why |
|---------|-----|
| Multi-tenant with no `--enterprise-id` | A tenant-less credential resolves to an **empty** enterprise claim, and every request it makes is then refused at `bind_request_enterprise_context`. The credential would be dead on arrival, and the failure would only surface as the agent's first API call being rejected. |
| `--enterprise-id` set to the Standalone sentinel (`00000000-0000-0000-0000-000000000002`) | The sentinel identifies the single-tenant *deployment*, not a tenant — the global-KB write policy keys on it. It is refused at mint as well as at bind. |
| Single-tenant with `--enterprise-id` | A single-tenant deployment has exactly one tenant, so the flag cannot be honoured. Omit it. |
| The account already belongs to another enterprise | A username serves one enterprise: an earlier credential refreshes into whatever enterprise the account's row names, so moving the account would carry its running agent with it. Provision under another username. Only an account still on the Standalone sentinel is moved to the enterprise you name. |

The claim then rides rotation. Both refresh paths — `POST /auth/refresh` and the
oauth refresh grant the agent uses (`POST /auth/oauth/token`,
`grant_type=refresh_token`) — mint the next pair's `enterprise_id` claim from the
reloaded account's own row, so the tenant survives an unbounded number of
rotations without the operator touching it again.

If the agent starts getting 403s at bind time after an otherwise healthy
provisioning run, decode its refresh token (`enterprise_id` claim) — an empty
claim means the credential was minted tenant-less and must be re-provisioned with
`--enterprise-id`.

Standalone / single-tenant deployments ignore all of this: the claim is the
Standalone sentinel, which there is the correct answer.

## How the credential renews

- The agent calls `POST /api/v1/auth/oauth/token` with
  `grant_type=refresh_token` and receives a new access token **and a new refresh
  token**. Either encoding works — RFC 6749 §3.2 form encoding, which is what
  `curl -d` sends, or JSON:

  ```bash
  curl -s -X POST "$FAULTMAVEN_URL/api/v1/auth/oauth/token" \
    -d grant_type=refresh_token \
    -d "refresh_token=$FAULTMAVEN_REFRESH_TOKEN" \
    -d client_id=faultmaven-slack-agent
  ```

  The `client_id` is the agent's `FAULTMAVEN_OAUTH_CLIENT_ID` (default
  `faultmaven-slack-agent`). The OAuth metrics label a `client_id` only when it
  is in `OAUTH_ALLOWED_CLIENTS`; until the agent's id is listed there, its
  refreshes count under `client_id="unknown"`. That list is the authorize
  allowlist, so listing the id also admits it on
  `GET /api/v1/auth/oauth/authorize`. A change takes effect at restart.

  The credential is bound to one client (#2750). `fm-provision-service-account`
  stamps `--client-id` (default `faultmaven-slack-agent`) into the token and
  prints it; the grant refuses the token with `invalid_grant` under any other
  `client_id`, and every rotation keeps the binding. Set `--client-id` to the
  agent's `FAULTMAVEN_OAUTH_CLIENT_ID`. A credential that a tool refreshes under
  another client must be re-minted with `--client-id <that client>`. A
  credential minted with no client is bound at its first refresh, but only to a
  known client: one in `OAUTH_ALLOWED_CLIENTS`, or `faultmaven-slack-agent`;
  under any other client it is refused.

  A refusal comes back as an RFC 6749 §5.2 object — `{"error": "invalid_grant",
  "error_description": "..."}` — so the code, not the prose, is what to branch
  on.
- **Rotation is unconditional.** The presented refresh token is single-use: it
  is revoked as part of the exchange. The agent must persist the returned token
  *before* relying on it (write-before-use).
- The window **slides**. Each refresh mints a fresh token with a full
  `JWT_REFRESH_TOKEN_EXPIRY_DAYS` (default 7 days) lifetime. There is no absolute
  cap, so a continuously running agent never needs re-provisioning.

## Lockout modes and recovery

Recovery from every mode below is the same: **re-run the provisioning script**
and give the agent the new token. Re-running does not revoke previously issued
credentials, so it is safe to run against a still-healthy agent.

| Mode | What happens |
|------|--------------|
| Crash between refreshing and persisting | The presented token was already revoked server-side; the unpersisted new one is lost. The agent restarts with a dead credential. |
| Concurrent refresh | Two refreshes with the same token: the first rotates it, the second presents a revoked token and fails. The agent single-flights refreshes to prevent this; running more than one replica against one credential reintroduces it. |
| Outage longer than the refresh window | The stored refresh token expired. |
| Account deactivated | A refresh reloads the user and rejects inactive accounts. Reactivate the account, then re-run. |
| Client mismatch | The refresh is refused because the credential is bound to a client other than the one the agent sends. Re-run with `--client-id` equal to the agent's `FAULTMAVEN_OAUTH_CLIENT_ID`. |

The agent reports an expired or revoked credential as a re-bootstrap error
rather than retrying, so this shows up in its logs as a clear operator action.

## Revoking access

Deactivate the account. Both refresh paths reload the user and reject an
inactive one, so the credential stops renewing and the last access token expires
within `JWT_ACCESS_TOKEN_EXPIRY_MINUTES` (default 15 minutes).

To cut off outstanding access tokens immediately rather than waiting out that
window, also call `POST /api/v1/auth/users/{user_id}/revoke-tokens` (admin).
It writes a per-user revocation watermark, which invalidates every token the
account already holds (#769). Deactivation remains the durable control — it
stops the credential renewing — while the watermark closes the access-token
expiry window.

**Revocation survives a restart** (#828). Standalone records it in the
`token_revocations` table rather than in the in-process FakeRedis it used to,
so a restart during incident response no longer re-opens the window. Cloud is
unchanged: its cache is a real Redis, which outlives the API pod. Deactivating
as well as revoking is still the stronger move — it stops the credential
renewing — but it is no longer the only control that survives.

One operational limit to know before relying on it:

- **Upgrading across the #769 key-namespace change orphans older entries.**
  Per-token keys moved from `{prefix}{jti}` to `{prefix}jti:{jti}`, so
  revocations recorded by an earlier build are no longer read. Access tokens
  age out within `JWT_ACCESS_TOKEN_EXPIRY_MINUTES`, but a refresh token revoked by
  rotation or logout would come back for its full lifetime. Flush the
  `{prefix}*` keyspace (default prefix `revoked:token:`) as part of that
  upgrade if any previously revoked credential must stay dead. Standalone
  deployments upgrading across #828 are in the same position for a different
  reason: entries written to FakeRedis by an earlier build were never on disk
  to carry over.

## Rolling back to dev-login

Only possible while the backend is in `local` mode — `oauth` mode does not serve
dev-login at all. Clear the agent's `FAULTMAVEN_REFRESH_TOKEN` and set
`FAULTMAVEN_DEV_LOGIN_USERNAME=slack-agent`. If the backend has already cut over
to `oauth`, rolling the agent back means rolling the backend's `AUTH_MODE` back
with it.

## Blast radius

A failure of this credential degrades **Slack only**. The dashboard and Copilot
authenticate through WorkOS/PKCE and are unaffected.
