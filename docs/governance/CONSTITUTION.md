# nacfson_pipeline Constitution

**Version**: 4.1.0 | **Updated**: 2026-12-17

Architecture definitions and platform exceptions live in [`docs/designs/SITEMAP.md`](../designs/SITEMAP.md); enforced schemas live in [`contracts/README.md`](../../contracts/README.md).

## Dependencies

- **Architecture Designs**: [`docs/designs/SITEMAP.md`](../designs/SITEMAP.md) (`Spec 001`–`Spec 015`, `Spec 017`, `Spec 018`)
- **Isolation & 1/n Budgets**: [`contracts/CONTRACT_ISOLATION_BUDGET.md`](../../contracts/CONTRACT_ISOLATION_BUDGET.md) (`Spec 001`, `004`, `012`, `017`)
- **Auth Door & Private LAN Dashboards**: [`contracts/CONTRACT_AUTH_DOOR.md`](../../contracts/CONTRACT_AUTH_DOOR.md) (`Spec 001`, `006`, `009`)
- **Edge TLS & Public Ingress**: [`contracts/CONTRACT_TLS_INGRESS.md`](../../contracts/CONTRACT_TLS_INGRESS.md) (`Spec 008`, `015`, `018`)
- **Database & OpenBao Vault**: [`contracts/CONTRACT_DATABASE.md`](../../contracts/CONTRACT_DATABASE.md) (`Spec 002`, `005`, `012`)
- **Probes, Logs & OCI Telemetry**: [`contracts/CONTRACT_PROBES_READINESS.md`](../../contracts/CONTRACT_PROBES_READINESS.md), [`contracts/CONTRACT_LOG_SCHEMA.md`](../../contracts/CONTRACT_LOG_SCHEMA.md), [`contracts/CONTRACT_OPS_EVENTS.md`](../../contracts/CONTRACT_OPS_EVENTS.md) (`Spec 007`, `011`, `013`, `014`)
- **Code Review & Comment Ban**: [`REVIEW.md`](REVIEW.md)

## Core Rules

1. **GitOps & Reviewed IaC**: Cluster state reconciles only from Git via pull-based FluxCD with zero stored repo credentials or write access; stateful PVCs/namespaces stay prune-protected. Cloud Terraform applies from reviewed saved plans (`Spec 004`, `015`).
2. **Immutable Artifacts**: Built multi-arch (`amd64`/`arm64`) images MUST use `@sha256` digests on GHCR or public GAR; third-party images MUST use exact version tags (`Spec 005`, `012`).
3. **Tenant Isolation & 1/n Budgets**: `proj-*` namespaces MUST enforce `Restricted` Pod Security, non-root execution, `capabilities.drop: ["ALL"]`, `automountServiceAccountToken: false`, `ClusterIP`-only Services, default-deny `NetworkPolicy`, and Guaranteed QoS within `1/n` slices (`CONTRACT_ISOLATION_BUDGET.md`).
4. **Public Edge vs. Private LAN Keycloak Dashboards**: Public internet ingress exposes only declared project doors, minimal OIDC sign-in/revocation routes, the read-only public status page (`Spec 018`), and platform-owned TLS (`deploy/platform/tls/`). Operator and observability web dashboards MAY run over HTTP/HTTPS on a restricted private LAN or WireGuard network authenticated by **Keycloak identity** `(issuer, subject)` (`CONTRACT_AUTH_DOOR.md` §6).
5. **Stdlib Auth & Fail-Closed Permissions**: Shared sign-in (`mode: shared`) uses the Go `1.22` stdlib gateway (zero external Go modules) with online CSRF-protected session revocation; authorization fails closed per application (`CONTRACT_AUTH_DOOR.md`).
6. **Zero-Plaintext Secrets**: Plaintext secrets MUST NEVER enter Git, logs, env vars, or tenant `Secret` objects. Backend credentials live in OpenBao (`vault`) behind Vault proxies; narrow platform-only exceptions live exclusively in `Spec 008`, `012`, `013`, and `014`.
7. **Portability**: Application source code MUST run unchanged across `local-k3s`, `vps-k3s`, `gke`, and `eks` via overlays (`Spec 012`).
8. **No Comments in Code**: Executable code, scripts, manifests, IaC, templates, and configs MUST NOT contain human comments or docstrings (machine directives and generated/vendored files excluded); explanations belong in Markdown or HTML docs (`REVIEW.md`).
9. **Verification Gates**: Revisions MUST pass secret scanning, schema/render validation, `platform-preflight`, and documented backup-restore checks (`Spec 004`, `012`).
