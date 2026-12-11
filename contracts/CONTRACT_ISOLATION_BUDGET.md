# CONTRACT_ISOLATION_BUDGET: Workload Isolation, Restricted PSS & $1/n$ Resource Budgeting

**Status**: Enforced (`platform-preflight.py`, `render-invariants.py`, `manual-change-policy.yaml`)  
**Governing Principles**: [Constitution Principles I, II, IV & Amendment 2.3.0](../CONSTITUTION.md)  
**Related Specs**: [`spec001-project-platform.md`](../docs/designs/spec001-project-platform.md), [`spec004-flux-gitops-reconciliation.md`](../docs/designs/spec004-flux-gitops-reconciliation.md), & [`spec012-gke-platform-migration.md`](../docs/designs/spec012-gke-platform-migration.md)

---

## 1. Namespace & Restricted Pod Security Contract (`proj-<slug>`)

Every project namespace (`deploy/projects/<slug>/boundary/`) and workload (`deploy/projects/<slug>/workloads/`) MUST enforce:

1. **Pod Security Admission**: Namespace labels MUST set `pod-security.kubernetes.io/enforce: restricted`.
2. **Non-Root & Capability Drop**:
   - `runAsNonRoot: true`, `runAsUser: 10001`, `runAsGroup: 10001`, `seccompProfile.type: RuntimeDefault`.
   - `allowPrivilegeEscalation: false`, `privileged: false`, `readOnlyRootFilesystem: true`.
   - `capabilities.drop: ["ALL"]` (adding capabilities other than `NET_BIND_SERVICE` is rejected).
3. **Zero K8s API Access**:
   - `automountServiceAccountToken: false` is mandatory on all project pods.
   - Single exception: `Deployment/blog-web` in `proj-blog` mounts an explicit projected `serviceAccountToken` (`expirationSeconds: 3600`) plus `kube-root-ca.crt` at `/var/run/secrets/kubernetes.io/serviceaccount`, so its content syncer can read `status.artifact.url` from `flux-system/GitRepository/nacfson-blog-content` (source-controller `v1.x` serves no stable `latest.tar.gz`). `ServiceAccount/blog-workload-sa` holds only `get` on that one `GitRepository` (`Role/blog-content-reader` in [`deploy/platform/governance/blog-content-rbac.yaml`](../deploy/platform/governance/blog-content-rbac.yaml)).
4. **Allowed Project Manifest Kinds & Services**:
   - Project layers may render only `Deployment`, `Service`, `ConfigMap`, and `IngressRoute` (enforced by Invariant 6 in [`scripts/ci/render-invariants.py`](../scripts/ci/render-invariants.py)).
   - All project `Service` objects MUST be `type: ClusterIP` (and on `gke`, the only `LoadBalancer` allowed cluster-wide is the platform edge `platform/traefik` with `loadBalancerClass: networking.gke.io/l4-regional-external`, `externalTrafficPolicy: Local` and the reserved-address annotation; [Spec 015](../docs/designs/spec015-gke-terraform-infra.md)). `NodePort`, `LoadBalancer`, `hostNetwork`, `hostPID`, `hostIPC`, and `hostPath` volumes are strictly rejected in project namespaces. Under Constitution Amendment `2.3.0`, only `DaemonSet/fluent-bit` in platform namespace `observability` may mount `/var/log/pods` (`readOnly: true`) and `/var/lib/fluent-bit-state` (`readOnly: false`, `DirectoryOrCreate`, capped at `256 MiB`/node). Under Constitution Amendment `2.5.0`, `DaemonSet/wg-slot-agent` in platform namespace `oci-link` may use `hostNetwork: true`, the single added capability `NET_ADMIN`, and `/var/lib/fluent-bit-state` read-only; no other `oci-link` workload gets host rights. If Spec 013 spike S1 fails, `DaemonSet/fluent-bit` and `Deployment/ops-relay` in `observability` may also use `hostNetwork: true`.

---

## 2. Cloud-Agnostic `NetworkPolicy` Boundary (`deploy/projects/<slug>/boundary/network-policy.yaml`)

Zero CNI-specific `cilium.io/v2` `CiliumNetworkPolicy` manifests exist in `deploy/` or `clusters/{local-k3s,gke}/`. Each project namespace enforces standard `networking.k8s.io/v1` default-deny `Ingress` + `Egress` policies identically on `local-k3s` (Cilium with `policy-cidr-match-mode: "nodes"`) and `gke` (GKE Dataplane V2):
- **Ingress**:
  - From `platform` namespace (`Deployment/traefik` on GKE) and `kube-system` (`app.kubernetes.io/name: traefik` on K3s) on declared door ports (`80`, `8080`).
  - Intra-namespace from `<slug>-frontend` to `<slug>-backend` on port `8080`.
- **Egress**:
  - To `kube-system` pods matching `k8s-app In [kube-dns, node-local-dns]` on UDP/TCP port `53` (covering K3s CoreDNS and GKE Dataplane V2 NodeLocal DNSCache), enforced across all non-`flux-system` `NetworkPolicy` manifests by [`scripts/ci/platform-preflight.py`](../scripts/ci/platform-preflight.py).
  - To `vault/vault-db-proxy` on TCP port `5432` (**never** directly to `identity/postgres`).
  - To `vault/vault-ai-proxy` (`Service/ai-gateway.vault.svc`) on TCP port `8080` (**never** directly to `generativelanguage.googleapis.com` or admin port `8081`).
  - To `identity/gateway` on TCP port `8080` **only** when `signIn: shared` is declared in `sign-in.yaml`.
  - Intra-namespace from `<slug>-frontend` to `<slug>-backend` on TCP port `8080`.
  - `NetworkPolicy/blog-web-apiserver-egress` (`proj-blog`) selects only `blog-web` and allows `kube-apiserver` egress on TCP `443`/`6443` to RFC1918 `ipBlock`s, the same portable pattern used by `vault` and `observability/ops-relay`.
- **Portable Public HTTPS (`:443`) Egress (`pn-backend`, `vault-ai-proxy`, `vault-notify-proxy`):**
  - `NetworkPolicy/pn-backend-translation-egress` (`deploy/projects/pn/boundary/translation-egress.yaml`), `NetworkPolicy/ai-proxy-policy`, and `NetworkPolicy/notify-proxy-policy` (`deploy/platform/vault/network-policy.yaml`) select only their exact single caller pod (`pn-backend`, `vault-ai-proxy`, `vault-notify-proxy`) and allow TCP `:443` to `ipBlock: {cidr: 0.0.0.0/0, except: [10.0.0.0/8, 172.16.0.0/12, 192.168.0.0/16, 169.254.169.254/32, 100.64.0.0/10]}`, blocking all private RFC1918 networks, CGNAT, and cloud instance metadata / Workload Identity (`169.254.169.254/32`). General `0.0.0.0/0` egress remains strictly forbidden on `vault/openbao`.

---

## 3. Deterministic Multi-Node $1/n$ Compute Budget & Guaranteed QoS

[`scripts/ci/platform-preflight.py`](../scripts/ci/platform-preflight.py) computes each project's resource slice from the environment's observed `capacity.yaml` ([`local-k3s`](../clusters/local-k3s/capacity.yaml), [`gke`](../clusters/gke/capacity.yaml), [`vps-k3s`](../clusters/vps-k3s/capacity.yaml)):

$$\text{Project Slice} = \frac{\text{Cluster Allocatable} - \text{Platform Reservations}}{n_{\text{projects}}}$$

1. **Multi-Node & Per-Pool Accounting (`clusters/gke/capacity.yaml` Design 1)**:
   - On 2-node GKE (`1 × e2-standard-2` `ondemand-core` `1930m/5800Mi` + `1 × e2-small` `spot-controllers` `940m/1358Mi` = `2870m / 7158Mi` allocatable), `DaemonSet` workloads (`fluent-bit`, `wg-slot-agent`) are multiplied across tolerated nodes (`2×`), platform `Deployment`s reserve `max(replicas, 1)` slots, and `platformReservations = (1915m, 4808Mi)` yields a $1/3$ per-project budget of **`(318m, 783Mi)`** (after Spec 014 deletes GKE `error-detector` to reclaim `25m / 64Mi`).
   - Only PVC-free background controllers (`flux-system` ×2, `cert-manager` ×3) may schedule onto `spot-controllers`; `keycloak`, `gateway`, `traefik`, `postgres`, `openbao`, `proj-*`, and all `ReadWriteOnce` PVCs remain strictly on `ondemand-core` with `>= 50m` CPU and `>= 192 MiB` memory headroom reserved for midnight backup `CronJob`s.
2. **Guaranteed QoS (`requests == limits`)**: Every container and initContainer in `proj-<slug>` MUST set `requests.cpu == limits.cpu` and `requests.memory == limits.memory`.
3. **Peak Rollout Accounting**: A project's peak CPU and memory footprint (accounting for `replicas + maxSurge`, `StatefulSet` replicas, `Job` parallelism, and `CronJob` concurrency) MUST NOT exceed `Project Slice`.
4. **Interim Memory Freeze**: Candidate revisions within the same environment MUST NOT lower an existing project container's memory limit below that environment's baseline render.
