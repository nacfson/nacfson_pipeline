# nacfson_pipeline Agent Guide

## 1. Project Context

`nacfson_pipeline` is a declarative, multi-tenant Kubernetes platform for running personal projects on modest compute resources (zonal GKE Standard in `gke` and local Linux K3s in `local-k3s`, with transitional `vps-k3s` and portability to EKS).

Core platform pillars:
- **Continuous Pull-Based GitOps**: In-cluster FluxCD reconciles `deploy/` and `clusters/` in explicit dependency order (`cni` / `governance` → `vault` / `cert-manager` / `project-boundaries*` → `vault-proxies` / `database` / `projects` / `observability` → `identity` → `ingress` → `tls`).
- **Workload Isolation & $1/n$ Budgeting**: Project namespaces enforce Kubernetes `Restricted` Pod Security, `ClusterIP`-only services, strict Guaranteed QoS (`requests == limits`), and deterministic $1/n$ compute slicing enforced by [`scripts/ci/platform-preflight.py`](scripts/ci/platform-preflight.py).
- **Decoupled Project Door & Stdlib Auth Gateway**: Visitors reach projects directly through their own routes (`mode: none` or `mode: shared` in `sign-in.yaml`). Shared authentication is handled by a zero-dependency Go standard-library gateway (`gateway/`) and Keycloak Google OIDC brokering.
- **Zero-Plaintext Internal Cluster Vault**: Backend credentials (DB passwords, OAuth secrets, signing keys) live exclusively inside self-hosted OpenBao (`deploy/platform/vault/`) and execute via in-cluster Vault proxies (`services/vault-proxies/`).
- **Platform-Owned Edge TLS**: Public TLS terminates at Traefik using a single platform `TLSStore` and cert-manager inventory in `deploy/platform/tls/`.

---

## 2. Primary Documentation Index

Always consult these top-level indexes before exploring or modifying the codebase:

| Document | Purpose |
| :--- | :--- |
| [`CONSTITUTION.md`](CONSTITUTION.md) | **Supreme Authority (v4.1.0, `< 50` lines)**: Single-version charter listing design/contract dependencies (`docs/designs/` & `contracts/`) and 9 core rules (GitOps, immutable digests, `proj-*` isolation & `1/n` budgets, public status page & private LAN/WireGuard Keycloak dashboards, stdlib auth, zero-plaintext OpenBao, portability, zero comments in code, and CI gates). |
| [`docs/platform-architecture.html`](docs/platform-architecture.html) | **Canonical Interactive Architecture Handbook (Hook-Enforced)**: Visual topology, 8 end-to-end flows, CNI/eBPF packet simulator, Gateway allow-vs-block simulator, 15-layer Flux DAG, OSS catalog, $1/n$ budget calculator, and junior-engineer guide. |
| [`contracts/README.md`](contracts/README.md) | **Canonical Contract Catalog (`CONTRACT_*.md`)**: Consolidated, preflight-enforced contracts for [`CONTRACT_DATABASE.md`](contracts/CONTRACT_DATABASE.md), [`CONTRACT_PROBES_READINESS.md`](contracts/CONTRACT_PROBES_READINESS.md), [`CONTRACT_AUTH_DOOR.md`](contracts/CONTRACT_AUTH_DOOR.md), [`CONTRACT_TLS_INGRESS.md`](contracts/CONTRACT_TLS_INGRESS.md), [`CONTRACT_ISOLATION_BUDGET.md`](contracts/CONTRACT_ISOLATION_BUDGET.md), and [`CONTRACT_LOG_SCHEMA.md`](contracts/CONTRACT_LOG_SCHEMA.md). |
| [`docs/designs/SITEMAP.md`](docs/designs/SITEMAP.md) & [`INDEX.md`](INDEX.md) | **EGM Design Specs & Master Repo Map**: Complete catalog of `contracts/`, `docs/designs/` (`spec001..spec015`, `spec018`), `deploy/`, `clusters/`, `gateway/`, `services/`, `scripts/`, and `tests/`. |
| [`ARCHITECTURE.md`](ARCHITECTURE.md) | **System Topology & Data Flows**: Mermaid architecture diagrams, Flux GitOps layer DAG, TLS termination, auth routing, Vault proxy boundary, and probe roles. |
| [`DEPENDENCIES.md`](DEPENDENCIES.md) | **Dependencies, Pinned Versions & Tenant Contracts**: Go stdlib-only rule, pinned infra/image tags, CI toolchains, capacity envelopes, and `Project_PN` integration contracts. |
| [`README.md`](README.md) & [`SPEC.md`](SPEC.md) | **Onboarding Portal & Baseline Spec**: High-level traceability matrix, quickstart progression, and original platform specification baseline. |
| [`REVIEW.md`](REVIEW.md) & [`CLAUDE.md`](CLAUDE.md) | **Code Review Rulebook & Multi-Agent Entrypoint**: Severity taxonomy (`Important`, `Security`, `Nit`, `Pre-existing`), `file:line` evidence requirement, 2-nit cap, 3-round convergence limit, and Claude/multi-agent entrypoint. |
| Direct push or local merge to `main` | **Rejected** by the `main_PR` ruleset. Land every change through a pull request. Never `git push` to `main`. Never `git merge` a feature branch into local `main`. |
| Git tooling | `gh-mcp` is gone. Commit, push, and open pull requests with `git` and `gh` on a feature branch. |

---

## 3. Task Routing (Read Before Editing)

Before modifying code, manifests, or scripts, read the corresponding domain documents listed below:

- **Constitutional invariants, admission rules, or $1/n$ resource budgeting (`scripts/ci/platform-preflight.py`, `clusters/*/capacity.yaml`, `deploy/platform/governance/`)**:
  - [`CONSTITUTION.md`](CONSTITUTION.md)
  - [`contracts/CONTRACT_ISOLATION_BUDGET.md`](contracts/CONTRACT_ISOLATION_BUDGET.md)
  - [`ARCHITECTURE.md`](ARCHITECTURE.md) (§3.4)
  - [`docs/designs/spec004-flux-gitops-reconciliation.md`](docs/designs/spec004-flux-gitops-reconciliation.md) (preflight & manual-change contracts)

- **CNI Networking, Cilium eBPF Datapath, `CiliumNetworkPolicy`, or Hubble Observability (`deploy/platform/cni/`, `deploy/platform/vault/network-policy.yaml`, `scripts/ops/open-hubble-ui.sh`)**:
  - [`docs/designs/spec010-cilium-hubble-observability.md`](docs/designs/spec010-cilium-hubble-observability.md)

- **Authentication Gateway (`gateway/`), Keycloak (`deploy/platform/identity/`), OIDC redirects, session validation, or online logout**:
  - [`contracts/CONTRACT_AUTH_DOOR.md`](contracts/CONTRACT_AUTH_DOOR.md)
  - [`docs/architecture-auth-routing.md`](docs/architecture-auth-routing.md)
  - [`docs/auth-gitops-faq.md`](docs/auth-gitops-faq.md)
  - [`docs/project-auth-verification.md`](docs/project-auth-verification.md)
  - [`docs/designs/spec001-project-platform.md`](docs/designs/spec001-project-platform.md), [`spec006-separate-project-auth.md`](docs/designs/spec006-separate-project-auth.md), & [`spec009-host-scoped-shared-auth.md`](docs/designs/spec009-host-scoped-shared-auth.md)

- **Edge TLS, cert-manager, Let's Encrypt, or Traefik `IngressRoute` / `TLSStore` (`deploy/platform/tls/`, `deploy/platform/ingress/`, `deploy/platform/cert-manager/`)**:
  - [`contracts/CONTRACT_TLS_INGRESS.md`](contracts/CONTRACT_TLS_INGRESS.md)
  - [`docs/tls-certificates.md`](docs/tls-certificates.md)
  - [`docs/designs/spec008-platform-tls-termination.md`](docs/designs/spec008-platform-tls-termination.md)

- **OpenBao Cluster Vault (`deploy/platform/vault/`), Database (`deploy/platform/database/`), Vault Proxies (`services/vault-proxies/`), or credential rotation/backup (`scripts/vault/vault-*.sh`)**:
  - [`contracts/CONTRACT_DATABASE.md`](contracts/CONTRACT_DATABASE.md)
  - [`docs/spec002-vault-guide.md`](docs/spec002-vault-guide.md)
  - [`docs/designs/spec002-internal-cluster-vault.md`](docs/designs/spec002-internal-cluster-vault.md) & [`spec005-post-vault-automation.md`](docs/designs/spec005-post-vault-automation.md)

- **FluxCD GitOps reconciliation layers (`clusters/gke/`, `clusters/local-k3s/`, `clusters/vps-k3s/`), drift recovery, or break-glass operations**:
  - [`docs/operations-runbook.md`](docs/operations-runbook.md)
  - [`docs/designs/spec004-flux-gitops-reconciliation.md`](docs/designs/spec004-flux-gitops-reconciliation.md)

- **Host VM preparation & K3s Ansible bootstrap (`bootstrap/`)**:
  - [`docs/bootstrap-scope.md`](docs/bootstrap-scope.md)
  - [`docs/designs/spec003-minimal-vm-bootstrap.md`](docs/designs/spec003-minimal-vm-bootstrap.md)

- **Cluster Debugging & Read-Only Live Inspection (`services/debug-mcp/`, `scripts/mcp/`, `.mcp.json`)**:
  - [`.agents/rules/cluster-debug-mcp.md`](.agents/rules/cluster-debug-mcp.md) (MCP server first; no CLI fallback)
  - [`.agents/skills/debug-mcp-session/SKILL.md`](.agents/skills/debug-mcp-session/SKILL.md)

- **Platform Observability, Structured Log Contract, Fluent Bit & VictoriaLogs (`deploy/platform/observability/`, `scripts/ops/open-victorialogs-ui.sh`, `scripts/ops/open-observe.sh`)**:
  - [`contracts/CONTRACT_LOG_SCHEMA.md`](contracts/CONTRACT_LOG_SCHEMA.md)
  - [`docs/designs/spec011-project-log-contract.md`](docs/designs/spec011-project-log-contract.md)

- **GKE Platform Migration & Portable Overlays**:
  - [`docs/designs/spec012-gke-platform-migration.md`](docs/designs/spec012-gke-platform-migration.md)

- **Hosted Tenant Workloads (`deploy/projects/{pn,health,blog}/`, `clusters/*/projects/`), probes, or browser API CORS**:
  - To update project image pins from GHCR, Actions, commit, or digest links, use the [`update-project-images`](.agents/skills/update-project-images/SKILL.md) skill; it validates the images and opens one PR per project.
  - New images arrive as `image-bump` issues opened via [`scripts/images/image-bump-request.py`](scripts/images/image-bump-request.py); see [`docs/image-bump-dispatch.md`](docs/image-bump-dispatch.md). A cloud session decides each issue with the [`image-bump-decision`](.agents/skills/image-bump-decision/SKILL.md) skill: Allow opens one pin PR with `Closes #<issue>`, Disallow closes the issue.
  - [`DEPENDENCIES.md`](DEPENDENCIES.md) (§5 Hosted Tenant Project Contracts)
  - [`docs/project-auth-verification.md`](docs/project-auth-verification.md)
  - [`docs/designs/spec006-separate-project-auth.md`](docs/designs/spec006-separate-project-auth.md) & [`spec007-pn-readiness-restart.md`](docs/designs/spec007-pn-readiness-restart.md)

---

## 4. Non-Negotiable Engineering Rules

1. **Zero Third-Party Go Dependencies**: [`gateway/`](gateway/) and [`services/vault-proxies/`](services/vault-proxies/) MUST build with the Go `1.22` standard library only. Never add external modules to `go.mod`.
2. **Zero Plaintext Secrets in Git or Pods**: Never commit secrets or mount backend credentials into application pods via Kubernetes `Secret` objects or env vars. The **only** permitted Kubernetes TLS Secrets are edge certificate keys in `platform` (`auth-tls`, `pn-tls`) and ACME account keys in `cert-manager` (Constitution Amendment 2.2.0).
3. **Platform-Owned TLS Only**: Project namespaces (`proj-*`) MUST NOT contain `Certificate`, `Issuer`, `TLSStore`, `TLSOptions`, or TLS `Secret` resources, and project `IngressRoute` manifests MUST NOT set `tls.secretName`.
4. **Restricted Pod Security & Guaranteed QoS**: All project containers MUST run non-root (`runAsNonRoot: true`), drop `ALL` capabilities, disable service-account token auto-mounting, use `ClusterIP` services only, and declare explicit `requests == limits` fitting within their $1/n$ project budget.
5. **Immutable Image References**: Third-party images MUST use pinned exact version tags (never `:latest` or floating tags); hosted project images (`deploy/projects/pn/`) MUST use immutable `@sha256:...` digests.
6. **Probe Separation & Browser CORS**: Dependent frontend/backend workloads MUST separate `startupProbe` (initial cluster hop to backend), `readinessProbe` (continuous cluster hop / disconnect signal), and `livenessProbe` (process-local only), declare `restartPolicy: Always`, and include `PUBLIC_APP_URL` inside backend `ALLOWED_ORIGINS`.
7. **Single-Copy Ingress Allowlist**: Public auth routes live only in [`deploy/platform/ingress/ingress-allowlist.yaml`](deploy/platform/ingress/ingress-allowlist.yaml). Flux `postBuild` substitution is permitted only on the `ingress` layer for `AUTH_HOST`.
8. **Mandatory Architecture Handbook Synchronization & Multi-Agent Hook Gate**: Whenever any file under `deploy/`, `clusters/`, `gateway/`, `services/`, `bootstrap/`, `contracts/`, `docs/designs/` (excluding `*-draft.md`), `CONSTITUTION.md`, `scripts/ci/platform-preflight.py`, `scripts/ci/render-invariants.py`, `ARCHITECTURE.md`, or `DEPENDENCIES.md` is modified, [`docs/platform-architecture.html`](docs/platform-architecture.html) MUST be updated in the same change to keep topology nodes, protocol flows, CNI/eBPF rules, Gateway allow/block scenarios, Flux DAG layers, OSS versions, and $1/n$ budget numbers synchronized. This rule is enforced automatically by [`scripts/hooks/check-arch-doc-sync.py`](scripts/hooks/check-arch-doc-sync.py), [`.githooks/pre-commit`](.githooks/pre-commit), and [`scripts/hooks/universal-agent-hook.py`](scripts/hooks/universal-agent-hook.py) across Antigravity ([`.agents/hooks.json`](.agents/hooks.json)), Claude Code ([`.claude/settings.json`](.claude/settings.json)), OpenAI Codex ([`.codex/hooks.json`](.codex/hooks.json)), Oh-my-pi ([`.omp/extensions/arch-doc-sync.ts`](.omp/extensions/arch-doc-sync.ts)), OpenCode ([`.opencode/plugins/arch-doc-sync.js`](.opencode/plugins/arch-doc-sync.js)), Grok Build ([`.grok/hooks.json`](.grok/hooks.json)), and Cursor ([`.cursor/hooks.json`](.cursor/hooks.json)).
9. **MCP-First Cluster Debugging & No Agent CLI Fallback**: Agents MUST call the registered `nacfson-debug` MCP server tools first ([`.mcp.json`](.mcp.json), [`opencode.json`](opencode.json), [`.agents/rules/cluster-debug-mcp.md`](.agents/rules/cluster-debug-mcp.md)) for live cluster inspection, ask the operator to start an ephemeral session via `sudo ./scripts/mcp/mcp-session.sh start <target> --ttl 1h` if stopped, and never fall back to direct Kubernetes/cloud-console terminal CLIs or inline `ALLOW_CLUSTER_CLI=1` bypasses.
10. **Network-Bounded & Cost-Efficient HTTP/API Serving**: Read-mostly HTTP/status services (such as [`services/status-page/`](services/status-page/)) MUST pre-build immutable response payloads (`[]byte` + pre-gzip + strong `ETag`) on background state updates and serve O(1) from RAM (`atomic.Pointer`), split minimal live polling payloads from slow-changing historical rollups (gated by `history_etag`), serve public read-only routes with conditional `ETag`/`304 Not Modified` + `Vary: Accept-Encoding` instead of `no-store` (isolating cache keys from `Host`/untrusted headers; keeping `no-store` for probes/auth/private routes), and cap or paginate public collection sizes so worst-case disk retention cannot cause egress spikes or OOMs under tight pod budgets.

---

## 5. Verification & Quality Gates

Run the relevant validation commands after making changes:

```bash
# 1. Go Auth Gateway unit & contract tests
(cd gateway && go test -v ./... && go vet ./...)

# 2. Go Vault Proxies build & vet check
(cd services/vault-proxies && go test -v ./... && go vet ./...)

# 3. Platform preflight unit tests (1/n budget, QoS, isolation, door & TLS rules)
python3 -m unittest discover tests/preflight

# 3b. Agent session-start git fetch tests (throttle, fail-open, no working-tree changes)
python3 -m unittest discover tests/hooks

# 3c. Observability log contract & skill tests
python3 -m unittest discover tests/observability
python3 -m unittest discover tests/skills

# 3d. Vault Terraform and policy tests
python3 -m unittest discover tests/vault

# 4. Full Kustomize render, kubeconform schema validation & preflight gate (gke)
./scripts/ci/render-validate.sh gke

# 5. Canonical Architecture Handbook synchronization & invariant check
python3 scripts/hooks/check-arch-doc-sync.py --worktree

# 6. Multi-Agent Review Cycle verification, risk classification, eval suite & fast rollback
python3 -m unittest discover tests/review_cycle
python3 scripts/hooks/review-cycle.py verify --scope staged
python3 scripts/hooks/review-cycle.py classify-risk --scope branch
python3 scripts/hooks/review-cycle.py eval
./scripts/optional/ops/rollback-change.sh --dry-run HEAD
```

Before `git commit`, classify the staged diff (`python3 scripts/hooks/review-cycle.py classify-risk --scope staged`) and ask the user to choose **`Skip`**, **`Quick`** (1 hunter), **`Standard`** (2 hunters), or **`Deep`** (4 hunters) for the [`code-review`](.agents/skills/code-review/SKILL.md) skill, stating an explicit recommended level with a brief reason based on risk tier and diff scope (`Low` → `Quick` or `Skip` for trivial docs/chore diffs; `Medium` → `Standard`; `High` → `Deep`, or `Standard` for small focused diffs). If they choose a review level, run only that level's subagents (skipping Stage 2 `finding-verifier` when Stage 1 returns 0 candidate findings) and let the skill set `"pipeline": "code-review"` and `"review_level"`. The agent hooks deny the commit until `"pipeline": "code-review"` is present and name the skill. They check the field; they do not detect a forged field. If they choose `Skip`, commit with `SKIP_REVIEW_GATE=1` and add `Review: skipped at the user's request.` to the commit message. Never skip without that explicit answer. An answer covers one commit only; ask again for the next commit.

