# nacfson_pipeline Documentation & Repository Index

This file is the master navigation index for **`nacfson_pipeline`**. For AI agent workflow rules and task-based routing, start at [`AGENTS.md`](AGENTS.md).

---

## 1. Documentation Tiers & Precedence

| Tier | Document(s) | Role & Authority |
| :--- | :--- | :--- |
| **Tier 1: Supreme Governance** | [`.specify/memory/constitution.md`](.specify/memory/constitution.md) | **Supreme Authority (v3.1.0)**. Non-negotiable security, isolation, GitOps, TLS, probe, node-local collector recovery, `gcpckms` unseal, OCI Kafka/observability exceptions, and $1/n$ resource invariants. Any conflicting manifest or code change MUST fail review. |
| **Tier 2: Canonical Contracts & System Portals** | [`contracts/README.md`](contracts/README.md) (`CONTRACT_*.md`), [`AGENTS.md`](AGENTS.md), [`CLAUDE.md`](CLAUDE.md), [`REVIEW.md`](REVIEW.md), [`INDEX.md`](INDEX.md), [`ARCHITECTURE.md`](ARCHITECTURE.md), [`DEPENDENCIES.md`](DEPENDENCIES.md), [`README.md`](README.md), [`SPEC.md`](SPEC.md) | Canonical consolidated contracts ([`CONTRACT_DATABASE.md`](contracts/CONTRACT_DATABASE.md), [`CONTRACT_PROBES_READINESS.md`](contracts/CONTRACT_PROBES_READINESS.md), [`CONTRACT_AUTH_DOOR.md`](contracts/CONTRACT_AUTH_DOOR.md), [`CONTRACT_TLS_INGRESS.md`](contracts/CONTRACT_TLS_INGRESS.md), [`CONTRACT_ISOLATION_BUDGET.md`](contracts/CONTRACT_ISOLATION_BUDGET.md), [`CONTRACT_LOG_SCHEMA.md`](contracts/CONTRACT_LOG_SCHEMA.md)), agent router, code review rulebook, and system topology. |
| **Tier 3: Feature Specifications** | [`specs/001-*` … `specs/015-*`](#3-feature-specifications-specs) | SpecKit packages (`spec.md`, `plan.md`, `tasks.md`, `data-model.md`, `contracts/`, `quickstart.md`) defining feature requirements and protocol contracts. |
| **Tier 4: Operations & Deep-Dive Guides** | [`docs/`](#2-operational-guides--visual-references-docs) | Day-2 operational runbooks, subsystem deep dives, FAQs, and interactive HTML visualizers. |

---

## 2. Operational Guides & Visual References (`docs/`)

### Markdown Guides

| Document | Topic & When to Read |
| :--- | :--- |
| [`docs/architecture-auth-routing.md`](docs/architecture-auth-routing.md) | End-to-end walkthrough of how Git changes reach the cluster, how Traefik routes `pn.nacfson.cloud` vs `auth.nacfson.cloud`, and how the Go auth gateway + Keycloak sign-in flow works. |
| [`docs/auth-gitops-faq.md`](docs/auth-gitops-faq.md) | Troubleshooting FAQ for common points of confusion across the Go gateway, Keycloak, Traefik middlewares, and Flux GitOps reconciliation. |
| [`TROUBLESHOOTING.md`](TROUBLESHOOTING.md) | Production troubleshooting runbook covering 2-OCPU node CPU exhaustion, `open-observe.sh` 3-UI tunnel auto-reconnect, `postgres-init-job` recovery, zero-data-loss OpenBao Unseal Key regeneration, Keycloak client-secret drift and session idle sign-outs, `blog-web` rollout surge, OAuth callback confirmation (`401`), and the Main-Domain Naming Rule. |
| [`docs/image-bump-dispatch.md`](docs/image-bump-dispatch.md) | Source-repo builds send `image-built`; `image-bump-request.yaml` validates the images from GAR / GHCR and opens an `image-bump` issue that is allowed (pin PR) or disallowed. |
| [`docs/issues/index.md`](docs/issues/index.md) | Filed GitHub issues. One `docs/issues/FIX_GithubIssue<number>.md` per issue. |
| [`docs/project-auth-verification.md`](docs/project-auth-verification.md) | Contract guide for hosted tenant applications (e.g., `Project_PN`) on verifying platform identity, `(issuer, subject)` resolution, and fail-closed authorization. |
| [`docs/tls-certificates.md`](docs/tls-certificates.md) | Platform-owned edge TLS architecture (cert-manager + Let's Encrypt HTTP-01 solver + Traefik default `TLSStore` in `platform` namespace). |
| [`docs/operations-runbook.md`](docs/operations-runbook.md) | Day-2 GitOps runbook: Flux layer inspection, suspend/resume break-glass procedures, drift recovery, incident triage, Fluent Bit Solution B recovery (section 15), and Spec 012 Gates 2–4 GKE cutover & `vps-k3s` repurposing (section 16). |
| [`docs/spec002-vault-guide.md`](docs/spec002-vault-guide.md) | Practical guide to the OpenBao zero-plaintext cluster Vault, `db-proxy`, `ai-proxy`, `notify-proxy`, Transit signing, and credential rotation lifecycle. |
| [`docs/ghcr-token-rotation-runbook.md`](docs/ghcr-token-rotation-runbook.md) | Historical runbook for `kv/platform/ghcr-pull-token` prior to `vault-registry-proxy` retirement in Spec 012. |
| [`docs/bootstrap-scope.md`](docs/bootstrap-scope.md) | Scope and input contract for single-VM Ansible host preparation and K3s installation (`bootstrap/`). |

### Interactive Visual Artifacts (`docs/*.html` & `agy_plan/html/`)

| File | Description |
| :--- | :--- |
| [`docs/platform-architecture.html`](docs/platform-architecture.html) | **Canonical Interactive Architecture Handbook (Hook-Synced)**: 8-tab interactive guide covering cluster topology (`local-k3s`, `gke`, `vps-k3s`), 8 end-to-end flows, CNI & portable `NetworkPolicy` simulator, Gateway allow-vs-block decision simulator, 14-layer Flux GitOps DAG, OSS catalog, live $1/n$ resource budget calculator, and junior-engineer mental models + failure drills. |
| [`docs/ghcr-token-lifecycle.html`](docs/ghcr-token-lifecycle.html) | Historical diagram of the GHCR image pull token lifecycle prior to public GAR migration in Spec 012. |
| [`docs/internal-login-variations.html`](docs/internal-login-variations.html) | Visual comparison of browser login, redirect, and session cookie flows across projects and the auth gateway. |
| [`docs/internal-ai-gateway.html`](docs/internal-ai-gateway.html) | Interactive architecture guide and simulator for `vault-ai-proxy`, loopback (`127.0.0.1:8081`) direct RAM kill-switch access, Kubernetes pod identity verification, and GitOps verification gates. |
| [`agy_plan/html/`](agy_plan/html/) | Self-contained HTML implementation plans generated during Spec-Driven Development (including [`012-gke-platform-migration.html`](agy_plan/html/012-gke-platform-migration.html)). |

---

## 3. Feature Specifications (`specs/`)

Each directory under `specs/` is a SpecKit feature package containing `spec.md` (requirements), `plan.md` (technical design), `tasks.md` (ordered implementation tasks), and `contracts/` (protocol & validation contracts).

| Spec Package | Summary & Key Contracts |
| :--- | :--- |
| [`specs/001-project-platform/`](specs/001-project-platform/) | **Core Platform & Workload Sandboxing**: Traefik ingress, Go stdlib auth gateway, Keycloak Google OIDC brokering, Restricted PSS, and 1/n resource budgets.<br/>Contracts: [`gateway-forwardauth.md`](specs/001-project-platform/contracts/gateway-forwardauth.md), [`session-revocation.md`](specs/001-project-platform/contracts/session-revocation.md) |
| [`specs/002-internal-cluster-vault/`](specs/002-internal-cluster-vault/) | **Internal Cluster Vault (OpenBao)**: Zero-plaintext secret storage and proxy execution boundary.<br/>Contracts: [`database-proxy.md`](specs/002-internal-cluster-vault/contracts/database-proxy.md), [`database-provisioning-backup.md`](specs/002-internal-cluster-vault/contracts/database-provisioning-backup.md), [`google-oauth-broker.md`](specs/002-internal-cluster-vault/contracts/google-oauth-broker.md), [`transit-signing.md`](specs/002-internal-cluster-vault/contracts/transit-signing.md) |
| [`specs/003-minimal-vm-bootstrap/`](specs/003-minimal-vm-bootstrap/) | **Minimal VM Bootstrap**: Idempotent Ansible playbook for host preflight, pinned K3s installation, and readiness checks.<br/>Contracts: [`bootstrap.md`](specs/003-minimal-vm-bootstrap/contracts/bootstrap.md) |
| [`specs/004-flux-gitops-reconciliation/`](specs/004-flux-gitops-reconciliation/) | **Flux GitOps Reconciliation**: In-cluster pull-based FluxCD controllers, dependency-ordered layers, and CI `platform-preflight` gating.<br/>Contracts: [`reconciliation-layers.md`](specs/004-flux-gitops-reconciliation/contracts/reconciliation-layers.md), [`platform-preflight.md`](specs/004-flux-gitops-reconciliation/contracts/platform-preflight.md), [`manual-change-policy.md`](specs/004-flux-gitops-reconciliation/contracts/manual-change-policy.md), [`bootstrap-reconciler-stage.md`](specs/004-flux-gitops-reconciliation/contracts/bootstrap-reconciler-stage.md), [`operations.md`](specs/004-flux-gitops-reconciliation/contracts/operations.md) |
| [`specs/005-post-vault-automation/`](specs/005-post-vault-automation/) | **Post-Vault Workload Orchestration**: Automated CI image publishing and post-unseal workload secret/proxy wiring.<br/>Contracts: [`ci-image-publishing.md`](specs/005-post-vault-automation/contracts/ci-image-publishing.md), [`workload-secret-injection.md`](specs/005-post-vault-automation/contracts/workload-secret-injection.md) |
| [`specs/006-separate-project-auth/`](specs/006-separate-project-auth/) | **Separate Project Entry from Sign-In (Constitution 2.0.0)**: Projects open via their own door (`none` vs `shared` sign-in declaration); gateway confirms sessions on demand instead of blocking public routes.<br/>Contracts: [`constitution-amendment.md`](specs/006-separate-project-auth/contracts/constitution-amendment.md), [`project-door.md`](specs/006-separate-project-auth/contracts/project-door.md), [`sign-in-choice.md`](specs/006-separate-project-auth/contracts/sign-in-choice.md), [`session-return.md`](specs/006-separate-project-auth/contracts/session-return.md) |
| [`specs/007-pn-readiness-restart/`](specs/007-pn-readiness-restart/) | **Project PN Probes, Restart Policy & Browser API CORS (Constitution 2.1.0)**: Separate `startupProbe` / `readinessProbe` / `livenessProbe` roles and `PUBLIC_APP_URL` inside `ALLOWED_ORIGINS`.<br/>Contracts: [`probe-matrix.md`](specs/007-pn-readiness-restart/contracts/probe-matrix.md), [`disconnect-signal.md`](specs/007-pn-readiness-restart/contracts/disconnect-signal.md), [`browser-api-access.md`](specs/007-pn-readiness-restart/contracts/browser-api-access.md) |
| [`specs/008-platform-tls-termination/`](specs/008-platform-tls-termination/) | **Platform-Owned TLS Termination (Constitution 2.2.0)**: Centralizes all edge certificates and `TLSStore` in `platform`; forbids project-namespace TLS resources.<br/>Contracts: [`certificate-inventory.md`](specs/008-platform-tls-termination/contracts/certificate-inventory.md), [`project-route-tls.md`](specs/008-platform-tls-termination/contracts/project-route-tls.md), [`preflight-tls-rules.md`](specs/008-platform-tls-termination/contracts/preflight-tls-rules.md) |
| [`specs/009-host-scoped-shared-auth/`](specs/009-host-scoped-shared-auth/) | **Host-Scoped Session Cookies & Shared Project Auth**: Direct Google OIDC redirect without intermediate Keycloak login UI, host-scoped cookies, and shared verification contract.<br/>Spec: [`spec.md`](specs/009-host-scoped-shared-auth/spec.md) |
| [`specs/010-cilium-hubble-observability/`](specs/010-cilium-hubble-observability/) | **Cilium + Hubble CNI & Visual Platform Network Observability**: Git-vendored Cilium `v1.20.3` + Hubble Relay + Hubble UI `v0.13.6`, K3s Flannel replacement, and private loopback tunnel (`scripts/ops/open-hubble-ui.sh`).<br/>Contracts: [`cni-layer-and-bootstrap.md`](specs/010-cilium-hubble-observability/contracts/cni-layer-and-bootstrap.md), [`openbao-apiserver-egress.md`](specs/010-cilium-hubble-observability/contracts/openbao-apiserver-egress.md), [`hubble-observability-and-tunnel.md`](specs/010-cilium-hubble-observability/contracts/hubble-observability-and-tunnel.md) |
| [`specs/011-project-log-contract/`](specs/011-project-log-contract/) | **Project Log Contract v3 & Multi-Gate Conformance**: OpenTelemetry-aligned JSON log schema (`v3`), secrets redaction (`[REDACTED:<kind>]`), quarantine routing (`0:1`), `error-detector` + `vault-notify-proxy` Discord alerting, and preflight/pin conformance gates.<br/>Spec: [`spec.md`](specs/011-project-log-contract/spec.md) |
| [`specs/012-gke-platform-migration/`](specs/012-gke-platform-migration/) | **GKE Platform Portability & Full-State Cutover (Constitution 2.3.0)**: `clusters/gke/` Design 1 (`nacfson-pipeline` / `asia-northeast3-a`, `1 × e2-standard-2` On-Demand + `1 × e2-small` Spot, `Traefik v3.3.4` (edge moved to a single L4 LoadBalancer by Spec 015), `318m / 783Mi` $1/3$ slice post-Spec 014 cleanup), public GAR (`cloudbuild.yaml` + `gar-cleanup-policy.json`) retiring `vault-registry-proxy`, portable `networking.k8s.io/v1` `NetworkPolicy`, Fluent Bit Solution B (`/var/lib/fluent-bit-state` + `[OUTPUT] kafka`), Keycloak persistent sessions, and `scripts/ops/cutover-bundle.sh` + `gcpckms` auto-unseal.<br/>Contracts: [`gke-capacity-and-placement.md`](specs/012-gke-platform-migration/contracts/gke-capacity-and-placement.md), [`portable-network-policy-and-gar.md`](specs/012-gke-platform-migration/contracts/portable-network-policy-and-gar.md), [`fluentbit-recovery-and-cutover-bundle.md`](specs/012-gke-platform-migration/contracts/fluentbit-recovery-and-cutover-bundle.md) |
| [`specs/013-oci-kafka-cluster/`](specs/013-oci-kafka-cluster/) | **OCI Replicated Kafka Log Ingestion Cluster (Constitution 2.5.0 / 3.1.0)**: 4-VM KRaft cluster (`a1-1`, `a1-2`, `micro-1`, `micro-2`), WireGuard `wg-slot-agent` (`oci-link`), mTLS + deny-by-default ACLs, `ops-agent`, GKE `ops-relay`, and Docker Compose rehearsal.<br/>Runbook: [`docs/runbooks/oci-kafka.md`](docs/runbooks/oci-kafka.md) |
| [`docs/designs/spec014-observability-and-ai-proxy.md`](docs/designs/spec014-observability-and-ai-proxy.md) | **Self-Hosted OCI Observability & Error Alerting (Spec 014)**: `Vector` + `Grafana Loki` (`10 GiB` loopback, mTLS `:3100` on `0.0.0.0` gated by `nftables` to loopback + `10.200.0.11/32`) + direct Kafka `error-detector` (no `GRAFANA_BASE_URL`) on OCI `a1-2`, extended with private `Grafana` + DuckDB blog analytics (`#197`) on OCI `a1-1`, `alerts.errors` outbox to GKE `ops-relay` -> OpenBao `vault-notify-proxy` (`#errors`), `[obs]` alert isolation, and GKE `error-detector` deletion (`-25m / -64Mi`). |
| [`specs/015-gke-terraform-infra/`](specs/015-gke-terraform-infra/) | **GKE Infrastructure as Code (Terraform)**: Three ordered Terraform roots in [`infra/gcp/`](infra/gcp/) (`bootstrap/`, `project/`, `gke/`) provisioning the VPC, zonal GKE Standard cluster, `ondemand-core` and `spot-controllers` node pools, Cloud KMS auto-unseal key, Workload Identity GSA, public GAR, reserved ingress IP `gke-ingress-ip`, and TCP 80/443 firewall rule for the single L4 pass-through LoadBalancer (`deploy/platform/traefik/`).<br/>Contracts: [`traefik-l4-edge.md`](specs/015-gke-terraform-infra/contracts/traefik-l4-edge.md) |

---

## 4. Repository Directory & Code Map

### `bootstrap/` — Host VM & K3s Ansible Automation (`local-k3s`)
- [`bootstrap/bootstrap.yml`](bootstrap/bootstrap.yml) — Main entrypoint playbook (`request_validation` → `preflight` → `install` → `verify` → `reconciler`).
- [`bootstrap/tasks/preflight.yml`](bootstrap/tasks/preflight.yml) — Host OS, CPU/RAM, swap, port, and controller Flux/CNI manifest inspections.
- [`bootstrap/tasks/install.yml`](bootstrap/tasks/install.yml) — Pinned K3s server installation (`--flannel-backend=none --disable-network-policy`), non-root kubeconfig setup, and Cilium CNI bootstrap application.
- [`bootstrap/tasks/verify.yml`](bootstrap/tasks/verify.yml) — Systemd, API server, Cilium CNI, node, and CoreDNS readiness checks.
- [`bootstrap/tasks/reconciler.yml`](bootstrap/tasks/reconciler.yml) — FluxCD reconciler bootstrap on the cluster.

### `clusters/` — FluxCD Environment Entrypoints
- [`clusters/gke/`](clusters/gke/) — Primary cloud target in `nacfson-pipeline` / `asia-northeast3-a` (`capacity.yaml`, `layers.yaml`, `flux-system/`, `observability/`, `projects/{proj-pn,proj-health,proj-blog}.yaml`).
- [`clusters/local-k3s/`](clusters/local-k3s/) — Local Linux K3s verification environment (`capacity.yaml`, `layers.yaml`, `flux-system/`, `projects/{proj-pn,proj-health,proj-blog}.yaml`).
- [`clusters/vps-k3s/`](clusters/vps-k3s/) — Transitional Oracle Cloud ARM64 VPS environment (`capacity.yaml`, `layers.yaml`, `flux-system/`, `projects/{proj-pn,proj-health,proj-blog}.yaml`; retired & repurposed into OCI Kafka Broker VM 1 at Gate 4).

### `deploy/` — Kubernetes Base Manifests & GCP CI
- [`deploy/gcp/`](deploy/gcp/) — Google Cloud Build multi-arch pipeline (`cloudbuild.yaml`) and Google Artifact Registry `< 0.5 GB` cleanup policy (`gar-cleanup-policy.json`).
- [`deploy/platform/cni/`](deploy/platform/cni/) — Upstream Cilium `v1.20.3` + Hubble Relay `v1.20.3` + Hubble UI `v0.13.6` manifest bundle (`upstream/cilium.yaml`) and Kustomization overlays (`policy-cidr-match-mode: "nodes"`).
- [`deploy/platform/governance/`](deploy/platform/governance/) — Namespace definitions (`platform`, `identity`, `vault`), default-deny NetworkPolicies, `ValidatingAdmissionPolicy` (`manual-change-policy.yaml`), break-glass & operator RBAC.
- [`deploy/platform/vault/`](deploy/platform/vault/) — OpenBao StatefulSet, `ServiceAccount/openbao`, portable `networking.k8s.io/v1` `NetworkPolicy` (`network-policy.yaml`), backup CronJob, and HCL policies.
- [`deploy/platform/vault-proxies/`](deploy/platform/vault-proxies/) — In-cluster `db-proxy`, `ai-proxy`, and `notify-proxy` Deployments *(Spec 012 retired `registry-proxy`)*.
- [`deploy/platform/database/`](deploy/platform/database/) — Shared PostgreSQL StatefulSet, PVC, init job, and backup CronJob.
- [`deploy/platform/identity/`](deploy/platform/identity/) — Keycloak Deployment (`keycloak-deployment.yaml`) & realm config (`keycloak-realm-config.yaml`) and Go Auth Gateway Deployment (`gateway-deployment.yaml`).
- [`deploy/platform/traefik/`](deploy/platform/traefik/) — Non-root `Traefik v3.3.4` edge ingress (single L4 pass-through `LoadBalancer` Service on `gke-ingress-ip`, no `hostPort`, CRDs, RBAC) used by `clusters/gke/` (Spec 015).
- [`deploy/platform/ingress/`](deploy/platform/ingress/) — Traefik `IngressRoute` allowlist (`ingress-allowlist.yaml`), HTTP-to-HTTPS redirect, and middlewares.
- [`deploy/platform/cert-manager/`](deploy/platform/cert-manager/) — Upstream cert-manager `v1.21.2` manifest bundle.
- [`deploy/platform/tls/`](deploy/platform/tls/) — Let's Encrypt `ClusterIssuer`s (`cluster-issuers.yaml`), platform `Certificate` inventory (`certificates.yaml`), and default Traefik `TLSStore` (`tls-store.yaml`).
- [`deploy/platform/observability/`](deploy/platform/observability/) — Privileged namespace `observability`, Fluent Bit `4.2.8` DaemonSet (`proj-*` only, per-node `/var/lib/fluent-bit-state` `256Mi` cap), VictoriaLogs `v1.53.0` ClusterIP store (`local-k3s`, 10Gi PVC, 30 days, 8 GiB cap), and `error-detector` Deployment (`error-detector.yaml`).
- [`deploy/projects/{pn,health,blog}/`](deploy/projects/) — Hosted tenant project manifests (`pn/`, `health/`, `blog/`):
  - `boundary/` — Namespace (`proj-*` with Restricted PSS), `ResourceQuota`, `LimitRange`, RBAC, portable `NetworkPolicy`.
  - `sign-in.yaml` — Project sign-in mode declaration (`mode: shared` or `mode: none`).
  - `workloads/` — Digest-pinned Application Deployments, Services, `IngressRoute`, and Jobs.

### `analytics/` & `grafana/` — Blog Analytics DuckDB Layer (`#197`)
- [`analytics/duckdb/`](analytics/duckdb/README.md) — Live SQL views (`views.sql`), batch materialization (`refresh.py`), and loopback mTLS forwarder (`mtls_forwarder.py`) querying OCI Loki `blog.analytics` events into DuckDB `v1.5.0`.
- [`grafana/`](grafana/dashboards/blog-analytics.json) — Provisioned `Blog Analytics DuckDB` datasource (`duckdb.yml`) and read-only `blog-analytics.json` dashboard.

### `infra/kafka/` & `infra/oci/` — OCI Kafka & Observability Infrastructure (Specs 013, 014 & `#197`)
- [`infra/kafka/cluster.yaml`](infra/kafka/cluster.yaml) — Single source of truth for nodes, broker settings (`__consumer_offsets` 3 partitions / `16 MiB` segments), 5 topics (`logs.proj.*`, `ops.platform.*`, `alerts.errors`), mTLS ACL identities, and non-Kafka `tls_identities` (`loki-a1-2`, `grafana-a1-1`), validated and rendered by [`scripts/ci/kafka-declarations.py`](scripts/ci/kafka-declarations.py).
- [`infra/oci/terraform/`](infra/oci/terraform/) — OCI VCN, Security List, Bastion, Always Free A1/Micro compute instances, reserved broker public IPs, and $1 budget alert.
- [`infra/oci/ansible/`](infra/oci/ansible/) — Podman Quadlet roles for Kafka 4.3.2, WireGuard (`wg0`, `obs_ui` on `a1-1`), `nftables`, `certs` (`loki-a1-2` and `grafana-a1-1` enabled), `samplers`, `ops_agent`, `a1-2` observability (`loki`, `vector`, `error_detector`), and `a1-1` private Grafana + `blog-analytics-refresh.timer` (`grafana`).

### `infra/gcp/` — GKE Infrastructure as Code (Terraform, Spec 015)
- [`infra/gcp/shared-values.json`](infra/gcp/shared-values.json) — Single source of truth for GKE names, region/zone, CIDRs, and node pools (`scripts/ci/check-gcp-shared-values.py`).
- [`infra/gcp/bootstrap/`](infra/gcp/bootstrap/), [`infra/gcp/project/`](infra/gcp/project/), [`infra/gcp/gke/`](infra/gcp/gke/) — Three ordered Terraform roots provisioning the GCS state bucket, Google APIs + budget, VPC, zonal GKE Standard cluster, `ondemand-core` / `spot-controllers` pools, Cloud KMS key, Workload Identity GSA, public GAR, `gke-ingress-ip`, and TCP 80/443 firewall rule.

### `gateway/` — Go Standard-Library Authentication Gateway
- [`gateway/cmd/gateway/main.go`](gateway/cmd/gateway/main.go) — HTTP server entrypoint.
- [`gateway/internal/config/config.go`](gateway/internal/config/config.go) — Environment configuration loader.
- [`gateway/internal/auth/`](gateway/internal/auth/) — OAuth start/callback handlers (`handler.go`), session validation (`session_validator.go`), and CSRF-protected online logout/revocation (`logout.go`).
- [`gateway/internal/keycloak/`](gateway/internal/keycloak/) — OIDC token exchange/verification (`oidc.go`) and Keycloak session revocation client (`session.go`).
- [`gateway/tests/`](gateway/tests/) — Contract and unit tests (`contract_test.go`, `handler_test.go`, `logout_test.go`, `revocation_contract_test.go`).

### `services/` — Zero-Plaintext Vault Proxies, Debug MCP & Log Error Pipeline
- [`services/debug-mcp/`](services/debug-mcp/) — Pure Go 1.22 stdlib read-only Kubernetes Debug MCP server (`nacfson-mcp`, 0 `os/exec`) bridging unprivileged agent sessions over `/run/nacfson-mcp/mcp.sock` (`.mcp.json`, `opencode.json`).
- [`services/vault-proxies/cmd/db-proxy/`](services/vault-proxies/cmd/db-proxy/) — PostgreSQL wire/query proxy authenticating via OpenBao without exposing DB credentials to project pods.
- [`services/vault-proxies/cmd/ai-proxy/`](services/vault-proxies/cmd/ai-proxy/) — Pod-verified Gemini AI gateway (`vault-ai-proxy`) with RAM key zeroing and loopback Kill Switch.
- [`services/vault-proxies/cmd/notify-proxy/`](services/vault-proxies/cmd/notify-proxy/) — Pod-attributed Discord notification gateway keeping webhook URLs inside OpenBao.
- [`services/error-pipeline/cmd/error-detector/`](services/error-pipeline/cmd/error-detector/) — Project error log classifier, fingerprinter, and burst-capped alert emitter (VictoriaLogs mode on `local-k3s`; Kafka consumer + `alerts.errors` outbox mode on OCI `a1-2`).
- [`services/error-pipeline/cmd/ops-relay/`](services/error-pipeline/cmd/ops-relay/) — GKE relay consuming `ops.platform.*` (`[kafka]`/`[obs]` isolated) and `alerts.errors` (`#errors`) and delivering via OpenBao `vault-notify-proxy`.

### `.github/workflows/` & `config/` — CI/CD & Policy Config
- [`.github/workflows/`](.github/workflows/) — CI & automation workflows: `build-images.yaml`, `gitops.yaml`, `lint.yaml`, `review-gate.yaml`, `secret-scan.yaml`.
- [`config/image-pin-sources.json`](config/image-pin-sources.json) & [`config/review-policy.json`](config/review-policy.json) — Allowed image-pin source mappings and path-based review risk tiers.

### `scripts/` & `tests/` — Validation, Preflight & Operations Scripts
- [`scripts/ci/platform-preflight.py`](scripts/ci/platform-preflight.py) — CI/pre-promotion static gate verifying multi-node per-pool placement, $1/n$ resource budgets, QoS (`requests == limits`), Restricted PSS, portable `NetworkPolicy`, GAR/GHCR `@sha256` pins, door/sign-in contracts, and platform-owned TLS rules.
- [`scripts/ci/kustomize_render.py`](scripts/ci/kustomize_render.py), [`scripts/ci/render-validate.sh`](scripts/ci/render-validate.sh) & [`scripts/ci/render-invariants.py`](scripts/ci/render-invariants.py) — Offline Kustomize/Flux rendering (with pure-Python CLI fallback), `kubeconform` schema validation, and structural invariants across `gke`, `local-k3s`, and `vps-k3s` (including the single L4 `LoadBalancer` edge checks on `gke`).
- [`scripts/ops/cutover-bundle.sh`](scripts/ops/cutover-bundle.sh) & [`scripts/ops/db-migrate-dump.sh`](scripts/ops/db-migrate-dump.sh) — Full-state out-of-git `0700` bundle extraction/verification/restore (`openbao.snap`, `--keycloak` + tenant PostgreSQL dumps, `edge-tls-secrets.yaml`, `victoria-logs-data.tar.gz`) and Gate 4 `gcpckms` seal migration.
- [`scripts/hooks/review-cycle.py`](scripts/hooks/review-cycle.py) & [`scripts/ops/rollback-change.sh`](scripts/ops/rollback-change.sh) — Multi-agent code review verification, risk classification (`Low`/`Medium`/`High`), receipt gate engine, eval runner, and fast rollback + circuit-breaker incident script governed by [`REVIEW.md`](REVIEW.md).
- [`scripts/hooks/check-arch-doc-sync.py`](scripts/hooks/check-arch-doc-sync.py) & [`scripts/hooks/universal-agent-hook.py`](scripts/hooks/universal-agent-hook.py) — Canonical architecture handbook (`docs/platform-architecture.html`) invariant verifier and universal multi-agent hook adapter (`.agents/hooks.json`, `.claude/settings.json`, `.codex/hooks.json`, `.omp/extensions/arch-doc-sync.ts`, `.opencode/plugins/arch-doc-sync.js`, `.grok/hooks.json`, `.cursor/hooks.json`, and `.githooks/pre-commit`).
- [`scripts/hooks/agent-start-git-fetch.py`](scripts/hooks/agent-start-git-fetch.py) — Non-mutating `git fetch` at AI agent session start (throttled, fail-open, never touches the working tree); registered through `SessionStart` in the agent hook configs and the `.omp/extensions/git-fetch-session-start.ts` / `.opencode/plugins/git-fetch-session-start.js` adapters.
- [`scripts/ci/check-version-labels.py`](scripts/ci/check-version-labels.py), [`scripts/hooks/image-bump-gate.py`](scripts/hooks/image-bump-gate.py), [`scripts/images/image-bump-request.py`](scripts/images/image-bump-request.py), [`scripts/images/image-pin.py`](scripts/images/image-pin.py) — Version-label validation and image-pin automation helpers.
- [`scripts/ops/ai-gateway-ctl.sh`](scripts/ops/ai-gateway-ctl.sh), [`scripts/ops/notify-ctl.sh`](scripts/ops/notify-ctl.sh), [`scripts/ops/open-ai-gateway-ui.sh`](scripts/ops/open-ai-gateway-ui.sh), [`scripts/ops/operator-kubeconfig.sh`](scripts/ops/operator-kubeconfig.sh), [`scripts/hooks/sync-github-issues.py`](scripts/hooks/sync-github-issues.py) — Proxy control, loopback UI, operator kubeconfig, and issue-index helpers.
- [`scripts/ops/open-hubble-ui.sh`](scripts/ops/open-hubble-ui.sh) — Private loopback port-forward tunnel (`http://127.0.0.1:12000`) and `--verify` 5-point live Cilium + Hubble verification helper.
- [`scripts/ops/open-victorialogs-ui.sh`](scripts/ops/open-victorialogs-ui.sh) — Private loopback port-forward (`http://127.0.0.1:9428/select/vmui/`) and `--verify` for VictoriaLogs. Runbook section 15.
- [`scripts/ops/open-observe.sh`](scripts/ops/open-observe.sh) — One workstation session for `ssh oracleCloud`: API forward on `127.0.0.1:16443`, then Hubble `127.0.0.1:12000` and VictoriaLogs `127.0.0.1:9428`.
- [`scripts/verify/smoke-auth-chain.sh`](scripts/verify/smoke-auth-chain.sh) — End-to-end smoke test for the sign-in redirect and auth routing chain.
- [`scripts/ops/debug-signin.py`](scripts/ops/debug-signin.py) — Cause-by-cause diagnosis of the `/oauth/callback` `Sign-in service unreachable` failure (network, config, secret drift, log evidence, session lifespan, parallel sign-in race, Keycloak trace). Runbook: [`docs/debug-signin.md`](docs/debug-signin.md).
- [`scripts/vault/vault-*.sh`](scripts/vault/) — `vault-init.sh`, `vault-seed-inventory.sh`, `vault-reconcile.sh`, `vault-rotate.sh`, `vault-configure-k8s-auth.sh`, `vault-set-google-oauth.sh`, `vault-reset-unseal-key.sh`.
- [`scripts/verify/verify-*.sh`](scripts/verify/) — Live cluster verification suites: `verify-platform.sh`, `verify-isolation.sh`, `verify-identity.sh`, `verify-persistence.sh`, `verify-revocation.sh`, `verify-backup.sh`, `verify-tls.sh`.
- [`scripts/mcp/`](scripts/mcp/) — Workstation Debug MCP installer (`install-daemon.sh`), ephemeral session controller (`mcp-session.sh`), and fail-closed kubeconfig minting (`refresh-kubeconfig.sh`).
- [`tests/preflight/`](tests/preflight/) — Unit and contract tests (`test_platform_preflight.py`, portable `NetworkPolicy`, AI gateway, and notify gateway) plus YAML fixtures (`tests/preflight/fixtures/`).
- [`tests/observability/`](tests/observability/), [`tests/skills/`](tests/skills/), [`tests/issues/`](tests/issues/) — Unit tests for log-contract schema/manifests/Lua filters across base and `clusters/gke/observability/`, image-pin/bump skills, and issue-index automation.
- [`tests/review_cycle/`](tests/review_cycle/) & [`tests/review-evals/`](tests/review-evals/) — Unit tests and `must-flag` / `must-pass` regression eval corpus for `scripts/hooks/review-cycle.py` and multi-agent review governance.
- [`tests/hooks/`](tests/hooks/) — Unit tests for the agent session-start remote refresh (`agent-start-git-fetch.py`) and universal hook `SessionStart` adapters.
- [`tests/vault/`](tests/vault/) — Integration and disaster recovery drills for OpenBao and Vault proxies.

