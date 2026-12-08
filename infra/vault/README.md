# OpenBao Kubernetes Auth, Policies, and Roles (`infra/vault/`)

Declarative Terraform module managing OpenBao's `kubernetes` auth backend, cluster API/CA binding (`disable_local_ca_jwt = false`), workload ACL policies (`deploy/platform/vault/policies/*.hcl`, excluding bootstrap-managed `vault-terraform.hcl`), and per-workload ServiceAccount roles. Works identically on Linux, macOS, and Windows with Terraform `>= 1.11.0`.

## Prerequisites

- Terraform `1.17.2` (matches `infra/gcp/.terraform-version`)
- `kubectl` configured for the target cluster (for loopback `port-forward` and ephemeral root-token creation)
- Remote state bucket access (`gs://nacfson-pipeline-tfstate`, prefix `vault`) for `gke`; for offline `local-k3s` rehearsals, `cutover-bundle.sh` stages `infra/vault/*.tf` without `backend.tf` in a temporary directory using ephemeral local state so GCP credentials are not required and production GKE state is never overwritten.

## Usage

### 1. Port-forward OpenBao to localhost

Run in a separate terminal (keep it running during `plan`/`apply`):

```bash
kubectl -n vault port-forward svc/openbao-service 8200:8200
```

### 2. Mint an ephemeral root token (if you do not keep a standing token)

Generate a one-time OTP, initialize the ceremony using your password-manager unseal/recovery key, and export `VAULT_TOKEN` in your shell:

```bash
kubectl exec -n vault openbao-0 -- env VAULT_ADDR=http://127.0.0.1:8200 bao operator generate-root -generate-otp
```

Follow OpenBao's `-init` -> unseal/recovery key -> `-decode` steps, then export:

```bash
export VAULT_ADDR=http://127.0.0.1:8200
export VAULT_TOKEN="<decoded-root-token>"
```

### 3. Initialize Terraform (and one-time import on an existing cluster)

```bash
terraform -chdir=infra/vault init -lockfile=readonly
```

If OpenBao already has `auth/kubernetes` enabled (or existing policies/roles from earlier manual setups), import them once so Terraform reconciles in place:

```bash
terraform -chdir=infra/vault import vault_auth_backend.kubernetes kubernetes
terraform -chdir=infra/vault import vault_kubernetes_auth_backend_config.this auth/kubernetes/config
```

### 4. Review & Apply

```bash
terraform -chdir=infra/vault plan
terraform -chdir=infra/vault apply
```

Why it connects via ClusterIP and local pod JWT instead of `kubernetes.default.svc` or a static `token_reviewer_jwt`: OpenBao's `NetworkPolicy` blocks DNS egress, so `auth.tf` reads the `default/kubernetes` Service ClusterIP and `kube-system/kube-root-ca.crt` ConfigMap directly and configures `disable_local_ca_jwt = false` with no `token_reviewer_jwt`. OpenBao then reads its own kubelet-rotated `/var/run/secrets/kubernetes.io/serviceaccount/token` (`ServiceAccount/openbao`, bound to `system:auth-delegator` in `deploy/platform/governance/openbao-rbac.yaml`), avoiding GKE's 48-hour static `TokenRequest` expiration cap.

`terraform_data.local_sa_jwt_mode` forces a one-time config rewrite on initial import/migration so any legacy static `token_reviewer_jwt` stored in OpenBao is cleared. No periodic `token_reviewer_jwt_version` rotation is needed (`token_reviewer_jwt_version` remains declared in `variables.tf` only as a compatibility no-op for Windmill callers).

### 5. Revoke the temporary root token

```bash
kubectl exec -n vault openbao-0 -- env VAULT_ADDR=http://127.0.0.1:8200 VAULT_TOKEN="$VAULT_TOKEN" bao token revoke -self
unset VAULT_TOKEN
```

## Managing Discord Webhooks (No Shell Script Required)

`vault-notify-proxy` exposes its private admin Web UI strictly on loopback (`127.0.0.1:8081`):

```bash
kubectl -n vault port-forward deploy/vault-notify-proxy 18082:8081
```

Open `http://127.0.0.1:18082` in any browser to:
- Check whether OpenBao Kubernetes auth succeeded (`OK` vs `403`/error) and view per-channel delivery counters and errors
- **Register / Update** a channel's Discord webhook URL
- **Test Ping** a channel immediately end-to-end
- **Unregister** a channel's webhook (removes it from OpenBao `kv/notify/discord/<channel>` and wipes it from RAM)

## Ephemeral Local Windmill Two-Flow Plan & Apply

To run `terraform plan` -> operator SHA-256 verification -> `terraform apply` against `infra/vault/` from a throwaway `127.0.0.1` Windmill Community Edition stack instead of keeping a standing root token in shell env, use [`infra/workstation/windmill/README.md`](../workstation/windmill/README.md). That stack syncs two separate flows from Git (`f/vault/vault_tf_plan` and `f/vault/vault_tf_apply`).

[`deploy/platform/vault/policies/vault-terraform.hcl`](../../deploy/platform/vault/policies/vault-terraform.hcl) is excluded from `infra/vault/policies.tf` and must be installed once out-of-band with the bootstrap/root token (`bao policy write vault-terraform deploy/platform/vault/policies/vault-terraform.hcl`) so a normal Terraform run never writes its own ACL policy. It grants only `sys/mounts/auth/kubernetes` (`read`), `sys/mounts/auth/kubernetes/tune` (`read`, `update`), `auth/kubernetes/config` (`create`, `read`, `update`), `auth/kubernetes/role/*` (`create`, `read`, `update`, `delete`), and `sys/policies/acl/*` (`create`, `read`, `update`, `delete`), while explicitly denying `sys/policies/acl/vault-terraform`.

Failure notifications from the local Windmill stack (`f/vault/tf_notify`) use a separate policy, [`deploy/platform/vault/policies/windmill-notify.hcl`](../../deploy/platform/vault/policies/windmill-notify.hcl), which is managed by `infra/vault/policies.tf` and grants single-path read-only access on `kv/data/notify/discord/windmill` so `vault-terraform.hcl` keeps zero `kv/*` access.

**Trust boundary**: This token has zero direct `kv/*`, `transit/*`, `sys/storage/*`, `auth/kubernetes/login`, mount create/delete, or self-policy rewrite access, **but** it can still manage other OpenBao ACL policies and Kubernetes auth roles. Treat it as a privileged control-plane credential.
