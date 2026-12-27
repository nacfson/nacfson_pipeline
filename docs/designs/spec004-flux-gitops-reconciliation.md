# Spec 004: Flux GitOps Reconciliation & Cluster Governance

- **Author:** nacfson
- **Date:** 2026-10-03
- **Status:** Implemented (Live verified end-to-end on `local-k3s`; extended for GKE in [Spec 012](./spec012-gke-platform-migration.md))

---

## Overview

[Spec 001](./spec001-project-platform.md) deferred continuous in-cluster GitOps reconciliation to a later phase, relying instead on operator-run manual ordering scripts (`apply-release.sh`, `rollback-release.sh`, `preflight-budget.sh`) and a `.deploy-baseline` file. This specification replaces that manual release path with **in-cluster pull-based GitOps using Flux v2.9.5** (`source-controller` and `kustomize-controller` v1.9.5 only) paired with **cluster-side manual-change blocking via Kubernetes `ValidatingAdmissionPolicy`** and **CI pre-merge gating (`render-validate` + `platform-preflight`)**.

Key architectural mechanisms:
- **9-Layer Dependency DAG (`clusters/<env>/layers.yaml` + `clusters/<env>/projects/`):** Separates `governance` → `vault` → `vault-proxies` & `database` → `identity` → `ingress`, and `governance` → `project-boundaries` → `projects` → `proj-<id>`, ensuring sealed OpenBao blocks downstream layers (`Ready=False`) without crash-looping, and project layers apply strictly under project-scoped `ServiceAccount` impersonation (`pn-reconciler`) without `targetNamespace`.
- **Automated Stage 4 Bootstrap (`bootstrap/tasks/reconciler.yml`):** Extends [Spec 003](./spec003-minimal-vm-bootstrap.md) to install Flux idempotently after K3s readiness (skipping if already present so Git remains authoritative for Flux upgrades).
- **Zero-Secret Public Git Pull & Strict `postBuild` Ban (`R2`, `R3`):** Flux pulls `https://github.com/nacfson/nacfson_pipeline` anonymously (`no secretRef`), forbids `spec.postBuild` substitution everywhere (which otherwise corrupts `${VAULT:...}` and shell `${...}` references) **with one narrow CI-guarded exception**: `ingress` may declare `postBuild.substitute.AUTH_HOST` only.
- **Cluster-Side Write Prevention (`R16`) & Break-Glass (`R14`):** Two `ValidatingAdmissionPolicy` rules in `governance` block manual writes across managed namespaces and cluster-scoped kinds—even from `system:masters`—unless performed by Flux, a project reconciler, Kubernetes/K3s control-plane identities, or deliberate `platform:break-glass` impersonation over node SSH. Operator workstations hold only a 24-hour read-only kubeconfig (`governance/operator-readonly`).

---

## The Problem

1. **Drift & Incomplete Manual Scripts:** Manual `apply-release.sh` omitted components (`vault`, PVCs, init jobs), left manual edits live indefinitely, and allowed workstation admin kubeconfigs to bypass Git truth.
2. **Silent Corruption from Naive GitOps Templating:** Running Flux `postBuild` variable substitution across `deploy/` silently rewrote Keycloak's `${VAULT:keycloak_db_password}` to `null` and blanked 23 shell `${...}` variables across `postgres-init-job` and backup CronJobs.
3. **Bootstrap Deadlock & Sealed Vault Loops:** Applying project `Kustomization`s in `layers.yaml` before `project-boundaries` creates the namespace causes server-side dry-run failure, while OpenBao's legacy readiness/liveness probes reported sealed pods as `Ready` and restarted them every ~75s during manual unseal.
4. **Unenforced Manual-Change Ban:** Drift correction alone leaves undeclared objects running and manual edits live up to the reconciliation interval.

---

## Goals

- Deliver merged changes on `main` automatically within `<= 5 minutes` with zero cluster commands (`FR-001`, `FR-005`, `SC-002`).
- Bring up a clean VM end-to-end via [Spec 003](./spec003-minimal-vm-bootstrap.md) bootstrap + `vault-init.sh` unseal in strict dependency order, with idempotent bootstrap reruns and Git-driven Flux self-upgrades (`FR-002`, `FR-004`, `SC-001`).
- Correct drift and prune removed objects within `<= 10 minutes` while permanently protecting PVCs and data-holding namespaces (`kustomize.toolkit.fluxcd.io/prune: disabled`) even if an entire layer is removed (`FR-005`, `FR-006`, `SC-003`, `SC-004`).
- Enforce pre-merge CI rendering (`flux build --dry-run`), `kubeconform` schema validation, `platform-preflight.py` ($1/n$ budget, QoS, isolation, memory freeze), and full-repo `gitleaks` secret scanning before merge to `main` (`FR-010`, `FR-012`, `SC-006`, `SC-009`).
- Isolate project workload reconciliation under namespace-scoped RBAC (`pn-reconciler`) so projects cannot alter namespaces, quotas, network policies, or RBAC (`FR-011`, `SC-007`).
- Enforce cluster-side rejection of manual changes (`ValidatingAdmissionPolicy`) with deliberate SSH break-glass impersonation and read-only workstation access (`FR-015`, `FR-016`, `SC-011`).
- Retire manual release scripts (`apply-release.sh`, `rollback-release.sh`, `preflight-budget.sh`, `deploy/environments/`) (`FR-014`).

---

## Non-Goals

- **Extra Flux Controllers or Image Automation:** `helm-controller`, `notification-controller`, and image-update automation are excluded to stay within the `<= 256 MiB` memory limit (`SC-008`) and avoid Git write tokens in-cluster.
- **In-Cluster Secrets or SOPS:** Flux stores, decrypts, and delivers zero secrets (`FR-009`); OpenBao remains sole secret authority.
- **Management / Multi-Cluster Hub Topologies:** One independent Flux instance per cluster.
- **Webhook-Based Admission Controllers (Kyverno / Gatekeeper):** Excluded to avoid extra RAM and webhook outage fail-open/fail-closed deadlocks.

---

## Key Decisions & Clarifications

### Clarification Session (2026-10-03)
- **Repository Access:** Public GitHub repository pulled anonymously over HTTPS (`no secretRef`); full Git history scanned with `gitleaks` and SOPS-encrypted credentials in commit `be85073` rotated before publication.
- **Reconciler Installation:** Installed automatically as Stage 4 of [Spec 003](./spec003-minimal-vm-bootstrap.md) bootstrap, skipped if Flux deployments already exist. Vault init/seeding/unseal stay manual.
- **Manual Cluster Changes:** Actively **blocked** at the API server via `ValidatingAdmissionPolicy` unless using deliberate `platform:break-glass` impersonation; workstation kubeconfigs are strictly read-only.

### Architectural Decisions (`R1`–`R18` & Pre-Implementation Analysis Resolutions)

- **R1 (Components):** Flux `v2.9.5` with only `source-controller` (`v1.9.5`) and `kustomize-controller` (`v1.9.5`) in `flux-system`.
- **R2 (Source):** `GitRepository` `flux-system/flux-system` tracking `https://github.com/nacfson/nacfson_pipeline` (`branch: main`, `interval: 1m`, `ignore` everything except `/clusters/` and `/deploy/`, no `secretRef`).
- **R3 (`postBuild` Ban + Narrow `AUTH_HOST` Amendment):** `spec.postBuild` is **forbidden** across all layers because dry-run proof showed it corrupted 23 `${...}` occurrences across 5 files (turning `KC_DB_PASSWORD: "${VAULT:keycloak_db_password}"` into `null` and blanking shell `${VAULT_TOKEN}`/`${VAULT_ADDR}`). **Amendment:** Layer `ingress` alone may declare `postBuild.substitute.AUTH_HOST` (non-empty, no `substituteFrom`) for `Host(\`${AUTH_HOST}\`)` in `public-auth-allowlist` (preventing route-list patch drift), guarded by `render-invariants.py` Invariants 1 and 9. *Known limitation:* `keycloak-realm-config` hosts remain unpatched at this stage due to inline 95-line JSON alongside `${VAULT:...}` placeholders.
- **R4 (Layer Graph):** 9 Flux `Kustomization`s (`8` in `clusters/<env>/layers.yaml`, `proj-pn` in `clusters/<env>/projects/proj-pn.yaml`); `vault-proxies` split from `vault` so unpublished proxy images do not block `database`/`identity`.
- **R5 (OpenBao Probe Split):** Readiness set to `/v1/sys/health?standbyok=true` (sealed = `503` NotReady, uninitialized = `501`); liveness set to `/v1/sys/health?standbyok=true&sealedcode=204&uninitcode=204` so sealed pods do not restart during manual unseal.
- **R6 (Prune Protection):** `kustomize.toolkit.fluxcd.io/prune: disabled` on all data PVCs and namespaces (`identity`, `vault`, `proj-pn`, `platform`, `governance`). `data-openbao-0` (`volumeClaimTemplate`) stays outside Flux inventory with `Retain`.
- **R7 (Immutable Jobs):** `kustomize.toolkit.fluxcd.io/force: enabled` on `Job identity/postgres-init-job` (no `ttlSecondsAfterFinished`, avoiding periodic re-runs).
- **R8 (Project-Scoped Reconciliation):** `proj-pn` Kustomization lives in `proj-pn`, impersonates `serviceAccountName: pn-reconciler` (scoped by `Role` to `deployments`, `services`, `configmaps`, `traefik.io/ingressroutes`), uses cross-namespace `sourceRef`, and omits `targetNamespace` so cross-namespace declarations fail RBAC loudly instead of being silently rewritten.
- **R9 (Protected `main` & CI Gate):** `.github/workflows/gitops.yaml` runs `render-validate (<env>)` and `platform-preflight (<env>)` per environment alongside `secret-scan.yaml` and `lint.yaml`.
- **R10 (Bootstrap Stage 4 & Self-Management):** `bootstrap/tasks/reconciler.yml` applies `clusters/<env>/flux-system/` only when absent; afterwards Flux reconciles its own manifests from `main`.
- **R11 (Controller Budgets):** `source-controller` (`50m/500m`, `64Mi/128Mi`) and `kustomize-controller` (`100m/500m`, `64Mi/128Mi`), contributing `150m` CPU request and `256 MiB` memory limit to `platformReservation`.
- **R12 (Governance Namespaces):** Explicit `namespace: governance` added to `default-deny-all` and `project-sa-template`.
- **R13 (Retirement & Spec Sync):** Removed `apply-release.sh`, `rollback-release.sh`, `preflight-budget.sh`, `deploy/kustomization.yaml`, `deploy/environments/`, and `.deploy-baseline`; rewrote `docs/operations-runbook.md` and synced baseline docs.
- **R14 (Break-Glass & Read-Only Workstation):** Workstation uses `governance/operator-readonly` bound to `view` + `operator-diagnostics` with a 24h token (`scripts/ops/operator-kubeconfig.sh`). Emergency/manual writes require node SSH with `--as=break-glass:<operator> --as-group=platform:break-glass` (`ClusterRoleBinding platform-break-glass` → `cluster-admin`).
- **R15 (Intervals):** `GitRepository` `1m`; layer `Kustomization`s `interval: 5m`, `retryInterval: 1m`, `timeout: 5m`; root `flux-system` `10m`.
- **R16 (`ValidatingAdmissionPolicy`):** Built-in `admissionregistration.k8s.io/v1` policies (`gitops-managed-namespaces`, `gitops-managed-cluster-kinds`) reject non-allowlisted CREATE/UPDATE/DELETE requests (`failurePolicy: Fail`, `validationActions: [Deny]`), including `system:masters`.
- **R17 (Bootstrap Scope Amendment):** Extended [Spec 003](./spec003-minimal-vm-bootstrap.md) to 4 inputs (`+ gitops_environment`) and updated `next_action` to point to `vault-init.sh` + Flux.
- **R18 & Analysis `I1` (Project Layer Ordering):** Project `Kustomization`s live in `clusters/<env>/projects/` applied by `projects` (`dependsOn: project-boundaries`, `wait: false`) rather than `layers.yaml`, preventing server-side dry-run deadlock when `proj-pn` namespace does not yet exist on a clean cluster.
- **Accepted Transitional Gaps (`D2`, `D5`):** Initial VPS deployment gated against `local-k3s` until `clusters/vps-k3s/capacity.yaml` is measured (`D2`); three unpublished project-built `:latest` images temporarily exempted until image-publishing CI lands (`D5`, subsequently resolved via `@sha256` digests).

---

## Technical Plan (Architecture)

### 1. Data Model & Entities (`data-model.md`)

```mermaid
erDiagram
    ENVIRONMENT_ENTRYPOINT ||--|| DEPLOYMENT_SOURCE : "tracks"
    ENVIRONMENT_ENTRYPOINT ||--|{ RECONCILIATION_LAYER : "declares"
    ENVIRONMENT_ENTRYPOINT ||--|| CAPACITY_MEASUREMENT : "gated by"
    RECONCILIATION_LAYER }o--o{ RECONCILIATION_LAYER : "dependsOn"
    RECONCILIATION_LAYER ||--|| RECONCILIATION_STATUS : "reports"
    RECONCILIATION_LAYER |o--o| PROJECT_RECONCILIATION_IDENTITY : "impersonates"
    PROJECT_RECONCILIATION_IDENTITY }|--|| RECONCILIATION_LAYER : "owned by project-boundaries"
    RECONCILIATION_LAYER ||--o| MANUAL_CHANGE_POLICY : "governance applies"
    MANUAL_CHANGE_POLICY ||--o{ BREAK_GLASS_IDENTITY : "allows"
    MANUAL_CHANGE_POLICY ||--o{ OPERATOR_READONLY_IDENTITY : "denies writes"
```

- **Capacity Measurement (`clusters/<env>/capacity.yaml`, preflight input only—never applied):**
  `environment` (must match directory name), `nodeName`, `observedAt` (RFC 3339), `allocatable.{cpuMillicores, memoryMib}` (observed via `kubectl get node`), and `systemReserved.{cpuMillicores, memoryMib}` (sum of live requests of K3s `kube-system` bundled pods).

---

### 2. Reconciliation Layers Contract (`contracts/reconciliation-layers.md`)

```mermaid
flowchart TD
    root["flux-system (root, path ./clusters/env)"] --> gov["governance"]
    gov --> vault["vault"]
    vault --> vp["vault-proxies"]
    vault --> db["database"]
    db --> idn["identity"]
    idn --> ing["ingress"]
    gov --> pb["project-boundaries"]
    pb --> prj["projects (applies clusters/env/projects)"]
    prj -. creates .-> pn["proj-pn (ns proj-pn, SA pn-reconciler)"]
    pb --> pn
    ing --> pn
    vp --> pn
```

| Layer | Namespace | Declared In | `spec.path` | `dependsOn` | Impersonates |
|---|---|---|---|---|---|
| `governance` | `flux-system` | `layers.yaml` | `./deploy/platform/governance` | none | controller |
| `vault` | `flux-system` | `layers.yaml` | `./deploy/platform/vault` | `governance` | controller |
| `vault-proxies` | `flux-system` | `layers.yaml` | `./deploy/platform/vault-proxies` | `vault` | controller |
| `database` | `flux-system` | `layers.yaml` | `./deploy/platform/database` | `vault` | controller |
| `identity` | `flux-system` | `layers.yaml` | `./deploy/platform/identity` | `database` | controller |
| `ingress` | `flux-system` | `layers.yaml` | `./deploy/platform/ingress` | `identity` | controller |
| `project-boundaries` | `flux-system` | `layers.yaml` | `./deploy/projects/pn/boundary` | `governance` | controller |
| `projects` | `flux-system` | `layers.yaml` | `./clusters/<env>/projects` | `project-boundaries` | controller |
| `proj-pn` | `proj-pn` | `projects/proj-pn.yaml` | `./deploy/projects/pn/workloads` | `flux-system/project-boundaries`, `flux-system/ingress`, `flux-system/vault-proxies` | `pn-reconciler` |

- **Common `Kustomization` Spec:** `interval: 5m`, `retryInterval: 1m`, `timeout: 5m`, `prune: true`, `wait: true` (except `projects` `wait: false`; on `clusters/gke/`, `vault`, `database`, and `observability` use `wait: false` with explicit `healthChecks` because GKE `standard-rwo` `WaitForFirstConsumer` PVCs for backup CronJobs remain `Pending`).
- **Required Object Annotations:** `kustomize.toolkit.fluxcd.io/prune: disabled` on Namespaces (`identity`, `platform`, `governance`, `vault`, `proj-pn`) and PVCs (`postgres-data-postgres-0`, `postgres-backup-pvc`, `openbao-backup-pvc`); `kustomize.toolkit.fluxcd.io/force: enabled` on `Job identity/postgres-init-job` (with explicit `100m`/`128Mi` bounds on `init-db`).
- **Environment Inline Patch Targets:** `Deployment identity/gateway` (`COOKIE_DOMAIN`), `IngressRoute platform/public-auth-allowlist` (`spec.routes[0..2].match` via `AUTH_HOST`), `IngressRoute proj-pn/project-pn-ingress` (`spec.routes[0..1].match`), `Deployment proj-pn/pn-backend` (`CENTRAL_AUTH_URL`).
- **9 CI Invariants (`scripts/ci/render-invariants.py`):**
  1. No `spec.postBuild` except `ingress` (`postBuild.substitute.AUTH_HOST` only, non-empty, no `substituteFrom`).
  2. No `GitRepository` `spec.secretRef`, and every URL starts with `https://`.
  3. Every rendered namespaced object has an explicit `metadata.namespace`.
  4. Every layer passes `flux build kustomization --dry-run` (CLI 2.9.5) and strict `kubeconform`.
  5. Every required `prune: disabled` / `force: enabled` annotation is present in rendered output.
  6. Project layers live only under `clusters/<env>/projects/` (never `layers.yaml`), set `serviceAccountName`, omit `targetNamespace`, and render only `Deployment`, `Service`, `ConfigMap`, or `IngressRoute` in their own namespace.
  7. Rendered `${` count equals source count per layer (except resolved `${AUTH_HOST}` in `ingress`).
  8. All 5 manual-change policy invariants hold.
  9. No rendered `IngressRoute` `match` contains unresolved `${` or empty `Host()`.

---

### 3. `platform-preflight` CI Contract (`contracts/platform-preflight.md`)

- **Workflow (`.github/workflows/gitops.yaml`):** Matrix over `env`, running `render-validate (<env>)` and `platform-preflight (<env>)` on every PR and push to `main`.
- **Invocation:** `python scripts/platform-preflight.py --environment <env> --candidate <file> --baseline <file> --capacity clusters/<env>/capacity.yaml [--json]`
- **Ordered Validation Rules (first failure wins; exit `0` = `PASSED`, `1` = rejected, `2` = parse/usage error fail-closed):**
  1. `capacity.yaml` exists, parses, `environment` matches, all values `> 0` → `REJECTED_NO_MEASUREMENT`.
  2. Isolation in project namespaces (skipped inside `PLATFORM_NAMESPACES` = `flux-system`, `platform`, `vault`, `identity`, `governance`, `kube-system`, `cert-manager`, `observability`): no `NodePort`/`LoadBalancer` Service, no `hostPath`, no `hostNetwork`/`hostPID`/`hostIPC`, no `privileged: true`, no `allowPrivilegeEscalation: true`, `automountServiceAccountToken` strictly `false` on pods, capabilities `add` only `NET_BIND_SERVICE` → `REJECTED_ISOLATION`.
  3. Every container and initContainer in **project** layers has CPU & memory `requests == limits` → `REJECTED_QOS`.
  4. Every container in **all** rendered layers (including Flux controllers) declares CPU & memory requests and limits → `REJECTED_UNBOUNDED`.
  5. Memory freeze: candidate project container memory limit `>=` merge-base baseline memory limit → `REJECTED_MEMORY_SHRINK`.
  6. Budget: each project's peak footprint `<= slice` (0 projects passes cleanly) → `REJECTED_OVER_BUDGET`.
- **Formulas:**
  ```text
  platformReservation.cpu = systemReserved.cpu + Σ cpu requests (platform layers + flux-system)
  platformReservation.mem = systemReserved.mem + Σ memory LIMITS (platform layers + flux-system)
  appCapacity             = allocatable - platformReservation   (<= 0 => REJECTED_NO_MEASUREMENT)
  slice                   = appCapacity / projectCount          (projectCount == 0 => appCapacity)
  projectPeak             = Σ Deployments perPod * (replicas + maxSurge)   # maxSurge default 25% ceil; Recreate => 0
                          + Σ StatefulSets perPod * replicas
                          + Σ Jobs perPod * parallelism
                          + Σ CronJobs perPod * (concurrencyPolicy == Allow ? 2 : 1)
  perPod                  = Σ container requests + max(initContainer requests)
  ```
- **JSON Output & Fixtures (`tests/preflight/`):** Superset of [Spec 001](./spec001-project-platform.md) `preflight-budget.json` adding `projects[]` and `violations[]`; 10 mandatory fixtures covering valid render, zero projects, missing/zero capacity, `NodePort`, `hostPath`, `requests != limits`, unbounded platform container, memory shrink, over-budget replicas, and malformed YAML (`exit 2`).
- **Branch Protection:** Requires `render-validate`, `platform-preflight`, `Scan for Leaked Secrets (Gitleaks)`, `lint`, and `bootstrap-syntax`, plus up-to-date branch and 1 approving review.

---

### 4. Manual-Change Policy Contract (`contracts/manual-change-policy.md`)

- **Manifests (`deploy/platform/governance/`):**
  - `manual-change-policy.yaml`: `ValidatingAdmissionPolicy` `gitops-managed-namespaces` (all namespaced resources on `CREATE`, `UPDATE`, `DELETE` for `namespaceSelector` `kubernetes.io/metadata.name` ∈ `{default, flux-system, governance, identity, platform, vault, proj-pn}`—never `kube-system`, `kube-public`, `kube-node-lease`) and `gitops-managed-cluster-kinds` (`namespaces`, `customresourcedefinitions`, `clusterroles`, `clusterrolebindings`, `validatingadmissionpolicies`, `validatingadmissionpolicybindings`, `validatingwebhookconfigurations`, `mutatingwebhookconfigurations`). `GET`/`LIST`/`WATCH`/`CONNECT` (`exec`, `attach`, `port-forward`, `proxy`) are never matched.
  - `break-glass-rbac.yaml`: `ClusterRoleBinding` `platform-break-glass` binding `Group platform:break-glass` → `cluster-admin`.
  - `operator-access.yaml`: `ServiceAccount` `governance/operator-readonly` (`automountServiceAccountToken: false`), `ClusterRoleBinding` `operator-readonly-view` → `view`, plus `ClusterRole` `operator-diagnostics` (nodes, metrics, port-forward).
- **Allow Rules (identical in both policies unless noted; `failurePolicy: Fail`, `validationActions: [Deny]`):**
  1. `username` starts with `system:serviceaccount:flux-system:`.
  2. `username == system:serviceaccount:proj-pn:pn-reconciler` (extended per project).
  3. K8s control plane (`system:serviceaccount:kube-system:*`, `system:node:*`, `system:kube-controller-manager`, `system:kube-scheduler`, `system:apiserver`).
  4. Observed K3s internal supervisor/controller users.
  5. `groups` contains `platform:break-glass`.
  6. `pods` `DELETE` (no subresource — enables pod restart).
  7. `pods/eviction` (node drain).
  8. `serviceaccounts/token` (short-lived token creation for `operator-readonly`).
  9. `gitops-managed-namespaces` only: `system:l7-lb-controller-neg` / `networking.gke.io` / `servicenetworkendpointgroups` (GKE NEG controller from [Spec 012](./spec012-gke-platform-migration.md)).
- **CI Invariants (checked by `render-invariants.py`):** Both bindings use `Deny` + `Fail`; `namespaceSelector` equals `{default, flux-system}` ∪ all `Namespace`s in `deploy/` (excluding `kube-system`/`kube-public`/`kube-node-lease`); `platform-break-glass` binds only `Group platform:break-glass`; `operator-readonly-view` binds only `view`.
- **Last-Resort Recovery:** If misconfigured policy blocks break-glass itself, node root restarts K3s with `--kube-apiserver-arg=disable-admission-plugins=ValidatingAdmissionPolicy`, deletes the bindings, fixes Git, and restarts normally.

---

### 5. Bootstrap Reconciler Stage Contract (`contracts/bootstrap-reconciler-stage.md`)

- **New Input:** `gitops_environment` (`local-k3s | vps-k3s`); controller preflight verifies `clusters/<gitops_environment>/flux-system/` exists.
- **Steps (`bootstrap/tasks/reconciler.yml`):**
  1. Set `current_stage: reconciler` and actionable remediation message.
  2. Detect `k3s kubectl -n flux-system get deployment source-controller kustomize-controller`; if `rc == 0`, set `reconciler_preexisting: true` and skip copy/apply.
  3. Copy `clusters/<env>/flux-system/` to `/var/lib/nacfson-bootstrap/flux-system/` (root, `0700`).
  4. Run `k3s kubectl apply --server-side -k /var/lib/nacfson-bootstrap/flux-system/`; on CRD-ordering failure, `kubectl wait --for=condition=Established crd --all --timeout=60s` and retry up to 3 attempts. (If denied by an already-active manual-change policy, fail with `"Reinstall under break-glass"`.)
  5. Verify `rollout status` (`--timeout=300s`) for `source-controller` and `kustomize-controller`.
  6. Record `readiness_outcomes.reconciler_ready: true`, append `'reconciler'` to `completed_stages`, and emit updated `next_action` instructing `vault-init.sh`.
- **Prohibitions:** Must never update/downgrade preexisting Flux, apply `deploy/` layers, export kubeconfig, or run under `--check`.

---

### 6. Operations Contract (`contracts/operations.md`)

Sanctioned operator workflows replacing manual scripts:
1. **Publication Precondition:** Rotate historical SOPS-encrypted credentials (`be85073`), pass `gitleaks git . --log-opts="--all"`, make repo public, enable branch protection.
2. **Capacity Measurement:** Observe `kubectl get node <n> -o jsonpath='{.status.allocatable}'` + live `kube-system` requests; commit `clusters/<env>/capacity.yaml` via PR.
3. **Install:** Run `ansible-playbook` with `-e k3s_version=v1.35.9+k3s1 -e gitops_environment=<env>`.
4. **Vault Unseal:** Run `scripts/vault/vault-init.sh` (`kubectl exec` is unmatched by admission policy); dependent layers converge automatically once `vault` becomes Ready.
5. **Read-Only Status:** `flux get kustomizations -A`, `flux get sources git -A`, `flux tree kustomization <layer>`, `flux events --for Kustomization/<layer>`.
6. **Deploy & Rollback:** PR → CI gates → review → merge (`main`); rollback via `git revert <sha>` PR.
7. **Break-Glass & Suspend/Resume:** `sudo k3s kubectl --as=break-glass:<operator> --as-group=platform:break-glass ...`; suspend/resume via `kubectl patch kustomization <layer> -n flux-system --type=merge -p '{"spec":{"suspend":true|false}}'`; all emergency changes must be reconciled back to Git.
8. **Deleting Protected Data:** Remove declarations from Git first, merge, then `kubectl delete` under break-glass.
9. **Flux Self-Upgrade:** Regenerate `gotk-components.yaml` with pinned `flux install --export`, update CI pin, merge PR.
10. **Workstation Kubeconfig:** `scripts/ops/operator-kubeconfig.sh` creates a 24h token for `governance/operator-readonly` (`can-i` verifies no Secrets/deployments/exec, yes nodes/metrics/port-forward).

---

### 7. Live Acceptance Findings (`validation.md`)

All CI gates (`10/10` preflight fixtures, `render-validate.sh`, `render-invariants.py`, secret scan) and all 11 Success Criteria (`SC-001`–`SC-011`) passed on `local-k3s` (`0.028s` `flux get kustomizations -A`, `66Mi` `kustomize-controller`, `21Mi` `source-controller`). Four real-world bugs discovered and fixed during live validation:
1. **OpenBao `IPC_LOCK` Conflict:** `Restricted` PSA forbids `IPC_LOCK` and OpenBao v2.0 dropped `mlock`; removed `IPC_LOCK` and `disable_mlock = false`.
2. **Missing `VAULT_ADDR` in `vault-init.sh`:** Explicit `VAULT_ADDR="http://127.0.0.1:8200"` added to prevent TLS attempts on plain HTTP loopback.
3. **CronJob PVC Deadlock:** `WaitForFirstConsumer` backup PVCs stayed `Pending` until first CronJob run; resolved via explicit `healthChecks` targeting `StatefulSet`s.
4. **CEL `request.subResource` Guard:** Direct access threw `no such key: subResource`; fixed with `has(request.subResource)` guard in `manual-change-policy.yaml`.

---

## Alternatives Considered

| Area | Alternative Evaluated | Pros | Cons / Reason for Rejection |
|---|---|---|---|
| **GitOps Engine** | Argo CD / Host `systemd` timer / CI push | Familiar UI or simple cron | Argo CD is heavier in RAM/components; host timers/CI push lack `dependsOn`/prune/health or require exposing the cluster API/admin kubeconfig externally (`R1`). |
| **Repo Auth** | SSH deploy key / GitHub App / OCI push | Supports private repos | Stores repository credentials in-cluster (Principle V exception) or adds OCI push pipeline (`R2`). |
| **Env Overrides** | `postBuild` everywhere + `$${...}` escaping or per-env overlays | Fewer patch lines | Silently corrupts `${VAULT:...}` and shell `${...}` variables; opt-out/escaping breaks on future edits (`R3`). |
| **Prune Safety** | `prune: false` on whole layers | Protects PVCs | Leaves deleted Deployments/Services orphaned (`FR-005`, `R6`). |
| **Project Scope** | `targetNamespace: proj-pn` | Forces namespace | Silently rewrites misplaced resources instead of rejecting cross-namespace attempts (`R8`). |
| **Admission Enforcement** | Kyverno / OPA Gatekeeper / RBAC-only | Rich policy languages | Extra pods/memory and webhook outage risk; RBAC alone cannot block `system:masters` (`R16`). |

---

## Non-Functional Requirements

- **Performance & Timing SLAs:** Merge-to-cluster `<= 5m` (`SC-002`); drift/prune/revert convergence `<= 10m` (`SC-003`–`SC-005`); status query `< 1m` (`0.028s` measured, `SC-010`).
- **Memory Budget:** Flux controllers capped at `128 MiB` limit each (`<= 256 MiB` total reservation, `SC-008`; measured `87 MiB` combined).
- **Security Residual Risk:** `kube-system` remains excluded from `ValidatingAdmissionPolicy` to preserve K3s control plane operation; mitigated by root-on-node SSH boundary and documented break-glass auditing.

---

## Implementation & Verification Reference

- **Live Consolidated Contracts:**
  - [`../../contracts/CONTRACT_ISOLATION_BUDGET.md`](../../contracts/CONTRACT_ISOLATION_BUDGET.md)
  - [`../../contracts/CONTRACT_DATABASE.md`](../../contracts/CONTRACT_DATABASE.md)
  - [`../../contracts/CONTRACT_AUTH_DOOR.md`](../../contracts/CONTRACT_AUTH_DOOR.md)
- **Cluster Entrypoints (`clusters/`):**
  - [`../../clusters/local-k3s/`](../../clusters/local-k3s/), [`../../clusters/vps-k3s/`](../../clusters/vps-k3s/), [`../../clusters/gke/`](../../clusters/gke/) (`kustomization.yaml`, `layers.yaml`, `capacity.yaml`, `flux-system/`, `projects/`)
- **Governance & Layer Manifests (`deploy/`):**
  - [`../../deploy/platform/governance/manual-change-policy.yaml`](../../deploy/platform/governance/manual-change-policy.yaml), [`../../deploy/platform/governance/break-glass-rbac.yaml`](../../deploy/platform/governance/break-glass-rbac.yaml), [`../../deploy/platform/governance/operator-access.yaml`](../../deploy/platform/governance/operator-access.yaml)
  - [`../../deploy/platform/vault/`](../../deploy/platform/vault/), [`../../deploy/platform/vault-proxies/`](../../deploy/platform/vault-proxies/), [`../../deploy/platform/database/`](../../deploy/platform/database/), [`../../deploy/platform/identity/`](../../deploy/platform/identity/), [`../../deploy/platform/ingress/`](../../deploy/platform/ingress/), [`../../deploy/projects/pn/`](../../deploy/projects/pn/)
- **Bootstrap Stage 4:**
  - [`../../bootstrap/bootstrap.yml`](../../bootstrap/bootstrap.yml), [`../../bootstrap/tasks/preflight.yml`](../../bootstrap/tasks/preflight.yml), [`../../bootstrap/tasks/reconciler.yml`](../../bootstrap/tasks/reconciler.yml)
- **CI Gates, Scripts & Tests:**
  - [`../../.github/workflows/gitops.yaml`](../../.github/workflows/gitops.yaml), [`../../.github/workflows/secret-scan.yaml`](../../.github/workflows/secret-scan.yaml), [`../../.github/workflows/lint.yaml`](../../.github/workflows/lint.yaml)
  - [`../../scripts/ci/platform-preflight.py`](../../scripts/ci/platform-preflight.py), [`../../scripts/ci/render-invariants.py`](../../scripts/ci/render-invariants.py), [`../../scripts/ci/render-validate.sh`](../../scripts/ci/render-validate.sh), [`../../scripts/ci/requirements-preflight.txt`](../../scripts/ci/requirements-preflight.txt), [`../../scripts/ops/operator-kubeconfig.sh`](../../scripts/ops/operator-kubeconfig.sh)
  - [`../../tests/preflight/test_platform_preflight.py`](../../tests/preflight/test_platform_preflight.py) and [`../../tests/preflight/fixtures/`](../../tests/preflight/fixtures/)
  - [`../../docs/operations-runbook.md`](../runbooks/operations-runbook.md)

---

*Consolidated from legacy Spec-Kit `specs/004-flux-gitops-reconciliation/` into EGM format.*
