# `agy_plan/` — HTML Implementation Plans

Self-contained HTML implementation plans generated via [`comprehension-visualize`](../.agents/skills/comprehension-visualize/SKILL.md) (`Mode 3: plan-blueprint`).

## Layout

- **`agy_plan/html/`**: Active / in-progress implementation plans (`<plan-name>.html`). Currently empty.
- **`agy_plan/html/archive/`**: Completed historical implementation plans kept for reference. Canonical current-state documentation lives in [`docs/designs/SITEMAP.md`](../docs/designs/SITEMAP.md) and [`docs/platform-architecture.html`](../docs/platform-architecture.html).

## Archived Plans (`agy_plan/html/archive/`)

### Spec-Linked Plans

| Plan | Related Spec | Description |
| :--- | :--- | :--- |
| [`012-gke-platform-migration.html`](html/archive/012-gke-platform-migration.html) | [`spec012-gke-platform-migration.md`](../docs/designs/spec012-gke-platform-migration.md) | GKE Platform Portability & Full-State Cutover |
| [`010-cilium-hubble-observability.html`](html/archive/010-cilium-hubble-observability.html) | [`spec010-cilium-hubble-observability.md`](../docs/designs/spec010-cilium-hubble-observability.md) | Cilium + Hubble CNI & Visual Platform Network Observability |
| [`009-host-scoped-shared-auth.html`](html/archive/009-host-scoped-shared-auth.html) | [`spec009-host-scoped-shared-auth.md`](../docs/designs/spec009-host-scoped-shared-auth.md) | Backend-First Headless Login Logic & Shared Project Authentication |
| [`platform-tls-termination-plan.html`](html/archive/platform-tls-termination-plan.html) | [`spec008-platform-tls-termination.md`](../docs/designs/spec008-platform-tls-termination.md) | Platform-Owned TLS Termination |
| [`separate-project-auth-plan.html`](html/archive/separate-project-auth-plan.html) | [`spec006-separate-project-auth.md`](../docs/designs/spec006-separate-project-auth.md) | Separate Project Entry from Sign-In |
| [`post-vault-automation-plan.html`](html/archive/post-vault-automation-plan.html) | [`spec005-post-vault-automation.md`](../docs/designs/spec005-post-vault-automation.md) | Automated Post-Vault Workload Orchestration |
| [`vault-init-plan.html`](html/archive/vault-init-plan.html) | [`spec002-internal-cluster-vault.md`](../docs/designs/spec002-internal-cluster-vault.md) | OpenBao Vault Initialization & Unseal |

### Earlier Platform & Operations Plans

| Plan | Description |
| :--- | :--- |
| [`keycloak-isolation-architecture.html`](html/archive/keycloak-isolation-architecture.html) | Vault-Backed Internal Keycloak & Zero-Config Project Auth Architecture |
| [`operator-debugging-gitops-plan.html`](html/archive/operator-debugging-gitops-plan.html) | Operator Debugging Permissions & Full Spec Revision |
| [`operator-debugging-permissions-plan.html`](html/archive/operator-debugging-permissions-plan.html) | Operator Debugging Permissions & GitOps Reconciliation |
| [`remaining-tasks-convergence-plan.html`](html/archive/remaining-tasks-convergence-plan.html) | Remaining Tasks & Full Platform Convergence |
