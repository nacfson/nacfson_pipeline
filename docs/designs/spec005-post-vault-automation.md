# Spec 005: Automated Post-Vault Workload Orchestration

- **Author:** nacfson
- **Date:** 2026-10-05
- **Status:** Implemented (Note: `vault-registry-proxy` was later retired by [Spec 012](./spec012-gke-platform-migration.md), while `vault-db-proxy`, `vault-ai-proxy`, and `vault-notify-proxy` are active; `scripts/vault/vault-configure-k8s-auth.sh` was replaced by declarative Terraform in [`infra/vault/`](../../infra/vault/))

---

## Overview

Once an operator performs the one-time manual OpenBao Vault unseal ceremony, the rest of the platform must boot, authenticate, pull container images, provision databases, converge all Flux GitOps dependency layers, rotate secrets, and retain backups without manual file placement or SSH steps. Spec 005 eliminates the post-unseal boot blockers (`ErrImagePull` on custom Go proxies and missing database password files on `postgres-0`) by combining:

1. **Native Kubernetes ServiceAccount InitContainer Secret Ingestion (`auth/kubernetes`):** `postgres-0`, `postgres-init-job`, `keycloak`, and `gateway` authenticate to OpenBao via projected Kubernetes ServiceAccount tokens validated through the Kubernetes `TokenReview` API, writing scoped runtime credentials (`0400`) exclusively to in-memory `emptyDir` (`medium: Memory`) volumes.
2. **Multi-Architecture CI Image Publishing (GHCR):** `.github/workflows/build-images.yaml` builds `linux/amd64` and `linux/arm64` distroless non-root images for in-house Go services and publishes them to `ghcr.io/nacfson/*` with immutable SHA256 digests.
3. **Autonomous GitOps Cascade & Scheduled Maintenance:** Flux Kustomizations cascade cleanly once `vault` becomes healthy (`vault` → `vault-proxies` → `database` → `identity` → `ingress` → project layers), paired with automated daily backup CronJobs (`openbao-daily-snapshot`, `postgres-daily-backup`) with 7-day retention pruning and dual-key HMAC/credential rotation via `scripts/vault/vault-rotate.sh`.

---

## The Problem

1. **Manual Bootstrapping Bottleneck:** After OpenBao was unsealed, stateful and identity workloads (`postgres-0`, `postgres-init-job`, `keycloak`, `gateway`) failed or stalled waiting for runtime passwords that could not be delivered via Kubernetes `Secret` objects or committed to Git under [Constitution Principle V](../governance/CONSTITUTION.md).
2. **Missing Multi-Arch Proxy Images (`ErrImagePull`):** Custom Go services (`vault-db-proxy`, `vault-registry-proxy` at the time of Spec 005, and `platform-auth-gateway`) lacked an automated multi-arch CI pipeline (`linux/amd64` for local K3s and `linux/arm64` for Oracle Cloud ARM64 VMs), blocking downstream Flux layers.
3. **Manual Backup & Rotation Overhead:** Raft snapshots, PostgreSQL dumps, and credential/HMAC rotations required manual operator execution without automated retention pruning.

---

## Goals

- Enable `postgres-0`, `postgres-init-job`, `keycloak`, and `gateway` to retrieve scoped credentials automatically from OpenBao at pod startup into ephemeral in-memory `tmpfs` (`0400`) mounts with zero plaintext secrets on persistent disk, in env vars, or in Kubernetes `Secret` manifests.
- Automate multi-architecture (`linux/amd64`, `linux/arm64`) distroless container builds and GHCR digest publishing via GitHub Actions for in-house Go services.
- Achieve hands-off Flux GitOps convergence across all platform layers within 10 minutes of OpenBao unsealing, failing closed with exponential backoff when OpenBao is sealed or unreachable.
- Enforce Kubernetes `Restricted` Pod Security (non-root UIDs, `drop: ["ALL"]`, `readOnlyRootFilesystem: true`, no `hostPath`) across all secret-fetching initContainers, proxies, and backup CronJobs.
- Automate daily encrypted/compressed backups on dedicated local PVCs with 7-day retention pruning (`mtime +7`) and zero-downtime dual-key rotation.

---

## Non-Goals

- **Eliminating the Initial Manual Unseal Ceremony:** One-time manual initialization and unsealing of OpenBao (or Cloud KMS auto-unseal introduced later in [Spec 012](./spec012-gke-platform-migration.md)) is governed separately under [Spec 002](./spec002-internal-cluster-vault.md).
- **Offsite Cloud Object-Storage Backup Sync:** Syncing Raft or PostgreSQL snapshots to OCI/S3 buckets was explicitly deferred to avoid adding out-of-band cloud IAM credentials.
- **Persistent Mutating Webhook or Sidecar Injectors:** Long-running Vault Agent sidecars or cluster-wide mutating webhooks were excluded to preserve the $1/n$ memory budget.

---

## Key Decisions & Clarifications

### Clarification Session (2026-10-05)

- **Q: How should application pods authenticate to Vault to retrieve their credentials at startup?**
  **A:** Kubernetes ServiceAccount tokens validated by OpenBao via the Kubernetes `TokenReview` API (`auth/kubernetes`), executed by a short-lived `secret-fetcher` initContainer that exits before the main container starts.
- **Q: How should proxy container images (`vault-db-proxy` and `vault-registry-proxy`) be provisioned to unblock the proxy layer during post-vault automation?**
  **A:** Automated GitHub Actions CI workflow (`.github/workflows/build-images.yaml`) building multi-arch (`linux/amd64`, `linux/arm64`) distroless images and publishing to GHCR with immutable SHA256 digests.
- **Q: Where should automated daily backups of Vault and PostgreSQL be stored?**
  **A:** Dedicated local `PersistentVolumeClaim`s (`openbao-backup-pvc`, `postgres-backup-pvc`) with automated 7-day retention pruning (`find /backups -mtime +7 -delete`).

### Key Architectural Decisions

- **Post-Unseal Auth Configuration ([`infra/vault/`](../../infra/vault/), formerly `scripts/vault/vault-configure-k8s-auth.sh`):** Enables `auth/kubernetes`, configures the Kubernetes `TokenReview` endpoint, and binds each workload `ServiceAccount` (`postgres-server`, `postgres-init`, `keycloak`, `gateway`, `vault-db-proxy`, `vault-ai-proxy`, `vault-notify-proxy`, `openbao-backup`) to its least-privilege HCL policy under `deploy/platform/vault/policies/`, verified by [`tests/vault/test_vault_terraform.py`](../../tests/vault/test_vault_terraform.py).
- **Zero-Steady-State Memory Overhead for Secret Injection:** Because the `secret-fetcher` initContainer writes secrets to `emptyDir: { medium: Memory, sizeLimit: 1Mi }` and exits `0`, steady-state memory cost for Vault authentication is `0 MiB`.
- **Dual-Key Rotation Epochs:** `scripts/vault/vault-rotate.sh` rotates gateway HMAC signing keys and database role credentials without dropping active sessions or in-flight transactions by maintaining overlap/dual-verification windows.

---

## Technical Plan (Architecture)

### 1. Workload Secret Ingestion Contract (`auth/kubernetes` → `tmpfs`)

**Consumers:** PostgreSQL (`postgres-0`), database init job (`postgres-init-job`), Keycloak (`keycloak`), Go Auth Gateway (`gateway`)  
**Provider:** OpenBao (`http://openbao-service.vault.svc:8200`)  
**Auth Method:** `auth/kubernetes`

```mermaid
sequenceDiagram
    autonumber
    participant Pod as Workload Pod (InitContainer)
    participant K8s as Kubernetes API Server
    participant Vault as OpenBao Vault Engine
    participant Tmpfs as In-Memory tmpfs (/var/run/secrets/)

    Pod->>Vault: POST /v1/auth/kubernetes/login (jwt: <projected_sa_token>, role: <workload_role>)
    Vault->>K8s: TokenReview Request (verify SA token signature, expiration & identity)
    K8s-->>Vault: TokenReview Valid (namespace, serviceAccountName)
    Vault-->>Pod: Issue Short-Lived Vault Client Token (TTL: 5m)
    Pod->>Vault: GET /v1/kv/data/<secret_path> (Header: X-Vault-Token)
    Vault-->>Pod: Return Secret Payload
    Pod->>Tmpfs: Write secret file(s) with chmod 0400
    Pod-->>Pod: Exit 0 (Init Container Completed)
```

Every consuming pod conforms to the following declarative contract:

1. **ServiceAccount Token Projection:**
   ```yaml
   spec:
     serviceAccountName: <workload-sa>
     automountServiceAccountToken: true # Restricted to platform namespaces
   ```
2. **InitContainer Contract (`secret-fetcher`):**
   ```yaml
   initContainers:
     - name: secret-fetcher
       image: curlimages/curl:8.10.1 # Pinned, non-root
       securityContext:
         runAsNonRoot: true
         runAsUser: 999
         allowPrivilegeEscalation: false
         readOnlyRootFilesystem: true
         capabilities: { drop: ["ALL"] }
       command: ["/bin/sh", "-c"]
       args:
         - |
           set -euo pipefail
           SA_TOKEN=$(cat /var/run/secrets/kubernetes.io/serviceaccount/token)
           VAULT_TOKEN=$(curl -fsSL -X POST "${VAULT_ADDR}/v1/auth/kubernetes/login" \
             -d "{\"jwt\": \"${SA_TOKEN}\", \"role\": \"${VAULT_ROLE}\"}" | grep -o '"client_token":"[^"]*"' | cut -d'"' -f4)
           SECRET_VAL=$(curl -fsSL -H "X-Vault-Token: ${VAULT_TOKEN}" "${VAULT_ADDR}/v1/kv/data/${SECRET_PATH}" | grep -o "\"${SECRET_KEY}\":\"[^\"]*\"" | cut -d'"' -f4)
           echo -n "${SECRET_VAL}" > "${OUTPUT_FILE}"
           chmod 0400 "${OUTPUT_FILE}"
   ```
3. **In-Memory Volume Contract:**
   ```yaml
   volumes:
     - name: database-secrets
       emptyDir:
         medium: Memory
         sizeLimit: 1Mi
   ```

#### Concrete Workload Bindings

- **`deploy/platform/database/postgres-statefulset.yaml`:** `secret-fetcher` fetches `admin_password` (`0400`) into `database-secrets` `emptyDir` using policy `postgres-server.hcl` (`kv/data/database/postgres-admin`); main container consumes `POSTGRES_PASSWORD_FILE=/var/run/secrets/database/admin_password`.
- **`deploy/platform/database/postgres-init-job.yaml`:** `secret-fetcher` fetches `admin_password`, `keycloak_password`, `pn_password`, and `backup_password` (and subsequent project DB role credentials per [`CONTRACT_DATABASE.md`](../../contracts/CONTRACT_DATABASE.md)) into `database-secrets` `emptyDir` using `postgres-init.hcl` to idempotently provision tenant databases and roles.
- **`deploy/platform/identity/keycloak-deployment.yaml`:** `secret-fetcher` fetches `keycloak_db_password` into `keycloak-secrets` `emptyDir` using `keycloak-broker.hcl`.
- **`deploy/platform/identity/gateway-deployment.yaml`:** `secret-fetcher` fetches `hmac`, `client_secret`, and `session_revocation_secret` into `gateway-secrets` `emptyDir` using `gateway-transit.hcl`.

### 2. Multi-Architecture CI Image Publishing Contract

**CI Engine:** `.github/workflows/build-images.yaml`  
**Target Registry:** GitHub Container Registry (`ghcr.io/nacfson/*`)

- **Trigger Condition:** Push to `main` modifying `services/vault-proxies/**`, `gateway/**` (later expanded to also include `services/error-pipeline/**` and `services/wg-slot-agent/**`), or the workflow itself, plus manual `workflow_dispatch`.
- **Builder Specifications:**
  - **Platforms:** `linux/amd64`, `linux/arm64` (using QEMU + Docker Buildx).
  - **Base Images:** Minimal distroless non-root runtime (`gcr.io/distroless/static:nonroot`).
  - **Authentication:** Native `secrets.GITHUB_TOKEN` with `packages: write` and `contents: read`.
- **Tagging & Digest Contract:** Tags `latest` and `${{ github.sha }}`; manifest digest (`@sha256:...`) is emitted and logged for immutable pinning in deployment manifests per [Constitution Principle I](../governance/CONSTITUTION.md).
- **Spec 005 Image Scope vs. Current `main` Scope:**
  - Spec 005 originally defined `ghcr.io/nacfson/vault-db-proxy`, `ghcr.io/nacfson/vault-registry-proxy`, and `ghcr.io/nacfson/platform-auth-gateway`.
  - On current `main`, `vault-registry-proxy` has been retired and `.github/workflows/build-images.yaml` builds `vault-db-proxy`, `vault-ai-proxy`, `vault-notify-proxy`, `error-detector`, `ops-relay`, `logcheck`, `wg-slot-agent`, and `platform-auth-gateway`.

### 3. Data Model & Lifecycle

#### Entity 1: `WorkloadSecretBinding`

| Field | Type | Description | Constraints |
| :--- | :--- | :--- | :--- |
| `workloadName` | string | Name of the Deployment/StatefulSet | Unique per namespace |
| `namespace` | string | Target Kubernetes namespace | Platform namespaces (`identity`, `vault`, etc.) |
| `serviceAccount` | string | Bound Kubernetes ServiceAccount | Must match pod `serviceAccountName` |
| `vaultRole` | string | OpenBao Kubernetes auth role name | Configured in OpenBao `auth/kubernetes/role/` |
| `vaultPolicy` | string | ACL policy attached to the role | Defined in `deploy/platform/vault/policies/` |
| `secretPaths` | array[string] | Paths in OpenBao KV v2 to read | E.g., `kv/data/database/postgres-admin` |
| `targetVolume` | string | In-memory `tmpfs` mount point | `emptyDir: { medium: Memory }` |
| `filePermissions` | string | POSIX file mode for generated secrets | Strictly `0400` or `0600` |

#### Entity 2: `ContainerImageManifest`

| Field | Type | Description | Constraints |
| :--- | :--- | :--- | :--- |
| `serviceName` | string | Name of the in-house Go service | E.g., `vault-db-proxy`, `platform-auth-gateway` |
| `registry` | string | Target OCI registry | `ghcr.io/nacfson` |
| `supportedArchs` | array[string] | Multi-architecture targets | `linux/amd64`, `linux/arm64` |
| `tag` | string | Release tag and Git commit SHA | `latest`, `sha-<commit>` |
| `digest` | string | Immutable SHA256 digest | Required for production pinning (Principle I) |

#### Entity 3: `BackupScheduleRecord`

| Field | Type | Description | Constraints |
| :--- | :--- | :--- | :--- |
| `component` | string | Backed up stateful component | `openbao-raft`, `postgres-catalog` |
| `schedule` | string | Cron schedule expression | `0 0 * * *` (Daily at 00:00 UTC) |
| `targetPVC` | string | Bound PersistentVolumeClaim | `openbao-backup-pvc`, `postgres-backup-pvc` |
| `archiveFormat` | string | Output compression format | `.snap` (OpenBao Raft), `.sql.gz` (PostgreSQL) |
| `retentionDays` | integer | Days before automated pruning | Exactly 7 days (`mtime +7`) |

#### Workload Ingestion Lifecycle

```mermaid
stateDiagram-v2
    [*] --> PodScheduled: Deployment Triggered
    PodScheduled --> InitContainerRunning: Project ServiceAccount Token
    InitContainerRunning --> VaultAuthenticated: TokenReview API Verification
    VaultAuthenticated --> SecretsFetched: Read KV v2 Paths
    SecretsFetched --> WrittenToTmpfs: Write to /var/run/secrets/ (0400)
    WrittenToTmpfs --> InitContainerExit: Exit Code 0
    InitContainerExit --> MainContainerRunning: Main Container Starts with Credentials
    MainContainerRunning --> [*]: Normal Execution
```

### 4. Post-Unseal GitOps Cascade Order

Once `StatefulSet/vault/openbao` becomes healthy (`1/1 Running`), Flux Kustomizations reconcile in strict dependency order:

1. `vault` → `openbao-0` unsealed and ready.
2. `vault-proxies` → `vault-db-proxy` (and sibling Vault proxies) reconciled from GHCR digests.
3. `database` → `postgres-0` boots via `secret-fetcher`, unblocking `postgres-init-job`.
4. `identity` → `keycloak` and `gateway` ingest secrets and start serving.
5. `ingress` & tenant projects → edge routes and project workloads converge.

---

## Alternatives Considered

### 1. Workload Credential Delivery Mechanism

- **Vault Agent Mutating Webhook Injector:** Runs a cluster-wide daemon mutating pod specs on admission. **Rejected:** Violates the minimal resource footprint and $1/n$ budget, and adds complex webhook failure modes on constrained nodes.
- **Static Secret Sync Controller (External Secrets Operator):** Syncs Vault secrets into Kubernetes `v1/Secret` objects. **Rejected:** Violates [Constitution Principle V](../governance/CONSTITUTION.md) (backend credentials must never be delivered through Kubernetes `Secret` objects).
- **Selected — Native InitContainer via Vault `auth/kubernetes`:** Zero steady-state sidecar memory overhead, `0400` in-memory `tmpfs` only, full Restricted PSA compliance.

### 2. Multi-Architecture Container Image Delivery

- **Manual Host Node Build / `ctr image import`:** Building tarballs locally and importing over SSH. **Rejected:** Breaks declarative GitOps, fails on node replacement, and violates Constitution Principle I.
- **Selected — GitHub Actions Multi-Arch CI Pipeline (`build-images.yaml`):** Cross-compiles Go binaries for `linux/amd64` and `linux/arm64` via QEMU + Docker Buildx, publishing immutable SHA digests to GHCR.

### 3. Backup Storage & Retention

- **Offsite Cloud Object Storage (OCI/S3 Sync):** Syncing snapshots to external buckets. **Deferred:** Requires configuring out-of-band cloud credentials and IAM policies outside OpenBao.
- **Selected — Dedicated Local PVC Storage with 7-Day Pruning:** Uses `openbao-backup-pvc` and `postgres-backup-pvc` with `find /backups -mtime +7 -delete` inside non-root CronJobs.

---

## Non-Functional Requirements

- **Security & Restricted PSA:**
  - All `secret-fetcher` initContainers, Vault proxies, and backup CronJobs enforce `runAsNonRoot: true`, `allowPrivilegeEscalation: false`, `readOnlyRootFilesystem: true`, and `capabilities: { drop: ["ALL"] }`, with zero `hostPath` mounts or Kubernetes `Secret` objects for backend credentials.
  - Unauthorized Vault queries fail closed with audit logging and zero credential disclosure; sealed/unreachable Vault causes dependent pods to fail closed with exponential backoff and auto-recover once unsealed.
- **Performance & Resource Budgets:**
  - Ephemeral `secret-fetcher` initContainers allocate minimal startup bounds (`25m` CPU, `32Mi` RAM) and consume `0 MiB` steady-state RAM after exit.
  - Downstream Flux layers converge within 10 minutes of OpenBao unseal; restarted pods recover within 3 minutes while OpenBao remains unsealed.
- **Rollout & Lifecycle Hygiene:**
  - `openbao-daily-snapshot` (`deploy/platform/vault/backup-cronjob.yaml`) and `postgres-daily-backup` (`deploy/platform/database/backup-cronjob.yaml`) prune archives older than 7 days (`mtime +7`).
  - `scripts/vault/vault-rotate.sh` supports zero-downtime dual-key HMAC and database role rotation.

---

## Implementation & Verification Reference

- **CI Workflow & Dockerfiles:**
  - [`.github/workflows/build-images.yaml`](../../.github/workflows/build-images.yaml)
  - [`services/vault-proxies/Dockerfile.db-proxy`](../../services/vault-proxies/Dockerfile.db-proxy), [`services/vault-proxies/Dockerfile.ai-proxy`](../../services/vault-proxies/Dockerfile.ai-proxy), [`services/vault-proxies/Dockerfile.notify-proxy`](../../services/vault-proxies/Dockerfile.notify-proxy)
- **Vault Auth, Policies & Scripts:**
  - [`infra/vault/`](../../infra/vault/) (replaces retired `scripts/vault/vault-configure-k8s-auth.sh`)
  - [`scripts/vault/vault-rotate.sh`](../../scripts/vault/vault-rotate.sh)
  - [`deploy/platform/vault/policies/postgres-server.hcl`](../../deploy/platform/vault/policies/postgres-server.hcl), [`postgres-init.hcl`](../../deploy/platform/vault/policies/postgres-init.hcl), [`keycloak-broker.hcl`](../../deploy/platform/vault/policies/keycloak-broker.hcl), [`gateway-transit.hcl`](../../deploy/platform/vault/policies/gateway-transit.hcl), [`raft-snapshot.hcl`](../../deploy/platform/vault/policies/raft-snapshot.hcl)
  - [`deploy/platform/vault/service-accounts.yaml`](../../deploy/platform/vault/service-accounts.yaml), [`deploy/platform/vault/backup-cronjob.yaml`](../../deploy/platform/vault/backup-cronjob.yaml)
- **Workload & Proxy Manifests:**
  - [`deploy/platform/database/postgres-statefulset.yaml`](../../deploy/platform/database/postgres-statefulset.yaml), [`postgres-init-job.yaml`](../../deploy/platform/database/postgres-init-job.yaml), [`backup-cronjob.yaml`](../../deploy/platform/database/backup-cronjob.yaml), [`service-accounts.yaml`](../../deploy/platform/database/service-accounts.yaml)
  - [`deploy/platform/identity/keycloak-deployment.yaml`](../../deploy/platform/identity/keycloak-deployment.yaml), [`gateway-deployment.yaml`](../../deploy/platform/identity/gateway-deployment.yaml), [`service-accounts.yaml`](../../deploy/platform/identity/service-accounts.yaml)
  - [`deploy/platform/vault-proxies/db-proxy.yaml`](../../deploy/platform/vault-proxies/db-proxy.yaml)
- **Related Contracts & Verification Suites:**
  - [`contracts/CONTRACT_DATABASE.md`](../../contracts/CONTRACT_DATABASE.md)
  - [`docs/spec002-vault-guide.md`](../explanation/spec002-vault-guide.md)
  - [`scripts/verify/verify-platform.sh`](../../scripts/verify/verify-platform.sh), [`scripts/verify/verify-backup.sh`](../../scripts/verify/verify-backup.sh), [`scripts/verify/verify-identity.sh`](../../scripts/verify/verify-identity.sh)
  - [`tests/vault/test_vault_configure_k8s_auth.py`](../../tests/vault/test_vault_configure_k8s_auth.py), [`tests/vault/test_rotation_drill.sh`](../../tests/vault/test_rotation_drill.sh), [`tests/vault/test_db_provisioning_backup.sh`](../../tests/vault/test_db_provisioning_backup.sh)

---

*Consolidated from legacy Spec-Kit `specs/005-post-vault-automation/` into EGM format.*
