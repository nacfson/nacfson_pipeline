# Spec 002: Internal Cluster Vault (OpenBao & Trusted Execution Proxies)

- **Author:** nacfson
- **Date:** 2026-10-02
- **Status:** Implemented (Core OpenBao, DB Proxy, Gateway & OAuth confinement live; `vault-registry-proxy` retired in [Spec 012](./spec012-gke-platform-migration.md))

---

## Overview

[Spec 001](./spec001-project-platform.md) initially relied on operator-provisioned Kubernetes `Secret` objects and environment variables to deliver backend credentials to pods and nodes. Under [Constitution](../../CONSTITUTION.md) Principle V (ratified v1.3.0), backend credentials (database passwords, OAuth client secrets, HMAC signing keys, GHCR tokens) MUST NEVER be stored in plaintext in Git, Kubernetes `Secret` objects, pod environment variables, persistent pod filesystems, or caller memory.

This specification defines a self-hosted **OpenBao** cluster vault (`namespace: vault`, Integrated Raft storage) paired with dedicated trusted execution intermediaries so that applications and nodes request **complete authorized operations** and receive only non-credential results:

1. **Pattern 1 — Wire-Protocol Operation Proxies:**
   - **Database Query Proxy (`services/vault-proxies/cmd/db-proxy`, `:5432`):** Authenticates workload short-lived Caller Identity Tokens (JWTs), maps verified callers to restricted PostgreSQL roles (`user_pn`), injects database credentials internally from OpenBao, executes SQL/transactions, and enforces immediate next-query revocation (`SQLSTATE 28000`).
   - **Registry Pull Proxy (`:5000`, Historical — Retired in [Spec 012](./spec012-gke-platform-migration.md)):** Intercepted K3s `containerd` pulls via host loopback (`127.0.0.1:5000`), exchanged `ghcr-pull-token` internally with `ghcr.io`, streamed verified `@sha256` digests, and stripped all upstream auth headers. *(Retired on GKE migration in favor of GAR/Workload Identity; no longer deployed under `deploy/platform/vault-proxies/`.)*
2. **Pattern 2 — Ephemeral In-Memory `tmpfs` Injection:** High-throughput platform services (`gateway/` and `keycloak`) receive secrets only in memory-only `tmpfs` (`0400`, zero disk/Kubernetes `Secret` persistence) populated at startup, supporting dual-key HMAC rotation (`GATEWAY_HMAC_SECRET` + `GATEWAY_HMAC_SECRET_PREVIOUS`) and optional OpenBao Transit (`ed25519`) signing.
3. **Pattern 3 — Least-Privilege Operational Task Bindings:** `postgres-init-job` fetches provisioning credentials directly from OpenBao KV v2 (`kv/database/*`), and `postgres-daily-backup` migrates from `postgres` superuser to a dedicated read-only `backup_role` (`pg_read_all_data`).

---

## The Problem

1. **Credential Exposure on Caller Nodes & Pods:** Storing database passwords, GHCR PATs, or OAuth secrets in Kubernetes `Secret` manifests or container env vars allows any compromised pod, node dump, or `kubectl get secret` inspection to exfiltrate long-lived upstream credentials.
2. **Stale Sessions After Revocation:** Delivering raw database credentials allows an application pod to keep opening or reusing direct connections even after its platform grant is revoked.
3. **Over-Privileged Operational Jobs:** Running `postgres-daily-backup` as superuser `postgres` grants unnecessary DDL/write privileges, while `keycloak-admin-credentials` persisted as static env vars after initial bootstrap.
4. **Bootstrap Deadlock Risk:** If private image pulls or identity services depend on the vault before the vault is initialized and unsealed, cluster recovery from storage loss becomes circular.

---

## Goals

- Self-host OpenBao (Apache 2.0) with Integrated Raft storage and fail-closed file audit logging (`/var/log/openbao/audit.log`), surviving pod restarts without reinitialization (`FR-001`, `FR-006`, `FR-012`).
- Confine 100% of the **11 inventoried platform and project backend credentials** (`FR-016`, `FR-021`, `SC-003`) with zero backend secrets in caller env vars, files, `crictl`, or Kubernetes `Secret` objects (`FR-005`, `SC-005`).
- Execute project-scoped SQL CRUD and transactions through `vault-db-proxy` under restricted database roles with next-query revocation (`FR-020`, `SC-009`).
- Provide staged credential rotation (`staged` → upstream adoption probe → `verified_active` → issuer invalidation) with optimistic version conflict detection (`FR-009`, `FR-010`, `SC-004`).
- Support non-circular bootstrap and clean-environment Raft snapshot disaster recovery (`RTO < 300s` target in validation drill, `< 5s` measured) guarded by a post-restore reconciliation safety gate (`FR-013`–`FR-015`, `SC-006`).

---

## Non-Goals

- **Custom Cryptographic Vault Engine:** Developing a custom secret storage/encryption engine is explicitly out of scope (`FR-001`).
- **Kubernetes Source Code Modification:** All integrations use standard container runtime mirror config, PostgreSQL wire protocol, ephemeral `tmpfs`, and Kubernetes primitives.
- **Unrestricted Reverse Proxy / Arbitrary Raw Secret Retrieval:** Callers cannot fetch raw backend credentials or direct the proxies to arbitrary upstream targets/roles (`FR-007`).
- **Multi-Node Vault HA or Automated Sub-Minute RPO:** Initial deployment uses single-instance Raft (`openbao-0`) with daily `00:00 UTC` snapshots; no numerical SLA was mandated beyond tested recovery readiness.

---

## Key Decisions & Clarifications

### Clarification Session (2026-10-03)

1. **Established Product vs. Custom Engine:** Self-host an established vault product (OpenBao, Linux Foundation Apache 2.0); developing a custom vault security engine is out of scope.
2. **Operation Execution vs. Secret Delivery:** Replace secret-delivery with **authorized operation execution**; backend credentials stay inside trusted execution and are never copied to caller storage, env vars, or memory.
3. **Integration Changes Allowed:** Service-specific integrations (containerd mirror config, DB proxy, application connection updates) are permitted without modifying Kubernetes source code.
4. **Logical Service Boundary:** Helper proxies (`db-proxy`, `registry-proxy`) and OpenBao form one logical trusted service (`vault` namespace); backend credentials never leave that boundary.
5. **Short-Lived Caller Identity Tokens:** Nodes/workloads may hold short-lived caller identity tokens (max 15 min `exp <= iat + 900`) checked on every request against current grants, with zero direct backend or Kubernetes API privileges.
6. **Complete Inventory Gate:** Feature completion requires verified integrations for **all 11 inventoried credential uses** (GHCR, DB, Keycloak, Gateway, provisioning, backups), not just GHCR pulls.
7. **Project-Scoped SQL Queries:** Applications submit their own parameterized SQL queries through `vault-db-proxy`, which binds each verified caller to a restricted database role (`user_pn`).

### Prototype Colocation Exception & Later Amendments

- **Exception `EXC-001-SINGLE-VPS-COLOCATION`:** Spec 002 requires trusted execution outside application nodes, but the initial single-VPS K3s target physically co-locates all pods on one Linux kernel. Accepted interim boundary relied on `Restricted` PSA, seccomp default profile, `NetworkPolicy` isolation, and memory locking; sunset triggers upon multi-node/cloud expansion (resolved by node-pool separation in [Spec 012](./spec012-gke-platform-migration.md)).
- **`IPC_LOCK` & OpenBao Probe Refinement (discovered during [Spec 004](./spec004-flux-gitops-reconciliation.md) live validation):** OpenBao v2.0 dropped `mlock` support and `Restricted` PSA forbids `capabilities.add: [IPC_LOCK]`, so `IPC_LOCK` and `disable_mlock = false` were removed. OpenBao probes were split so readiness (`/v1/sys/health?standbyok=true`) marks sealed pods NotReady while liveness (`/v1/sys/health?standbyok=true&sealedcode=204&uninitcode=204`) avoids killing the pod during manual unseal.
- **Registry Proxy Retirement:** `vault-registry-proxy` (`services/vault-proxies/cmd/registry-proxy/`) and K3s `registries.yaml` loopback mirroring were later retired in [Spec 012](./spec012-gke-platform-migration.md) during GKE migration.

---

## Technical Plan (Architecture)

### 1. Three Confinement Patterns

```mermaid
flowchart TD
    subgraph Callers ["Callers & Workloads (Zero Backend Credentials)"]
        Node["K3s containerd (historical)"]
        PNPod["Project PN Backend Pod"]
        Browser["User Browser"]
    end

    subgraph PlatformGateways ["Platform Ingress & Identity Boundary"]
        Traefik["Traefik"]
        Gateway["Go Auth Gateway"]
        Keycloak["Keycloak Identity Broker"]
    end

    subgraph VaultBoundary ["Trusted Vault Boundary (namespace: vault)"]
        OpenBao[("OpenBao Core Engine<br>(Integrated Raft KV v2 / Transit)")]
        RegProxy["Registry Pull Proxy (:5000)<br>(Retired in Spec 012)"]
        DBProxy["Database Query Proxy (:5432)"]
    end

    subgraph UpstreamTargets ["Target Infrastructure"]
        GHCR["ghcr.io (Private Images)"]
        Postgres[("PostgreSQL Cluster (:5432)")]
        Google["Google OAuth2 API"]
    end

    Node -->|"OCI Pull by Digest"| RegProxy -->|"Injects GHCR PAT"| GHCR
    PNPod -->|"SQL + Short-lived JWT"| DBProxy -->|"Injects user_pn password"| Postgres

    Browser --> Traefik --> Gateway
    OpenBao -.->|"Ephemeral tmpfs (0400)"| Gateway
    OpenBao -.->|"Ephemeral tmpfs (0400)"| Keycloak
    Gateway <-->|"OIDC Code Exchange / Revocation"| Keycloak
    Keycloak -->|"Exchanges Code"| Google
```

---

### 2. Complete 11-Credential Inventory & Migration Matrix (`FR-016`, `FR-021`)

| # | Credential Identifier | Owner | Target Vault Path | Consumer | Approved Confinement Pattern | Acceptance & Confinement Verification |
|---|---|---|---|---|---|---|
| 1 | `ghcr-pull-token` | Platform | `kv/platform/ghcr-pull-token` | K3s `containerd` | Registry Pull Proxy (`http://127.0.0.1:5000`) *(retired in [Spec 012](./spec012-gke-platform-migration.md))* | Private digest pull succeeds; zero PATs in `crictl`/node disk; `HEAD` adoption probe before promotion. |
| 2 | `gateway-client-secret` | Platform Identity | `kv/gateway/client-secret` | Go Auth Gateway | Ephemeral `tmpfs` (`0400`) via Vault Agent | OIDC code exchange succeeds; failed exchange returns `502` without secret; zero env var secrets. |
| 3 | `session-revocation-client-secret` | Platform Identity | `kv/gateway/session-revocation-secret` | Go Auth Gateway | Ephemeral `tmpfs` (`0400`) via Vault Agent | `POST /auth/logout` deletes Keycloak session; next `/auth` returns `401`. |
| 4 | `gateway-hmac-secret` | Platform Identity | `kv/gateway/hmac-secret` | Go Auth Gateway | Ephemeral `tmpfs` with dual-key rotation (`HMAC_SECRET` + `HMAC_SECRET_PREVIOUS`) | Cookie, OIDC `state`+PKCE, and `csrf:{sid}` constant-time HMAC checks pass; tampered inputs fail closed (`401`/`400`). |
| 5 | `keycloak-admin-credentials` | Platform | `kv/platform/keycloak-admin` | Keycloak `StatefulSet` | Ephemeral bootstrap job / `tmpfs` mount | Master admin created at initial boot; static `KEYCLOAK_ADMIN_*` env vars & legacy Secret removed post-bootstrap. |
| 6 | `postgres-admin-provisioning` | Platform Database | `kv/database/postgres-admin` | `postgres-init-job` & PostgreSQL | Provisioning Job via Vault KV | Idempotent role/DB provisioning; superuser forbidden for workloads. |
| 7 | `postgres-keycloak-db-password` | Platform | `kv/database/keycloak-user` | Keycloak `StatefulSet` | Vault DB Proxy or `tmpfs` mount | Keycloak connects to `keycloak` DB; denied access to `proj_pn` DB. |
| 8 | `postgres-pn-db-password` | Project PN | `kv/database/pn-user` | PN Backend Pod | Vault DB Proxy (`tcp://vault-db-proxy.vault.svc:5432`) | CRUD & transactions execute via short-lived caller JWT; peer DB/DDL rejected (`SQLSTATE 28000`). |
| 9 | `postgres-backup-credential` | Platform Database | `kv/database/backup-user` | `postgres-daily-backup` CronJob | Dedicated `backup_role` (`pg_read_all_data`) | Daily `00:00 UTC` `pg_dumpall` gzip archive in PVC without superuser privileges. |
| 10 | `google-oauth-broker-secret` | Platform Identity | `kv/identity/google-oauth` | Keycloak Broker | Keycloak Vault SPI / `tmpfs` mount | Google OAuth exchange completes; egress restricted to `oauth2.googleapis.com:443`; zero K8s Secrets. |
| 11 | `project-pn-client-secret` | Project PN | `kv/projects/pn/client-secret` | Keycloak / PN Backend | OpenBao KV v2 | Token validation/introspection succeeds; peer namespaces denied access. |

Legacy Secrets decommissioned on cutover: `ghcr-creds` (`image-pull-secret.yaml`), `gateway-credentials`, `keycloak-admin-credentials`, `postgres-credentials`, `pn-database-credentials`, and `keycloak-secrets`.

---

### 3. Data Model & Invariants (`data-model.md`)

- **Credential Version (`kv/`):** `{name, owner, version (monotonic int), state ('staged' | 'verified_active' | 'superseded' | 'revoked'), created_at, created_by, verified_at, revoked_at, revocation_reason, encrypted_payload}`.
  - *Invariants:* Versions are immutable; at most one version per credential is `verified_active`; `revoked` versions can never return to `verified_active`. Concurrent stale writes are rejected.
- **Caller Identity Token:** `{iss: "https://auth.internal.platform.svc", sub, aud: "vault.platform.svc", iat, exp (<= iat + 900, max 15m), jti (UUIDv4)}`.
  - *Invariants:* Verified via JWKS signature and strict expiry on every request; zero permissions by default without an active `Access Grant`.
- **Access Grant:** `{grant_id, caller_pattern, allowed_operations (['db.query', 'ghcr.pull', 'transit.sign']), target_scope {database, enforced_db_role, allowed_repositories}, status ('active' | 'revoked'), granted_by, granted_at}`.
  - *Invariants:* Deny by default; caller-supplied target cannot widen `enforced_db_role`.
- **Operation Binding:** `{binding_id, operation, target_endpoint, internal_credential_ref, active_version, input_constraints, result_contract}`.
- **Audit Event (`FR-012`):** `{timestamp, request_id (UUIDv4), actor, operation, target (non-sensitive), credential_version_used, outcome ('ALLOWED' | 'DENIED' | 'ERROR'), error_reason}`.
  - *Invariants:* Zero secret values or sensitive query payloads; fail-closed (if audit event cannot flush durably, external operation is rejected).
- **Recovery Set (`FR-013`):** Encrypted Raft snapshot (`vault-YYYY-MM-DD.snap`) + offline Master Unseal Key + Reconciliation Record of rotations/revocations since snapshot timestamp.

---

### 4. Integration Contracts (`contracts/*`)

#### 4.1 Registry Pull Proxy (`contracts/registry-proxy.md`) — *Retired in [Spec 012](./spec012-gke-platform-migration.md)*

- **Listener & Isolation:** Bound strictly to node host loopback `http://127.0.0.1:5000`. Under `Restricted` PSA, project pods cannot set `hostNetwork: true`, so only host `containerd` (via `/etc/rancher/k3s/registries.yaml` mirror for `ghcr.io`) can reach it. Inbound node requests MUST NOT contain an `Authorization` header.
- **Supported Pulls:** `GET /v2/{organization}/{repository}/manifests/{digest}` (OCI/Docker manifest & index `Accept` headers) and `GET /v2/{organization}/{repository}/blobs/{digest}` (`Accept: application/octet-stream`), strictly requiring immutable `sha256:...` digests.
- **Upstream Docker Registry v2 Token Exchange:**
  1. Proxy probes `https://ghcr.io/v2/...` and receives `401 Unauthorized` with `Www-Authenticate: Bearer realm="https://ghcr.io/token",service="ghcr.io",scope="repository:{org}/{repo}:pull"`.
  2. Proxy fetches `ghcr-pull-token` from OpenBao and calls `GET https://ghcr.io/token?...` with `Authorization: Basic {base64(token_user:active_pat)}`.
  3. Caches the short-lived (~5m) ephemeral bearer token in memory and retries `GET /v2/...` with `Authorization: Bearer {ephemeral_bearer_token}`.
  4. On `HTTP 307 Temporary Redirect` for blob layers (e.g., to S3), proxy follows the redirect while stripping `Authorization` headers to prevent token leakage to storage servers.
- **Response Sanitization:** Preserves `Content-Type`, `Docker-Content-Digest`, `Content-Length`; strips `Www-Authenticate`, `Set-Cookie`, `X-GitHub-*`, and bearer redirect tokens.
- **Staged Rotation:** Detects `staged` v2 PAT in OpenBao and issues upstream `HEAD /v2/{repo}/manifests/{digest}` adoption probe before promoting to `verified_active`.

#### 4.2 Database Query Proxy (`contracts/database-proxy.md`)

- **Endpoint:** `tcp://vault-db-proxy.vault.svc:5432` → upstream PostgreSQL `StatefulSet` (`:5432`).
- **PostgreSQL v3.0 Wire Handshake (Pod → DB Proxy):**
  1. Pod sends `StartupMessage` (`database`, `user` = platform workload identity, e.g., `project:pn:workload:backend`).
  2. Proxy requests password/SASL auth; pod submits its short-lived **Caller Identity Token** (JWT) in the password field.
  3. Proxy verifies JWT signature against Platform Identity JWKS, checks `exp`, confirms `aud == "vault.platform.svc"`, checks active `Access Grant` for `sub` and target `database`, fetches the bound restricted DB role credentials (e.g., `pn_app_user` / `user_pn`) from OpenBao, and connects upstream.
- **Query Enforcement & Revocation (`FR-020`):**
  - Permits parameterized `SELECT`, `INSERT`, `UPDATE`, `DELETE`, and transactions (`BEGIN`, `COMMIT`, `ROLLBACK`).
  - Prohibits `SET ROLE` / `RESET ROLE`, application-connection DDL (`DROP`, `ALTER`, `CREATE`), and cross-DB queries (`keycloak`, peer `proj_*`).
  - **Next-Query Revocation:** On grant revocation, proxy immediately tears down the connection pool or rejects the very next query on an established connection with `SQLSTATE 28000` (Invalid Authorization).
- **Non-Circular Platform Binding:** Keycloak connects to `keycloak` DB using static OpenBao bootstrap credentials rather than runtime workload tokens.

#### 4.3 Gateway Cryptographic Operations & Transit (`contracts/transit-signing.md`)

- **Secrets Confined via Ephemeral `tmpfs` (`/var/run/secrets/gateway/`):** `kv/data/gateway/client-secret` (`GATEWAY_CLIENT_SECRET`), `kv/data/gateway/session-revocation-secret` (`SESSION_REVOCATION_CLIENT_SECRET`), and `kv/data/gateway/hmac-secret` (`GATEWAY_HMAC_SECRET`).
- **Three Gateway HMAC-SHA256 Operations:**
  1. **Session Cookie (`PLATFORM_SESSION`):** `SessionCookieData{sid, sub, iss, tokens, rt, iat}` formatted as `<base64url(payload)>.<base64url(signature)>`, verified in constant time via `hmac.Equal` (fail closed on mismatch).
  2. **OIDC State & PKCE Binding:** `StatePayload{target_url, nonce, ts, vd}` where `vd = base64url(sha256(code_verifier))`. On `/oauth/callback`, checks HMAC signature, `now - ts <= 300`, and `sha256(OIDC_AUTH_STATE cookie) == state.vd` (rejecting mismatches with `HTTP 400`).
  3. **Session-Bound CSRF Token:** `CSRFToken = hex(HMAC-SHA256("csrf:" + sessionID))`; verified via `hmac.Equal` alongside `Origin`/`Referer` on `POST /auth/logout` (`HTTP 403 invalid_csrf_token` on failure).
- **Dual-Key Rotation:** Supports `GATEWAY_HMAC_SECRET` (active signing & primary verify) + `GATEWAY_HMAC_SECRET_PREVIOUS` (fallback verify during 8-hour session expiry grace window).
- **OpenBao Transit Engine Option (`/v1/transit/`):** Asymmetric `ed25519` zero-export signing (`exportable=false`) via `POST /v1/transit/sign/gateway-session-key` (`{"input": ..., "signature_algorithm": "ed25519"}` → `vault:v1:...`) and `POST /v1/transit/verify/gateway-session-key` (`{"valid": true}`).

#### 4.4 Google OAuth Identity Broker (`contracts/google-oauth-broker.md`)

- **Vault Path & Delivery:** `kv/data/identity/google-oauth` (`client_id`, `client_secret`) rendered by Vault Agent into memory-only `tmpfs` at `/opt/keycloak/conf/secrets` (mode `0400`, UID `1000`), resolved in `platform-realm.json` via `${VAULT:identity/google-oauth:client_id}` and `${VAULT:identity/google-oauth:client_secret}`.
- **Network Egress Policy:** Keycloak pod egress restricted solely to `kube-dns:53`, `postgres-service.identity.svc:5432`, `openbao.vault.svc:8200`, `oauth2.googleapis.com:443`, and `www.googleapis.com:443`.
- **Sanitized Error Handling:** On Google HTTP `400`/`401`, Keycloak returns `"Authentication with external provider failed"` and logs only HTTP status + request ID (never `client_secret`, headers, or query params).
- **Rotation:** Create new secret in Google Console → `bao kv put kv/identity/google-oauth` → reload Keycloak → delete old secret in Google Console.

#### 4.5 Database Provisioning & Backup (`contracts/database-provisioning-backup.md`)

- **`postgres-init-job` (`batch/v1`, UID `999`):** Fetches `kv/data/database/postgres-admin`, `kv/data/database/keycloak-user`, and `kv/data/database/pn-user` via in-memory `tmpfs`/Vault Agent; idempotently executes `CREATE/ALTER ROLE` and `CREATE DATABASE` (`keycloak` owned by `keycloak_user`, `proj_pn` owned by `user_pn`), `REVOKE ALL ... FROM PUBLIC`, and `REVOKE CONNECT ON DATABASE keycloak FROM user_pn`.
- **`postgres-daily-backup` (`CronJob`, `0 0 * * *` `00:00 UTC`, UID `999`, `automountServiceAccountToken: false`):** Migrated from superuser `postgres` to least-privilege `backup_role`:
  ```sql
  CREATE ROLE backup_role WITH LOGIN PASSWORD '$BACKUP_ROLE_PASSWORD';
  GRANT pg_read_all_data TO backup_role;
  REVOKE CREATE, TEMPORARY ON DATABASE keycloak, proj_pn FROM backup_role;
  ```
  Fetches `kv/data/database/backup-user`, runs `pg_dumpall -h postgres-service -U backup_role | gzip > /backups/pg_dumpall_${TIMESTAMP}.sql.gz`, prunes files `-mtime +7`, clears password from memory, and fails closed without logging credentials.

---

### 5. Non-Circular Bootstrap & Disaster Recovery (`FR-013`–`FR-015`)

- **Non-Circular Startup:** OpenBao and proxy base images use public pinned images (or pre-loaded runtime cache) so Vault initialization never depends on `vault-registry-proxy` or Keycloak. Initial operator setup runs `bao operator init -key-shares=1 -key-threshold=1`, saves the Unseal Key and Root Token offline, configures policies (`operator-admin.hcl`, `db-proxy.hcl`, `gateway-transit.hcl`, etc.), and revokes the initial Root Token.
- **Disaster Recovery & Post-Restore Safety Gate (`FR-014`):**
  - Daily `00:00 UTC` Raft snapshot (`bao operator raft snapshot save`) with 7-day retention and offline Unseal Key custody.
  - Restored OpenBao instances boot in **disabled/read-only execution mode** until the operator reconciles rotated/revoked grants against offline records and explicitly clears the gate (`scripts/vault/vault-reconcile.sh`), preventing stale credentials or obsolete grants from re-activating. Clean-environment DR drill verified in `< 5s` (target RTO `< 300s`).

---

## Alternatives Considered

| Area | Alternative Evaluated | Pros | Cons / Reason for Rejection |
|---|---|---|---|
| **Vault Engine** | HashiCorp Vault Community | Familiar API & Raft backend | BSL 1.1 license introduces long-term licensing/compliance friction vs Apache 2.0 OpenBao. |
| **Vault Engine** | Custom Go vault engine | Complete code control | Explicitly disqualified by Clarification Q1 (high cryptographic risk). |
| **Gateway HMAC** | OpenBao Transit API on every `/auth` request | Hardware/Vault-side key isolation | Adds 1–3 ms per-request HTTP roundtrip on every inbound Traefik `ForwardAuth` check; ephemeral `tmpfs` + dual-key rotation preserves zero-disk/zero-K8s-Secret confinement at native in-process speed. |
| **Workload Identity** | Keycloak issuing pod identity tokens | Single token issuer | Creates circular bootstrap dependency (Keycloak needs PostgreSQL & OpenBao credentials before running). |

---

## Non-Functional Requirements

- **Resource Budgets (`vault` namespace):**
  - OpenBao `StatefulSet`: `50m` CPU / `64 MiB` RAM requests; `200m` CPU / `128 MiB` RAM limits (`10Gi` PVC `/var/lib/openbao/data`).
  - Registry Proxy (historical): `25m` CPU / `32 MiB` RAM requests; `100m` CPU / `64 MiB` RAM limits.
  - Aggregate baseline `< 200 MiB` RAM, fitting within the VPS memory freeze.
- **Security & Audit:**
  - `Restricted` PSA (`runAsNonRoot: true`, UID `10001`, `drop: [ALL]`, `automountServiceAccountToken: false`, private `ClusterIP` only, zero public Ingress).
  - OpenBao file audit device (`/var/log/openbao/audit.log`) hashes sensitive payloads and blocks operations if audit logging fails.
- **Rollout & Verification:**
  - Validated against all 9 Success Criteria (`SC-001`–`SC-009`) and all 11 credentials (`validation.md` status: `VERIFIED & COMPLIANT`, DR drill `< 5s`).

---

## Implementation & Verification Reference

- **Live Consolidated Contracts:**
  - [`../../contracts/CONTRACT_DATABASE.md`](../../contracts/CONTRACT_DATABASE.md)
  - [`../../contracts/CONTRACT_AUTH_DOOR.md`](../../contracts/CONTRACT_AUTH_DOOR.md)
- **Vault Manifests & Policies (`deploy/platform/vault/` & `deploy/platform/vault-proxies/`):**
  - [`../../deploy/platform/vault/openbao-statefulset.yaml`](../../deploy/platform/vault/openbao-statefulset.yaml), [`../../deploy/platform/vault/openbao-config.yaml`](../../deploy/platform/vault/openbao-config.yaml), [`../../deploy/platform/vault/openbao-service.yaml`](../../deploy/platform/vault/openbao-service.yaml), [`../../deploy/platform/vault/network-policy.yaml`](../../deploy/platform/vault/network-policy.yaml), [`../../deploy/platform/vault/backup-cronjob.yaml`](../../deploy/platform/vault/backup-cronjob.yaml)
  - Policies: [`../../deploy/platform/vault/policies/`](../../deploy/platform/vault/policies/) (`operator-admin.hcl`, `db-proxy.hcl`, `gateway-transit.hcl`, `keycloak-broker.hcl`, `postgres-init.hcl`, `postgres-server.hcl`, `backup-job.hcl`, `raft-snapshot.hcl`, `ai-proxy.hcl`, `notify-proxy.hcl`)
  - Proxies: [`../../deploy/platform/vault-proxies/db-proxy.yaml`](../../deploy/platform/vault-proxies/db-proxy.yaml) *(note: `registry-proxy.yaml` was retired by [Spec 012](./spec012-gke-platform-migration.md))*
- **Vault Proxy Source (`services/vault-proxies/`):**
  - [`../../services/vault-proxies/go.mod`](../../services/vault-proxies/go.mod), [`../../services/vault-proxies/cmd/db-proxy/main.go`](../../services/vault-proxies/cmd/db-proxy/main.go), [`../../services/vault-proxies/internal/openbao/openbao.go`](../../services/vault-proxies/internal/openbao/openbao.go), [`../../services/vault-proxies/internal/podid/podid.go`](../../services/vault-proxies/internal/podid/podid.go)
- **Database, Identity & Gateway Integrations:**
  - [`../../deploy/platform/database/postgres-init-job.yaml`](../../deploy/platform/database/postgres-init-job.yaml), [`../../deploy/platform/database/backup-cronjob.yaml`](../../deploy/platform/database/backup-cronjob.yaml)
  - [`../../deploy/platform/identity/keycloak-deployment.yaml`](../../deploy/platform/identity/keycloak-deployment.yaml), [`../../deploy/platform/identity/keycloak-realm-config.yaml`](../../deploy/platform/identity/keycloak-realm-config.yaml), [`../../deploy/platform/identity/gateway-deployment.yaml`](../../deploy/platform/identity/gateway-deployment.yaml)
  - [`../../gateway/internal/config/config.go`](../../gateway/internal/config/config.go), [`../../gateway/internal/auth/crypto.go`](../../gateway/internal/auth/crypto.go)
- **Operational Scripts & Tests:**
  - [`../../docs/spec002-vault-guide.md`](../../docs/spec002-vault-guide.md)
  - [`../../scripts/vault/vault-init.sh`](../../scripts/vault/vault-init.sh), [`../../scripts/vault/vault-rotate.sh`](../../scripts/vault/vault-rotate.sh), [`../../scripts/vault/vault-reconcile.sh`](../../scripts/vault/vault-reconcile.sh), [`../../scripts/vault/vault-seed-inventory.sh`](../../scripts/vault/vault-seed-inventory.sh)
  - [`../../tests/vault/test_secret_versioning.sh`](../../tests/vault/test_secret_versioning.sh), [`../../tests/vault/test_db_proxy.sh`](../../tests/vault/test_db_proxy.sh), [`../../tests/vault/test_db_provisioning_backup.sh`](../../tests/vault/test_db_provisioning_backup.sh), [`../../tests/vault/test_keycloak_broker.sh`](../../tests/vault/test_keycloak_broker.sh), [`../../tests/vault/test_rotation_drill.sh`](../../tests/vault/test_rotation_drill.sh), [`../../tests/vault/test_disaster_recovery.sh`](../../tests/vault/test_disaster_recovery.sh), [`../../tests/vault/test_matrix_verification.sh`](../../tests/vault/test_matrix_verification.sh) *(legacy `test_registry_proxy.sh` remains in `tests/vault/` for historical reference)*

---

*Consolidated from legacy Spec-Kit `specs/002-internal-cluster-vault/` into EGM format.*
