# nacfson_pipeline: Personal Project Platform

[![Constitution](https://img.shields.io/badge/governance-constitution%20v3.1.0-blue.svg)](CONSTITUTION.md)
[![Specs](https://img.shields.io/badge/specs-001--015-success.svg)](docs/designs/SITEMAP.md)
[![Security Profile](https://img.shields.io/badge/pod--security-restricted-green.svg)](CONSTITUTION.md)
[![Secrets Model](https://img.shields.io/badge/secrets-zero--plaintext%20vault-critical.svg)](docs/designs/spec002-internal-cluster-vault.md)

A multi-tenant Kubernetes platform for running personal projects on modest compute resources (zonal GKE Standard in `nacfson-pipeline` / `asia-northeast3-a` as the primary production target, with lockstep local Linux K3s in `local-k3s` and transitional `vps-k3s`). 

The platform guarantees **shared Google-backed Single Sign-On (SSO)**, **strict workload isolation via Kubernetes Restricted Pod Security Standards**, **deterministic 1/n QoS resource budgeting**, **persistent tenant-isolated PostgreSQL**, and a **zero-plaintext self-hosted internal cluster Vault**.

---

## 1. Documentation Architecture & Markdown Structure

To maintain consistency across human engineers and AI coding agents, this repository enforces a **4-tier Markdown Documentation Architecture** based on the Diátaxis framework and Spec-Driven Engineering:

```
nacfson_pipeline/
├── README.md                                    # Tier 2: Master System Portal & Index
├── SPEC.md                                      # Tier 2: Initial Platform Specification Baseline
├── TROUBLESHOOTING.md                           # Tier 4: Incident Runbook (CPU budget, OpenBao, GHCR pulls, OAuth callback)
├── CONSTITUTION.md                              # Tier 1: Authoritative Invariants & Governance Rules
│
├── contracts/                                   # Tier 2: Canonical Preflight-Enforced Contracts (CONTRACT_*.md)
│
└── docs/                                        # Tiers 3 & 4: EGM Designs, Operations & Visual Guides
    ├── designs/                                 #   ├── Tier 3: EGM Feature Specifications (SITEMAP + spec001..spec015)
    ├── platform-architecture.html               #   ├── Canonical Interactive Architecture Handbook (Hook-Synced)
    ├── operations-runbook.md                    #   ├── Production deployment sequence & incident triage
    ├── spec002-vault-guide.md                   #   ├── Internal Cluster Vault concepts & rotation lifecycle
    ├── bootstrap-scope.md                       #   ├── Ansible VM bootstrap prerequisites and boundaries
    └── ghcr-token-lifecycle.html                #   └── Interactive visual diagram of GHCR token lifecycle
```

### Documentation Tiers & Governing Rules

| Tier | Category | Scope & Purpose | Precedence & Rules |
| :--- | :--- | :--- | :--- |
| **Tier 1** | **Constitution & Invariants** | Immutable architectural laws, security boundaries, and QoS invariants. | **Supreme Authority**: Any manifest, spec, or code change that contradicts [`CONSTITUTION.md`](CONSTITUTION.md) MUST fail review. |
| **Tier 2** | **System Architecture & Navigation** | Global mental model, canonical contracts, and master index. | High-level system orientation ([`README.md`](README.md), [`INDEX.md`](INDEX.md), [`ARCHITECTURE.md`](ARCHITECTURE.md), [`contracts/README.md`](contracts/README.md), and [`SPEC.md`](SPEC.md)). |
| **Tier 3** | **Design Specifications (`docs/designs/`)** | EGM single-file feature specifications (`specNNN-*.md` & `SITEMAP.md`). | Formal architecture specs: goals, CUJs, contracts, alternatives considered, and implementation references. |
| **Tier 4** | **Operations & Runbooks (`docs/`)** | Day-2 operations, disaster recovery drills, and procedural runbooks. | Practical guidance for human operators executing deployment scripts and incident triage. |

---

## 2. Constitutional Invariants & Non-Negotiable Constraints

All platform components and project workloads strictly adhere to the 7 principles ratified in [`CONSTITUTION.md`](CONSTITUTION.md):

* **[Principle I: Declarative Phased GitOps](CONSTITUTION.md)**: Git is the single source of truth. Continuous reconciliation via 15-layer Flux GitOps controllers with automated drift detection and correction. Images MUST use immutable `@sha256:...` digests (projects) or pinned exact version tags (infrastructure).
* **[Principle II: Workload Isolation & Restricted Pod Security](CONSTITUTION.md)**: Project namespaces MUST enforce the Kubernetes `Restricted` Pod Security profile (audit/warn modes strictly prohibited). Containers run non-root, drop all capabilities (allowing at most `NET_BIND_SERVICE`), and use dedicated platform ServiceAccounts with auto-token-mount disabled. Project services are `ClusterIP` only.
* **[Principle III: Defense-in-Depth Identity & Standard-Library Gateway](CONSTITUTION.md)**: Ingress exposes only public browser-facing login/callback routes and current-session revocation. Keycloak admin, metrics (port 9000), and internal JWKS are strictly private. The Authentication Gateway is written in pure standard-library Go with **zero runtime third-party dependencies** and fails closed (HTTP 503).
* **[Principle IV: Bounded 1/n Resource Budgeting](CONSTITUTION.md)**: Containers MUST enforce strict `requests == limits`. Compute is sliced equally across projects ($1/n$). Candidate deployments exceeding budgets or lowering existing memory limits during the interim freeze are rejected by the platform-preflight CI gate ([`scripts/ci/platform-preflight.py`](scripts/ci/platform-preflight.py)).
* **[Principle V: Zero Plaintext Secrets & Centralized Cluster Vault](CONSTITUTION.md)**: Plaintext secrets are NEVER committed to Git, embedded in Helm/Kustomize, or delivered to application pods via Kubernetes Secrets or volume mounts (with the sole constitutional exception of platform-owned edge TLS Secrets in `platform` and ACME account keys in `cert-manager`). Applications invoke authorized operations via internal Vault Proxies (`ai-proxy`, `db-proxy`, `notify-proxy`), receiving sanitized results without ever holding backend credentials. Spec 012 retired `registry-proxy` in favor of anonymous `@sha256`-pinned pulls from public GAR and GHCR.
* **[Principle VI: Environmental Portability](CONSTITUTION.md)**: Zero application code changes across single-VPS K3s, local Linux K3s, AWS EKS, and GCP GKE.
* **[Principle VII: Distinct Lifecycle Signals for Dependent Project Workloads](CONSTITUTION.md)**: Dependent project workloads separate `startupProbe` (initial cluster dependency hop), `readinessProbe` (continuous cluster hop / disconnect signal), and `livenessProbe` (process-local only), declare `restartPolicy: Always`, and include `PUBLIC_APP_URL` in backend `ALLOWED_ORIGINS`.

---

## 3. System Architecture & Topology

The platform coordinates ingress traffic, identity negotiation, credential isolation, and persistent storage across a two-node zonal GKE Standard cluster (`ondemand-core` `e2-standard-2` + `spot-controllers` `e2-small`, with `local-k3s` for local verification):

```mermaid
flowchart TD
    User["🌐 User Browser"]
    Ingress["Traefik v3.3.4 Ingress Controller (:80/:443)<br/>[GKE L4 Pass-Through LB · gke-ingress-ip]"]
    Gateway["Go Auth Gateway (Standard Library)<br/>[/oauth/start, /oauth/callback, /auth/logout]"]
    Keycloak["Keycloak IdP (24.0.5 · Google Broker)"]
    Google["Google OAuth2"]
    Workload["Project Workload (e.g., 'pn')<br/>[Restricted Pod Security Standard]"]
    
    subgraph ZeroPlaintextBoundary["Internal Cluster Vault Boundary (Zero-Plaintext)"]
        Vault["OpenBao 2.0.0 Cluster Vault<br/>(KV v2, Transit, gcpckms Auto-Unseal)"]
        DBProxy["Database Proxy (services/vault-proxies)"]
        AIProxy["AI Proxy (services/vault-proxies)"]
        NotifyProxy["Notify Proxy (services/vault-proxies)"]
    end
    
    Postgres[("PostgreSQL StatefulSet<br/>[Dedicated DBs & Restricted Roles]")]
    GAR["Public GAR / GHCR (@sha256 Multi-Arch)"]
    FB["Fluent Bit DaemonSet (4.2.8)<br/>[proj-* logs, /var/lib/fluent-bit-state]"]
    OCIKafka["OCI WireGuard Kafka (GKE)<br/>/ VictoriaLogs (local-k3s)"]

    User -->|"HTTPS (*.nacfson.cloud)"| Ingress
    Ingress -->|"Public Auth Allowlist Only"| Gateway
    Gateway <-->|"OIDC Verification"| Keycloak
    Keycloak <-->|"Brokered Auth"| Google
    Ingress -->|"Project Door (/ and /api/*)"| Workload
    Workload -.->|"Session Confirmation (:8080)"| Gateway

    Workload -->|"Proxied SQL Query (No DB Creds)"| DBProxy
    DBProxy <-->|"Credentials Confined in Memory"| Vault
    DBProxy -->|"Authenticated Connection"| Postgres

    Workload -->|"AI Quota Request"| AIProxy
    AIProxy <-->|"RAM Key Hydration"| Vault

    GKENode["Node Kubelet"] -->|"Anonymous @sha256 Pull"| GAR
    Workload -->|"stdout/stderr"| FB
    FB -->|"Ship Structured Logs"| OCIKafka

    classDef secure fill:#e8f5e9,stroke:#2e7d32,stroke-width:2px;
    classDef boundary fill:#f3e5f5,stroke:#7b1fa2,stroke-width:2px;
    class ZeroPlaintextBoundary boundary;
    class Gateway,Workload secure;
```

### 3.1 Domain-Based Project Naming & Identity Rule

All hosted projects and authentication handoffs MUST derive project names, return hosts, and OAuth/JWT audiences deterministically from the **configured public domain under the platform's main domain** (`nacfson.cloud` in `gke` and `vps-k3s`, `example.com` in `local-k3s`), and **NEVER** from internal Kubernetes service hostnames (`pn-backend`, `pn-backend.proj-pn.svc:8080`, or `gateway.identity.svc:8080`):

| Identifier | Naming Rule | Production (`gke`) Example | Local (`local-k3s`) Example |
| :--- | :--- | :--- | :--- |
| **Main Platform Domain** | `<main-domain>` | `nacfson.cloud` | `example.com` |
| **Central Auth Domain** | `auth.<main-domain>` | `auth.nacfson.cloud` | `auth.example.com` |
| **Canonical Issuer (`iss`)** | `https://auth.<main-domain>/realms/platform` | `https://auth.nacfson.cloud/realms/platform` | `https://auth.example.com/realms/platform` |
| **Project Public Host** | `<project-slug>.<main-domain>` | `pn.nacfson.cloud` | `pn.example.com` |
| **Project Origin (`PUBLIC_APP_URL`)** | `https://<project-slug>.<main-domain>` | `https://pn.nacfson.cloud` | `https://pn.example.com` |
| **Gateway Host Header (`X-Forwarded-Host`)** | Must equal the hostname of `PUBLIC_APP_URL` (`<project-slug>.<main-domain>`) | `pn.nacfson.cloud` | `pn.example.com` |
| **Project Audience (`aud` / `X-Project-Audience`)** | `project-<project-slug>` (first label of `<project-slug>.<main-domain>`) | `project-pn` | `project-pn` |

> **Non-Negotiable Rule**: Project backends calling `http://gateway.identity.svc:8080/auth/exchange` or `http://gateway.identity.svc:8080/auth` MUST resolve their effective host from their configured `PUBLIC_APP_URL` (`<project-slug>.<main-domain>`) rather than raw `r.Host` headers. Using an internal service name (such as `pn-backend`) produces `project-pn-backend` instead of `project-pn` and causes session confirmation to fail. See [`TROUBLESHOOTING.md`](TROUBLESHOOTING.md) §10 for full details.

### 3.2 GKE Infrastructure as Code (Terraform, Spec 015)

The Google Cloud resources that `clusters/gke/` runs on are defined with Terraform in [`infra/gcp/`](infra/gcp/). There are three folders ("roots"), applied in order from Cloud Shell. CI only checks them; it holds no Google credentials and never applies anything. Step-by-step guide: [`docs/runbooks/gke-terraform.md`](docs/runbooks/gke-terraform.md).

**How the code is organized and applied:**

```mermaid
flowchart LR
    SV["infra/gcp/shared-values.json<br/>(names, region, CIDRs, pools)"]

    subgraph Roots["infra/gcp/ — applied in this order"]
        direction TB
        B["① bootstrap/<br/>state bucket<br/>(local state, never committed)"]
        P["② project/<br/>Google APIs + $80 budget"]
        G["③ gke/<br/>network, cluster, pools,<br/>address, KMS, registry"]
        B --> P --> G
    end

    Bucket[("GCS bucket<br/>nacfson-pipeline-tfstate<br/>(versioned)")]
    Op["Operator in Cloud Shell<br/>plan -out → read → apply"]
    CI["CI job terraform-validate<br/>fmt · validate · no credentials"]
    Check["scripts/ci/check-gcp-shared-values.py<br/>(11 offline checks)"]
    Repo["clusters/gke/ · deploy/platform/<br/>deploy/gcp/"]

    SV --> B & P & G
    B -->|"creates"| Bucket
    P -. "state: prefix project" .-> Bucket
    G -. "state: prefix gke" .-> Bucket
    Op -->|"runs"| Roots
    CI -->|"checks"| Roots
    Check -->|"compares"| SV
    Check -->|"with"| Repo
```

**What `gke/` creates, and who owns each part:**

```mermaid
flowchart TB
    Internet["🌐 Visitors"]

    subgraph TF["Created by Terraform (infra/gcp/gke)"]
        Addr["Reserved address<br/>gke-ingress-ip"]
        FW["Firewall rule nacfson-gke-allow-web<br/>TCP 80/443 → that address only"]
        subgraph VPC["VPC nacfson-gke · subnet with Private Google Access"]
            subgraph Cluster["GKE cluster nacfson-gke (zonal, asia-northeast3-a)"]
                OD["Pool ondemand-core<br/>1 × e2-standard-2"]
                SP["Pool spot-controllers<br/>1 × e2-small Spot (tainted)"]
            end
        end
        NodeSA["Service account gke-nodes"]
        KMS["KMS key nacfson-vault / openbao-unseal"]
        GSA["Service account openbao-kms"]
        GAR["Artifact Registry nacfson-public<br/>(public read)"]
    end

    subgraph FL["Created by Flux from Git (clusters/gke)"]
        Svc["Service platform/traefik<br/>type LoadBalancer"]
        Traefik["Traefik (TLS) → projects"]
        Bao["OpenBao (vault/openbao)"]
    end

    LB["L4 pass-through load balancer<br/>(built by GKE from the Service)"]

    Internet -->|"80/443"| LB
    FW -. "lets in" .-> LB
    LB -->|"uses"| Addr
    Svc -->|"GKE builds"| LB
    LB --> Traefik
    Traefik -. "runs on" .-> OD
    OD & SP -. "run as" .-> NodeSA
    Bao -->|"Workload Identity"| GSA
    GSA -->|"encrypt / decrypt"| KMS

    classDef tf fill:#e3f2fd,stroke:#1565c0,stroke-width:2px;
    classDef flux fill:#e8f5e9,stroke:#2e7d32,stroke-width:2px;
    classDef gke fill:#fff3e0,stroke:#ef6c00,stroke-width:2px;
    class TF tf;
    class FL flux;
    class LB gke;
```

Terraform stops at an empty cluster. Flux creates everything inside it, and the Spec 012 restore (run from the control center) brings the data over. Terraform also owns the only internet firewall opening (TCP 80/443 to the reserved address); GKE's automatic load balancer firewall rule is turned off, so every opening is reviewed in Git. The cluster, KMS key, registry and state bucket are protected against deletion; the address and firewall rule are not, so a rehearsal can be removed without leaving charges.

### 3.3 Planned Observability & Private UI Access Direction (Spec 014)

Beyond the Spec 013 OCI Kafka cluster, the planned observability layer ([`docs/designs/spec014-observability-and-ai-proxy.md`](docs/designs/spec014-observability-and-ai-proxy.md)) keeps one self-hosted, vendor-neutral OSS architecture focused on error detection and incident triage:
- **Kafka as Source of Truth & Loki as Observation Store:** OCI Kafka retains 7 days of durable logs; Vector on OCI `A1-2` routes Kafka streams into single-binary Grafana Loki (fixed `10 GiB` loopback local filesystem, 14-day default retention, native mTLS on `:3100`, no OCI Object Storage); Grafana on OCI `A1-1` queries `A1-2` Loki over VCN mTLS for both logs and low-cardinality `ops.platform.metrics`.
- **Direct Kafka Error Detection & Vault-Backed Discord Relay (`alerts.errors`):** `error-detector` on OCI `A1-2` consumes `logs.proj.valid` and `logs.proj.quarantine` directly from local OCI Kafka `:9092` (catching delayed logs, raw non-JSON crashes, and quarantine lines), caches signatures (ignoring timestamp) in bounded RAM for 10 minutes, and publishes redacted alert envelopes to Kafka `alerts.errors` (`64 MiB` retention). GKE `ops-relay` (on `ondemand-core`) consumes `alerts.errors` over its existing `wg0:9092` link and posts through GKE OpenBao `vault-notify-proxy` (zero Discord webhooks on OCI; zero GKE-to-OCI Loki polling).
- **Private Grafana Access (Raw WireGuard First, Revisable):** Spec 014 uses the **raw WireGuard protocol** directly (avoiding third-party SaaS VPN dependencies, with `nftables` restricting operator peer IPs `10.201.1.0/28` to Grafana `:3000` on `A1-1` and `$0` GCP outbound egress) with local admin password mounted read-only via `GF_SECURITY_ADMIN_PASSWORD__FILE` (`/etc/grafana/admin-password`, `0400`). If static per-device WireGuard key management becomes an operational bottleneck (>3 devices or mobile clients), it will migrate to OCI Bastion + Keycloak PKCE OIDC.

---

## 4. Master Specification & Contract Index

All features follow the Elephant-Goldfish Model (EGM) design workflow. See [`docs/designs/SITEMAP.md`](docs/designs/SITEMAP.md) for the full `001`–`015` catalog and [`contracts/README.md`](contracts/README.md) for the consolidated preflight-enforced contracts (`CONTRACT_*.md`). Core baseline phases:

### Phase 0: Infrastructure & Host Provisioning
* **Design Specification**: [`docs/designs/spec003-minimal-vm-bootstrap.md`](docs/designs/spec003-minimal-vm-bootstrap.md) — Ansible playbook specification for VM preparation and K3s installation.
* **Scope Guide**: [`docs/bootstrap-scope.md`](docs/bootstrap-scope.md)

### Phase 1: Core Platform & Workload Sandboxing
* **Design Specification**: [`docs/designs/spec001-project-platform.md`](docs/designs/spec001-project-platform.md) — Traefik ingress, ForwardAuth gateway, session revocation, Restricted PSS, and 1/n resource budgets.
* **Live Contracts & Runbook**: [`contracts/CONTRACT_AUTH_DOOR.md`](contracts/CONTRACT_AUTH_DOOR.md) | [`contracts/CONTRACT_ISOLATION_BUDGET.md`](contracts/CONTRACT_ISOLATION_BUDGET.md) | [`docs/operations-runbook.md`](docs/operations-runbook.md)

### Phase 2: Zero-Plaintext Internal Cluster Vault
* **Design Specification**: [`docs/designs/spec002-internal-cluster-vault.md`](docs/designs/spec002-internal-cluster-vault.md) — Database proxy, database provisioning/backup, Google OAuth broker, Transit signing, and historical `registry-proxy` (retired in Spec 012).
* **Live Contract, Guide & Visualizer**: [`contracts/CONTRACT_DATABASE.md`](contracts/CONTRACT_DATABASE.md) | [`docs/spec002-vault-guide.md`](docs/spec002-vault-guide.md) | [`docs/ghcr-token-lifecycle.html`](docs/ghcr-token-lifecycle.html)

---

## 5. End-to-End Traceability Matrix

The table below maps constitutional requirements to contracts, code modules, and automated verification suites:

| Capability | Governing Spec / Contract | Implementation Path | Verification Harness | Constitutional Anchor |
| :--- | :--- | :--- | :--- | :--- |
| **Host K3s Bootstrap** | [`docs/designs/spec003-minimal-vm-bootstrap.md`](docs/designs/spec003-minimal-vm-bootstrap.md) | [`bootstrap/`](bootstrap/) | [`bootstrap/tasks/verify.yml`](bootstrap/tasks/verify.yml) | [Principle VI](CONSTITUTION.md) |
| **Authentication ForwardAuth** | [`contracts/CONTRACT_AUTH_DOOR.md`](contracts/CONTRACT_AUTH_DOOR.md) | [`gateway/`](gateway/) | [`gateway/tests/contract_test.go`](gateway/tests/contract_test.go) | [Principle III](CONSTITUTION.md) |
| **Online Session Revocation** | [`docs/designs/spec001-project-platform.md`](docs/designs/spec001-project-platform.md) | [`gateway/internal/auth/`](gateway/internal/auth/) | [`scripts/verify/verify-revocation.sh`](scripts/verify/verify-revocation.sh) | [Principle III](CONSTITUTION.md) |
| **Restricted Workload Sandboxing** | [`contracts/CONTRACT_ISOLATION_BUDGET.md`](contracts/CONTRACT_ISOLATION_BUDGET.md) | [`deploy/platform/governance/`](deploy/platform/governance/) | [`scripts/verify/verify-isolation.sh`](scripts/verify/verify-isolation.sh) | [Principle II](CONSTITUTION.md) |
| **1/n Resource Budget Gating** | [`docs/designs/spec004-flux-gitops-reconciliation.md`](docs/designs/spec004-flux-gitops-reconciliation.md) | [`clusters/`](clusters/) | [`scripts/ci/platform-preflight.py`](scripts/ci/platform-preflight.py) | [Principle IV](CONSTITUTION.md) |
| **Zero-Plaintext DB Proxy** | [`contracts/CONTRACT_DATABASE.md`](contracts/CONTRACT_DATABASE.md) | [`services/vault-proxies/`](services/vault-proxies/) | [`tests/vault/test_db_proxy.sh`](tests/vault/test_db_proxy.sh) | [Principle V](CONSTITUTION.md) |
| **GKE Infrastructure & L4 Edge** | [`docs/designs/spec015-gke-terraform-infra.md`](docs/designs/spec015-gke-terraform-infra.md) | [`infra/gcp/`](infra/gcp/), [`deploy/platform/traefik/`](deploy/platform/traefik/) | [`scripts/ci/check-gcp-shared-values.py`](scripts/ci/check-gcp-shared-values.py) | [Principle VI](CONSTITUTION.md) |
| **Public GAR Multi-Arch Delivery** | [`docs/designs/spec012-gke-platform-migration.md`](docs/designs/spec012-gke-platform-migration.md) | [`deploy/gcp/cloudbuild.yaml`](deploy/gcp/cloudbuild.yaml) | [`scripts/ci/platform-preflight.py`](scripts/ci/platform-preflight.py) | [Principle I & V](CONSTITUTION.md) |
| **Zero-Downtime Credential Rotation** | [`docs/designs/spec002-internal-cluster-vault.md`](docs/designs/spec002-internal-cluster-vault.md) | [`scripts/vault/vault-rotate.sh`](scripts/vault/vault-rotate.sh) | [`tests/vault/test_rotation_drill.sh`](tests/vault/test_rotation_drill.sh) | [Principle V](CONSTITUTION.md) |
| **Disaster Recovery & Backup Restore** | [`contracts/CONTRACT_DATABASE.md`](contracts/CONTRACT_DATABASE.md) | [`scripts/verify/verify-backup.sh`](scripts/verify/verify-backup.sh) | [`tests/vault/test_disaster_recovery.sh`](tests/vault/test_disaster_recovery.sh) | [Quality Gates](CONSTITUTION.md) |

---

## 6. Repository Layout

```text
.
├── .agents/                   # Specialized agent skills (incl. nacfson-elephant), review prompts & hooks
├── .github/workflows/         # CI, GitOps, lint, secret-scan & review workflows
├── CONSTITUTION.md            # Supreme invariants, principles I–VII & amendments
├── agy_plan/                  # Generated HTML implementation plans
├── bootstrap/                 # Ansible automation for local Linux K3s VM and Flux reconciler
├── clusters/                  # Flux GitOps entrypoints and layer declarations (gke, local-k3s, vps-k3s)
├── config/                    # Image-pin source mappings and review risk policy
├── contracts/                 # Canonical preflight-enforced contracts (CONTRACT_*.md)
├── deploy/                    # Base platform, GCP CI, and project workload manifests
│   ├── gcp/                   #   ├── Google Cloud Build multi-arch pipeline & GAR cleanup policy
│   ├── platform/              #   ├── cert-manager, cni, database, governance, identity, ingress, observability, tls, traefik, vault, vault-proxies
│   └── projects/              #   └── tenant projects (pn, health, blog)
├── docs/                      # EGM designs (`designs/`), runbooks, conceptual guides & HTML architecture handbook
│   └── designs/               #   └── EGM feature specifications (`SITEMAP.md` + `spec001`..`spec015`)
├── gateway/                   # Go standard-library authentication gateway service
├── infra/gcp/                 # Terraform for the GKE environment (bootstrap, project, gke roots; Spec 015)
├── services/                  # Cluster auxiliary services
│   └── vault-proxies/         #   └── Zero-plaintext ai-proxy, db-proxy & notify-proxy
├── scripts/                   # Operator release, rotation, observability, and validation scripts
└── tests/                     # Preflight, observability, skills, review-cycle, hooks & vault test suites
```

---

## 7. Operational Quickstart

Follow this deployment progression when provisioning the GKE environment or a local K3s verification cluster:

### Step 1: Provision GKE Infrastructure via Terraform (Spec 015) or Local K3s via Ansible (Spec 003)
On GKE, apply the three Terraform roots in order (`bootstrap/` -> `project/` -> `gke/`) from Cloud Shell or your own PC, following [`docs/runbooks/gke-deploy.md`](docs/runbooks/gke-deploy.md) (short) or [`docs/runbooks/gke-terraform.md`](docs/runbooks/gke-terraform.md) (full). Then install FluxCD from the manifests in Git. No GitHub token is needed: the repository is public and Flux reads it over HTTPS with no credential. Do not use `flux bootstrap github`, which stores a repository key in the cluster and pushes to `main` (Principle I):
```bash
kubectl apply --server-side -f clusters/gke/flux-system/gotk-components.yaml
kubectl wait --for=condition=Established crd --all --timeout=120s
kubectl apply --server-side -k clusters/gke/flux-system
```

For local Linux K3s verification (`local-k3s`), run the Ansible bootstrap playbook:
```bash
ansible-playbook -i "<target-ip>," bootstrap/bootstrap.yml \
  -e ansible_user="ubuntu" \
  -e k3s_version="v1.35.9+k3s1" \
  -e gitops_environment="local-k3s"
```

### Step 2: Automated GitOps Reconciliation & OpenBao Initialization (Spec 004, 002 & 012)
Flux reconciles platform layers continuously. On GKE, `openbao-0` auto-unseals via Cloud KMS (`gcpckms`) Workload Identity, and the Spec 012 cutover bundle restores databases, OpenBao secrets, and TLS certificates from the control center:
```bash
# 1. Inspect Flux reconciliation layers
flux get kustomizations -A

# 2. On local-k3s, initialize/unseal OpenBao and reconcile policies
./scripts/vault/vault-init.sh
./scripts/vault/vault-seed-inventory.sh
./scripts/vault/vault-reconcile.sh
```

### Step 3: Execute Verification Drills
Run the end-to-end acceptance tests to ensure compliance with the Constitution:
```bash
# Verify Restricted Pod Security & NetworkPolicy isolation
./scripts/verify/verify-isolation.sh

# Verify online session revocation
./scripts/verify/verify-revocation.sh

# Execute zero-downtime secret rotation drills
./tests/vault/test_rotation_drill.sh

# Run full Vault integration matrix
./tests/vault/test_matrix_verification.sh
```
