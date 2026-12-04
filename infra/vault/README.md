# OpenBao Kubernetes Auth, Policies, and Roles (`infra/vault/`)

Declarative Terraform module managing OpenBao's `kubernetes` auth backend, cluster CA/reviewer binding, ACL policies (`deploy/platform/vault/policies/*.hcl`), and per-workload ServiceAccount roles. Works identically on Linux, macOS, and Windows with Terraform `>= 1.11.0` (required for write-only `*_wo` attributes).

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

Why it connects via ClusterIP instead of `kubernetes.default.svc`: OpenBao's `NetworkPolicy` blocks DNS egress, so `auth.tf` reads the `default/kubernetes` Service ClusterIP and `kube-system/kube-root-ca.crt` ConfigMap directly and passes an ephemeral `kubernetes_token_request_v1` JWT through write-only `token_reviewer_jwt_wo` (never persisted in Terraform state).

To rotate the reviewer JWT later, increment the version counter:

```bash
terraform -chdir=infra/vault apply -var="token_reviewer_jwt_version=2"
```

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
