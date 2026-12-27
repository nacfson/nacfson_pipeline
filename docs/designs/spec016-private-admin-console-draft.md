# Draft Lite: Private Keycloak-Authenticated Admin Console (Spec 016 Candidate)

Status: **Draft Lite (Decisions Locked)** — operator approved D1–D5; ready to promote to a full EGM specification (`docs/designs/spec016-...md`).

---

## 1. Purpose, v1 Scope & Non-Goals

Replace per-pod loopback port-forwarding (`vault-notify-proxy` `:18082`, `vault-ai-proxy` `:18081`) and ad-hoc CLI steps with **one private, Keycloak-authenticated Web Dashboard** (`admin-console`) built with the Go standard library (zero external dependencies).

### v1 Scope
1. **Notification Channels (`vault-notify-proxy`)**: View channel status (`configured` state + OpenBao metadata version/timestamp; delivery counters and redacted errors come from VictoriaLogs without opening `:8081`), **register/replace** a Discord webhook (`https://discord.com/api/webhooks/...`, validated on write and on proxy reload), **unregister (delete)** a channel's webhook, and trigger a **server-side test ping** over `vault-notify-proxy`'s existing data-plane `POST /notify` (`:8080`) using a dedicated scoped grant.
2. **AI Gateway Controls (`vault-ai-proxy`)**: Rotate/replace or unregister/wipe the Gemini API key in OpenBao KV, and toggle per-project kill switches (`enabled` / `revoked`) and daily quota caps via OpenBao KV config polled by `vault-ai-proxy` on a short `30–60s` refresh interval (keeping `:8081` strictly loopback-only).
3. **Keycloak Platform-Admin Allowlist**: Grant or revoke the `platform-admin` realm role on pre-existing verified Google-brokered `(issuer, subject)` operator accounts only — no user creation, no session/client CRUD, and no opening of Keycloak's full `/admin/` console.

### Non-Goals
- Never expose `admin-console` on public Traefik ingress or public DNS.
- Never allow open admin sign-up or email-based privilege grants (Constitution Principle III).
- Never provide secret **read-back, reveal, copy, or export** features.
- Never replace offline/outage break-glass recovery (`infra/vault/` Terraform + loopback `:8081`).
- Never make the local Windmill ops stack (`infra/workstation/windmill/`) a notification surface: it registers, reads, and delivers no webhooks. Runs there are started manually by the operator, who reads any failure from the run output; notifications exist for unattended runs only (see D5).

---

## 2. Non-Negotiable Security Invariants

1. **Private Network Only ([Constitution Principle III](../governance/CONSTITUTION.md))**:
   - No public `IngressRoute`, no `LoadBalancer`, no `NodePort`. Primary operator access is locked to **Private WireGuard (`10.201.1.0/28`)**.
   - Note: Today the operator WireGuard subnet (`10.201.1.0/28`) terminates on OCI `A1-1`, while GKE connects outbound to OCI via `wg-slot-agent`. The full specification (`docs/designs/spec016-...md`) will define the exact private WireGuard hop into `admin-console` (plus any narrow Constitution amendment if needed). `kubectl port-forward` remains strictly a break-glass fallback (Item 4).
2. **Write / Replace / Delete / Test-in-Place ONLY — Zero Secret Export**:
   - **API/UI Layer:** Zero `GET` secret-value, reveal, copy, or download endpoints. Status views return metadata only (`configured` state, OpenBao KV version/timestamp, plus delivery counts/redacted errors from VictoriaLogs). Inputs are password-masked and cleared after submission.
   - **OpenBao ACL Layer (Defense in Depth):** `admin-console` authenticates to OpenBao using a short-lived Kubernetes ServiceAccount JWT (`token_ttl = 600s`; zero static or root tokens) bound to a dedicated OpenBao policy that grants **no `"read"` capability on secret data**:
     ```hcl
     path "kv/data/notify/*" {
       capabilities = ["create", "update", "delete"]
     }
     path "kv/data/ai/*" {
       capabilities = ["create", "update", "delete"]
     }
     path "kv/metadata/notify/*" {
       capabilities = ["read", "list", "delete"]
     }
     path "kv/metadata/ai/*" {
       capabilities = ["read", "list", "delete"]
     }
     ```
     Even if the `admin-console` pod or browser session is fully compromised, OpenBao itself refuses any attempt to read or export existing secret values.
   - **Strict Write & Reload Validation:** Strict URL validation (`https://discord.com/api/webhooks/...`, matching [`validateWebhookURL`](../../services/vault-proxies/cmd/notify-proxy/server.go)) is enforced both by `admin-console` on write and by `vault-notify-proxy` on reload.
   - **Closed Proxy Admin Ports:** Both `vault-notify-proxy` and `vault-ai-proxy` keep `ADMIN_ADDR = 127.0.0.1:8081` closed to all cluster network traffic and refresh secrets/config from OpenBao on a short `30–60s` cache TTL.
3. **Fail-Closed Identity & Audit Trail**:
   - Requires Keycloak OIDC login (Google OAuth + MFA) **plus** an explicit `(issuer, subject)` allowlist and `platform-admin` realm role. Missing configuration or expired sessions fail closed.
   - All mutating requests require same-origin + CSRF validation and strict browser framing/host headers.
   - Emit structured audit logs in `admin-console` alongside OpenBao audit logs recording `(issuer, subject)`, `action` (`register`, `delete`, `test`, `kill-switch`, `grant-admin`), `target`, and `outcome` — never secret values.
4. **Outage Independence (Break-Glass Preserved)**:
   - Because `admin-console` depends on Keycloak + PostgreSQL, outage break-glass paths (`infra/vault/` Terraform and per-proxy `127.0.0.1:8081` loopback `kubectl port-forward`) remain intact so operators are never locked out during DB or IdP downtime.

---

## 3. High-Level Topology

```mermaid
flowchart LR
  Op["Operator Browser (Private WireGuard 10.201.1.0/28)"] -->|"HTTPS + Keycloak OIDC + CSRF"| Console["admin-console Pod (vault ns, Go stdlib, ~20m / 32Mi)"]
  Console -->|"OIDC Auth & platform-admin Role Toggle Only"| KC["Keycloak (identity ns)"]
  Console -->|"create / update / delete kv/data + read kv/metadata"| Bao["OpenBao (vault ns, No-Read Data ACL)"]
  Console -->|"Scoped synthetic test ping via POST /notify :8080"| Notify["vault-notify-proxy (:8080 data plane; :8081 loopback-only)"]
  Notify -->|"Pull webhook on 30-60s TTL refresh"| Bao
  AI["vault-ai-proxy (:8081 loopback-only)"] -->|"Pull API key & quota/kill-switch on 30-60s TTL refresh"| Bao
```

---

## 4. GKE Budget & Constitution Alignment

- **Resource footprint:** One `ClusterIP` pod in namespace `vault` (`requests == limits`, ~`20m` CPU / `32 MiB` RAM) on `ondemand-core`, audited against [`clusters/gke/capacity.yaml`](../../clusters/gke/capacity.yaml) and [`scripts/ci/platform-preflight.py`](../../scripts/ci/platform-preflight.py) so all 3 $1/n$ project slices remain untouched.
- **Preflight preservation & Full Spec (`docs/designs/spec016-...md`) deltas:**
  - `vault-notify-proxy` and `vault-ai-proxy` preserve their strict `ADMIN_ADDR = 127.0.0.1:8081` invariant in [`scripts/ci/platform-preflight.py`](../../scripts/ci/platform-preflight.py) with zero inbound `NetworkPolicy` on `:8081`.
  - Concrete updates deferred to the full spec (`docs/designs/spec016-...md`):
    1. OpenBao role/policy in [`infra/vault/`](../../infra/vault/) and `deploy/platform/vault/policies/admin-console.hcl`.
    2. `30–60s` cache refresh + reload URL validation in `vault-notify-proxy` and `vault-ai-proxy` (plus OpenBao KV-backed kill-switch/quota config in `vault-ai-proxy` and a scoped `:8080` test-ping grant for `admin-console`).
    3. The GKE Private WireGuard (`10.201.1.0/28`) transport path into `admin-console` (plus a narrow Constitution amendment if a new WireGuard peer is introduced).

---

## 5. Locked Architecture Decisions (D1–D5)

| ID | Decision | Chosen Option | Summary & Key Rationale |
| :--- | :--- | :--- | :--- |
| **D1** | **Private access path** | **Option B — Private WireGuard (`10.201.1.0/28`)** | Persistent private browser path with zero public Traefik ingress, `LoadBalancer`, or `NodePort` exposure (`kubectl port-forward` kept for break-glass only). |
| **D2** | **Secret mutation & cache-sync** | **Pure Option A — Direct OpenBao write/delete ACL + `30–60s` proxy refresh** | OpenBao itself enforces zero secret export (`create`/`update`/`delete` on `kv/data/*`, no `read`); `:8081` stays strictly `127.0.0.1`; synthetic test pings use scoped `:8080` `POST /notify`. |
| **D3** | **Keycloak management scope** | **Option A — `platform-admin` allowlist role toggles only** | Grants/revokes `platform-admin` on verified Google-brokered `(issuer, subject)` accounts only; smallest blast radius and zero GitOps drift for realm/client configs. |
| **D4** | **Underlying secret store long-term** | **Option A — Keep OpenBao** | Preserves `local-k3s`/EKS portability, Transit signing, `infra/vault/` Terraform, and ACL-enforced zero-export guarantees. |
| **D5** | **Local Windmill stack notifications** | **Option A — Out of scope; `admin-console` is the only registration surface** | The ephemeral stack is manual and short-lived: the operator who starts a run reads its failures directly, so a notifier has nothing to add. `vault-notify-proxy` could not serve it regardless — it authorizes callers by pod identity and its `NetworkPolicy` admits only `observability` pods in the cluster. No webhook is registered, read, or delivered from the workstation stack. Revisit only if Windmill runs become scheduled, unattended, or move in-cluster. |
