# nacfson_pipeline: Personal Project Platform

[![Constitution](https://img.shields.io/badge/governance-CONSTITUTION-blue.svg)](docs/governance/CONSTITUTION.md)
[![Architecture](https://img.shields.io/badge/handbook-platform--architecture-informational.svg)](docs/platform-architecture.html)
[![Security Profile](https://img.shields.io/badge/pod--security-restricted-green.svg)](docs/governance/CONSTITUTION.md)
[![Secrets Model](https://img.shields.io/badge/secrets-zero--plaintext%20vault-critical.svg)](docs/designs/spec002-internal-cluster-vault.md)

A declarative, multi-tenant Kubernetes platform for running personal projects on modest compute—targeting zonal GKE Standard (`clusters/gke/`).

- **GitOps & Immutability**: Continuous FluxCD reconciliation with `@sha256`-pinned project images and admission-enforced drift protection.
- **Zero-Plaintext Vault**: Self-hosted OpenBao (`gcpckms` auto-unseal on GKE) accessed exclusively through Go stdlib proxies (`db-proxy`, `ai-proxy`, `notify-proxy`).
- **Restricted Sandboxing & $1/n$ Budgets**: Kubernetes `Restricted` Pod Security Standard, default-deny `NetworkPolicy`, and CI-enforced `requests == limits` slicing.
- **Shared SSO & Platform Edge TLS**: Pure Go stdlib Auth Gateway + Keycloak (Google OIDC broker) and centralized cert-manager TLS in `platform`.

## System Overview

```mermaid
flowchart LR
    Browser["User Browser"] -->|HTTPS| Traefik["Traefik Edge\n(Platform TLS)"]
    Traefik -->|Auth Routes| Gateway["Go Auth Gateway\n+ Keycloak (Google SSO)"]
    Traefik -->|Project Routes| Projects["Hosted Projects\n(Restricted PSS · 1/n QoS)"]
    Traefik -->|status.*| Status["status-page"]

    Projects -.->|Session Check| Gateway
    Projects -->|Proxied Ops| Proxies["Vault Proxies\n(db / ai / notify)"]
    Proxies <-->|RAM Secrets| Vault["OpenBao Vault"]
    Proxies --> Postgres[("PostgreSQL")]
    Projects -->|stdout logs| Obs["Fluent Bit → OCI Kafka\n(Loki / VictoriaMetrics / Grafana)"]
```

For the full component topology, FluxCD reconciliation DAG, and request flows, see [`docs/reference/ARCHITECTURE.md`](docs/reference/ARCHITECTURE.md) and the interactive [`docs/platform-architecture.html`](docs/platform-architecture.html).

## Start Here (Documentation Map)

| Document | Role |
| :--- | :--- |
| [`docs/governance/CONSTITUTION.md`](docs/governance/CONSTITUTION.md) | Supreme governance charter (`v4.1.0`) and non-negotiable invariants. |
| [`docs/reference/ARCHITECTURE.md`](docs/reference/ARCHITECTURE.md) | Detailed runtime topology, Flux DAG, and data flows. |
| [`docs/platform-architecture.html`](docs/platform-architecture.html) | Interactive Architecture Handbook (hook-synced). |
| [`docs/INDEX.md`](docs/INDEX.md) | Master repository map (runbooks, guides, audits, full directory map). |
| [`contracts/README.md`](contracts/README.md) | Preflight-enforced contracts (auth door, DB, probes, TLS, isolation, logs). |
| [`docs/designs/SITEMAP.md`](docs/designs/SITEMAP.md) | All EGM feature specifications (`spec001`–`spec020+`). |
| [`AGENTS.md`](AGENTS.md) | Local verification commands and contributor/agent boundaries. |

## Repository Layout

```text
.
├── clusters/      # FluxCD environment entrypoint (clusters/gke/)
├── config/        # Image-pin mappings, connectivity rules & review policy
├── contracts/     # Canonical preflight-enforced contracts (CONTRACT_*.md)
├── deploy/        # Base platform, GCP CI, and hosted projects (pn, health, blog)
├── docs/          # Designs, runbooks, troubleshooting & HTML handbook
├── gateway/       # Go stdlib authentication gateway
├── grafana/       # Provisioned Grafana dashboards for OCI observability
├── infra/         # Terraform for GKE (infra/gcp/) and OCI observability
├── loadtest/      # Traffic-spike load testing CLI & scenarios
├── services/      # Go stdlib vault-proxies, status-page, wg-slot-agent & ops services
├── scripts/       # CI preflight, rotation, ops & verification scripts
└── tests/         # Preflight, hooks, observability, review-cycle & vault tests
```

## Quickstart

1. **Provision & Deploy GKE**: Apply Terraform (`infra/gcp/`: `bootstrap/` → `project/` → `gke/`) and bootstrap Flux via [`docs/runbooks/gke-deploy.md`](docs/runbooks/gke-deploy.md) (detailed IaC guide: [`docs/runbooks/gke-terraform.md`](docs/runbooks/gke-terraform.md)).
2. **Day-2 Operations & Triage**: Follow [`docs/runbooks/operations-runbook.md`](docs/runbooks/operations-runbook.md) and [`docs/troubleshooting/production-incidents.md`](docs/troubleshooting/production-incidents.md).
3. **Validate Before PR**: Run `./scripts/ci/render-validate.sh gke` and the Go/Python test gates in [`AGENTS.md`](AGENTS.md).
