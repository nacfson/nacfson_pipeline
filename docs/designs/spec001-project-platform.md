# Spec 001: Personal Project Platform

- **Author:** nacfson
- **Date:** 2026-10-01
- **Status:** Implemented (Foundational baseline; superseded in part by [Spec 002](./spec002-internal-cluster-vault.md), [Spec 004](./spec004-flux-gitops-reconciliation.md), and [Spec 006](./spec006-separate-project-auth.md))

---

## Overview

`nacfson_pipeline` was established to co-locate multiple personal web applications, background workers, and scheduled jobs on a single modest Kubernetes host (initially an Oracle Cloud Always Free A1 ARM64 VPS running native K3s) without noisy-neighbor OOM kills, cross-tenant data leakage, or per-project authentication boilerplate.

This foundational specification defines five interlocking platform pillars:

1. **Centralized Google-Backed Single Sign-On (`gateway/` + Keycloak):** A zero-dependency Go standard-library authentication gateway (`http://gateway.identity.svc:8080`) integrated with Traefik `ForwardAuth` and Keycloak 24+ Google OIDC brokering. Users register automatically on first sign-in under an immutable `(issuer, subject)` identity and navigate across projects seamlessly, with synchronous, CSRF-protected online session revocation (`POST /auth/logout`).
2. **Strict Workload Sandboxing & Network Perimeter:** Project namespaces (`proj-<projectId>`) enforce the Kubernetes `Restricted` Pod Security profile (`pod-security.kubernetes.io/enforce: restricted`), dedicated platform-owned `ServiceAccount`s with `automountServiceAccountToken: false`, `ClusterIP`-only Services, and default-deny ingress/egress `NetworkPolicy` rules permitting only cluster DNS (`:53`), PostgreSQL (`:5432`), and explicitly declared external allowlists.
3. **Deterministic $1/n$ Resource Allocation:** Hardware-measured node allocatable capacity minus platform overhead is divided equally across $n$ active projects (`Per-Project Budget = (Node Allocatable - Platform Overhead) / n`), enforcing strict `requests == limits` (`Guaranteed` QoS), peak concurrency accounting (rollout surge + Jobs + CronJobs), and namespace `ResourceQuota` admission backstops.
4. **Isolated Shared Persistence:** A single PostgreSQL 16 `StatefulSet` backed by persistent disk PVCs provides dedicated `proj_<id>` databases and restricted `user_<id>` roles with explicit cross-database `CONNECT` revocation and optional daily `00:00 UTC` backups (7-day retention).
5. **Phased GitOps Delivery & Multi-Arch Portability:** Declarative Git manifests using immutable multi-architecture (`linux/amd64`, `linux/arm64`) GHCR `@sha256:...` digests, verified by operator preflight checks and rolled back by Git commit SHA on partial failure (later upgraded to automated FluxCD GitOps in [Spec 004](./spec004-flux-gitops-reconciliation.md)).

> **Historical Evolution Notes:**
> - Plaintext Kubernetes Secrets for backend credentials were superseded by OpenBao and operation proxies in [Spec 002](./spec002-internal-cluster-vault.md).
> - Manual ordered apply/rollback scripts (`apply-release.sh`, `rollback-release.sh`, `preflight-budget.sh`) were retired and replaced by FluxCD and `platform-preflight.py` in [Spec 004](./spec004-flux-gitops-reconciliation.md).
> - Visitor entry no longer calls `ForwardAuth` on the project door: [Spec 006](./spec006-separate-project-auth.md) moved visitor entry to project-owned doors (`sign-in: none | shared`), retaining `/auth` only as an explicit confirmation call for shared projects. Live token lifetimes and auth rules live in [`../../contracts/CONTRACT_AUTH_DOOR.md`](../../contracts/CONTRACT_AUTH_DOOR.md).

---

## The Problem

1. **Duplicate Auth & Unsafe Identity Linking:** Personal projects should not each implement Google OAuth, session cookies, or email-based primary keys that break if a user changes their email address.
2. **Resource Starvation on Modest Hardware:** On a single VPS (`~12 GiB` RAM, 2 OCPU on A1), `Burstable` pods (`requests < limits`) or unbounded containers cause unpredictable OOM kills that can terminate shared PostgreSQL or Keycloak instances.
3. **Blast Radius Between Co-Located Projects:** Without `Restricted` Pod Security, disabled ServiceAccount token mounting, `ClusterIP`-only restrictions, and default-deny `NetworkPolicy`, a compromised project container could query the Kubernetes API, scan peer projects, or exfiltrate data to arbitrary internet hosts.
4. **Heavyweight Database Operators & Vendor Lock-In:** Deploying per-project database servers or CRD-heavy operators (such as CloudNativePG) consumes hundreds of megabytes of RAM and couples manifests to specific cloud/operator APIs.

---

## Goals

- Provide frictionless Google SSO with automatic first-login ordinary-user registration (`SC-001` `< 5s` first sign-in) and 100% cross-project SSO recognition (`SC-002`) under immutable `(issuer, subject)` identities (`FR-001`–`FR-003`).
- Guarantee immediate next-request cross-project session invalidation via online Keycloak session validation and CSRF-protected `POST /auth/logout` (`FR-007`, `SC-003`), failing closed (`HTTP 503`) if Keycloak is unreachable.
- Decouple platform authentication from business authorization: require every project to declare `ordinaryRole.capabilities` (`FR-005`) and restrict admin bindings to explicit operator-provisioned `(issuer, subject)` grants (`FR-006`).
- Reject 100% of over-budget, unmeasured, memory-shrinking, or insecure candidate revisions prior to deployment (`FR-011`–`FR-014`, `SC-004`, `SC-005`).
- Enforce per-project PostgreSQL database and role isolation surviving pod restarts and in-place node OS upgrades (`FR-015`, `SC-006`), with verifiable daily backups when enabled (`FR-018`, `SC-008`).
- Run identically across `local-k3s`, `vps-k3s`, EKS, and GKE overlays using multi-arch (`AMD64`/`ARM64`) immutable `@sha256` GHCR digests with zero application code changes (`FR-017`, `SC-007`).

---

## Non-Goals

- **Custom Identity Provider or Email-Based Account Linking:** Delegated entirely to Keycloak + Google OIDC; email addresses are strictly informational and never primary keys (`FR-003`).
- **Automated In-Cluster GitOps Controller in Phase 1:** Deferred to [Spec 004](./spec004-flux-gitops-reconciliation.md) initially to save `~250–350 MiB` RAM during initial bootstrap.
- **Database Operators & Multi-Node DB HA:** Single PostgreSQL `StatefulSet` only; no CNPG/Zalando/Crunchy operators or cross-node automatic failover (physical host loss relies on backup restore).
- **Third-Party Go Gateway Runtime Modules:** `gateway/` is strictly Go standard library only; no Redis, Gin, OAuth2 Proxy, or external runtime dependencies.

---

## Key Decisions & Clarifications

### Clarification Session (2026-10-01)

- **Q: Should CPU and memory requests strictly equal limits, or be permitted lower than limits?**
  - **A: Strict equality (`requests == limits`).** Both CPU and memory requests must strictly equal their limits (`Guaranteed` QoS class), eliminating memory overcommit and cascading OOM kills on constrained hosts.
- **Q: Can project applications connect to the outside internet by default?**
  - **A: Block all outside internet by default.** Enforce default-deny ingress and egress `NetworkPolicy` in every project namespace, permitting only cluster DNS (`kube-dns:53`) and PostgreSQL (`:5432`) by default; external APIs require explicit declarative egress allowlists.
- **Q: How should partial multi-manifest deployment failures be handled?**
  - **A: Roll back to the prior Git baseline.** Record the last healthy Git commit SHA and revert all applied manifests to that commit SHA on any intermediate failure (later superseded by Flux GitOps `git revert` in [Spec 004](./spec004-flux-gitops-reconciliation.md)).

### Core Functional & Governance Invariants

- **Header Sanitization & Audience Isolation (`FR-004`):** Traefik and the Go gateway strip client-supplied `X-User-Subject`, `X-User-Issuer`, and forged `Authorization` headers at ingress. Forwarded JWTs carry project-specific audience (`aud: "<project>"`), independently verified by backends via Keycloak JWKS.
- **Public Ingress Allowlist (`FR-008`):** Public ingress exposes only protected project routes and browser-facing OIDC login/broker/logout endpoints, strictly rejecting `/admin/`, the `master` realm, health probes, and metrics port `9000`.
- **Zero-Project Division Safety & Memory Freeze (`FR-012`, `FR-014`):** Capacity preflight must handle `projectCount == 0` cleanly without division-by-zero (`100%` idle capacity) and reject revisions that shrink existing project memory limits or force deployed projects below their peak memory envelopes.

---

## Technical Plan (Architecture)

### 1. Entity & Data Model

```mermaid
erDiagram
    PLATFORM_IDENTITY ||--o{ PLATFORM_SESSION : establishes
    PLATFORM_IDENTITY ||--o{ PROJECT_ADMIN_BINDING : assigned
    PROJECT_APPLICATION ||--o{ PROJECT_ADMIN_BINDING : scopes
    PROJECT_APPLICATION ||--|| RESOURCE_BUDGET : allocates
    PROJECT_APPLICATION ||--o| PROJECT_DATABASE : owns
    DEPLOYMENT_REVISION ||--|{ PROJECT_APPLICATION : includes
```

- **Platform Identity (`(issuer, subject)`):** Composite primary key of Keycloak realm issuer URL (e.g., `https://auth.example.com/realms/platform`) and immutable Keycloak user UUID `subject`. `email` and `displayName` are informational only (`FR-001`, `FR-003`).
- **Platform Session (`sessionId`):** Keycloak `sid` UUID tracking `ACTIVE | REVOKED | EXPIRED` state with `createdAt`, `expiresAt`, and nullable `revokedAt`.
  - State transitions: `[*] -> ACTIVE` (Google Sign-In) -> `REVOKED` (`POST /auth/logout`, immediate across all projects) or `EXPIRED` (idle/max TTL, redirects to Google login). Revoking one `sessionId` leaves concurrent sessions on other devices `ACTIVE`.
- **Project Application:** Identified by `projectId` (regex `^[a-z0-9]([-a-z0-9]*[a-z0-9])?$`, max 32 chars) in platform-owned namespace `proj-<projectId>`, with `workloadType` (`HTTP_SERVICE | BACKGROUND_WORKER | SCHEDULED_JOB`), immutable `imageDigest` (`sha256:[a-f0-9]{64}`), `serviceType: ClusterIP`, and non-empty `ordinaryCapabilities` (`FR-005`, `FR-009`).
- **Project Admin Binding:** Operator-provisioned `(projectId, issuer, subject)` grant (`FR-006`).
- **Resource Budget:** Strict `cpuRequest == cpuLimit` (millicores) and `memoryRequest == memoryLimit` (MiB), evaluated against `peakConcurrency` (steady-state replicas + rollout surge + Job parallelism + CronJobs).
- **Project Database:** Isolated catalog `proj_<projectId>` owned by restricted role `user_<projectId>` (no `SUPERUSER`, `CREATEDB`, `CREATEROLE`, or `REPLICATION`; explicit `REVOKE CONNECT` on `keycloak` and peer `proj_*` databases).
- **Deployment Revision:** Tracked by `gitCommitSha`, `gitTag`, status (`CANDIDATE | APPROVED | DEPLOYED | ROLLED_BACK`), and observed `measuredAllocatableCpu` / `measuredAllocatableMem`.

---

### 2. Gateway Authentication Protocol (`gateway-forwardauth.md`)

> **Live Contract Note:** Under [Spec 006](./spec006-separate-project-auth.md) and [`../../contracts/CONTRACT_AUTH_DOOR.md`](../../contracts/CONTRACT_AUTH_DOOR.md), a project door no longer invokes `ForwardAuth` prior to answering visitors. `/auth` remains the confirmation call a shared project can make after visitor arrival (returning `401` on missing/invalid session without redirecting the project door, and `503` if Keycloak is unreachable). Live session lifetimes in `CONTRACT_AUTH_DOOR.md` §5 are **5 min** access token, **30 min** SSO idle, and **8 hr** gateway cap (superseding the historical 5–15m / 8–12h range noted below).

- **Endpoint:** `GET http://gateway.identity.svc:8080/auth` (HTTP/1.1)
- **Request Headers (Traefik → Gateway):** `X-Forwarded-Method`, `X-Forwarded-Proto`, `X-Forwarded-Host`, `X-Forwarded-Uri`, `Cookie` (`PLATFORM_SESSION=<cookie_token>`), `X-Forwarded-For`.
- **Inbound Sanitization:** Gateway strips/ignores any client-supplied `X-User-Subject`, `X-User-Issuer`, or forged `Authorization` headers.
- **Response Matrix:**
  - **Case A — Valid Active Session (`HTTP 200 OK`):** Returns `Content-Length: 0`, `Authorization: Bearer <Keycloak_Project_Scoped_JWT>`, `X-User-Subject: <Keycloak_User_Subject_UUID>`, `X-User-Issuer: https://auth.example.com/realms/platform`. **Token Audience Rule:** `aud` MUST match the target project (e.g., `"project-a"`), never a generic Google token or ID token.
  - **Case B — Unauthenticated Visitor (`HTTP 302 Found` in legacy ForwardAuth mode):** Halts upstream request and redirects `Location` to Keycloak OIDC auth endpoint with `client_id`, `response_type=code`, `scope=openid`, `redirect_uri`, and `state=<state_nonce>`.
  - **Case C — Revoked / Expired Session (`HTTP 401 Unauthorized` or `302`):** Clears `PLATFORM_SESSION` (`Path=/; Expires=Thu, 01 Jan 1970 00:00:00 GMT; HttpOnly; Secure; SameSite=Lax`) and returns JSON `{"error": "session_revoked", "message": "Platform session was revoked. Please log in again."}`.
  - **Case D — Keycloak Unreachable (`HTTP 503 Service Unavailable`, Fail-Closed):** Returns JSON `{"error": "service_unavailable", "message": "Authentication service is temporarily unavailable."}`. Confirmation never succeeds when Keycloak is unreachable.
- **PKCE, State Integrity & Cross-Project SSO:**
  1. Login initiation generates a cryptographic 32-byte `code_verifier`, computes `code_challenge = BASE64URL(SHA256(code_verifier))`, generates a `nonce`, and signs `{target_url, nonce, timestamp, hash(code_verifier)}` with the gateway's HMAC-SHA256 secret (rejecting `return` URLs not on the project's door).
  2. `code_verifier` is stored in a temporary 5-minute `HttpOnly` cookie (`OIDC_AUTH_STATE`).
  3. At `/oauth/callback`, the gateway verifies the HMAC signature, enforces `timestamp` freshness (`<= 300s`), exchanges the authorization code + `code_verifier` with Keycloak, sets `PLATFORM_SESSION` (`HttpOnly`, `Secure`), and redirects to the validated return address.
  4. On subsequent requests, near-expiry project tokens are refreshed synchronously via Keycloak; navigating to Project B exchanges/acquires a `project-b`-scoped token (`aud == "project-b"`) without re-prompting Google.

---

### 3. Synchronous Session Revocation Contract (`session-revocation.md`)

- **Endpoint:** `POST https://auth.example.com/auth/logout` (HTTPS)
- **Request Headers & Body (Browser → Gateway):** `Cookie: PLATFORM_SESSION=<session_cookie_token>`, `Origin: https://project-a.example.com`, `X-CSRF-Token: <csrf_token>`, `Content-Type: application/x-www-form-urlencoded`, body `redirect_uri=...`.
- **Security Preconditions:**
  1. **Authenticated Request:** Must present a valid `PLATFORM_SESSION` cookie; anonymous requests must not invoke Keycloak.
  2. **CSRF Protection:** Must carry a valid session-bound `X-CSRF-Token` or validated `Origin`/`Referer` matching a registered project domain (`localhost` / `127.0.0.1` exemptions MUST NOT apply in production). Invalid CSRF returns **Case B (`HTTP 403 Forbidden`)**: `{"error": "invalid_csrf_token", "message": "Cross-site request forgery validation failed."}`, leaving sessions untouched.
  3. **Redirect Allowlist:** `redirect_uri` is honored only if `https`, no userinfo, and host is in `PROJECT_RETURN_HOSTS` (rejecting `//host`, `javascript:`, and unlisted hosts; invalid `redirect_uri` falls back to `200` JSON confirmation only after Keycloak delete succeeds).
- **Backend Revocation (Gateway → Keycloak Admin API):**
  - `DELETE /admin/realms/platform/sessions/<sessionId>` on `Host: keycloak.identity.svc:8080` with `Authorization: Bearer <Platform_Session_Revocation_Token>`.
  - **Credential Segregation:** Uses dedicated `session-revocation-client` scoped strictly to `manage-users` session deletion (never client-provisioning or master admin credentials).
- **Response Matrix:**
  - **Case A — Success (`HTTP 302 Found` or `200`):** Clears `PLATFORM_SESSION` (`Domain=.example.com; Expires=Thu, 01 Jan 1970 00:00:00 GMT; HttpOnly; Secure; SameSite=Lax`) and sets `Location` to validated `redirect_uri`. Immediate next request to any project fails `/auth` (`401`/`302`), while other device sessions remain active.
  - **Case C — Deletion Failure (`HTTP 502` or `503`):** If `session-revocation-client` token acquisition or `DELETE /sessions/<id>` fails, returns `HTTP 502 Bad Gateway` (`{"error":"revocation_failed","message":"Keycloak session deletion failed"}`); if the revocation client is unconfigured, returns `HTTP 503 Service Unavailable` (`{"error":"revocation_unavailable","message":"Session revocation client is not configured"}`). **Invariant:** Must NOT return `200`, MUST NOT clear `PLATFORM_SESSION`, and MUST NOT set `Location`; `session_handle` remains live until a successful delete.

---

### 4. Declarative Project Onboarding Contract (`project-manifest-spec.yaml`)

JSON Schema (`draft-07`) defining `ProjectManifestDeclaration` (required: `projectId`, `workloadType`, `image`, `resources`, `ordinaryRole`):

```yaml
$schema: "http://json-schema.org/draft-07/schema#"
title: ProjectManifestDeclaration
type: object
required: [projectId, workloadType, image, resources, ordinaryRole]
properties:
  projectId:
    type: string
    pattern: "^[a-z0-9]([-a-z0-9]*[a-z0-9])?$"
    maxLength: 32
  workloadType:
    type: string
    enum: [HTTP_SERVICE, BACKGROUND_WORKER, SCHEDULED_JOB]
  image:
    type: object
    required: [repository, digest]
    properties:
      repository: { type: string }
      digest:
        type: string
        pattern: "^sha256:[a-f0-9]{64}$"
  http:
    type: object
    required: [port, healthPath]
    properties:
      port: { type: integer, minimum: 1024, maximum: 65535 }
      healthPath: { type: string, default: "/healthz" }
      ingressSubdomain: { type: string }
  resources:
    type: object
    required: [cpu, memory]
    properties:
      cpu: { type: string, pattern: "^[0-9]+m$" }
      memory: { type: string, pattern: "^[0-9]+Mi$" }
      replicas: { type: integer, minimum: 1, default: 1 }
      rolloutSurge: { type: integer, default: 0 }
  networkPolicy:
    type: object
    properties:
      allowEgress:
        type: array
        items:
          type: object
          required: [destination, port]
          properties:
            destination: { type: string }
            port: { type: integer }
  database:
    type: object
    properties:
      enabled: { type: boolean, default: false }
      storageSize: { type: string, default: "1Gi", pattern: "^[0-9]+Gi$" }
  signIn:
    type: string
    enum: [shared, none]
  ordinaryRole:
    type: object
    required: [capabilities]
    properties:
      capabilities:
        type: array
        minItems: 1
        items: { type: string }
```

---

### 5. Preflight Capacity & $1/n$ Budget Schema (`preflight-budget.json`)

Deterministic allocation formula:
$$\text{Application Capacity} = \text{Node Allocatable} - \text{Platform Overhead}$$
$$\text{Per-Project Budget} = \frac{\text{Application Capacity}}{n} \quad (\text{or } \text{Application Capacity when } n = 0)$$

JSON Schema (`draft-07`) for `PreflightBudgetValidationPayload` (extended in [Spec 004](./spec004-flux-gitops-reconciliation.md)):

```json
{
  "$schema": "http://json-schema.org/draft-07/schema#",
  "title": "PreflightBudgetValidationPayload",
  "type": "object",
  "required": [
    "environment",
    "measuredAllocatable",
    "platformReservations",
    "projectCount",
    "calculatedPerProjectBudget",
    "candidatePeakFootprint",
    "validationStatus"
  ],
  "properties": {
    "environment": { "type": "string", "enum": ["local-k3s", "vps-k3s", "eks", "gke"] },
    "measuredAllocatable": {
      "type": "object",
      "required": ["cpuMillicores", "memoryMib"],
      "properties": {
        "cpuMillicores": { "type": "integer", "minimum": 100 },
        "memoryMib": { "type": "integer", "minimum": 512 }
      }
    },
    "platformReservations": {
      "type": "object",
      "required": ["cpuMillicores", "memoryMib"],
      "properties": {
        "cpuMillicores": { "type": "integer" },
        "memoryMib": { "type": "integer" }
      }
    },
    "projectCount": { "type": "integer", "minimum": 0 },
    "calculatedPerProjectBudget": {
      "type": "object",
      "required": ["cpuMillicores", "memoryMib", "strictQoS"],
      "properties": {
        "cpuMillicores": { "type": "integer" },
        "memoryMib": { "type": "integer" },
        "strictQoS": { "type": "boolean", "const": true }
      }
    },
    "candidatePeakFootprint": {
      "type": "object",
      "required": ["cpuMillicores", "memoryMib"],
      "properties": {
        "cpuMillicores": { "type": "integer" },
        "memoryMib": { "type": "integer" }
      }
    },
    "validationStatus": {
      "type": "string",
      "enum": ["PASSED", "REJECTED_OVER_BUDGET", "REJECTED_NO_MEASUREMENT", "REJECTED_MEMORY_SHRINK"]
    },
    "rejectionReason": { "type": "string" }
  }
}
```

---

## Alternatives Considered

| Area | Alternative Evaluated | Pros | Cons / Reason for Rejection |
|---|---|---|---|
| **Auth Gateway** | `oauth2-proxy` | Off-the-shelf OIDC ForwardAuth proxy | `60–120 MiB` RAM footprint, external Redis dependency for reliable session state, complex per-project audience token exchange vs `< 25 MiB` Go stdlib binary. |
| **Ingress Auth** | Envoy `ext_authz` | Rich gRPC auth protocol | Traefik is native to K3s; deploying Envoy adds unnecessary controller complexity and RAM overhead. |
| **Revocation** | Short-lived JWTs (60s) without online check | Avoids per-request session lookup | Fails `FR-007` and `SC-003` immediate next-request revocation guarantee by leaving revoked tokens valid up to 60s. |
| **Session Store** | Redis shared session store | Fast key-value lookup | Adds another stateful service to manage and back up on a constrained VPS; Keycloak already persists authoritative sessions. |
| **PostgreSQL** | CloudNativePG (CNPG) operator | Automated multi-node failover | Consumes `150–300 MiB` RAM for operator pods, introduces CRD coupling, and provides zero benefit on a single VPS; standard `StatefulSet` eases cloud migration to RDS/Cloud SQL. |
| **DB Isolation** | Per-project PostgreSQL instances | Physical process isolation | Exhausts VPS memory budget as $n$ grows; logical DB + restricted role isolation inside one `StatefulSet` scales cleanly. |
| **QoS Budgeting** | `Burstable` QoS (`requests < limits`) | Higher theoretical packing density | Risks cascading host OOM kills on constrained VPS hardware (`Clarification Q1`). |
| **Pod Security** | `Baseline` PSA profile | Fewer container constraints | Permits root execution, retained capabilities, and `hostPath` mounts, violating [Constitution](../../CONSTITUTION.md) Principle II. |
| **Egress Policy** | Allow all external internet egress | Simpler third-party API calls | Leaves compromised pods free to exfiltrate data or scan external networks (`Clarification Q2`). |
| **GitOps Phase 1** | FluxCD from day one | Immediate automated drift reconciliation | Deferred from Phase 1 to conserve `~250–350 MiB` RAM initially; later adopted in [Spec 004](./spec004-flux-gitops-reconciliation.md). |

---

## Non-Functional Requirements

- **Security & Isolation:**
  - `Restricted` PSA (`enforce: restricted`), `runAsNonRoot: true`, `capabilities.drop: [ALL]` (at most `NET_BIND_SERVICE`), `automountServiceAccountToken: false`, `ClusterIP`-only Services.
  - Zero third-party Go modules in `gateway/go.mod`; multi-stage distroless/scratch container builds (`linux/amd64`, `linux/arm64`) pinned by `@sha256` digest.
  - Public ingress rejects `/admin/`, `master` realm, metrics (`:9000`), and internal health endpoints.
- **Performance & Resource Budgets:**
  - Go gateway footprint `< 15–25 MiB` RAM; ForwardAuth `/auth` local cluster latency `p95 < 50ms`; Google first-time sign-in `< 5s` (`SC-001`).
  - Strict `requests == limits` (`Guaranteed` QoS) across all project containers.
- **Rollout, Persistence & Recovery:**
  - PostgreSQL PVC uses protected reclaim (`Retain`) surviving pod replacement and in-place node OS upgrades; optional daily `pg_dumpall` CronJob at `00:00 UTC` with 7-day retention and automated restore verification (`SC-008`).
  - Phase 1 manual ordered apply + SHA baseline rollback was superseded by FluxCD `git revert` and `ValidatingAdmissionPolicy` in [Spec 004](./spec004-flux-gitops-reconciliation.md).

---

## Implementation & Verification Reference

- **Live Consolidated Contracts:**
  - [`../../contracts/CONTRACT_AUTH_DOOR.md`](../../contracts/CONTRACT_AUTH_DOOR.md) (supersedes legacy `ForwardAuth` door behavior with decoupled project doors + `/auth` confirmation and live session TTLs)
  - [`../../contracts/CONTRACT_DATABASE.md`](../../contracts/CONTRACT_DATABASE.md)
  - [`../../contracts/CONTRACT_ISOLATION_BUDGET.md`](../../contracts/CONTRACT_ISOLATION_BUDGET.md)
- **Go Auth Gateway (`gateway/`):**
  - [`../../gateway/go.mod`](../../gateway/go.mod), [`../../gateway/Dockerfile`](../../gateway/Dockerfile), [`../../gateway/cmd/gateway/main.go`](../../gateway/cmd/gateway/main.go)
  - [`../../gateway/internal/config/config.go`](../../gateway/internal/config/config.go), [`../../gateway/internal/auth/handler.go`](../../gateway/internal/auth/handler.go), [`../../gateway/internal/auth/logout.go`](../../gateway/internal/auth/logout.go), [`../../gateway/internal/auth/session_validator.go`](../../gateway/internal/auth/session_validator.go), [`../../gateway/internal/keycloak/oidc.go`](../../gateway/internal/keycloak/oidc.go), [`../../gateway/internal/keycloak/session.go`](../../gateway/internal/keycloak/session.go)
  - Tests: [`../../gateway/tests/handler_test.go`](../../gateway/tests/handler_test.go), [`../../gateway/tests/contract_test.go`](../../gateway/tests/contract_test.go), [`../../gateway/tests/logout_test.go`](../../gateway/tests/logout_test.go), [`../../gateway/tests/revocation_contract_test.go`](../../gateway/tests/revocation_contract_test.go)
- **Platform & Project Manifests (`deploy/`):**
  - Governance: [`../../deploy/platform/governance/namespaces.yaml`](../../deploy/platform/governance/namespaces.yaml), [`../../deploy/platform/governance/base-network-policy.yaml`](../../deploy/platform/governance/base-network-policy.yaml), [`../../deploy/platform/governance/service-account-template.yaml`](../../deploy/platform/governance/service-account-template.yaml)
  - Database: [`../../deploy/platform/database/postgres-statefulset.yaml`](../../deploy/platform/database/postgres-statefulset.yaml), [`../../deploy/platform/database/postgres-service.yaml`](../../deploy/platform/database/postgres-service.yaml), [`../../deploy/platform/database/postgres-pvc.yaml`](../../deploy/platform/database/postgres-pvc.yaml), [`../../deploy/platform/database/postgres-init-job.yaml`](../../deploy/platform/database/postgres-init-job.yaml), [`../../deploy/platform/database/backup-cronjob.yaml`](../../deploy/platform/database/backup-cronjob.yaml)
  - Identity & Ingress: [`../../deploy/platform/identity/keycloak-deployment.yaml`](../../deploy/platform/identity/keycloak-deployment.yaml), [`../../deploy/platform/identity/keycloak-realm-config.yaml`](../../deploy/platform/identity/keycloak-realm-config.yaml), [`../../deploy/platform/identity/gateway-deployment.yaml`](../../deploy/platform/identity/gateway-deployment.yaml), [`../../deploy/platform/ingress/traefik-middleware.yaml`](../../deploy/platform/ingress/traefik-middleware.yaml), [`../../deploy/platform/ingress/ingress-allowlist.yaml`](../../deploy/platform/ingress/ingress-allowlist.yaml)
  - Project PN (reorganized into `boundary/` and `workloads/` in [Spec 004](./spec004-flux-gitops-reconciliation.md)): [`../../deploy/projects/pn/boundary/`](../../deploy/projects/pn/boundary/) and [`../../deploy/projects/pn/workloads/`](../../deploy/projects/pn/workloads/)
- **Verification Scripts (`scripts/verify/`):**
  - [`../../scripts/verify/verify-platform.sh`](../../scripts/verify/verify-platform.sh), [`../../scripts/verify/verify-isolation.sh`](../../scripts/verify/verify-isolation.sh), [`../../scripts/verify/verify-persistence.sh`](../../scripts/verify/verify-persistence.sh), [`../../scripts/verify/verify-revocation.sh`](../../scripts/verify/verify-revocation.sh), [`../../scripts/verify/verify-backup.sh`](../../scripts/verify/verify-backup.sh)
  - *(Note: Legacy Spec 001 scripts `apply-release.sh`, `rollback-release.sh`, and `preflight-budget.sh` and `deploy/environments/` were retired and superseded by [`../../scripts/ci/platform-preflight.py`](../../scripts/ci/platform-preflight.py) and `clusters/` in [Spec 004](./spec004-flux-gitops-reconciliation.md).)*

---

*Consolidated from legacy Spec-Kit `specs/001-project-platform/` into EGM format.*
