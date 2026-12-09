# nacfson_pipeline Constitution

## Core Principles

### I. Declarative Configuration as Single Source of Truth (Continuous GitOps)
All declarative configurations, workload definitions, and environment profiles MUST reside in Git. Each environment MUST track a protected deployment source. Changes MUST reach a cluster only through an in-cluster, pull-based reconciler (FluxCD) running as ordinary cluster workloads, and only after a revision has passed that environment's required checks, including `platform-preflight`. The reconciler MUST apply declarations in explicit dependency order, correct drift, and prune removed declarations. Persistent data declarations (volume claims and database or vault storage) MUST be protected from pruning. The reconciler MUST NOT store, decrypt, generate, or deliver secret material. It MUST read the repository without any repository credential stored in the cluster, and MUST have no write access to the repository. Manual cluster changes are prohibited except the one-time reconciler installation and documented break-glass actions (for example reconciliation suspend/resume, vault unseal, emergency changes, and verification exercises). Any break-glass change MUST be reconciled back to Git. Rollback MUST be performed by reverting the deployment source. Images built by this project MUST be referenced by immutable SHA256 digests. Third-party images MUST be pinned to an exact upstream version tag; floating tags (such as `latest` or `16-alpine`) are prohibited.
*Rationale:* Operator-applied ordering skipped declarations, left drift and orphaned objects, and depended on one workstation's credentials. Pull-based reconciliation keeps the management interface closed to inbound automation.

### II. Strict Workload Isolation & Restricted Pod Security
All project namespaces MUST enforce the Kubernetes Restricted Pod Security profile through Pod Security Admission (audit and warn modes are strictly prohibited). Application containers MUST run as non-root and drop all capabilities, permitting at most `NET_BIND_SERVICE`. Workloads MUST run under dedicated platform-provisioned ServiceAccounts with automatic API token mounting disabled. Project pods MUST NOT mount service-account tokens or access the Kubernetes API. Project Services MUST be ClusterIP only; NodePort and LoadBalancer services represent perimeter bypasses and MUST be rejected. Cross-workload traffic MUST be constrained by explicit NetworkPolicies.

### III. Defense-in-Depth Identity & Decoupled Authorization
Public ingress MUST expose only the minimal browser-facing OIDC routes and authenticated session revocation. Administrative consoles (including Keycloak `/admin/`, master realm, metrics port 9000, and health endpoints) MUST NEVER be exposed via public ingress and require private, authenticated cluster access. *Private, authenticated cluster access* means a path that never passes through public ingress or a public load balancer, admits only a named operator identity with strong authentication (multi-factor sign-in to the cloud identity provider, or an SSH private key held only by the operator) before any request reaches the cluster, and is then authorized by Kubernetes RBAC. The endpoint of that path (for example, a managed Kubernetes API endpoint gated by cloud IAM, or SSH to a node) MAY be reachable from the internet. Shared accounts and anonymous access MUST NOT be used, and cluster administrator credentials MUST NOT be committed to Git or shared between people. Administrative consoles are reached only through that path (for example, `kubectl port-forward`), never through a published hostname. Platform authentication MUST be handled via a custom Go gateway built strictly with the Go standard library (zero runtime third-party dependencies). The shared sign-in service establishes who a user is only after a project asks. It does not select the project's published addresses. A project that uses shared sign-in verifies a confirmed identity for signature, issuer, audience, and expiration. A project that does not use shared sign-in has no connection to the sign-in service. Platform identity is strictly `(issuer, subject)`—email addresses MUST NOT serve as persistent unique identifiers. Identity establishment does NOT grant application permissions; projects MUST explicitly declare business authorization, and missing declarations MUST fail closed.

### IV. Bounded Resource Allocation & 1/n Budgeting
Every container MUST define explicit CPU and memory requests and limits; unbounded borrowing or unconstrained memory execution is prohibited. Compute resources MUST be allocated according to a deterministic 1/n project model: application capacity equals measured node allocatable capacity minus platform reservations, divided equally across deployed projects. The aggregate resource consumption of a project (accounting for peak concurrency, rollout surge, Jobs, and CronJobs) MUST fit within its assigned slice. Candidate revisions exceeding project budgets or decreasing existing memory limits during the interim freeze MUST be rejected before application. Platform-managed namespace ResourceQuotas act as non-bypassable admission backstops.

### V. Isolated Shared Persistence & Zero Plaintext Secrets (Centralized Cluster Vault)
Initial persistent database storage MUST be operated via a standard PostgreSQL instance (deployed via a Kubernetes StatefulSet without complex operator dependencies) backed by persistent disk storage, with strict per-project database and role isolation. Projects MUST connect via restricted roles and MUST NOT access Keycloak data, administrative endpoints, or peer project databases. Persistent Volume Claims MUST be backed by node storage and survive ordinary pod lifecycles. The deployment contract MUST maintain universal compatibility allowing seamless substitution with external managed database endpoints (e.g., AWS RDS or GCP Cloud SQL). Plaintext secret material MUST NEVER be committed to Git, embedded in Helm values, output in build logs, or transmitted in communication channels. All platform and project backend credentials (database passwords, container registry tokens, signing keys, external API credentials) MUST be stored, managed, and executed exclusively within a self-hosted internal cluster Vault inside an isolated trusted execution boundary. Backend credentials MUST NOT be delivered to application nodes or project pods through Kubernetes Secrets, environment variables, volume mounts, or in-memory responses. Applications and nodes MUST invoke authorized operations through protected Vault integrations that execute on their behalf, receiving only sanitized operational results. Strictly segregated credentials MUST be maintained between operational duties (e.g., session revocation credentials separated from client provisioning credentials).

**Edge TLS key exception.** Private keys that the platform ingress presents for public TLS (edge certificate keys) and certificate-authority account keys (ACME account keys) are ingress material, not backend credentials. They MAY be stored as Kubernetes Secrets, only in the `platform` namespace (edge certificate keys) and the `cert-manager` namespace (ACME account keys). They MUST be generated and rotated inside the cluster by the certificate manager and MUST NEVER be committed to Git. They MUST NOT be created in, copied to, or mounted by any project namespace or project pod. Only platform components (the ingress controller, the certificate manager, and the reconciler) and the break-glass group may read them; project workloads and read-only operator access MUST NOT be able to read them. This exception covers no other credential.
*Rationale:* The ingress controller needs the key in memory for every TLS handshake and cannot call Vault per connection. A Vault sync would still produce a Kubernetes Secret, and would make public HTTPS depend on manual Vault unseal. Edge keys are short-lived, rotated on every renewal, and revocable.

**Kafka transport key exception (Amendment 2.5.0).** Key material that carries log traffic to the OCI Kafka cluster (Spec 013) is transport material, not a backend credential. It MAY be held as Kubernetes Secrets only as follows: WireGuard slot private keys in Secret `oci-link/wg-slot-keys`, created in the cluster by the `wg-slot-keygen` Job; Kafka client keys for `fluent-bit-gke` and `ops-relay` as cert-manager Secrets in `observability`; and the Kafka CA key in `cert-manager`. All of them MUST be generated inside the cluster, MUST NEVER be committed to Git, and MUST NOT be created in, copied to, or mounted by any project namespace or project pod. Kafka TLS private keys for the Kafka VMs are generated on each VM and never leave it; only their signing requests reach the cluster. WireGuard private keys of the Kafka VMs are also generated on each VM and MAY leave it only to OpenBao; WireGuard private keys (GKE slots and OCI brokers) MAY be backed up in OpenBao under `kv/data/wireguard/**` (Amendment 3.2.0).

**OCI observability UI credential exception (Amendment 3.0.0).** On the external OCI `A1-1` host running private Grafana (Spec 014), the local Grafana administrator password MAY reside in a host-local file `/etc/grafana/admin-password` (`0400`, owned by UID `472:472`), bind-mounted read-only into the Grafana container via `GF_SECURITY_ADMIN_PASSWORD__FILE` (never committed to Git, never exposed in container environment variables, and never stored as a Kubernetes Secret). All backend credentials and Discord webhooks MUST remain exclusively inside GKE OpenBao. Operator access to Grafana on `10.200.0.11:3000` MAY use static per-device WireGuard peers (`10.201.1.0/28`) isolated by `A1-1` `nftables` to TCP `3000` only (dropping `:9092`, `:9093`, and `:22`).

**Cloud KMS seal wrapper exception.** On managed cloud Kubernetes environments where worker nodes undergo automatic operating-system upgrades (such as GKE), the internal cluster Vault (`openbao` in namespace `vault`) MAY wrap its master seal key with a single external Cloud KMS symmetric key (`seal "gcpckms"` or cloud equivalent) solely to enable unattended auto-unseal across node restarts. Authentication to the Cloud KMS endpoint MUST use keyless pod identity (such as GKE Workload Identity bound exclusively to `ServiceAccount/openbao`) over restricted internal or Private Google Access endpoints; static cloud service-account keys, KMS credentials in Kubernetes Secrets, or `0.0.0.0/0` internet egress on the Vault pod remain strictly prohibited. All platform and project backend secrets continue to reside encrypted inside the self-hosted cluster Vault.
*Rationale:* Managed Kubernetes node pools periodically cordon, drain, and reboot worker nodes for kernel security patches. Without an envelope seal wrapper, a reboot leaves the cluster Vault sealed and causes a full platform outage until manual operator intervention.

### VI. Environmental Portability Without Code Changes
The platform deployment contract MUST run consistently across local native k3s, single VPS k3s, EKS, and GKE without modifying application source code. Differences in ingress controllers, persistent storage classes, external database endpoints, and image-pull secrets MUST be handled purely via environment-specific configuration. Colocated single-VPS deployment represents the initial footprint, not a structural barrier to future horizontal scale, separate database nodes, or high-availability migration.

### VII. Distinct Lifecycle Signals for Dependent Project Workloads
Always-on project HTTP workloads that include a site frontend depending on a project backend MUST declare three separate health roles: startup, readiness, and liveness. Startup MUST prove the frontend can reach the backend's process-availability signal at least once before the frontend is considered started. Readiness MUST continuously prove that same frontend-to-backend process-availability hop after startup; a readiness failure is the explicit "unconnected from backend" signal on the **cluster hop**, withholds new traffic from that instance, and is the durable hook reserved for future operator notifications. Liveness MUST verify only that the local process is alive and MUST NOT depend on peer or data-store reachability. Backend readiness, when declared, MUST reflect required data-dependency readiness rather than process aliveness alone. Always-on project app containers MUST explicitly declare an always-restart policy. Readiness failures MUST NOT by themselves restart containers after startup has succeeded. Push notification delivery is not required by this principle; consumers MAY be added later that watch the readiness disconnect signal without inventing a parallel probe type.

For public browser SPAs that call the project API on the project's published origin, "frontend can access backend" MUST ALSO include a **browser API origin allowlist**: the backend MUST declare the environment public app origin (`PUBLIC_APP_URL`) and MUST include that origin in its CORS allowlist (`ALLOWED_ORIGINS`). Cluster startup/readiness success on the process-availability hop MUST NOT be treated as proof that browser `/api` fetches succeed. Browser-shaped validation (Origin + CORS preflight asserting `Access-Control-Allow-Origin`) MUST be part of acceptance for such projects. Encoding CORS header assertions into kubelet `httpGet` readiness is not required when Git-declared allowlists plus synthetic validation cover the contract.
*Rationale:* Collapsing boot ordering, continuous disconnect detection, and process restart into one check either hides temporary unconnected states or causes restart storms. Separating startup from readiness keeps boot gating and the future notification surface explicit. Treating only the in-cluster hop as "access" hides CORS allowlist failures that leave pods Ready while the SPA reports it cannot connect.

## Security, Isolation & Architectural Constraints

- **Minimal Gateway Dependencies:** The authentication gateway MUST use Go standard-library cryptographic primitives, TLS, HTTP, and JSON functionality. Third-party Go modules, external gateway frameworks, Redis, or OAuth2 Proxy MUST NOT be introduced into the runtime image.
- **Fail-Closed Session Authority:** When a project asks the sign-in service to confirm a session, failure or unavailability leaves the visitor unsigned-in for that part. A project that does not use sign-in continues to answer while the sign-in service is unavailable. The sign-in service is not placed on the project's door. Online sign-out of a confirmed session stays.
- **Online Current-Session Revocation:** Users MUST be able to terminate their active platform session across all protected projects via an authenticated, CSRF-protected gateway endpoint. The revocation MUST invalidate subsequent requests immediately on the cluster network without waiting for access token expiration.
- **Public Surface Allowlist:** Ingress routing rules MUST reject all traffic to internal endpoints, including Keycloak administrative consoles, management ports, and cluster internal JWKS/introspection channels.
- **Controlled Ingress Bypass Prevention:** Platform admission controls and preflight validations MUST reject project manifests defining NodePort/LoadBalancer Services, hostPath mounts, host namespaces, or privileged container security contexts.
- **Probe Role Separation:** For dependent project frontend/backend pairs, startup checks gate first backend reachability on the cluster hop; readiness checks continuously expose frontend-to-backend unconnected state for traffic admission and future notifications; liveness checks remain process-local. Status endpoints used for these checks stay subject to the public-surface allowlist and MUST NOT imply that Keycloak or platform-admin health may be exposed publicly.
- **Browser API Origin Allowlist:** Public SPA projects MUST declare `PUBLIC_APP_URL` and include that origin in backend `ALLOWED_ORIGINS`. Ready cluster hops MUST NOT be accepted as sufficient proof of browser `/api` access when the allowlist omits the public origin.
- **Platform-Owned Edge TLS:** Public TLS MUST terminate at the platform ingress, which selects the certificate by requested hostname from a platform-owned certificate inventory. Projects MUST NOT declare certificates, certificate issuers, certificate-authority challenges, TLS stores, TLS options, or TLS Secrets, and project routes MUST NOT reference a certificate. Domain-ownership challenge workloads MUST run only in platform namespaces as ClusterIP services. Pre-deployment validation MUST reject a project route whose hostname is not covered by the platform inventory.

## Deployment Quality Gates & Verification Standards

- **Capacity & Budget Verification:** Candidate deployment revisions MUST be verified against actual, observed node allocatable capacity by the automated `platform-preflight` required check before they can be promoted to an environment's deployment source. The platform reservation MUST include the reconciler's own resource footprint.
- **Interim Memory Limit Freeze:** Until the dynamic allocation lifecycle policy is formally ratified, revisions that reduce an existing workload's memory limits, or introduce new projects that force existing project slices below their deployed peak memory envelope, MUST be rejected prior to application.
- **Multi-Architecture Image Packaging:** Applications MUST be built and packaged into multi-architecture OCI images (supporting both Linux AMD64 and ARM64) pushed to a publicly readable Google Artifact Registry (GAR) repository or GHCR and referenced in manifests by immutable SHA256 digests.
- **Restoration Verification for Backups:** When optional scheduled backups are enabled (default daily at 00:00 UTC with 7-day retention), backup validity MUST be proven via documented, successful restore exercises on a clean environment. Unexercised backups MUST NOT be considered disaster recovery assets.
- **Automated Manifest Validation:** Helm templates and Kustomize overlays MUST render cleanly with pinned tool versions and pass schema validation against target Kubernetes API versions.
- **Repository Secret Hygiene:** The repository is public. Every candidate revision MUST pass secret scanning, and the full history MUST pass a secret scan before the repository's visibility is widened. Any real credential that has appeared in Git history, encrypted or not, MUST be treated as exposed and rotated.
- **No Comments in Code:** Code MUST NOT contain comments. *Code* is every file a program reads, runs, or applies: source code, scripts, infrastructure as code, Kubernetes manifests, container build files, CI workflows, configuration files, and templates. Documentation is not code: Markdown documents (`.md`) and HTML documentation pages (such as `docs/platform-architecture.html` and the pages under `agy_plan/html/`). A *comment* is any text the language or format ignores and that exists for human readers, including line, block, and trailing comments, commented-out code, Python docstrings, and Go doc comments; a comment inside code embedded in another file (for example, a script inside a manifest) is still a comment. Explanations MUST be written in Markdown documents instead (specs, contracts, runbooks, `README.md`, or a `.md` file beside the code). Machine-read directives that change how a tool behaves are not comments and are allowed: shebang lines, Go compiler directives (such as `//go:build` and `//go:embed`), container build parser directives (such as `# syntax=`), and linter or analyzer directives (such as `# shellcheck`, `# noqa`, and `//nolint`). Generated files (such as `.terraform.lock.hcl` and `go.sum`) and third-party files vendored unchanged from upstream are exempt. Code review enforces this rule: a reviewer MUST block a change that adds a comment to code.

## Governance

- **Supremacy & Precedence:** This Constitution is the authoritative standard for system architecture, workload security, resource boundaries, and operational procedures in `nacfson_pipeline`. Manifests, charts, and operational changes that contradict this document MUST NOT be approved or deployed.
- **Amendment Process:** Amendments to this Constitution require:
  1. A clear, documented rationale outlining the technical necessity or architectural evolution.
  2. An impact assessment detailing security, resource quota, and environmental portability consequences.
  3. A formal semantic version bump approved by the repository maintainer.
  4. Migration plans for existing deployed projects when breaking governance changes occur.
- **Versioning Policy:**
  - **MAJOR (X.0.0):** Incompatible governance shifts, removal or weakening of core security/isolation principles, or structural changes to the deployment model.
  - **MINOR (1.X.0):** Addition of new principles, new supported workload types, expansion of platform services, or material tightening/phasing of standards.
  - **PATCH (1.0.X):** Clarifications, wording refinements, documentation synchronization, and non-semantic corrections.
- **Compliance Review:** All pull requests and candidate revisions MUST be verified for compliance with this Constitution during code review and pre-deployment execution.

## Amendment 2.0.0

**Rationale**: Visitors open a project without the sign-in service standing on that road. The sign-in service remains the only shared way to establish who a user is, and only when that project asks.

**Impact**:

- Security: `none` projects have no platform identity. `shared` projects still reject a missing, forged, expired, or foreign identity on the parts that need a known user. Admin routes stay private.
- Resource quota: Unchanged.
- Portability: Unchanged. The door remains configuration, not application code.

**Migration**: Project PN declares `shared`. Its site and API addresses stay. `forward-auth` is removed from those routes. Ports 80 and 8080 stay aligned with its NetworkPolicy. Egress to the gateway on port 8080 is added for session confirmation only.

**Maintainer approval**: This major bump is written in the working tree and is not approved for commit. Do not commit version 2.0.0 until the repository maintainer approves it.

## Amendment 2.1.0

**Rationale**: Project PN needs an explicit frontend-to-backend connection contract covering **both** the cluster process-availability hop and the browser API origin allowlist. Startup must wait for the first successful backend reachability hop. Readiness must continuously expose **cluster** unconnected state as the operator-visible signal reserved for future notifications, without using liveness (and restart storms) for soft disconnects. Always-on app workloads must declare always-restart explicitly. Public SPA API access must declare `PUBLIC_APP_URL` inside `ALLOWED_ORIGINS`, because Ready probes alone do not prevent CORS preflight failures that surface as SPA "could not connect" errors.

**Impact**:

- Security: Unchanged isolation and public-surface rules. Probe targets remain project status checks on the existing frontend-to-backend allowlist; platform-admin and Keycloak health stay private. CORS origins are public URLs, not secrets.
- Resource quota: Negligible probe overhead only; no slice formula change.
- Portability: Unchanged for probes across environments. Per-environment public origins stay in Flux patches.
- Operations: Frontend not-ready remains the durable **cluster** disconnect hook. Browser origin allowlist + synthetic CORS checks are required acceptance for public SPA projects. Push notification delivery remains deferred.

**Migration**: Update Project PN frontend to declare startup and readiness checks against the backend process-availability signal, keep frontend liveness process-local, point backend readiness at dependency readiness, set explicit always-restart on frontend and backend, and declare `PUBLIC_APP_URL` / `ALLOWED_ORIGINS` (with env patches) so the public door origin is CORS-allowlisted. Align feature `007-pn-readiness-restart` with Principle VII. Do not ship notification sinks in the same migration.

**Maintainer approval**: This minor bump is written in the working tree with Principle VII and depends on the still-unapproved 2.0.0 draft lineage. Do not commit version 2.1.0 until the repository maintainer approves the constitution revision set.

## Amendment 2.2.0

**Rationale**: Public TLS belongs to the platform. Projects publish a hostname by routing only. Feature `008-platform-tls-termination` found that placing certificates and their domain-ownership challenge workloads in a project namespace collided with the project quota (no node ports), so Project PN never received a trusted certificate. The ingress controller must hold edge private keys in memory, which Principle V did not address: keys held as Kubernetes Secrets for the sign-in host (since cert-manager was introduced) already conflicted with its wording.

**Impact**:

- Security: Tightened for projects. Projects lose every TLS object, the challenge firewall exception, and the certificate-manager admission exception. Edge and ACME account keys are explicitly allowed as Kubernetes Secrets only in `platform` and `cert-manager`, readable only by platform components and break-glass. Backend credentials stay Vault-only. Challenge services become ClusterIP, so no node port opens.
- Resource quota: Unchanged for projects. Short-lived challenge pods count against the platform reservation.
- Portability: Unchanged. Certificate source and hostnames differ only through environment-specific configuration.

**Migration**: Move the Project PN certificate to the `platform` namespace and serve all edge certificates from one platform certificate inventory. Change project routes to select certificates by hostname only. Remove the Project PN challenge NetworkPolicy, and narrow the certificate-manager admission exception to `platform` and `cert-manager`. Add pre-deployment rejection of project TLS objects and uncovered hostnames. Delivered by feature `008-platform-tls-termination` in two steps, so the sign-in host keeps a trusted certificate.

**Maintainer approval**: Requested by the repository maintainer on 2026-10-12 (analysis finding C1 of feature 008, option A). Merging this amendment's pull request records approval. This minor bump builds on the 2.0.0 and 2.1.0 records above, which are still marked unapproved; the maintainer's merge approves the revision set 2.0.0–2.2.0.

## Clarification 2.2.1

**Rationale**: Project log collection needs a read-only view of container log files on the node, and that mount is a platform collector, not a project workload.

The log collector in the platform namespace `observability` may mount `/var/log/pods` read-only through `hostPath`. It is not a project workload, so Principle II and the `hostPath` rejection rule apply to project namespaces and manifests only.

**Impact**:

- Security: one read-only node mount for one platform pod.
- Resource: requests and limits are declared on the collector and the store. They are not in the recorded platform reservation until a live `platformReservations` measurement is committed. Do not add them by hand.
- Portability: unchanged.

**Maintainer approval**: The operator accepted this note on 2026-10-22 with the design.

## Amendment 2.3.0

**Rationale**: Multi-node GKE portability (`012-gke-platform-migration`) requires three tightly bounded platform evolutions: (1) Kubernetes `DaemonSet` pods cannot share a single `ReadWriteOnce` PersistentVolumeClaim across multiple worker nodes (`Multi-Attach error`), so `DaemonSet/fluent-bit` in `observability` needs a node-local `/var/lib/fluent-bit-state` (`readOnly: false`, `DirectoryOrCreate`) mount alongside `/var/log/pods` (`readOnly: true`) to persist SQLite byte offsets (`tail.db`) and up to `256 MiB` of unacknowledged chunks across pod restarts and cross-cloud WAN outages; (2) managed GKE nodes cannot use K3s containerd mirror files for `vault-registry-proxy`, so publishing multi-architecture `@sha256` OCI digests to a publicly readable Google Artifact Registry (`GAR`) repository alongside `GHCR` allows both `gke` and `local-k3s` to pull identical digests with zero Kubernetes `imagePullSecrets`; and (3) managed GKE nodes undergo automatic OS security reboots, requiring keyless Workload Identity Cloud KMS (`gcpckms`) master-key seal wrapping on `openbao-0` for unattended recovery.

**Impact**:

- Security: Project isolation is unchanged (`proj-*` namespaces still prohibit `hostPath`, `imagePullSecrets`, and non-`ClusterIP` services). `DaemonSet/fluent-bit` in `observability` is limited strictly to `/var/log/pods` (`readOnly: true`) and `/var/lib/fluent-bit-state` (`readOnly: false`); `platform-preflight` rejects any other `hostPath`. Retiring `vault-registry-proxy` removes GHCR token handling from the cluster. `openbao-0` Cloud KMS access uses keyless Workload Identity (`ServiceAccount/openbao`) over Private Google Access (`199.36.153.8/30:443`) with zero static credentials or Kubernetes Secrets.
- Resource quota: `platform-preflight` multiplies `DaemonSet` CPU and memory reservations by `nodeCount` and enforces per-node-pool schedulability alongside the cluster-wide `1/n` slice.
- Portability: Improved across `local-k3s` and `gke` through standard `networking.k8s.io/v1` `NetworkPolicy`, default `StorageClass` resolution, and credential-free public `GAR` digest pulls.

**Migration**: Replace `PVC/fluent-bit-state` with node-local `/var/lib/fluent-bit-state` (`256 MiB` cap), retire `vault-registry-proxy`, migrate the four `CiliumNetworkPolicy` manifests to standard `networking.k8s.io/v1` `NetworkPolicy`, and migrate `openbao-0` from Shamir seal to `gcpckms` via `bao operator unseal -migrate` during Gate 4 cutover (`012-gke-platform-migration`).

**Maintainer approval**: Requested by the repository maintainer on 2026-11-11 (analysis finding C1 of feature `012-gke-platform-migration`). Merging this amendment's pull request records formal approval of version 2.3.0.

## Clarification 2.3.1

**Rationale**: Principle III required "private, authenticated cluster access" for administrative consoles without saying what "private" means. Feature `015-gke-terraform-infra` (analysis finding D1) uses a GKE API endpoint that is reachable from the internet and gated by Google sign-in and Kubernetes RBAC. The current `vps-k3s` path is the same shape: an internet-reachable SSH port gated by the operator's private key. "Private" means private to one named, strongly authenticated operator and separate from public ingress, not hidden from the internet.

**Impact**:

- Security: Unchanged in practice. Administrative consoles stay off public ingress, and the public-surface allowlist is unchanged. The clarification adds explicit bans on shared accounts, anonymous access, and committed or shared administrator credentials. A network-restricted endpoint (for example, a DNS-only or private API endpoint) remains allowed and is stricter.
- Resource quota: Unchanged.
- Portability: Unchanged. Each environment's access path is environment configuration.

**Migration**: None. The `vps-k3s` SSH path and the planned GKE public API endpoint both comply.

**Maintainer approval**: Requested by the repository maintainer on 2026-11-14 (analysis finding D1 of feature `015-gke-terraform-infra`). Merging this clarification's pull request records approval.

## Amendment 2.4.0

**Rationale**: Comments drift from the code they describe and leave explanations spread across hundreds of files. The repository maintainer chose one home for explanations: Markdown documents, which are already the repository's specs, contracts, runbooks, and handbook. Code says what happens through names and structure; Markdown says why.

**Impact**:

- Security: Unchanged. Linter and analyzer directives stay allowed, so lint and security tooling keep their current results.
- Resource quota: Unchanged.
- Portability: Unchanged. Removing comments does not change any rendered manifest object, built binary, or applied infrastructure.

**Migration**: One change removes every existing comment from code. Explanations still needed move to the Markdown document that owns that area. Enforcement is by code review (`REVIEW.md`); no CI script is added.

**Maintainer approval**: Requested by the repository maintainer on 2026-11-15. Merging this amendment's pull request records formal approval of version 2.4.0.

## Clarification 2.4.1

**Rationale**: Principle I governs how changes reach a cluster. It does not say how cloud infrastructure outside the cluster (the cluster itself, node pools, network, KMS keys, registries, budgets) is changed. Feature `015-gke-terraform-infra` defines that infrastructure as Terraform in Git and has the named operator run `plan` and `apply` by hand; CI only validates and holds no cloud credentials. Whether later changes should be applied automatically, by a CI pipeline or by an in-cluster controller reconciled by FluxCD, is an open decision the repository maintainer deferred until GKE is running.

**Clarified rule**: Cloud infrastructure MUST be declared in Git and changed only through a merged pull request. Until an amendment adopts an automated path, only the named operator of Principle III applies those changes, from a reviewed saved plan. An automated apply path (a CI identity or an in-cluster controller holding cloud administrator rights) MUST NOT be introduced without an amendment that defines its identity, scope, approval step, and the repositories, branches, and environments it accepts. The open options are recorded in [`docs/designs/spec015-gke-terraform-infra.md`](docs/designs/spec015-gke-terraform-infra.md) (R14).

**Why a clarification (PATCH)**: it changes no current practice. Feature `015-gke-terraform-infra` already requires the operator to apply from a saved plan and CI to hold no cloud credentials (FR-017, research R10). The clarification records that practice at constitution level so that relaxing it later is an explicit MINOR or MAJOR amendment.

**Impact**:

- Security: Unchanged. It states the current practice and blocks an unreviewed automated apply path.
- Resource quota: Unchanged.
- Portability: Unchanged.

**Migration**: None.

**Maintainer approval**: Requested by the repository maintainer on 2026-11-15. Merging this clarification's pull request records approval.

## Amendment 2.5.0

**Rationale**: Spec 013 runs a replicated Kafka cluster on four OCI Always Free VMs and feeds it from GKE over WireGuard with mutual TLS. Six platform exceptions are needed that the constitution did not allow: a GKE component in the node's network namespace for the tunnel, transport keys held as Kubernetes Secrets, an emergency `hostNetwork` fallback if pod source NAT fails under Dataplane V2, and an automated path that applies Ansible to the OCI VMs, which Clarification 2.4.1 says requires an amendment. Every key involved is generated where it is used, and no project namespace gains anything.

**Exceptions**:

1. `DaemonSet/wg-slot-agent` in the platform namespace `oci-link` MAY use `hostNetwork: true`, the single added capability `NET_ADMIN`, and one read-only `hostPath` (`/var/lib/fluent-bit-state`). `platform-preflight` admits these rights on that DaemonSet only and rejects them on any other workload, name, or namespace.
2. WireGuard slot private keys MAY be held as Secret `oci-link/wg-slot-keys`, created in the cluster by `Job/wg-slot-keygen` and never in Git (Principle V, Kafka transport key exception).
3. Kafka client keys for `fluent-bit-gke` and `ops-relay` MAY be held as cert-manager Secrets in `observability`, and the Kafka CA key in `cert-manager` (Principle V, Kafka transport key exception). `platform-preflight` admits only those two Certificates in `observability`, each with its own name as the common name, issuer `ClusterIssuer/kafka-mtls-ca`, no DNS names, `isCA` unset, client-authentication usages only, and the declared Secret name.
4. If spike S1 (Spec 013 quickstart Scenario 0) shows that pod source NAT does not work under Dataplane V2, `DaemonSet/fluent-bit` and `Deployment/ops-relay` in `observability` MAY use `hostNetwork: true`. No other `observability` workload may.
5. **Automated Ansible path** (the amendment Clarification 2.4.1 requires). The control center (`nacfson-control-center`) applies the OCI VM configuration:
   - **Identity**: Google service account `cc-kafka-runner` in GKE, and user and group `kafka-runner` in OCI.
   - **Scope**: the allowlisted playbooks in `infra/oci/ansible/` against the four Kafka VMs only.
   - **Approval**: a merge to `main` whose required checks passed. Operator-started actions (rolling patch, rebuild, controller replacement) also require the control center's passkey step-up.
   - **Triggers**: merges that change `infra/kafka/` or `infra/oci/ansible/`, and a daily certificate renewal.
   - **Limits**: the runner cannot create, change, or delete OCI resources; its OCI policy allows only managed SSH sessions on the one Kafka Bastion as user `ubuntu` (amended by Amendment 3.1.0 for SSH port forwarding). Terraform stays operator-run from a reviewed saved plan. Every run first refuses a degraded cluster and changes one VM at a time.
6. The runner identity MAY create `CertificateRequest`s and Events in `oci-link`. Its private keys are created on the control center and kept there, never in Git. A `ValidatingAdmissionPolicy` limits every `CertificateRequest` in `oci-link` to issuer `ClusterIssuer/kafka-mtls-ca`, `isCA` unset, a duration of at most 2160h, and the usages digital signature, client authentication, and server authentication. The policy cannot read the subject or SANs inside the request, and the runner legitimately requests broker and controller certificates, so the runner can obtain a certificate for any Kafka principal, super users included. The runner also holds root on the Kafka VMs through the Bastion. A leak of either runner credential is therefore handled as a compromise of those VMs and of the Kafka CA's issued certificates.

**Impact**:

- Security: Project namespaces are unchanged. The new host rights are bound to one DaemonSet in one platform namespace, and the transport keys to named Secrets in platform namespaces. The runner is the first automated path outside the cluster that changes infrastructure configuration; it is limited as item 5 describes. Admission policy bounds its certificate requests' issuer, CA flag, lifetime, and usages, but not the identity requested (item 6).
- Resource quota: the GKE platform reservation grows by `ops-relay` (10m / 64Mi) and `wg-slot-agent` (10m / 32Mi per node). `platform-preflight` still passes the Interim Memory Limit Freeze; each project's slice moves from 815 to 762 MiB.
- Portability: the `oci-link` namespace and the runner exist only while Kafka runs on OCI. Moving Kafka into GKE (Spec 013 FR-025) deletes them.

**Migration**: None for existing projects. `scripts/platform-preflight.py`, `deploy/platform/governance/manual-change-policy.yaml`, and `contracts/CONTRACT_ISOLATION_BUDGET.md` carry the exceptions. The slot agent and relay are wired into Flux after their images are published.

**Maintainer approval**: Approved by the repository maintainer on 2026-11-20 (Spec 013 task T003, the six items of [`docs/designs/spec013-oci-kafka-cluster.md`](docs/designs/spec013-oci-kafka-cluster.md) R19). Merging this amendment's pull request records formal approval of version 2.5.0.

## Amendment 3.0.0

**Rationale**: Spec 014 runs a self-hosted observability stack (`Vector`, `Grafana Loki`, and `error-detector` on OCI `A1-2`; private `Grafana` on OCI `A1-1`) with zero GKE memory growth and `$0` GCP egress. Keeping all Discord webhooks and backend secrets inside GKE OpenBao via the Kafka `alerts.errors` outbox preserves Principle V for backend credentials, but hosting private Grafana directly on OCI `A1-1` without a SaaS VPN or Keycloak OIDC proxy requires two narrowly scoped exceptions to Principles III and V: (1) a host-local Grafana administrator password file on `A1-1` outside GKE OpenBao, and (2) static per-device operator WireGuard peers connecting directly to `A1-1` UDP `51820`. Because both relax core identity and secret-storage principles on an external OCI host, this change is a MAJOR (`3.0.0`) amendment.

**Exceptions**:

1. **Host-local Grafana administrator password file on OCI `A1-1`:** `/etc/grafana/admin-password` (`0400`, owned by UID `472:472`) MAY exist on OCI `A1-1` and be bind-mounted read-only into the Grafana container via `GF_SECURITY_ADMIN_PASSWORD__FILE=/run/secrets/admin_password` with `[Unit] AssertPathExists=/etc/grafana/admin-password`. It MUST NEVER be committed to Git, injected via container environment variables, or stored in Kubernetes Secrets. All backend credentials and Discord webhooks MUST remain exclusively in GKE OpenBao.
2. **Static operator WireGuard peers on OCI `A1-1`:** Operator workstations MAY connect to `A1-1` over dedicated WireGuard subnet `10.201.1.0/28` (`AllowedIPs = 10.200.0.11/32`). `A1-1` `nftables` MUST narrow GKE Kafka `:9092` access to `ip saddr 10.201.0.0/28` and restrict `10.201.1.0/28` strictly to `10.200.0.11:3000` (dropping `:9092`, `:9093`, and `:22`). Emergency revocation runs `sudo wg set wg0 peer <pubkey> remove` over OCI Bastion SSH followed by Git removal and password rotation. If managing static keys across more than three operator devices or mobile clients becomes an operational bottleneck, UI access MUST migrate to OCI Bastion + Keycloak PKCE OIDC.

**Impact**:

- Security: Project namespaces, GKE cluster secrets, and backend credential handling are unchanged (zero Discord webhooks or backend secrets reside on OCI). Operator WireGuard peers cannot reach Kafka `:9092`/`:9093` or SSH `:22`; Grafana still requires local admin authentication and queries Loki over VCN mTLS (`:3100`).
- Resource quota: GKE platform reservations shrink by `25m / 64 MiB` once `Deployment/error-detector` and `PVC/error-detector-state` are removed in Phase 4 (`ops-relay` stays within its existing `10m / 64 MiB` Spec 013 allocation on `ondemand-core`). OCI `A1-2` observability units are capped at `2,152 MiB` out of `3,072 MiB` headroom with `OOMScoreAdjust=600` and a fixed `10 GiB` loopback ext4 mount for Loki; OCI `A1-1` Grafana is capped at `512 MiB` with `OOMScoreAdjust=600`.
- Portability: Observability storage and UI live on OCI alongside Kafka (`Spec 013`). Moving Kafka back into GKE or retiring OCI deletes these OCI roles without modifying hosted project workloads.

**Migration**: No hosted project changes. Seed `/etc/grafana/admin-password` (`0400`, `472:472`) on `A1-1`, apply `infra/oci/terraform/network.tf` (`A1-1` → `A1-2` TCP `3100`) manually via `terraform plan`/`apply`, land Spec 014 PR 1 (Go services + Kafka declarations) and PR 2 (OCI Ansible roles + GKE cleanup), and verify `__consumer_offsets` uses 3 partitions before enabling observability consumers.

**Maintainer approval**: Approved by the repository maintainer with the merge of Spec 014 design PR #183 (`2026-11-21`). Merging this amendment's pull request records formal approval of version 3.0.0.

## Amendment 3.1.0

**Rationale**: OCI Bastion Managed SSH sessions are officially unsupported on Ampere A1 (`VM.Standard.A1.Flex`) running Ubuntu and timed out on all four Ubuntu 24.04 Minimal VMs. Switching Spec 013 Bastion access to SSH port forwarding sessions removes the `oracle-cloud-agent` Bastion plugin dependency and replaces the Managed-SSH-only `target.bastion-session.username = 'ubuntu'` IAM condition. OCI Bastion IAM policies support only four condition variables (`target.bastion.ocid`, `target.bastion.name`, `target.bastion-session.username`, `target.resource.ocid`) and expose no variable for target port or session type (`target.resource.ocid` cannot restrict target ports and can interfere with session read/delete calls), so `kafka-runner` scopes `use bastion` and `manage bastion-session` strictly by `target.bastion.ocid` on the single Kafka Bastion.

**Amended Exception (updates Amendment 2.5.0 Exception 5 — Automated Ansible path, Limits)**:

- `kafka-runner` OCI policy grants `use bastion` and `manage bastion-session` scoped to `target.bastion.ocid` on the single Kafka Bastion (no `username` condition) plus read-only lookup on `instances`, `vcn`, `subnets`, `vnic-attachments`, and `vnics` (removing `read instance-agent-plugins`; still zero `manage`/`use` on compute, network, or volume resources).
- Port-forwarding sessions can reach TCP ports reachable from the Bastion within subnet `10.200.0.0/24` (including Kafka `9092–9093` and Loki `3100` where reachable). Compensating controls remain enforced: Kafka `9092–9093` still requires `kafka-mtls-ca` mutual TLS, Loki `3100` restricts ingress to `10.200.0.11/32` (`a1-1`) plus mTLS, SSH `:22` requires a public key in `~ubuntu/.ssh/authorized_keys`, and Amendment 2.5.0 Exception 6 already models a compromised runner credential as a compromise of all four Kafka VMs (`ubuntu` holds `sudo`).
- Launch-time SSH public keys are injected via `metadata.ssh_authorized_keys` with `lifecycle { ignore_changes = [metadata["ssh_authorized_keys"]] }` so key edits never force-replace running VMs; day-2 key additions, 90-day rotations, and leak revocations are converged across all four VMs via `infra/oci/ansible/roles/base` (`ansible.posix.authorized_key` with `exclusive: true`, guarded by `when: ubuntu_ssh_authorized_keys | length > 0`).

**Impact**:

- Security: Narrowed to Bastion OCID + VM SSH key auth + mTLS. Project namespaces and GKE secrets are unchanged; `kafka-runner` still holds zero `manage`/`use` permissions on compute, network, or volume resources.
- Resource quota: Unchanged.
- Portability: Unchanged.

**Migration**: Replace empty bootstrap VMs explicitly with `-replace` once `ssh_authorized_keys` is set in `terraform.tfvars`; populate `ubuntu_ssh_authorized_keys` in `infra/oci/ansible/group_vars/all/ssh_authorized_keys.yml` so Ansible converges `~ubuntu/.ssh/authorized_keys` on subsequent runs.

**Maintainer approval**: Approved by the repository maintainer on 2026-11-24. Merging this amendment's pull request records formal approval of version 3.1.0.

## Amendment 3.2.0

**Rationale**: WireGuard private keys exist in two places today, and both are lost with their host. GKE slot keys live only in Secret `oci-link/wg-slot-keys`, so a cluster rebuild mints new slot keys. OCI broker keys live only in `/etc/wireguard/private.key` on each VM, so a VM rebuild mints a new broker key. Either event makes `infra/wireguard/peers.yaml`, every broker `wg0.conf`, and GKE `wg-peers.json` stale until a manual key exchange lands through Git. A copy of each private key in the cluster Vault lets the rebuilt host restore its old key, so no peer changes. Amendment 2.5.0 holds slot keys "as Secret" and says keys for the Kafka VMs "never leave" the VM. This amendment adds a second, narrower storage place for WireGuard keys only, so it is a MINOR (`3.2.0`) change.

**Amended Exception (extends Amendment 2.5.0, Kafka transport key exception)**:

1. **OpenBao backup of WireGuard private keys:** WireGuard private keys for GKE slots and OCI brokers MAY also be stored in OpenBao under `kv/data/wireguard/**`: GKE slot `<n>` at `kv/data/wireguard/gke/slot-<n>`, and OCI broker `<host>` at `kv/data/wireguard/<host>`, each in field `private_key`. No other copy is permitted. The keys MUST NEVER be committed to Git, written to logs or Events, or mounted by any project namespace or project pod.
2. **Slot keys:** only `Job/wg-slot-keygen` (OpenBao Kubernetes-auth role `wg-slot-keygen`, policy `wg-slot-keygen`) MAY write slot keys, with `create` and `read` on `kv/data/wireguard/gke/+` only. It MUST NOT overwrite an existing entry. Slot keys are still generated inside the cluster; the Secret `oci-link/wg-slot-keys` stays the copy that `wg-slot-agent` reads.
3. **Broker keys:** broker keys are still generated on each VM. They MAY leave the VM only to OpenBao, through the operator-run `wireguard` Ansible role with a short-lived operator token holding policy `wireguard-keys` (`create`, `read`, `update` on `kv/data/wireguard/+`, with `kv/data/wireguard/gke/*` denied). Kafka TLS private keys are unchanged and never leave their VM.
4. **No list or delete:** neither policy grants `list`, `delete`, or `kv/metadata/` access. Only the operator-admin policy can list or delete these entries.

**Impact**:

- Security: OpenBao becomes a second place for WireGuard transport keys, protected by the same seal, audit, and Raft snapshot as every other platform secret. A leaked `wg-slot-keygen` identity reveals only slot keys it can already read from its Secret; a leaked `wireguard-keys` token reveals broker keys but not slot keys. Backend credentials and project namespaces are unchanged.
- Resource quota: Unchanged (`Job/wg-slot-keygen` keeps its `10m / 32Mi`).
- Portability: The `kv/data/wireguard/**` entries exist only while Kafka runs on OCI. Moving Kafka into GKE (Spec 013 FR-025) deletes them together with `oci-link`.

**Migration**: Apply `infra/vault` Terraform so the `wg-slot-keygen` role and the `wg-slot-keygen` and `wireguard-keys` policies exist. The next keygen run copies the live Secret to OpenBao; the next broker `site.yml` run with `VAULT_ADDR`/`VAULT_TOKEN` set copies each broker key. No peer keys change.

**Maintainer approval**: Approved by the repository maintainer on 2026-12-10. Merging this amendment's pull request records formal approval of version 3.2.0.

**Version**: 3.2.0 | **Ratified**: 2026-10-01 | **Last Amended**: 2026-12-10
