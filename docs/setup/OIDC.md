# Single sign-on (OIDC) and per-user approvals

Since v0.17 OpsPilot can sign users in through an OpenID Connect identity provider instead of the shared
passphrases. Each person then has their own identity and roles, the audit log records who did what, and nobody can
approve the action of an investigation they started. Passphrases remain the default for a single-person local
install. Decisions D189–D193.

## How it works

```text
browser ──(cookie)──▶ web server (BFF) ──(Bearer <user's access token>)──▶ API ──▶ database
   │                      │  code + PKCE, client secret                    │ verifies signature (JWKS), issuer,
   └──── sign in ────▶ identity provider ◀──── discovery, JWKS ────────────┘ audience, expiry; maps roles
```

- The web server runs the authorization code flow with PKCE as a confidential client. Tokens stay on the server, in
  an encrypted HttpOnly cookie; the browser never sees them. Access tokens are refreshed 30 s before they expire.
- The API verifies every `/api/v1` request's access token itself. The web server cannot vouch for a user; it asks the
  API (`GET /api/v1/auth/me`) who the token belongs to. `OPERATOR_TOKEN` is not accepted as an identity.
- Roles come from a claim in the access token:

| OpsPilot role | Can | Default provider role |
|---|---|---|
| viewer | read incidents, investigations, approvals, alerts, connectors; search the knowledge base | `opspilot-viewer` |
| operator | also create incidents, start, resume and cancel investigations, ingest, dismiss alerts | `opspilot-operator` |
| approver | also approve or reject proposed actions, **except on investigations they started** | `opspilot-approver` |

Operator and approver each include viewer. A user with none of the roles is refused (`403`) and sees "Your account
has no OpsPilot role" on the sign-in page.

## Try it locally with Keycloak

```bash
make oidc-up
```

This starts Keycloak 26.8.2 on `127.0.0.1:8180` with an `opspilot` realm and writes, under `var/oidc/` (owner-only,
never printed, regenerated each run):

- `oidc.env`: the API and web settings below, with a fresh client secret;
- `users.env`: passwords for three test users: **alice** (operator and approver), **bob** (approver), **carol** (viewer).

Restart OpsPilot with those settings:

```bash
set -a && . var/oidc/oidc.env && set +a && make stop && make dev
```

Open the app, choose **Sign in with single sign-on**, and sign in as alice. Start an investigation of INC-001: when
it asks for approval, alice's **Approve** is refused ("separation of duties"). Sign in as bob in another browser
profile and approve it. `make oidc-down` removes Keycloak and the generated files. Keycloak's database is in memory,
so every `make oidc-up` starts from a fresh realm. No Keycloak admin account is created.

## Settings

API (never sent to the web process):

| Variable | Default | Meaning |
|---|---|---|
| `AUTH_MODE` | `token` | `oidc` turns on token verification for every `/api/v1` request |
| `OIDC_ISSUER` | — | issuer URL; https, or http on loopback only. Discovery is `<issuer>/.well-known/openid-configuration` |
| `OIDC_AUDIENCE` | `opspilot-api` | must be in the access token's `aud` |
| `OIDC_ROLES_CLAIM` | `groups` | dotted path to a list (Keycloak realm roles: `realm_access.roles`) |
| `OIDC_USERNAME_CLAIM` | `preferred_username` | shown in the UI and the audit log (`sub` is the identity) |
| `OIDC_VIEWER_ROLES`, `OIDC_OPERATOR_ROLES`, `OIDC_APPROVER_ROLES` | `opspilot-<role>` | comma-separated provider role or group names |
| `OIDC_JWKS_CACHE_SECONDS` | `600` | signing keys are refetched at most every 30 s when a token names an unknown key |

Web server:

| Variable | Meaning |
|---|---|
| `OPSPILOT_WEB_AUTH_MODE` | `passphrase` (default) or `oidc`. In `oidc` passphrase sign-in is refused |
| `OPSPILOT_WEB_OIDC_ISSUER` | the same issuer |
| `OPSPILOT_WEB_OIDC_CLIENT_ID`, `OPSPILOT_WEB_OIDC_CLIENT_SECRET` | the confidential client (secret: 16+ characters, server side only) |
| `OPSPILOT_WEB_SESSION_SECRET` | still required: the cookie encryption key is derived from it |
| `OPSPILOT_WEB_ORIGIN` | set it when the app is not reached at the address the web server sees; redirect URIs use it |

## Configuring another provider

Any provider that supports the authorization code flow with PKCE, publishes a JWKS and issues **JWT access tokens**
should work. Only Keycloak has been tested. Register a confidential client with:

- redirect URI `<web origin>/api/auth/oidc/callback` and post-logout redirect URI `<web origin>/login`;
- scopes `openid profile`;
- an access-token audience of `OIDC_AUDIENCE` (Keycloak: an audience mapper; Entra ID: an app ID URI; Okta and
  Auth0: a custom authorization server or API identifier);
- a claim listing the user's roles or groups, named by `OIDC_ROLES_CLAIM`.

Providers whose access tokens are opaque (not JWTs) are not supported.

## What it does not do

- Identity applies to people using the web app or calling the API with a token. The Alertmanager webhook keeps its
  own token; `/health/live` and `/health/ready` stay open for process managers.
- In passphrase mode there is still one shared operator identity, so separation of duties is not enforced there.
- Revoking a user at the provider takes effect at the next token refresh (within the access token's lifetime,
  5 minutes in the local realm), not immediately.
- Sign-out ends the provider session through its end-session endpoint; the provider may ask to confirm.
- Requests made in parallel just before the access token expires may each refresh it with the same refresh token.
  Keycloak's default allows that; a provider that rotates refresh tokens with reuse detection may then end the
  session, and the user signs in again.
