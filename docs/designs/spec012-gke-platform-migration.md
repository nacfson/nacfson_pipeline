# Spec 012: GKE Platform Portability & Full-State Cutover

- **Author:** nacfson
- **Date:** 2026-11-10
- **Status:** Implemented (edge ingress updated from `hostPort` to L4 pass-through LoadBalancer by [Spec 015](./spec015-gke-terraform-infra.md); GKE `error-detector` and OCI observability completed by [Spec 014](./spec014-observability-and-ai-proxy.md))

---

## Overview

Spec 012 migrates `nacfson_pipeline` from a single-VM Oracle Cloud K3s cluster (`vps-k3s`) to a Zonal Google Kubernetes Engine (GKE) Standard cluster (`clusters/gke/`) in GCP project `nacfson-pipeline` (`asia-northeast3-a` Seoul) while keeping `clusters/local-k3s/` synchronized on identical cloud-agnostic Kubernetes primitives.

The architecture pairs a 2-node hybrid topology (**Design 1**: `1 × e2-standard-2` On-Demand `ondemand-core` + `1 × e2-small` Spot `spot-controllers`) with:
- Portable `networking.k8s.io/v1` `NetworkPolicy` manifests replacing all 4 `cilium.io/v2` `CiliumNetworkPolicy` resources.
- Publicly readable Google Artifact Registry (`GAR`) `@sha256` pulls built via Google Cloud Build, retiring `vault-registry-proxy` across all environments.
- Per-node Fluent Bit recovery state (`/var/lib/fluent-bit-state`) with `[OUTPUT] kafka` (`logs.proj.valid` and `logs.proj.quarantine`) shipping logs over WireGuard to the OCI Kafka cluster ([Spec 013](./spec013-oci-kafka-cluster.md)), removing in-cluster `StatefulSet/victorialogs` from GKE.
- A SHA-256-verified full-state cutover bundle (`scripts/ops/cutover-bundle.sh`) migrating OpenBao (`gcpckms` auto-unseal via GKE Workload Identity), PostgreSQL (`keycloak` + `proj_*`), and pre-seeded edge TLS Secrets in a single-shot cutover, immediately freeing `vps-k3s` OCI capacity to become Kafka VM `A1-1`.

---

## The Problem

1. **Single-Node K3s Coupling:** `deploy/` relied on 4 `CiliumNetworkPolicy` (`toFQDNs`) manifests, K3s `local-path` storage classes, and a K3s `/etc/rancher/k3s/registries.yaml` registry mirror backed by `vault-registry-proxy`. Managed GKE Dataplane V2 does not support `CiliumNetworkPolicy` or node-level K3s registry mirrors.
2. **Multi-Node Log Collector Contention:** `DaemonSet/fluent-bit` used a single `ReadWriteOnce` `PVC/fluent-bit-state`, which triggers `Multi-Attach` failures across multiple GKE nodes, while `emptyDir` loses SQLite file-offset bookmarks and unacknowledged chunks on pod restarts or cross-cloud WAN outages.
3. **Identity & Unattended Recovery Risk During Cutover:** Restoring only `proj_*` databases orphans user `(issuer, subject)` identities in Keycloak, restoring an OpenBao Raft snapshot overwrites `auth/kubernetes/config` with `vps-k3s` CA/JWT credentials, and Shamir-sealed `openbao-0` cannot auto-unseal unattended across GKE node upgrades.
4. **Resource Contention Between Production & OCI Kafka:** Running Kubernetes on `vps-k3s` consumed OCI Always Free A1 capacity needed for the replicated OCI Kafka cluster ([Spec 013](./spec013-oci-kafka-cluster.md)).

---

## Goals

- Provide a declarative `clusters/gke/` FluxCD overlay and synchronized `clusters/local-k3s/` overlay that render and pass multi-node, per-pool, and $1/n$ preflight validation offline in under 60 seconds (`SC-001`).
- Replace `CiliumNetworkPolicy` with standard `networking.k8s.io/v1` `NetworkPolicy` and migrate first-party image builds/pulls to Cloud Build + publicly readable GAR (`@sha256`), retiring `vault-registry-proxy`.
- Replace `PVC/fluent-bit-state` with per-node `hostPath: /var/lib/fluent-bit-state` (`tail.db` + `storage.type filesystem`, capped at `256 MiB`/node) and `[OUTPUT] kafka` (`acks=-1`) with zero lost or duplicated log lines across pod restarts during a 2-minute downstream outage (`SC-002`).
- Export, SHA-256 verify, and restore `openbao.snap` (re-binding K8s auth and migrating seal to `gcpckms`), `keycloak.dump.gz`, `proj_*.dump.gz`, edge TLS Secrets, and `victoria-logs-data.tar.gz` with 100% `(issuer, subject)` continuity (`SC-003`) and zero HTTPS warning window at DNS cutover (`SC-004`).
- Repurpose `vps-k3s` into OCI Kafka VM `A1-1` within the Gate 4 cutover window and retire `clusters/vps-k3s/`.

---

## Non-Goals

- **Cross-Cloud Kafka Cluster Provisioning & Stream Observability:** Provisioning OCI Kafka VMs (`A1-1`, `A1-2`, `Micro-1`, `Micro-2`) and deploying Vector/Loki/Grafana belong to [Spec 013](./spec013-oci-kafka-cluster.md) and [Spec 014](./spec014-observability-and-ai-proxy.md). Spec 012 omits `StatefulSet/victorialogs` on GKE and pauses `Deployment/error-detector` at `replicas: 0` (retaining its `25m / 64Mi` pre-reserved slot via `max(replicas, 1)`).
- **GKE Terraform Automation & L4 LoadBalancer Migration:** Initially scoped for `hostPort: 80/443`, GKE cluster IaC and replacement of `hostPort` with a regional L4 pass-through LoadBalancer were subsequently handled by [Spec 015](./spec015-gke-terraform-infra.md).
- **Retiring `local-k3s`:** `clusters/local-k3s/` remains maintained in lockstep to preserve cloud-agnostic portability ([Constitution Principle VI](../governance/CONSTITUTION.md)).
- **Keycloak 25+ Upgrade:** `--features=persistent-user-sessions` requires Keycloak 25+ and is deferred post-cutover so Keycloak `24.0.5` boots cleanly against the restored `vps-k3s` database during Gate 4.

---

## Key Decisions & Clarifications

### Clarifications (Session 2026-11-10)
- **Public GAR (`allUsers` reader) & `vault-registry-proxy` retirement:** Make `asia-northeast3-docker.pkg.dev/nacfson-pipeline/nacfson-public` publicly readable (`roles/artifactregistry.reader` to `allUsers`, matching public GitHub repos) so both `gke` and `local-k3s` pull identical `@sha256` digests without credentials.
- **Portable `NetworkPolicy` over `CiliumNetworkPolicy`:** Replace all 4 `CiliumNetworkPolicy` (`toFQDNs`) manifests directly in `deploy/` with standard `networking.k8s.io/v1` `NetworkPolicy` opening TCP `:443` (`0.0.0.0/0` minus RFC1918 and `169.254.169.254/32`) on `pn-backend`, `vault-ai-proxy`, and `vault-notify-proxy`.
- **Day-1 Fluent Bit `[OUTPUT] kafka` & VictoriaLogs removal on GKE:** Remove `StatefulSet/victorialogs`, `Service/victorialogs`, and `NetworkPolicy/victorialogs-ingress` immediately in `clusters/gke/observability/`, and configure Fluent Bit `[OUTPUT] kafka` (`acks=-1`, topics `logs.proj.valid` and `logs.proj.quarantine`, `256M` total disk cap) targeting `10.200.0.11..13:9092`.
- **`local-k3s` retention:** Keep `clusters/local-k3s/` aligned with portable `NetworkPolicy`, public GAR pulls, and Fluent Bit Solution B recovery.
- **Design 1 Hybrid Node Split:** Keep 100% of live user traffic, OIDC token introspection (`keycloak`), Vault proxies, and `ReadWriteOnce` PVC workloads on On-Demand `ondemand-core`, while offloading strictly PVC-free `cert-manager` (×3) and `flux-system` (×2) onto `spot-controllers` (`e2-small` Spot, tainted `cloud.google.com/gke-spot=true:NoSchedule`).
- **GCP Coordinates & Region-Agnostic Preflight:** Target GCP project `nacfson-pipeline` in `asia-northeast3` / `asia-northeast3-a` (Seoul), while preflight accepts `[a-z0-9-]+-docker.pkg.dev/nacfson-pipeline/nacfson-public/` so switching to `asia-northeast1-a` (Tokyo) requires zero code changes.

### Research Decisions (`R1`–`R9`) & Live Cluster Revision (2026-11-15)
- **`R1` — Node Pool Sizing (Revised 2026-11-15):** Originally estimated as `1 × e2-medium` (`940m` / `2,972 MiB`) + `1 × e2-small` (`940m` / `1,436 MiB`), first live GKE deployment revealed GKE system pods (`anetd`, two `kube-dns`, `gke-metadata-server`, managed `kube-state-metrics`, CSI and metrics agents) requested `846m` CPU / `1,334 MiB` on `ondemand-core`, leaving `e2-medium` (`940m` allocatable) unable to schedule `postgres`, `keycloak`, Vault proxies, or `proj-*`. `ondemand-core` was upgraded to **`e2-standard-2`** (`1,930m` CPU / `5,800 MiB` RAM allocatable; `systemReserved` measured at `880m` / `1,400 MiB`), and `spot-controllers` (`e2-small`) measured `systemReserved: 400m / 736 MiB` (`940m` / `1,358 MiB` allocatable). Monthly cluster node cost shifted from ~$39 to ~$70, raising the [Spec 015](./spec015-gke-terraform-infra.md) budget alert from $80 to $110.
- **`R2` — Edge Ingress:** Originally designed as `Deployment/traefik` (`v3.3.4`, `strategy: Recreate`, `runAsUser: 65532`) binding `hostPort: 80/443` with `Service` `type: ClusterIP` to avoid a $18/mo GCP LoadBalancer. **Superseded by [Spec 015](./spec015-gke-terraform-infra.md)** (`2026-11-14`), which replaced `hostPort` with a single GKE regional L4 pass-through `LoadBalancer` (`loadBalancerClass: networking.gke.io/l4-regional-external`, `externalTrafficPolicy: Local`) on reserved IP `gke-ingress-ip`.
- **`R3` — Multi-Node & Per-Pool $1/n$ Preflight Math:** `scripts/ci/platform-preflight.py` multiplies `DaemonSet` reservations by `nodeCount` (per tolerated pool), validates per-pool schedulability, and applies GKE right-sizing patches (`keycloak` `832Mi`, `pn-backend` `256Mi`, `health-backend` `256Mi`, `blog-web` `128Mi`, `flux-system` `128Mi` × 2, `cert-manager` `128Mi/64Mi/48Mi`) in `clusters/gke/` without altering `clusters/local-k3s/` baseline limits.
- **`R4` — Cloud-Agnostic `NetworkPolicy` & OpenBao KMS Egress:** Sets `policy-cidr-match-mode: "nodes"` in `deploy/platform/cni/` (`local-k3s`) so standard `ipBlock` matches the single-node `kube-apiserver`, and patches `openbao-ingress-policy` in `clusters/gke/layers.yaml` to permit `169.254.169.254/32:80,988` (Workload Identity) and `199.36.153.8/30:443` (`private.googleapis.com` for Cloud KMS).
- **`R5` — Cloud Build + Public GAR & `vault-registry-proxy` Retirement:** Multi-arch (`linux/amd64,linux/arm64`) images build via `deploy/gcp/cloudbuild.yaml`, governed by `deploy/gcp/gar-cleanup-policy.json` (retain latest `2` digests per package, purge untagged >7d to stay under `0.5 GB/mo` Free Tier).
- **`R6` — Fluent Bit Solution B & Kafka Output:** Replaces `PVC/fluent-bit-state` with `/var/lib/fluent-bit-state` (`DirectoryOrCreate`) + Spot toleration, filesystem emitters, and GKE `[OUTPUT] kafka` (`192M` valid + `64M` quarantine = `256M`/node).
- **`R7` — OpenBao Snapshot Restore & `gcpckms` Migration:** Restores Shamir snapshot under suspended Flux `vault` + `identity`, re-binds GKE K8s auth CA/JWT, then migrates seal to `gcpckms` via `bao operator unseal -migrate`.
- **`R8` — Full-State Migration Bundle:** Extends `scripts/ops/db-migrate-dump.sh` (`--keycloak`) and introduces `scripts/ops/cutover-bundle.sh` (`export` | `verify` | `restore`) over a `0700` out-of-git bundle.
- **`R9` — Constitution Amendment `2.3.0`:** Narrowly amends [`CONSTITUTION.md`](../governance/CONSTITUTION.md) for (1) `DaemonSet/fluent-bit` `/var/lib/fluent-bit-state` RW alongside `/var/log/pods` RO in `observability`, (2) public GAR `@sha256` hosting alongside GHCR, and (3) `ServiceAccount/openbao` keyless Workload Identity for `gcpckms` auto-unseal.

### Gates 1–4 & Implementation Milestones (`T001`–`T035`)
Execution followed four mandatory gates and 35 tasks (`T001`–`T035`):
- **Gate 1 (Offline Code & Preflight — `T001`–`T035`):** Setup `deploy/gcp/` and `clusters/gke/` scaffolding (`T001`–`T003`); ratify Constitution `2.3.0`, allowlist GKE admission principals, retire `vault-registry-proxy`, support GAR digests in `image-bump-request`, and remove `local-path` from `error-detector` (`T004`–`T009`); replace `CiliumNetworkPolicy` with portable `NetworkPolicy`, configure Traefik edge, `clusters/gke/` capacity/Flux/project overlays, and multi-node preflight/invariant scripts (`T010`–`T022`); implement Fluent Bit Solution B + GKE `[OUTPUT] kafka` overlay (`T023`–`T027`); implement `--keycloak` dump, GKE `vault-configure-k8s-auth.sh`, and `cutover-bundle.sh` (`T028`–`T032`); synchronize docs and pass full offline render/test validation (`T033`–`T035`).
- **Gate 2 (`local-k3s` Collector Outage Drill):** Scale `victorialogs` to `0`, emit 200 Contract v3 log lines in `proj-pn`, restart `DaemonSet/fluent-bit` mid-outage, restore `victorialogs`, and verify 200/200 lines arrive with 0 gaps and 0 duplicates.
- **Gate 3 (Local Full-State Restore Drill):** `cutover-bundle.sh export` (read-only from `vps-k3s`) → `verify` → `restore --target local-k3s` → `scripts/verify/smoke-auth-chain.sh --env local-k3s`.
- **Gate 4 (Single-Shot GKE Cutover & `vps-k3s` Repurposing):** Provision GKE via Spec 015 Terraform, verify `kubectl get endpoints kubernetes -n default` (adding a `/32` `:443` `ipBlock` to `openbao-ingress-policy` if public), bootstrap Flux on `clusters/gke/`, run `cutover-bundle.sh restore --target gke --migrate-kms`, verify HTTPS + OIDC via `curl --resolve` and `smoke-auth-chain.sh`, flip DNS `A` records to `ingress_ip`, verify `openbao-0` auto-unseal across pod deletion, and immediately delete/recreate `vps-k3s` as OCI Kafka VM `A1-1` while retiring `clusters/vps-k3s/`.

---

## Technical Plan (Architecture)

### 1. Multi-Node Capacity & Pool Placement (`ClusterCapacityProfile` & `NodePoolAllocation`)

`clusters/gke/capacity.yaml` declares the two-pool `ClusterCapacityProfile` validated by `scripts/ci/platform-preflight.py`:

```yaml
environment: gke
nodeName: gke-zonal-standard
observedAt: "2026-11-15T00:00:00Z"
nodeCount: 2
allocatable:
  cpuMillicores: 2870
  memoryMib: 7158
systemReserved:
  cpuMillicores: 1280
  memoryMib: 2136
pools:
  - name: ondemand-core
    machineType: e2-standard-2
    nodeCount: 1
    provisioning: standard
    allocatable:
      cpuMillicores: 1930
      memoryMib: 5800
    systemReserved:
      cpuMillicores: 880
      memoryMib: 1400
    labels:
      kubernetes.io/os: "linux"
      cloud.google.com/gke-provisioning: "standard"
    taints: []
  - name: spot-controllers
    machineType: e2-small
    nodeCount: 1
    provisioning: spot
    allocatable:
      cpuMillicores: 940
      memoryMib: 1358
    systemReserved:
      cpuMillicores: 400
      memoryMib: 736
    labels:
      kubernetes.io/os: "linux"
      cloud.google.com/gke-spot: "true"
      cloud.google.com/gke-provisioning: "spot"
    taints:
      - "cloud.google.com/gke-spot=true:NoSchedule"
```

#### Preflight Multi-Node & Per-Pool Invariants
1. **Pool Sum Consistency:** `sum(p.nodeCount) == nodeCount`, `sum(p.allocatable) == allocatable`, and `sum(p.systemReserved) == systemReserved`; mismatch fails Rule 1 (`STATUS_REJECTED_NO_MEASUREMENT`).
2. **DaemonSet Multiplier:** Every platform `DaemonSet` (`fluent-bit`) has `requests.cpu` and `limits.memory` multiplied by the number of nodes whose taints it tolerates (`2 ×` on `gke`).
3. **Spot Workload Allowlist:** Only PVC-free background controller `Deployment`s (`cert-manager`, `cert-manager-cainjector`, `cert-manager-webhook` in `cert-manager`; `source-controller`, `kustomize-controller` in `flux-system`) may carry `nodeSelector: {"cloud.google.com/gke-spot": "true"}` and the `cloud.google.com/gke-spot=true:NoSchedule` toleration.
4. **Zero `RWO` PVC or Live Auth/Tenant Pods on Spot:** Preflight rejects any manifest in `clusters/gke/` scheduling `proj-*`, `keycloak`, `gateway`, `traefik`, `openbao`, `postgres`, `error-detector`, or any `PersistentVolumeClaim`-mounting workload onto a `provisioning: spot` pool.
5. **Per-Pool Schedulability & Backup Headroom:** Steady-state CPU `requests` and memory `requests`/`limits` assigned to each pool must not exceed `pool.allocatable - pool.systemReserved`, and `ondemand-core` must retain `>= 50m` `requests.cpu` and `>= 192 MiB` `requests.memory` headroom for concurrent `00:00 UTC` backup `CronJob`s (`postgres-daily-backup` `128Mi` + `openbao-daily-snapshot` `64Mi`).
6. **Cluster-Wide $1/n$ Slice:** `applicationCapacity = allocatable - platformReservations` divided across `project_count = 3` must yield `slice_cpu >= 150m` and `slice_mem >= 384Mi` (`(323m, 815Mi)` with measured `platformReservations = (1900m, 4712Mi)`). `max(replicas, 1)` keeps paused `Deployment/error-detector`'s `25m / 64Mi` slot pre-reserved until [Spec 014](./spec014-observability-and-ai-proxy.md) deletes it.

#### Governance Admission Allowlist (`manual-change-policy.yaml`)
`deploy/platform/governance/manual-change-policy.yaml` permits GKE control-plane and addon principals alongside K3s identities:
- **Usernames:** `system:gke-common-webhooks`, `system:gcp-controller-manager`, `system:addon-manager`, `system:cluster-autoscaler`, and `request.userInfo.username.startsWith('system:serviceaccount:gke-managed-')`.
- **Cluster-Scoped CRDs (`gitops-managed-cluster-kinds`):** `.gke.io`, `.cloud.google.com`, and `.networking.gke.io` suffixes alongside `.cattle.io` and `.k3s.io`.
- **L4 LoadBalancer NEG Rule:** Permits `system:l7-lb-controller-neg` exclusively for `servicenetworkendpointgroups` in API group `networking.gke.io` (`gitops-managed-namespaces`), preventing GKE L4 LoadBalancer `EXTERNAL-IP` from staying `<pending>`.

### 2. Portable `NetworkPolicy` & Public GAR Contract (`PortableEgressPolicy`)

Zero `cilium.io/v2` `CiliumNetworkPolicy` manifests remain in `deploy/` or `clusters/{local-k3s,gke}/`:

| Target Pod (`namespace/app.kubernetes.io/name`) | Policy Name | Permitted Public Egress | Mandatory `except` CIDRs | Permitted Internal Egress |
| :--- | :--- | :--- | :--- | :--- |
| `proj-pn/pn-backend` | `pn-backend-translation-egress` | `0.0.0.0/0` TCP `:443` | `10.0.0.0/8`, `172.16.0.0/12`, `192.168.0.0/16`, `169.254.169.254/32` (plus `100.64.0.0/10`) | `kube-dns:53`, `vault-db-proxy:5432`, `vault-ai-proxy:8080`, `gateway:8080` |
| `vault/vault-ai-proxy` | `ai-proxy-policy` | `0.0.0.0/0` TCP `:443` | `10.0.0.0/8`, `172.16.0.0/12`, `192.168.0.0/16`, `169.254.169.254/32` | `openbao:8200`, `kube-apiserver` (`:443/:6443`) |
| `vault/vault-notify-proxy` | `notify-proxy-policy` | `0.0.0.0/0` TCP `:443` | `10.0.0.0/8`, `172.16.0.0/12`, `192.168.0.0/16`, `169.254.169.254/32` | `openbao:8200`, `kube-apiserver` (`:443/:6443`) |
| `vault/openbao` | `openbao-ingress-policy` | **None** (`0.0.0.0/0` forbidden) | N/A | `openbao:8201`, `kube-apiserver` (`:443/:6443`); GKE overlay adds `169.254.169.254/32:80,988` (Workload Identity) + `199.36.153.8/30:443` (`private.googleapis.com` for Cloud KMS) |

All three external-API caller policies must match exact single `app.kubernetes.io/name` labels (never `{}`), allow TCP `:443` only, restrict DNS (`UDP/TCP 53`) to `kube-system` (`k8s-app In [kube-dns, node-local-dns]`), and exclude RFC1918 + `169.254.169.254/32`. Base `deploy/platform/cni/kustomization.yaml` sets `policy-cidr-match-mode: "nodes"` in `ConfigMap/cilium-config` for `local-k3s`.

**Public GAR & `vault-registry-proxy` Retirement:**
- Canonical image format: `asia-northeast3-docker.pkg.dev/nacfson-pipeline/nacfson-public/<name>@sha256:<64-hex>` (preflight also accepts `ghcr.io/nacfson/` or `[a-z0-9-]+-docker.pkg.dev/nacfson-pipeline/nacfson-public/` during transition, rejecting untagged/mutable references on hosted projects).
- `deploy/gcp/gar-cleanup-policy.json` keeps the latest `2` digests per package and deletes unreferenced digests older than `7d` (`< 0.5 GB/mo` Free Tier).
- `Deployment/vault-registry-proxy`, `Service/vault-registry-proxy`, `ServiceAccount/vault-registry-proxy`, `NetworkPolicy/registry-proxy-policy`, `policies/registry-proxy.hcl`, `registries.yaml.template`, `services/vault-proxies/cmd/registry-proxy/`, and `services/vault-proxies/Dockerfile.registry-proxy` are deleted; zero `imagePullSecrets` exist in any namespace.

### 3. Fluent Bit Node-Local Recovery (`CollectorRecoveryState`) & Kafka Sink

`PVC/fluent-bit-state` is deleted. `DaemonSet/fluent-bit` mounts exactly two `hostPath` volumes in namespace `observability`:
- `varlogpods`: `/var/log/pods` (`type: Directory`, `readOnly: true`).
- `state`: `/var/lib/fluent-bit-state` (`type: DirectoryOrCreate`, `readOnly: false` at `/state`).

Preflight rejects any other `hostPath`, any RW mount on `/var/log/pods`, any `hostPath` on non-`fluent-bit` workloads in `observability`, and any `hostPath` in `proj-*`. `DaemonSet/fluent-bit` tolerates `cloud.google.com/gke-spot=true:NoSchedule`.

```text
[Container stdout/stderr]
       │
       ▼
[INPUT tail (DB /state/tail.db, storage.type filesystem)] ──► Persists chunks in /state/chunks
       │
       ▼
[Lua Contract v3 + multiline/rewrite_tag (fs emitters)] ──► Routes proj.* vs quarantine.*
       │
       ├──► Sink reachable (GKE Kafka acks=-1 / local-k3s HTTP 2xx) ──► Chunk unlinked, offset committed
       │
       └──► Sink unreachable or Pod restart ──► Chunks retained in /var/lib/fluent-bit-state/chunks
                                                (<= 256 MiB/node: 192M logs.proj.valid + 64M logs.proj.quarantine)
```

`clusters/gke/observability/` deletes `StatefulSet/victorialogs`, `Service/victorialogs`, and `NetworkPolicy/victorialogs-ingress`, patches `Deployment/error-detector` to `replicas: 0`, scopes Flux `healthChecks` to `DaemonSet/fluent-bit`, and patches `[OUTPUT] kafka` (`Brokers 10.200.0.11:9092,10.200.0.12:9092,10.200.0.13:9092`, `rdkafka.request.required.acks -1`, `rdkafka.enable.idempotence true`, `Retry_Limit False`).

### 4. Full-State Backup, Restore & `gcpckms` Auto-Unseal (`FullStateMigrationBundle`)

- `scripts/ops/db-migrate-dump.sh` adds `--keycloak` (`TARGET_DB="keycloak"`, `TARGET_ROLE="${KEYCLOAK_DB_ROLE:-keycloak_user}"`) with `.sha256` sidecars and zero-plaintext `kubectl exec -i` streaming.
- `scripts/ops/cutover-bundle.sh` (`export` | `verify` | `restore`) operates on an out-of-git `0700` staging directory containing 6 SHA-256-verified artifacts (`manifest.sha256`):
  1. `openbao.snap`
  2. `keycloak.dump.gz`
  3. `proj_pn.dump.gz`
  4. `proj_health.dump.gz`
  5. `edge-tls-secrets.yaml` (`platform/{auth,pn,health,blog}-tls` + `cert-manager/letsencrypt-prod-account`, stripped of `uid`/`resourceVersion`)
  6. `victoria-logs-data.tar.gz`

**Mandatory `restore --target gke` Sequence (`--no-migrate-kms` rejected):**
1. Pre-check `bao status` via `scripts/lib/openbao_status.py` (polls up to 60s): only Shamir-sealed states (`uninitialized`, `sealed-shamir`, `unsealed-shamir`, `sealed-migration`) permit the Shamir config switch; `unreachable` aborts before cluster mutation and `sealed-auto` refuses to downgrade.
2. Verify `manifest.sha256` across all 6 artifacts.
3. Read live `ConfigMap/openbao-config` from Git (must contain `seal "gcpckms"`), derive temporary Shamir config by stripping only the `seal` stanza (preserving `/var/lib/openbao/data` and addresses).
4. Pre-seed `edge-tls-secrets.yaml` and suspend Flux `vault` and `identity` Kustomizations (via break-glass impersonation).
5. Apply Shamir config, restart `openbao-0`, initialize if empty, restore `openbao.snap`, and unseal with the snapshot's unseal key.
6. Re-apply live `gcpckms` config, restart `openbao-0`, assert `sealed-migration` state, run `bao operator unseal -migrate`, and verify `recovery_seal=true`, `sealed=false`, `migration=false` (OpenBao 2.0 reports `type=shamir` for the recovery seal once auto-unseal is active). Record `manifest.sha256` digest in `vault/cutover-restore-state` ConfigMap (reruns skip steps 4–5 if already on Cloud KMS with the same bundle digest, and fail if a different bundle digest is stored).
7. Run `terraform -chdir=infra/vault init` / `import` / `apply` (automated inside `scripts/ops/cutover-bundle.sh`, reading `kube-system/ConfigMap/kube-root-ca.crt` and `default/kubernetes` ClusterIP) + `scripts/vault/vault-reconcile.sh --confirm`.
8. Resume `vault` and wait for `vault` and `database` Kustomizations (`postgres-0` + `postgres-init-job`) to become Ready.
9. Restore `keycloak.dump.gz`, `proj_pn.dump.gz`, and `proj_health.dump.gz` into `postgres-0`.
10. Resume `identity`, wait for `Deployment/keycloak`, and run `scripts/verify/smoke-auth-chain.sh` via `curl --resolve <host>:443:<ingress_ip>` before flipping DNS `A` records.
11. Flip DNS `A` records, then within the same Gate 4 window delete `vps-k3s`, recreate its OCI A1 capacity as Kafka VM `A1-1` ([Spec 013](./spec013-oci-kafka-cluster.md)), and retire `clusters/vps-k3s/`.

Seal-migration behavior is locally verified against the real OpenBao 2.0.0 binary by `scripts/vault/rehearse-openbao-seal-migration.sh`, with `tests/vault/test_no_handwritten_openbao_status.py` enforcing captured fixtures in `tests/fixtures/openbao/2.0.0/status/`.

---

## Alternatives Considered

- **`2 × e2-medium` All-Spot Nodes (`R1`):** *Pros:* Lower cost. *Cons:* Preemption interrupts `postgres-0`, `openbao-0`, and `proj-*`, and risks GCE `RWO` `Multi-Attach` volume locks. *Rejected* in favor of `ondemand-core` + `spot-controllers`.
- **`e2-medium` On-Demand (`R1`):** *Pros:* ~$31/mo vs. ~$62/mo (`e2-standard-2`). *Cons:* Measured GKE system pods consumed `846m` / `1,334 MiB` of `e2-medium`'s `940m` / `2,799 MiB`, starving platform and tenant pods. *Rejected* after live measurement (`2026-11-15`).
- **`e2-micro` Spot Node or `cert-manager` CronJob (`R1`):** *Pros:* Cheaper Spot compute. *Cons:* `e2-micro` leaves `< 100 MiB` after GKE `anetd` reservations (causing OOMs); `cert-manager` lacks a one-shot CLI mode and its webhook is required by Flux `tls` every 5 minutes. *Rejected.*
- **Self-Managed Cilium on GKE (`R4`):** *Pros:* Retains `CiliumNetworkPolicy` `toFQDNs`. *Cons:* Conflicts with GKE Dataplane V2 (`anetd`) upgrades and adds `~300 MiB`/node CNI overhead. *Rejected.*
- **Private GAR with `imagePullSecrets` on `local-k3s` (`R5`):** *Pros:* Private container registry. *Cons:* Requires long-lived GCP service-account JSON keys inside K8s `Secret`s, violating [Constitution Principle V](../governance/CONSTITUTION.md). *Rejected.*
- **`emptyDir` or Filestore `RWX` for `fluent-bit` (`R6`):** *Pros:* `emptyDir` avoids `hostPath`; Filestore avoids node-local state. *Cons:* `emptyDir` loses buffered logs and offsets on pod restart (`SC-002` failure); Filestore costs ~$200/mo minimum. *Rejected.*
- **Re-initializing Empty `gcpckms` Vault (`R7`) / Empty Keycloak DB (`R8`):** *Pros:* Simpler cutover script. *Cons:* Breaks existing Transit keys/secrets and generates new random Keycloak `sub` UUIDs that orphan `proj_pn`/`proj_health` user rows. *Rejected.*

---

## Non-Functional Requirements

### Security & Governance
- **Constitution Amendment `2.3.0`:** Ratified in [`CONSTITUTION.md`](../governance/CONSTITUTION.md) for `/var/lib/fluent-bit-state` RW on `DaemonSet/fluent-bit`, public GAR `@sha256` pulls, and `ServiceAccount/openbao` keyless Workload Identity (`iam.gke.io/gcp-service-account`) for Cloud KMS.
- **Metadata Server Isolation:** All `proj-*` pods and Vault proxies explicitly block `169.254.169.254/32` in portable `NetworkPolicy` `except` blocks; only `openbao` permits `169.254.169.254/32:80,988` and `199.36.153.8/30:443` via GKE overlay patch.
- **Zero Plaintext Cutover Bundle:** Cutover archives live solely in an out-of-git `chmod 0700` staging directory with `manifest.sha256` integrity checks.

### Performance & Resource Budgets
- **Offline Gate Speed:** Render, `kubeconform`, and preflight validation across `local-k3s` and `gke` completes in `< 60s` (`SC-001`).
- **GCE Persistent Disks (`standard-rwo` on `ondemand-core`):** `28 GiB` total (`openbao-0` `10Gi`, `postgres-0` `10Gi`, `error-detector-state` `1Gi` later reclaimed in [Spec 014](./spec014-observability-and-ai-proxy.md), `postgres-backup-pvc` `2Gi`, `openbao-backup-pvc` `5Gi`).
- **Per-Node Collector Disk Cap:** Fluent Bit `/var/lib/fluent-bit-state/chunks` bounded to `256 MiB` per node (`192M` valid + `64M` quarantine).
- **GAR Storage Cap:** Cleanup policy retains latest `2` digests per image and purges >7d untagged layers to stay below `0.5 GB/mo` Free Tier.

### Rollout & Rollback
- **Rollout:** Strict 4-Gate progression (Gate 1 offline → Gate 2 `local-k3s` Fluent Bit drill → Gate 3 `local-k3s` full-state restore drill → Gate 4 GKE cutover + `vps-k3s` repurposing).
- **Rollback:** Prior to flipping DNS `A` records and deleting `vps-k3s` at Gate 4, `vps-k3s` remains untouched as the live fallback; during `cutover-bundle.sh restore --target gke`, failures abort with `vault` and `identity` Flux Kustomizations suspended and `openbao_status.py` prevents unsafe seal transitions.

---

## Implementation & Verification Reference

- **Governance & Contracts:** [`CONSTITUTION.md`](../governance/CONSTITUTION.md) (Amendment `2.3.0`), [`contracts/CONTRACT_ISOLATION_BUDGET.md`](../../contracts/CONTRACT_ISOLATION_BUDGET.md), [`contracts/CONTRACT_LOG_SCHEMA.md`](../../contracts/CONTRACT_LOG_SCHEMA.md), [`contracts/CONTRACT_TLS_INGRESS.md`](../../contracts/CONTRACT_TLS_INGRESS.md)
- **GCP CI/GAR & Base Manifests:** [`deploy/gcp/cloudbuild.yaml`](../../deploy/gcp/cloudbuild.yaml), [`deploy/gcp/gar-cleanup-policy.json`](../../deploy/gcp/gar-cleanup-policy.json), [`deploy/platform/cni/kustomization.yaml`](../../deploy/platform/cni/kustomization.yaml), [`deploy/platform/governance/manual-change-policy.yaml`](../../deploy/platform/governance/manual-change-policy.yaml), [`deploy/platform/identity/keycloak-deployment.yaml`](../../deploy/platform/identity/keycloak-deployment.yaml), [`deploy/platform/observability/fluent-bit-daemonset.yaml`](../../deploy/platform/observability/fluent-bit-daemonset.yaml), [`deploy/platform/observability/fluent-bit/fluent-bit.conf`](../../deploy/platform/observability/fluent-bit/fluent-bit.conf), [`deploy/platform/traefik/`](../../deploy/platform/traefik/kustomization.yaml), [`deploy/platform/vault/network-policy.yaml`](../../deploy/platform/vault/network-policy.yaml), [`deploy/platform/vault/service-accounts.yaml`](../../deploy/platform/vault/service-accounts.yaml), [`deploy/projects/pn/boundary/translation-egress.yaml`](../../deploy/projects/pn/boundary/translation-egress.yaml)
- **GKE Overlay:** [`clusters/gke/capacity.yaml`](../../clusters/gke/capacity.yaml), [`clusters/gke/layers.yaml`](../../clusters/gke/layers.yaml), [`clusters/gke/flux-system/`](../../clusters/gke/flux-system/kustomization.yaml), [`clusters/gke/observability/`](../../clusters/gke/observability/kustomization.yaml), [`clusters/gke/projects/`](../../clusters/gke/projects/kustomization.yaml), [`clusters/local-k3s/layers.yaml`](../../clusters/local-k3s/layers.yaml)
- **Automation & Verification Scripts:** [`scripts/ci/platform-preflight.py`](../../scripts/ci/platform-preflight.py), [`scripts/ci/render-invariants.py`](../../scripts/ci/render-invariants.py), [`scripts/ci/render-validate.sh`](../../scripts/ci/render-validate.sh), [`scripts/images/image-bump-request.py`](../../scripts/images/image-bump-request.py), [`scripts/ops/cutover-bundle.sh`](../../scripts/ops/cutover-bundle.sh), [`scripts/ops/db-migrate-dump.sh`](../../scripts/ops/db-migrate-dump.sh), [`infra/vault/`](../../infra/vault/), [`scripts/vault/vault-reconcile.sh`](../../scripts/vault/vault-reconcile.sh), [`scripts/vault/rehearse-openbao-seal-migration.sh`](../../scripts/vault/rehearse-openbao-seal-migration.sh), [`scripts/lib/openbao_status.py`](../../scripts/lib/openbao_status.py), [`scripts/verify/smoke-auth-chain.sh`](../../scripts/verify/smoke-auth-chain.sh)
- **Tests & Runbooks:** [`tests/preflight/test_platform_preflight.py`](../../tests/preflight/test_platform_preflight.py), [`tests/preflight/test_translation_egress.py`](../../tests/preflight/test_translation_egress.py), [`tests/preflight/test_ai_gateway_contract.py`](../../tests/preflight/test_ai_gateway_contract.py), [`tests/preflight/test_notify_gateway_contract.py`](../../tests/preflight/test_notify_gateway_contract.py), [`tests/observability/test_observability_manifests.py`](../../tests/observability/test_observability_manifests.py), [`tests/vault/test_no_handwritten_openbao_status.py`](../../tests/vault/test_no_handwritten_openbao_status.py), [`docs/operations-runbook.md`](../runbooks/operations-runbook.md), [`docs/runbooks/gke-terraform.md`](../runbooks/gke-terraform.md), [`docs/runbooks/oci-kafka.md`](../runbooks/oci-kafka.md), [`docs/platform-architecture.html`](../platform-architecture.html)

---

*Consolidated from legacy Spec-Kit `specs/012-gke-platform-migration/` into EGM format.*
