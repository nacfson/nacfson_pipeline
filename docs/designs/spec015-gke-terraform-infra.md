# Spec 015: GKE Infrastructure as Code (Terraform)

- **Author:** nacfson
- **Date:** 2026-11-14
- **Status:** Implemented (GKE infrastructure and L4 pass-through LoadBalancer edge active, superseding [Spec 012](./spec012-gke-platform-migration.md) `hostPort: 80/443`; `spot-controllers` retired and budget alert lowered to `$89/mo` by [Spec 017](./spec017-gke-single-node-consolidation.md); `R14` automated CI apply remains deferred)

---

## Overview

Spec 015 replaces the ad-hoc `gcloud` provisioning steps in [Spec 012](./spec012-gke-platform-migration.md) Gate 4 with declarative Terraform roots under `infra/gcp/` (`bootstrap`, `project`, `gke`) so an operator can create, inspect, modify, and remove all Google Cloud resources required by `clusters/gke/` from Cloud Shell using reviewed saved plans.

Terraform stops at an empty, correctly shaped Zonal GKE Standard cluster (`nacfson-gke` in `asia-northeast3-a`, `REGULAR` release channel, `ADVANCED_DATAPATH` Dataplane V2, `--logging=none --monitoring=none`, `18:00–22:00 UTC` daily maintenance window) with its dedicated VPC (`nacfson-gke`, Private Google Access enabled), single node pool (`ondemand-core` `e2-standard-2`; `spot-controllers` retired by [Spec 017](./spec017-gke-single-node-consolidation.md)), Cloud KMS key ring/key + Workload Identity binding (`openbao-kms` ↔ `vault/openbao`), public Artifact Registry (`nacfson-public`), and reserved static external address (`gke-ingress-ip`). FluxCD continues to own 100% of in-cluster workloads, and `Service/platform/traefik` creates and manages a single GKE regional external pass-through L4 Network Load Balancer bound to `gke-ingress-ip`, replacing Spec 012's `hostPort: 80/443` design.

---

## The Problem

1. **Fragile One-Off Provisioning:** Spec 012 Gate 4 originally relied on manual console clicks and imperative `gcloud` commands that were error-prone, unreviewable prior to execution, and lacked drift detection or safe teardown.
2. **Ephemeral Node IPs Under `hostPort`:** Serving web traffic directly on `ondemand-core`'s node IP via `hostPort: 80/443` breaks DNS whenever GKE upgrades or replaces the single On-Demand node.
3. **VPC Private Google Access & Default Firewall Exposure:** OpenBao's `gcpckms` seal requires `199.36.153.8/30` (`private.googleapis.com`), which is disabled on GCP `default` subnets, while the `default` VPC exposes `default-allow-ssh`, `default-allow-rdp`, and `default-allow-icmp`.
4. **Silent Drift Between Terraform & Flux Manifests:** Mismatches in pool names, Spot taints, KMS key ring/key names, Workload Identity bindings, or registry names would only fail live during cutover unless validated offline.

---

## Goals

- Declare every GCP resource required by `clusters/gke/` across three blast-radius-isolated Terraform roots (`bootstrap/`, `project/`, `gke/`) with GCS state (`nacfson-pipeline-tfstate`), lock files for `linux_amd64` and `linux_arm64`, and `prevent_destroy` guards on stateful/immutable resources (`SC-001`, `SC-003`).
- Maintain strict single-owner boundaries (`FR-002`) and replace `hostPort: 80/443` with a single GKE-managed L4 pass-through LoadBalancer (`Service/platform/traefik`) bound to reserved IP `gke-ingress-ip`, preserving client source IPs and Traefik edge TLS termination (`FR-007`, `FR-007a`).
- Enforce 100% offline synchronization between `infra/gcp/shared-values.json` and `clusters/gke/` / `deploy/` via `scripts/ci/check-gcp-shared-values.py` (`FR-018`, `SC-002`) and credential-free CI validation in `< 5 min` (`FR-017`, `SC-004`, `SC-005`).
- Provide a step-by-step beginner runbook (`docs/runbooks/gke-terraform.md`) with `"ready for Flux"` (`< 60 min`, `SC-001`), `"ready for restore"` (`< 30 min`, `SC-008`), and safe pre-DNS removal (`< 20 min`, `SC-007`) procedures while capping steady-state monthly spend under the `$89/mo` budget alert (`SC-006`).

---

## Non-Goals

- **Control-Center VM & Cloudflare DNS:** `nacfson-control-center` stays in its private repository (`cc-viewer` IAM remains there); Cloudflare DNS records stay manual for the Spec 012 cutover.
- **In-Cluster Workloads & Cutover Restore:** FluxCD owns namespaces, workloads, and Secrets; `nacfson-control-center` and `scripts/ops/cutover-bundle.sh` own the Spec 012 bundle restore.
- **CI-Driven `terraform apply` (`R14`):** Automated previews or applies from GitHub Actions or Flux Tofu Controller are explicitly deferred and out of scope (`FR-014`); CI holds zero GCP credentials.
- **Cloud Build GitHub App Trigger & Private Control-Plane Endpoint:** Console GitHub trigger wiring is out of scope; switching from the IAM+RBAC public control-plane endpoint (`FR-025`) to DNS-only is an optional future in-place change.

---

## Key Decisions & Clarifications

### Clarifications (Session 2026-11-14)
- **Scope Boundary:** Manage GKE-environment GCP resources only; exclude the control-center VM and Cloudflare DNS.
- **L4 Pass-Through LoadBalancer Edge (`FR-007`, `FR-022`):** Hold static public IP `gke-ingress-ip` on a regional external TCP pass-through Network Load Balancer (~$18/mo + ~$0.008/GiB) instead of `hostPort: 80/443`, keeping Traefik TLS decryption ([`CONTRACT_TLS_INGRESS.md`](../../contracts/CONTRACT_TLS_INGRESS.md)) and real visitor source IPs (`kubeip` at `$0` remains a future option).
- **Operator-Run Applies from Cloud Shell:** The operator runs `terraform plan -out=...` and `terraform apply` from Cloud Shell using personal GCP credentials; CI runs offline validation only.
- **Cutover Restore Handoff:** `nacfson-control-center` executes the Spec 012 restore using a temporary admin kubeconfig built from Terraform outputs (`R11`); Spec 015 guarantees `"ready for restore"` prerequisites exist beforehand.
- **Public Control-Plane Endpoint (`FR-025`):** Keep the GKE API endpoint public (no `master_authorized_networks_config`, because Cloud Shell IPs rotate every session) guarded by Google IAM (2-step verification) + Kubernetes RBAC, with zero cluster recreation needed to adopt GCP's DNS-only endpoint later.

### Research Decisions (`R1`–`R14`) & Review Resolutions
- **`R1` — LoadBalancer Ownership (`FR-007a`) & Firewall Split:** GKE owns the forwarding rule, backend service, health check, and health-check firewall rule from `Service/platform/traefik` (`type: LoadBalancer`, `loadBalancerClass: networking.gke.io/l4-regional-external`, `externalTrafficPolicy: Local`, annotation `networking.gke.io/load-balancer-ip-addresses: gke-ingress-ip`). Terraform owns `google_compute_address.ingress` (`gke-ingress-ip`) and `google_compute_firewall.web_ingress` (`nacfson-gke-allow-web`, TCP `80/443` from `0.0.0.0/0` to `${ingress.address}/32` targeting `gke-nodes`), while `disable_l4_lb_firewall_reconciliation = true` disables GKE's automatic web firewall rule.
- **`R2`–`R4` — Version Pins, 3-Root Split & `shared-values.json`:** Terraform `>= 1.9.0, < 2.0.0` (exact version in `infra/gcp/.terraform-version`), `hashicorp/google ~> 8.0` with `linux_amd64`/`linux_arm64` lock files; split into `bootstrap/` (local state), `project/` (GCS prefix `project`), and `gke/` (GCS prefix `gke`); single `infra/gcp/shared-values.json` read via `jsondecode(...)` so HCL never duplicates shared literals.
- **`R5`–`R8` — Cluster, Node Pools, KMS & GAR:** Zonal `asia-northeast3-a`, `ADVANCED_DATAPATH`, `REGULAR` channel, `18:00–22:00 UTC` (03:00–07:00 KST) daily window; `ondemand-core` (`e2-standard-2`, surge `max_surge=1, max_unavailable=0` requiring `>= 4` vCPU headroom; `spot-controllers` `e2-small` Spot was retired by [Spec 017](./spec017-gke-single-node-consolidation.md)), using `30 GB` `pd-balanced` disks, `GKE_METADATA`, and least-privilege SA `gke-nodes` (`roles/container.defaultNodeServiceAccount`); KMS key ring `nacfson-vault` + key `openbao-unseal` (symmetric `ENCRYPT_DECRYPT`, rotation off) granting `openbao-kms` both `roles/cloudkms.cryptoKeyEncrypterDecrypter` and `roles/cloudkms.viewer` (needed for startup key metadata `cloudkms.cryptoKeys.get`) bound to `serviceAccount:nacfson-pipeline.svc.id.goog[vault/openbao]`; GAR `nacfson-public` (`allUsers: roles/artifactregistry.reader`, rules derived from `deploy/gcp/gar-cleanup-policy.json`).
- **`R9` — Budget Alert (Updated 2026-12-21, Spec 017):** Initially planned at `$80/mo` for `e2-medium`, raised to `$110/mo` when [Spec 012](./spec012-gke-platform-migration.md) `R1` upgraded `ondemand-core` to `e2-standard-2`, and lowered to **`$89/mo`** (`$44.50 / $80.10 / $89`, `50% / 90% / 100%` of `CURRENT_SPEND`) in `infra/gcp/project/budget.tf` when [Spec 017](./spec017-gke-single-node-consolidation.md) retired `spot-controllers` (~$56–58 node + ~$18 LB + ~$8 disks/egress = ~$82–84/mo + $5 buffer). Operator removes or raises the control-center `$1` budget manually.
- **`R10`–`R13` — Credential-Free CI, Outputs, Runbook Checkpoints & Dedicated VPC:** `terraform-validate` CI job runs without `google-github-actions/auth`; dedicated VPC `nacfson-gke` with subnet `10.20.0.0/22` (`pods` `10.24.0.0/17`, `services` `10.28.0.0/22`, `private_ip_google_access = true`) avoids `default` VPC open SSH/RDP/ICMP rules and enables `private.googleapis.com` (`199.36.153.8/30`) for OpenBao KMS.
- **`R14` — Automated Terraform Applies (DEFERRED 2026-11-15 — Explicitly Referenced by `CONSTITUTION.md`):** Applying post-cutover Terraform changes (node count/sizing) via CI or GitOps was deferred by the maintainer until after GKE is live and Spec 012 cutover finishes. Until a follow-up spec and Constitution amendment (required by [`CONSTITUTION.md`](../governance/CONSTITUTION.md) Clarification `2.4.1`) are ratified, the operator runs `plan` and `apply` manually per [`docs/runbooks/gke-deploy.md`](../runbooks/gke-deploy.md). Leading future candidate is **Option A (GitHub Actions pipeline)** with keyless WIF restricted to `main` + protected GitHub Environment approval + daily `plan -detailed-exitcode` drift issue; **Option B (Flux Tofu Controller)** was noted as heavier (300–500 MiB runner pod, self-mutating cluster risk, v0.x maturity); **Option C (Manual apply)** remains active. Note that node autoscaling remains a separate decision because $1/n$ preflight budgeting assumes a fixed `nodeCount`.
- **Code Review Clarifications (`confused.md` Findings `#2`, `#3`, `#3b`, `#5`, `#6`):**
  - `#2`: `LoadBalancer` + `gke-ingress-ip` stabilizes DNS across node replacements; `hostPort` removed from `Deployment/traefik`.
  - `#3` & `#3b`: Pass-through NLB preserves visitor destination IP (`gke-ingress-ip`) so `nacfson-gke-allow-web` must explicitly admit TCP `80/443` to `${ingress.address}/32` on `gke-nodes`; unallocated NodePorts (`30000–32767`) remain unreachable because no firewall rule opens node IPs (`allocateLoadBalancerNodePorts: false` is undocumented for this LB class).
  - `#5`: `scripts/ci/render-invariants.py` Invariant 10 explicitly rejects `hostNetwork: true` alongside `hostPort` on `Deployment/traefik` (covered by `test_host_network_rejected`).
  - `#6`: `check-gcp-shared-values.py` Check 4 inspects only the `vault/openbao` (`kms.ksa`) ServiceAccount annotation so future Workload Identity annotations (e.g., on `cert-manager`) do not trigger false CI failures.

---

## Technical Plan (Architecture)

### 1. Three-Root Topology, Ownership & Lifecycle (`data-model.md`)

| Root | Backend State | Managed Resources & Protections |
| :--- | :--- | :--- |
| `infra/gcp/bootstrap/` | Local (`terraform.tfstate`, gitignored) | `google_storage_bucket` `nacfson-pipeline-tfstate` (regional `asia-northeast3`, uniform access, public access prevention enforced, versioning keeping 10 noncurrent versions, `prevent_destroy = true`). |
| `infra/gcp/project/` | GCS prefix `project` | `google_project_service` × 9 (`container`, `compute`, `cloudkms`, `artifactregistry`, `cloudbuild`, `iam`, `iamcredentials`, `billingbudgets`, `cloudresourcemanager`, `disable_on_destroy = false`); `google_billing_budget` (`$89/mo`, `50/90/100%` `CURRENT_SPEND`, `TF_VAR_billing_account`). |
| `infra/gcp/gke/` | GCS prefix `gke` | VPC `nacfson-gke` & subnet (`10.20.0.0/22`, `10.24.0.0/17`, `10.28.0.0/22`, `private_ip_google_access = true`); `google_container_cluster` `nacfson-gke` (`deletion_protection = true`, `prevent_destroy = true`, `disable_l4_lb_firewall_reconciliation = true`); `gke-nodes` SA + `ondemand-core` pool (`spot-controllers` retired by Spec 017); KMS key ring `nacfson-vault` & key `openbao-unseal` (`prevent_destroy = true`) + `openbao-kms` SA/WI; GAR `nacfson-public` (`prevent_destroy = true`, `allUsers` reader); `google_compute_address` `gke-ingress-ip` & `google_compute_firewall` `nacfson-gke-allow-web` (no `prevent_destroy` so US4 teardown can stop billing). |

**Lifecycle States:** `absent` → (`bootstrap apply`) `state-ready` → (`project apply`) `project-ready` → (`gke apply`, gated on Spec 012 Gates 1–3) `ready-for-flux` → (Flux apply) `ready-for-restore` → (control-center restore + DNS flip) `serving`. Pre-DNS removal transitions `ready-for-*` → `removed`, leaving KMS, GAR, and the state bucket intact.

### 2. Shared Values & Offline Cross-Check Contract (`shared-values.md`)

`infra/gcp/shared-values.json` is the single source of truth decoded into `locals` in Terraform (`no shared literal allowed in *.tf`):

```json
{
  "project_id": "nacfson-pipeline",
  "region": "asia-northeast3",
  "zone": "asia-northeast3-a",
  "cluster_name": "nacfson-gke",
  "workload_pool": "nacfson-pipeline.svc.id.goog",
  "network": {
    "vpc": "nacfson-gke",
    "subnet": "nacfson-gke-asia-northeast3",
    "nodes_cidr": "10.20.0.0/22",
    "pods_cidr": "10.24.0.0/17",
    "services_cidr": "10.28.0.0/22"
  },
  "node_pools": [
    {"name": "ondemand-core", "machine_type": "e2-standard-2", "node_count": 1, "spot": false, "taints": []}
  ],
  "kms": {"key_ring": "nacfson-vault", "crypto_key": "openbao-unseal", "gsa_account_id": "openbao-kms", "ksa": "vault/openbao"},
  "registry": {"repository_id": "nacfson-public", "cleanup_source": "deploy/gcp/gar-cleanup-policy.json"},
  "ingress": {"address_name": "gke-ingress-ip"}
}
```

**CLI (`scripts/ci/check-gcp-shared-values.py [--repo-root PATH] [--json]`):** Exits `0` on pass, `1` on mismatch (`CHECK <id> FAIL <field>: infra=<a> repo=<b> (<source file>)`), `2` on missing/unparseable source. Runs 11 checks:
1. `node_pools` names, `machineType`, `nodeCount` match `clusters/gke/capacity.yaml`.
2. `spot` ⇔ `provisioning: spot` and order-insensitive `taints` match `capacity.yaml`.
3. `project_id`, `region`, `key_ring`, `crypto_key` match every `seal "gcpckms"` block in `clusters/gke/layers.yaml`.
4. `<gsa_account_id>@<project_id>.iam.gserviceaccount.com` matches the `iam.gke.io/gcp-service-account` patch on `kms.ksa` (`vault/openbao`) only in `clusters/gke/layers.yaml`.
5. `kms.ksa` namespace/name exists in `deploy/platform/vault/service-accounts.yaml`.
6. `region` / `repository_id` match `_GAR_REGION` / `_GAR_REPO` in `deploy/gcp/cloudbuild.yaml`.
7. `registry.tf` cleanup rules derive from `deploy/gcp/gar-cleanup-policy.json`.
8. `ingress.address_name` and `loadBalancerClass: networking.gke.io/l4-regional-external` match `deploy/platform/traefik/service.yaml`.
9. Zero whole-string literals of shared values inside `infra/gcp/**/*.tf` (`backend.tf` exempt).
10. Network CIDRs fall inside `10.0.0.0/8` and do not overlap.
11. `zone` starts with `region`; `workload_pool == "<project_id>.svc.id.goog"`.

### 3. Terraform Outputs Contract (`terraform-outputs.md`)

- **`bootstrap/`:** `state_bucket`
- **`project/`:** `budget_name`
- **`gke/`:** `cluster_name`, `cluster_zone`, `cluster_endpoint`, `cluster_ca_certificate` (`sensitive = true`), `get_credentials_command` (`gcloud container clusters get-credentials nacfson-gke --zone asia-northeast3-a --project nacfson-pipeline`), `ingress_address_name` (`gke-ingress-ip`), `ingress_ip`, `kms_key_id`, `openbao_gsa_email` (`openbao-kms@nacfson-pipeline.iam.gserviceaccount.com`). Zero credentials or tokens are emitted.

### 4. L4 Pass-Through LoadBalancer Edge Contract (`traefik-l4-edge.md`)

Replaces `hostPort: 80/443` in [Spec 012](./spec012-gke-platform-migration.md) (`deploy/platform/traefik/` is deployed only on `gke`, leaving `local-k3s` untouched):

```yaml
apiVersion: v1
kind: Service
metadata:
  name: traefik
  namespace: platform
  annotations:
    networking.gke.io/load-balancer-ip-addresses: gke-ingress-ip
spec:
  type: LoadBalancer
  loadBalancerClass: networking.gke.io/l4-regional-external
  externalTrafficPolicy: Local
  ports:
    - {name: web, port: 80, targetPort: 8000, protocol: TCP}
    - {name: websecure, port: 443, targetPort: 8443, protocol: TCP}
  selector:
    app.kubernetes.io/name: traefik
```

- **`Deployment/traefik`:** Drops `hostPort` from `web`/`websecure`, forbids `hostNetwork: true`, preserves `nodeSelector: {"cloud.google.com/gke-provisioning": "standard"}`, `strategy: Recreate`, and `/ping` `:8082` probes.
- **Render Invariant 10 (`scripts/ci/render-invariants.py`) & Preflight Rule 2 (`scripts/ci/platform-preflight.py`, shared helpers in `scripts/ci/gke_edge.py`):**
  1. On `gke`, exactly one `Service` of `type: LoadBalancer` is permitted: `platform/traefik`, matching `loadBalancerClass`, `externalTrafficPolicy: Local`, and non-empty `networking.gke.io/load-balancer-ip-addresses`.
  2. `Deployment/platform/traefik` declares zero `hostPort` and no `hostNetwork: true`.
  3. Zero `Service` of `type: NodePort` anywhere; project `LoadBalancer` / `NodePort` remain rejected.
  4. Note also [Spec 012](./spec012-gke-platform-migration.md) governance allowlist requirement: `system:l7-lb-controller-neg` must be permitted on `servicenetworkendpointgroups` (`networking.gke.io`) in `manual-change-policy.yaml` so GKE creates `GCE_VM_IP` NEGs without stalling `EXTERNAL-IP` at `<pending>`.

---

## Alternatives Considered

- **Terraform-Owned L4 LB Targeting Managed Instance Groups + `hostPort` (`R1`):** *Pros:* Single IaC owner for LB parts. *Cons:* Depends on undocumented node foreign-destination routing and requires Terraform to mutate GKE-managed instance groups. *Rejected.*
- **GCP L7 Application Load Balancer / GKE Ingress (`R1`):** *Pros:* Managed L7 routing. *Cons:* Terminates TLS at Google's edge, violating [`CONSTITUTION.md`](../governance/CONSTITUTION.md) Platform-Owned Edge TLS. *Rejected.*
- **`kubeip` at `$0` (`R1`, `confused.md`):** *Pros:* Saves ~$18/mo LB fee. *Cons:* Requires an extra controller with GCP IAM permissions and delete-before-create node upgrades (`max_unavailable=1`). *Declined initially*; remains a reversible option.
- **Registry Modules (`terraform-google-modules/kubernetes-engine`, `R2`) or Single Root (`R3`):** *Pros:* Less HCL boilerplate. *Cons:* Registry wrappers obscure explicit cluster settings; a single root widens blast radius onto the GCS state bucket. *Rejected.*
- **Default VPC Network or Cloud NAT with Private Nodes (`R13`):** *Pros:* Default VPC requires no VPC resource; private nodes hide node IPs. *Cons:* `default` VPC exposes SSH/RDP/ICMP and disables Private Google Access; Cloud NAT adds cost/parts for no spec requirement. *Rejected.*
- **IP Allowlist or Private Bastion for GKE API (`Clarify`, `R5`):** *Pros:* Blocks stolen credentials outside allowed IPs. *Cons:* Cloud Shell IPs rotate every session. *Rejected* in favor of Google IAM + RBAC with optional later in-place DNS-only transition.

---

## Non-Functional Requirements

### Security & Secret Hygiene
- **Zero Plaintext Secrets in Git or State Outputs:** `*.tfstate*`, `*.tfplan`, `.terraform/`, and `terraform.tfvars` are gitignored; `TF_VAR_billing_account` is supplied transiently in Cloud Shell; Gitleaks covers `infra/gcp/`.
- **Least-Privilege GCP IAM:** Nodes use `gke-nodes` (`roles/container.defaultNodeServiceAccount`, not Default Compute Editor); `openbao-kms` accesses only `openbao-unseal` via Workload Identity (`nacfson-pipeline.svc.id.goog[vault/openbao]`); CI holds zero GCP credentials.
- **Minimal Network Exposure:** Custom VPC has zero default SSH/RDP/ICMP rules; `nacfson-gke-allow-web` permits TCP `80/443` only to `${ingress.address}/32` on `gke-nodes`.

### Cost & Resource Budgets
- **Steady-State Monthly Ceiling (`SC-006`):** `<= $89/mo` (~$56–58 `e2-standard-2`, ~$18 L4 LoadBalancer, ~$8 disks/address/egress = ~$82–84/mo steady state + $5 buffer), monitored by `google_billing_budget` at `50%` (`$44.50`), `90%` (`$80.10`), and `100%` (`$89`).
- **Quota Headroom:** `ondemand-core` surge (`max_surge=1, max_unavailable=0`) requires `>= 4` vCPUs free in `asia-northeast3` (verified by preflight quota check).

### Rollout & Removal
- **7-Scenario Verification (`quickstart.md`):** (1) Offline checks + negative shared-values mutation test; (2) Cloud Shell create (`bootstrap` → `project` → `gke`) to `"ready for Flux"` (`< 60 min`); (3) Idempotency (`plan -detailed-exitcode == 0`) & manual drift detection; (4) Flux bootstrap to `"ready for restore"` (`< 30 min`) + `curl --resolve` through LB; (5) Node-pool upgrade rehearsal keeping `ingress_ip`; (6) Pre-DNS removal (`deletion_protection=false`, delete `Service/traefik`, targeted `-destroy`, delete leftover PVC disks while retaining KMS/GAR/state bucket in `< 20 min`); (7) Git secret-hygiene check.

---

## Implementation & Verification Reference

- **Terraform Roots & Shared Values:** [`infra/gcp/shared-values.json`](../../infra/gcp/shared-values.json), [`infra/gcp/.terraform-version`](../../infra/gcp/.terraform-version), [`infra/gcp/bootstrap/main.tf`](../../infra/gcp/bootstrap/main.tf), [`infra/gcp/project/apis.tf`](../../infra/gcp/project/apis.tf), [`infra/gcp/project/budget.tf`](../../infra/gcp/project/budget.tf), [`infra/gcp/gke/network.tf`](../../infra/gcp/gke/network.tf), [`infra/gcp/gke/cluster.tf`](../../infra/gcp/gke/cluster.tf), [`infra/gcp/gke/nodepools.tf`](../../infra/gcp/gke/nodepools.tf), [`infra/gcp/gke/ingress.tf`](../../infra/gcp/gke/ingress.tf), [`infra/gcp/gke/kms.tf`](../../infra/gcp/gke/kms.tf), [`infra/gcp/gke/registry.tf`](../../infra/gcp/gke/registry.tf), [`infra/gcp/gke/outputs.tf`](../../infra/gcp/gke/outputs.tf)
- **Cluster Edge & Governance:** [`deploy/platform/traefik/service.yaml`](../../deploy/platform/traefik/service.yaml), [`deploy/platform/traefik/deployment.yaml`](../../deploy/platform/traefik/deployment.yaml), [`CONSTITUTION.md`](../governance/CONSTITUTION.md), [`contracts/CONTRACT_TLS_INGRESS.md`](../../contracts/CONTRACT_TLS_INGRESS.md), [`contracts/CONTRACT_ISOLATION_BUDGET.md`](../../contracts/CONTRACT_ISOLATION_BUDGET.md)
- **Validation Tooling, Tests & Runbooks:** [`scripts/ci/check-gcp-shared-values.py`](../../scripts/ci/check-gcp-shared-values.py), [`scripts/ci/gke_edge.py`](../../scripts/ci/gke_edge.py), [`scripts/ci/render-invariants.py`](../../scripts/ci/render-invariants.py), [`scripts/ci/platform-preflight.py`](../../scripts/ci/platform-preflight.py), [`.github/workflows/lint.yaml`](../../.github/workflows/lint.yaml), [`tests/infra/test_check_gcp_shared_values.py`](../../tests/infra/test_check_gcp_shared_values.py), [`tests/infra/test_terraform_protections.py`](../../tests/infra/test_terraform_protections.py), [`tests/preflight/test_render_invariants_gke_edge.py`](../../tests/preflight/test_render_invariants_gke_edge.py), [`tests/preflight/test_platform_preflight.py`](../../tests/preflight/test_platform_preflight.py), [`docs/runbooks/gke-terraform.md`](../runbooks/gke-terraform.md), [`docs/runbooks/gke-deploy.md`](../runbooks/gke-deploy.md)

---

*Consolidated from legacy Spec-Kit `specs/015-gke-terraform-infra/` into EGM format.*
