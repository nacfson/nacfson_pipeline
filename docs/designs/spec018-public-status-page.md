# Spec 018: Public Status Page (`status-page`)

- **Status:** Implemented
- **Date:** 2026-12-17
- **Author:** nacfson
- **Primary Components:** `services/status-page/`, `deploy/platform/status-page/`, `deploy/projects/*/boundary/status-reader-rbac.yaml`, `deploy/platform/tls/`, `clusters/*/layers.yaml`, `scripts/ci/platform-preflight.py`, `scripts/ci/render-invariants.py`, `CONSTITUTION.md` (`v4.1.0`)

---

## 1. Summary & Scope

`status-page` is a small, platform-owned read-only status web service in namespace `platform` that serves `https://status.nacfson.cloud`. It polls kubelet-maintained `Pod.status` across `proj-pn`, `proj-health`, and `proj-blog` every `30s`, computes per-project operational state, tracks 90-day daily uptime and confirmed incident history on a small `ReadWriteOnce` PVC (`/data`), and renders an external status page with zero third-party Go dependencies.

### Settled Boundaries & Exclusions

- **State source:** Kubernetes `Pod.status` only (`metadata.uid`, `metadata.labels["app.kubernetes.io/name"]`, `metadata.deletionTimestamp`, `status.phase`, `status.conditions`, `status.containerStatuses`). Zero `/health` HTTP probes into project workloads, zero gRPC, zero project application or workload manifest changes, and zero Kubernetes API RBAC for `proj-*` pods.
- **Row mapping:** One row per hosted project (`Project PN`, `Health`, `Blog`). All configured workloads Ready -> `Operational`; some Ready -> `Partial Outage`; zero Ready -> `Major Outage`.
- **Implementation envelope:** Go `1.22` standard library only (`go.mod` with zero external modules; no `go.sum`); JSON files under `/data` (no SQLite); `replicas: 1`; Guaranteed QoS `10m` CPU / `32Mi` memory (`GOMEMLIMIT=24MiB`).
- **Explicitly excluded:** Alerting/webhooks (Discord, Slack, email), external databases, third-party Go modules, Terraform DNS automation (the DNS `A` record `status.nacfson.cloud -> <gke-ingress-ip>` is an operator step outside this repository), and lowering the hosted project `1/n` slice floor.
- **Future Work (v2):** OCI Kafka cluster health monitoring (`Spec 013`/`014`) is explicitly deferred to a future v2 specification and is out of scope for `Spec 018`.

---

## 2. Locked Decisions (`1A–7A`) & Review Revisions (`[1]`–`[7]`)

### Locked Decisions

| ID | Decision | Rule |
| :--- | :--- | :--- |
| **`1A`** | Binary-bucket incident hysteresis | Poll every `30s`. Update `live_state` on sample 1; require `2` consecutive matching ticks (`60s`) in a binary bucket (`non_operational` vs. `operational`) to open or resolve an incident, backdated to `pending_since`, frozen across `unknown` API blips, and enforced identically across pod restarts. |
| **`2A`** | Strict uptime & incident-backed bar color | `uptime_pct = round(operational_samples / known_samples * 100, 2)` (`null` if `known == 0`); `uptime_90d_pct` aggregates 90-day sums with the same formula. Daily bar color (`days[].status`) derives strictly from confirmed incidents overlapping that UTC day (`major_outage` / `partial_outage` / `operational`, or `no_data` when `known == 0`), so suppressed 1-tick `maxUnavailable: 1` deploy blips never paint unexplained red/amber bars. |
| **`3A`** | Resource envelope | Guaranteed QoS `requests == limits` at `10m` CPU / `32Mi` memory with `GOMEMLIMIT=24MiB`, preflight-capped at `<= 10m` CPU / `<= 64Mi` memory. |
| **`4A`** | Environment overlay scope *(Amended in PR 2)* | `local-k3s` is deprecated (files/namespaces retained untouched, no wiring or validation). PR 2 is **gke-only** for `Kustomization/status-page` (`status.nacfson.cloud`, `*.nacfson.cloud` URLs) and the `PersistentVolumeClaim/status-page-data` prune invariant. Retain only the `Certificate/status-tls` patch on transitional `clusters/vps-k3s/layers.yaml` (no `Deployment/status-page` on `vps-k3s`). |
| **`5A`** | Constitution `v4.1.0` co-update | Bump `CONSTITUTION.md` from `4.0.0` to `4.1.0` in PR 1 with Core Rule 4 text (`the read-only public status page (Spec 018)`) and `Spec 018` in Dependencies, co-updating `AGENTS.md`, `tests/hooks/test_arch_doc_sync.py`, and `docs/platform-architecture.html`. |
| **`6A`** | Public display & private restarts | Render friendly component names (`Project PN`, `Health`, `Blog`) with clickable public URLs (`https://pn.nacfson.cloud`, `https://health.nacfson.cloud`, `https://blog.nacfson.cloud`; `*.example.com` on `local-k3s`). Track daily aggregate container `restarts` strictly in `/data/days/YYYY-MM-DD.json`, omitted from HTML and `/api/status`. |
| **`7A`** | Minimal public surface & no wildcard CORS | Restrict `IngressRoute/platform/status-page` strictly to `Host(\`status.nacfson.cloud\`) && (Path(\`/\`) || Path(\`/api/status\`))` so `/healthz` and `/readyz` stay cluster-internal; omit `Access-Control-Allow-Origin` headers on `/api/status`. |

### Goldfish Specification Fixes Folded (`[1]`–`[7]`)

- **`[1]` Governance & hook synchronization:** Bundle `CONSTITUTION.md` `v4.1.0`, `AGENTS.md`, `tests/hooks/test_arch_doc_sync.py`, and `docs/platform-architecture.html` updates inside PR 1.
- **`[2]` Binary-bucket escalation & restart-safe hysteresis:** Escalations (`partial_outage` -> `major_outage`) within the open window increment the same `non_operational` streak rather than resetting it; open-incident escalation stays one continuous incident recording `peak_severity`; `unknown` ticks freeze hysteresis; resolve requires 2 consecutive `operational` ticks even across pod restarts.
- **`[3]` Partial-namespace staleness:** Top-level `last_sample_at = min(p.last_sample_at)` (null if any project has never succeeded); top-level `stale = any(p.stale)`; overall banner evaluates known projects only (`unknown` never fabricates an outage and renders a stale-data warning alongside `All Systems Operational`).
- **`[4]` Multi-file crash atomicity & midnight rollover:** Always flush `incidents.json` before `state.json`, reconcile open incidents vs. `state.json` on startup, quarantine any corrupt JSON file (`.corrupt.<unixts>`) rather than crashing, and maintain `dirtyDays` so UTC midnight rollover flushes the closing day before pruning.
- **`[5]` Hardened preflight & NetworkPolicy assertions:** Enforce full `candidate_docs` inspection of the 7-object `status-page` bundle (ServiceAccount, ConfigMap schema/URL check, PVC prune, Deployment QoS/security, Service, IngressRoute, NetworkPolicy), `platform/traefik`-only `:8080` ingress (`kube-system/traefik` rejected), additive `NetworkPolicy` + `CiliumNetworkPolicy` ban in `platform`, DNS + RFC1918/public `/32` `:443/:6443` egress (explicitly rejecting `0.0.0.0/0`, `169.254.169.254/32`, non-`/32` public CIDRs, `:80`, `:8080`, `:8200`, `:5432`), and split unconditional + runtime-gated RBAC verification (zero `ClusterRoleBinding`, `RoleBinding` in `proj-*` only pointing to namespace `Role` on `pods` `get`/`list`).
- **`[6]` MCP-first live verification & empirical checks:** Split live checks between `nacfson-debug` MCP calls and operator read-only CLI checks (`kubectl top`, `kubectl get pvc`, `verify-tls.sh`).
- **`[7]` Bounded restart tracking, RLock discipline & unguarded PVC pruning:** Seed `seenRestarts` on boot without back-crediting historical restarts and prune disappeared Pod UIDs; snapshot/render under `RLock` before writing HTTP responses; enforce `PersistentVolumeClaim/status-page-data` prune protection unconditionally in `platform` on `gke` (gke-only) and reject unannotated `status-page-data` PVCs in any environment.

---

## 3. Compute Budget & Placement (`2404520` Baseline)

`status-page` adds `10m` CPU / `32Mi` memory (`requests == limits`, Guaranteed QoS) to the `platform` reservation without tolerating Spot taints, keeping it on `ondemand-core` next to its RWO GCE PD volume with `strategy.type: Recreate` (zero rollout surge).

| Environment / Scenario | Allocatable | Baseline Platform | Baseline `1/3` Slice | With `status-page` (`10m / 32Mi`) | Binding Floor / Margin |
| :--- | :--- | :--- | :--- | :--- | :--- |
| **GKE `HEAD` (2-node)** | `2870m / 7158Mi` | `1805m / 4360Mi` | `355m / 932Mi` | `1815m / 4392Mi` -> `351m / 922Mi` | Freeze floor `310m / 762Mi` (`+41m / +160Mi`) |
| **GKE Spec 017 Stage 2 (1-node projected)** | `1930m / 5800Mi` | `1405m / 3624Mi` | `175m / 725Mi` | `1415m / 3656Mi` -> `171m / 714Mi` | `proj-pn` peak `150m / 384Mi` (`+21m / +330Mi`); `ondemand-core` free `165m / 1616Mi` |
| **`local-k3s` (1-node)** | `4000m / 8192Mi` | `1380m / 5920Mi` | `873m / 757Mi` | `1390m / 5952Mi` -> `870m / 747Mi` | `proj-pn` peak `200m / 640Mi` (`+670m / +107Mi`) |
| **`vps-k3s` (transitional, TLS patch only)** | `2000m / 10898Mi` | `1380m / 5920Mi` | `207m / 1659Mi` | `1380m / 5920Mi` -> `207m / 1659Mi` | `proj-pn` peak `200m / 640Mi` (`+7m` CPU preserved) |

---

## 4. Architecture, Manifest Set & Flux Layer Wiring

### 4.1 Service Code (`services/status-page/`)

- `services/status-page/go.mod` — `module nacfson_pipeline/services/status-page`, `go 1.22`, zero `require` lines (no `go.sum`).
- `services/status-page/Dockerfile` — Multi-stage multi-arch build (`golang:1.22.12-alpine3.21@sha256:...` -> `gcr.io/distroless/static-debian12:nonroot@sha256:...`, `CGO_ENABLED=0`, `USER 65532:65532`, `EXPOSE 8080`, `ENTRYPOINT ["/status-page"]`).
- `services/status-page/cmd/status-page/main.go` — Env config loader (`LISTEN_ADDR=:8080`, `DATA_DIR=/data`, `PROJECTS_CONFIG=/etc/status-page/projects.json`, `POLL_INTERVAL=30s`, `INCIDENT_CONFIRM_SAMPLES=2`, `INCIDENT_RESOLVE_SAMPLES=2`, `STALE_AFTER=90s`), store startup reconciliation, immediate first poll + non-overlapping `30s` ticker, strict `http.Server` timeouts (`ReadHeaderTimeout: 5s`, `ReadTimeout: 10s`, `WriteTimeout: 10s`, `IdleTimeout: 60s`, `MaxHeaderBytes: 8192`), and graceful `SIGTERM`/`SIGINT` flush.
- `services/status-page/internal/kube/client.go` — Zero-dependency in-cluster K8s HTTPS client re-reading `/var/run/secrets/kubernetes.io/serviceaccount/token` per poll, verifying CA bundle `/var/run/secrets/kubernetes.io/serviceaccount/ca.crt`, calling `GET /api/v1/namespaces/{ns}/pods` with `5s` timeout and `2 MiB` response cap, and decoding strictly `metadata.{uid,labels,deletionTimestamp}` and `status.{phase,conditions,containerStatuses}`.
- `services/status-page/internal/status/evaluator.go` — Pure project evaluator, boot-seeded/UID-pruned `RestartTracker`, binary-bucket incident hysteresis, overall banner computation, and UTC day/90d rollups.
- `services/status-page/internal/store/store.go` — Mutex-guarded `/data` JSON persistence (`state.json`, `days/YYYY-MM-DD.json`, `incidents.json`), atomic temp+fsync+rename+dirSync, transition write ordering, startup reconciliation, `.corrupt.<ts>` quarantine, `dirtyDays` midnight rollover flush, 90-day pruning (1,000 internal resolved retention; open + latest 20 resolved emitted publicly), `history_etag` computation, and unlock-after `onUpdate` hook.
- `services/status-page/internal/web/server.go` + `templates/index.html` (`//go:embed`) — Go 1.22 `ServeMux` serving `/` and `/api/status` publicly from an `atomic.Pointer[CachedViews]` pre-rendered/pre-gzipped cache (rebuilt at boot and each `30s` `RecordPoll`, zero per-request serialization), strong `ETag`/`304 Not Modified`, `?view=live` (`today` + `history_etag` reusing bars 1–89 in the browser), strict CSP3/security headers, zero leaked internal identifiers, plus cluster-internal `/healthz` and `/readyz`.

### 4.2 Manifests, Boundary RBAC & Flux Layers (Implemented in PR 2)

- **Workload manifests (`deploy/platform/status-page/`):**
  - `kustomization.yaml`, `service-account.yaml` (`automountServiceAccountToken: false` on SA, `true` only on Deployment pod), `configmap.yaml` (`projects.json`), `pvc.yaml` (`status-page-data`, `1Gi` `ReadWriteOnce`, `kustomize.toolkit.fluxcd.io/prune: disabled`, `platform.nacfson.io/protection: retain-data`), `deployment.yaml` (`replicas: 1`, `strategy.type: Recreate`, `10m/32Mi`, `GOMEMLIMIT=24MiB`, UID `65532`, `readOnlyRootFilesystem: true`, `capabilities.drop: [ALL]`, `/healthz` + `/readyz`), `service.yaml` (`ClusterIP` `:8080`), `network-policy.yaml` (`status-page-policy`), and `ingress-route.yaml` (`entryPoints: [websecure]`, `tls: {}`, `strip-forged-headers`).
- **Network firewall (`NetworkPolicy/platform/status-page-policy`):**
  - Required because `platform` has no default-deny `NetworkPolicy` while `proj-*` NetworkPolicies admit `:80/:8080` from any `platform` pod and `openbao-ingress-policy` admits `:8200` from any `platform` pod.
  - Ingress: TCP `8080` strictly from `platform/traefik` (`namespaceSelector: kubernetes.io/metadata.name=platform` + `podSelector: app.kubernetes.io/name=traefik`); `kube-system/traefik` is dropped and rejected by preflight (`local-k3s` deprecated).
  - Egress: DNS UDP/TCP `53` (`kube-dns`/`node-local-dns`) + RFC1918 TCP `443`/`6443` (`kube-apiserver`) only (preflight also accepts narrow non-link-local public `/32` on TCP `443`). Zero egress to `proj-*`, OpenBao, Keycloak/Postgres, `169.254.169.254/32`, or `0.0.0.0/0`.
- **Namespace-scoped pod-reader RBAC (zero `ClusterRole`):**
  - `deploy/projects/pn/boundary/status-reader-rbac.yaml` (`proj-pn`)
  - `deploy/projects/health/boundary/status-reader-rbac.yaml` (`proj-health`)
  - `deploy/projects/blog/boundary/status-reader-rbac.yaml` (`proj-blog`)
  - Each creates strictly `Role/status-page-pod-reader` (`apiGroups: [""]`, `resources: ["pods"]`, `verbs: ["get", "list"]`) and `RoleBinding/status-page-pod-reader` binding `ServiceAccount/platform/status-page`.
- **Edge TLS & Flux overlays (`gke-only` runtime rollout; `local-k3s` deprecated):**
  - `deploy/platform/tls/certificates.yaml` (`Certificate/status-tls`, base `status.example.com` + `local-rehearsal-ca`) and `deploy/platform/tls/tls-store.yaml` (`- secretName: status-tls`).
  - `clusters/gke/layers.yaml`: patch `Certificate/status-tls` to `status.nacfson.cloud` + `letsencrypt-prod`; add `Kustomization/status-page` (`dependsOn: governance, ingress, project-boundaries, project-boundaries-health, project-boundaries-blog`) with literal host patch (`status.nacfson.cloud`, zero `postBuild` outside `ingress`) and `https://{pn,health,blog}.nacfson.cloud` URL patches (taint-only `ondemand-core` placement, no `nodeSelector`).
  - `clusters/local-k3s/layers.yaml`: deprecated and untouched (no `Kustomization/status-page`, zero file/namespace deletions).
  - `clusters/vps-k3s/layers.yaml`: patch only `Certificate/status-tls` (`status.nacfson.cloud` + `letsencrypt-prod`), omitting `Deployment/status-page`.

---

## 5. Data Model, Hysteresis & Crash-Safe Persistence

1. **Pod Readiness:** A pod is Ready iff `deletionTimestamp == ""`, `phase == "Running"`, condition `Ready == "True"`, and `len(containerStatuses) > 0` with every container `ready == true`. A workload is Ready iff `>= 1` pod matching `app.kubernetes.io/name` is Ready.
2. **Project State:** `ready == total` -> `operational`; `0 < ready < total` -> `partial_outage`; `ready == 0` -> `major_outage`. Single-workload `proj-blog` (`total == 1`) moves only between `operational` and `major_outage`.
3. **Restart Accounting:** `seenRestarts[projectID][podUID+"/"+containerName]` seeds on the first successful namespace poll without inflating today's counter, adds positive deltas on subsequent polls, records initial counts for new UIDs, and deletes disappeared UIDs to bound memory.
4. **Hysteresis (`1A`):**
   - `live_state` updates every `30s` tick immediately.
   - Outside an active incident, `partial_outage` and `major_outage` share `pending_bucket = "non_operational"`, setting `pending_since` on tick 1 and tracking `pending_peak_severity = max(partial_outage, major_outage)`. Two consecutive `non_operational` ticks open **one** incident (`started_at: pending_since`, `severity: live_state`, `peak_severity: pending_peak_severity`).
   - While an incident is active, `partial_outage` / `major_outage` clears any pending recovery streak, updates `severity`, upgrades `peak_severity`, and appends a transition when severity changes. Recovery requires `2` consecutive `operational` ticks (`ended_at: pending_since`, `duration_seconds: max(0, int(ended_at - started_at))`), preserved across restarts via `state.json`.
   - K8s API read failures increment `unknown_samples++` and **freeze** `confirmed_state`, `active_incident_id`, and pending fields without changing `last_sample_at`.
5. **PVC Store (`/data`):**
   - `/data/state.json` (schema v1)
   - `/data/days/YYYY-MM-DD.json` (UTC daily buckets, ~400 bytes/file, max 90 files; holds `restarts` internally)
   - `/data/incidents.json` (schema v1; open + up to 1000 resolved incidents within 90 days)
   - Writes use `<file>.tmp` -> `fsync` -> `Close()` -> `os.Rename()` -> dir `Sync()`, always writing `incidents.json` before `state.json`. Startup cleans `.tmp`, quarantines unreadable files as `.corrupt.<unixts>`, and runs `reconcileStateAndIncidents()` so open incidents are never orphaned or duplicated.
   - `dirtyDays` tracks modified UTC day files so midnight rollover flushes closing days atomically before 90-day pruning runs.
   - *Single-node reboot limitation:* Full `ondemand-core` node outages stop sampling while the node is powered off, producing lower sample counts for that UTC day or extending an already-open incident across the gap.

---

## 6. HTTP Contract & Redaction Boundary

| Endpoint | Visibility | Method | Response & Security Policy |
| :--- | :--- | :--- | :--- |
| `/` | Public (`IngressRoute`) | `GET`, `HEAD` | Pre-rendered & pre-gzipped HTML from `atomic.Pointer[CachedViews]` (inline CSS + inline SVG data favicon, progressive 60s `?view=live` refresh reusing bars 1–89 until `history_etag` changes; usable with JS off), `Cache-Control: public, no-cache`, strong `ETag` (`304 Not Modified`), `Vary: Accept-Encoding`, `X-Content-Type-Options: nosniff`, `X-Frame-Options: DENY`, `Referrer-Policy: no-referrer`, strict CSP3 (`default-src 'none'`). Unknown subpaths return `404`. |
| `/api/status` | Public (`IngressRoute`) | `GET`, `HEAD` | Full 90-day JSON (`status`, `stale`, `generated_at`, `last_sample_at`, `history_etag`, `window_days: 90`, `projects[3]`, open + latest `20` resolved `incidents[]`) or `?view=live` (today's 1 UTC day per project + `history_etag`), pre-built/pre-gzipped in RAM with `Cache-Control: public, no-cache`, strong `ETag` (`304`), `Vary: Accept-Encoding`, `X-Content-Type-Options: nosniff`. Unknown `view` returns `400`. Zero wildcard CORS (`7A`). |
| `/healthz` | Internal only | `GET`, `HEAD` | `200 OK` (`ok\n`), process-local only (`CONTRACT_PROBES_READINESS.md` §3). |
| `/readyz` | Internal only | `GET`, `HEAD` | `200 OK` once `/data` loads/reconciles at boot (`503` before); stays `200` across transient K8s API errors so cached page + stale banner remain servable. |

All non-`GET`/`HEAD` requests return `405 Method Not Allowed` with `Allow: GET, HEAD`. Neither `/` nor `/api/status` may ever emit pod names, pod UIDs, container names, deployment names, IP addresses, node names, image digests, kubelet error messages, or restart counts.

---

## 7. Phased Execution, Verification & Rollback

### Phased Pull Requests

1. **PR 1 (this phase):** `spec018-public-status-page.md`, `SITEMAP.md`, `CONSTITUTION.md` (`v4.1.0`), `AGENTS.md`, `tests/hooks/test_arch_doc_sync.py`, `docs/platform-architecture.html`, `services/status-page/` Go service + unit tests, and CI build/test wiring (`scripts/ci/select-build-images.py`, `.github/workflows/build-images.yaml`, `.github/workflows/ci.yaml`, `tests/preflight/test_select_build_images.py`). Wait for multi-arch GHCR publish on `main` to capture immutable `@sha256` digest.
2. **Operator Prerequisite:** Create DNS `A` record `status.nacfson.cloud -> <gke-ingress-ip>` and confirm public resolution (`dig +short status.nacfson.cloud`).
3. **PR 2 (Implemented):** Add `deploy/platform/status-page/`, boundary RBAC (`proj-*`), `Certificate/status-tls` + `TLSStore/default`, gke-only Flux wiring + `vps-k3s` `Certificate/status-tls` patch (`local-k3s` deprecated and untouched), `platform-preflight.py` (`check_status_page_contract` + hardened `check_edge_tls`), `render-invariants.py` (gke-only `status-page-data` prune check in `platform` plus unannotated rejection everywhere), offline negative contract tests, `CONTRACT_*.md`, `DEPENDENCIES.md`, `ARCHITECTURE.md`, and `docs/platform-architecture.html`.

### Split Live Verification & Rollback

- **Agent MCP (`nacfson-debug`):** `list_workloads`, `describe_pod`, `get_events`, `get_flux_status`, `get_pod_logs`.
- **Operator CLI:** `kubectl get pvc`, `kubectl top pod` (verify RSS `< 22Mi` under `32Mi`), `./scripts/optional/verify/verify-tls.sh --external`, HTTP/CSP/404/405 `curl` checks, and pod restart persistence test.
- **Empirical Risk Ledger:** `[⏳ ACK]` GKE Dataplane V2 post-DNAT apiserver egress (`10/8`, `172.16/12`, `192.168/16` vs `/32:443`), live RSS under `32Mi` / `GOMEMLIMIT=24MiB`, and GCE PD `fsGroup: 65532` write permissions; `[⚠️ UNVERIFIED]` external DNS + Let's Encrypt HTTP-01 issuance.
- **Rollback:** Instant GitOps `git revert <PR2-sha>` prunes runtime manifests within `<= 5m` while `PVC/status-page-data` (`prune: disabled`) retains history safely unless explicitly decommissioned under break-glass.
