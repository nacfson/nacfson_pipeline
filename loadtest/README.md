# `loadtest/` — Device-Agnostic Traffic Spike & Fault-Tolerance CLI

`loadtest/` is a standalone, zero-custom-container Python 3 testing harness kept outside `deploy/` and `clusters/` so FluxCD, preflight, and architecture-sync checks never confuse test configurations with production cluster state.

---

## 1. Quick Start (Local Machine, Isolated VM, or Borrowed Server)

No Docker daemon, no root privileges, and no third-party Python packages are required (`config.py` uses `PyYAML` when available and falls back automatically to a strict stdlib YAML subset parser, plus native `.json`).

### Validate Configs Offline

```bash
python3 -m loadtest validate \
  --profile loadtest/profiles/local-k3s-blog.yaml \
  --spec loadtest/scenarios/l0-knee-discovery.yaml
```

### Run a Batch Spike (`run`)

```bash
python3 -m loadtest run \
  --profile loadtest/profiles/local-k3s-blog.yaml \
  --spec loadtest/scenarios/l0-knee-discovery.yaml \
  --output-dir /tmp/loadtest-results
```

- Live 1-second reaction ticks print to `stderr`.

- The final redacted machine-readable JSON summary prints to `stdout` (ideal for AI agents and completed Kubernetes Job logs).

- When `--output-dir` is set, `summary.json`, `timeline.jsonl`, and `report.md` are written inside that single directory so cleanup on a borrowed server is a single `rm -rf`.

### Run Continuous + Batch Side-by-Side (Observe New-Request Reactions)

Start Terminal 1 as a steady low-rate continuous prober (defaulting to loopback `127.0.0.1:9108`):

```bash
python3 -m loadtest serve \
  --profile loadtest/profiles/local-k3s-blog.yaml \
  --spec loadtest/scenarios/continuous-canary.yaml
```

Inspect live endpoints on loopback:

```bash
curl -s http://127.0.0.1:9108/healthz
curl -s http://127.0.0.1:9108/readyz
curl -s http://127.0.0.1:9108/status
curl -s http://127.0.0.1:9108/metrics
```

While Terminal 1 runs, fire a batch burst from Terminal 2 (`l1-overload-spike.yaml` or `l4-collapse-recovery.yaml`) and watch how Terminal 1's new requests react across queuing (`p99`), shedding (`429`/`503`), crashes (`5xx`/`conn_error`), and post-spike recovery.

---

## 2. Deterministic Exit Codes (CLI, CI, and AI Agents)

| Exit Code | Meaning |
| :--- | :--- |
| `0` | Valid run, zero safety aborts, all phase SLOs and `EoT` convergence passed (also returned on graceful `SIGINT`/`SIGTERM` drain in `serve`). |
| `2` | Target failed one or more phase-scoped SLOs or `EoT` convergence checks. |
| `3` | Fail-closed safety abort (`max_tx_rx_bytes`, `max_duration_sec`, `SIGINT`/`SIGTERM` in `run`, `inject_cmd` failure, or `revert_cmd` failure / `UNREVERTED_FAULT`). Partial artifacts are flushed within `drain_timeout_sec`. |
| `4` | Invalid run or configuration error (schema/allowlist/CIDR rejection, `SoT` pre-flight failure, or generator saturation `dropped_local > 0.1%`). |

---

## 3. Safety & Security Controls

- **Dial-Time IP Pinning & Allowlists:** Every profile requires non-empty `allowed_hosts` and `allowed_cidrs`. At runtime (`run`/`serve`), `connect_host` (if set) or the target hostname is resolved once, **every** A/AAAA record is checked against `allowed_cidrs` (failing closed on any mismatch), and the validated IP is pinned directly into the socket dialer while preserving `Host` and TLS SNI.

- **No Automatic Redirects:** HTTP `3xx` responses are never followed automatically (preventing SSRF off-allowlist redirects and exposing accidental OIDC `302` loops) and are counted explicitly under `redirect_3xx`.

- **Environment Locks (`env_class`):** `prod-restricted` rejects non-`L0` tiers, rejects any phase with `expect_saturation: true` or `allow_shedding: true`, caps `rps <= 5.0`, and forbids `CommandFaultDriver`. `tls_insecure_skip_verify: true` is allowed only in `env_class: local`.

- **Uniform Secret Redaction:** Embedded URL credentials (`user:pass@host`) and sensitive config fields/headers are rejected at load time; all outputs (`summary.json`, `timeline.jsonl`, `report.md`, `/status`, 1s stdout ticks, captured fault command output, and CLI errors) pass through `redact_text`.

- **Continuous Rolling Byte Caps:** `serve` mode enforces a rolling 60-second byte cap (`max_window_tx_rx_bytes`) instead of a finite lifetime cap so continuous Deployments never crash-loop, and keeps `/readyz` decoupled from target HTTP failures (`200` when initialized, `503` during startup/drain) so `/metrics` stays scrapable during target outages.

---

## 4. `CommandFaultDriver` & Orphan-Fault Recovery

`CommandFaultDriver` executes strictly with `shell=False` using argv lists, requires explicit `--allow-fault-commands` CLI opt-in, and is blocked in `prod-restricted`.

- **Best-Effort Cleanup Boundary:** TTL timers and `SIGINT`/`SIGTERM` handlers execute `revert_cmd` on a best-effort basis. Because an in-process timer cannot run after `SIGKILL`, `OOMKill`, or sudden host power loss, operators must check and manually revert any injected fault (e.g., verify pod readiness or clear host rules) if the runner is forcibly killed or emits `UNREVERTED_FAULT`.

---

## 5. Optional Kubernetes Reference Manifests (`loadtest/k8s/`)

`loadtest/k8s/batch-job.yaml` and `loadtest/k8s/continuous-deployment.yaml` run the pinned official `python:3.12.8-alpine` image under Kubernetes `Restricted` Pod Security (`runAsNonRoot: true`, UID/GID `10001`, `allowPrivilegeEscalation: false`, `readOnlyRootFilesystem: true`, `capabilities.drop: ["ALL"]`, `automountServiceAccountToken: false`) with zero custom container image builds.

> **Important Governance Boundary:** `nacfson_pipeline`'s `ValidatingAdmissionPolicy` (`deploy/platform/governance/manual-change-policy.yaml`) blocks imperative `Job`/`Deployment`/`Namespace` creation inside all 12 GitOps-managed namespaces on `local-k3s` and `gke`. Deploy `loadtest/k8s/` strictly into a separate disposable/test cluster (or a dedicated non-managed test namespace), and scope `continuous-deployment.yaml`'s `--bind-host 0.0.0.0` behind a `ClusterIP` Service and `NetworkPolicy`.

Create the three sibling ConfigMaps (keeping flat keys with no `/` characters, mounted at `/app/loadtest`, `/config/profiles`, and `/config/scenarios`) before applying either manifest:

```bash
kubectl -n loadtest-sandbox create configmap loadtest-code \
  --from-file=loadtest/__init__.py \
  --from-file=loadtest/__main__.py \
  --from-file=loadtest/cli.py \
  --from-file=loadtest/config.py \
  --from-file=loadtest/engine.py \
  --from-file=loadtest/interfaces.py \
  --from-file=loadtest/runner.py \
  --from-file=loadtest/stats.py
kubectl -n loadtest-sandbox create configmap loadtest-profiles --from-file=loadtest/profiles/
kubectl -n loadtest-sandbox create configmap loadtest-scenarios --from-file=loadtest/scenarios/
kubectl -n loadtest-sandbox apply -f loadtest/k8s/batch-job.yaml
```

Retrieve the final JSON summary after Job completion via `kubectl -n loadtest-sandbox logs job/loadtest-batch-run`.

---

## 6. Extension Seams (Phase 2–4)

- **`EngineAdapter` (`loadtest/interfaces.py`):** Plug external high-RPS engines (`fortio`, `k6`) or Kafka (`franz-go`) behind the same config and reporting flow.

- **`AuthProvider` (`loadtest/interfaces.py`):** Plug runtime-injected session pools or staging OIDC providers for `signIn: shared` services (`proj-pn`, `proj-health`).

- **`TelemetryAdapter` (`loadtest/interfaces.py`):** Plug lightweight on-demand cgroup v2, K8s Metrics API, or Kafka JMX `:7071/metrics` samplers into every 1-second window.

- **`FaultDriver` (`loadtest/interfaces.py`):** Plug K8s API pod eviction or chaos drivers alongside `CommandFaultDriver`.
