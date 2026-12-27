# Spec 006: Separate Project Entry from Sign-In

- **Author:** nacfson
- **Date:** 2026-10-09
- **Status:** Implemented (Constitution Amendment `2.0.0` ratified; subsequently extended by [Spec 009](./spec009-host-scoped-shared-auth.md) for host-scoped cookie domain/session behavior)

---

## Overview

Spec 006 decouples project ingress from platform authentication so that every hosted project is reached directly through its own door (`IngressRoute`) without Traefik `forward-auth` standing in front of it. The shared sign-in service (Go auth `gateway` + Keycloak) establishes *who* a visitor is only after a project asks, and returns the visitor to the same project address.

Each project declares `signIn: shared` or `signIn: none` (with an omitted declaration defaulting to `none`). Projects declaring `none` have zero network egress to `identity/gateway` and continue serving 100% of their functionality even if the shared sign-in service is stopped. Projects declaring `shared` (such as Project PN) serve their public door directly, strip forged identity headers at the edge (`strip-forged-headers`), initiate sign-in only for protected features via `/oauth/start`, and confirm sessions with the gateway on port `8080`—failing closed (treating the visitor as unsigned-in for protected actions) when confirmation fails or the gateway is unreachable, while keeping public pages available.

---

## The Problem

Under the original [Spec 001](./spec001-project-platform.md) baseline (Constitution `v1.4.1`), every project `IngressRoute` attached Traefik's `forward-auth` middleware, forcing all visitors through the shared sign-in wall before any project pod could answer:

1. **Blocking Public / No-Auth Projects:** Projects that do not require sign-in could not answer without Keycloak and the gateway being up and intercepting every request.
2. **All-or-Nothing Gate on `shared` Projects:** Even projects with public landing pages or unauthenticated views could not render before a login redirect.
3. **Door vs. Internal Network Coupling Risk:** Removing `forward-auth` required ensuring project `IngressRoute` doors could never expose ports outside the project's `NetworkPolicy` or accept forged identity headers (`X-User-Subject`, `X-User-Issuer`, `Authorization`) from clients.

---

## Goals

- Remove `forward-auth` from all project `IngressRoute`s so visitors reach every project through its own published addresses first.
- Introduce an explicit per-project sign-in declaration (`signIn: shared` or `signIn: none`, defaulting to `none` when omitted) that isolates `none` projects completely from the sign-in service.
- Enforce strict agreement between a project's published door (`IngressRoute`) and its internal network (`NetworkPolicy`) in preflight validation (`platform-preflight.py`), rejecting bad candidates without replacing the last accepted door.
- Strip client-supplied identity headers (`X-User-Subject`, `X-User-Issuer`, `Authorization`) on every project route before traffic reaches backend pods.
- Preserve Project PN's existing visitor roads (`pn-frontend:80` and `/api` → `pn-backend:8080`), return visitors to the same project address after sign-in, and pass `(issuer, subject)` identity tuples without granting implicit business or admin permissions.
- Enact Constitution Amendment `2.0.0` (MAJOR) alongside the door change so governance and implementation remain consistent.

---

## Non-Goals

- **Adding a Second Sign-In Service or Changing Google OIDC Brokering:** Keycloak + Go `gateway` remains the sole shared sign-in authority.
- **Turning Off Sign-In for Project PN:** Project PN declares `signIn: shared` and continues using shared sign-in after visitor arrival.
- **Granting Business Permissions from Identity:** `(issuer, subject)` establishes authentication only; authorization stays inside each project.
- **Modifying Machine/Vault Access or the Auth-Host Allowlist:** OpenBao/DB proxy flows and `platform/public-auth-allowlist` routes (`/oauth/start`, callback, `/auth/logout`) remain unchanged.

---

## Key Decisions & Clarifications

1. **Constitution `2.0.0` Major Bump Coupled to Door Change:** Removing the universal pre-proxy `forward-auth` check weakens/replaces a core security rule from `v1.4.1`, requiring a **MAJOR** bump (`2.0.0`) approved by the maintainer and shipped in the same candidate revision as the Project PN door edits.
2. **Explicit `signIn` Choice (`shared` vs. `none`, Omitted = `none`):** Prevents accidental sign-in coupling from stale realm clients or platform-wide flags. Project PN declares `signIn: shared`; new projects default to `none`. Changing one project's `signIn` choice never alters another project's door, client, or `NetworkPolicy`.
3. **Door Follows Internal Network (Never Reverse):** Every project `IngressRoute` backend port must already be allowed from the `platform` namespace in that project's `NetworkPolicy`. Preflight rejects mismatched ports, cross-namespace Services, or `forward-auth` on project routes.
4. **Expanded Header Stripping (`strip-forged-headers`):** Clears `Authorization` in addition to `X-User-Subject` and `X-User-Issuer` on every project route so copied or forged headers cannot masquerade as platform identity.
5. **Fail-Closed Session Confirmation (Per-Part):** On `shared` projects, an unreachable or rejecting gateway leaves the visitor unsigned-in for protected endpoints (`401`), rather than either failing the entire public project closed or trusting unconfirmed local tokens while Keycloak is down.
6. **Project PN Route Ordering Preserved:** Host route (priority `10` → `pn-frontend:80`) remains before `/api` route (priority `100` → `pn-backend:8080`) so index-based Flux JSON patches in `clusters/*/projects/proj-pn.yaml` stay valid.

---

## Technical Plan (Architecture)

### 1. Constitution Amendment `2.0.0` (Principle III & Fail-Closed Authority)

- **Replaced Principle III Text:**
  > The shared sign-in service establishes who a user is only after a project asks. It does not select the project's published addresses. A project that uses shared sign-in verifies a confirmed identity for signature, issuer, audience, and expiration. A project that does not use shared sign-in has no connection to the sign-in service.
- **Replaced Fail-Closed Session Authority Text:**
  > When a project asks the sign-in service to confirm a session, failure or unavailability leaves the visitor unsigned-in for that part. A project that does not use sign-in continues to answer while the sign-in service is unavailable. The sign-in service is not placed on the project's door.
- **Preserved Invariants:** Go stdlib-only gateway, `(issuer, subject)` tuple (never email), no business permissions from identity alone, online current-session revocation, auth-host allowlist, and ban on `NodePort`/`LoadBalancer` Services.

### 2. Sign-In Choice Contract (`deploy/projects/<slug>/sign-in.yaml`)

```yaml
signIn: shared   # or none
```

| Value | Meaning | NetworkPolicy Egress to `gateway.identity:8080` |
| :--- | :--- | :--- |
| omitted | Treated as `none` | Forbidden |
| `none` | Project never connects to the sign-in service; presented identity claims are ignored | Forbidden |
| `shared` | Project may ask who the user is after the visitor has arrived | Permitted to `gateway` on port `8080` only (direct egress to `keycloak` forbidden) |

- A Keycloak realm client is provisioned only for `shared` projects.
- Changing one project to `none` does not remove another project's client, door, or `NetworkPolicy`.
- The sign-in service never adds, removes, or alters routes or entry ports on a project door.

### 3. Project Door Contract (`IngressRoute` & `NetworkPolicy` Alignment)

Project PN published door (`deploy/projects/pn/workloads/ingress-route.yaml`):

| Match | Priority | Middleware | Service | Port |
| :--- | :--- | :--- | :--- | :--- |
| `Host(<pn-host>)` and `PathPrefix(/api)` | `100` | `strip-forged-headers` | `pn-backend` | `8080` |
| `Host(<pn-host>)` | `10` | `strip-forged-headers` | `pn-frontend` | `80` |

- `forward-auth` is absent from all project routes; no project host is added to `platform/public-auth-allowlist`.
- `strip-forged-headers` (`deploy/platform/ingress/traefik-middleware.yaml`) clears `X-User-Subject`, `X-User-Issuer`, and `Authorization` before any project Service receives the request.
- **Network Alignment Rules (`check_project_doors` in `scripts/ci/platform-preflight.py`):**
  1. Target `Service` exists in the project's own namespace.
  2. Target port exists on that `Service`.
  3. Project `NetworkPolicy` allows ingress on that port from the `platform` namespace (Project PN allows `80` and `8080` from `platform`, plus intra-project `8080`).
  4. Middleware list includes `strip-forged-headers` and excludes `forward-auth`.
  5. When `signIn` is `none` or omitted, any `NetworkPolicy` egress to `identity` or `gateway` is rejected.
  6. Failure of any rule rejects the entire candidate door and preserves the last accepted door.
  7. `NodePort` and `LoadBalancer` Services remain forbidden.

### 4. Session Return & Confirmation Protocol (`gateway/`)

Used only when a `signIn: shared` project asks who the visitor is. `platform/public-auth-allowlist` (`deploy/platform/ingress/ingress-allowlist.yaml`) stays strictly scoped to sign-in pages, callback, and sign-out on the auth host.

1. **Start (`/oauth/start`):**
   - Browser is sent to `https://<AUTH_HOST>/oauth/start` with `return` / `return_to` targeting an address already on that `shared` project's door (`PROJECT_RETURN_HOSTS`). Any off-door or unlisted return target is rejected (`HTTP 400`). A `none` project has no start flow.
2. **Return:**
   - After confirmed sign-in, the browser redirects back to the exact `return` address and sets a session cookie:
     - **Scope:** Project host only *(Note: Spec 006 initially specified project-host-scoped cookies; [Spec 009](./spec009-host-scoped-shared-auth.md) later standardized the host-scoped cookie + `GET /auth` gateway contract as reflected in [`CONTRACT_AUTH_DOOR.md`](../../contracts/CONTRACT_AUTH_DOOR.md)).*
     - **`HttpOnly`:** `Yes`
     - **`Secure`:** `Yes`
     - **Contents:** Confirmed session handle/material for that project.
   - The cookie is never required merely to load the project host.
3. **Confirmation (`GET http://gateway.identity.svc:8080/auth`):**

| Result | Project Behavior |
| :--- | :--- |
| Confirmed | Accept identity only when signature, issuer, audience (`<project>`), and `expiresAt` match this project. |
| Rejected, expired, or signed for another project | Visitor is treated as unsigned-in for the part that asked. |
| Sign-in service unreachable | Visitor is treated as unsigned-in for the part that asked; public parts of the project still answer. |

- `none` projects never call confirmation. Sign-out (`POST /auth/logout`) revokes the active session in Keycloak without altering any other project's door.

### 5. Data Model & State Machine

- **`SignInChoice`:** `projectId` (required), `signIn` (`shared` | `none`, optional, defaults to `none`). Contains no business permissions.
- **`ProjectDoor`:** `address` (host + optional path), `service` (same namespace), `port` (allowed by `NetworkPolicy` from `platform`), `priority` (narrower `/api` path `100` > host `10`).
- **`InternalNetwork`:** `entryPort` (from `platform`), `insidePort` (intra-project, e.g. `8080`), `signInEgress` (only when `signIn: shared`, `gateway` port `8080` only).
- **`SignedInUser`:** `issuer`, `subject`, `audience` (this project only), `expiresAt` (rejected at/after expiry). Keyed by `(issuer, subject)` — never email.

```text
visitor opens project address
        |
        v
door serves the project
        |
        +-- signIn none --> unsigned-in, no sign-in call
        |
        +-- signIn shared, part does not need a known user --> unsigned-in is allowed
        |
        +-- signIn shared, part needs a known user
                |
                +-- confirmation succeeds --> signed-in for that project
                |
                +-- confirmation fails or sign-in is unavailable --> unsigned-in for that part
```

---

## Alternatives Considered

- **Minor Constitution Bump (`1.5.0`) or Shipping Under `1.4.1`:** Rejected because removing the mandatory pre-project `forward-auth` wall removes a core gate and contradicts `1.4.1`; Constitution governance requires a `MAJOR` (`2.0.0`) amendment in the same revision.
- **Keeping `forward-auth` on the Door with Per-Project Skip Rules:** Rejected because the sign-in service would still sit inline on the visitor's road into every project.
- **Moving All Projects onto the Auth Host:** Rejected because it breaks each project's own origin and published addresses.
- **Inferring `signIn` from Keycloak Realm Clients or Using a Global Switch:** Rejected because stale clients would re-enable auth on `none` projects and a global switch prevents per-project choice.
- **Generating `NetworkPolicy` from `IngressRoute`:** Rejected because the internal network boundary is authoritative and the door must follow it, not vice versa.
- **Leaving `Authorization` Unstripped on `shared` Projects:** Rejected because forged bearer tokens could spoof platform identities before backend verification.
- **Trusting Local Unexpired Tokens While Keycloak Is Down / Opening Direct Project Egress to Keycloak:** Rejected because `shared` projects must treat visitors as unsigned-in when confirmation cannot reach the gateway, and projects must never reach Keycloak admin or database ports directly.

---

## Non-Functional Requirements

- **Security:**
  - `none` projects have zero network path to `identity/gateway` and zero trusted identity headers.
  - `shared` projects strip client-supplied `Authorization`, `X-User-Subject`, and `X-User-Issuer`, allow egress strictly to `gateway.identity.svc:8080`, and fail closed on invalid, expired, foreign-audience, or unconfirmable sessions.
  - Auth-host public allowlist remains strictly scoped to login, callback, and logout; Keycloak admin, master realm, health, and metrics stay private.
- **Availability & Reliability:**
  - `none` projects answer 10/10 times while the sign-in service is stopped.
  - `shared` projects render their public front door before any sign-in redirect 10/10 times and keep non-authenticated routes available during gateway/Keycloak outages.
- **Portability & Budgets:**
  - Zero new services, zero extra pods, zero memory/CPU quota changes; Go standard-library-only constraint preserved in `gateway/`.
- **Rollout & Compatibility:**
  - Landed with Constitution `2.0.0` (ratified alongside PR #31 / Amendment `2.2.0`). Supersedes the original `forward-auth`-on-door clause of [Spec 001](./spec001-project-platform.md) while keeping `PROJECT_RETURN_HOSTS` and `AUTH_HOST` configuration environment-driven.

---

## Implementation & Verification Reference

- **Canonical Contract & Architecture Docs:**
  - [`contracts/CONTRACT_AUTH_DOOR.md`](../../contracts/CONTRACT_AUTH_DOOR.md)
  - [`CONSTITUTION.md`](../governance/CONSTITUTION.md) (Principle III & Amendment `2.0.0`)
  - [`docs/architecture-auth-routing.md`](../explanation/architecture-auth-routing.md), [`docs/auth-gitops-faq.md`](../explanation/auth-gitops-faq.md), [`docs/project-auth-verification.md`](../runbooks/project-auth-verification.md)
- **Manifests & Gateway Code:**
  - [`deploy/projects/pn/sign-in.yaml`](../../deploy/projects/pn/sign-in.yaml)
  - [`deploy/projects/pn/workloads/ingress-route.yaml`](../../deploy/projects/pn/workloads/ingress-route.yaml)
  - [`deploy/projects/pn/boundary/network-policy.yaml`](../../deploy/projects/pn/boundary/network-policy.yaml)
  - [`deploy/platform/ingress/traefik-middleware.yaml`](../../deploy/platform/ingress/traefik-middleware.yaml)
  - [`deploy/platform/ingress/ingress-allowlist.yaml`](../../deploy/platform/ingress/ingress-allowlist.yaml)
  - [`gateway/internal/auth/handler.go`](../../gateway/internal/auth/handler.go)
- **Preflight, Tests & Verification Scripts:**
  - [`scripts/ci/platform-preflight.py`](../../scripts/ci/platform-preflight.py) (`check_project_doors`)
  - [`tests/preflight/test_platform_preflight.py`](../../tests/preflight/test_platform_preflight.py)
  - [`tests/preflight/fixtures/sign_in_none_door.yaml`](../../tests/preflight/fixtures/sign_in_none_door.yaml), [`tests/preflight/fixtures/door_port_mismatch.yaml`](../../tests/preflight/fixtures/door_port_mismatch.yaml)
  - [`gateway/tests/contract_test.go`](../../gateway/tests/contract_test.go)
  - [`scripts/verify/verify-revocation.sh`](../../scripts/verify/verify-revocation.sh), [`scripts/verify/verify-platform.sh`](../../scripts/verify/verify-platform.sh)

---

*Consolidated from legacy Spec-Kit `specs/006-separate-project-auth/` into EGM format.*
