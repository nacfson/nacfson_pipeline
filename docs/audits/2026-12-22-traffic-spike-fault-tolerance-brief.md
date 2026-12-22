# Traffic Spike & Fault-Tolerance Testing Brief

## 1. Goal

Build a device-agnostic, terminal-first testing harness inside `nacfson_pipeline` (kept in a separated top-level `loadtest/` folder outside `deploy/` and `clusters/`) that drives services past their breaking point while observing how server processes react to new incoming requests. Start with `nacfson-blog` (`proj-blog`, public `signIn: "none"`) locally or in an isolated VM at `$0` cloud cost, and swap only a Target Profile YAML file to reuse the same scenarios across other servers, cloud clusters, or distributed Kafka clusters.

## 2. Core Architecture (Container-Free Core + CNCF Interfaces)

```text
[ Scenario Spec (YAML) ] + [ Target Profile (YAML) ]
                           │
                           ▼
     [ Python 3 Terminal CLI: python3 -m loadtest ]
       ├── run   (Batch Mode: L0-L4 spikes, JSONL/MD reports, exit 0/2/3/4)
       ├── serve (Continuous Mode: steady probe + /healthz /readyz /metrics /status)
       ├── Pluggable Seams (Engine / Auth / Fault / Telemetry adapters)
       └── Fail-Closed Watchdog (Allowlist, Pinned IP, Byte/Time Caps, E-Stop)
```

- **Separated Folder (`loadtest/`):** Keeps all test YAML profiles, scenarios, and optional Kubernetes reference manifests completely outside `deploy/` and `clusters/`, preventing FluxCD reconciliation, preflight, or architecture-handbook sync confusion.

- **Zero Custom Container Build in CI:** Runs natively via `python3` on local machines, isolated VMs (Incus/Multipass/Lima or plain Terraform + `cloud-init`), and borrowed servers with zero Docker or Coder control-plane overhead; optional Kubernetes `batch/v1 Job` and `Deployment` manifests mount `loadtest/` via sibling ConfigMaps into an official pinned `python:3.12.8-alpine` image.

- **Dual Mode (`run` Batch + `serve` Continuous):** Run `serve` as a low-rate continuous "new-request seismograph" (defaulting to loopback `127.0.0.1` with opt-in `--bind-host` for Kubernetes probes/scraping) while firing `run` batch spikes to watch exact 1-second queuing, shedding, crash, and recovery reactions.

- **Expandable Adapter Seams & AI-Agent Ready:** Clean interfaces (`EngineAdapter`, `AuthProvider`, `FaultDriver`, `TelemetryAdapter`) let you plug in `fortio`/`k6`/Kafka, OAuth session pools, cgroup/K8s/JMX samplers, or chaos drivers later without rewriting v1; deterministic exit codes (`0`/`2`/`3`/`4`), `summary.json`, `timeline.jsonl`, and `/status` let AI agents drive adaptive behavioral tests safely above the fail-closed CLI.

## 3. How to Spike Past Breaking Point & Observe New Requests

- **Open-Model Arrival Rates:** Schedule dispatches independent of server latency (avoiding Coordinated Omission), cap `max_inflight`, and mark a run `INVALID` (`exit 4`) if local generator drops exceed `0.1%`.

- **Keep-Alive vs. Brand-New Connections:** Toggle `connection_mode` between `keep-alive` (handler/CPU saturation) and `new-per-request` (TCP accept queue, TLS handshake, and `conntrack` stress).

- **Explicit Failure Taxonomy & 1-Second Windows:** Classify every response into `ok`, `redirect_3xx`, `shed_429`, `shed_503`, `client_4xx`, `server_5xx`, `timeout`, `conn_error`, and `dropped_local` across fixed logarithmic latency histograms (constant memory in continuous mode).

- **Fail-Closed Safety & Dial-Time Pinning:** Enforce host + resolved-IP CIDR allowlists pinned into the socket dialer (preventing DNS rebinding and redirect SSRF), monotonic total-request deadlines, streaming response-body byte caps, `prod-restricted` locks, and uniform secret redaction across all outputs.

## 4. How to Verify Fault-Tolerance (L0–L4 Tiers)

Run faults *during* high load (75%–85% of the breaking point), never on an idle server.

| Tier | Test Scenario | Pass Criteria (Plain Language) |
| :--- | :--- | :--- |
| **L0: Breaking Point** | Open-model step-ramp until latency bends or goodput plateaus. | Reproducible safe RPS knee and reaction curve recorded without generator saturation. |
| **L1: Graceful Overload** | Burst spike past the knee with no faults injected. | Excess load shed cleanly (`429`/`503`) rather than crashing (`500`/`conn_error`); recovers cleanly during `EoT`. |
| **L2: Single Fault Under Load** | Kill/evict 1 pod or Kafka broker under peak load. | Bounded failover RTO; for Kafka, sequence-stamped verifier proves **RPO = 0** (zero lost/corrupted acked writes). |
| **L3: Quorum / Grey Failure** | Drain a node, partition a broker, or stall disk I/O under load. | No split-brain; fail-closed below `min.insync.replicas`; grey broker fenced and tail latency self-heals. |
| **L4: Collapse & Self-Healing** | Sustain overload collapse (with or without fault), then drop to baseline. | Zero wedged state or manual restarts; `EoT` convergence returns to baseline error rate and p99 automatically. |

## 5. Priority Roadmap (Avoiding Over-Engineering)

1. **Priority 1 (v1 — Now):** Build `loadtest/` terminal CLI (`validate`, `run`, `serve`), separated YAML profiles/scenarios for `nacfson-blog`, optional ConfigMap-mounted K8s `batch-job.yaml` / `continuous-deployment.yaml`, and empirical loopback test coverage.

2. **Priority 2 (Next):** Plug a lightweight, zero-idle-RAM on-demand `TelemetryAdapter` (reading Linux cgroup v2 `cpu.stat`/`memory.current`/`nf_conntrack`, K8s pod status, or existing Kafka JMX `:7071/metrics`) so runs show both *what* broke and *why* without installing Prometheus inside tight cloud nodes.

3. **Priority 3 (Scale & Protocols):** Plug high-throughput external engines (`fortio`/`k6`), Kafka `franz-go` RPO=0 verification against `tests/kafka/rehearsal/`, and runtime-injected `AuthProvider` session pools for `signIn: shared` apps (`proj-pn`, `proj-health`); add a persistent TSDB only after spikes prove which metrics matter.

4. **Priority 4 (AI Behavioral Stress Layer):** Layer an AI agent above the fail-closed CLI to generate tricky behavioral edge-case probes mid-spike, read `/status` and `timeline.jsonl`, and automate follow-up root-cause experiments.
