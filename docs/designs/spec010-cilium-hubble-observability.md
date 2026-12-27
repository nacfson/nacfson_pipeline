# Spec 010: Cilium + Hubble CNI & Visual Platform Network Observability

- **Author:** nacfson
- **Date:** 2026-10-16
- **Status:** Implemented for `local-k3s` & `vps-k3s` ([Spec 012](./spec012-gke-platform-migration.md) subsequently retired OpenBao `CiliumNetworkPolicy` across all environments in favor of portable `NetworkPolicy`, and primary GKE production uses Dataplane V2 + [Spec 014](./spec014-observability-and-ai-proxy.md) OCI Grafana + Loki)

---

## Overview

Spec 010 replaces K3s's default Flannel VXLAN CNI and embedded `kube-router` network policy controller (`--flannel-backend=none --disable-network-policy`) with a Git-owned **Cilium `v1.20.3` + Hubble Relay + Hubble UI `v0.13.6`** bundle under `deploy/platform/cni/`. It implements a **phased network observability architecture** (`EXPAND-01`):

1. **Phase 1 (Initial Scope — Hubble UI Alone):** Deploy Cilium, Hubble Relay, and **Hubble UI** (`0` Grafana, Prometheus, or Loki pods) as a private `ClusterIP` visual debugger displaying live service dependency maps and real-time `FORWARDED` / `DROPPED` (`POLICY_DENIED`) flow verdicts backed by a bounded in-memory ring buffer (`hubble-event-buffer-capacity: "4095"`), reachable solely via `scripts/ops/open-hubble-ui.sh` (`http://127.0.0.1:12000`).
2. **Phase 2 Expansion Readiness (`EXPAND-01`):** Pre-wire Hubble's cluster-internal OpenMetrics endpoint (`:9965/metrics` exporting `dns`, `drop`, `tcp`, `flow`), agent/operator Prometheus endpoints (`:9962`, `:9963`), and Hubble Relay gRPC stream (`:4245`) so a future Grafana + Prometheus/Loki stack can attach without modifying the CNI datapath or project manifests.
3. **Entity-Scoped OpenBao Egress:** Replace OpenBao's overly permissive `ipBlock: 0.0.0.0/0` egress workaround in `deploy/platform/vault/network-policy.yaml` with a `CiliumNetworkPolicy` targeting `toEntities: ["kube-apiserver"]` on TCP ports `443` and `6443` (plus `NetworkPolicy/openbao-backup-policy` for `:8200`), while keeping all tenant `proj-*` namespaces on standard `networking.k8s.io/v1` `NetworkPolicy` manifests.

---

## The Problem

1. **Silent Policy Drops & CLI-Only Debugging:** Under K3s's bundled Flannel + `kube-router` iptables policies, blocked connections between project frontends, backends, the auth gateway, Vault proxies, and PostgreSQL dropped silently with no visual topology or policy-verdict trail.
2. **Broken & Over-Permissive OpenBao Egress (`ipBlock: 0.0.0.0/0`):** Under Cilium's eBPF identity datapath, `ipBlock: 0.0.0.0/0` matches only `reserved:world` (Identity `2`, external internet) and excludes `reserved:kube-apiserver` (Identity `7`). After DNAT translates `10.43.0.1:443` to `<NODE_IP>:6443`, `openbao` ServiceAccount `TokenReview` calls would fail with `POLICY_DENIED`, while `0.0.0.0/0` simultaneously allowed `openbao` outbound access to the public internet on `443`/`6443`.
3. **Heavy Monitoring Footprint on Single-Node K3s:** Deploying Grafana, Prometheus, and Loki in the initial observability step would consume excessive RAM and erode $1/n$ hosted project slices on modest compute nodes (`local-k3s` `8 GiB`, `vps-k3s` `24 GiB`).
4. **Bootstrap Ordering & Preemption Risk:** Starting K3s with `--flannel-backend=none` leaves the node `NotReady` and `coredns` `Pending` unless Cilium is applied before `verify.yml` checks node readiness, and Cilium's default `unmanaged-pod-watcher` restarts Flannel-attached CoreDNS pods on a 30s loop (which previously preempted `postgres-0` during the 2026-10-17 incident).

---

## Goals

- Enforce all pod networking and `NetworkPolicy` boundaries via Cilium `v1.20.3` eBPF while disabling Flannel and `kube-router` (`--flannel-backend=none --disable-network-policy`).
- Provide zero-CLI visual diagnosis of `FORWARDED` and `DROPPED` (`POLICY_DENIED`) flows across namespaces within 5 seconds via Hubble UI (`v0.13.6`) alone, using `0` Grafana/Prometheus/Loki pods and `0` new PersistentVolumes.
- Tighten OpenBao Kubernetes API egress from `0.0.0.0/0` to `CiliumNetworkPolicy` `toEntities: ["kube-apiserver"]` (`443`/`6443`) and permit `openbao-backup` egress on `:8200`, while keeping all `proj-*` namespaces on portable standard `NetworkPolicy` manifests.
- Keep all Cilium, Hubble Relay, and Hubble UI manifests in a single Git-owned bundle (`deploy/platform/cni/`) applied idempotently during Ansible bootstrap and continuously reconciled by FluxCD (`cni` layer before `vault`), with `0` `Secret` or `Namespace` objects and bounded container `requests`/`limits` accounted for in `platformReservations`.
- Keep Hubble UI, Hubble Relay, and Hubble metrics strictly private (`ClusterIP`-only, zero public `IngressRoute`) with one-command operator port-forwarding and automated `--verify` validation (`scripts/ops/open-hubble-ui.sh`).

---

## Non-Goals

- Deploying Grafana, Prometheus, or Loki in Phase 1 (deferred to future specifications; see [Spec 014](./spec014-observability-and-ai-proxy.md)).
- Replacing Traefik edge HTTP/HTTPS routing or platform-owned TLS termination ([Spec 008](./spec008-platform-tls-termination.md)).
- Replacing K3s `kube-proxy` (`kubeProxyReplacement=false` is retained for portable `10.43.0.1:443` ClusterIP service translation without hardcoding node IPs).
- Allowing tenant `proj-*` namespaces to use vendor-specific `CiliumNetworkPolicy` CRDs (forbidden by `scripts/ci/render-invariants.py` Invariant 6 to preserve EKS/GKE portability).
- Adding Flux `helm-controller` or K3s auto-deploying `HelmChart` CRDs outside Flux/preflight visibility.

---

## Key Decisions & Clarifications

### Clarifications (2026-10-16)

- **Hubble UI Alone Now, Grafana Later:** Initial deployment uses **Hubble UI alone** (`0` Grafana/Prometheus/Loki pods) to minimize RAM, while pre-wiring `:9965/metrics` (`drop`, `flow`, `dns`, `tcp`) and `hubble-relay:4245` gRPC for future Grafana integration without re-architecting CNI.
- **Single Git-Owned CNI Bundle (`deploy/platform/cni/`):** Manifests live in `deploy/platform/cni/` with explicit CPU/memory requests and limits, are applied during Ansible bootstrap so K3s + CoreDNS reach `Ready`, and are continuously reconciled by FluxCD and budgeted by `platform-preflight.py`.
- **Entity-Scoped OpenBao Egress:** Replace `ipBlock: 0.0.0.0/0` in `deploy/platform/vault/` with `CiliumNetworkPolicy` `toEntities: ["kube-apiserver"]` (`443`/`6443`), keeping all `proj-*` namespaces on standard `NetworkPolicy`.
- **Private Tunnel Access:** Keep `hubble-ui` as a private `ClusterIP` service and expose it via `scripts/ops/open-hubble-ui.sh` bound exclusively to `127.0.0.1:12000`.

### Architectural Decisions (`R1`–`R7`)

| ID | Decision | Rationale |
| :--- | :--- | :--- |
| **R1 (Static Vendoring)** | Render Helm chart `cilium/cilium` `v1.20.3` into `deploy/platform/cni/upstream/cilium.yaml` + `kustomization.yaml` | Matches `deploy/platform/cert-manager/`; avoids adding Flux `helm-controller` or invisible K3s `HelmChart` jobs; lets `bootstrap/tasks/install.yml`, `flux build`, and `platform-preflight.py` operate on one static bundle. |
| **R2 (`kube-proxy` Portability)** | K3s runs `--flannel-backend=none --disable-network-policy`; Cilium uses `ipam.mode=kubernetes` and `kubeProxyReplacement=false` | Prevents dual `kube-router` + Cilium drops bypassing Hubble; keeps `10.43.0.1:443` API reachability identical across `local-k3s` and `vps-k3s` without hardcoding node IPs. |
| **R3 (Zero-Secret Rendering)** | Render with `envoy.enabled=false`, `tls.secretsNamespace.create=false`, `tls.secretsNamespace.name=kube-system`, `tls.secretSync.enabled=false`, `hubble.tls.enabled=false` | Prevents Helm from generating a `cilium-secrets` `Namespace` (violating `render-invariants.py` Invariant 8) and plaintext PEM `Secret` objects (violating [`../../CONSTITUTION.md`](../governance/CONSTITUTION.md) Principle V and `gitleaks`), while saving an `envoy` DaemonSet's RAM. |
| **R4 (OpenBao Entity Egress & Unmanaged Watcher Fix)** | Replace `0.0.0.0/0` with `CiliumNetworkPolicy/openbao-apiserver-egress` (`toEntities: ["kube-apiserver"]` TCP `443`/`6443`) + `NetworkPolicy/openbao-backup-policy` (TCP `8200`); patch `unmanaged-pod-watcher-interval: "0"` in `cilium-config` | Fixes post-DNAT `TokenReview` drops while blocking external `reserved:world` egress from OpenBao; `unmanaged-pod-watcher-interval: "0"` stops `cilium-operator` from repeatedly restarting CoreDNS on Flannel nodes (2026-10-17 `postgres-0` preemption incident). |
| **R5 (Flux DAG & Bootstrap Staging)** | Add root `Kustomization/cni` (`wait: true`, `prune: true`) to `clusters/*/layers.yaml`; add `cni` to `vault.spec.dependsOn`; apply `deploy/platform/cni/` idempotently in `bootstrap/tasks/install.yml` | Ensures `CiliumNetworkPolicy` CRD exists before Flux reconciles `vault`, and ensures node + CoreDNS reach `Ready` before `bootstrap/tasks/verify.yml` runs; `kube-system` SAs are already permitted in `deploy/platform/governance/manual-change-policy.yaml`. |
| **R6 (Bounded Resource Sizing)** | Patch explicit `requests`/`limits` onto all `DaemonSet/cilium` (6 `initContainers` + `cilium-agent`), `cilium-operator`, `hubble-relay`, and `hubble-ui` containers (`+225m` CPU, `+1248Mi` RAM) | Upstream `install-cni-binaries` defaulted to `1Gi` limit and other 5 init containers were unbounded; explicit bounds satisfy preflight Rule 4 and preserve `2080m` CPU / `2880Mi` RAM (`local-k3s`) and `2080m` CPU / `19264Mi` RAM (`vps-k3s`) project budgets. |
| **R7 (Phased Observability)** | Deploy `hubble-relay` (`:4245`) + `hubble-ui` (`:80->:8081`) now; pre-enable `:9965/metrics` (`dns`, `drop`, `tcp`, `flow`), `:9962`, `:9963` | Zero extra pods now (`EXPAND-01`), instant Prometheus/Grafana attachment later without restarting `cilium-agent`. |

---

## Technical Plan (Architecture)

### 1. Component & Telemetry Topology

```mermaid
flowchart LR
    subgraph KS["kube-system (ClusterIP Only — Zero Public Ingress)"]
        CA["DaemonSet/cilium (cilium-agent + 6 initContainers)<br/>eBPF Policy + Ring Buffer (4095 events)<br/>:4244 hubble-peer | :9965 hubble-metrics | :9962 prom"]
        CO["Deployment/cilium-operator<br/>CRDs & IPAM | :9963 prom"]
        HR["Deployment/hubble-relay<br/>gRPC :4245"]
        HU["Deployment/hubble-ui<br/>frontend + backend :80 -> :8081"]
        CA -->|"gRPC :4244"| HR
        HR -->|"gRPC :4245"| HU
    end

    subgraph VLT["vault namespace"]
        OB["OpenBao Pods"]
        BK["openbao-backup CronJob"]
        BK -->|"NetworkPolicy :8200"| OB
        OB -->|"CiliumNetworkPolicy<br/>toEntities: [kube-apiserver] :443/:6443"| KAPI["kube-apiserver (Identity 7)"]
    end

    OP["Operator Browser (127.0.0.1:12000)"] -->|"scripts/ops/open-hubble-ui.sh<br/>kubectl port-forward"| HU
    FUT["Future Grafana / Prometheus (Phase 2)"] -.->|"Scrape :9965/metrics & :4245 gRPC"| CA
```

---

### 2. Git-Owned CNI Bundle (`deploy/platform/cni/`) & Bootstrap Contract

1. **Host Preparation (`bootstrap/bootstrap.yml` Stage 0 & `bootstrap/templates/k3s.service.j2`):**
   - Stage 0 removes stale Flannel/CNI interfaces and state: `ip link delete flannel.1 2>/dev/null || true`, `ip link delete cni0 2>/dev/null || true`, `rm -rf /etc/cni/net.d /var/lib/cni` (alongside `/var/lib/containerd` and `/etc/rancher`).
   - Systemd unit `ExecStart=/usr/local/bin/k3s server --flannel-backend=none --disable-network-policy`.
2. **Ansible Bootstrap Staging (`bootstrap/tasks/{preflight,install,verify}.yml`):**
   - `preflight.yml` asserts `{{ playbook_dir }}/../deploy/platform/cni` exists on the controller.
   - `install.yml` checks if `daemonset/cilium` exists (`cni_preexisting`); if absent after `/etc/rancher/k3s/k3s.yaml` and `/readyz` are ready, copies `deploy/platform/cni/` to `/var/lib/nacfson-bootstrap/cni/` (`0600`, `root`) and applies via `k3s kubectl apply --server-side -k /var/lib/nacfson-bootstrap/cni/`.
   - `verify.yml` runs `rollout status daemonset/cilium --timeout=300s` and `rollout status deployment/cilium-operator --timeout=300s` prior to CoreDNS readiness checks.
3. **Rendered Helm Parameters (`deploy/platform/cni/upstream/cilium.yaml` + `kustomization.yaml`):**
   - Chart `cilium/cilium` `v1.20.3` with `--namespace kube-system`, `operator.replicas=1`, `ipam.mode=kubernetes`, `kubeProxyReplacement=false`, `envoy.enabled=false`, `tls.secretsNamespace.create=false`, `tls.secretsNamespace.name=kube-system`, `tls.secretSync.enabled=false`, `hubble.enabled=true`, `hubble.tls.enabled=false`, `hubble.eventBufferCapacity=4095`, `hubble.relay.enabled=true`, `hubble.ui.enabled=true`, `hubble.metrics.enabled="{dns,drop,tcp,flow}"`, `prometheus.enabled=true`, `operator.prometheus.enabled=true`.
   - Kustomize patches set `unmanaged-pod-watcher-interval: "0"` in `ConfigMap/cilium-config`, pin exact digests, and enforce container bounds:

| Workload (`kube-system`) | Pinned Image (`tag@sha256`) | Containers | CPU (`req` / `lim`) | Memory (`req` / `lim`) | Services / Ports |
| :--- | :--- | :--- | :--- | :--- | :--- |
| `DaemonSet/cilium` | `quay.io/cilium/cilium:v1.20.3@sha256:95cfa5c2427cc6b452c00908778d0566311f572589284af949d06a013db1a849` | 6 × `initContainers`<br/>`cilium-agent` | `10m` / `100m` (×6)<br/>`100m` / `500m` | `16Mi` / `64Mi` (×6)<br/>`192Mi` / `384Mi` | `:4244/TCP` (`hubble-peer`)<br/>`:9965/TCP` (`hubble-metrics`)<br/>`:9962/TCP` (agent prom) |
| `Deployment/cilium-operator` | `quay.io/cilium/operator-generic:v1.20.3@sha256:efdd8d89d6d8f63d21a065fa2f9e17614a2b3ac9371b221af9355f63829e2dbc` | `cilium-operator` (1) | `25m` / `200m` | `64Mi` / `192Mi` | `:9963/TCP` (operator prom) |
| `Deployment/hubble-relay` | `quay.io/cilium/hubble-relay:v1.20.3@sha256:c6f819d9c5e0b35ccac63b9f2f1ae213fd9be50588e15d5a444d5d305ad317b5` | `hubble-relay` (1) | `15m` / `150m` | `48Mi` / `128Mi` | `:4245/TCP` (`ClusterIP`) |
| `Deployment/hubble-ui` | `quay.io/cilium/hubble-ui:v0.13.6@sha256:049a80a03585c043d0c3121bdc518c72b0fd42bae07e4bcce0fdb8f1e88041d0`<br/>`quay.io/cilium/hubble-ui-backend:v0.13.6@sha256:83b3fc763f3d49948c306bf49b08277383e195904b9ca5c0c0022b2112628787` | `frontend` (1)<br/>`backend` (1) | `10m` / `100m`<br/>`15m` / `100m` | `32Mi` / `64Mi`<br/>`48Mi` / `96Mi` | `:80/TCP` → `:8081` (`ClusterIP`) |
| **Total CNI + Hubble** | — | — | **`225m` req** | **`1248Mi` lim** | — |

4. **Bundle Invariants:** Zero `Secret` resources, zero `Namespace` resources, every namespaced object explicitly declares `metadata.namespace: kube-system`, and `deploy/platform/cni/upstream/` is ignored in `.github/workflows/lint.yaml` `yamllint` config alongside `cert-manager/upstream/`.
5. **FluxCD Layer Graph (`clusters/{local-k3s,vps-k3s}/layers.yaml`):**
   - Root `Kustomization/cni` (`namespace: flux-system`, `path: ./deploy/platform/cni`, `prune: true`, `wait: true`, `interval: 5m`, `retryInterval: 1m`, `timeout: 5m`).
   - `Kustomization/vault` specifies `dependsOn: [{name: governance}, {name: cni}]`.

---

### 3. OpenBao API Server & Backup Policies (`deploy/platform/vault/network-policy.yaml`)

1. **`NetworkPolicy/openbao-ingress-policy`:** Removes `ipBlock: { cidr: 0.0.0.0/0 }` egress (ports `443`, `6443`), retaining only intra-vault Raft clustering egress (`app.kubernetes.io/name: openbao`, TCP `8201`).
2. **`CiliumNetworkPolicy/openbao-apiserver-egress` (`cilium.io/v2` in `namespace: vault`):**
   - `spec.endpointSelector.matchLabels`: `app.kubernetes.io/name: openbao`.
   - `spec.egress[0]`: `toEntities: ["kube-apiserver"]`, `toPorts: [{ports: [{port: "443", protocol: TCP}, {port: "6443", protocol: TCP}]}]`.
3. **`NetworkPolicy/openbao-backup-policy` (`networking.k8s.io/v1` in `namespace: vault`):**
   - `spec.podSelector.matchLabels`: `app.kubernetes.io/name: openbao-backup`.
   - `spec.egress[0]`: `to: [{podSelector: {matchLabels: {app.kubernetes.io/name: openbao}}}]`, TCP port `8200` (so daily Raft snapshot CronJobs succeed under `vault-default-deny`; backup pods send SA JWT to OpenBao `:8200`, and OpenBao performs `TokenReview`).
4. **Tenant Portability Boundary:** `proj-*` namespaces remain strictly on `networking.k8s.io/v1` `NetworkPolicy` (`ALLOWED_PROJECT_KINDS = {"Deployment", "Service", "ConfigMap", "IngressRoute"}` in `scripts/ci/render-invariants.py` Invariant 6).

---

### 4. Hubble Services, Ring Buffer, Tunnel & `--verify` (`scripts/ops/open-hubble-ui.sh`)

- **Private Services (`kube-system`, `ClusterIP`-only):**
  - `hubble-peer` (`4244/TCP`), `hubble-relay` (`4245/TCP`, `observer.Observer` gRPC), `hubble-ui` (`80/TCP -> 8081/TCP`), `hubble-metrics` (headless `ClusterIP: None`, `9965/TCP`).
  - `ConfigMap/cilium-config` sets `enable-hubble: "true"`, `hubble-listen-address: ":4244"`, `hubble-disable-tls: "true"`, `hubble-event-buffer-capacity: "4095"`, `hubble-metrics-server: ":9965"`, `hubble-metrics: "dns drop tcp flow"`, `prometheus-serve-addr: ":9962"`, `operator-prometheus-serve-addr: ":9963"`.
  - `ConfigMap/hubble-relay-config` sets `peer-service: "hubble-peer.kube-system.svc.cluster.local:4244"`, `disable-server-tls: true`, `disable-client-tls: true`.
- **Operator Tunnel Mode (`./scripts/ops/open-hubble-ui.sh [--port <local-port>]`):**
  - Verifies `daemonset/cilium`, `deployment/hubble-relay`, and `deployment/hubble-ui` readiness; binds strictly to `127.0.0.1:${PORT:-12000}` via `kubectl -n kube-system port-forward svc/hubble-ui "${PORT}:80" --address 127.0.0.1`.
- **Automated Verification Mode (`./scripts/ops/open-hubble-ui.sh --verify` — `FR-013`):**
  1. Confirms Cilium, Cilium Operator, Hubble Relay, and Hubble UI pods are `Ready`, and `0` Grafana/Prometheus/Loki pods exist.
  2. Confirms `CiliumNetworkPolicy/openbao-apiserver-egress` (`toEntities: ["kube-apiserver"]`) is active in `vault` alongside standard `NetworkPolicy` resources.
  3. Confirms Hubble observer flow/drop counters (`FORWARDED` / `DROPPED`) are active.
  4. Scrapes `:9965/metrics` inside `kube-system` and asserts HTTP `200` with `hubble_flows_processed_total`, `hubble_drop_total`, `hubble_dns_queries_total`, and `hubble_tcp_flags_total`.
  5. Asserts `hubble-ui`, `hubble-relay`, and `hubble-metrics` are `ClusterIP`-only and `0` `IngressRoute` or `Ingress` objects expose them publicly.

---

## Alternatives Considered

| Topic | Alternative Rejected | Why Rejected |
| :--- | :--- | :--- |
| **CNI Deployment** | K3s `/var/lib/rancher/k3s/server/manifests/` `HelmChart` CRD | Runs outside FluxCD and is invisible to `render-validate.sh` and `platform-preflight.py` (violates Principle I and `FR-009`). |
| **CNI Deployment** | Imperative `cilium install` CLI or adding Flux `helm-controller` | CLI drifts silently outside GitOps; `helm-controller` adds control-plane RAM and cannot run before Flux is installed during bootstrap. |
| **`kube-proxy`** | `--disable-kube-proxy` with `kubeProxyReplacement=true` | Requires hardcoding per-node `k8sServiceHost: <VM_IP>` in `deploy/platform/cni/`, breaking multi-environment manifest parity. |
| **`kube-router`** | Leaving K3s `--disable-network-policy` unset | Runs `kube-router` iptables alongside Cilium eBPF, causing silent drops invisible to Hubble's `DROPPED` stream. |
| **Hubble TLS** | `hubble.tls.auto.method=helm` or `certmanager` | `helm` commits plaintext PEM keys to Git (`gitleaks` / Principle V violation); `certmanager` adds `Secret`s to `kube-system` and creates a circular `cni` ↔ `cert-manager` boot dependency. |
| **OpenBao Egress** | `--policy-cidr-match-mode=nodes` with `0.0.0.0/0` | Still permits `openbao` outbound internet egress on `443`/`6443`. |
| **Tenant Policies** | Converting `proj-*` policies to `CiliumNetworkPolicy` | Breaks EKS/GKE portability (`FR-006`, Principle VI). |
| **Container Bounds** | Upstream `install-cni-binaries` `1Gi` limit or exempting `kube-system` `initContainers` | Wastes `1024Mi` in budget accounting or weakens preflight Rule 4. |

---

## Non-Functional Requirements

- **Security:**
  - Zero `Secret` resources in `deploy/platform/cni/`; zero public `IngressRoute`/`Ingress`/`NodePort`/`LoadBalancer` exposure for Hubble endpoints.
  - OpenBao egress restricted to `kube-apiserver` (`443`/`6443`) and intra-vault Raft (`8201`), blocking all `reserved:world` internet egress.
  - Fault isolation (`FR-011`, `SC-006`): restarting or scaling down `hubble-relay` or `hubble-ui` causes zero packet drops on live Cilium pod forwarding or policy enforcement.
- **Resource Budget & Performance:**
  - `deploy/platform/cni/` adds `+225m` CPU request and `+1248Mi` memory limit to `platformReservations` (`1695m -> 1920m` CPU, `4064Mi -> 5312Mi` RAM), leaving `2080m` CPU / `2880Mi` RAM (`local-k3s`) and `2080m` CPU / `19264Mi` RAM (`vps-k3s`) for project $1/n$ slices.
  - Bounded in-memory ring buffer (`4095` events) prevents unbounded RAM/disk growth.
  - Bootstrap CNI + CoreDNS readiness completes within 300s; Hubble UI reflects flow verdicts within 5s.
- **Schema Validation & Linting:**
  - `kubeconform` validates `CiliumNetworkPolicy` (`cilium.io/v2`) via Datree's `CRDs-catalog`.
  - `scripts/ops/open-hubble-ui.sh` passes `shellcheck`; `bootstrap/bootstrap.yml` passes `--syntax-check`.

---

## Implementation & Verification Reference

- **Live Contracts & Docs:**
  - [`../../CONSTITUTION.md`](../governance/CONSTITUTION.md) (Principles I–VI & Amendment `2.2.0`)
  - [`../../contracts/CONTRACT_ISOLATION_BUDGET.md`](../../contracts/CONTRACT_ISOLATION_BUDGET.md)
  - [`../../docs/bootstrap-scope.md`](../../docs/bootstrap-scope.md), [`../../ARCHITECTURE.md`](../reference/ARCHITECTURE.md), [`../../DEPENDENCIES.md`](../reference/DEPENDENCIES.md)
- **CNI, Vault & Cluster Manifests:**
  - [`../../deploy/platform/cni/kustomization.yaml`](../../deploy/platform/cni/kustomization.yaml) & [`../../deploy/platform/cni/upstream/cilium.yaml`](../../deploy/platform/cni/upstream/cilium.yaml)
  - [`../../deploy/platform/vault/network-policy.yaml`](../../deploy/platform/vault/network-policy.yaml) (originally introduced `CiliumNetworkPolicy/openbao-apiserver-egress`; migrated to portable `NetworkPolicy/openbao-ingress-policy` + `openbao-backup-policy` by [Spec 012](./spec012-gke-platform-migration.md))
  - [`../../clusters/local-k3s/layers.yaml`](../../clusters/local-k3s/layers.yaml) & [`../../clusters/vps-k3s/layers.yaml`](../../clusters/vps-k3s/layers.yaml)
- **Bootstrap & Tooling:**
  - [`../../bootstrap/bootstrap.yml`](../../bootstrap/bootstrap.yml), [`../../bootstrap/templates/k3s.service.j2`](../../bootstrap/templates/k3s.service.j2), [`../../bootstrap/tasks/preflight.yml`](../../bootstrap/tasks/preflight.yml), [`../../bootstrap/tasks/install.yml`](../../bootstrap/tasks/install.yml), [`../../bootstrap/tasks/verify.yml`](../../bootstrap/tasks/verify.yml)
  - [`../../scripts/ops/open-hubble-ui.sh`](../../scripts/ops/open-hubble-ui.sh) (tunnel + `--verify` mode)
  - [`../../.github/workflows/lint.yaml`](../../.github/workflows/lint.yaml)
- **Preflight & Verification Commands:**
  - [`../../tests/preflight/test_platform_preflight.py`](../../tests/preflight/test_platform_preflight.py) (`test_24_cni_reservation_and_openbao_netpol_accepted` & Hubble privacy assertions)
  - `python3 -m unittest discover tests/preflight`
  - `./scripts/ci/render-validate.sh local-k3s` and `./scripts/ci/render-validate.sh vps-k3s`
  - `shellcheck scripts/ops/open-hubble-ui.sh`
  - `ansible-playbook -i 'syntax-check-vm,' -u ubuntu -e 'k3s_version=v1.35.9+k3s1' -e 'gitops_environment=local-k3s' bootstrap/bootstrap.yml --syntax-check`
  - `./scripts/ops/open-hubble-ui.sh --verify` (live cluster check)

---

*Consolidated from legacy Spec-Kit `specs/010-cilium-hubble-observability/` into EGM format.*
