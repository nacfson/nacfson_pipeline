# Draft Lite: GKE Edge Ingress via kubeip + hostPort (Spec 017 Candidate)

Status: **Draft Lite (Decisions Locked)** — operator approved LB-only GKE edge swap preserving `spot-controllers`; ready to promote to a full EGM specification (`docs/designs/spec017-gke-kubeip-edge.md`) before PR 1/PR 2 implementation.

---

## 1. Purpose, Scope & Non-Goals

Eliminate the approx. 18.25 USD/mo GCP regional external pass-through L4 Network Load Balancer (`Service/platform/traefik` `type: LoadBalancer`) by assigning the existing reserved static IP address `gke-ingress-ip` directly to the `ondemand-core` VM via `doitintl/kubeip-agent:2.4.0@sha256:d63ee27122d07a70830f43a631857203d801e6256c0dc5111e790ab0630a152b` and binding Traefik on `hostPort: 80/443` (`Service/platform/traefik` `type: ClusterIP`).

This preserves platform-owned Let's Encrypt TLS termination in Traefik ([CONTRACT_TLS_INGRESS.md](../../contracts/CONTRACT_TLS_INGRESS.md)), real visitor client IPs, and existing DNS `A` records with zero DNS changes. Estimated gross GKE spend drops by approx. 18.25 USD/mo (plus load-balancer data-processing fees), from approx. 104 to 110 USD/mo down to approx. 86 to 92 USD/mo. The net external IPv4 delta on `ondemand-core` is 0 USD/mo because static `gke-ingress-ip` replaces the node VM's ephemeral public IPv4 address.

### In-Scope

1. **Terraform (`infra/gcp/`)**: Add in-place `labels = { kubeip = "reserved" }` to `google_compute_address.ingress` ([ingress.tf](../../infra/gcp/gke/ingress.tf)), remove `destination_ranges` from `google_compute_firewall.web_ingress` (required for GCP 1:1 VM NAT), provision keyless Workload Identity GSA `kubeip-agent` plus custom IAM role `kubeipAgent` bound to `platform/kubeip`, set `upgrade_settings` (`max_surge = 0`, `max_unavailable = 1`) in-place on `ondemand-core` only in [nodepools.tf](../../infra/gcp/gke/nodepools.tf) (keeping `spot-controllers` at `1/0` and keeping `30 GB pd-balanced` disks untouched), update shared metadata in [shared-values.json](../../infra/gcp/shared-values.json) and [locals.tf](../../infra/gcp/gke/locals.tf), and expose `kubeip_gsa_email` in [outputs.tf](../../infra/gcp/gke/outputs.tf).
2. **Governance ([manual-change-policy.yaml](../../deploy/platform/governance/manual-change-policy.yaml))**: Add a narrow allowlist clause in `ValidatingAdmissionPolicy/gitops-managed-namespaces` permitting `system:serviceaccount:platform:kubeip` in namespace `platform` to `CREATE`/`UPDATE`/`DELETE` `coordination.k8s.io/leases` (`kubeip-lock`), keeping `system:l7-lb-controller-neg` active during cutover so GKE deletes the legacy NEG cleanly.
3. **New GKE-Only Layer (`clusters/gke/kubeip/`)**: Add `kustomization.yaml`, `rbac.yaml`, `daemonset.yaml`, and `network-policy.yaml` wired via [layers.yaml](../../clusters/gke/layers.yaml), pinning `DaemonSet/platform/kubeip` strictly to `ondemand-core` (`nodeSelector: {"cloud.google.com/gke-provisioning": "standard"}`, `tolerations: []`).
4. **Traefik Edge ([deployment.yaml](../../deploy/platform/traefik/deployment.yaml), [service.yaml](../../deploy/platform/traefik/service.yaml))**: Add `hostPort: 80` (`containerPort: 8000`) and `hostPort: 443` (`containerPort: 8443`) on `Deployment/platform/traefik`; convert `Service/platform/traefik` to `type: ClusterIP` and remove L4 LoadBalancer annotations, `loadBalancerClass`, and `externalTrafficPolicy`.
5. **CI, Contracts, Tests & Documentation**: Update [gke_edge.py](../../scripts/ci/gke_edge.py), [render-invariants.py](../../scripts/ci/render-invariants.py), [platform-preflight.py](../../scripts/ci/platform-preflight.py), [check-gcp-shared-values.py](../../scripts/ci/check-gcp-shared-values.py), [test_render_invariants_gke_edge.py](../../tests/preflight/test_render_invariants_gke_edge.py), [test_platform_preflight.py](../../tests/preflight/test_platform_preflight.py), [test_check_gcp_shared_values.py](../../tests/infra/test_check_gcp_shared_values.py), [test_terraform_protections.py](../../tests/infra/test_terraform_protections.py), [spec015-gke-terraform-infra.md](./spec015-gke-terraform-infra.md) cross-references, [CONTRACT_ISOLATION_BUDGET.md](../../contracts/CONTRACT_ISOLATION_BUDGET.md), [ARCHITECTURE.md](../../ARCHITECTURE.md), [docs/platform-architecture.html](../platform-architecture.html), [gke-terraform.md](../runbooks/gke-terraform.md), and [gke-deploy.md](../runbooks/gke-deploy.md).

### Non-Goals

- Preserve `spot-controllers` (`1 x e2-small` Spot) intact in [shared-values.json](../../infra/gcp/shared-values.json), [nodepools.tf](../../infra/gcp/gke/nodepools.tf), and [capacity.yaml](../../clusters/gke/capacity.yaml).
- Keep `flux-system` (x2) and `cert-manager` (x3) scheduled on `spot-controllers` with zero Spot `nodeSelector`/toleration removal and zero Flux CPU trim.
- Keep existing `30 GB pd-balanced` node boot disks untouched for now.
- Keep all 4 stateful PVCs (`openbao-0`, `postgres-0`, `openbao-backup-pvc`, `postgres-backup-pvc`) untouched with zero data migration; PVC `pd-standard` migration stays deferred.
- Keep `clusters/local-k3s/` completely unaffected (`clusters/gke/kubeip/` is GKE-only, and `deploy/platform/traefik/` already deploys only on `gke`).
- Exclude Google Cloud Managed Service for Prometheus (GMP), which is already disabled live on the GCP project.

---

## 2. Non-Negotiable Security & Operational Invariants

1. **Keyless Workload Identity & Least-Privilege IAM**:
   - `ServiceAccount/platform/kubeip` binds via GKE Workload Identity (`iam.gke.io/gcp-service-account: kubeip-agent@nacfson-pipeline.iam.gserviceaccount.com`) to `serviceAccount:nacfson-pipeline.svc.id.goog[platform/kubeip]`.
   - Custom project IAM role `kubeipAgent` grants strictly the 9 required Compute permissions: `compute.addresses.get`, `compute.addresses.list`, `compute.addresses.use`, `compute.instances.get`, `compute.instances.addAccessConfig`, `compute.instances.deleteAccessConfig`, `compute.projects.get`, `compute.subnetworks.useExternalIp`, and `compute.zoneOperations.get`.
   - Zero static GCP service-account keys or Kubernetes `Secret` tokens ([CONSTITUTION.md](../../CONSTITUTION.md) Rule 6).
2. **Verified `kubeip-agent:2.4.0` Runtime Contract**:
   - Pin exact multi-arch manifest digest `doitintl/kubeip-agent:2.4.0@sha256:d63ee27122d07a70830f43a631857203d801e6256c0dc5111e790ab0630a152b` (`FROM scratch`, static binary `/kubeip-agent`, `USER 1001`, `runAsNonRoot: true`, `runAsUser: 1001`, `runAsGroup: 1001`, `readOnlyRootFilesystem: true`, `allowPrivilegeEscalation: false`, `capabilities.drop: ["ALL"]`, `seccompProfile: RuntimeDefault`).
   - Required configuration flags and environment variables:
     - `LEASE_NAMESPACE` from `fieldRef: metadata.namespace` (`platform`), overriding upstream's `"default"` default (`cmd/main.go:638`) which `manual-change-policy.yaml` blocks.
     - `NODE_NAME` from `fieldRef: spec.nodeName`.
     - `FILTER: "labels.kubeip=reserved"` matching `google_compute_address.ingress` labels.
     - `RELEASE_ON_EXIT: "true"` and `RECONCILE_INTERVAL: "0s"` because upstream `cmd/lifecycle.go:62` fatally rejects combining `RECONCILE_INTERVAL > 0` with `RELEASE_ON_EXIT=true`.
     - `LABEL_ASSIGNED_ADDRESS: "false"` so Kubernetes `ClusterRole/kubeip-agent` needs `nodes: ["get"]` only (no cluster-wide `nodes: ["patch"]` privilege).
     - `WAIT_FOR_NODE_ADDRESS: "true"`, `RETRY_INTERVAL: "5s"`, `RETRY_ATTEMPTS: "120"`, `METRICS_ADDRESS: ":8080"` (`/healthz` liveness and `/readyz` readiness), `LOG_JSON: "true"`, and `terminationGracePeriodSeconds: 330`.
3. **Scoped `NetworkPolicy` (`platform/kubeip-egress`)**:
   - Selects only `podSelector: {matchLabels: {app.kubernetes.io/name: kubeip}}` in `platform` with `policyTypes: [Ingress, Egress]` and `ingress: []` (blocks pod ingress, including `:8080` metrics, from cluster/external traffic while allowing kubelet probes).
   - Egress permits strictly: `kube-system` DNS (`k8s-app In [kube-dns, node-local-dns]` UDP/TCP `53`), `kube-apiserver` (RFC1918 `:443/:6443`), GKE Workload Identity metadata (`169.254.169.254/32:80,988`), and TCP `443` for GCP Compute/IAM APIs (either `0.0.0.0/0` minus RFC1918/CGNAT/metadata or `199.36.153.8/30:443` via Private Google Access `hostAliases`).
4. **Single-Termination Platform Edge TLS & Host-Port Confinement**:
   - Preserves [CONTRACT_TLS_INGRESS.md](../../contracts/CONTRACT_TLS_INGRESS.md) (`TLSStore/default` and HTTP-01 Let's Encrypt certificates managed by `cert-manager`).
   - `Deployment/platform/traefik` keeps non-root `UID 65532`, `capabilities.drop: ["ALL"]`, `strategy: Recreate`, `nodeSelector: {"cloud.google.com/gke-provisioning": "standard"}`, zero `hostNetwork`, and exact `hostPort: [80, 443]`.
   - Zero `LoadBalancer` and zero `NodePort` Services are permitted anywhere on `gke`; `hostPort` is admitted only on `platform/Deployment/traefik` (enforced by updated `gke_edge.py`, Invariant 10 in `render-invariants.py`, and `platform-preflight.py`).
5. **VPC Firewall 1:1 VM NAT Rule**:
   - `nacfson-gke-allow-web` removes `destination_ranges` while preserving `source_ranges: ["0.0.0.0/0"]`, `target_service_accounts: [gke-nodes]`, and `tcp` ports `["80", "443"]`, because GCP 1:1 external NAT translates packet destination IPs to the node VM's internal `10.20.0.0/22` address before VPC ingress firewall evaluation.

---

## 3. High-Level Topology

```mermaid
flowchart LR
  Browser["User Browser"] -->|"HTTPS (*.nacfson.cloud)"| EIP["gke-ingress-ip (1:1 VM NAT on ondemand-core)"]
  EIP -->|"nacfson-gke-allow-web (TCP 80/443 -> gke-nodes)"| Traefik["Deployment/traefik (hostPort 80/443, Service ClusterIP)"]
  Traefik -->|"TLSStore/default + IngressRoute"| Apps["proj-pn, proj-health, proj-blog & identity/gateway"]

  subgraph OnDemand["ondemand-core (1 x e2-standard-2, Standard)"]
    Traefik
    Apps
    KubeIP["DaemonSet/platform/kubeip (25m / 32Mi-64Mi, WI GSA)"]
  end

  KubeIP -->|"Workload Identity + GCP Compute API"| EIP
  KubeIP -->|"Lease lock (kubeip-lock in platform)"| APIServer["kube-apiserver"]

  subgraph SpotPool["spot-controllers (1 x e2-small Spot, Unchanged)"]
    Controllers["flux-system (x2) & cert-manager (x3)"]
  end
```

---

## 4. GKE Budget, Preflight Math & Constitution Alignment

Preserving both `ondemand-core` (`e2-standard-2`) and `spot-controllers` (`e2-small` Spot) leaves ample capacity headroom for `DaemonSet/platform/kubeip` (`25m` req CPU, `32Mi` req / `64Mi` lim RAM, multiplier `1` because it selects `cloud.google.com/gke-provisioning: standard` and carries `tolerations: []`). **Zero Flux CPU trim and zero `capacity.yaml` edits are required.**

| Metric | Current Baseline (L4 NLB) | With `kubeip` (2-Node Preserved) | Contract Threshold / Headroom |
| :--- | :--- | :--- | :--- |
| **Cluster Allocatable** | `2870m` / `7158Mi` | `2870m` / `7158Mi` (unchanged) | Matches `clusters/gke/capacity.yaml` |
| **Platform Reservations** | `1925m` / `4872Mi` | `1950m` / `4936Mi` (`+25m` / `+64Mi`) | Includes `blog-content-mirror` (`10m` / `64Mi`) plus single `kubeip` pod on `ondemand-core` |
| **Application Capacity** | `945m` / `2286Mi` | `920m` / `2222Mi` | `allocatable - platformReservations` |
| **1/3 Project Slice** | `315m` / `762Mi` | `306m` / `740Mi` | Minimum `150m` / `384Mi`; max project `proj-pn` peak `150m` / `384Mi` |
| **`ondemand-core` Steady-State** (`1050m` / `4400Mi` avail) | `680m` req / `2432Mi` req / `2560Mi` lim | `705m` req / `2464Mi` req / `2624Mi` lim | `345m` CPU and `1936Mi` req / `1776Mi` lim free (minimum `50m` / `192Mi` backup headroom) |
| **`spot-controllers` Steady-State** (`540m` / `622Mi` avail) | `230m` req / `416Mi` req / `592Mi` lim | `230m` req / `416Mi` req / `592Mi` lim (unchanged) | `310m` CPU and `206Mi` req / `30Mi` lim free |

No [CONSTITUTION.md](../../CONSTITUTION.md) amendment is needed: this design returns `gke` to [spec012-gke-platform-migration.md](./spec012-gke-platform-migration.md)'s `hostPort: 80/443` edge model backed by `kubeip`, superseding only [spec015-gke-terraform-infra.md](./spec015-gke-terraform-infra.md)'s L4 pass-through LoadBalancer edge rule in `gke_edge.py` and `render-invariants.py`.

---

## 5. Locked Architecture Decisions (D1-D5)

| ID | Decision | Chosen Option | Summary & Key Rationale |
| :--- | :--- | :--- | :--- |
| **D1** | **Edge replacement scope** | **`kubeip` `2.4.0` + Traefik `hostPort: 80/443` + `ClusterIP`** | Eliminates the approx. 18.25 USD/mo L4 NLB forwarding rule while preserving Traefik edge TLS ([CONTRACT_TLS_INGRESS.md](../../contracts/CONTRACT_TLS_INGRESS.md)), real visitor IPs, and zero DNS changes. |
| **D2** | **Node pools, controllers & disks** | **Preserve 2-node `spot-controllers` & `30 GB pd-balanced`** | Keeps `spot-controllers` in `shared-values.json`, `nodepools.tf`, and `capacity.yaml`; keeps Flux and `cert-manager` on Spot with zero CPU trim; keeps boot disks and PVCs untouched to isolate risk to the LB swap. |
| **D3** | **`kubeip` `2.4.0` lifecycle & RBAC** | **`RECONCILE_INTERVAL=0s`, `RELEASE_ON_EXIT=true`, `LEASE_NAMESPACE=platform`, `LABEL_ASSIGNED_ADDRESS=false`** | Satisfies upstream `cmd/lifecycle.go:62` invariant, releases `gke-ingress-ip` cleanly on exit/rollback, keeps leases inside Flux-allowlisted `platform`, and drops cluster-wide `nodes: patch`. |
| **D4** | **Rollout sequencing** | **Two staged PRs (PR 1 Stage A prep -> PR 2 Stage B edge cutover)** | Omits `DaemonSet/platform/kubeip` in PR 1 so `kubeip` never enters `CrashLoopBackOff` while L4 NLB holds `gke-ingress-ip`; in PR 2, both `kubeip` and `traefik` depend only on `governance` to prevent Flux circular wait deadlocks. |
| **D5** | **`ondemand-core` upgrade strategy** | **Approved for PR 1: in-place `max_surge = 0, max_unavailable = 1` on `ondemand-core` only** | Operator approved D5 for Stage A (PR 1): `upgrade_settings` updates in-place with zero node replacement while preventing a surge node from colliding over the single `gke-ingress-ip` and RWO PVCs (`spot-controllers` stays at `1/0` and boot disks remain `30 GB pd-balanced`). |

---

## 6. Two-PR Staged Rollout & Cutover Outline

1. **PR 1 (Stage A — Zero-Downtime Prep)**:
   - Update `infra/gcp/shared-values.json`, `infra/gcp/gke/{locals,ingress,outputs,nodepools}.tf` (address `kubeip=reserved` label, remove firewall `destination_ranges`, add `kubeip` WI GSA/custom role, and set `max_surge = 0, max_unavailable = 1` in-place on `ondemand-core` only), `deploy/platform/governance/manual-change-policy.yaml` (`platform/kubeip` lease allowlist), `tests/infra/test_terraform_protections.py`, and `docs/platform-architecture.html`.
   - L4 LoadBalancer and `gke_edge.py` / Invariant 10 stay active and green while PR 1 merges.
   - Operator runs targeted Stage A `terraform plan`/`apply` (affecting only `google_compute_address.ingress`, `google_compute_firewall.web_ingress`, the 4 `kubeip` IAM resources, and `google_container_node_pool.pools["ondemand-core"]`, with zero destroy or node replacement) and verifies live labels, firewall rule, and auth smoke tests before PR 2.
2. **PR 2 (Stage B — Edge Cutover)**:
   - Add `clusters/gke/kubeip/` + `layers.yaml` entry (`dependsOn: [governance]`), switch `deploy/platform/traefik/{deployment,service}.yaml` to `hostPort: 80/443` + `ClusterIP`, update `gke_edge.py`, `render-invariants.py`, `platform-preflight.py`, `check-gcp-shared-values.py`, unit tests, Spec 015/contracts/runbooks/architecture docs, and promote this draft to `docs/designs/spec017-gke-kubeip-edge.md`.
   - After merge and Flux reconciliation, verify: `gcloud compute forwarding-rules list --filter="region:asia-northeast3"` is empty, `gcloud compute addresses describe gke-ingress-ip --region asia-northeast3` reports `IN_USE` on the `ondemand-core` VM, all 4 HTTPS hosts return Let's Encrypt TLS + valid HTTP status, and `./scripts/verify/smoke-auth-chain.sh --env gke` passes.
   - **Rollback**: Revert PR 2 (or restore `Service/platform/traefik` to `LoadBalancer` + remove `kubeip`) and, if needed, reset the `ondemand-core` VM's `External NAT` access config to ephemeral so `gke-ingress-ip` returns to `RESERVED` for GKE LB reattachment.
