# Abstract Information Management and Authority Service (_aimaas_) 

_aimaas_ aims to be a central authoritative web service for information management. Main aspects in
(future) development are:

* [EAV](https://en.wikipedia.org/wiki/Entity%E2%80%93attribute%E2%80%93value_model) data model
* Modular architecture
* Easy to use interfaces for humans (WebUI) and machines (API)
* Role-based permission management
* Traceability of information changes

For more details on _aimaas_ see: 
[Philosophy & Architecture](https://github.com/SUSE/aimaas/wiki/Philosophy-&-Architecture).

## Status

This project is currently under _active development_.

# Getting started

We assume that interested parties are familiar with Python, JavaScript, FastAPI and NodeJs.

## Setup
In a nutshell, these are the steps to set up a development environment:

1. Install PostgreSQL.
2. Create a database.
3. Backend
   1. Create a file with environment variable definitions (See [config.py](backend/config.py) for 
      which variables are available/required).
   2. Create a Python virtualenv (Our suggestion: Python 3.12).
   3. Install Python dependencies with `pip`.
   4. Run database migrations: `alembic upgrade head`.
4. Frontend
   1. Install `npm` (and `nodejs`, our suggestion: v20).
   2. Install JS dependencies with `npm install`.

### Updating NPM packages

The safe way to update packages is to run:

```shell
npm update
```

If you want to upgrade more aggressively (i.e. potentially introduce breaking changes) you can 
consider something like this:

```shell
npm install ---no-save npm-check-updates
ncu --upgrade
npm install
```

## Running development servers

### Backend

Having set up the Python backend as described you should now be able to run the backend with this 
command:

```shell
uvicorn backend.main:app --reload  # --env-file <path_to_your_envfile>
```

**Note**: The `--env-file` argument is not required, if your env. file is stored in the project root
directory.

This will run the backend on `localhost:8000`.

### Frontend

Having set up the NodeJS frontend as described you should now be able to run the frontend with this
command:

```shell
cd frontend
npm run dev
```

This will run the frontend on `localhost:8080`.

**Note**: The dev server is configured to proxy API requests to `localhost:8000` by default. If your
backend development server is listening somewhere else, make sure to adjust the proxy target in 
[vite.config.js](frontend/vite.config.js)!

### Authentication

`AUTH_BACKENDS` selects how users log in: a comma-separated list of

| Backend | Login | Configuration |
|---|---|---|
| `local` (default) | username and password stored in aimaas | – |
| `ldap` | username and password checked against LDAP | `LDAP_*`, see `LdapSettings` in [config.py](backend/config.py) |
| `oidc` (alias `suseid`) | "Log in with SUSEID" button | `OIDC_*`, see below |

For example `AUTH_BACKENDS=suseid` (SUSEID only), `AUTH_BACKENDS=suseid,local` (SUSEID, plus
passwords for local accounts such as admins) or `AUTH_BACKENDS=ldap,local`. Password logins try the
backends in the given order. The login menu only shows what is enabled, and unknown names stop the
backend from starting. With SUSEID only, grant permissions to at least one SUSEID user (as an admin
logged in via `local`, or in the database) before removing `local`.

### Login via SUSEID (OIDC)

aimaas can log users in via OpenID Connect (SUSEID). Enable it with `oidc` in `AUTH_BACKENDS` and
configure the client:

| Variable | Default | |
|---|---|---|
| `OIDC_CLIENT_ID`, `OIDC_CLIENT_SECRET` | – | required |
| `OIDC_SERVER_METADATA_URL` | `https://id.suse.com/application/o/aimaas/.well-known/openid-configuration` | |
| `OIDC_SCOPES` | `openid email profile communityUid` | same as SMASH |
| `OIDC_REDIRECT_URI` | derived from the request | set it behind a proxy, e.g. `https://example.com/api/oidc/callback` |
| `OIDC_FRONTEND_URL` | empty (same origin) | where the browser goes after login |
| `OIDC_USERNAME_CLAIM` | `preferred_username` | aimaas username, updated on every login |
| `OIDC_POST_LOGOUT_REDIRECT_URI` | root of the frontend | where SUSEID sends the browser after logout |
| `OIDC_COOKIE_SECURE` | `true` | set to `false` for plain-HTTP development |
| `OIDC_DISPLAY_NAME` | `SUSEID` | label of the login button |

An aimaas account remembers the `sub` and `communityUid` claims of its SUSEID identity, and its
username and email follow SUSEID on every login. SUSEID uses the username as `sub`, so after a
rename there the account is found again via `communityUid`. If a `sub` arrives with a different
`communityUid` than before, the username was given to someone else, who then gets a new account
(e.g. `alice-2`). If it arrives without `communityUid` for an account that has one, the login is
refused.

LDAP accounts from before SUSEID are named after the old UCS username, which SUSEID reports as
`communityUid`. They are linked on first login and renamed to the SUSEID username, so no migration
script is needed (LDAP login keeps working for them, too). Email addresses are not used for linking:
SUSEID marks them unverified, so anyone could claim someone else's (only `email_verified: true`
would link an unbound account without a local password). Self-chosen claims like
`preferred_username` are never used either, and local accounts with a password are never linked.
Deactivated accounts stay locked.

Logins that can't be matched safely end with "Your email address is already used by another aimaas
account" (or a missing-`communityUid` message). This affects SUSEID accounts without `communityUid`
after a rename, and existing accounts not named after the `communityUid`. To link such an account,
an administrator renames it to the user's `communityUid` (accounts never linked to SUSEID) or sets
its `oidc_sub` to the user's current SUSEID username in the database.

Logging out revokes the access token on the server. For SUSEID logins, SUSEID's end-session endpoint
([RP-initiated logout](https://openid.net/specs/openid-connect-rpinitiated-1_0.html)) is opened in a
new tab, so the user stays on the current aimaas page. If the browser blocks that tab, the current
tab goes there instead: ending the SUSEID session matters more.

Requirements for the SUSEID (Authentik) provider of aimaas:

* Access for all employees and nobody else: a policy on the aimaas application that checks SUSEID's
  employee flag (there is no aimaas group; what users may do is managed in aimaas). aimaas does not
  check this itself, so without such a policy every SUSEID account, community accounts included,
  can log in and, for example, see the list of aimaas users.
* The `communityUid` scope, so that renames can be followed (like SMASH).
* To end the SUSEID session on logout, the provider's invalidation flow must contain a *User Logout*
  stage (e.g. `default-invalidation-flow`). With Authentik's provider default, users only "leave"
  aimaas and stay logged in to SUSEID.
* id.suse.com runs Authentik 2025.12, which ignores `post_logout_redirect_uri`: after logging out,
  users end up on SUSEID's login page instead of back in aimaas. From Authentik 2026 on, they return
  to aimaas if the frontend root (e.g. `https://example.com/`) is registered as post-logout redirect
  URI.

[dev/oidc/check_provider.py](dev/oidc/check_provider.py) checks the parts of this that are visible
without logging in (application, client ID, redirect URI, scopes, and on Authentik 2026+ the logout
setup):

```shell
python dev/oidc/check_provider.py https://id.suse.com aimaas-prod \
    --client-id <OIDC_CLIENT_ID> --redirect-uri https://<host>/api/oidc/callback
```

**Note**: Tokens issued before server-side sessions were introduced are no longer accepted, so
everyone has to log in once more after upgrading.

For local development, `dev/oidc` contains an Authentik (the software and version behind SUSEID) with test users
for every login scenario (logout and renames included), plus a Postgres for aimaas:

```shell
docker compose -f dev/oidc/docker-compose.yml up -d   # Authentik on localhost:9000, Postgres on 5433

# backend
PG_HOST=127.0.0.1 PG_PORT=5433 PG_USER=aimaas PG_PASSWORD=aimaas PG_DB=aimaas \
AUTH_BACKENDS=oidc,local OIDC_CLIENT_ID=aimaas-dev OIDC_CLIENT_SECRET=aimaas-dev-secret \
OIDC_SERVER_METADATA_URL=http://localhost:9000/application/o/aimaas/.well-known/openid-configuration \
OIDC_REDIRECT_URI=http://localhost:8080/api/oidc/callback OIDC_COOKIE_SECURE=false \
uvicorn backend.main:app --reload

# end-to-end tests against Authentik (skipped unless AIMAAS_OIDC_LIVE is set)
AIMAAS_OIDC_LIVE=http://localhost:9000 PG_PORT=5433 PG_PASSWORD=aimaas pytest backend/tests/test_oidc_live.py
```

The test users (password `password`) are described in
[dev/oidc/blueprints/aimaas.yaml](dev/oidc/blueprints/aimaas.yaml). The Authentik admin UI is
available as `akadmin` / `akadmin-dev`.

## Building production images

In order to build a production-ready container images you can simply run:

```shell
make all
```

The resulting images can be started like this:

```shell
docker run \
  -d \                                 # Demonize
  --restart unless-stopped \           # Automatically restart
  --name aimaas_ui \                   # Easy to remember name
  aimaas-ui:latest \                   # Our container image

docker run \
  -d \                                 # Demonize
  --restart unless-stopped \           # Automatically restart
  --env-file <path_to_your_envfile> \  # Use the config
  --name aimaas_api \                  # Easy to remember name
  aimaas-api:latest \                  # Our container image
  --workers 4                          # Parameters for `uvicorn`
  --root_path /api
```

**Caveat**: This obviously requires that `make` and `docker` are installed.

**Caveat**: A central assumption is, that the backend is reachable via the same base URL as the 
frontend, e.g. if the frontend is available at `http://example.com/`, the backend is expected at 
`http://example.com/api/`. For the development environment a reverse proxy is pre-configured. On 
production, this needs to be handled explicitly!

## Cheat Sheet

This is a collection of helpful links:

* [Create database migration](https://alembic.sqlalchemy.org/en/latest/autogenerate.html)

# Contributing

Right now anyone can contribute by defining requirements or submitting pull requests.
