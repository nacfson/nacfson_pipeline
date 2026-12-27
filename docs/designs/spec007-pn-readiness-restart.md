# Spec 007: Project PN Startup, Readiness Disconnect Signal, Restart Policy, and Browser API Origin Access

- **Author:** nacfson
- **Date:** 2026-10-12
- **Status:** Implemented (Constitution Amendment `2.1.0` / Principle VII ratified alongside PR #31 / Amendment `2.2.0`; subsequently extended to `gke` overlay in [Spec 012](./spec012-gke-platform-migration.md) and codified in [`CONTRACT_PROBES_READINESS.md`](../../contracts/CONTRACT_PROBES_READINESS.md))

---

## Overview

Spec 007 defines a strict **two-path access contract** for Project PN (`pn-frontend` and `pn-backend`) and establishes **Constitution Principle VII** (`Amendment 2.1.0`):

1. **Cluster-Hop Probe Separation (`startupProbe`, `readinessProbe`, `livenessProbe`, `restartPolicy: Always`):**
   - `pn-frontend` separates boot gating (`startupProbe` on `/api/auth/language-options` proving nginx `location /api/` → `pn-backend` router wiring, restarting after ~180s if exhausted), continuous cluster-hop disconnect signaling (`readinessProbe` on `/healthz`, removing endpoints on failure **without** restarting the container), and process-local liveness (`livenessProbe` on `/`).
   - `pn-backend` separates dependency readiness (`readinessProbe` on `/readyz` verifying `vault-db-proxy` → PostgreSQL `proj_pn`) from process-local liveness (`livenessProbe` on `/healthz`).
   - Both Deployments explicitly declare `restartPolicy: Always`.
2. **Browser API Origin Allowlist (`PUBLIC_APP_URL` ∈ `ALLOWED_ORIGINS`):**
   - A passing cluster-hop probe **never** proves that browser SPAs can reach `/api`. Production diagnosis proved that browser `fetch` calls sending `Cache-Control`/`Pragma` trigger CORS preflight `OPTIONS` requests that fail—causing the SPA to show `"Could not connect to the backend server"` even when pods are `Ready` and `/api/auth/me` returns `401` to `curl`—unless `PUBLIC_APP_URL` is explicitly included in `ALLOWED_ORIGINS` across base manifests and per-cluster Flux patches.

---

## The Problem

1. **Conflated Process Aliveness & Dependency Readiness:** `pn-backend` readiness previously mirrored `/healthz`, and `pn-frontend` lacked a startup gate and continuous FE→BE cluster-hop disconnect signal, risking either premature traffic admission or restart storms during transient dependency outages.
2. **Nginx `/healthz` vs. `/api/` Proxy Mismatch (Amended 2026-10-13):** Nginx served `location = /healthz` and `location /api/` as separate blocks. During sign-in debugging, FE `/healthz` passed while `/api/` proxying or auth routing failed, exposing a blind spot in boot-time verification.
3. **Green Cluster Probes Masking Browser CORS Outages:** Backend `ALLOWED_ORIGINS` defaulted to `localhost`/Tauri origins only. When the SPA ran at `https://pn.nacfson.cloud`, CORS preflight requests failed without `Access-Control-Allow-Origin`, breaking user sign-in while Kubernetes probes reported `1/1 Ready`.

---

## Goals

- Separate `startupProbe`, `readinessProbe`, and `livenessProbe` across `pn-frontend`, `pn-backend`, and `vault-db-proxy` so dependency disconnects flip `Ready=False` without causing `CrashLoopBackOff` restart storms.
- Establish `pn-frontend` `Ready=False` (after startup) as the durable, operator-visible **cluster disconnect signal** reserved for future notification consumers without implementing push notification sinks in Spec 007.
- Enforce **startup-failure restart architecture**: if `pn-frontend` cannot complete its first `/api/auth/language-options` cluster hop within `36 × 5s ≈ 180s`, kubelet kills and restarts the container under `restartPolicy: Always`.
- Require every environment's backend configuration (`PUBLIC_APP_URL` and `ALLOWED_ORIGINS`) to allowlist its public SPA door origin, validated by synthetic CORS `OPTIONS` preflight checks and `scripts/verify/smoke-auth-chain.sh`.
- Document clearly across specs, contracts, and Constitution Principle VII that **`FE Ready ≠ browser API success`**.

---

## Non-Goals

- **Implementing Push Notification Delivery:** Alertmanager, Discord webhooks, email, or chat paging sinks were explicitly out of scope (handled later by [Spec 014](./spec014-observability-and-ai-proxy.md) / error pipeline).
- **Modifying `IngressRoute` Paths or `NetworkPolicy` Egress:** Door routing (`/` → FE, `/api` → BE) and existing FE→BE TCP `8080` rules remain untouched.
- **Rebuilding Application Images:** Status routes (`/healthz`, `/readyz`, `/api/auth/language-options`) and chi CORS middleware already existed in pinned PN images.
- **Encoding CORS Header Assertions Inside `kubelet` `httpGet` Probes:** `kubelet` cannot assert HTTP response headers like `Access-Control-Allow-Origin`; browser CORS is enforced by declarative config + synthetic validation.

---

## Key Decisions & Clarifications

### Two-Path Access Model & Production Revision (2026-10-12)

| Path | Who Calls | What Success Means | Proved By |
| :--- | :--- | :--- | :--- |
| **Cluster hop** | `kubelet` → FE nginx → BE process | FE process can reach BE process-availability and `/api/` auth router | FE `startupProbe` (`/api/auth/language-options`), FE `readinessProbe` (`/healthz`) |
| **Browser API path** | Browser JS → public door `/api` → BE | SPA completes CORS-safe fetches (`Cache-Control`, `Pragma`) on public origin | Backend `PUBLIC_APP_URL` ∈ `ALLOWED_ORIGINS` + `OPTIONS` ACAO preflight |

### Auth-Chain Mismatch Amendment (2026-10-13)

- **Change:** `pn-frontend` `startupProbe.httpGet.path` changed from `/healthz` to `/api/auth/language-options` (port `80`, timings unchanged).
- **Reason:** Nginx serves `location = /healthz` and `location /api/` separately; hitting the public, DB-free `GET /api/auth/language-options` route proves `/api/` proxy host/port/path wiring and backend `authRouter` on boot. Readiness remains on `/healthz` so a later DB or router fault does not falsely flip FE `NotReady` via DB coupling, while public Traefik/gateway/Keycloak hops are verified by `scripts/verify/smoke-auth-chain.sh`.

### Named Design Decisions (`R1`–`R12`)

- **R1 (FE Startup vs. Readiness Target):** `readinessProbe` stays on `/healthz:80` (process-availability hop); `startupProbe` targets `/api/auth/language-options:80` (2026-10-13 amendment).
- **R2 (FE Liveness Target):** `livenessProbe` targets local `/:80` with `initialDelaySeconds: 5`, `periodSeconds: 10`, `timeoutSeconds: 3` (never `/healthz` or `/readyz`).
- **R3 (BE Probe Split):** `livenessProbe` on `/healthz:8080` (DB-free); `readinessProbe` on `/readyz:8080` (Postgres pool ping via `vault-db-proxy`).
- **R4 (Restart Policy):** Explicit `spec.template.spec.restartPolicy: Always` on both `pn-frontend` and `pn-backend` Deployments.
- **R5 (Startup Timing Window):** `periodSeconds: 5`, `timeoutSeconds: 3`, `failureThreshold: 36` (`≈180s`), `successThreshold: 1`.
- **R6 (Readiness Timing):** Both FE (`/healthz`) and BE (`/readyz`) readiness use `periodSeconds: 5`, `timeoutSeconds: 3`, `failureThreshold: 3`, `successThreshold: 1` (`~15s` to `NotReady`).
- **R7 (Notification Scope):** Ready/Endpoints/Events form the reserved cluster disconnect signal; no push sinks added.
- **R8 (NetworkPolicy & Ingress):** Zero edits to `network-policy.yaml` or `ingress-route.yaml`.
- **R9 (Image Digests):** Zero image tag/digest changes required.
- **R10 (Browser API Path vs. `httpGet` Probes):** Enforce `PUBLIC_APP_URL` ∈ `ALLOWED_ORIGINS` via manifests + synthetic CORS `OPTIONS` checks rather than `exec` scripts or fake readiness probes.
- **R11 (Per-Environment Origins):** Base `backend-deployment.yaml` carries approved localhost/Tauri + public hosts; `clusters/*/projects/proj-pn.yaml` Flux strategic-merge patches override `PUBLIC_APP_URL` and `ALLOWED_ORIGINS` per cluster.
- **R12 (SPA Connection Error Mental Model):** The SPA displays `"Could not connect to the backend server"` on any non-`401` `me()` failure, including CORS preflight rejection; fixing `ALLOWED_ORIGINS` resolves that failure class.

---

## Technical Plan (Architecture)

### 1. Canonical Probe Matrix & Restart Architecture (`probe-matrix.md`)

| Workload | Role | Mechanism | Path | Port | Pass Means | Fail Effect |
| :--- | :--- | :--- | :--- | :--- | :--- | :--- |
| `pn-frontend` | `startupProbe` | `httpGet` | `/api/auth/language-options` | `80` | FE reached BE auth router via nginx `location /api/` | In-window (`<36`): stay Starting; **exhausted (`36 × 5s ≈ 180s`): kill + restart** |
| `pn-frontend` | `readinessProbe` | `httpGet` | `/healthz` | `80` | Connected FE→BE on cluster hop (disconnect signal clear) | `NotReady` = cluster unconnected; removed from Endpoints; **NO restart**; **does not prove CORS** |
| `pn-frontend` | `livenessProbe` | `httpGet` | `/` | `80` | Local nginx site process up | Kill + restart (`Always`) |
| `pn-backend` | `readinessProbe` | `httpGet` | `/readyz` | `8080` | End-to-end DB hop (`BE → vault-db-proxy → proj_pn`) reachable | `NotReady` for API; removed from Endpoints; **NO restart** |
| `pn-backend` | `livenessProbe` | `httpGet` | `/healthz` | `8080` | Backend HTTP process up (DB-free) | Kill + restart (`Always`) |
| `vault-db-proxy` | `readinessProbe` | `httpGet` | `/readyz` | `8080` | Upstream PostgreSQL (`postgres-service.identity.svc:5432`) TCP reachable | `NotReady` for DB proxy; **NO restart** |
| `vault-db-proxy` | `livenessProbe` | `httpGet` | `/healthz` | `8080` | Proxy process up (DB-free) | Kill + restart (`Always`) |

#### Timing Defaults

| Probe | `periodSeconds` | `timeoutSeconds` | `failureThreshold` | Notes |
| :--- | :--- | :--- | :--- | :--- |
| FE startup | `5` | `3` | `36` | `≈180s` boot window (`successThreshold: 1`) |
| FE readiness | `5` | `3` | `3` | Disconnect visible `~15s` after sustained fail |
| FE liveness | `10` | `3` | `3` (default) | `initialDelaySeconds: 5`; process-local |
| BE readiness | `5` | `3` | `3` | DB hop via `vault-db-proxy` |
| BE liveness | `10` | `3` | `3` (default) | `initialDelaySeconds: 5`; process-local |
| DB Proxy readiness | `5` | `3` (default) | `3` (default) | Upstream PostgreSQL TCP reachability |
| DB Proxy liveness | `10` | `3` (default) | `3` (default) | Process-local |

#### Probe Failure & Lifecycle State Flow

```text
FE container start
        |
        v
 startupProbe /api/auth/language-options  --fail (count < 36)--> retry; process stays up
        |
        | fail count reaches failureThreshold (36)
        v
   kill container ---> restartPolicy Always ---> new start
        |
        | success once
        v
 readinessProbe /healthz --fail--> NotReady (cluster disconnect; NO restart)
 livenessProbe  /        --fail--> kill + restart

Parallel config gate (not a kubelet probe):
 PUBLIC_APP_URL ∈ ALLOWED_ORIGINS
 + synthetic CORS OPTIONS asserts Access-Control-Allow-Origin
```

#### Manifest Probe & Env Declarations

**Frontend (`deploy/projects/pn/workloads/frontend-deployment.yaml`):**

```yaml
spec:
  template:
    spec:
      restartPolicy: Always
      containers:
        - name: frontend
          livenessProbe:
            httpGet: { path: /, port: 80 }
            initialDelaySeconds: 5
            periodSeconds: 10
            timeoutSeconds: 3
          readinessProbe:
            httpGet: { path: /healthz, port: 80 }
            periodSeconds: 5
            timeoutSeconds: 3
            failureThreshold: 3
            successThreshold: 1
          startupProbe:
            httpGet: { path: /api/auth/language-options, port: 80 }
            periodSeconds: 5
            timeoutSeconds: 3
            failureThreshold: 36
            successThreshold: 1
```

**Backend (`deploy/projects/pn/workloads/backend-deployment.yaml`):**

```yaml
spec:
  template:
    spec:
      restartPolicy: Always
      containers:
        - name: backend
          env:
            - name: ALLOWED_ORIGINS
              value: "http://localhost:8081,http://localhost:19006,tauri://localhost,http://tauri.localhost,https://pn.nacfson.cloud,https://pn.example.com"
            - name: PUBLIC_APP_URL
              value: "https://pn.nacfson.cloud"
          livenessProbe:
            httpGet: { path: /healthz, port: 8080 }
            initialDelaySeconds: 5
            periodSeconds: 10
            timeoutSeconds: 3
          readinessProbe:
            httpGet: { path: /readyz, port: 8080 }
            periodSeconds: 5
            timeoutSeconds: 3
            failureThreshold: 3
            successThreshold: 1
```

#### Auth-Chain Mismatch Coverage Matrix

| Link | Covered By | Notes |
| :--- | :--- | :--- |
| nginx `/healthz` → backend | FE readiness | Separate nginx block from `/api/` |
| nginx `/api/` → backend auth router | FE startup (`/api/auth/language-options`) | Boot-time gate only; does not re-run after first success |
| Traefik public route to `/oauth/start`, gateway reachable, return host accepted | `scripts/verify/smoke-auth-chain.sh` | Outside pod: kubelet cannot observe |
| Public `/api/auth/me` returns `401` JSON (not `404` or `5xx`) | `scripts/verify/smoke-auth-chain.sh` | Verifies door + backend routing |
| SPA treats `401` as signed-out | Project PN frontend tests | App-level UI behavior |

### 2. Frontend↔Backend Disconnect Signal Contract (`disconnect-signal.md`)

- **Signal Definition:** `pn-frontend` pod in `proj-pn` transitions to `Ready=False` (`readinessProbe` on `/healthz` failed after startup succeeded). Removes pod from `pn-frontend` Service `Endpoints` and emits `Unhealthy` Warning `Events`, with **zero** container restarts.
- **Explicit Exclusions (Non-Signals):**
  - FE liveness failure (`/`) → process death → restart.
  - FE startup failure before first success → boot gate / startup-failure restart (`failureThreshold: 36`), not a post-start disconnect event.
  - BE `/readyz` failure alone → backend↔DB problem; FE may still remain `Ready` on `/healthz`.
  - Traefik `/api` or SPA CORS errors alone → browser-path config compliance failure, not a cluster disconnect signal.
- **Requirements for Future Notification Consumers:** Must consume this Ready/Endpoints/Event signal (must **not** invent a second continuous FE→BE cluster-hop probe), apply soak/dedup policies, keep sinks private (never exposing Keycloak or platform-admin health publicly), and treat browser CORS failures as a separate failure class.

### 3. Browser API Origin Access Contract (`browser-api-access.md`)

| Variable | Meaning | Rule |
| :--- | :--- | :--- |
| `PUBLIC_APP_URL` | Canonical public app origin (scheme + host, no trailing slash) | MUST equal the environment's public SPA door origin |
| `ALLOWED_ORIGINS` | Comma-separated CORS allowlist consumed by backend | MUST include `PUBLIC_APP_URL`; MAY include approved local/dev origins |

**Environment Mapping:**
- `clusters/vps-k3s/projects/proj-pn.yaml`: `PUBLIC_APP_URL=https://pn.nacfson.cloud`, `ALLOWED_ORIGINS` includes `https://pn.nacfson.cloud`.
- `clusters/local-k3s/projects/proj-pn.yaml`: `PUBLIC_APP_URL=https://pn.example.com`, `ALLOWED_ORIGINS` includes `https://pn.example.com`.
- *(Subsequent GKE addition in [Spec 012](./spec012-gke-platform-migration.md): `clusters/gke/projects/proj-pn.yaml` follows the same contract.)*

**Validation Command (SC-009):**

```bash
ORIGIN="$PUBLIC_APP_URL"
API="$ORIGIN/api/auth/me"

curl -skS -D- -o /dev/null -X OPTIONS \
  -H "Origin: $ORIGIN" \
  -H "Access-Control-Request-Method: GET" \
  -H "Access-Control-Request-Headers: content-type,cache-control,pragma" \
  "$API"
```

- **Pass:** Response includes `access-control-allow-origin: $ORIGIN`.
- **Fail:** Missing ACAO header while cluster probes are green = non-compliant configuration.

### 4. Data Model & Validation Rules

Seven lifecycle/config entities model Spec 007 without persistent state: `FrontendStartupSignal`, `FrontendDisconnectSignal`, `BackendReadinessSignal`, `AliveSignal`, `RestartPolicyDeclaration`, `BrowserApiOriginAllowlist`, and `FutureNotificationConsumer` (out of scope). Key validation invariants:
1. FE startup and readiness target backend process availability, not DB readiness.
2. FE liveness must never target `/healthz` or `/readyz`.
3. BE readiness (`/readyz`) must not equal BE liveness (`/healthz`).
4. `restartPolicy: Always` must be explicit on both Deployments.
5. `NetworkPolicy` stays scoped to existing FE→BE TCP `8080`.
6. `PUBLIC_APP_URL` must be declared and present in `ALLOWED_ORIGINS` in every environment.
7. FE `Ready` must never be treated as proof of rule 6.

---

## Alternatives Considered

- **FE Readiness on `/readyz` (Proxied DB Ping):** Rejected because it couples FE availability to PostgreSQL, violating the cluster-hop FE→BE disconnect signal model.
- **FE Readiness on `/` + Startup on `/healthz`:** Rejected because post-startup FE→BE disconnects would remain invisible in `Ready` status.
- **`exec` `curl`/`wget` Probe for FE Readiness or ACAO Header Assertions:** Rejected because it requires client binaries inside the container, breaks Restricted/minimal container assumptions, needs `PUBLIC_APP_URL` inside FE, and conflates cluster disconnect with CORS config.
- **New Nginx `/corsz` Location:** Rejected because it requires an application image rebuild (violating FR-011).
- **Empty `ALLOWED_ORIGINS` to Disable CORS Middleware:** Rejected because credentialed browser calls still require explicit allowlisting and app defaults install localhost allowlists anyway.
- **60s or 600s Startup Windows:** Rejected (`60s` is too tight for ordered proxy/migration bring-up; `600s` masks permanent backend absence too long; `~180s` balances both).

---

## Non-Functional Requirements

- **Security & Isolation:**
  - Restricted PSA unchanged; no `NetworkPolicy` widening; no `NodePort`/`LoadBalancer`; no probe sidecars; no public exposure of Keycloak or platform-admin health endpoints.
  - `ALLOWED_ORIGINS` contains only explicit approved origins (never wildcard `*` with credentials).
- **Reliability & Recovery Timing:**
  - Post-startup FE→BE disconnect transitions FE to `NotReady` within `~15s` (`3 × 5s`) with zero readiness-triggered restarts.
  - Recovery from disconnect restores FE `Ready` in `< 60s` without operator intervention.
  - Exhausted cold-start window (`~180s`) cleanly triggers startup-failure restart under `restartPolicy: Always`.
- **Validation Record (`validation-note.md`):**
  - Static manifest checks passed for FE (`restartPolicy: Always`, startup `/api/auth/language-options`, readiness `/healthz`, liveness `/`), BE (`restartPolicy: Always`, readiness `/readyz`, liveness `/healthz`, `ALLOWED_ORIGINS`, `PUBLIC_APP_URL`), and both `vps-k3s` and `local-k3s` Flux overlays, with empty diffs on `network-policy.yaml` and `ingress-route.yaml`.
  - Pre-fix live diagnosis confirmed `Origin: https://pn.nacfson.cloud` lacked ACAO while cluster FE→BE `/healthz` was healthy; post-merge validation uses `scripts/verify/smoke-auth-chain.sh` and CORS `OPTIONS` preflight checks.

---

## Implementation & Verification Reference

- **Canonical Contract & Governance Docs:**
  - [`contracts/CONTRACT_PROBES_READINESS.md`](../../contracts/CONTRACT_PROBES_READINESS.md)
  - [`contracts/CONTRACT_DATABASE.md`](../../contracts/CONTRACT_DATABASE.md)
  - [`CONSTITUTION.md`](../governance/CONSTITUTION.md) (Principle VII / Amendment `2.1.0`)
- **Workload Manifests & Cluster Overlays:**
  - [`deploy/projects/pn/workloads/frontend-deployment.yaml`](../../deploy/projects/pn/workloads/frontend-deployment.yaml)
  - [`deploy/projects/pn/workloads/backend-deployment.yaml`](../../deploy/projects/pn/workloads/backend-deployment.yaml)
  - [`deploy/platform/vault-proxies/db-proxy.yaml`](../../deploy/platform/vault-proxies/db-proxy.yaml)
  - [`clusters/vps-k3s/projects/proj-pn.yaml`](../../clusters/vps-k3s/projects/proj-pn.yaml), [`clusters/local-k3s/projects/proj-pn.yaml`](../../clusters/local-k3s/projects/proj-pn.yaml), [`clusters/gke/projects/proj-pn.yaml`](../../clusters/gke/projects/proj-pn.yaml)
- **Preflight Enforcement & Verification Scripts/Tests:**
  - [`scripts/ci/platform-preflight.py`](../../scripts/ci/platform-preflight.py) (`check_database_and_readiness_contract`)
  - [`scripts/verify/smoke-auth-chain.sh`](../../scripts/verify/smoke-auth-chain.sh)
  - [`services/vault-proxies/cmd/db-proxy/main_test.go`](../../services/vault-proxies/cmd/db-proxy/main_test.go)
  - [`tests/preflight/test_platform_preflight.py`](../../tests/preflight/test_platform_preflight.py)

---

*Consolidated from legacy Spec-Kit `specs/007-pn-readiness-restart/` into EGM format.*
