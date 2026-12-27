# Spec 008: Platform-Owned TLS Termination

- **Author:** nacfson
- **Date:** 2026-10-12
- **Status:** Implemented (PR #31 ratified Constitution Amendment `2.2.0`; PR #32 shipped PR A centralized `TLSStore` + `pn-tls` migration; PR B migrated `public-auth-allowlist` and scoped cert-manager VAP; subsequently expanded to `health-tls` and `blog-tls` on `main` and codified in [`CONTRACT_TLS_INGRESS.md`](../../contracts/CONTRACT_TLS_INGRESS.md))

---

## Overview

Spec 008 centralizes all public edge TLS certificates, ACME issuance, private keys, and SNI routing strictly inside platform-owned namespaces (`platform` and `cert-manager`), removing every TLS artifact from hosted project namespaces (`proj-*`).

All edge `Certificate` objects (`auth-tls`, `pn-tls`, and subsequent project certificates) reside in `platform` and are registered in a single cluster-wide Traefik `TLSStore` named `default` (`deploy/platform/tls/tls-store.yaml`) with `defaultCertificate` and `defaultGeneratedCert` left unset. Project `IngressRoute` manifests declare only `entryPoints: [websecure]` and `tls: {}`, letting Traefik select the matching certificate dynamically by SNI while forwarding plain HTTP (with `X-Forwarded-Proto: https` and `X-Forwarded-Host`) to backend Services. Let's Encrypt HTTP-01 ACME solver Services are pinned to `serviceType: ClusterIP` so they never collide with `services.nodeports: "0"` quotas, and `scripts/ci/platform-preflight.py` enforces rules `TLS-1` through `TLS-6` before deployment.

---

## The Problem

Following PR #26 (initial cert-manager + Let's Encrypt integration), `auth.nacfson.cloud` served a trusted certificate while `pn.nacfson.cloud` served Traefik's untrusted default certificate (`TRAEFIK DEFAULT CERT`), breaking browsers and failing iOS native app API calls:

1. **Per-Namespace Secret Coupling & Quota Collision:** Traefik's `IngressRoute.spec.tls.secretName` only reads TLS `Secret`s from the `IngressRoute`'s own namespace (`proj-pn`). Placing `pn-tls` in `proj-pn` caused cert-manager's HTTP-01 solver (which defaults to `serviceType: NodePort` when unset) to be rejected by `proj-pn`'s `ResourceQuota` (`services.nodeports: "0"`).
2. **Project Namespace Leakage:** Supporting per-project issuance required placing `Certificate`, `Challenge`, `Order`, `kubernetes.io/tls` `Secret`s, a custom `NetworkPolicy` (`allow-acme-http01-solver`), and a `ValidatingAdmissionPolicy` exception inside project namespaces—violating workload isolation and forcing projects to manage TLS machinery.
3. **Silent Renewal Failure Risk:** Without explicit `renewBefore: 720h` and read-only renewal monitoring (`scripts/verify/verify-tls.sh`), a failed renewal leaves `Ready=True` until expiry.

---

## Goals

- Terminate public HTTPS for all platform and project hostnames at Traefik via a single platform-owned `TLSStore` (`platform/default`), selecting certificates by SNI and serving Traefik's generated cert for raw-IP / unknown SNI requests.
- Remove all TLS objects, keys, ACME validation workloads, solver `NetworkPolicy` rules, and cert-manager admission exceptions from project namespaces (`proj-*`).
- Switch cert-manager HTTP-01 ACME solver Services to `serviceType: ClusterIP` across `letsencrypt-staging` and `letsencrypt-prod`.
- Enforce pre-deployment validation rules `TLS-1` through `TLS-6` in `scripts/ci/platform-preflight.py` so uncovered project hostnames or project-side TLS resources fail CI before reaching the cluster.
- Guarantee automatic issuance and renewal at `renewBefore: 720h` (30 days before expiry), with read-only operator visibility (`scripts/verify/verify-tls.sh`) flagging failures at least 14 days prior to expiry.
- Migrate live traffic across two pull requests (PR A then PR B) so `auth.nacfson.cloud` never loses its trusted certificate during rollout.

---

## Non-Goals

- **Wildcard DNS-01 Certificates (`*.nacfson.cloud`):** Explicitly excluded to avoid storing DNS-provider API credentials inside the cluster (one certificate per published hostname in the platform inventory).
- **In-Cluster Mutual TLS / Service Mesh:** Internal cluster traffic (Traefik → project pods, project → `gateway` / `vault-db-proxy`) remains plain HTTP on the cluster network (note: later OCI Kafka transport introduced WireGuard mTLS separately in [Spec 013](./spec013-oci-kafka-cluster.md)).
- **Replacing Traefik or cert-manager / `kube-system` Edits:** Keeps k3s-bundled Traefik and vendored cert-manager `v1.21.2`; tightening Traefik's cluster-wide Secret RBAC via `defaultTLSResourcesNamespace` in `kube-system` `HelmChartConfig` is noted as a future follow-up.
- **Multiple Public Entry Points or External CDN Proxying:** Single public edge IP with DNS-only resolution.

---

## Key Decisions & Clarifications

### Named Architectural Decisions (`R1`–`R9`)

- **R1 (Platform `TLSStore` & SNI Selection):** All `Certificate`s and TLS `Secret`s reside in `platform`. `TLSStore` `platform/default` lists every edge `secretName`; project `IngressRoute`s specify `tls: {}` with no `secretName`. Leaving `defaultCertificate` and `defaultGeneratedCert` unset ensures unknown SNI / raw IP requests never leak a project certificate.
- **R2 (`ClusterIP` ACME Solver):** Set `spec.acme.solvers[].http01.ingress.serviceType: ClusterIP` on `letsencrypt-staging` and `letsencrypt-prod`, eliminating `NodePort` creation (`Principle II` compliance and zero quota collision).
- **R3 (Preflight Coverage Gate):** Implement `check_edge_tls` inside `scripts/ci/platform-preflight.py` (which evaluates full per-environment Kustomize renders including Flux patches, unlike `ValidatingAdmissionPolicy` CEL which cannot cross-reference `TLSStore` and `Certificate` objects).
- **R4 (Rejected Project TLS Objects):** Reject `Certificate`, `CertificateRequest`, `Issuer`, `Order`, `Challenge`, `TLSStore`, `TLSOption`, `Secret` (`kubernetes.io/tls`), missing/non-empty `spec.tls`, non-`websecure` `entryPoints`, and missing literal `` Host(`…`) `` / `HostRegexp` in project namespaces.
- **R5 (Renewal Window & Read-Only Visibility):** Pin `renewBefore: 720h` (`30d`) on every edge `Certificate` regardless of CA lifetime changes, and ship `scripts/verify/verify-tls.sh` (using `operator-readonly-view` aggregated `cert-manager-view` permissions) failing when `Ready != True`, `renewalTime` is >1h overdue, or `< 14d` remain until `notAfter` (compensating for Let's Encrypt ending expiry emails in 2025).
- **R6 (Zero-Downtime Two-PR Migration Order):**
  - **PR A:** Switch solvers to `ClusterIP`; move `pn-tls` to `platform`; create `TLSStore platform/default` (`auth-tls`, `pn-tls`); update `proj-pn` route to `tls: {}`; delete `allow-acme-http01-solver` NetworkPolicy; add `check_edge_tls` (`TLS-1..6`) and `verify-tls.sh`; ratify Amendment `2.2.0`. **Keep `secretName: auth-tls` on `public-auth-allowlist`** so `auth.nacfson.cloud` cannot briefly serve `TRAEFIK DEFAULT CERT` if `ingress` reconciles before `tls`.
  - **Post-PR A Verification:** Confirm both hosts trusted externally and zero cert-manager objects remain in `proj-pn` (under break-glass cleanup if stale Challenge finalizers lingered).
  - **PR B:** Switch `public-auth-allowlist` to `tls: {}`; narrow `ValidatingAdmissionPolicy/gitops-managed-namespaces` cert-manager exception to `request.namespace in ['platform', 'cert-manager']`; apply `TLS-2` to `platform` `websecure` `IngressRoute`s.
- **R7 (Constitution Amendment `2.2.0` — MINOR):** Clarifies Principle V so edge TLS serving keys (`platform`) and ACME account keys (`cert-manager`) are explicitly permitted as Kubernetes `Secret`s written only by cert-manager and read only by the ingress controller and cert-manager, while strictly forbidding any project namespace/pod copy.
- **R8 (Accepted Edge Key Readers):** Traefik's k3s-managed ServiceAccount, cert-manager, Flux controllers, and break-glass; `proj-*` ServiceAccounts and `operator-readonly-view` cannot read them.
- **R9 (Local Environment Portability):** Base manifests retain `example.com` hosts and `selfsigned` `ClusterIssuer`; environment overlays (`clusters/*/layers.yaml`) patch real hostnames and `letsencrypt-prod` (or `local-rehearsal-ca`).

---

## Technical Plan (Architecture)

### 1. Certificate Inventory Contract (`certificate-inventory.md`)

**Files:**
- `deploy/platform/tls/cluster-issuers.yaml`: `selfsigned`, `letsencrypt-staging`, `letsencrypt-prod` (ACME HTTP-01 solvers declare `serviceType: ClusterIP`).
- `deploy/platform/tls/certificates.yaml`: One `Certificate` per published hostname, all in `platform`.
- `deploy/platform/tls/tls-store.yaml`: `TLSStore` `platform/default` listing every edge `secretName`.
- `clusters/<env>/layers.yaml`: `tls` layer patches mapping environment hostnames and issuer refs (`letsencrypt-prod` on cloud clusters).

```text
Public hostname ──covered by──▶ Edge certificate ──listed in──▶ Certificate inventory (TLSStore default)
       ▲                                                              │
       └──────────── referenced by Host() in ── Project route ◀───────┘ (served by SNI)
```

#### Certificate Shape

```yaml
apiVersion: cert-manager.io/v1
kind: Certificate
metadata:
  name: pn-tls
  namespace: platform
  labels:
    app.kubernetes.io/part-of: platform
spec:
  secretName: pn-tls
  dnsNames:
    - pn.example.com
  issuerRef:
    group: cert-manager.io
    kind: ClusterIssuer
    name: selfsigned
  renewBefore: 720h
  privateKey:
    algorithm: ECDSA
    size: 256
    rotationPolicy: Always
```

#### `TLSStore` Shape

```yaml
apiVersion: traefik.io/v1alpha1
kind: TLSStore
metadata:
  name: default
  namespace: platform
  labels:
    app.kubernetes.io/part-of: platform
spec:
  certificates:
    - secretName: auth-tls
    - secretName: pn-tls
```

*(Note: On current `main`, `certificates.yaml` and `tls-store.yaml` have since been expanded to also include `health-tls` and `blog-tls` following the identical pattern.)*

#### Procedures: Adding & Removing Hostnames

- **Add a hostname:** (1) Append `<label>-tls` `Certificate` to `certificates.yaml` (`example.com`, `selfsigned`); (2) Append `- secretName: <label>-tls` to `tls-store.yaml`; (3) Add `tls` layer patch in `clusters/<env>/layers.yaml`; (4) Ensure public DNS points to edge IP and port `80` is reachable; (5) Pass `platform-preflight` for all environments.
- **Remove a hostname:** Remove the project route's `Host()` first (or in the same PR), then remove the `TLSStore` entry, `Certificate`, and cluster patch (`TLS-5` blocks the reverse order).

### 2. Project Route TLS & App Handoff Contract (`project-route-tls.md` & `handoff-project-pn.md`)

```yaml
apiVersion: traefik.io/v1alpha1
kind: IngressRoute
metadata:
  name: project-pn-ingress
  namespace: proj-pn
spec:
  entryPoints:
    - websecure
  tls: {}
  routes:
    - match: Host(`pn.example.com`)
      kind: Rule
      middlewares:
        - name: strip-forged-headers
          namespace: platform
      services:
        - name: pn-frontend
          port: 80
```

#### Application Responsibilities (`handoff-project-pn.md`)

- **Traffic Wire Flow:** `Visitor ──HTTPS (trusted cert)──▶ Traefik (platform) ──plain HTTP──▶ Project Pods (proj-*)`.
- **Must Remove / Never Add:** Certificate/key files, TLS listeners (`443` / `ListenAndServeTLS`), or in-app HTTP→HTTPS redirects (which cause redirect loops because pods receive plain HTTP from Traefik).
- **Must Keep:** HTTPS-aware URLs built from config or `X-Forwarded-Proto` / `X-Forwarded-Host` (preserved by `strip-forged-headers`), `Secure` + `HttpOnly` + `SameSite` cookies, trusted proxy header settings scoped to Traefik, standard TLS verification on outbound HTTPS calls (e.g., Google OAuth), and plain HTTP for internal cluster calls (`http://gateway.identity.svc...`).

### 3. Preflight TLS Rules Contract (`preflight-tls-rules.md`)

Implemented in `check_edge_tls(candidate_docs, project_docs, platform_docs)` in `scripts/ci/platform-preflight.py`, returning violations under `"rule": 2` with project messages suffixed by `"; last accepted door is not replaced"`:

| Rule ID | Scope | Rejects | `detail` Message Prefix |
| :--- | :--- | :--- | :--- |
| **TLS-1** | Project namespaces | Kinds `Certificate`, `CertificateRequest`, `Issuer`, `Order`, `Challenge`, `TLSStore`, `TLSOption`; `Secret` with `type: kubernetes.io/tls` | `TLS objects are platform-owned; <Kind> is not allowed in project namespace <ns>` |
| **TLS-2** | Project `IngressRoute` (PR A); also `platform` `IngressRoute` on `websecure` (PR B) | `spec.tls` missing, or containing any key (`secretName`, `certResolver`, `store`, `options`, `domains`) | `route must declare tls: {} and let the platform select the certificate` |
| **TLS-3** | Project `IngressRoute` | `spec.entryPoints` ≠ `["websecure"]` | `project route entry point must be websecure only` |
| **TLS-4** | Project `IngressRoute` routes | `match` without literal `` Host(`…`) ``, or containing `HostRegexp`, `HostSNI`, or `HostHeader` | `route match must name its hostname with Host()` |
| **TLS-5** | Project `IngressRoute` routes | Extracted lowercase hostname ∉ `covered_hosts` | `hostname <h> has no platform certificate; add it to deploy/platform/tls first` |
| **TLS-6** | Platform render | >1 `TLSStore` named `default` or outside `platform`; listed `secretName` without matching `Certificate` in `platform`; `defaultCertificate`/`defaultGeneratedCert` set; duplicate hostname across inventory certificates; edge `Certificate` outside `platform` | `certificate inventory: <reason>` |

- **`covered_hosts` Computation:** Lowercase union of `spec.dnsNames` from `platform` `Certificate` objects whose `spec.secretName` is listed in `TLSStore platform/default`. Extracted via regex `Host\(([^)]*)\)` and backticked literals. Absence of a `TLSStore` is not a `TLS-6` error alone; if any project route exists, `covered_hosts` is empty and `TLS-5` rejects it cleanly.

### 4. Data Model & Certificate State Lifecycle

Entities: `PublicHostname` (lowercase FQDN, single owner, max 1 inventory cert), `EdgeCertificate` (`platform`, `ECDSA` 256 `rotationPolicy: Always`, `renewBefore: 720h`), `CertificateInventory` (`TLSStore platform/default`), `ProjectRoute` (`websecure`, `tls: {}`, literal `Host()`), and supporting objects (`ClusterIssuer` `ClusterIP` solvers, `ValidatingAdmissionPolicy/gitops-managed-namespaces` scoped to `['platform', 'cert-manager']`, deleted `proj-pn/allow-acme-http01-solver`).

```text
              create / dnsNames change
                       │
                       ▼
   ┌──────────────▶ Issuing ───success──▶ Ready ───renewalTime reached──┐
   │                  │                     ▲                          │
   │               failure                  └──────success─────────────┤
   │                  ▼                                                │
   └──backoff──── Failed (Ready=False on first issue;                  │
                  Ready=True + Issuing=False on renewal) ◀──failure────┘
                       │
                  notAfter passed
                       ▼
                    Expired (Ready=False)
```

| State | Visible Signal (`verify-tls.sh`) |
| :--- | :--- |
| Ready | `Ready=True`, `renewalTime` in future |
| Renewal overdue | `Ready=True`, `renewalTime` >1h in past → **alert** (≥30d before expiry) |
| Failed (first issue) | `Ready=False` → **alert** |
| Near expiry | `< 14` days to `notAfter` → **alert** |

---

## Alternatives Considered

- **Keeping Per-Project `Certificate`s & Fixing Only `serviceType: ClusterIP`:** Rejected because it leaves TLS objects, ACME solver `NetworkPolicy` exceptions, and cert-manager admission exceptions inside every project namespace.
- **Replicating TLS `Secret`s into Project Namespaces (Reflector / External Secrets):** Rejected because it duplicates private key material into project namespaces and adds controller overhead.
- **Traefik Built-In ACME (`certResolver` / `acme.json`):** Rejected because keys sit inside `kube-system` (`HelmChartConfig`), restrict Traefik to single-replica operation, and lose cert-manager status visibility.
- **Wildcard `*.nacfson.cloud` via DNS-01:** Rejected as out of scope because it requires storing a DNS-provider API credential in-cluster.
- **Kubernetes Gateway API with `ReferenceGrant`:** Rejected as an unnecessarily large routing migration when `TLSStore` solves the requirement natively.
- **Enforcing Hostname Coverage via `ValidatingAdmissionPolicy` CEL Only:** Rejected because CEL admission rules cannot cross-reference `TLSStore` and `Certificate` objects; `platform-preflight.py` sees the full render.
- **Delivering Edge Keys from OpenBao via Sync Controller:** Rejected because Traefik still requires a Kubernetes `Secret` in-cluster for TLS handshakes, adding complexity without removing the `Secret`.
- **Single-PR Migration (Switching `auth` & `pn` Together):** Rejected because `tls` depends on `ingress` in Flux; switching `auth` to `tls: {}` before `TLSStore` exists could briefly expose `TRAEFIK DEFAULT CERT` on `auth.nacfson.cloud`.

---

## Non-Functional Requirements

- **Security & Governance:**
  - Ratified Constitution Amendment `2.2.0` (PR #31) scoping edge TLS `Secret`s strictly to `platform` and ACME account keys strictly to `cert-manager`.
  - Project namespaces hold zero TLS objects (`TLS-1`), zero `NodePort`s, and zero cert-manager VAP bypasses (`ValidatingAdmissionPolicy/gitops-managed-namespaces` restricted to `['platform', 'cert-manager']`).
- **Performance & Availability:**
  - `auth.nacfson.cloud` maintains 100% trusted uptime throughout PR A and PR B migration.
  - `pn.nacfson.cloud` issued via `ClusterIP` solver within ~1 minute of PR A reconcile (target `< 15 min`), with HTTP→HTTPS `301` redirect and zero project quota consumption.
- **Validation & Rollout Record (`validation.md` & `handoff-session.md`):**
  - `tests/preflight` passed 21 tests covering `valid_tls_render.yaml`, `tls_project_certificate.yaml` (`TLS-1`), `tls_route_secret_name.yaml` (`TLS-2`), `tls_route_web_entrypoint.yaml` (`TLS-3`), `tls_route_host_regexp.yaml` (`TLS-4`), `tls_uncovered_host.yaml` (`TLS-5`), `tls_store_missing_secret.yaml` (`TLS-6`), and `tls_platform_route_secret_name.yaml`.
  - `shellcheck`, `yamllint deploy/platform/tls/`, and `./scripts/ci/render-validate.sh` passed across both `local-k3s` and `vps-k3s`.
  - Live cluster verification after PR A (PR #32): `platform/auth-tls` and `platform/pn-tls` issued by Let's Encrypt `YE1`, `proj-pn` empty of cert-manager/TLS resources, and external HTTPS + HTTP→HTTPS redirects verified.

---

## Implementation & Verification Reference

- **Canonical Contract & Guides:**
  - [`contracts/CONTRACT_TLS_INGRESS.md`](../../contracts/CONTRACT_TLS_INGRESS.md)
  - [`CONSTITUTION.md`](../governance/CONSTITUTION.md) (Principle V & Amendment `2.2.0`)
  - [`docs/tls-certificates.md`](../explanation/tls-certificates.md)
- **Platform & Project Manifests:**
  - [`deploy/platform/tls/cluster-issuers.yaml`](../../deploy/platform/tls/cluster-issuers.yaml), [`certificates.yaml`](../../deploy/platform/tls/certificates.yaml), [`tls-store.yaml`](../../deploy/platform/tls/tls-store.yaml), [`kustomization.yaml`](../../deploy/platform/tls/kustomization.yaml)
  - [`deploy/platform/ingress/ingress-allowlist.yaml`](../../deploy/platform/ingress/ingress-allowlist.yaml)
  - [`deploy/platform/governance/manual-change-policy.yaml`](../../deploy/platform/governance/manual-change-policy.yaml)
  - [`deploy/projects/pn/workloads/ingress-route.yaml`](../../deploy/projects/pn/workloads/ingress-route.yaml), [`deploy/projects/pn/boundary/kustomization.yaml`](../../deploy/projects/pn/boundary/kustomization.yaml)
- **Preflight, CI & Verification:**
  - [`scripts/ci/platform-preflight.py`](../../scripts/ci/platform-preflight.py) (`check_edge_tls`)
  - [`scripts/ci/render-validate.sh`](../../scripts/ci/render-validate.sh), [`scripts/ci/render-invariants.py`](../../scripts/ci/render-invariants.py)
  - [`scripts/verify/verify-tls.sh`](../../scripts/verify/verify-tls.sh)
  - [`tests/preflight/test_platform_preflight.py`](../../tests/preflight/test_platform_preflight.py)
  - Fixtures: [`valid_tls_render.yaml`](../../tests/preflight/fixtures/valid_tls_render.yaml), [`tls_project_certificate.yaml`](../../tests/preflight/fixtures/tls_project_certificate.yaml), [`tls_route_secret_name.yaml`](../../tests/preflight/fixtures/tls_route_secret_name.yaml), [`tls_route_web_entrypoint.yaml`](../../tests/preflight/fixtures/tls_route_web_entrypoint.yaml), [`tls_route_host_regexp.yaml`](../../tests/preflight/fixtures/tls_route_host_regexp.yaml), [`tls_uncovered_host.yaml`](../../tests/preflight/fixtures/tls_uncovered_host.yaml), [`tls_store_missing_secret.yaml`](../../tests/preflight/fixtures/tls_store_missing_secret.yaml), [`tls_platform_route_secret_name.yaml`](../../tests/preflight/fixtures/tls_platform_route_secret_name.yaml)

---

*Consolidated from legacy Spec-Kit `specs/008-platform-tls-termination/` into EGM format.*
