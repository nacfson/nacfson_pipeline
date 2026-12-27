# CONTRACT_ISOLATION_BUDGET: Workload Isolation, Restricted PSS & $1/n$ Resource Budgeting

**Status**: Enforced (`platform-preflight.py`, `render-invariants.py`, `manual-change-policy.yaml`)  
**Governing Principles**: [Constitution Principles I, II, IV & Amendment 2.3.0](../docs/governance/CONSTITUTION.md)  
**Related Specs**: [`spec001-project-platform.md`](../docs/designs/spec001-project-platform.md), [`spec004-flux-gitops-reconciliation.md`](../docs/designs/spec004-flux-gitops-reconciliation.md), [`spec012-gke-platform-migration.md`](../docs/designs/spec012-gke-platform-migration.md), & [`spec017-gke-single-node-consolidation.md`](../docs/designs/spec017-gke-single-node-consolidation.md)

---

## 1. Namespace & Restricted Pod Security Contract (`proj-<slug>`)

Every project namespace (`deploy/projects/<slug>/boundary/`) and workload (`deploy/projects/<slug>/workloads/`) MUST enforce:

1. **Pod Security Admission**: Namespace labels MUST set `pod-security.kubernetes.io/enforce: restricted`.
2. **Non-Root & Capability Drop**:
   - `runAsNonRoot: true`, `runAsUser: 10001`, `runAsGroup: 10001`, `seccompProfile.type: RuntimeDefault`.
   - `allowPrivilegeEscalation: false`, `privileged: false`, `readOnlyRootFilesystem: true`.
   - `capabilities.drop: ["ALL"]` (adding capabilities other than `NET_BIND_SERVICE` is rejected).
3. **Zero K8s API Access**:
   - `automountServiceAccountToken: false` is mandatory on all project pods and project ServiceAccounts.
   - Project pods MUST NOT mount a projected `serviceAccountToken` volume (SPEC ISOLATE-01). [`scripts/ci/platform-preflight.py`](../scripts/ci/platform-preflight.py) Rule 2 rejects any project pod volume whose `projected.sources` contains `serviceAccountToken` with `REJECTED_ISOLATION`.
   - Project ServiceAccounts hold no Kubernetes API RBAC, and project pods have no `kube-apiserver` egress. Platform data a project needs is re-served by a platform-owned component outside `proj-*` (for `proj-blog`, `flux-system/blog-content-mirror`; see §2).
4. **Allowed Project Manifest Kinds & Services**:
   - Project layers may render only `Deployment`, `Service`, `ConfigMap`, and `IngressRoute` (enforced by Invariant 6 in [`scripts/ci/render-invariants.py`](../scripts/ci/render-invariants.py)).
   - All project `Service` objects MUST be `type: ClusterIP` (and on `gke`, the only `LoadBalancer` allowed cluster-wide is the platform edge `platform/traefik` with `loadBalancerClass: networking.gke.io/l4-regional-external`, `externalTrafficPolicy: Local` and the reserved-address annotation; [Spec 015](../docs/designs/spec015-gke-terraform-infra.md)). `NodePort`, `LoadBalancer`, `hostNetwork`, `hostPID`, `hostIPC`, and `hostPath` volumes are strictly rejected in project namespaces. Under Constitution Amendment `2.3.0`, only `DaemonSet/fluent-bit` in platform namespace `observability` may mount `/var/log/pods` (`readOnly: true`) and `/var/lib/fluent-bit-state` (`readOnly: false`, `DirectoryOrCreate`, capped at `256 MiB`/node). Under Constitution Amendment `2.5.0`, `DaemonSet/wg-slot-agent` in platform namespace `oci-link` may use `hostNetwork: true`, the single added capability `NET_ADMIN`, and `/var/lib/fluent-bit-state` read-only; no other `oci-link` workload gets host rights. If Spec 013 spike S1 fails, `DaemonSet/fluent-bit` and `Deployment/ops-relay` in `observability` may also use `hostNetwork: true`.

---

## 2. Cloud-Agnostic `NetworkPolicy` Boundary (`deploy/projects/<slug>/boundary/network-policy.yaml`)

Zero CNI-specific `cilium.io/v2` `CiliumNetworkPolicy` manifests exist in `deploy/` or `clusters/{local-k3s,gke}/`. Each project namespace enforces standard `networking.k8s.io/v1` default-deny `Ingress` + `Egress` policies identically on `local-k3s` (Cilium with `policy-cidr-match-mode: "nodes"`) and `gke` (GKE Dataplane V2):
- **Ingress**:
  - Cross-namespace ingress strictly from the `platform` namespace (`Deployment/traefik` on GKE) on declared door ports (`80`, `8080`). Legacy `kube-system` (`traefik`), other foreign namespaces, `ipBlock`, and unrestricted (`from: []` / `namespaceSelector: {}`) ingress peers into `proj-*` are rejected by [`scripts/ci/platform-preflight.py`](../scripts/ci/platform-preflight.py).
  - Intra-namespace from `<slug>-frontend` to `<slug>-backend` on port `8080`.
- **Egress**:
  - To `kube-system` pods matching `k8s-app In [kube-dns, node-local-dns]` on UDP/TCP port `53` (covering K3s CoreDNS and GKE Dataplane V2 NodeLocal DNSCache), enforced across all non-`flux-system` `NetworkPolicy` manifests by [`scripts/ci/platform-preflight.py`](../scripts/ci/platform-preflight.py).
  - To `vault/vault-db-proxy` on TCP port `5432` (**never** directly to `identity/postgres`).
  - To `vault/vault-ai-proxy` (`Service/ai-gateway.vault.svc`) on TCP port `8080` (**never** directly to `generativelanguage.googleapis.com` or admin port `8081`).
  - To `identity/gateway` on TCP port `8080` **only** when `signIn: shared` is declared in `sign-in.yaml`.
  - Intra-namespace from `<slug>-frontend` to `<slug>-backend` on TCP port `8080`.
  - `proj-blog` to `flux-system` pods `app.kubernetes.io/name: blog-content-mirror` on TCP port `9090` only (the platform-owned stable `GET /latest.tar.gz` for the blog content artifact). `NetworkPolicy/blog-content-mirror-ingress` in [`deploy/platform/blog-content-mirror/network-policy.yaml`](../deploy/platform/blog-content-mirror/network-policy.yaml) admits only `proj-blog/blog-web` on that port. `proj-blog` has **no** egress to `source-controller` or `kube-apiserver`. The mirror runs as `flux-system/blog-content-mirror` with the only Kubernetes API grant in the path: `get` on `gitrepositories/nacfson-blog-content` ([`deploy/platform/governance/blog-content-mirror-rbac.yaml`](../deploy/platform/governance/blog-content-mirror-rbac.yaml)).
- **Portable Public HTTPS (`:443`) Egress (`pn-backend`, `vault-ai-proxy`, `vault-notify-proxy`):**
  - `NetworkPolicy/pn-backend-translation-egress` (`deploy/projects/pn/boundary/translation-egress.yaml`), `NetworkPolicy/ai-proxy-policy`, and `NetworkPolicy/notify-proxy-policy` (`deploy/platform/vault/network-policy.yaml`) select only their exact single caller pod (`pn-backend`, `vault-ai-proxy`, `vault-notify-proxy`) and allow TCP `:443` to `ipBlock: {cidr: 0.0.0.0/0, except: [10.0.0.0/8, 172.16.0.0/12, 192.168.0.0/16, 169.254.169.254/32, 100.64.0.0/10]}`, blocking all private RFC1918 networks, CGNAT, and cloud instance metadata / Workload Identity (`169.254.169.254/32`). General `0.0.0.0/0` egress remains strictly forbidden on `vault/openbao`.
- **Public Status Page Firewall & RBAC (`Spec 018`, `gke`-only):**
  - `NetworkPolicy/platform/status-page-policy` ([`deploy/platform/status-page/network-policy.yaml`](../deploy/platform/status-page/network-policy.yaml)) isolates `status-page` inside `platform`: ingress admits TCP `8080` strictly from `platform/traefik` (`kube-system/traefik` rejected), and egress admits strictly portable DNS (`kube-system` `kube-dns`/`node-local-dns`, UDP/TCP `53`) plus `kube-apiserver` RFC1918 TCP `443`/`6443` (or non-link-local public `/32:443`). Additive `NetworkPolicy` objects matching `status-page` and `CiliumNetworkPolicy` objects in `platform` are rejected by preflight.
  - Namespace-scoped `Role/status-page-pod-reader` + `RoleBinding/status-page-pod-reader` in `proj-pn`, `proj-health`, and `proj-blog` grant strictly `apiGroups: [""]`, `resources: ["pods"]`, `verbs: ["get", "list"]` to `ServiceAccount/platform/status-page` (zero `ClusterRoleBinding`).

---

## 3. Deterministic Multi-Node $1/n$ Compute Budget & Guaranteed QoS

[`scripts/ci/platform-preflight.py`](../scripts/ci/platform-preflight.py) computes each project's resource slice from the environment's observed `capacity.yaml` ([`local-k3s`](../clusters/local-k3s/capacity.yaml), [`gke`](../clusters/gke/capacity.yaml), [`vps-k3s`](../clusters/vps-k3s/capacity.yaml)):

$$\text{Project Slice} = \frac{\text{Cluster Allocatable} - \text{Platform Reservations}}{n_{\text{projects}}}$$

1. **Single-Node `ondemand-core` Accounting (`clusters/gke/capacity.yaml`, Spec 017 + Spec 018 + Spec 020)**:
   - On 1-node GKE (`1 × e2-standard-2` `ondemand-core` `1930m / 5800Mi` allocatable, `880m / 1400Mi` `systemReserved`, `spot-controllers` retired in Spec 017), multi-pool (`pools:`) accounting runs `DaemonSet/fluent-bit` and `DaemonSet/wg-slot-agent` `1×` on `ondemand-core`, reserves `max(replicas, 1)` slots for steady-state `Deployment`s/`StatefulSet`s (including active `platform/status-page` `10m / 32Mi`, Spec 018, and `observability/vmagent` `15m / 32Mi` req / `100m / 64Mi` lim, Spec 020), and excludes ephemeral `Job`/`CronJob` workloads (`85m / 416Mi`). Live preflight enforces `platformReservations = (1430m, 3720Mi)`, application capacity `(500m, 2080Mi)`, and a $1/3$ per-project budget of **`(166m, 693Mi)`** (`16m` CPU / `309Mi` RAM margin above the `150m / 384Mi` peak; future `1/4` slice `125m < 150m` floor requires CPU trim or compute scale-up before adding a 4th project).
   - `keycloak`, `gateway`, `traefik`, `postgres`, `openbao`, `status-page` (`10m / 32Mi`, Spec 018), `flux-system` (`×2`, with `kustomize-controller` `maxSurge: 0, maxUnavailable: 1`), `cert-manager` (`×3`), `proj-*`, and all `ReadWriteOnce` PVCs run on `ondemand-core` with `>= 50m` CPU and `>= 192 MiB` memory headroom explicitly enforced for staggered midnight backup `CronJob`s (`postgres-daily-backup` at `00:00 UTC`, `openbao-daily-snapshot` at `00:15 UTC`).
2. **Guaranteed QoS (`requests == limits`)**: Every container and initContainer in `proj-<slug>` MUST set `requests.cpu == limits.cpu` and `requests.memory == limits.memory`.
3. **Peak Rollout Accounting**: A project's peak CPU and memory footprint (accounting for `replicas + maxSurge`, `StatefulSet` replicas, `Job` parallelism, and `CronJob` concurrency) MUST NOT exceed `Project Slice`.
4. **Interim Memory Freeze**: Candidate revisions within the same environment MUST NOT lower an existing project container's memory limit below that environment's baseline render.
