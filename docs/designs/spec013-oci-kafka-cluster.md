# Spec 013: OCI Replicated Kafka Log Ingestion Cluster

- **Author:** nacfson
- **Date:** 2026-11-17
- **Status:** Implemented (PR #182 merged with Constitution v2.5.0; followed by Podman 4.9.3 Quadlet compatibility fixes, `T087` `ops-relay` wiring, and Bastion SSH port forwarding Amendment `v3.1.0`; extended by [Spec 014](./spec014-observability-and-ai-proxy.md))

---

## Overview

Spec 013 builds the receiving side of the GKE `Fluent Bit` Kafka output established in [Spec 012](./spec012-gke-platform-migration.md): an Apache Kafka `4.3.2` KRaft cluster (`docker.io/apache/kafka:4.3.2`) running across Oracle Cloud Always Free capacity (`2 × VM.Standard.A1.Flex` 1 OCPU / 6 GB ARM64 + `2 × VM.Standard.E2.1.Micro` 1/8 OCPU / 1 GB x86_64) in `ap-seoul-1` at `$0` OCI compute cost.

Key architectural components:
- **3-Broker / 3-Controller KRaft Quorum:** `A1-1` (`10.200.0.11`, FD-1) and `A1-2` (`10.200.0.12`, FD-2) run broker + controller voter; `Micro-1` (`10.200.0.13`, FD-3) runs broker-only; `Micro-2` (`10.200.0.14`, FD-3) runs controller-voter-only. Loss of any single VM (or FD-3 containing both Micro VMs) keeps 2 brokers and 2/3 voters online.
- **WireGuard Key-Slot Tunnel (`wg-slot-agent`):** A zero-dependency Go stdlib `DaemonSet` in `oci-link` claims pre-generated key slots (`10.201.0.0/28`, pool `0..3`) via Kubernetes `Lease` optimistic concurrency and source-NATs GKE pod traffic over `wg0` to `10.200.0.11..13:9092` (with a documented `hostNetwork` route fallback if Dataplane V2 SNAT fails Spike S1).
- **Mutual TLS & Git-Declared ACLs:** `ClusterIssuer/kafka-mtls-ca` in `cert-manager` issues 90-day certificates (renewed at day 60). In-cluster clients use cert-manager `Certificate`s; VMs generate keys locally and the external control-center Ansible runner (`nacfson-control-center`) submits CSRs as `CertificateRequest`s in `oci-link` (`cc-kafka-runner`). KRaft `StandardAuthorizer` enforces deny-by-default ACLs rendered from `infra/kafka/cluster.yaml`.
- **Layered Health Telemetry & Alert Relay:** Each OCI VM runs `ops-agent` (`fluent/fluent-bit:4.2.8` + systemd samplers + localhost JMX exporter `1.7.0` on `127.0.0.1:7071`) publishing to `ops.platform.events` and `ops.platform.metrics`. GKE `ops-relay` (`services/error-pipeline/cmd/ops-relay`) consumes both topics, watches `oci-link` Events/Leases, alerts Discord `#kafka` via `vault-notify-proxy` (one message per state transition), and provides an exec-only `ops-relay status` Unix-socket CLI.
- **Portability & Automated Operations:** `infra/kafka/cluster.yaml` renders to Ansible vars, Podman Compose rehearsal (`tests/kafka/rehearsal/`), and schema-validated Strimzi `1.3.1` YAML so Kafka can move into GKE later without changing producer/consumer identities.

---

## The Problem

1. **No Receiving Cluster for GKE Logs:** [Spec 012](./spec012-gke-platform-migration.md) removed VictoriaLogs from GKE and configured `Fluent Bit` `[OUTPUT] kafka` (`acks=-1`, `10.200.0.11..13:9092`, 256 MiB/node disk buffer), but no brokers, topics, or cross-cloud transport existed.
2. **Dynamic GKE Nodes vs. Static OCI WireGuard Peers:** GKE Spot replacement and node upgrades rotate node IPs and instances; OCI VMs cannot require manual peer edits on every node churn event, and third-party SaaS VPNs (Tailscale/Headscale) introduce external control-plane dependencies or SPOFs.
3. **Heterogeneous Always Free Hardware Constraints:** Combining `1 GB` Micro VMs (1/8 OCPU) with `6 GB` ARM64 A1 VMs (shared with [Spec 014](./spec014-observability-and-ai-proxy.md) workloads) requires strict memory/CPU cgroup protection, binary storage caps inside the 200 GB Always Free limit, and zero resident container daemon overhead.
4. **Silent Degradation & Certificate Expiry:** A 90-day client/broker cert expiry or silent `1 GB` Micro VM failure would halt writes if renewal depended on manual runs or if health checks relied solely on periodic polling.

---

## Goals

- Deliver 3-replica durable ingestion for `logs.proj.valid` and `logs.proj.quarantine` (`replication_factor: 3`, `min_insync_replicas: 2`, zstd compression) so losing any single VM loses zero acknowledged records and pauses writes for `<= 30 s` (`SC-001`, `SC-002`, `SC-003`).
- Maintain zero public TCP exposure on OCI (only UDP `51820` public; SSH strictly via OCI Bastion SSH port forwarding; JMX exporter bound to `127.0.0.1:7071`; `SC-005`) and `$0` monthly OCI compute cost guarded by a `$1` tenancy budget alert (`FR-026`, `SC-006`).
- Guarantee automatic GKE node WireGuard slot acquisition and dead-node slot reclamation within 5 minutes (`SC-009`), mutual TLS + least-privilege ACL enforcement (`SC-010`), and single-source-of-truth declarations validated offline against Strimzi `1.3.1` schemas (`SC-008`, `SC-012`).
- Provide continuous event + metric health observability (`ops.platform.events`, `ops.platform.metrics`, `ops-relay status`, trend warnings) alerting within 10 minutes (`SC-011`, `SC-013`, `SC-014`).
- Automate merged config rollouts (`site.yml`, `serial: 1` with ISR wait) and daily 60-day cert renewals (`renew-certs.yml`) via `nacfson-control-center` (`SC-015`), and prove single-VM rebuilds (`rebuild-node.yml`, `replace-controller.yml`) under 60 minutes (`SC-004`).

---

## Non-Goals

- **Log Stream Processing, Storage & UI (`Spec 014`):** Flink, Vector/Loki/Grafana, and `error-detector` belong to [Spec 014](./spec014-observability-and-ai-proxy.md), though Spec 013 reserves `A1-1`/`A1-2` memory and disk budgets (`R12`, `R16`) and shared `franz-go` client primitives.
- **Reusing `vps-k3s` In Place:** `vps-k3s` MUST be deleted after [Spec 012](./spec012-gke-platform-migration.md) Gate 4 cutover and recreated cleanly in Terraform as `A1-1` (`FR-027`, narrowing Spec 012 `FR-011`).
- **Automated Terraform Apply:** Terraform stays strictly operator-run from a reviewed saved plan (`CONSTITUTION.md` Clarification `2.4.1`).
- **Third-Party SaaS VPN or Public Management UIs:** Tailscale, Headscale, GCP Cloud VPN, and public `ops-relay` HTTP routes are excluded.

---

## Key Decisions & Clarifications

### Clarifications (Sessions 2026-11-17 & 2026-11-18)
- **Compute Layout & Shared A1 VMs:** Use the full OCI Always Free allowance (`2 × A1` 1 OCPU / 6 GB + `2 × E2.1.Micro` 1/8 OCPU / 1 GB). Both A1s + Micro-1 run brokers; both A1s + Micro-2 run controller voters. Separate "OCI VM 4" is eliminated; [Spec 014](./spec014-observability-and-ai-proxy.md) shares `A1-1` and `A1-2` under cgroup limits protecting Kafka (`FR-021`).
- **In-Place Ansible vs. VM Rebuild:** Terraform creates VMs once; `nacfson-control-center` runs Ansible one VM at a time (`serial: 1`) waiting for zero under-replicated partitions between hosts (`R22`).
- **Fixed WireGuard Slots:** Pre-generate a pool of key slots (`0..3` in `10.201.0.0/28`), register public keys on brokers via Git, and claim/release via K8s `Lease`s in `oci-link`.
- **Delete & Recreate `vps-k3s` (`FR-027`):** On this PAYG-backed tenancy, `vps-k3s` is deleted at Gate 4 and recreated fresh in Terraform as `A1-1` rather than imported in place.
- **7-Day / Size-Cap Retention:** Kafka is a bounded buffer (7 days or `retention_bytes` backstop sized to `Micro-1` leaving >= 20% disk free), not long-term archive.
- **Portability (`FR-025`):** `infra/kafka/cluster.yaml` is location-neutral and validated against Strimzi `1.3.1` schemas so moving Kafka into GKE requires changing only bootstrap addresses and deleting the OCI/WireGuard layer.
- **Automated Runner & CSR Flow (`2026-11-18`):** `nacfson-control-center` runs allowlisted playbooks on `main` merge (`infra/kafka/` or `infra/oci/ansible/`) and daily cert renewals (`renew-certs.yml`), submitting VM CSRs to `oci-link` as `cc-kafka-runner` so renewal runs unattended.

### Named Research Decisions (`R1`–`R23`) & Post-Merge Fixes
- **`R1`–`R5` (Platform, OS & Bastion Network):** `apache/kafka:4.3.2` (`sha256:852a0d49fc4e656b022e7f23785411802c9a088c78a7c5e39f33969de9c227a7`) under daemonless Podman Quadlets (`R2`) on Ubuntu 24.04 Minimal (`R3`, 1 GB swap + `vm.swappiness=1` on micros) in `ap-seoul-1` across FD-1/FD-2/FD-3 (`R4`; idle reclamation risk accepted). Three brokers get reserved public IPs; `Micro-2` gets an ephemeral public IP; VCN `10.200.0.0/16` (`10.200.0.0/24`) allows only UDP `51820` publicly and TCP `22`/`9092`–`9093` intra-subnet (`R5`). Because OCI Bastion Managed SSH is unsupported on Ampere A1 Ubuntu, SSH uses OCI Bastion **SSH port forwarding sessions** (`:22`) with `ansible.posix.authorized_key` (`exclusive: true`) convergence (`Constitution Amendment 3.1.0`).
- **`R6`–`R8` (WireGuard Slots & mTLS CA):** `wg-slot-agent` (Go `1.22` stdlib) + `wg-slot-keygen` Job (`R7`); `ClusterIssuer/kafka-mtls-ca` (90d certs, 60d renewal, `ssl.principal.mapping.rules` CN → `User:<CN>`, `R8`); Spike S1 (`hostNetwork` fallback documented if Dataplane V2 bypasses POSTROUTING SNAT, `R6`).
- **`R9`–`R11` (ACLs, Declarations & KIP-853 Dynamic Quorum):** KRaft `StandardAuthorizer` deny-by-default (`R9`); 3-target renderer (`ansible`, `compose`, `strimzi`) + 8 CI checks (`R10`); KIP-853 dynamic quorum using `--initial-controllers` / `--no-initial-controllers` and `replace-controller.yml` `remove-controller`/`add-controller` (`R11`).
- **`R12` (Storage, Retention & Spec 014 Handoff — Explicitly Referenced by Constitution & Spec 014):** All 4 VMs use 50 GB boot volumes (200 GB total Always Free allowance). Per-broker Kafka budget is **20 GiB** across the initial 4 topics (`logs.proj.valid`: 3 partitions × 5 GiB = 15 GiB; `logs.proj.quarantine`: 3 × 1 GiB = 3 GiB; `ops.platform.events`: 1 × 256 MiB; `ops.platform.metrics`: 1 × 256 MiB; plus 8 × 128 MiB segment overshoot = **19.5 GiB** worst case, leaving >= 20% / 10 GiB disk free and **~14 GiB** per A1 VM handed off to [Spec 014](./spec014-observability-and-ai-proxy.md)). At a 5:1 zstd ratio, 15 GiB retains 7 days up to ~10.7 GiB/day raw logs. (Later extended by Spec 014 to `19.672 GiB <= 20.0 GiB` after pinning `__consumer_offsets` to 3 × 16 MiB × 2 and adding `alerts.errors`.)
- **`R13`–`R18` (Ops Agent, JMX Metrics, Rehearsal, Budgets & Relay):** `fluent/fluent-bit:4.2.8` (`sha256:6806769c10acf11b41d14083b3101a24433b4ca113a1ab7a6b1a1b7cad86a7e8`) tailing systemd + `/var/lib/ops-agent/samples/*.jsonl` (`R13`); JMX exporter `1.7.0` on `127.0.0.1:7071` (`R14`); `scripts/ops/kafka-rehearsal.sh` (`R15`); per-VM memory/CPU cgroup budgets (`R16`: `kafka.service` `MemoryMin=MemoryMax`, `OOMScoreAdjust=-900`, `CPUWeight=1000`, reserving `2.5 GB` on `A1-1` and `3 GB` on `A1-2` for Spec 014 with `OOMScoreAdjust>=500`, `CPUWeight=100`, while GKE `platformReservations` grew from `1900m/4712Mi` to `1940m/4872Mi`, shrinking the $1/3$ project slice to `310m/762Mi` inside the Interim Memory Limit Freeze); `error-pipeline` upgraded to Go `1.26` for `franz-go v1.22.2` (`R17`); `$1/mo` `oci_budget_budget` (`R18`).
- **`R19` (Platform Transport & Runner Governance Exceptions — Canonical Home Migrated from [`CONSTITUTION.md`](../governance/CONSTITUTION.md)):**
  1. `oci-link/DaemonSet/wg-slot-agent` permitted `hostNetwork: true`, single added capability `NET_ADMIN`, and read-only `hostPath: /var/lib/fluent-bit-state` (rejected on all other workloads/namespaces by `platform-preflight.py`).
  2. WireGuard slot private keys permitted in `Secret/oci-link/wg-slot-keys` (created in-cluster by `Job/wg-slot-keygen`, never in Git or `proj-*`). VM Kafka TLS private keys are generated on each VM and never leave it (only CSRs reach the cluster).
  3. Kafka client keys (`fluent-bit-gke`, `ops-relay`) permitted as cert-manager Secrets in `observability` (exact CN, `ClusterIssuer/kafka-mtls-ca`, no DNS SANs, `isCA` unset, `client auth` only), and Kafka CA key in `cert-manager`.
  4. Spike S1 `hostNetwork: true` fallback permitted on `observability/{fluent-bit,ops-relay}` only if Dataplane V2 bypasses POSTROUTING SNAT.
  5. **Automated Ansible Path & Bastion SSH Port-Forwarding Scope:** `nacfson-control-center` runs allowlisted `infra/oci/ansible/` playbooks (`serial: 1`, refusing degraded clusters first) as `cc-kafka-runner` (GKE) and `kafka-runner` (OCI) after `main` merges passing required checks or operator passkey step-up (`rolling-change`, `rebuild-node`, `replace-controller`), plus daily cert renewal. Because OCI Managed SSH is unsupported on Ampere A1 Ubuntu, `kafka-runner` OCI IAM grants `use bastion` and `manage bastion-session` scoped strictly to `target.bastion.ocid` on the single Kafka Bastion (no `username` condition) plus read-only compute/VCN metadata (`zero` `manage`/`use` on compute, network, or volume resources; Terraform stays operator-run from reviewed saved plans). Launch-time SSH keys use `metadata.ssh_authorized_keys` (`lifecycle.ignore_changes`) and day-2 keys converge via `ansible.posix.authorized_key` (`exclusive: true`).
  6. `cc-kafka-runner` permitted to create `CertificateRequest`s and `Event`s in `oci-link` (keys retained on `nacfson-control-center` only), bounded by `ValidatingAdmissionPolicy` to `ClusterIssuer/kafka-mtls-ca`, `isCA` unset, `<= 2160h` duration, and `digital signature`/`client auth`/`server auth` usages (a leaked runner credential is modeled as compromise of all 4 Kafka VMs and Kafka CA certificates).
  *(Plus `manual-change-policy.yaml` allowances for `wg-slot-agent`, `wg-slot-keygen`, and `cc-kafka-runner`, and `platform-preflight.py` `oci-link` admission rules.)*
- **`R20`–`R23` (Cross-Spec Handoffs, GCS State, Runner & Partitioning):** Spec 012 `FR-011` narrowed to delete+recreate; OCI Terraform state stored in Spec 015 GCS bucket `nacfson-pipeline-tfstate` prefix `oci` (`R21`); `nacfson-control-center` runner contract (`R22`); Fluent Bit leaves message key unset across 3 partitions for even broker load distribution (`R23`).
- **Live Quadlet & Bring-Up Fixes (Post-PR #182, Commits `97a79f0` & `cc7089d`):**
  - *Podman 4.9.3 Quadlet compatibility (`97a79f0`):* Replaced unsupported `GroupAdd=` directive with `PodmanArgs=--group-add=` in `ops-agent.container.j2`, and quoted `KAFKA_HEAP_OPTS` / `KAFKA_LOG4J_OPTS` in `kafka.container.j2` (verified by `tests/infra/test_oci_quadlet_and_wg_exchange.py`).
  - *`T087` `ops-relay` GKE wiring & Ansible fixes (`cc7089d`):* Wired `clusters/gke/observability/ops-relay.yaml` into `kustomization.yaml`, added `kafka:observability:ops-relay` grant in `notify-proxy.yaml` and ingress rule in `notify-proxy-policy`, pre-pulled `ops_agent_image` outside its `MemoryMax` cgroup in `roles/ops_agent/tasks/main.yml`, and reset `KAFKA_OPTS=` on VM-side Kafka CLI commands so JMX exporter does not bind `:7071`.

---

## Technical Plan (Architecture)

### 1. Data Model & Kafka Declarations (`infra/kafka/cluster.yaml`, `contracts/kafka-declarations.md`)

- **Entities (`data-model.md`):**
  - `Kafka Node VM`: `a1-1` (`1`, `[broker, controller]`, `10.200.0.11`, `FD-1`), `a1-2` (`2`, `[broker, controller]`, `10.200.0.12`, `FD-2`), `micro-1` (`3`, `[broker]`, `10.200.0.13`, `FD-3`), `micro-2` (`4`, `[controller]`, `10.200.0.14`, `FD-3`).
  - `Topic Declaration`: `logs.proj.valid` (3p, RF=3, minISR=2, 7d, 5 GiB/p, `CreateTime`), `logs.proj.quarantine` (3p, RF=3, minISR=2, 7d, 1 GiB/p, `CreateTime`), `ops.platform.events` (1p, RF=3, minISR=1, 30d, 256 MiB/p, `LogAppendTime`), `ops.platform.metrics` (1p, RF=3, minISR=1, 7d, 256 MiB/p, `LogAppendTime`). All use `segment_bytes: 134217728` (`128 MiB`) and `max_message_bytes: 1048588` (above Fluent Bit's 1,000,000-byte librdkafka default cap).
  - `Kafka Client Identity & ACL` (`allow.everyone.if.no.acl.found: false`):
    - `broker-1..3`, `controller-1`, `controller-2`, `controller-4` (`vm:<node>`, `super_user: true`)
    - `fluent-bit-gke` (`cluster:observability/fluent-bit-kafka-client`): `[Write, Describe]` on `logs.proj.valid` & `logs.proj.quarantine`, `[IdempotentWrite]` on `cluster`
    - `ops-agent-{a1-1,a1-2,micro-1,micro-2}` (`vm:<node>`): `[Write, Describe]` on `ops.platform.events` & `ops.platform.metrics`, `[IdempotentWrite]` on `cluster`
    - `ops-relay` (`cluster:observability/ops-relay-kafka-client`): `[Read, Describe]` on `ops.platform.events` & `ops.platform.metrics`, `[Read]` on group `ops-relay`, `[Describe, DescribeConfigs]` on `cluster` & all topics *(extended by [Spec 014](./spec014-observability-and-ai-proxy.md) for `alerts.errors`)*
    - `ops-cli` (`vm:all`): `[Describe, DescribeConfigs]` on `cluster`, all topics, and all groups (no read/write)
- **Three-Target Renderer (`scripts/ci/kafka-declarations.py`):**
  - `render --target ansible` → `infra/oci/ansible/group_vars/all/kafka.generated.yml` (comment-free, deterministic)
  - `render --target compose` → `tests/kafka/rehearsal/compose.generated.yaml` + per-node properties
  - `render --target strimzi` → `build/strimzi/*.yaml` (`Kafka`, `KafkaNodePool` × 2, `KafkaTopic` × 4, `KafkaUser` × N — never applied, validated by `kubeconform` against Strimzi `1.3.1` JSON schemas)
- **8 Offline CI `check` Rules (verified by mutation tests in `tests/infra/test_kafka_declarations.py`):**
  1. Fluent Bit `Brokers` matches `bootstrap.gke`.
  2. Fluent Bit `Topics` matches declared `logs.*` topics.
  3. All topics `replication_factor >= 3`; `logs.*` `min_insync_replicas >= 2`.
  4. Fluent Bit output has `rdkafka.security.protocol ssl`, CA/cert/key paths, and `rdkafka.compression.codec zstd`.
  5. `fluent-bit-gke` has only `Write`/`Describe` on its two topics + `IdempotentWrite`; only `broker-*`/`controller-*` are super users.
  6. Exactly 3 brokers and 3 controllers, unique IDs and `10.200.0.0/24` addresses, controllers have `initial_directory_id`.
  7. Sum of `(retention_bytes × partitions) + (segment_bytes × partitions)` <= 20 GiB per broker.
  8. Strimzi render passes `kubeconform`.

### 2. WireGuard Slot Agent Contract (`wg-slot-agent.md`)

- **Objects in `Namespace/oci-link`:** `ConfigMap/wg-slot-pool` (`slots: 0,1,2,3`, kustomize `configMapGenerator`), `Job/wg-slot-keygen` (`kustomize.toolkit.fluxcd.io/force: enabled`, generates `Secret/wg-slot-keys` and `ConfigMap/wg-slot-public` without overwriting active keys or deleting held slots), `ConfigMap/wg-peers` (`name`, `publicKey`, `endpoint: <ip>:51820`, `address`), `Lease/wg-slot-<n>` (`90s` duration, `30s` renewal, metric annotations), `DaemonSet/wg-slot-agent` (`10m / 32Mi`, `hostNetwork: true`, `NET_ADMIN`, RO `hostPath: /var/lib/fluent-bit-state`), and `Event`s (`NoFreeSlot`, `TunnelStale`, `TunnelRecovered`).
- **Node Lifecycle:** Claims lowest available slot via Lease `resourceVersion` optimistic concurrency (or reclaims expired/gone-node Lease); configures `wg0` (`10.201.0.<n+1>/32`, `PersistentKeepalive 25`), routes `10.200.0.11..13/32 dev wg0`, and nftables `oci_link` (`oifname "wg0" snat to 10.201.0.<n+1>`); writes `fluent-bit-buffer-bytes` and `handshake-age-seconds` annotations every 30s; emits `TunnelStale` if all peers exceed 180s handshake age; cleans up `wg0`, `oci_link`, and Lease holder on `SIGTERM`.
- **Spike S1 Fallback:** If Dataplane V2 eBPF bypasses POSTROUTING SNAT, switch `fluent-bit` and `ops-relay` to `hostNetwork: true` and replace SNAT with `ip route replace 10.200.0.0/24 dev wg0 src 10.201.0.<n+1>`.

### 3. Ops Events, Metrics & Relay Contract (`ops-events-and-metrics.md` / `CONTRACT_OPS_EVENTS.md` & `ops-relay.md`)

- **`ops.platform.events` (schema `1`, key = `subject`, `LogAppendTime`):** Required fields `{schema, kind, state, subject, vm, observed_by, source}` (+ optional `detail` <= 1 KiB). Kinds & clearing pairs: `broker.fenced`/`broker.unfenced`, `partition.isr_shrink`/`partition.isr_expand`, `unit.failed`/`unit.active` (`kafka.service`, `wg-quick@wg0.service`), `disk.low`/`disk.ok` (`< 20%` free on `/var/lib/kafka`), `cert.expiring`/`cert.renewed` (`< 14d` left), and `agent.heartbeat` (`ok`, every 60s). Tested strictly against real captured `apache/kafka:4.3.2` logs (`tests/fixtures/kafka-logs/4.3.2/`).
- **`ops.platform.metrics` (schema `1`, key = `source`, 30s interval):** JMX metrics (`kafka.brokers.{active,fenced}`, `kafka.controller.active`, `kafka.partitions.{under_replicated,under_min_isr,offline}`, `kafka.produce.latency_p99`, `kafka.bytes_{in,out}`, `kafka.heap.used`, `kafka.gc.time`), OS metrics (`os.mem.available`, `os.disk.free_ratio`, `os.cpu.steal`), and `cert.days_left.min`, merged in `ops-relay` with GKE Lease annotations (`fluentbit.buffer.bytes`, `wireguard.handshake_age`).
- **`ops-relay` (`observability`, `10m / 64Mi`):** Single replica; rebuilds memory state on start from 24h events + 6h metrics before reporting Ready; fires one Discord message via `vault-notify-proxy` per `OK`/`DOWN`/`WARN` transition (prefixing `(delayed, event at HH:MM UTC)` after restart); triggers `vm/<vm>` DOWN after 180s heartbeat silence (distinguishing `broker down` vs. `agent silent, broker healthy`, suppressed during 180s startup or `cluster/unreachable`); fires `cluster/unreachable` after 60s Kafka loss; triggers `disk/<vm>` WARN when 6h trend projects `< 20%` free within 72h and `gke/<node>/buffer` WARN above 50% of 256 MiB; exposes `ops-relay status [--json]` exclusively over `/run/ops-relay/status.sock` (`kubectl exec`).

### 4. Automated Ansible Runner Contract (`ansible-runner.md`)

- **Actions in `nacfson-control-center`:** `kafka.site` (`site.yml`, merge watcher or operator), `kafka.renew-certs` (`renew-certs.yml`, daily >60d or operator `force_renew`/`limit`), `kafka.rolling-change` (`rolling-change.yml`, operator `patch|reboot`), `kafka.rebuild-node` (`rebuild-node.yml`, operator `limit`), `kafka.replace-controller` (`replace-controller.yml`, operator `limit`), `kafka.pause`/`kafka.resume` (operator passkey step-up).
- **Triggers & Safety:** Merge watcher polls public GitHub API for `main` every 5m (`infra/kafka/` or `infra/oci/ansible/` changed, checks passed, differs from `/etc/nacfson/applied-commit`); single global lock; `preflight.yml` runs first and emits `DeployBlocked` if degraded; `serial: 1` + `any_errors_fatal: true` + full-replication wait between VMs; stamps `/etc/nacfson/applied-commit` last on each VM.
- **Result Events & Permissions:** Runner (`cc-kafka-runner`) posts `DeployOK`/`DeployFailed`/`DeployBlocked` `Event`s in `oci-link` (`involvedObject.namespace: oci-link`); OCI user `kafka-runner` holds `use bastion` + `manage bastion-session` scoped solely to `target.bastion.ocid` plus read-only compute/VCN metadata (`Amendment 3.1.0`), storing keys on the control center (`/var/lib/nacfson-cc/credentials/kafka-runner/`, 90-day rotation).

---

## Alternatives Considered

- **2 Brokers on Micro VMs (`Clarify`):** *Pros:* Leaves one A1 dedicated to Flink. *Cons:* Puts 2/3 replicas (`min_insync_replicas: 2`) on 1/8-OCPU 1 GB VMs. *Rejected.*
- **Tailscale / Headscale / Managed VPN (`Clarify`, `R6`):** *Pros:* Managed node discovery without key slots. *Cons:* Third-party SaaS dependency, single coordination SPOF, or ongoing cost. *Rejected.*
- **K3s + Strimzi Operator on OCI VMs (`Clarify`, `R2`) or Docker (`R2`):** *Pros:* Native Kubernetes Kafka operator. *Cons:* K3s + Strimzi exceeds 1 GB Micro RAM; Docker daemon wastes 50–100 MB per Micro VM. *Rejected* in favor of daemonless Podman Quadlets (`kafka.container`, `ops-agent.container`).
- **Oracle Linux 9 / Kafka `4.4.0` / `kafka-native` (`R1`, `R3`):** *Pros:* Native binary or newer Kafka. *Cons:* Strimzi `1.3.1` stops at `4.3.2` (breaking `FR-025` schema checks); `kafka-native` is non-production; OL9 is heavier than Ubuntu 24.04 Minimal. *Rejected.*
- **OCI Bastion Managed SSH or Public TCP `22` (`R5`):** *Pros:* Direct Ansible SSH. *Cons:* Public TCP `22` weakens `SC-005`; Managed SSH is unsupported on Ampere A1 Ubuntu. *Rejected* in favor of OCI Bastion SSH port forwarding.
- **GitHub Actions / GKE Job / `ansible-pull` Runner (`R22`):** *Pros:* No external control-center trigger needed. *Cons:* Exposes OCI credentials in public CI or inside GKE, or violates `FR-013` self-applying VM prohibition. *Rejected.*
- **Partitioning Logs by Pod Key (`R23`):** *Pros:* Strict global per-pod order across partitions. *Cons:* Chatty pods create hot partitions on Micro-1; [Spec 014](./spec014-observability-and-ai-proxy.md) log store indexes and sorts by `_time`. *Rejected.*

---

## Non-Functional Requirements

### Security & Governance
- **Constitution Amendments `2.5.0` & `3.1.0`:** Ratifies `oci-link/wg-slot-agent`, cluster-generated WireGuard/Kafka secrets, `cc-kafka-runner` (`CertificateRequest`s/`Event`s in `oci-link` + automated `nacfson-control-center` Ansible runner), and Bastion SSH port forwarding IAM scoping (`target.bastion.ocid` + `ansible.posix.authorized_key` convergence).
- **Network & Crypto:** Mutual TLS (`kafka-mtls-ca`) on `:9092` and `:9093`; zero plaintext Kafka listeners; `nftables` drops everything on `wg0` except `:9092` to the broker VCN IP; no TCP ports open to the internet.

### Resource, Memory & Storage Budgets (`R12`, `R16`)
- **OCI Per-VM Memory (`MemoryMin=MemoryMax`, `OOMScoreAdjust=-900`, `CPUWeight=1000` on Kafka):**
  - `A1-1` (`6 GB`): OS ~0.5 GB, Kafka `1 GB` heap / `1.6 GB` `MemoryMax`, `ops-agent` `64 MB`, Spec 014 reserved `2.5 GB`, ~`1.3 GB` headroom.
  - `A1-2` (`6 GB`): OS ~0.5 GB, Kafka `1 GB` heap / `1.6 GB` `MemoryMax`, `ops-agent` `64 MB`, Spec 014 reserved `3.0 GB` (OOM >= 500, CPUWeight 100), ~`0.8 GB` headroom.
  - `Micro-1` (`1 GB` + `1 GB` swap): OS ~0.2 GB, Kafka `384 MB` heap / `680 MB` `MemoryMax`, `ops-agent` `48 MB`, ~`70 MB` headroom.
  - `Micro-2` (`1 GB` + `1 GB` swap): OS ~0.2 GB, Kafka `256 MB` heap / `480 MB` `MemoryMax`, `ops-agent` `48 MB`, ~`270 MB` headroom.
- **OCI Disk (`200 GB` total):** 4 × 50 GB boot volumes; Kafka <= `20 GiB` per broker (`19.5 GiB` initial worst case; `19.672 GiB` post-[Spec 014](./spec014-observability-and-ai-proxy.md)), leaving >= `10 GiB` (20%) free + `~14 GiB` on `A1-1`/`A1-2` for Spec 014.
- **GKE Reservations:** `ops-relay` `10m / 64Mi`, `wg-slot-agent` `10m / 32Mi` per node, `wg-slot-keygen` `10m / 32Mi` (total platform reservation `1940m / 4872 MiB`, preserving `310m / 762 MiB` $1/3$ project slice inside the Interim Memory Limit Freeze).

### Rollout & Rollback
- **Rollout:** Offline checks (Scenario 1) → Podman Compose rehearsal Scenarios 2–5 (capturing real `4.3.2` logs/quorum fixtures) → Gate 4 Spike S1 (Scenario 0) → delete `vps-k3s`, `terraform apply`, `kafka.site`, Flux `oci-link` + `observability` → live Scenarios 6–12.
- **Rollback / Recovery:** `site.yml` stops on the first failing VM leaving remaining replicas healthy; single broker/controller failures recover via `rebuild-node.yml` and `replace-controller.yml` (`remove-controller`/`add-controller`); moving Kafka into GKE later removes `infra/oci/`, `clusters/gke/oci-link/`, and updates only bootstrap endpoints.

---

## Implementation & Verification Reference

- **Declarations & Governance:** [`infra/kafka/cluster.yaml`](../../infra/kafka/cluster.yaml), [`infra/kafka/jmx-exporter.yaml`](../../infra/kafka/jmx-exporter.yaml), [`infra/kafka/log4j2.yaml`](../../infra/kafka/log4j2.yaml), [`CONSTITUTION.md`](../governance/CONSTITUTION.md), [`contracts/CONTRACT_OPS_EVENTS.md`](../../contracts/CONTRACT_OPS_EVENTS.md), [`deploy/platform/governance/manual-change-policy.yaml`](../../deploy/platform/governance/manual-change-policy.yaml)
- **OCI Terraform & Ansible:** [`infra/oci/terraform/`](../../infra/oci/terraform/compute.tf), [`infra/oci/ansible/site.yml`](../../infra/oci/ansible/site.yml), [`infra/oci/ansible/rolling-change.yml`](../../infra/oci/ansible/rolling-change.yml), [`infra/oci/ansible/rebuild-node.yml`](../../infra/oci/ansible/rebuild-node.yml), [`infra/oci/ansible/replace-controller.yml`](../../infra/oci/ansible/replace-controller.yml), [`infra/oci/ansible/renew-certs.yml`](../../infra/oci/ansible/renew-certs.yml), [`infra/oci/ansible/preflight.yml`](../../infra/oci/ansible/preflight.yml), [`infra/oci/ansible/roles/kafka/templates/kafka.container.j2`](../../infra/oci/ansible/roles/kafka/templates/kafka.container.j2), [`infra/oci/ansible/roles/ops_agent/templates/ops-agent.container.j2`](../../infra/oci/ansible/roles/ops_agent/templates/ops-agent.container.j2), [`infra/oci/ansible/roles/ops_agent/files/ops_events.lua`](../../infra/oci/ansible/roles/ops_agent/files/ops_events.lua)
- **Go Services & GKE Manifests:** [`services/wg-slot-agent/`](../../services/wg-slot-agent/cmd/wg-slot-agent/main.go), [`services/error-pipeline/cmd/ops-relay/main.go`](../../services/error-pipeline/cmd/ops-relay/main.go), [`services/error-pipeline/internal/opsrelay/`](../../services/error-pipeline/internal/opsrelay/state.go), [`clusters/gke/oci-link/`](../../clusters/gke/oci-link/kustomization.yaml), [`clusters/gke/cert-manager/kafka-mtls-ca.yaml`](../../clusters/gke/cert-manager/kafka-mtls-ca.yaml), [`clusters/gke/observability/ops-relay.yaml`](../../clusters/gke/observability/ops-relay.yaml), [`clusters/gke/observability/fluent-bit-kafka-tls.yaml`](../../clusters/gke/observability/fluent-bit-kafka-tls.yaml)
- **Scripts, Tests & Runbook:** [`scripts/ci/kafka-declarations.py`](../../scripts/ci/kafka-declarations.py), [`scripts/ci/platform-preflight.py`](../../scripts/ci/platform-preflight.py), [`scripts/ops/kafka-rehearsal.sh`](../../scripts/ops/kafka-rehearsal.sh), [`tests/infra/test_kafka_declarations.py`](../../tests/infra/test_kafka_declarations.py), [`tests/infra/test_oci_quadlet_and_wg_exchange.py`](../../tests/infra/test_oci_quadlet_and_wg_exchange.py), [`tests/kafka/harness.py`](../../tests/kafka/harness.py), [`tests/kafka/test_story1.py`](../../tests/kafka/test_story1.py), [`tests/kafka/test_story2.py`](../../tests/kafka/test_story2.py), [`tests/kafka/test_story3.py`](../../tests/kafka/test_story3.py), [`tests/kafka/test_alerts.py`](../../tests/kafka/test_alerts.py), [`tests/kafka/test_security.py`](../../tests/kafka/test_security.py), [`tests/kafka/test_ops_events_lua.py`](../../tests/kafka/test_ops_events_lua.py), [`docs/runbooks/oci-kafka.md`](../runbooks/oci-kafka.md)

---

*Consolidated from legacy Spec-Kit `specs/013-oci-kafka-cluster/` into EGM format.*
