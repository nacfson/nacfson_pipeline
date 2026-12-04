# Spec 011: Project Log Contract v3 and Enforcement

- **Author:** nacfson
- **Date:** 2026-11-04
- **Status:** Implemented (All 5 hosted project containers `done` in [`../../contracts/CONTRACT_LOG_SCHEMA.md`](../../contracts/CONTRACT_LOG_SCHEMA.md) §6; on `gke`, Fluent Bit keeps the exact same `log_contract.lua` v3 contract and routes `logs.proj.valid` / `logs.proj.quarantine` over WireGuard mTLS to OCI Kafka per [Spec 013](./spec013-oci-kafka-cluster.md) & [Spec 014](./spec014-observability-and-ai-proxy.md), while `local-k3s` retains VictoriaLogs tenants `0:0` / `0:1`)

---

## Overview

Spec 011 establishes **Log Contract v3** and its end-to-end enforcement pipeline for all hosted project namespaces (`proj-*`, covering `proj-pn` backend/frontend, `proj-health` backend/frontend, and `proj-blog` web). Following the CNCF / OpenTelemetry Logs Data Model, responsibility is split cleanly:

- **Project-Owned Line Schema:** Hosted containers print flat, dotted OpenTelemetry JSON lines to `stdout`/`stderr` (`time`, `level`, `msg`, `service.name`, `service.version`, `exception.*`, `trace_id`, `http.*`, `url.path`, `event.name`), with `service.version` baked in at build time (`vX.Y.Z` for releases, `v0.0.0-<short commit>` for untagged builds). Only runtime crashes (Go, Python, JVM) and native nginx error logs are permitted as non-JSON lines.
- **Platform-Owned Collector Pipeline (`Fluent Bit 4.2.8`):** Joins containerd `P…F` split lines (>16 KB), groups multi-line crashes, parses JSON into searchable fields, strips project-supplied reserved keys (`k8s.*`, `log.iostream`, `observed_time`, `_*`) **before** injecting trusted platform metadata, selects `_time` (program `time` within ±5 min of `observed_time`, else `observed_time`), redacts secrets permanently (`[REDACTED:<kind>]`), truncates oversized `exception.stacktrace` / crash payloads to 8 KiB (`…[truncated N bytes]`), and routes non-conforming lines from `v3/*` containers to a separate **quarantine** store (`VictoriaLogs` tenant `0:1` on `local-k3s`; `logs.proj.quarantine` on `gke`) instead of dropping them.
- **Automated Enforcement Gates & Runtime Drift Reporting:** Four gates prevent non-conforming workloads or images from reaching a cluster (`check_log_contract` in preflight, `scripts/ci/check-version-labels.py` on PRs, `logcheck` CLI in project CI on every image build, and `update-project-images` pin validation), backed by runtime violation digests, unthrottled `[REDACTED:<kind>]` alerts, and immediate-then-hourly quarantine alerts in `services/error-pipeline`.

---

## The Problem

Contract v2 lacked automated enforcement and broke OpenTelemetry conventions:

1. **Zero Enforcement:** Existing hosted projects (`proj-pn`, `proj-health`, `proj-blog`) still printed plain text or unvalidated formats, and new workloads could be deployed without declaring log formats or version metadata.
2. **Missing Release & Request Traceability:** Lines lacked `service.version` (release tag) and a strict 32-hex `trace_id` propagated via W3C `traceparent`, preventing single-query cross-container request debugging.
3. **Broken Storage & Non-Standard Platform Envelope:** containerd split lines >16 KB into `P`/`F` fragments that Fluent Bit did not join; `log.iostream` (`stdout`/`stderr`) was dropped; JSON was stored unparsed inside an opaque `message` field; and platform fields used custom names (`project`, `pod`, `container`, `pod_uid`, `node`) instead of OpenTelemetry `k8s.*` conventions.
4. **Silent Secret & Drift Risk:** Printed bearer tokens, JWTs, or API keys could persist unredacted, and non-conforming lines lacked isolated quarantine storage and alerting.

---

## Goals

- Standardize all `proj-*` output onto flat dotted OpenTelemetry JSON (`time`, `level`, `msg`, `service.name`, `service.version`, `exception.*`, `trace_id`, `http.*`, `url.path`, `event.name`) while keeping Git as the sole schema registry.
- Enforce trusted platform identity (`k8s.namespace.name`, `k8s.pod.name`, `k8s.container.name`, `k8s.pod.uid`, `k8s.node.name`, `log.iostream`, `observed_time`) by stripping any project-supplied reserved keys before platform injection.
- Join split containerd lines up to 64 KB, group Go/Python/JVM crash traces, cap stack traces at 8 KiB (keeping the top), redact secrets permanently using a single Go/Lua parity rule set (`[REDACTED:<kind>]`), and quarantine unrefinable `v3/*` lines (`0:1` / `logs.proj.quarantine`) with zero dropped records.
- Stay within Fluent Bit's `50m` CPU / `64Mi` memory budget (`100 lines/s` sustained, `1,000 lines/s` for 10s) with zero Kubernetes API access (`automountServiceAccountToken: false`) and only one read-only `hostPath` (`/var/log/pods`).
- Block non-conforming manifests, unverified images, plain `v0.0.0` pins, and version-label mismatches across preflight, PR CI, project build CI (`logcheck`), and image-pin automation.
- Detect runtime drift (`time-rejected`, `dynamic-key`, missing fields, quarantine counts, `[REDACTED:<kind>]` secrets) in `services/error-pipeline` without granting Kubernetes pod RBAC to the detector.

---

## Non-Goals

- Adding an OpenTelemetry Collector pod, a runtime schema-registry service, or a separate dead-letter file/pod.
- Adding `span_id`, a tracing backend, OTLP project export, or a per-line ULID (`log.record.uid`).
- Collecting platform-namespace logs in this pipeline or changing store retention (`30d`, `8 GiB` cap, `10 Gi` PVC on `local-k3s`).
- Vendoring per-project `event.name` body schemas into `nacfson_pipeline` (schemas stay in each project repo).
- Grouping Node.js `Uncaught` stack traces (no hosted project runs Node.js server-side; requires a contract row first).
- Replacing the custom detector with `vmalert` / Alertmanager.

---

## Key Decisions & Clarifications

### Design Clarifications (2026-11-04 & 2026-11-05)

- **OpenTelemetry Identity Split (2026-11-04):** Projects print `service.name` and `service.version`; the platform strips any project-printed `k8s.*`, `log.iostream`, or `observed_time` and derives them from the log path, `NODE_NAME`, and CRI envelope. Platform fields rename from `project`/`pod`/`container`/`pod_uid`/`node` to `k8s.namespace.name`, `k8s.pod.name`, `k8s.container.name`, `k8s.pod.uid`, and `k8s.node.name`.
- **Main Time & JSON Parsing (2026-11-04):** The collector parses JSON into individually searchable fields (`msg` becomes `_msg`) and sets `_time` to the line's `time` if valid and within ±5 min of `observed_time`, else `observed_time` (always keeping `observed_time`). JSON remains the line format (column compression erases the ~10% size difference vs. logfmt).
- **Quarantine Semantics (2026-11-04):** Unrefinable lines (plain text, broken JSON, JSON missing required §2 keys) from `v3/*` containers go to VictoriaLogs tenant `0:1`, stored unrefined (`_msg` = redacted raw text, `k8s.*`, `log.iostream`, `observed_time` as `_time`). Grouped crashes, nginx native error lines, and `pending` (`v2/legacy`) containers stay in `0:0`.
- **Fluent Bit Sole Collector (2026-11-04):** Fluent Bit (`4.2.8`) stays the sole collector; no extra middle-layer product is introduced.
- **Operator Review of Deferred Decisions (2026-11-05 — `D1`, `D6`, `D17`/`D18`, `D19`, `D22`, `Q1`):**

| ID | Decision | Summary & Impact |
| :--- | :--- | :--- |
| **`D1`** | Untagged builds allowed in **all** clusters (`vps-k3s` & `gke` included) | Untagged builds print `v0.0.0-<short commit>` (e.g., `v0.0.0-3f2a9c1`); tagged releases print `vX.Y.Z`. Plain `v0.0.0` (no commit) can never be pinned. Every image build (tagged or untagged) runs `log-contract` (`logcheck`) in CI, and the pin gate checks it by `org.opencontainers.image.revision`. Removed the earlier `log-version-untagged` rule and `local-k3s`-only carve-out (`M2`, `M3` superseded). |
| **`D6`** | `exception.stacktrace` required on `fatal` only, capped at **8 KiB** | Optional on `error`, required on `fatal` and recovered panics. Top kept, bottom cut at last line break inside `8192` bytes with `…[truncated N bytes]` marker (`FR-018c`). `logcheck` flags `stacktrace-too-long`; collector truncates before storage. |
| **`D17`/`D18`** | Collector stays `50m` CPU / `64Mi` RAM | Verified by load test (`100 lines/s` for 5m, `1,000 lines/s` for 10s); stop and ask operator before raising limits. |
| **`D19`** | **Zero K8s pod access for detector; verify versions on PR (`FR-024a`, Gate 1b)** | Detector reads `service.version` directly from log lines (no pod `get`/`list` RBAC, no runtime version-mismatch report). `scripts/ci/check-version-labels.py` compares pod-template `app.kubernetes.io/version` against `org.opencontainers.image.version` via `skopeo inspect` on PRs. |
| **`Q1`** | **Immediate quarantine alert (`FR-025`)** | Because broken `v3/*` releases land in quarantine invisible to normal error alerting, the first quarantined line from a `v3/*` container triggers an immediate alert (redacted line), throttled thereafter to at most 1 alert per container per hour carrying the count. |
| **`D22`** | 7-slice PR delivery sequence | Contract + `logcheck` → Detector dual-read (v2 & v3, pinned before collector PR) → Collector v3 → Manifest + version-label PR gates → Image-pin gate → Violation reporting (`FR-025`) → Per-project migrations (`proj-pn`, `proj-health`, `proj-blog`) → Remove detector v2 read (`FR-028`). |

### Reconciliation with `main` (`R-1`–`R-9`) & Agent Defaults (`D2`–`D21`, `M4`–`M8`)

| ID | Decision / Reconciliation | Rationale |
| :--- | :--- | :--- |
| **`R-1`** | Build `internal/conform` + `cmd/logcheck` inside existing `services/error-pipeline` | Reuses `internal/classify` and `internal/redact` in one Go 1.22 stdlib-only module rather than creating a duplicate `services/logcontract` module (`D14` superseded). |
| **`R-2`** | Contract Markdown is the single source of truth (no `schema/v3.json`) | Verified by Go drift tests (`internal/conform/contract_test.go`, `internal/classify/contract_test.go`) and Python schema sync tests (`tests/observability/test_log_contract_schema.py`). |
| **`R-3`** | Reuse `internal/redact` broader patterns; change marker to `[REDACTED:<kind>]` | Kinds: `bearer`, `jwt`, `google-key`, `sk-key`, `secret-field`. Shared `{input, output}` vectors at `services/error-pipeline/internal/redact/testdata/vectors.json` enforce Go/Lua parity (`D16`). |
| **`R-4`** | Narrow exact-string allowlist in `.gitleaks.toml` | Fake test JWTs end in `.invalidsig`; fake keys use `AIzaFAKE...` / `sk-FAKE...`. |
| **`R-5`–`R-6`** | Split detector dual-read PR before collector PR; deliver `FR-025` inside Spec 011 | Prevents silent alert loss during rollout (`R-5`); delivers violation digest, marker alerts, and quarantine alerts (`R-6`). |
| **`R-7`–`R-9`** | Include `proj-blog` (`blog-web`, 5 containers total); allow `app.kubernetes.io/version` in `image-pin.py`; split §2–§6 and §1 contract updates | Keeps CI green at every PR slice and covers all 5 hosted project containers. |
| **`D10`–`D12`** | `legacy-containers.txt` in ConfigMap; `logs.nacfson.cloud/<container>` pod annotations; `app.kubernetes.io/version` label | Keeps Fluent Bit free of K8s API tokens (`automountServiceAccountToken: false`); puts log declarations directly on pod templates. |
| **`M4`–`M5`** | `time-rejected` violation when `time` remains in main record; `dynamic-key` regex rule | Any key with ≥4 consecutive digits or a 32-char hex segment is flagged uniformly by `logcheck` and the detector. |

---

## Technical Plan (Architecture)

### 1. Printed Log Line v3 Schema (`contracts/CONTRACT_LOG_SCHEMA.md` §2–§5)

Projects write single-line flat dotted JSON (nested equivalents that flatten identically are accepted) to `stdout` or `stderr`. Never write log files, mount log volumes, or point loggers at `/dev/stdout` or `/dev/stderr`.

| Key | Type | Required | Validation / Rules |
| :--- | :--- | :--- | :--- |
| `time` | `string` | Every line | RFC 3339, UTC (`Z`), ≥3 fractional digits (millisecond precision) |
| `level` | `string` | Every line | `debug` (5), `info` (9), `warn` (13), `error` (17), `fatal` (21), case-insensitive; aliases `warning` → `warn`, `critical` → `fatal` |
| `msg` | `string` | Every line | Non-empty human-readable summary |
| `service.name` | `string` | Every line | `^[a-z][a-z0-9-]{1,62}$` (e.g., `pn-api`, `pn-web`, `health-api`, `blog-web`) |
| `service.version` | `string` | Every line | `^v\d+\.\d+\.\d+(-[0-9A-Za-z.-]+)?$`; release tag (`v1.4.2`) or untagged commit (`v0.0.0-3f2a9c1`); plain `v0.0.0` valid locally but unpinnable (`FR-014`) |
| `exception.type` | `string` | `error`/`fatal`: this or `exception.message` | Root-cause type via `errors.Unwrap`/`errors.Join`; never generic wrappers (`*fmt.wrapError`, `*errors.joinError`, `*errors.errorString`) |
| `exception.message` | `string` | `error`/`fatal`: this or `exception.type` | Non-empty error text (no secrets) |
| `exception.stacktrace` | `string` | Required on `fatal`; optional on `error` | Non-empty; ≤8,192 bytes (top kept; collector trims excess with `…[truncated N bytes]`) |
| `error.fingerprint` | `string` | Optional | `^[0-9a-f]{8,64}$` |
| `trace_id` | `string` | While handling an inbound request | `^[0-9a-f]{32}$`, non-zero; extracted from/propagated via W3C `traceparent` (`00-<trace_id>-<parent>-01`) |
| `event.name` | `string` | Product/audit events | Registered in §5 (`analytics`, `blog.analytics`, `admin`); body schemas remain in owning project repos |
| `http.request.method` | `string` | HTTP access lines | Uppercase HTTP verb (`GET`, `POST`, …) |
| `url.path` | `string` | HTTP access lines | Starts with `/` |
| `http.response.status_code` | `integer` | HTTP access lines | `100`–`599`; status `>= 500` MUST set `level` to `error` or `fatal` |
| `http.server.request.duration` | `number` | HTTP access lines | Seconds (`>= 0`) |
| *(other keys)* | any | — | Fixed names only (`FR-007a`: no runs of ≥4 digits or 32-hex segments); never reserved keys |

- **Reserved Keys (Forbidden in Project Output):** `k8s.namespace.name`, `k8s.pod.name`, `k8s.pod.uid`, `k8s.container.name`, `k8s.node.name`, `log.iostream`, `observed_time`, `_time`, `_msg`, `_stream`, `_stream_id`, `_route`.
- **Allowed Unstructured Lines (§4):**
  - Runtime crash first-line signatures (treated as `fatal`, grouped with trace): Go (`panic:` or `fatal error:`), Python (`Traceback (most recent call last):`), JVM (`Exception in thread "`).
  - Third-party nginx native error logs: `^\d{4}/\d\d/\d\d \d\d:\d\d:\d\d \[(error|crit|alert|emerg)\]` (`[error]` → `error`; `[crit]`/`[alert]`/`[emerg]` → `fatal`). nginx access logs use JSON `log_format ... escape=json` with `$request_id` → `trace_id` and `proxy_set_header traceparent`.

---

### 2. Collector Pipeline (`deploy/platform/observability/fluent-bit/`)

```mermaid
flowchart LR
    CRI["1. tail (proj.*)<br/>CRI P..F join + DB /state/tail.db<br/>Mem_Buf_Limit 5MB"] --> ML["2. multiline (FIRST FILTER, Match proj.*)<br/>go, python, java | buffer on | 4M"]
    ML --> PP["3. parser pod_path (Match proj.*)<br/>extract ns, pod, uid, container"]
    PP --> JP["4. parser json (Match proj.*)<br/>Reserve_Data On | Preserve_Key On"]
    JP --> LUA["5. lua log_contract.lua (Match proj.*)<br/>strip RESERVED -> set k8s.*/observed_time<br/>time select -> redact -> 8 KiB cap -> _route"]
    LUA -->|"_route=main"| OUTM["8a. http Output (Match proj.*)<br/>VictoriaLogs 0:0 (or GKE Kafka logs.proj.valid)"]
    LUA -->|"_route=quarantine"| RT["6. rewrite_tag (Match proj.*)<br/>quarantine.$TAG (keep false)"]
    RT --> MOD["7. modify Remove _route (Match *)"]
    MOD --> OUTQ["8b. http Output (Match quarantine.*)<br/>VictoriaLogs 0:1 (or GKE Kafka logs.proj.quarantine)"]
```

#### Ordered Stage Guarantees & Invariants
1. **Stage 1 (`tail`):** `Path /var/log/pods/proj-*_*/*/*.log`, `Path_Key filepath`, `Tag proj.*`, `multiline.parser cri` (joins containerd `P…F` split lines >16 KB), `DB /state/tail.db`, `Mem_Buf_Limit 5MB`, `Skip_Long_Lines On`.
2. **Stage 2 (`multiline`, MUST be first `[FILTER]`):** `Match proj.*`, `multiline.key_content log`, `multiline.parser go, python, java`, `buffer on`, `flush_ms 2000`, `emitter_mem_buf_limit 4M`. Placed first because `multiline` re-emits joined records to the head of the pipeline.
3. **Stage 3 (`parser pod_path`):** `Match proj.*`, regex `^/var/log/pods/(?<ns>[^_]+)_(?<pod>[^_]+)_(?<uid>[^/]+)/(?<container>[^/]+)/[^/]+\.log$`.
4. **Stage 4 (`parser json`):** `Match proj.*`, `Key_Name log`, `Reserve_Data On`, `Preserve_Key On` (retains raw `log` text for unparsed quarantine storage).
5. **Stage 5 (`lua log_contract.lua` `process`):** `Match proj.*`.
   - **Routing decision (`FR-018a`, run before refinement):** Routes to `main` if `(ns/container)` is in `/fluent-bit/etc/legacy-containers.txt`, OR record is a grouped crash (`go`/`python`/`java`), OR raw `log` matches nginx native error regex, OR JSON object contains all 5 required keys (`time`, `level`, `msg`, `service.name`, `service.version`). Everything else routes to `quarantine`.
   - **Order invariant (`FR-012`):** Strips `RESERVED` keys (including nested `k8s` tables) **before** assigning `k8s.*`, `log.iostream`, `k8s.node.name` (`NODE_NAME`), and `observed_time` (RFC 3339 nanoseconds).
   - **Main path (`_route="main"`):** Copies raw `log` to `msg` if missing, deletes `log`, selects `_time` (project `time` if valid and within ±5 min of `observed_time`, else keeps `time` as evidence and uses `observed_time`; returns code `1`), redacts all string values (`FR-017`), truncates `exception.stacktrace` or grouped crash `msg` to ≤8,192 bytes at the last line break (`…[truncated N bytes]`), and returns code `1`.
   - **Quarantine path (`_route="quarantine"`):** Drops all parsed project keys; rebuilds the record with **only** `msg` (redacted original `log` text), the five `k8s.*` fields, `log.iostream`, `observed_time`, and `_route="quarantine"`; keeps CRI timestamp as `_time` (returns code `2`).
6. **Stage 6 (`rewrite_tag`, `Match proj.*`):** `Rule $_route ^quarantine$ quarantine.$TAG false`, `Emitter_Mem_Buf_Limit 4M`.
7. **Stage 7 (`modify Remove _route`, `Match *`):** The **only** filter permitted to use `Match *` (`H1` safety rule: ensures re-emitted `quarantine.*` records never re-enter `log_contract.lua` where their `k8s.*` keys would be stripped after temporary path keys are gone).
8. **Stage 8 (`http` Outputs on `local-k3s`, or `kafka` Outputs on `gke`):**
   - `local-k3s`: Both outputs target `/insert/jsonline?_stream_fields=k8s.namespace.name,k8s.pod.name,k8s.container.name&_msg_field=msg&_time_field=_time` with `Format json_lines`, `json_date_key _time`, `json_date_format iso8601`, `Retry_Limit 5` (`AccountID 0`, `ProjectID 0` for `Match proj.*`; `AccountID 0`, `ProjectID 1` for `Match quarantine.*`).
   - `gke` (`clusters/gke/observability/fluent-bit-kafka.conf`): Keeps stages 1–7 identical and routes `Match proj.*` → `logs.proj.valid` (`192M` fs buffer) and `Match quarantine.*` → `logs.proj.quarantine` (`64M` fs buffer) over mTLS + `zstd`.
   - **No-Drop Invariant:** Zero `grep` or `throttle` filters; zero discarding `Match *` outputs.

#### Redaction Parity (`FR-017` — Go & Lua)
Shared `{input, output}` vectors live at `services/error-pipeline/internal/redact/testdata/vectors.json`:

| Kind | Marker | Go Pattern (`internal/redact`) | Lua Pattern (`log_contract.lua`) |
| :--- | :--- | :--- | :--- |
| `bearer` | `[REDACTED:bearer]` | `(?i)\bBearer\s+[^\s"']+` | `%f[%a][Bb][Ee][Aa][Rr][Ee][Rr]%s+[^%s"']+` |
| `jwt` | `[REDACTED:jwt]` | `eyJ[\w-]+\.[\w-]+\.[\w-]+` | `eyJ[%w_-]+%.[%w_-]+%.[%w_-]+` |
| `google-key` | `[REDACTED:google-key]` | `AIza[\w-]{30,}` | `AIza[%w_-]+` (len ≥ 34) |
| `sk-key` | `[REDACTED:sk-key]` | `\bsk-[\w-]{16,}` | `sk%-[%w_-]+` (len ≥ 19) |
| `secret-field` | `[REDACTED:secret-field]` | Keys matching `(?i)(?:pass\|secret\|token\|api[_-]?key\|authorization\|cookie\|credential\|private[_-]?key\|access[_-]?key)` in quoted KV, header, or assignment syntax | Sensitive key-word loop for quoted, header, and assignment pairs + key-based value redaction |

---

### 3. Enforcement Gates & Conformance Violation Model

#### 3.1 Gate 1: Preflight `check_log_contract` (`scripts/ci/platform-preflight.py`)
Runs offline inside `render-validate.sh <cluster>` across rendered `proj-*` Deployments and `fluent-bit-config`:

| Rule ID | Fails When |
| :--- | :--- |
| `log-declaration-missing` | Container lacks `logs.nacfson.cloud/<container>` annotation or value is not `v3/json`, `v3/nginx`, or `v2/legacy` |
| `log-file-output` | Env var matches `(?i)^LOG_(FILE\|PATH\|DIR)$`, arg matches `(?i)--?log[-_]?(file\|path\|dir)`, or `LOG_FORMAT`/`--log-format` is not `json` |
| `log-volume-undeclared` | `volumeMount.mountPath` contains `/log` or `/logs` segment and is absent from `logs.nacfson.cloud/<container>.data-paths` (PN's `/var/log/project-pn` is declared with `.data-reason`) |
| `log-data-reason-missing` | `logs.nacfson.cloud/<container>.data-paths` is set without `.data-reason` |
| `log-migration-row-missing` | Container in `deploy/projects/<slug>` has no row in `contracts/CONTRACT_LOG_SCHEMA.md` §6 |
| `log-migration-regressed` | Container with a `done` row in §6 is declared `v2/legacy` |
| `log-legacy-list-drift` | `legacy-containers.txt` in `fluent-bit-config` differs from the set of `v2/legacy` containers |
| `log-version-label` | Pod-template `app.kubernetes.io/version` is missing, fails `^v\d+\.\d+\.\d+(-[0-9A-Za-z.-]+)?$`, or is plain `v0.0.0` (in any cluster; `v0.0.0-<commit>` allowed) |

*(A `pending` container declared `v2/legacy` emits a warning; any new container added to a project must be `v3/*`.)*

#### 3.2 Gate 1b: PR Version-Label Registry Check (`scripts/ci/check-version-labels.py`, `FR-024a`)
Runs in CI on PRs touching `deploy/projects/**` or `clusters/*/projects/**` without cluster API access:
- Reads each rendered container's pinned digest via `skopeo inspect` and compares `org.opencontainers.image.version` with pod-template `app.kubernetes.io/version`.
- Fails with `log-version-label-mismatch` (naming container and both versions) or `log-version-image-unreadable`.

#### 3.3 Gate 2: `logcheck` CLI & `internal/conform` (`services/error-pipeline/cmd/logcheck`)
Published as `ghcr.io/nacfson/logcheck` (pinned by digest in project repos) and invoked by the **`log-contract`** CI job on **every** image build (tagged or untagged):

```text
logcheck --format json|nginx [--expect-version vX.Y.Z] [--expect-service NAME] < captured-output.log
```

- **Output & Exit Codes:** Prints JSON violations (`{"line":N,"section":"§2","kind":"...","text":"...redacted..."}`) + summary; exits `0` (clean), `1` (violations), `2` (usage/IO error).
- **Violation Kinds (`data-model.md` §7):** `not-json`, `missing-key:<field>`, `bad-level`, `missing-exception`, `generic-exception-type`, `bad-trace-id`, `dynamic-key` (≥4 digits or 32-hex segment), `reserved-key`, `stacktrace-too-long` (>8,192 bytes), `version-mismatch` (`--expect-version`), `time-rejected` (detector only), `redacted:<kind>` (detector only).

#### 3.4 Gate 3: Image-Pin Helper (`.agents/skills/update-project-images/scripts/update_project_images.py` & `scripts/images/image-pin.py`)
- Blocks pins if `org.opencontainers.image.version` is missing, malformed, or plain `v0.0.0`.
- For `v0.0.0-<commit>`, requires `<commit>` to be a prefix of `org.opencontainers.image.revision`.
- For **every** image (tagged or untagged), queries `gh api repos/<owner>/<repo>/commits/<sha>/check-runs` and blocks unless a `log-contract` run concluded `success`.
- Writes `app.kubernetes.io/version` in the same edit as the `@sha256` digest (explicitly permitted by `scripts/images/image-pin.py` `diff_check()`).

#### 3.5 Runtime Detector Reporting (`services/error-pipeline`, `FR-025`)
- **Dual-Read Transition:** `internal/vlogs` and `internal/detector` initially queried `{project=~"proj-.*"} OR {k8s.namespace.name=~"proj-.*"}` (`R-5`), mapping v2 and v3 fields identically until all 5 rows reached `done`.
- **Quarantine & Marker Alerts:** Reads VictoriaLogs tenant `0:1` (or `logs.proj.quarantine` on OCI/GKE); fires immediate unthrottled alerts on `[REDACTED:<kind>]` markers without leaking secret text; fires immediate-then-hourly alerts on `v3/*` quarantined lines (`Q1`); emits daily violation digests (`time-rejected`, `dynamic-key`, missing fields, quarantine count); holds zero K8s pod RBAC (`D19`).

---

## Alternatives Considered

| Topic | Alternative Rejected | Why Rejected |
| :--- | :--- | :--- |
| **Quarantine Storage** | Separate file on collector PVC, field marker (`log.contract=violation`) in `0:0`, or second VictoriaLogs pod | PVC files lack query visibility/rotation; field markers pollute default searches; a second pod consumes scarce node RAM. VictoriaLogs native multitenancy (`0:1`) shares retention and isolates default searches (`R1`). |
| **Collector Logic** | Built-in `modify`/`nest`/`grep` filters, WASM filter, or quarantine routing inside `error-detector` | Built-in filters cannot test missing keys, swap timestamps conditionally, or redact arbitrary string fields (`modify Rename` won't overwrite existing keys); WASM needs a toolchain; detector-side routing leaves `0:0` polluted (`R4`). |
| **Legacy Exemption** | `kubernetes` filter reading pod annotations | Requires granting Kubernetes API tokens and pod RBAC to Fluent Bit (`R6`, `D10`). |
| **Manifest Declarations** | Per-project `logging.yaml` file | Duplicates state away from container specs where pod templates already live (`R7`). |
| **Validator & Schema** | Separate `services/logcontract` Go module or standalone `schema/v3.json` | Duplicates `internal/classify` / `internal/redact` and creates a second schema source of truth next to `CONTRACT_LOG_SCHEMA.md` (`R-1`, `R-2`). |
| **CI Proof** | Cosign attestations or build-time `log-contract=passed` OCI label | Cosign adds key management; an OCI label cannot prove a check that runs after the image builds (`R9`). |
| **Version Enforcement** | Detector querying pod labels at runtime or restricting `v0.0.0-*` to `local-k3s` | Detector needs zero pod RBAC (`D19`); CI PR Gate 1b + `logcheck` on every build safely allows `v0.0.0-<commit>` everywhere (`D1`). |

---

## Non-Functional Requirements

- **Security:**
  - Reserved-key stripping runs before platform-field injection inside `log_contract.lua` (enforced by AST/order test `test_reserved_keys_stripped_before_platform_fields`).
  - Secrets are permanently replaced with `[REDACTED:<kind>]` before reaching storage; unredacted secrets never persist in VictoriaLogs/Kafka or Discord alerts.
  - Fluent Bit retains `automountServiceAccountToken: false` and mounts only `/var/log/pods` read-only plus `/var/lib/fluent-bit-state` read-write (Constitution Amendment `2.3.0`).
- **Performance & Resource Budget:**
  - Fluent Bit maintains `50m` CPU / `64Mi` memory (`requests == limits`), `tail` `Mem_Buf_Limit 5MB`, and `multiline` `emitter_mem_buf_limit 4M` (`SC-009`), verified at `100 lines/s` (5m) + `1,000 lines/s` (10s) with zero OOM kills or dropped lines.
  - Store limits unchanged (`30d` retention, `8 GiB` cap, `10 Gi` PVC on `local-k3s`).
- **Rollout & Backward Compatibility:**
  - Dual-read detector (`PR 2`) landed before collector v3 (`PR 3`) so alerts continued uninterrupted; historical v2 records aged out naturally over 30 days.

---

## Implementation & Verification Reference

- **Live Contracts & Docs:**
  - [`../../CONSTITUTION.md`](../../CONSTITUTION.md) (Principles I–II, V–VI & Amendment `2.3.0`)
  - [`../../contracts/CONTRACT_LOG_SCHEMA.md`](../../contracts/CONTRACT_LOG_SCHEMA.md) & [`../../contracts/README.md`](../../contracts/README.md)
  - [`../../docs/operations-runbook.md`](../../docs/operations-runbook.md) §15, [`../../docs/platform-architecture.html`](../../docs/platform-architecture.html), [`../../ARCHITECTURE.md`](../../ARCHITECTURE.md), [`../../DEPENDENCIES.md`](../../DEPENDENCIES.md)
- **Collector & Manifests:**
  - [`../../deploy/platform/observability/fluent-bit/fluent-bit.conf`](../../deploy/platform/observability/fluent-bit/fluent-bit.conf), [`../../deploy/platform/observability/fluent-bit/parsers.conf`](../../deploy/platform/observability/fluent-bit/parsers.conf), [`../../deploy/platform/observability/fluent-bit/log_contract.lua`](../../deploy/platform/observability/fluent-bit/log_contract.lua), [`../../deploy/platform/observability/fluent-bit/legacy-containers.txt`](../../deploy/platform/observability/fluent-bit/legacy-containers.txt)
  - [`../../deploy/platform/observability/kustomization.yaml`](../../deploy/platform/observability/kustomization.yaml), [`../../deploy/platform/observability/fluent-bit-daemonset.yaml`](../../deploy/platform/observability/fluent-bit-daemonset.yaml)
  - [`../../clusters/gke/observability/fluent-bit-kafka.conf`](../../clusters/gke/observability/fluent-bit-kafka.conf) (GKE Kafka overlay reusing `log_contract.lua`)
  - [`../../deploy/projects/pn/workloads/backend-deployment.yaml`](../../deploy/projects/pn/workloads/backend-deployment.yaml), [`../../deploy/projects/pn/workloads/frontend-deployment.yaml`](../../deploy/projects/pn/workloads/frontend-deployment.yaml), [`../../deploy/projects/health/workloads/backend-deployment.yaml`](../../deploy/projects/health/workloads/backend-deployment.yaml), [`../../deploy/projects/health/workloads/frontend-deployment.yaml`](../../deploy/projects/health/workloads/frontend-deployment.yaml), [`../../deploy/projects/blog/workloads/deployment.yaml`](../../deploy/projects/blog/workloads/deployment.yaml)
- **Go Validator, Redaction & Detector:**
  - [`../../services/error-pipeline/internal/conform/conform.go`](../../services/error-pipeline/internal/conform/conform.go), [`../../services/error-pipeline/internal/conform/types.go`](../../services/error-pipeline/internal/conform/types.go), [`../../services/error-pipeline/internal/conform/conform_test.go`](../../services/error-pipeline/internal/conform/conform_test.go), [`../../services/error-pipeline/internal/conform/contract_test.go`](../../services/error-pipeline/internal/conform/contract_test.go)
  - [`../../services/error-pipeline/cmd/logcheck/main.go`](../../services/error-pipeline/cmd/logcheck/main.go), [`../../services/error-pipeline/cmd/logcheck/main_test.go`](../../services/error-pipeline/cmd/logcheck/main_test.go), [`../../services/error-pipeline/Dockerfile.logcheck`](../../services/error-pipeline/Dockerfile.logcheck)
  - [`../../services/error-pipeline/internal/redact/redact.go`](../../services/error-pipeline/internal/redact/redact.go), [`../../services/error-pipeline/internal/redact/testdata/vectors.json`](../../services/error-pipeline/internal/redact/testdata/vectors.json)
  - [`../../services/error-pipeline/internal/vlogs/vlogs.go`](../../services/error-pipeline/internal/vlogs/vlogs.go), [`../../services/error-pipeline/internal/detector/detector.go`](../../services/error-pipeline/internal/detector/detector.go), [`../../services/error-pipeline/internal/classify/classify.go`](../../services/error-pipeline/internal/classify/classify.go)
- **Gates, CI & Tests:**
  - [`../../scripts/ci/platform-preflight.py`](../../scripts/ci/platform-preflight.py), [`../../scripts/ci/check-version-labels.py`](../../scripts/ci/check-version-labels.py), [`../../scripts/images/image-pin.py`](../../scripts/images/image-pin.py), [`../../.agents/skills/update-project-images/scripts/update_project_images.py`](../../.agents/skills/update-project-images/scripts/update_project_images.py)
  - [`../../scripts/ops/open-victorialogs-ui.sh`](../../scripts/ops/open-victorialogs-ui.sh) & [`../../scripts/ops/open-observe.sh`](../../scripts/ops/open-observe.sh)
  - [`../../.github/workflows/build-images.yaml`](../../.github/workflows/build-images.yaml), [`../../.github/workflows/lint.yaml`](../../.github/workflows/lint.yaml), [`../../.github/workflows/gitops.yaml`](../../.github/workflows/gitops.yaml)
  - [`../../tests/observability/test_log_contract_schema.py`](../../tests/observability/test_log_contract_schema.py), [`../../tests/observability/test_observability_manifests.py`](../../tests/observability/test_observability_manifests.py), [`../../tests/observability/lua/run_log_contract_tests.lua`](../../tests/observability/lua/run_log_contract_tests.lua), [`../../tests/observability/fixtures/cri/`](../../tests/observability/fixtures/cri/)
  - [`../../tests/preflight/test_log_contract.py`](../../tests/preflight/test_log_contract.py), [`../../tests/preflight/test_check_version_labels.py`](../../tests/preflight/test_check_version_labels.py), [`../../tests/skills/test_update_project_images.py`](../../tests/skills/test_update_project_images.py)
  - Verification commands:
    - `(cd services/error-pipeline && go test -v ./... && go vet ./...)`
    - `luajit tests/observability/lua/run_log_contract_tests.lua`
    - `python3 -m unittest discover tests/observability`
    - `python3 -m unittest discover tests/preflight`
    - `python3 -m unittest discover tests/skills`
    - `./scripts/ci/render-validate.sh gke` and `./scripts/ci/render-validate.sh local-k3s`

---

*Consolidated from legacy Spec-Kit `specs/011-project-log-contract/` into EGM format.*
