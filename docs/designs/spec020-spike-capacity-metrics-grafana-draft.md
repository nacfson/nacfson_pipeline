# Spec 020: Spike Capacity & Server Egress Metrics in Grafana (Light Draft)

**Status:** Draft | **Date:** 2026-12-25 | **Scope:** `deploy/platform/traefik/`, `clusters/gke/observability/`, `infra/oci/ansible/`, `grafana/dashboards/`

---

## 1. Goal & Motivation

Observe **real spike capacity** (sustained RPS ceiling, server egress bytes/Mbps, latency knee, `429`/`503`/`5xx` shedding cliff, and active edge connections) on OCI `a1-1` Grafana when driving targeted request counts with `loadtest/` CLI—without inflating Loki log volume.

- **Why metrics instead of Loki logs:** Per-request access logs scale `O(RPS)` (a 300 RPS spike produces ~18k lines/min ≈ 5–9 MiB/min, hitting Loki's `per_stream_rate_limit: 2MB` and `querier.max_concurrent: 2` on `a1-2`). Prometheus-format counters/histograms scale `O(1)` (~2–5 KB/min over WireGuard regardless of RPS) and support native PromQL `rate()` and `histogram_quantile()` in Grafana.

- **Client-vs-Server comparison model:** `loadtest/` CLI remains the external client-side ground truth (`achieved_rps`, `rx_bytes/s`, client `p99_ms`, `inflight`), while Grafana displays Traefik's wire-level server view (`traefik_service_*`). The delta between client `p99` and server `p99` directly isolates WAN/TLS/queueing overhead.

### Non-Goals (v1)

- No changes to hosted project repositories (`proj-blog`, `proj-pn`, `proj-health`).

- No in-cluster Prometheus server on GKE.

- No public exposure of Traefik `:9100` on the L4 `LoadBalancer` Service.

- No high-cardinality pod/node metric scraping in v1 (optional filtered CPU/RAM for `platform|proj-.*` deferred to v1.1 unless requested).

---

## 2. Architecture & Data Flow

```mermaid
flowchart LR
    CLI["loadtest CLI<br/>(Client Ground Truth)"] -->|"HTTPS :443"| LB["GKE L4 LB<br/>(80 / 443 ONLY)"]
    LB --> TR["traefik v3.3.4<br/>ns: platform<br/>ClusterIP :9100/metrics"]
    TR --> APPS["proj-blog / proj-pn /<br/>proj-health / status-page"]
    VMA["vmagent (1 replica)<br/>ns: observability<br/>32–64 MiB · Restricted PSS"] -->|"scrape 15s<br/>TCP 9100"| TR
    VMA -->|"WG mTLS remote_write<br/>10.200.0.12:8428 (~3 KB/m)"| VMP["vm_mtls_proxy.py<br/>OCI a1-2 · UID 10003<br/>mTLS + per-CN allowlist"]
    GF["Grafana v12 (OCI a1-1)<br/>10.200.0.11:3000 (WG)"] -->|"VCN TCP 8428<br/>PromQL mTLS"| VMP
    VMP -->|"loopback HTTP<br/>127.0.0.1:8428"| VM["VictoriaMetrics Single<br/>OCI a1-2 · UID 10003<br/>256 MiB cap · 30d"]
```

### Why 1-Replica `vmagent` (Not Fluent Bit DaemonSet, Not Traefik OTLP Push)

- **Not Fluent Bit DaemonSet:** Fluent Bit runs on every GKE node; scraping a cluster-wide Service from a DaemonSet would duplicate every series per node.

- **Not direct OTLP push from Traefik:** Pushing directly from `traefik` to OCI `10.200.0.12:8428` would require mounting an OCI mTLS client cert and opening WireGuard egress on the public-facing ingress pod, widening blast radius and losing `vmagent`'s disk-backed retry buffer across WireGuard blips.

---

## 3. Component & Budget Envelope

| Component | Placement | CPU / RAM Cap | Storage / Retention | Transport & Security |
| :--- | :--- | :--- | :--- | :--- |
| `traefik :9100` | GKE `platform` | `+0m` / `+4 MiB` | In-memory counters | Separate `ClusterIP` `traefik-metrics`; `NetworkPolicy` allows TCP `9100` only from `observability/vmagent`. |
| `vmagent` | GKE `observability` | `15m–100m` / `32–64 MiB` | `64 MiB` `emptyDir` retry queue | Pinned `@sha256`, `Restricted` PSS, non-root, `readOnlyRootFilesystem: true`, `automountServiceAccountToken: false`, `Certificate/vmagent-gke` (`kafka-mtls-ca`). |
| `victoriametrics-single` + `vm_mtls_proxy.py` | OCI `a1-2` | `MemoryMax=256M` + `64M` proxy | `30d` (`/var/lib/victoriametrics`) | Podman Quadlet (`UID 10003`) bound strictly to loopback `127.0.0.1:8428`, fronted by `victoriametrics-proxy.service` (`vm_mtls_proxy.py`, `UID 10003`) on `10.200.0.12:8428` enforcing `kafka-mtls-ca` mTLS + per-CN path allowlists (`vmagent-gke` write-only `POST /api/v1/write`, `grafana-a1-1` read-only PromQL endpoints), plus OCI VCN TCP `8428` ingress from `10.200.0.11/32` and host `nftables` allowlist. |
| Grafana datasource + dashboard | OCI `a1-1` | Existing `512M` cap | Read-only JSON (`allowUiUpdates: false`) | Built-in `prometheus` plugin (`uid: victoriametrics-a1-2`), mTLS via existing `grafana-a1-1` cert (`tlsAuth: true`, `tlsClientCert`, `tlsClientKey`). |

---

## 4. Grafana Dashboard (`grafana/dashboards/network-egress-analytics.json`)

Template variable: `$service` (populated from `label_values(traefik_service_requests_total, service)`).

| Panel | PromQL | 1:1 `loadtest` CLI Comparison |
| :--- | :--- | :--- |
| **1. Server Egress Throughput (bytes/s & Mbps)** | `sum by (service) (rate(traefik_service_responses_bytes_total{service=~"$service"}[1m]))` | `rx_bytes / sec` |
| **2. Server Ingress Throughput (bytes/s)** | `sum by (service) (rate(traefik_service_requests_bytes_total{service=~"$service"}[1m]))` | `tx_bytes / sec` |
| **3. RPS by Service & Status Code** | `sum by (service, code) (rate(traefik_service_requests_total{service=~"$service"}[1m]))` | `achieved_rps`, `shed_429`, `shed_503`, `server_5xx` |
| **4. Server Latency (`p50` / `p95` / `p99`)** | `histogram_quantile(0.99, sum by (le, service) (rate(traefik_service_request_duration_seconds_bucket{service=~"$service"}[1m])))` | `client p99_ms − server p99_ms` = WAN + TLS + queue |
| **5. Active Edge Connections** | `sum by (entrypoint, protocol) (traefik_entrypoint_open_connections)` | `inflight` |
| **6. Avg Egress Bytes / Request** | `sum by (service) (rate(traefik_service_responses_bytes_total{service=~"$service"}[1m])) / clamp_min(sum by (service) (rate(traefik_service_requests_total{service=~"$service"}[1m])), 1e-6)` | Verifies `gzip` / `304` / caching efficiency |

---

## 5. Implementation Slices & Verification

### Slice 1 — GKE Manifests

- Enable `--entrypoints.metrics.address=:9100` and `--metrics.prometheus*` flags on [`deploy/platform/traefik/deployment.yaml`](../../deploy/platform/traefik/deployment.yaml).

- Add `ClusterIP` `Service/traefik-metrics` + `NetworkPolicy` in `deploy/platform/traefik/`.

- Add `vmagent-tls.yaml`, `vmagent.yaml` (1 replica + `NetworkPolicy` egress to DNS `53`, `traefik:9100`, `10.200.0.12:8428`), and register in [`clusters/gke/observability/kustomization.yaml`](../../clusters/gke/observability/kustomization.yaml).

### Slice 2 — OCI Ansible & Grafana

- Add `infra/oci/ansible/roles/victoriametrics/` (loopback Quadlet on `127.0.0.1:8428`, `vm_mtls_proxy.py` + `victoriametrics-proxy.service` on `10.200.0.12:8428`, TLS, retention, `site.yml`, `certs/vars/main.yml`, `ops-agent` watched units + cert expiry check) and OCI VCN security list TCP `8428` ingress from `10.200.0.11/32` (`infra/oci/terraform/network.tf`).

- Provision `victoriametrics-a1-2` datasource in [`infra/oci/ansible/roles/grafana/templates/datasources.yaml.j2`](../../infra/oci/ansible/roles/grafana/templates/datasources.yaml.j2) and install `grafana/dashboards/network-egress-analytics.json` in `roles/grafana/tasks/main.yml`.

- Synchronize [`docs/platform-architecture.html`](../../docs/platform-architecture.html) and add unit tests for dashboard JSON/PromQL and preflight invariants.

### Verification Gates

```bash
./scripts/ci/render-validate.sh gke
python3 -m unittest discover tests/preflight
python3 -m unittest discover tests/observability
python3 -m unittest discover tests/loadtest
python3 scripts/hooks/check-arch-doc-sync.py --worktree
```

---

## 6. Open Decisions Before Implementation

1. **Client-cert verification on OCI `a1-2:8428` (Resolved):** VictoriaMetrics single-node binds strictly to plain loopback `127.0.0.1:8428` (`UID 10003`) and is fronted by `victoriametrics-proxy.service` (`vm_mtls_proxy.py`) on `10.200.0.12:8428`, enforcing `kafka-mtls-ca` mTLS (`CERT_REQUIRED`, TLS >= 1.2) plus per-CN method/path allowlists (`vmagent-gke` write-only `POST /api/v1/write`, `grafana-a1-1` read-only PromQL endpoints), backed by OCI VCN TCP `8428` (`10.200.0.11/32`) and host `nftables` peer-IP allowlists.

2. **Optional v1.1 Pod CPU/RAM attribution:** Keep v1 strictly Traefik-only (zero extra RBAC), or include filtered kubelet cAdvisor `container_cpu_usage_seconds_total` + `container_memory_working_set_bytes` (`namespace=~"platform|proj-.*"`, ~15 series) in Slice 1 so Grafana also shows which pod saturates first at the spike knee.
