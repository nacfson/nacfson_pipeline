# Spec 017: GKE Single-Node On-Demand Consolidation

- **Author:** nacfson
- **Date:** 2026-12-20
- **Status:** **Implemented** — Operator revised Spec 017 to retain the GCP Regional External Passthrough L4 Load Balancer (`Service/platform/traefik` `type: LoadBalancer` + `gke-ingress-ip`), closed `PR #239` (`feat/spec017-kubeip-stage-b`), and scoped Spec 017 exclusively to retiring `spot-controllers` (`1 x e2-small` Spot) and consolidating onto 1 `ondemand-core` (`e2-standard-2`) node. PR 1 reverted unused Stage A `kubeip` prep (`PR #234`, `d44d803`), PR 2 (`#242`) drained workloads onto `ondemand-core` (verified live `2026-12-20`), and PR 3 retired `spot-controllers` in repo config, lowered `infra/gcp/project/budget.tf` to `$89/mo`, and promoted this spec (live `terraform apply` cutover pending operator OK after merge).

---

## 1. Purpose, Scope & Non-Goals

Spec 017 retires the secondary Spot node pool (`spot-controllers`) on `nacfson-gke` in `asia-northeast3-a` and consolidates all steady-state platform controllers onto the single `ondemand-core` (`1 x e2-standard-2`) node while keeping the GCP Regional External Passthrough L4 Load Balancer (`gke-ingress-ip`) intact:

1. **Retire `spot-controllers` (`1 x e2-small` Spot VM + `30 GB pd-balanced` boot disk + Spot external IPv4)**: Moves `flux-system` (`source-controller`, `kustomize-controller`) and `cert-manager` (`cert-manager`, `cert-manager-cainjector`, `cert-manager-webhook`) onto `ondemand-core` (`1 x e2-standard-2`) and removes duplicate Spot-node DaemonSet pods (`fluent-bit`, `wg-slot-agent`).

2. **Cut idle compute spend while keeping cloud edge isolation**: Saves approx. **`11.6–14.3 USD/mo`** (runbook steady-state approx. `$96/mo` -> **`$82–84/mo`**, gross `$104–107/mo` -> `$90–95/mo`), lowers the GCP monthly billing budget alert from `$110/mo` to **`$89/mo`** (`$44.50 / $80.10 / $89`), keeps the `~$18.25/mo` GCP L4 NLB for edge/node separation and Maglev L4 DDoS buffering, and eliminates Spot preemptions for Flux and `cert-manager` while leaving platform-owned Let's Encrypt TLS termination ([CONTRACT_TLS_INGRESS.md](../../contracts/CONTRACT_TLS_INGRESS.md)), real visitor client IPs, and DNS `A` records untouched.

### In-Scope

1. **PR 1 (Revert Unused Stage A `kubeip` Prep from `PR #234` / `d44d803`)**:

   - Remove the `platform/kubeip` lease allowlist from [manual-change-policy.yaml](../../deploy/platform/governance/manual-change-policy.yaml).

   - Restore `destination_ranges = ["${google_compute_address.ingress.address}/32"]` on `google_compute_firewall.web_ingress` and remove `labels` plus the 4 `kubeip` IAM/SA/Workload Identity resources in [ingress.tf](../../infra/gcp/gke/ingress.tf).

   - Remove `kubeip_ksa_*` / `ingress_labels` in [locals.tf](../../infra/gcp/gke/locals.tf), `kubeip_gsa_email` in [outputs.tf](../../infra/gcp/gke/outputs.tf), and extra `ingress.*` keys in [shared-values.json](../../infra/gcp/shared-values.json).

   - Restore `max_surge = 1` and `max_unavailable = 0` in [nodepools.tf](../../infra/gcp/gke/nodepools.tf).

   - Restore [test_terraform_protections.py](../../tests/infra/test_terraform_protections.py) and [docs/platform-architecture.html](../platform-architecture.html) to match the reverted Stage A prep.

2. **PR 2 (Stage 1 — Manifest Drain, F-05 Preflight Fix & Rollout Hygiene, `spot-controllers` Still Running)**:

   - Update [platform-preflight.py](../../scripts/ci/platform-preflight.py): exclude `kind in ("Job", "CronJob")` (`85m` CPU / `416Mi` RAM) from steady-state `plat_req_cpu`/`plat_lim_mem` strictly inside the multi-pool (`if pools is not None:`) path so `local-k3s` and `vps-k3s` totals stay untouched while keeping the `50m / 192Mi` backup headroom gate on `ondemand-core`.

   - Update [flux-system/kustomization.yaml](../../clusters/gke/flux-system/kustomization.yaml): drop `cloud.google.com/gke-spot` `nodeSelector` and `tolerations` on `source-controller` and `kustomize-controller`, and set `strategy: {type: RollingUpdate, rollingUpdate: {maxSurge: 0, maxUnavailable: 1}}` on `kustomize-controller`.

   - Update [layers.yaml](../../clusters/gke/layers.yaml): drop `cloud.google.com/gke-spot` `nodeSelector` and `tolerations` on `cert-manager`, `cert-manager-cainjector`, and `cert-manager-webhook`.

   - Update [fluent-bit-daemonset.yaml](../../deploy/platform/observability/fluent-bit-daemonset.yaml) and [oci-link/daemonset.yaml](../../clusters/gke/oci-link/daemonset.yaml): drop obsolete `cloud.google.com/gke-spot` tolerations.

   - Update [vault/backup-cronjob.yaml](../../deploy/platform/vault/backup-cronjob.yaml): stagger `CronJob/vault/openbao-daily-snapshot` from `"0 0 * * *"` to `"15 0 * * *"` (`CronJob/identity/postgres-daily-backup` stays at `"0 0 * * *"` in [database/backup-cronjob.yaml](../../deploy/platform/database/backup-cronjob.yaml)).

   - Update [test_platform_preflight.py](../../tests/preflight/test_platform_preflight.py) (F-05 assertions), [test_observability_manifests.py](../../tests/observability/test_observability_manifests.py) (drop `fluent-bit` Spot toleration assertion), and [docs/platform-architecture.html](../platform-architecture.html).

3. **PR 3 (Stage 2 — `spot-controllers` Retirement, 1-Node Capacity, `$89/mo` Budget Alert & Spec Promotion, after live drain gate)**:

   - Remove `spot-controllers` from [capacity.yaml](../../clusters/gke/capacity.yaml) (`nodeCount: 1`, `allocatable: 1930m / 5800Mi`, `systemReserved: 880m / 1400Mi`, single pool `ondemand-core`) and [shared-values.json](../../infra/gcp/shared-values.json), and lower [budget.tf](../../infra/gcp/project/budget.tf) from `$110/mo` to **`$89/mo`** (`$44.50 / $80.10 / $89`).

   - Update [gke-terraform.md](../runbooks/gke-terraform.md) (remove `spot-controllers` teardown target while keeping 8 valid targets for `RunbookTargetTests.test_removal_targets_exist`, update quota preflight to `>= 4` vCPUs and expected cost to `~$82–84/month`), [gke-deploy.md](../runbooks/gke-deploy.md), [CONTRACT_ISOLATION_BUDGET.md](../../contracts/CONTRACT_ISOLATION_BUDGET.md) (§3.1 updated to `1415m / 3656Mi` and `171m / 714Mi` with active `status-page`), [spec015-gke-terraform-infra.md](./spec015-gke-terraform-infra.md), [SITEMAP.md](./SITEMAP.md), [ARCHITECTURE.md](../reference/ARCHITECTURE.md), [DEPENDENCIES.md](../reference/DEPENDENCIES.md), [README.md](../../README.md), [INDEX.md](../INDEX.md), [operations-runbook.md](../runbooks/operations-runbook.md), [CONSTITUTION.md](../governance/CONSTITUTION.md) Dependencies metadata (keep `**Version**: 4.1.0`), [docs/platform-architecture.html](../platform-architecture.html), [test_platform_preflight.py](../../tests/preflight/test_platform_preflight.py) (`test_29`, `test_32a`), and [test_check_gcp_shared_values.py](../../tests/infra/test_check_gcp_shared_values.py) (`test_json_output`, `test_check_1`, `test_check_2`).

   - Promote `docs/designs/spec017-gke-single-node-consolidation-draft.md` to `docs/designs/spec017-gke-single-node-consolidation.md`.

### Non-Goals

- Retain the GCP Regional External Passthrough L4 Load Balancer (`Service/platform/traefik` `type: LoadBalancer` + `gke-ingress-ip`), with zero `kubeip`, zero `hostPort: 80/443` on GKE, and zero direct VM NAT ingress (`PR #239` closed).

- Keep `ondemand-core`'s existing `30 GB pd-balanced` node boot disk (`disk_type` changes are Terraform `ForceNew` and force destructive VM recreation) and all 4 stateful PVCs (`openbao-0`, `postgres-0`, `openbao-backup-pvc`, `postgres-backup-pvc`) untouched.

- Keep Flux (`source-controller` `50m`, `kustomize-controller` `100m`) and `cert-manager` (`25m/10m/10m`) CPU requests unchanged for the 3-project baseline (CPU trimming or compute scale-up is deferred until onboarding a 4th tenant project).

- Keep `clusters/local-k3s/` and `clusters/vps-k3s/` completely untouched.

---

## 2. Non-Negotiable Security & Operational Invariants

1. **Preserved L4 Load Balancer Edge ([spec015-gke-terraform-infra.md](./spec015-gke-terraform-infra.md) `FR-007`, `FR-022`)**:

   - Static IP `gke-ingress-ip` remains attached to the GCP Regional External Passthrough Network Load Balancer ForwardingRule (`Service/platform/traefik` `type: LoadBalancer`, `externalTrafficPolicy: Local`).

   - VPC ingress firewall `nacfson-gke-allow-web` restricts ingress strictly to `destination_ranges = ["${google_compute_address.ingress.address}/32"]` on TCP `80/443`.

   - Zero `hostPort` rules exist on GKE, and zero GCP Compute IAM pods (`kubeip`) run inside the cluster.

2. **Surge Upgrades Preserved (`max_surge = 1`, `max_unavailable = 0`)**:

   - Restoring `max_surge = 1` and `max_unavailable = 0` on `ondemand-core` (4 vCPU surge peak matching the runbook's `>= 4` vCPU quota preflight) eliminates the 6–10 minute in-place VM recreate blackout required by `kubeip`.

   - Node upgrades surge a new `ondemand-core` VM while keeping L4 NLB forwarding healthy, leaving only brief RWO PVC re-attach transitions for stateful pods (`openbao-0`, `postgres-0`).

3. **Single-Node Rollout Safety & Ephemeral Job Accounting**:

   - [platform-preflight.py](../../scripts/ci/platform-preflight.py) excludes `kind in ("Job", "CronJob")` (`85m` CPU / `416Mi` RAM) strictly inside the multi-pool path while preserving the explicit `50m / 192Mi` backup headroom gate on `ondemand-core`.

   - `kustomize-controller` enforces `strategy: {type: RollingUpdate, rollingUpdate: {maxSurge: 0, maxUnavailable: 1}}`, matching Keycloak and all project Deployments so upgrades never surge-stall against the `165m` free CPU window on `ondemand-core`.

   - `source-controller` uses `strategy: type: Recreate`, so Stage 2 splits cleanly into `PR 2` (manifest drain while `spot-controllers` stays `Ready`) and `PR 3` (`spot-controllers` removal in [capacity.yaml](../../clusters/gke/capacity.yaml) and Terraform) so neither forward migration nor rollback can strand Flux `0/1 Pending`.

   - Daily backup CronJobs run staggered (`postgres-daily-backup` at `00:00 UTC` and `openbao-daily-snapshot` at `00:15 UTC`, both with `concurrencyPolicy: Forbid`).

4. **4th-Project CPU Ceiling Guardrail**:

   - With `515m` application CPU capacity on 1-node `ondemand-core` (including active Spec 018 `status-page`), the future `1/4` slice is `128m` (`< 150m` floor required by `proj-pn` and `proj-health`). Onboarding a 4th tenant project requires trimming Flux/project CPU requests or adding compute before preflight admits it.

---

## 3. High-Level Topology

```mermaid
flowchart LR
  Browser["User Browser"] -->|"HTTPS (*.nacfson.cloud)"| NLB["gke-ingress-ip (GCP L4 Regional External NLB)"]
  NLB -->|"nacfson-gke-allow-web (TCP 80/443 -> gke-ingress-ip/32)"| Svc["Service/platform/traefik (LoadBalancer, Local)"]
  Svc --> Traefik["Deployment/platform/traefik"]
  Traefik -->|"TLSStore/default + IngressRoute"| Apps["proj-pn, proj-health & proj-blog"]

  subgraph OnDemand["ondemand-core (1 x e2-standard-2, Standard — 23 Steady-State Pods)"]
    Traefik
    Apps
    Platform["identity, database, vault, observability & oci-link"]
    Controllers["flux-system (x2) & cert-manager (x3)"]
  end
```

---

## 4. GKE Budget, Preflight Math & Constitution Alignment

Retiring `spot-controllers` (`1 x e2-small` Spot) brings all 23 steady-state pods (including active Spec 018 `platform/status-page` `10m / 32Mi`; zero `kubeip`, zero Spot DaemonSets) onto `ondemand-core` while dropping `400m / 736Mi` of Spot `systemReserved` overhead and 2 redundant Spot-node DaemonSet pods (`fluent-bit` `25m/64Mi` + `wg-slot-agent` `10m/32Mi`). Fixing F-05 in [platform-preflight.py](../../scripts/ci/platform-preflight.py) (excluding `85m / 416Mi` of ephemeral Jobs/CronJobs from steady-state platform reservations in the multi-pool path) leaves `1415m / 3656Mi` platform reservations and `515m / 2144Mi` application capacity, setting the `n = 3` slice to `171m / 714Mi` with `21m` CPU and `330Mi` RAM margin above `proj-pn`/`proj-health` (`150m / 384Mi` peak).

| Metric | Current Baseline (2-Node + L4 NLB) | 1-Node Target (`ondemand-core` + L4 NLB, F-05 Fixed + Spec 018) | Delta / Contract Headroom |
| :--- | :--- | :--- | :--- |
| **Cluster Allocatable** | `2870m` / `7158Mi` | `1930m` / `5800Mi` | Matches [capacity.yaml](../../clusters/gke/capacity.yaml) (`nodeCount: 1`) |
| **System Reserved** | `1280m` / `2136Mi` | `880m` / `1400Mi` | Drops `400m` / `736Mi` Spot node system overhead |
| **Platform Reservations** | `1925m` / `4872Mi` | `1415m` / `3656Mi` | Drops `400m` / `736Mi` Spot `systemReserved`, `35m` / `96Mi` Spot DaemonSets, and `85m` / `416Mi` ephemeral Jobs/CronJobs (F-05), and includes active `status-page` (`10m` / `32Mi`); zero `kubeip` |
| **Application Capacity** | `945m` / `2286Mi` | `515m` / `2144Mi` | `allocatable - platformReservations` |
| **1/3 Project Slice (`n = 3`)** | `315m` / `762Mi` | `171m` / `714Mi` | `21m` CPU / `330Mi` RAM margin above `150m` / `384Mi` peak |
| **1/4 Project Slice (`n = 4`, Future)** | `236m` / `571Mi` | `128m` / `536Mi` | Exceeded by `150m` floor; requires CPU trim or compute scale-up before adding a 4th project |
| **`ondemand-core` Steady-State** (`1050m` / `4400Mi` avail) | `680m` req / `2432Mi` req / `2560Mi` lim | `885m` req / `2784Mi` req / `3088Mi` lim | `165m` CPU and `1616Mi` req / `1312Mi` lim RAM free (`50m` / `192Mi` backup headroom; `3315m` CPU lim = `1.66x` burst on 2 vCPU; 23 steady-state pods) |
| **`spot-controllers` Steady-State** (`540m` / `622Mi` avail) | `230m` req / `416Mi` req / `592Mi` lim | Retired (`0` nodes) | Pool destroyed in PR 3 Terraform apply after PR 2 drains pods |

No [CONSTITUTION.md](../governance/CONSTITUTION.md) amendment is required (`**Version**: 4.1.0` remains unchanged, and [spec015-gke-terraform-infra.md](./spec015-gke-terraform-infra.md)'s L4 Pass-Through LoadBalancer edge rule stays intact).

---

## 5. Locked Architecture Decisions (D1-D5)

| ID | Decision | Chosen Option | Summary & Key Rationale |
| :--- | :--- | :--- | :--- |
| **D1** | **Edge ingress architecture** | **Retain GCP Regional External Passthrough L4 Load Balancer (`gke-ingress-ip`)** | Preserves cloud edge/node separation, Maglev L4 DDoS absorption, narrow `destination_ranges` firewall, zero `hostPort` on GKE, and zero cluster GCP IAM pods (`PR #239` closed). |
| **D2** | **Node pools, controllers & disks** | **Retire `spot-controllers`; consolidate onto 1-node `ondemand-core` (keep `30 GB pd-balanced` & 4 PVCs)** | Saves approx. `11.6–14.3 USD/mo` (`~$96/mo` -> `~$82–84/mo`, budget alert lowered `$110 -> $89/mo`), eliminates Spot preemptions for Flux and `cert-manager`, drops duplicate Spot DaemonSets, and isolates disk/PVC changes out of Spec 017. |
| **D3** | **Unused Stage A `kubeip` prep cleanup** | **Revert `PR #234` (`d44d803`) via dedicated PR 1** | Restores `destination_ranges` on `nacfson-gke-allow-web`, restores `max_surge = 1, max_unavailable = 0`, and deletes unused `kubeip` IAM/SA/lease allowlist entries before Stage 1 drain begins. |
| **D4** | **Rollout sequencing** | **Three staged PRs (`PR 1` Stage A revert -> `PR 2` manifest drain -> `PR 3` Spot pool retirement & spec promotion)** | Keeps CI green at every PR boundary and isolates Flux/`cert-manager` drain from `spot-controllers` pool deletion so `source-controller` (`strategy: type: Recreate`) is never stranded `0/1 Pending`. |
| **D5** | **Preflight ephemeral Job accounting & 1-node rollout guards** | **Exclude `Job`/`CronJob` inside `if pools is not None:` + `kustomize-controller` `maxSurge: 0` + staggered backups (`00:15 UTC`)** | Unlocks the `85m / 416Mi` F-05 double-count on multi-pool clusters without altering `local-k3s`/`vps-k3s` totals, preserves the `50m / 192Mi` headroom check, and prevents rollout surge stalls or overlapping backup CPU contention. |

---

## 6. Three-PR Staged Rollout, Cutover & Safe Rollback Outline

1. **PR 1 (Revert Unused Stage A `kubeip` Prep — Reverts `PR #234`, `d44d803`)**:

   - Cleanly removes the unused `kubeip` lease allowlist ([manual-change-policy.yaml](../../deploy/platform/governance/manual-change-policy.yaml)), `kubeip` IAM/SA/WI/labels/firewall delta ([ingress.tf](../../infra/gcp/gke/ingress.tf), [locals.tf](../../infra/gcp/gke/locals.tf), [outputs.tf](../../infra/gcp/gke/outputs.tf), [shared-values.json](../../infra/gcp/shared-values.json)), and `max_surge = 0` ([nodepools.tf](../../infra/gcp/gke/nodepools.tf)), restoring `max_surge = 1, max_unavailable = 0`, [test_terraform_protections.py](../../tests/infra/test_terraform_protections.py), and [docs/platform-architecture.html](../platform-architecture.html).

   - Since Stage A Terraform was never applied to the live cluster, running `terraform plan` after PR 1 merges confirms `0 to change, 0 to destroy` (if Stage A had been applied in a rehearsal environment, `terraform apply` restores `destination_ranges`, removes the unused `kubeip` resources, and restores `max_surge = 1, max_unavailable = 0` in-place).

2. **PR 2 (Stage 1 — Manifest Drain, F-05 Preflight Fix & Rollout Hygiene, `spot-controllers` Still Running)**:

   - Updates [platform-preflight.py](../../scripts/ci/platform-preflight.py) (`if kind in ("Job", "CronJob"): continue` strictly inside `if pools is not None:`), [flux-system/kustomization.yaml](../../clusters/gke/flux-system/kustomization.yaml) (drops Spot selector/tolerations on `source-controller`/`kustomize-controller`; sets `maxSurge: 0, maxUnavailable: 1` on `kustomize-controller`), [layers.yaml](../../clusters/gke/layers.yaml) (drops Spot selector/tolerations on `cert-manager` components), [fluent-bit-daemonset.yaml](../../deploy/platform/observability/fluent-bit-daemonset.yaml) and [oci-link/daemonset.yaml](../../clusters/gke/oci-link/daemonset.yaml) (drops Spot tolerations), [vault/backup-cronjob.yaml](../../deploy/platform/vault/backup-cronjob.yaml) (`"15 0 * * *"`), [test_platform_preflight.py](../../tests/preflight/test_platform_preflight.py), [test_observability_manifests.py](../../tests/observability/test_observability_manifests.py), and [docs/platform-architecture.html](../platform-architecture.html).

   - Keeps [capacity.yaml](../../clusters/gke/capacity.yaml), [shared-values.json](../../infra/gcp/shared-values.json), and Terraform untouched so `spot-controllers` stays `Ready` and `check-gcp-shared-values.py` stays green throughout pod drain.

   - **Live Drain & 1-Node Verification Gate before PR 3 (Verified `2026-12-20`)**: Confirmed Flux rescheduled all `flux-system` and `cert-manager` pods onto `ondemand-core`, `spot-controllers` runs only GKE system DaemonSets (`0` non-system pods, `0` `Pending` pods), and live `ondemand-core` CPU requested is `1731m / 1930m`.

3. **PR 3 (Stage 2 — `spot-controllers` Retirement, 1-Node Capacity, `$89/mo` Budget Alert & Spec Promotion)**:

   - Prerequisite: PR 2 (`#242`) merged, reconciled, and verified with `0` non-system pods on `spot-controllers`.

   - Removes `spot-controllers` from [capacity.yaml](../../clusters/gke/capacity.yaml) and [shared-values.json](../../infra/gcp/shared-values.json), lowers [budget.tf](../../infra/gcp/project/budget.tf) from `$110/mo` to **`$89/mo`** (`$44.50 / $80.10 / $89`), updates [CONTRACT_ISOLATION_BUDGET.md](../../contracts/CONTRACT_ISOLATION_BUDGET.md), [gke-terraform.md](../runbooks/gke-terraform.md), [gke-deploy.md](../runbooks/gke-deploy.md), [spec015-gke-terraform-infra.md](./spec015-gke-terraform-infra.md), [SITEMAP.md](./SITEMAP.md), [ARCHITECTURE.md](../reference/ARCHITECTURE.md), [DEPENDENCIES.md](../reference/DEPENDENCIES.md), [README.md](../../README.md), [INDEX.md](../INDEX.md), [operations-runbook.md](../runbooks/operations-runbook.md), [CONSTITUTION.md](../governance/CONSTITUTION.md), [docs/platform-architecture.html](../platform-architecture.html), and unit tests ([test_platform_preflight.py](../../tests/preflight/test_platform_preflight.py), [test_check_gcp_shared_values.py](../../tests/infra/test_check_gcp_shared_values.py)), and promotes this spec to `docs/designs/spec017-gke-single-node-consolidation.md`.

   - **Live Cutover after PR 3 Merges (Pending Operator OK)**: Run `terraform plan` and `terraform apply` in `infra/gcp/gke/` confirming **only** `google_container_node_pool.pools["spot-controllers"]` is destroyed (`ondemand-core` and L4 NLB untouched), and in `infra/gcp/project/` (with transient `TF_VAR_billing_account`) confirming **only** `google_billing_budget.monthly` changes in place (`$110 -> $89`).

   - **Safe 2-Step Rollback** (mandatory because `source-controller` uses `strategy: type: Recreate`):

     1. Revert **PR 3** first and run `terraform apply` in `infra/gcp/gke/` (and `infra/gcp/project/` to restore `$110` budget if desired) to recreate `spot-controllers` (~`3 min`), waiting until `kubectl get nodes` shows `spot-controllers` `Ready` (if `asia-northeast3-a` has a Spot stockout, stop and wait before step 2).

     2. Only after `spot-controllers` is `Ready`, revert **PR 2** (`#242`) so Flux reschedules `flux-system` and `cert-manager` back onto the existing Spot node without stranding `source-controller` `0/1 Pending`.
