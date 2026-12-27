# Spec 009: Backend-First Headless Login Logic & Shared Project Authentication

- **Author:** nacfson
- **Date:** 2026-10-14
- **Status:** Implemented (Merged via PR #40; see [`../../contracts/CONTRACT_AUTH_DOOR.md`](../../contracts/CONTRACT_AUTH_DOOR.md) for current live revocation failure rules, `AUTH-01` Google JIT provisioning settings, and session lifetimes)

---

## Overview

Spec 009 replaces fragile cross-subdomain browser cookies (`PLATFORM_SESSION` with `Domain=pn.*` and `OIDC_AUTH_STATE` cookies) with a **4-layer cookie-free Backend-For-Frontend (BFF) and Internal Gateway/Keycloak sealed session architecture** (`Frontend ➔ Project Backend ➔ Internal Gateway/Keycloak ➔ Project Backend ➔ Frontend`). Each hosted project owns 100% of its login page UI and communicates solely with its own backend (`/api/auth/*` and `/api/*`). The platform authentication gateway (`gateway.identity.svc:8080` and public redirect hop `https://auth.<domain>`) operates strictly as a headless authentication engine:

- **Direct Google OIDC (`kc_idp_hint=google` + `AUTH-01`):** `/oauth/start` passes `kc_idp_hint=google` to Keycloak so users go straight to Google account selection without stopping at an intermediate Keycloak username/password form, paired with `AUTH-01` Just-In-Time broker provisioning (`google jit first broker login`, `VERIFY_PROFILE` disabled, no email-based auto-linking).
- **Stateless Encrypted PKCE State:** `/oauth/start` seals `{ target_url, code_verifier, nonce, ts }` inside the OAuth `state` query parameter using AES-256-GCM keyed from OpenBao Vault (`HMACSecret` with `HMACSecretPrevious` rotation fallback), eliminating `OIDC_AUTH_STATE` cookie drops and gracefully restarting sign-in on consumed/reloaded callbacks.
- **Vault-Sealed `session_handle` & Host-Bound One-Time Handoffs:** `/oauth/callback` seals `{ sid, sub, iss, aud, tokens, rt, iat }` into an opaque `v1.<ciphertext>` `session_handle`, redirects to the Project Backend (`/api/auth/callback`) with a 60s single-use `ticket`, which is exchanged internally over `POST http://gateway.identity.svc:8080/auth/exchange` and bridged to the Frontend via a 30s single-use `PickupCode` (`POST /api/auth/session`). Subsequent `/api/*` calls carry `Authorization: Bearer <session_handle>` with zero cross-subdomain cookies; the Project Backend BFF uses only a short-lived host-only `__Host-pa_nonce` cookie during login initiation to prevent Login CSRF (`CWE-352`).
- **Shared Verification Module (`gateway/pkg/projectauth`):** A zero-dependency Go 1.22 standard-library package (and language-agnostic internal HTTP contract) providing `/api/auth/login`, `/api/auth/callback`, `/api/auth/session`, `/api/auth/logout`, header sanitization, per-project `audience` enforcement, canonical issuer checks, and transparent access-token refresh.

---

## The Problem

1. **Rejected Cross-Subdomain Cookies (RFC 6265 §5.3):** `auth.nacfson.cloud/oauth/callback` previously emitted `Set-Cookie: PLATFORM_SESSION=...; Domain=pn.nacfson.cloud`. Browsers silently drop cookies set by one sibling subdomain (`auth.*`) for another sibling subdomain (`pn.*`).
2. **Broken `OIDC_AUTH_STATE` Cookie Handshakes:** Storing PKCE `code_verifier` values in a browser cookie on `auth.*` caused `400 missing or expired auth state` failures whenever privacy shields, in-app WebViews, clock skew, or back-button/reload navigation occurred.
3. **Intermediate Keycloak Login Screen:** Without `kc_idp_hint=google` and headless redirect orchestration, visitors clicking sign-in on a project's UI were stopped at Keycloak's username/password screen instead of proceeding directly to Google sign-in.
4. **Gateway Validation Bugs:** Internal verification previously failed when comparing public vs. internal realm issuer URLs and passed a non-token `session_state` UUID to Keycloak's OAuth token introspection endpoint (causing active sessions to fail as inactive and failing to refresh short-lived access tokens).
5. **Duplicated Project Integration Logic:** Hosted projects lacked a single reusable Go verification package and uniform language-agnostic HTTP contract, risking verification drift and cross-project credential acceptance.

---

## Goals

- Delegate 100% of login page rendering to each hosted project while keeping the platform gateway strictly headless (`kc_idp_hint=google`, zero pipeline login pages).
- Eliminate cross-subdomain `PLATFORM_SESSION` cookies and `OIDC_AUTH_STATE` browser cookie dependencies via AES-256-GCM encrypted PKCE `state`, Vault-sealed `session_handle` tokens, and one-time `ticket` / `PickupCode` handoffs.
- Survive Gateway pod restarts and rolling updates without logging out active users (by sealing sessions with Vault transit/HMAC keys backed by Keycloak's PostgreSQL session store).
- Fix internal gateway canonical issuer matching (`KEYCLOAK_PUBLIC_URL` falling back to `KEYCLOAK_ISSUER_URL`) and active OAuth access-token introspection with transparent refresh (`X-Refreshed-Session-Handle`).
- Recover gracefully from back-button/reloaded consumed callback URLs by redirecting cleanly to restart sign-in when `state` contains an allowlisted project return URL.
- Provide one zero-dependency Go 1.22 stdlib package (`gateway/pkg/projectauth`) and a plain HTTP/JSON/Header contract on `gateway.identity.svc:8080` usable from any language.

---

## Non-Goals

- Exposing raw Keycloak OAuth access tokens or refresh tokens to browser JavaScript or storing them in Project Backend databases.
- Replacing Keycloak as the root Google OIDC broker or changing `Project_PN`'s existing `(issuer, subject)` learner identity bindings in PostgreSQL.
- Removing Google's single Authorized Redirect URI (`https://auth.nacfson.cloud/oauth/callback`) in Google Cloud Console.
- Introducing gRPC, protobuf codegen, or third-party Go modules in `gateway/`.
- Allowing email-based auto-linking or granting business/admin roles from authentication claims alone.

---

## Key Decisions & Clarifications

### Design Clarifications (2026-10-14)

- **Backend-First Flow:** The Project Frontend communicates exclusively with its own Project Backend (`/api/auth/*` and `/api/*`). The Project Backend receives `/api/auth/callback`, verifies identity and exchanges tickets with `http://gateway.identity.svc:8080`, provisions/loads project user requirements in PostgreSQL, and delivers authenticated state to the Frontend without cross-subdomain platform cookies.
- **4-Layer Cookie-Free Session Ownership:** Keycloak holds the root session in PostgreSQL; Internal `Gateway` seals OAuth/refresh tokens into a Vault-encrypted opaque `session_handle` and encrypts PKCE state without `OIDC_AUTH_STATE` cookies; Project Backend bridges `/api/auth/callback` to the Frontend via a 30s one-time `PickupCode` redeemed at `POST /api/auth/session` for JSON; Frontend sends `Authorization: Bearer <session_handle>` on `/api/*`.

### Architectural Decisions & `AUTH-01` Alignment

| ID | Decision | Summary & Rationale |
| :--- | :--- | :--- |
| **D1 (Cookie-Free BFF)** | 4-Layer BFF + sealed `session_handle` | Eliminates RFC 6265 §5.3 sibling-subdomain cookie rejection and keeps OAuth/refresh tokens inside `identity`. Note: during login initiation, `Project_PN` sets only a host-only `__Host-pa_nonce` cookie (`HttpOnly`, `Secure`, `SameSite=Lax`, `MaxAge=600`) bound via `pa_bind` SHA-256 digest to prevent Login CSRF (`CWE-352`); zero session cookies are emitted. |
| **D2 (Stateless PKCE `state`)** | AES-256-GCM encrypted `StatePayload` | Embeds `{ target_url, cv, nonce, ts }` (`600s` TTL) inside `state` using `SHA-256(HMACSecret)` (with `HMACSecretPrevious` fallback for key rotation). Legacy host-only `OIDC_AUTH_STATE` (`Max-Age=600`) remains only as a backward-compatible fallback for unencrypted legacy tests. |
| **D3 (Headless Google OIDC & `AUTH-01`)** | `kc_idp_hint=google` + `AUTH-01` JIT flow | `/oauth/start` appends `kc_idp_hint=google` to bypass Keycloak's login form. Paired with [`../../contracts/CONTRACT_AUTH_DOOR.md`](../../contracts/CONTRACT_AUTH_DOOR.md) §4 (`AUTH-01`), Keycloak runs `google jit first broker login` (`update.profile.on.first.login: off`, `idp-create-user-if-unique: REQUIRED`, `trustEmail: true`, `syncMode: IMPORT`, `linkOnly: false`, `VERIFY_PROFILE` disabled, `registrationAllowed: false`, zero email auto-linking). |
| **D4 (Pod-Restart Resilience)** | Vault-sealed `v1.<ciphertext>` `session_handle` | Sealing `{ sid, sub, iss, aud, tokens, rt, iat }` in `session_handle` avoids in-memory Gateway session maps, surviving Gateway pod restarts/rollouts. |
| **D5 (Issuer & Refresh Fixes)** | Canonical issuer + OAuth token introspection + `30s` refresh leeway | Compares `session.Issuer` against `CanonicalIssuer()` (`KEYCLOAK_PUBLIC_URL` fallback `KEYCLOAK_ISSUER_URL`). Validates the sealed `AccessToken` (never the `sid` UUID) against `/token/introspect`, transparently refreshes via `ExchangeTokenForProject` when expired or within `AccessTokenRefreshLeeway` (`30s`), and emits `X-Refreshed-Session-Handle`. |
| **D6 (Shared HTTP + Go Package)** | `gateway/pkg/projectauth` + internal HTTP contract | Go projects import `gateway/pkg/projectauth` (stdlib-only); non-Go projects call the exact same `gateway.identity.svc:8080` HTTP endpoints. |
| **Live Contract Superseding Note** | Strict online logout failure semantics | Per [`../../contracts/CONTRACT_AUTH_DOOR.md`](../../contracts/CONTRACT_AUTH_DOOR.md) §3, `POST /auth/logout` authenticates as `session-revocation-client` and returns `400` (`invalid_session`), `502` (`revocation_failed`), or `503` (`revocation_unavailable`) on failure without emitting `status: revoked` or `Location`; this overrides the earlier simplified §5 note that logout always returns `200`. |

---

## Technical Plan (Architecture)

### 1. End-to-End 4-Layer Login & API Flow

```mermaid
sequenceDiagram
    participant FE as Project Frontend (Login UI)
    participant BE as Project Backend (/api/auth/* & /api/*)
    participant GW as Internal Gateway (gateway:8080 / auth.<domain>)
    participant KC as Keycloak + Google OIDC

    FE->>BE: 1. GET /api/auth/login
    Note over BE: Sets host-only __Host-pa_nonce (10m)<br/>computes pa_bind = base64url(sha256(nonce))
    BE-->>FE: 2. 302 -> https://auth.<domain>/oauth/start?return=.../api/auth/callback?pa_bind=...
    FE->>GW: 3. GET /oauth/start?return=...
    Note over GW: Validates return host in PROJECT_RETURN_HOSTS<br/>Seals PKCE verifier + target_url in AES-256-GCM state
    GW-->>FE: 4. 302 -> Keycloak /auth?...&kc_idp_hint=google&code_challenge=...&state=<enc>
    FE->>KC: 5. Direct Google Sign-In (AUTH-01 JIT on first login)
    KC-->>GW: 6. GET https://auth.<domain>/oauth/callback?code=...&state=<enc>
    GW->>KC: 7. POST /token (code + decrypted code_verifier)
    Note over GW: Seals session_handle (v1.<ciphertext>)<br/>Issues 60s single-use HandoffTicket bound to returnHost
    GW-->>BE: 8. 302 -> https://<project>/api/auth/callback?pa_bind=...&ticket=v1.<ticket>
    Note over BE: ConstantTimeCompare(__Host-pa_nonce, pa_bind), clears cookie
    BE->>GW: 9. POST http://gateway.identity.svc:8080/auth/exchange {ticket}
    GW-->>BE: 10. 200 OK {session_handle, subject, issuer, audience, expires_in}
    Note over BE: Verifies aud, loads/creates (issuer, subject) user<br/>Stores 30s single-use PickupCode in memory
    BE-->>FE: 11. 302 -> https://<project>/?code=<32-char-hex-pickup-code>
    Note over FE: Scrubs ?code via history.replaceState
    FE->>BE: 12. POST /api/auth/session {"code": "<32-char-hex>"}
    BE-->>FE: 13. 200 OK {session_handle, subject, issuer, user} (or {token, ...})
    FE->>BE: 14. GET /api/* (Authorization: Bearer v1.<session_handle>)
    BE->>GW: 15. GET http://gateway.identity.svc:8080/auth (Bearer + X-Forwarded-Host)
    GW->>KC: 16. Introspect access token / refresh if <30s remaining
    GW-->>BE: 17. 200 OK (X-User-Subject, X-User-Issuer, X-Project-Audience, Bearer JWT, optional X-Refreshed-Session-Handle)
    BE-->>FE: 18. 200 OK JSON (+ X-Refreshed-Session-Handle if rotated)
```

---

### 2. Data Model & Cryptographic Payloads

#### 2.1 Stateless Encrypted OIDC `StatePayload` (Gateway)
Encrypted and authenticated via AES-256-GCM keyed by `SHA-256(HMACSecret)` (falling back to `HMACSecretPrevious` during key rotation):

| Field | JSON Key / Type | Validation / Constraints | Purpose |
| :--- | :--- | :--- | :--- |
| `target_url` | `target_url` (`string`) | Must match `AllowedReturnHosts` (`https://<project-host>/...`) | Project backend callback/return URL |
| `code_verifier` | `cv` (`string`) | 43-char base64url PKCE verifier (256-bit entropy) | Eliminates `OIDC_AUTH_STATE` cookie requirement |
| `nonce` | `nonce` (`string`) | 128-bit random hex/base64url | Replay protection |
| `ts` | `ts` (`int64`) | `now - ts <= 600` (10-minute window) | Creation timestamp in Unix seconds |

#### 2.2 Vault-Sealed `SessionHandleData` (`session_handle`, prefix `v1.`)
Sealed via AES-256-GCM + HMAC in `gateway/internal/auth/crypto.go` and passed as `Authorization: Bearer v1.<ciphertext>`:

| Field | JSON Key / Type | Validation / Constraints | Purpose |
| :--- | :--- | :--- | :--- |
| `sid` | `sid` (`string`) | Non-empty Keycloak `session_state` UUID | Synchronous online revocation via Keycloak Admin API |
| `sub` | `sub` (`string`) | Non-empty permanent subject UUID | User identity key within `iss` |
| `iss` | `iss` (`string`) | Must match `CanonicalIssuer()` (`KEYCLOAK_PUBLIC_URL` fallback `KEYCLOAK_ISSUER_URL`) | Canonical OIDC realm issuer |
| `aud` | `aud` (`string`) | Must match `deriveProjectAudience(targetHost)` (e.g., `project-pn`) | Per-project audience isolation |
| `tokens` | `tokens` (`map[string]string`) | Keyed by `aud` | Short-lived project-scoped Keycloak access JWT (`300s` lifespan) |
| `rt` | `rt` (`string`) | Non-empty OAuth refresh token | Internal transparent token refresh |
| `iat` | `iat` (`int64`) | `now - iat < SessionTimeout` (`8h` default) | Gateway session cap timestamp |

#### 2.3 One-Time `HandoffTicket` & Frontend `PickupCode`

| Entity | Owner | Key Constraints | TTL | Contents |
| :--- | :--- | :--- | :--- | :--- |
| **`HandoffTicket`** | Gateway (`gateway/internal/auth/crypto.go`) | 128-bit random single-use `ticket_id`; `host` MUST match `X-Forwarded-Host` on `POST /auth/exchange` | `60s` | `session_handle`, `sub`, `iss`, `host`, `exp` |
| **`PickupCode`** | Project Backend (`gateway/pkg/projectauth` / `auth_handler.go`) | 128-bit random (32-char hex) single-use `code`; deleted atomically on first `POST /api/auth/session` under mutex | `30s` | `session_handle`, prepared `user` / requirements JSON, `expires_at` |

---

### 3. Internal Authentication Gateway HTTP Contract (`gateway.identity.svc:8080`)

Protocol: Standard HTTP/1.1 + JSON / HTTP headers (zero binary RPC or third-party SDKs).

1. **`GET /oauth/start?return=<url-encoded-project-callback>`** (Public hop `https://auth.<domain>/oauth/start`)
   - Validates `return` hostname against `PROJECT_RETURN_HOSTS` (`AllowedReturnHosts`); returns `400 Bad Request` if disallowed.
   - Generates PKCE `(code_verifier, code_challenge)` (`S256`), seals `StatePayload` with AES-256-GCM (10m TTL). Sets zero required cookies (optional legacy host-only `OIDC_AUTH_STATE` `Max-Age=600` only for legacy test compatibility).
   - Redirects (`302 Found`) to `{KEYCLOAK_PUBLIC_URL}/protocol/openid-connect/auth?client_id=gateway-client&response_type=code&scope=openid+profile+email&redirect_uri=https://auth.<domain>/oauth/callback&state=<encrypted_state>&code_challenge=<challenge>&code_challenge_method=S256&kc_idp_hint=google`.

2. **`GET /oauth/callback?code=...&state=...`** (Public hop `https://auth.<domain>/oauth/callback`)
   - Decrypts and authenticates `state` using `HMACSecret` (falling back to `HMACSecretPrevious`).
   - **Graceful Reload / Back-Button Recovery (`FR-004`):** If `state` is expired (`>600s`) or the one-time authorization `code` was already consumed, and `state.TargetURL` is an allowlisted project host URL, responds with `302 Found` to `/oauth/start?return=<url.QueryEscape(state.TargetURL)>` instead of rendering a raw `400 missing or expired auth state` error.
   - Exchanges `code` + decrypted `code_verifier` with `http://keycloak-service.identity.svc:8080/realms/platform/protocol/openid-connect/token`.
   - Seals `SessionHandleData` into opaque `session_handle`, issues a 60s single-use `ticket` bound to `returnHost`, and redirects (`302 Found`) to `state.TargetURL` with `?ticket=<ticket>` appended and **zero** cross-subdomain `PLATFORM_SESSION` cookies.

3. **`POST /auth/exchange`** (Internal `http://gateway.identity.svc:8080/auth/exchange`)
   - **Headers:** `Content-Type: application/json`, `X-Forwarded-Host: <project-host>` (e.g., `pn.nacfson.cloud`).
   - **Body:** `{"ticket": "<one-time-handoff-ticket>"}`.
   - **Success (`200 OK`):**
     ```json
     {
       "session_handle": "<opaque-sealed-session-handle>",
       "subject": "f47ac10b-58cc-4372-a567-0e02b2c3d479",
       "issuer": "https://auth.nacfson.cloud/realms/platform",
       "audience": "project-pn",
       "expires_in": 28800
     }
     ```
   - **Errors:** `400 Bad Request` (missing/malformed ticket), `401 Unauthorized` (expired, consumed, or wrong-host ticket).

4. **`GET /auth`** (Internal `http://gateway.identity.svc:8080/auth`)
   - **Headers:** `Authorization: Bearer <session_handle>`, `X-Forwarded-Host: <project-host>`.
   - **Verification Logic:**
     1. Strips inbound `X-User-Subject` and `X-User-Issuer`.
     2. Extracts `<session_handle>` from `Authorization: Bearer` (legacy cookie fallback only when configured in unit tests).
     3. Unseals and verifies AES-256-GCM/HMAC integrity, `SessionTimeout` (`8h`), canonical issuer (`KEYCLOAK_PUBLIC_URL` / `KEYCLOAK_ISSUER_URL`), and audience (`aud == deriveProjectAudience(targetHost)`).
     4. Introspects the sealed OAuth `AccessToken` against Keycloak `/token/introspect`. If expired, inactive, or within `AccessTokenRefreshLeeway` (`30s`), calls `ExchangeTokenForProject(RefreshToken, projectAudience)` and sets `X-Refreshed-Session-Handle` on the response. (Per `CONTRACT_AUTH_DOOR.md` §5, if early refresh fails while `now <= exp`, Gateway falls back to checking the current token once without a second refresh.)
     5. Fails closed (`401 Unauthorized` if revoked/expired; `503 Service Unavailable` if Keycloak is unreachable).
   - **Success (`200 OK`) Headers:** `Authorization: Bearer <verified-keycloak-access-jwt>`, `X-User-Subject: <sub UUID>`, `X-User-Issuer: <canonical issuer URL>`, `X-Project-Audience: project-<name>`, and optional `X-Refreshed-Session-Handle: <new_session_handle>`.

5. **`POST /auth/logout`** (Internal `http://gateway.identity.svc:8080/auth/logout` or CSRF-checked public logout)
   - **Headers:** `Authorization: Bearer <session_handle>`.
   - Unseals `session_handle`, extracts `sid`, and synchronously calls Keycloak Admin API (`DELETE /admin/realms/platform/sessions/{sessionId}`) authenticated as `session-revocation-client` (`SESSION_REVOCATION_CLIENT_SECRET`, holding `manage-users` role).
   - **Responses:** `200 OK` `{"status":"revoked","message":"Platform session successfully terminated"}` (or `302` to an allowlisted `https` `PROJECT_RETURN_HOSTS` `redirect_uri`) **only** after Keycloak deletion succeeds. Per `CONTRACT_AUTH_DOOR.md` §3, failure returns `400` (`invalid_session` on empty `sid`), `502` (`revocation_failed`), or `503` (`revocation_unavailable`), never setting `status: revoked`, clearing cookies, or emitting `Location`.

---

### 4. Shared Verification Module (`gateway/pkg/projectauth`) & Project BFF Contract

Any hosted project backend (Go via `gateway/pkg/projectauth`, or Python/Node/Rust via standard HTTP) implements the 4-endpoint BFF + middleware contract:

1. **`GET /api/auth/login?next=<path>`:**
   - Optional Login CSRF binding (`Project_PN` reference pattern): generates a 16-byte random hex `nonce`, sets host-only cookie `__Host-pa_nonce` (`Path=/`, `MaxAge=600`, `HttpOnly`, `Secure`, `SameSite=Lax`), computes `pa_bind = base64url(sha256(nonce))`, builds `${PUBLIC_APP_URL}/api/auth/callback?pa_bind=${pa_bind}`, and redirects (`302`) to `https://<AUTH_PUBLIC_HOST>/oauth/start?return=<url-encoded-callback>`.
2. **`GET /api/auth/callback`:**
   - Verifies `__Host-pa_nonce` matches `pa_bind` via `subtle.ConstantTimeCompare` (`400` on mismatch; clears cookie with `MaxAge: -1`).
   - Calls `POST http://gateway.identity.svc:8080/auth/exchange` with `{"ticket": "<ticket>"}` and `X-Forwarded-Host: <PUBLIC_APP_HOST>` (on failure/replay, gracefully redirects `302` to `${PUBLIC_APP_URL}/`).
   - Verifies `audience == ExpectedAudience` (e.g., `project-pn`), invokes `UserResolver(ctx, issuer, subject)` (e.g., `EnsurePlatformUser` keyed strictly by `(issuer, subject)`), stores `{ session_handle, user }` under a 30s single-use 32-char hex `PickupCode` in memory, and redirects (`302`) to `https://<PUBLIC_APP_HOST><next>?code=<code>` (zero session cookies).
3. **`POST /api/auth/session`:**
   - **Mandatory `CWE-770` Body Cap:** Wraps `r.Body` with `http.MaxBytesReader(w, r.Body, 4<<10)` before decoding `{"code": "..."}` and validating length (`32` chars).
   - Atomically looks up and deletes `code` under a mutex (`401 Unauthorized` if missing, expired `>30s`, or already redeemed).
   - Returns `200 OK` JSON containing `{ session_handle, subject, issuer, user }` (or `@project-pn/api` compatible `{ token: "v1.<session_handle>", refresh_token, expires_at }`).
   - Frontend reads `?code=` on launch, immediately strips it from the address bar via `window.history.replaceState`, redeems `POST /api/auth/session`, saves the opaque handle in `sessionStorage`, and sends `Authorization: Bearer v1.<session_handle>` on `/api/*`.
4. **`POST /api/auth/logout`:**
   - Forwards `POST http://gateway.identity.svc:8080/auth/logout` with `Authorization: Bearer <session_handle>`.
5. **`RequireAuth` Middleware:**
   - Immediately deletes inbound client `X-User-Subject` and `X-User-Issuer` headers.
   - Extracts `Authorization: Bearer <session_handle>` (`401` if absent).
   - Calls `GET http://gateway.identity.svc:8080/auth` with `Authorization: Bearer <session_handle>` and `X-Forwarded-Host: <PUBLIC_APP_HOST>`.
   - Verifies `200 OK` and `X-Project-Audience == ExpectedAudience`; propagates `X-Refreshed-Session-Handle` to the response header if present; injects verified `(Issuer, Subject)` into request context; fails closed (`401` or `503`) if Gateway rejects or is unreachable.

### 5. `AUTH-01` Google SSO JIT Provisioning & Session Lifetimes (`CONTRACT_AUTH_DOOR.md` §4–§5)

- **Keycloak Realm Config (`deploy/platform/identity/keycloak-realm-config.yaml`):**
  - `firstBrokerLoginFlowAlias: "google jit first broker login"` (`idp-review-profile` `update.profile.on.first.login: "off"`, `idp-create-user-if-unique: REQUIRED`, no `idp-auto-link` / `idp-confirm-link` / `idp-email-verification` / `idp-username-password-form`).
  - Google IdP settings: `trustEmail: true`, `syncMode: IMPORT`, `linkOnly: false`, `VERIFY_PROFILE` required action `enabled: false`, `registrationAllowed: false`.
- **Contracted Lifetimes (`accessTokenLifespan: 300s`, `ssoSessionIdleTimeout: 1800s`, `ssoSessionMaxLifespan: 36000s`, `revokeRefreshToken: false`, Gateway `SessionTimeout: 8h`, Gateway `AccessTokenRefreshLeeway: 30s`):**
  - Only protected `/api/*` calls reaching `GET /auth` when `<30s` remain on the access token refresh the Keycloak session; idle gaps >30m expire the session (`401`), and `8h` caps absolute gateway lifetime.

---

## Alternatives Considered

| Topic | Alternative Rejected | Why Rejected |
| :--- | :--- | :--- |
| **Session Transport** | Cross-subdomain parent cookie (`Domain=.nacfson.cloud`) | Leaks credentials across sibling projects and violates strict per-project isolation. |
| **Session Transport** | Host-only session cookie on project domain | Operator specified cookie-free JSON + `Authorization: Bearer <session_handle>` (`Frontend ➔ Backend ➔ Gateway ➔ Backend ➔ Frontend`), avoiding browser cookie blockers and supporting both web SPAs and native clients identically. |
| **Token Exposure** | Returning raw Keycloak JWT + refresh tokens to Frontend JS | Exposes long-lived refresh tokens outside the internal `identity` boundary. |
| **PKCE State** | Keeping `OIDC_AUTH_STATE` cookie with `Max-Age=600` | Vulnerable to strict privacy blockers, in-app WebViews, and cross-tab flows; stateless AES-GCM `state` needs zero browser storage. |
| **Login UI** | Custom Keycloak HTML login theme | Unneeded when projects own 100% of their login UI and `kc_idp_hint=google` skips Keycloak's form entirely. |
| **Gateway Storage** | In-memory session map inside `gateway` pod RAM | Pod restarts or rolling updates would log out every active user. |

---

## Non-Functional Requirements

- **Security:**
  - Zero third-party Go dependencies in `gateway/go.mod` (Go `1.22` standard library only).
  - Zero plaintext secrets in Git or project pods; `session_handle` and PKCE `state` keys derive from OpenBao-injected `/var/run/secrets/gateway/hmac`.
  - Mandatory `CWE-770` body cap (`http.MaxBytesReader(..., 4<<10)`), `CWE-352` Login CSRF binding (`__Host-pa_nonce` + `pa_bind`), `CWE-384` single-use 30s `PickupCode` eviction, and runtime JWT construction in tests (`Gitleaks` clean).
  - `strip-forged-headers` middleware on Traefik `IngressRoute`s plus header stripping in `RequireAuth` and `GET /auth`.
  - Network isolation: `signIn: shared` project namespaces permit egress only to `identity/gateway:8080` (never directly to `keycloak`), enforced by `scripts/ci/platform-preflight.py`.
- **Performance & Resource Budget:**
  - `<15ms` internal `/auth` and `/auth/exchange` latency (excluding upstream Keycloak refresh hops).
  - Zero Gateway pod memory/CPU increase (`64Mi` limit preserved).
- **Portability & Rollout/Rollback:**
  - Canonical issuer resolves portably across `local-k3s`, `vps-k3s`, and `gke` via `KEYCLOAK_PUBLIC_URL` / `KEYCLOAK_ISSUER_URL`.
  - Live Keycloak realm lifetime/JIT updates require applying changes via [`../../docs/operations-runbook.md`](../runbooks/operations-runbook.md) §7 because `kc.sh start --import-realm` skips existing realms.

---

## Implementation & Verification Reference

- **Live Contracts & Docs:**
  - [`../../CONSTITUTION.md`](../governance/CONSTITUTION.md) (Principle III & Amendment `2.0.0`)
  - [`../../contracts/CONTRACT_AUTH_DOOR.md`](../../contracts/CONTRACT_AUTH_DOOR.md) (authoritative live door, `AUTH-01` JIT, session lifetime, and logout failure rules)
  - [`../../docs/architecture-auth-routing.md`](../explanation/architecture-auth-routing.md) & [`../../docs/project-auth-verification.md`](../runbooks/project-auth-verification.md)
- **Gateway & Shared Verification Package:**
  - [`../../gateway/cmd/gateway/main.go`](../../gateway/cmd/gateway/main.go) (routes `/oauth/start`, `/oauth/callback`, `/auth/exchange`, `/auth`, `/auth/logout`)
  - [`../../gateway/internal/auth/crypto.go`](../../gateway/internal/auth/crypto.go) (AES-256-GCM + HMAC seal/unseal & `HandoffTicket` store)
  - [`../../gateway/internal/auth/handler.go`](../../gateway/internal/auth/handler.go), [`../../gateway/internal/auth/logout.go`](../../gateway/internal/auth/logout.go), [`../../gateway/internal/auth/session_validator.go`](../../gateway/internal/auth/session_validator.go)
  - [`../../gateway/internal/config/config.go`](../../gateway/internal/config/config.go) (`CanonicalIssuer()`, `SessionTimeout`) & [`../../gateway/internal/keycloak/oidc.go`](../../gateway/internal/keycloak/oidc.go) (`AccessTokenRefreshLeeway`)
  - [`../../gateway/pkg/projectauth/middleware.go`](../../gateway/pkg/projectauth/middleware.go) & [`../../gateway/pkg/projectauth/middleware_test.go`](../../gateway/pkg/projectauth/middleware_test.go)
- **Platform Manifests & Verification:**
  - [`../../deploy/platform/identity/keycloak-realm-config.yaml`](../../deploy/platform/identity/keycloak-realm-config.yaml)
  - [`../../gateway/tests/handler_test.go`](../../gateway/tests/handler_test.go), [`../../gateway/tests/contract_test.go`](../../gateway/tests/contract_test.go), [`../../gateway/tests/logout_test.go`](../../gateway/tests/logout_test.go), [`../../gateway/tests/revocation_contract_test.go`](../../gateway/tests/revocation_contract_test.go), [`../../gateway/tests/token_expiry_race_test.go`](../../gateway/tests/token_expiry_race_test.go)
  - [`../../tests/preflight/test_keycloak_jit_provisioning.py`](../../tests/preflight/test_keycloak_jit_provisioning.py) & [`../../tests/preflight/test_keycloak_session_lifetimes.py`](../../tests/preflight/test_keycloak_session_lifetimes.py)
  - Verification commands:
    - `(cd gateway && go test -v ./... && go vet ./...)`
    - `python3 -m unittest discover tests/preflight`
    - `./scripts/ci/render-validate.sh gke` and `./scripts/ci/render-validate.sh local-k3s`

---

*Consolidated from legacy Spec-Kit `specs/009-host-scoped-shared-auth/` into EGM format.*
