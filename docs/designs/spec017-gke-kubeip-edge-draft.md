# Draft Lite: GKE Single-Node On-Demand & kubeip Edge Ingress (Spec 017 Candidate)

Status: **Draft Lite (Decisions Locked)** — operator expanded Spec 017 to combine L4 Load Balancer removal (`kubeip` + Traefik `hostPort: 80/443`) with 1-node `ondemand-core` consolidation (retiring `spot-controllers`). Stage A (`PR #234`, `d44d803`) is already merged on `main`; Stage B (PR 2 edge cutover) and Stage C (PR 3a manifest drain + PR 3b Spot pool retirement) remain before promoting to `docs/designs/spec017-gke-kubeip-edge.md` and registering in [SITEMAP.md](./SITEMAP.md).

---

## 1. Purpose, Scope & Non-Goals

Spec 017 couples two GKE infrastructure simplifications to cut idle spend while keeping the 3 hosted tenant projects unchanged:

1. **Eliminate the L4 Network Load Balancer (~`18.25 USD/mo` plus data-processing fees)**: replace `Service/platform/traefik` `type: LoadBalancer` by assigning the existing reserved static IP address `gke-ingress-ip` directly to the `ondemand-core` VM via GAR-mirrored `asia-northeast3-docker.pkg.dev/nacfson-pipeline/nacfson-public/kubeip-agent:2.4.0@sha256:d63ee27122d07a70830f43a631857203d801e6256c0dc5111e790ab0630a152b` and binding Traefik on `hostPort: 80/443` (`Service/platform/traefik` `type: ClusterIP`).

2. **Consolidate to 1 On-Demand Node (~`11.6–14.3 USD/mo`)**: retire the `spot-controllers` pool (`1 x e2-small` Spot VM + `30 GB pd-balanced` boot disk + Spot external IPv4) by scheduling `flux-system` (`source-controller`, `kustomize-controller`) and `cert-manager` (`cert-manager`, `cert-manager-cainjector`, `cert-manager-webhook`) onto `ondemand-core` (`1 x e2-standard-2`) and dropping duplicate Spot-node DaemonSet pods (`fluent-bit`, `wg-slot-agent`).

Estimated gross GKE spend in `asia-northeast3` drops by approx. `29.9–32.6 USD/mo` (plus L4 data-processing fees), from approx. `104–107 USD/mo` down to approx. `73–75 USD/mo` (excl. egress). The net external IPv4 delta on `ondemand-core` is `0 USD/mo` because `gke-ingress-ip` replaces the VM's ephemeral public IPv4 address. Platform-owned Let's Encrypt TLS termination ([CONTRACT_TLS_INGRESS.md](../../contracts/CONTRACT_TLS_INGRESS.md)), real visitor client IPs, and DNS `A` records remain unchanged, while Spot preemptions are eliminated for Flux and `cert-manager`.

### In-Scope

1. **Terraform Stage A (`infra/gcp/`, merged in PR #234)**: Added in-place `labels = { kubeip = "reserved" }` to `google_compute_address.ingress` ([ingress.tf](../../infra/gcp/gke/ingress.tf)), removed `destination_ranges` from `google_compute_firewall.web_ingress` (required for GCP 1:1 VM NAT), provisioned keyless Workload Identity GSA `kubeip-agent` plus custom IAM role `kubeipAgent` bound to `platform/kubeip`, set `upgrade_settings` (`max_surge = 0`, `max_unavailable = 1`) in-place on `ondemand-core` in [nodepools.tf](../../infra/gcp/gke/nodepools.tf), updated [shared-values.json](../../infra/gcp/shared-values.json) and [locals.tf](../../infra/gcp/gke/locals.tf), and exposed `kubeip_gsa_email` in [outputs.tf](../../infra/gcp/gke/outputs.tf).

2. **Governance ([manual-change-policy.yaml](../../deploy/platform/governance/manual-change-policy.yaml), merged in PR #234)**: Added a narrow allowlist clause in `ValidatingAdmissionPolicy/gitops-managed-namespaces` permitting `system:serviceaccount:platform:kubeip` in namespace `platform` to `CREATE`/`UPDATE`/`DELETE` `coordination.k8s.io/leases` (`kubeip-lock`), keeping `system:l7-lb-controller-neg` active during cutover so GKE deletes the legacy NEG cleanly.

3. **New GKE-Only Layer (`clusters/gke/kubeip/`, Stage B)**: Add `kustomization.yaml`, `rbac.yaml`, `daemonset.yaml`, and `network-policy.yaml` wired via [layers.yaml](../../clusters/gke/layers.yaml) (`dependsOn: [governance, traefik]`, `deletionPolicy: WaitForTermination`, `wait: false`, `healthChecks: [DaemonSet/platform/kubeip]`), pinning `DaemonSet/platform/kubeip` strictly to `ondemand-core` (`nodeSelector: {"cloud.google.com/gke-provisioning": "standard"}`, `tolerations: []`).

4. **Traefik Edge ([deployment.yaml](../../deploy/platform/traefik/deployment.yaml), [service.yaml](../../deploy/platform/traefik/service.yaml), [layers.yaml](../../clusters/gke/layers.yaml), Stage B)**: Add `hostPort: 80` (`containerPort: 8000`) and `hostPort: 443` (`containerPort: 8443`) on `Deployment/platform/traefik`; convert `Service/platform/traefik` to `type: ClusterIP` with `kustomize.toolkit.fluxcd.io/force: enabled` (so Flux recreates the Service instead of failing SSA `Forbidden` on apiserver-owned `nodePort`/`healthCheckNodePort`), remove L4 LoadBalancer annotations, `loadBalancerClass`, and `externalTrafficPolicy`; and set `wait: false` on `Kustomization/traefik` in [layers.yaml](../../clusters/gke/layers.yaml) (so its existing `healthChecks: [Deployment/platform/traefik]` actually runs instead of being ignored by `wait: true` and blocking on `Service/traefik` status).

5. **1-Node Workload Consolidation & Rollout Hygiene (Stage C — PR 3a Manifest Drain, while `spot-controllers` remains running)**: Remove `cloud.google.com/gke-spot` `nodeSelector` and `tolerations` from `source-controller` and `kustomize-controller` ([flux-system/kustomization.yaml](../../clusters/gke/flux-system/kustomization.yaml)) and from `cert-manager`, `cert-manager-cainjector`, and `cert-manager-webhook` ([layers.yaml](../../clusters/gke/layers.yaml)); remove obsolete `cloud.google.com/gke-spot` tolerations from [fluent-bit-daemonset.yaml](../../deploy/platform/observability/fluent-bit-daemonset.yaml) and [oci-link/daemonset.yaml](../../clusters/gke/oci-link/daemonset.yaml) (`wg-slot-agent`); set `strategy: {type: RollingUpdate, rollingUpdate: {maxSurge: 0, maxUnavailable: 1}}` on `kustomize-controller` ([flux-system/kustomization.yaml](../../clusters/gke/flux-system/kustomization.yaml)) so `100m` controller upgrades cannot surge-stall against the `150m` free CPU window; and stagger `CronJob/vault/openbao-daily-snapshot` ([vault/backup-cronjob.yaml](../../deploy/platform/vault/backup-cronjob.yaml)) from `"0 0 * * *"` to `"15 0 * * *"` so it never overlaps `CronJob/identity/postgres-daily-backup` (`"0 0 * * *"` in [database/backup-cronjob.yaml](../../deploy/platform/database/backup-cronjob.yaml)).

6. **1-Node Capacity & Terraform Pool Removal (Stage C — PR 3b [capacity.yaml](../../clusters/gke/capacity.yaml) & `infra/gcp/`, after PR 3a drain is verified)**: Remove `spot-controllers` from [shared-values.json](../../infra/gcp/shared-values.json) and [capacity.yaml](../../clusters/gke/capacity.yaml) (`nodeCount: 1`, `allocatable: 1930m / 5800Mi`, `systemReserved: 880m / 1400Mi`, single pool `ondemand-core`); simplify [nodepools.tf](../../infra/gcp/gke/nodepools.tf) `upgrade_settings` to `max_surge = 0`, `max_unavailable = 1` (removing the Spot ternary); and remove the retired `google_container_node_pool.pools["spot-controllers"]` teardown target from [gke-terraform.md](../runbooks/gke-terraform.md) while preserving 8 valid targets for `RunbookTargetTests.test_removal_targets_exist`.

7. **Preflight, CI, Contracts, Tests & Documentation (Split Across PR 2 and PR 3a/3b)**:

   - **PR 2 (Stage B)**: Update [platform-preflight.py](../../scripts/ci/platform-preflight.py) (remove `gke_edge.is_allowed_edge_lb` LoadBalancer allow-rule so zero `LoadBalancer` Services are permitted on `gke`), [gke_edge.py](../../scripts/ci/gke_edge.py), [render-invariants.py](../../scripts/ci/render-invariants.py), [check-gcp-shared-values.py](../../scripts/ci/check-gcp-shared-values.py), [test_platform_preflight.py](../../tests/preflight/test_platform_preflight.py) (`test_30a..30e`), [test_render_invariants_gke_edge.py](../../tests/preflight/test_render_invariants_gke_edge.py), [test_check_gcp_shared_values.py](../../tests/infra/test_check_gcp_shared_values.py) (`test_check_8_ingress_annotation` and `SOURCES`), [CONTRACT_ISOLATION_BUDGET.md](../../contracts/CONTRACT_ISOLATION_BUDGET.md) (§1.4), and [docs/platform-architecture.html](../platform-architecture.html).

   - **PR 3a / PR 3b (Stage C)**: Fix [platform-preflight.py](../../scripts/ci/platform-preflight.py) F-05 (`kind in ("Job", "CronJob")` exclusion unlocking `85m` CPU / `416Mi` RAM since ephemeral backup headroom is explicitly enforced by the `50m / 192Mi` pool headroom check), [test_platform_preflight.py](../../tests/preflight/test_platform_preflight.py), [test_observability_manifests.py](../../tests/observability/test_observability_manifests.py) (drop `cloud.google.com/gke-spot` toleration assertion on `fluent-bit`), [test_check_gcp_shared_values.py](../../tests/infra/test_check_gcp_shared_values.py), [test_terraform_protections.py](../../tests/infra/test_terraform_protections.py), [spec015-gke-terraform-infra.md](./spec015-gke-terraform-infra.md), [SITEMAP.md](./SITEMAP.md), [ARCHITECTURE.md](../../ARCHITECTURE.md), [DEPENDENCIES.md](../../DEPENDENCIES.md), [docs/platform-architecture.html](../platform-architecture.html), [gke-terraform.md](../runbooks/gke-terraform.md), and [gke-deploy.md](../runbooks/gke-deploy.md).

### Non-Goals

- Keep `ondemand-core`'s existing `30 GB pd-balanced` node boot disk untouched (`disk_type` changes are Terraform `ForceNew` and force destructive VM recreation for ~`2.34 USD/mo`).

- Keep all 4 stateful PVCs (`openbao-0`, `postgres-0`, `openbao-backup-pvc`, `postgres-backup-pvc`) untouched in Spec 017 with zero data migration (migrating backup PVCs to a private GCS bucket is deferred as an optional separate follow-on).

- Keep Flux (`source-controller` `50m`, `kustomize-controller` `100m`) and `cert-manager` (`25m/10m/10m`) CPU requests unchanged for the 3-project baseline (CPU trimming or compute scale-up is deferred until onboarding a 4th tenant project).

- Keep `clusters/local-k3s/` completely unaffected (`clusters/gke/kubeip/` is GKE-only, and `deploy/platform/traefik/` already deploys only on `gke`).

- Exclude Google Cloud Managed Service for Prometheus (GMP), which is already disabled live on the GCP project.

- Exclude GCP 1-Year Compute Engine CUDs (billing-only commitment option, orthogonal to IaC and Kubernetes manifests).

---

## 2. Non-Negotiable Security & Operational Invariants

1. **Keyless Workload Identity & Least-Privilege IAM**:
   - `ServiceAccount/platform/kubeip` binds via GKE Workload Identity (`iam.gke.io/gcp-service-account: kubeip-agent@nacfson-pipeline.iam.gserviceaccount.com`) to `serviceAccount:nacfson-pipeline.svc.id.goog[platform/kubeip]`.

   - Custom project IAM role `kubeipAgent` grants strictly the 9 required Compute permissions: `compute.addresses.get`, `compute.addresses.list`, `compute.addresses.use`, `compute.instances.get`, `compute.instances.addAccessConfig`, `compute.instances.deleteAccessConfig`, `compute.projects.get`, `compute.subnetworks.useExternalIp`, and `compute.zoneOperations.get`.

   - Zero static GCP service-account keys or Kubernetes `Secret` tokens ([CONSTITUTION.md](../../CONSTITUTION.md) Rule 6).

2. **Verified `kubeip-agent:2.4.0` Runtime Contract**:
   - Mirror and pin exact multi-arch manifest digest `asia-northeast3-docker.pkg.dev/nacfson-pipeline/nacfson-public/kubeip-agent:2.4.0@sha256:d63ee27122d07a70830f43a631857203d801e6256c0dc5111e790ab0630a152b` (copied from upstream `doitintl/kubeip-agent:2.4.0` so nodes without Cloud NAT always pull cleanly over `private_ip_google_access = true`; `FROM scratch`, static binary `/kubeip-agent`, `USER 1001`, `runAsNonRoot: true`, `runAsUser: 1001`, `runAsGroup: 1001`, `readOnlyRootFilesystem: true`, `allowPrivilegeEscalation: false`, `capabilities.drop: ["ALL"]`, `seccompProfile: RuntimeDefault`).

   - Required configuration flags and environment variables:
     - `LEASE_NAMESPACE` from `fieldRef: metadata.namespace` (`platform`), overriding upstream's `"default"` default (`cmd/main.go:638`) which `manual-change-policy.yaml` blocks.
     - `NODE_NAME` from `fieldRef: spec.nodeName`.
     - `FILTER: "labels.kubeip=reserved"` matching `google_compute_address.ingress` labels.
     - `RELEASE_ON_EXIT: "true"` and `RECONCILE_INTERVAL: "0s"` because upstream `cmd/lifecycle.go:62` fatally rejects combining `RECONCILE_INTERVAL > 0` with `RELEASE_ON_EXIT=true`.
     - `LABEL_ASSIGNED_ADDRESS: "false"` so Kubernetes `ClusterRole/kubeip-agent` needs `nodes: ["get"]` only (no cluster-wide `nodes: ["patch"]` privilege).
     - `WAIT_FOR_NODE_ADDRESS: "true"`, `RETRY_INTERVAL: "5s"`, `RETRY_ATTEMPTS: "120"`, `METRICS_ADDRESS: ":8080"` (`/healthz` liveness and `/readyz` readiness), `LOG_JSON: "true"`, and `terminationGracePeriodSeconds: 330`.

3. **Scoped `NetworkPolicy` (`platform/kubeip-egress` & `traefik` `podSelector` Hardening)**:
   - Selects only `podSelector: {matchLabels: {app.kubernetes.io/name: kubeip}}` in `platform` with `policyTypes: [Ingress, Egress]` and `ingress: []` (blocks pod ingress, including `:8080` metrics, from cluster/external traffic while allowing kubelet probes).

   - Egress permits strictly: `kube-system` DNS (`k8s-app In [kube-dns, node-local-dns]` UDP/TCP `53`), `kube-apiserver` (RFC1918 `:443/:6443`), GKE Workload Identity metadata (`169.254.169.254/32:80,988`), and TCP `443` on `0.0.0.0/0` minus RFC1918/CGNAT/link-local (`10.0.0.0/8`, `172.16.0.0/12`, `192.168.0.0/16`, `100.64.0.0/10`, `169.254.0.0/16`) so `kubeip` reaches both GCP Compute/IAM APIs and GKE's public `kube-apiserver` endpoint while blocking all internal lateral egress.

   - Existing `platform` ingress policies in `deploy/projects/{pn,health,blog}/boundary/network-policy.yaml` and `deploy/platform/vault/network-policy.yaml` (`openbao-ingress-policy`) narrow `namespaceSelector: {name: platform}` with `podSelector: {matchLabels: {app.kubernetes.io/name: traefik}}` so `DaemonSet/platform/kubeip` receives zero ingress access to tenant pods or OpenBao.

4. **Single-Termination Platform Edge TLS & Host-Port Confinement**:
   - Preserves [CONTRACT_TLS_INGRESS.md](../../contracts/CONTRACT_TLS_INGRESS.md) (`TLSStore/default` and HTTP-01 Let's Encrypt certificates managed by `cert-manager`).

   - `Deployment/platform/traefik` keeps non-root `UID 65532`, `capabilities.drop: ["ALL"]`, `strategy: Recreate`, `nodeSelector: {"cloud.google.com/gke-provisioning": "standard"}`, zero `hostNetwork`, and exact `hostPort: [80, 443]`.

   - `Service/platform/traefik` sets `kustomize.toolkit.fluxcd.io/force: enabled` (avoiding SSA `Forbidden` on apiserver-owned `nodePort`/`healthCheckNodePort`); `Kustomization/traefik` sets `wait: false` so `healthChecks: [Deployment/platform/traefik]` runs instead of being ignored by `wait: true`; and `Kustomization/kubeip` sets `dependsOn: [governance, traefik]`, `deletionPolicy: WaitForTermination`, `wait: false`, and `healthChecks: [DaemonSet/platform/kubeip]` so the L4 NLB releases `gke-ingress-ip` before `kubeip` starts and teardown keeps `kubeip`'s ServiceAccount/RBAC alive until `RELEASE_ON_EXIT` completes.

   - Zero `LoadBalancer` and zero `NodePort` Services are permitted anywhere on `gke`; `hostPort` is admitted only on `platform/Deployment/traefik` (enforced by updated `gke_edge.py`, Invariant 10 in `render-invariants.py`, and `platform-preflight.py`).

5. **VPC Firewall 1:1 VM NAT Rule & Reduced VM Surface**:
   - `nacfson-gke-allow-web` removes `destination_ranges` while preserving `source_ranges: ["0.0.0.0/0"]`, `target_service_accounts: [gke-nodes]`, and `tcp` ports `["80", "443"]`, because GCP 1:1 external NAT translates packet destination IPs to the node VM's internal `10.20.0.0/22` address before VPC ingress firewall evaluation. Retiring `spot-controllers` removes TCP `80/443` firewall exposure from the second Spot VM as well.

6. **Single-Node Rollout Safety & Ephemeral Job Accounting**:
   - [platform-preflight.py](../../scripts/ci/platform-preflight.py) excludes `kind in ("Job", "CronJob")` (`85m` CPU / `416Mi` RAM) from steady-state `plat_req_cpu`/`plat_lim_mem` while preserving the explicit `50m / 192Mi` backup headroom gate on `ondemand-core`.

   - `kustomize-controller` enforces `strategy: {type: RollingUpdate, rollingUpdate: {maxSurge: 0, maxUnavailable: 1}}`, matching Keycloak and all project Deployments so rollouts never surge-stall against the `150m` free CPU window.

   - `source-controller` uses `strategy: type: Recreate`, so Stage C splits into PR 3a (manifest drain while `spot-controllers` stays `Ready`) and PR 3b (`spot-controllers` removal in [capacity.yaml](../../clusters/gke/capacity.yaml) and Terraform) so neither cutover nor rollback can strand Flux `0/1 Pending`.

   - Daily backup CronJobs run staggered (`postgres-daily-backup` at `00:00 UTC` and `openbao-daily-snapshot` at `00:15 UTC`, both with `concurrencyPolicy: Forbid`).

7. **Single-Node Failure Domain & Growth Guardrails**:
   - GKE `REGULAR` auto-upgrade/repair (`18:00–22:00 UTC`) replaces `ondemand-core` in-place (`max_surge = 0, max_unavailable = 1`), incurring approx. `6–10 min` total outage (VM recreate plus `kubeip` IP release/reattach). On an unclean VM crash where `RELEASE_ON_EXIT` cannot execute, `gke-ingress-ip` remains attached until GCP finishes terminating the dead VM (`kubeip` retries `120 x 5s = 10 min`).

   - `oci-link` (`wg-slot-agent`, `hostNetwork: true`, outbound UDP to OCI Kafka brokers) re-handshakes cleanly (~`1–5s` blip) when `kubeip` swaps the VM's External NAT to `gke-ingress-ip`, gains a static outbound IP, and drops 1 duplicate Spot-node WireGuard slot.

   - **4th-project CPU ceiling**: with `500m` application CPU capacity, the `1/4` slice is `125m` (`< 150m` required by `proj-pn` and `proj-health`). Onboarding a 4th tenant project requires trimming Flux/project CPU requests or adding compute before preflight will admit it.

---

## 3. High-Level Topology

```mermaid
flowchart LR
  Browser["User Browser"] -->|"HTTPS (*.nacfson.cloud)"| EIP["gke-ingress-ip (1:1 VM NAT on ondemand-core)"]
  EIP -->|"nacfson-gke-allow-web (TCP 80/443 -> gke-nodes)"| Traefik["Deployment/traefik (hostPort 80/443, Service ClusterIP)"]
  Traefik -->|"TLSStore/default + IngressRoute"| Apps["proj-pn, proj-health & proj-blog"]

  subgraph OnDemand["ondemand-core (1 x e2-standard-2, Standard)"]
    Traefik
    KubeIP["DaemonSet/platform/kubeip (25m / 32Mi-64Mi, WI GSA)"]
    Apps
    Platform["identity, database, vault, observability & oci-link"]
    Controllers["flux-system (x2) & cert-manager (x3)"]
  end

  KubeIP -->|"Workload Identity + GCP Compute API"| EIP
  KubeIP -->|"Lease lock (kubeip-lock in platform)"| APIServer["kube-apiserver"]
```

---

## 4. GKE Budget, Preflight Math & Constitution Alignment

Consolidating onto `1 x e2-standard-2` (`ondemand-core`) with `kubeip` (`25m` req CPU, `32Mi` req / `64Mi` lim RAM) and retiring `spot-controllers` (`1 x e2-small` Spot) brings all 23 steady-state pods onto `ondemand-core` while dropping `400m / 736Mi` of Spot `systemReserved` overhead and 2 redundant Spot-node DaemonSet pods (`fluent-bit` `25m/64Mi` + `wg-slot-agent` `10m/32Mi`). Fixing F-05 in [platform-preflight.py](../../scripts/ci/platform-preflight.py) (excluding `85m / 416Mi` of ephemeral Jobs/CronJobs from steady-state platform reservations) keeps the `n = 3` slice at `166m / 704Mi`, passing `proj-pn` and `proj-health` (`150m / 384Mi`).

| Metric | Current Baseline (2-Node + L4 NLB) | Stage B (2-Node + `kubeip`) | Stage C Target (1-Node + `kubeip`, F-05 Fixed) | Contract Threshold / Headroom |
| :--- | :--- | :--- | :--- | :--- |
| **Cluster Allocatable** | `2870m` / `7158Mi` | `2870m` / `7158Mi` | `1930m` / `5800Mi` | Matches [capacity.yaml](../../clusters/gke/capacity.yaml) (`nodeCount: 1`) |
| **System Reserved** | `1280m` / `2136Mi` | `1280m` / `2136Mi` | `880m` / `1400Mi` | Drops `400m` / `736Mi` Spot node system overhead |
| **Platform Reservations** | `1925m` / `4872Mi` | `1950m` / `4936Mi` | `1430m` / `3688Mi` | Excludes `85m` / `416Mi` ephemeral Jobs/CronJobs (F-05); drops `35m` / `96Mi` Spot DaemonSets; includes `25m` / `64Mi` `kubeip` |
| **Application Capacity** | `945m` / `2286Mi` | `920m` / `2222Mi` | `500m` / `2112Mi` | `allocatable - platformReservations` |
| **1/3 Project Slice (`n = 3`)** | `315m` / `762Mi` | `306m` / `740Mi` | `166m` / `704Mi` | Minimum `150m` / `384Mi` (`proj-pn` peak); `16m` CPU / `320Mi` RAM margin |
| **1/4 Project Slice (`n = 4`, Future)** | `236m` / `571Mi` | `230m` / `555Mi` | `125m` / `528Mi` | Exceeded by `150m` floor; requires CPU trim or compute scale-up before adding a 4th project |
| **`ondemand-core` Steady-State** (`1050m` / `4400Mi` avail) | `680m` req / `2432Mi` req / `2560Mi` lim | `705m` req / `2464Mi` req / `2624Mi` lim | `900m` req / `2784Mi` req / `3120Mi` lim | `150m` CPU and `1616Mi` req / `1280Mi` lim free (min `50m` / `192Mi` backup headroom; `3405m` CPU lim = `1.7x` burst on 2 vCPU) |
| **`spot-controllers` Steady-State** (`540m` / `622Mi` avail) | `230m` req / `416Mi` req / `592Mi` lim | `230m` req / `416Mi` req / `592Mi` lim | Retired (`0` nodes) | Pool destroyed in Stage C PR 3b Terraform apply after PR 3a drains pods |

No [CONSTITUTION.md](../../CONSTITUTION.md) amendment is needed: this design returns `gke` to [spec012-gke-platform-migration.md](./spec012-gke-platform-migration.md)'s `hostPort: 80/443` edge model backed by `kubeip`, superseding only [spec015-gke-terraform-infra.md](./spec015-gke-terraform-infra.md)'s L4 pass-through LoadBalancer edge rule in `gke_edge.py` and `render-invariants.py`, and shrinking GKE from two node pools to a single `ondemand-core` pool while preserving all `proj-*` isolation and `1/n` budget invariants.

---

## 5. Locked Architecture Decisions (D1-D6)

| ID | Decision | Chosen Option | Summary & Key Rationale |
| :--- | :--- | :--- | :--- |
| **D1** | **Edge replacement scope** | **`kubeip` `2.4.0` + Traefik `hostPort: 80/443` + `ClusterIP`** | Eliminates the approx. `18.25 USD/mo` L4 NLB forwarding rule while preserving Traefik edge TLS ([CONTRACT_TLS_INGRESS.md](../../contracts/CONTRACT_TLS_INGRESS.md)), real visitor IPs, and zero DNS changes. |
| **D2** | **Node pools, controllers & disks** | **Retire `spot-controllers`; consolidate onto 1-node `ondemand-core` (keep `30 GB pd-balanced` & 4 PVCs)** | Saves an extra approx. `11.6–14.3 USD/mo`, eliminates Spot preemptions for Flux and `cert-manager`, drops duplicate Spot DaemonSets, and isolates disk/PVC changes out of Spec 017. |
| **D3** | **`kubeip` `2.4.0` lifecycle, RBAC & Flux wiring** | **`RECONCILE_INTERVAL=0s`, `RELEASE_ON_EXIT=true`, `LEASE_NAMESPACE=platform`, `LABEL_ASSIGNED_ADDRESS=false`, `WaitForTermination`, `traefik` `force` + `wait: false`** | Satisfies upstream `cmd/lifecycle.go:62` invariant, releases `gke-ingress-ip` cleanly on exit/rollback, keeps leases inside Flux-allowlisted `platform`, drops `nodes: patch`, and wires `Kustomization/kubeip` (`dependsOn: [governance, traefik]`, `deletionPolicy: WaitForTermination`, `wait: false`, `healthChecks: [DaemonSet/platform/kubeip]`) plus `Service/traefik` `kustomize.toolkit.fluxcd.io/force: enabled` and `Kustomization/traefik` `wait: false` to prevent forward SSA `Forbidden` / `IN_USE` races and rollback RBAC-teardown / `wait: true` deadlocks. |
| **D4** | **Rollout sequencing** | **Four staged PRs (PR 1 Stage A prep [merged #234] -> PR 2 Stage B edge cutover -> PR 3a Stage C manifest drain -> PR 3b Stage C Spot pool retirement)** | Isolates ingress cutover from node-pool retirement, updates all edge preflight/contract/test/handbook gates together in PR 2, and splits Stage C so `source-controller` (`strategy: type: Recreate`) is never stranded `0/1 Pending` during cutover or rollback while keeping CI green at every PR boundary. |
| **D5** | **`ondemand-core` upgrade strategy** | **Stage A in-place `max_surge = 0, max_unavailable = 1`; Stage C simplifies `nodepools.tf`** | Stage A already updated `ondemand-core` upgrade settings in-place with zero node replacement; Stage C PR 3b retires `spot-controllers` and removes the Spot ternary from [nodepools.tf](../../infra/gcp/gke/nodepools.tf). |
| **D6** | **Preflight ephemeral Job accounting & 1-node rollout guards** | **Exclude `Job`/`CronJob` in `platform-preflight.py` + `kustomize-controller` `maxSurge: 0` + staggered backups (`00:15 UTC`)** | Unlocks the `85m / 416Mi` F-05 double-count so 1-node `1/3` slice stays `166m / 704Mi` while retaining the `50m / 192Mi` headroom check, prevents rollout surges, and prevents concurrent backup CPU contention. |

---

## 6. Four-PR Staged Rollout, Cutover & Rollback Outline

1. **PR 1 (Stage A — Zero-Downtime Prep — Merged via PR #234, `d44d803`)**:
   - Landed `infra/gcp/shared-values.json`, `infra/gcp/gke/{locals,ingress,outputs,nodepools}.tf` (`kubeip=reserved` address label, firewall without `destination_ranges`, `kubeip-agent` WI GSA and custom role, `max_surge = 0, max_unavailable = 1` on `ondemand-core`), `deploy/platform/governance/manual-change-policy.yaml` (`platform/kubeip` lease allowlist), `tests/infra/test_terraform_protections.py`, and `docs/platform-architecture.html`.

   - Operator prerequisite before PR 2: run targeted Stage A `terraform plan`/`apply` (touching only `google_compute_address.ingress`, `google_compute_firewall.web_ingress`, the 4 `kubeip` IAM resources, and `google_container_node_pool.pools["ondemand-core"]`, with zero node replacement) and verify address labels, firewall rule, and auth smoke tests while L4 NLB stays active.

2. **PR 2 (Stage B — L4 Load Balancer Removal & `kubeip` Edge Cutover)**:
   - Keep `spot-controllers` running throughout Stage B to isolate ingress cutover risk. Add `clusters/gke/kubeip/` wired in `clusters/gke/layers.yaml` with `dependsOn: [governance, traefik]`, `deletionPolicy: WaitForTermination`, `wait: false`, and `healthChecks: [DaemonSet/platform/kubeip]`. Switch `deploy/platform/traefik/deployment.yaml` to `hostPort: 80/443`, update `deploy/platform/traefik/service.yaml` to `type: ClusterIP` with `kustomize.toolkit.fluxcd.io/force: enabled`, and set `wait: false` on `Kustomization/traefik` in `clusters/gke/layers.yaml`.

   - Update all edge CI, contract, test, and handbook gates in PR 2: `scripts/ci/platform-preflight.py` (remove `gke_edge.is_allowed_edge_lb` LoadBalancer allow-rule so zero `LoadBalancer` Services are permitted on `gke`), `scripts/ci/gke_edge.py`, `scripts/ci/render-invariants.py`, `scripts/ci/check-gcp-shared-values.py`, `tests/preflight/test_platform_preflight.py` (`test_30a..30e`), `tests/preflight/test_render_invariants_gke_edge.py`, `tests/infra/test_check_gcp_shared_values.py`, `deploy/projects/{pn,health,blog}/boundary/network-policy.yaml` & `deploy/platform/vault/network-policy.yaml` (`traefik` `podSelector` hardening), [CONTRACT_ISOLATION_BUDGET.md](../../contracts/CONTRACT_ISOLATION_BUDGET.md) (§1.4, §2), [docs/platform-architecture.html](../platform-architecture.html), and edge runbooks/docs.

   - **Operator prerequisites before merging PR 2**: (a) apply Stage A Terraform in `infra/gcp/gke/`, and (b) mirror `doitintl/kubeip-agent:2.4.0@sha256:d63ee27122d07a70830f43a631857203d801e6256c0dc5111e790ab0630a152b` into `asia-northeast3-docker.pkg.dev/nacfson-pipeline/nacfson-public/kubeip-agent:2.4.0`.

   - After merge and Flux reconciliation (~`1–3 min` ingress transition while `gke-ingress-ip` moves from L4 NLB forwarding rule to `ondemand-core` VM NAT), verify: `gcloud compute forwarding-rules list --filter="region:asia-northeast3"` is empty, `gcloud compute addresses describe gke-ingress-ip --region asia-northeast3` reports `IN_USE` on `ondemand-core`, all 4 HTTPS hosts return Let's Encrypt TLS + valid HTTP status, and `./scripts/verify/smoke-auth-chain.sh --env gke` passes.

   - **Stage B Rollback (Mandatory 2-Step Sequence)**:

     1. Detach `gke-ingress-ip` back to `RESERVED` **before** restoring `LoadBalancer`: remove `DaemonSet/platform/kubeip` first while keeping `ServiceAccount/platform/kubeip` and its RBAC intact (or pause `Kustomization/kubeip` and reset `ondemand-core`'s `External NAT` access config to ephemeral via `gcloud`), and verify `gcloud compute addresses describe gke-ingress-ip --region asia-northeast3` reports `RESERVED`.

     2. Only after `gke-ingress-ip` is `RESERVED`, revert PR 2 so Flux restores `Service/platform/traefik` (`type: LoadBalancer`) and prunes `clusters/gke/kubeip/` cleanly (`Kustomization/traefik` `wait: false` avoids stalling while GCP attaches the LB IP).

3. **PR 3a (Stage C Part 1 — Manifest Drain & F-05 Preflight Fix, `spot-controllers` Still Running)**:
   - Update `scripts/ci/platform-preflight.py` (F-05: exclude `Job`/`CronJob` from steady-state `plat_req_cpu`/`plat_lim_mem`), `clusters/gke/flux-system/kustomization.yaml` (drop Spot selector/tolerations; set `kustomize-controller` `maxSurge: 0, maxUnavailable: 1`), `clusters/gke/layers.yaml` (drop Spot selector/tolerations on `cert-manager`), `deploy/platform/observability/fluent-bit-daemonset.yaml` & `clusters/gke/oci-link/daemonset.yaml` (drop Spot tolerations), `deploy/platform/vault/backup-cronjob.yaml` (`"15 0 * * *"`), `tests/preflight/test_platform_preflight.py` (F-05 assertions), `tests/observability/test_observability_manifests.py`, and [docs/platform-architecture.html](../platform-architecture.html).

   - Keep `clusters/gke/capacity.yaml`, `infra/gcp/shared-values.json`, and `infra/gcp/gke/nodepools.tf` untouched in PR 3a so `spot-controllers` stays alive and `check-gcp-shared-values.py` stays green during drain.

   - **Live Drain Verification Gate before PR 3b**: Wait for Flux to reschedule all 5 `flux-system`/`cert-manager` pods onto `ondemand-core` and terminate Spot-node `fluent-bit`/`wg-slot-agent`; confirm `0` non-`kube-system` pods remain on `spot-controllers` and Flux, `cert-manager`, and auth smoke tests are healthy before merging PR 3b.

4. **PR 3b (Stage C Part 2 — `spot-controllers` Retirement, 1-Node Capacity & Spec Promotion)**:
   - Prerequisite: PR 3a merged, reconciled, and verified with `0` non-`kube-system` pods on `spot-controllers`.

   - Update `clusters/gke/capacity.yaml`, `infra/gcp/shared-values.json`, `infra/gcp/gke/nodepools.tf` (drop Spot ternary), unit tests (`test_platform_preflight.py`, `tests/infra/test_check_gcp_shared_values.py`, `tests/infra/test_terraform_protections.py`), [spec015-gke-terraform-infra.md](./spec015-gke-terraform-infra.md), [SITEMAP.md](./SITEMAP.md), [ARCHITECTURE.md](../../ARCHITECTURE.md), [DEPENDENCIES.md](../../DEPENDENCIES.md), [docs/platform-architecture.html](../platform-architecture.html), [gke-terraform.md](../runbooks/gke-terraform.md), and promote this draft to `docs/designs/spec017-gke-kubeip-edge.md`.

   - **Live Cutover after PR 3b Merges**: Run `terraform plan`/`apply` in `infra/gcp/gke/`, confirming ONLY `google_container_node_pool.pools["spot-controllers"]` is destroyed (`ondemand-core` untouched).

   - **Stage C Safe 2-Step Rollback** (mandatory because `source-controller` uses `strategy: type: Recreate`): (1) Revert **PR 3b** first and run `terraform apply` to recreate `spot-controllers` (~`3 min`), verifying the Spot node is `Ready` (if `asia-northeast3-a` has a Spot stockout, do not proceed to step 2 until a Spot node is `Ready`); (2) only after `spot-controllers` is `Ready`, revert **PR 3a** so Flux reschedules `flux-system`/`cert-manager` back onto Spot without stranding `source-controller` `0/1 Pending`.
