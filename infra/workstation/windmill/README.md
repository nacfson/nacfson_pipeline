# Ephemeral Local Windmill Ops Stack (`infra/workstation/windmill/`)

Throwaway loopback-only (`127.0.0.1`) Windmill Community Edition stack for running a two-flow `terraform plan` -> operator SHA-256 verification -> `terraform apply` workflow on [`infra/vault/`](../../vault/README.md) with a short-lived `vault-terraform` OpenBao token instead of keeping a standing root token in shell env (tracks issue `#215`).

## 1. Security & Ephemeral Guarantees

- **Loopback only**: `compose.yaml` binds the Windmill web UI strictly to `127.0.0.1:${WINDMILL_PORT:-8000}:8000`. PostgreSQL (`db`), `windmill_worker`, and `windmill_sync` publish zero host ports.
- **Out-of-repo runtime state & strict teardown**: All services declare `restart: "no"`. `up.sh` stores per-session `WINDMILL_DB_PASSWORD`, `WINDMILL_SUPERADMIN_SECRET`, and `WINDMILL_ADMIN_PASSWORD` in mode-`0600` `runtime.env` inside `$state_dir` outside the repository (`${XDG_RUNTIME_DIR}/nacfson-windmill` or `/tmp/nacfson-windmill-<uid>`, mode `0700`, rotating `admin@windmill.dev` away from Windmill's default password during bootstrap). `down.sh` runs `docker compose down -v --remove-orphans` unconditionally, fails loudly preserving `$state_dir` if teardown errors, and deletes `$state_dir` only after teardown succeeds.
- **Enforced TTL teardown**: `up.sh` defaults to `--ttl 60` minutes (range `1..240`), prints both UTC and local expiry deadlines, cleans up partial containers on startup failure or interrupt, and schedules teardown via `systemd-run --user --on-active=<ttl>s` (unit `nacfson-windmill-ttl.timer`, forwarding explicit `PATH` plus `DOCKER_HOST`, `DOCKER_CONFIG`, `DOCKER_CONTEXT`, and `XDG_RUNTIME_DIR` when set) when a user systemd manager is running, or via a detached `nohup` watchdog process (`watchdog.pid`) as a portable fallback.
- **Minimal read-only worker mounts**: `windmill_worker` bind-mounts **only** `infra/vault` (`/workspace/infra/vault:ro`) and `deploy/platform/vault/policies` (`/workspace/deploy/platform/vault/policies:ro`), never the repository root or `$state_dir`, so Windmill jobs cannot read `runtime.env`. Terraform writes `.terraform` provider cache (`TF_DATA_DIR`) and `.tfplan` binaries exclusively inside the ephemeral `windmill_plans` volume (`/var/lib/windmill-plans`). `windmill_worker` sets `DISABLE_NSJAIL=true` and `WHITELIST_ENVS` for non-secret runtime paths, and `run_tf_plan.sh` / `run_tf_apply.sh` set `GOOGLE_APPLICATION_CREDENTIALS=/run/gcloud/application_default_credentials.json` when host ADC exists so Terraform `backend "gcs"` reads `/run/gcloud:ro`.
- **Scoped OpenBao policy & trust boundary**: [`deploy/platform/vault/policies/vault-terraform.hcl`](../../../deploy/platform/vault/policies/vault-terraform.hcl) is excluded from `infra/vault/policies.tf` and installed once with the bootstrap/root token so a normal Terraform run never modifies its own ACL. It grants `sys/mounts/auth/kubernetes` (`read`), `sys/mounts/auth/kubernetes/tune` (`read`, `update`), `auth/kubernetes/config` (`create`, `read`, `update`), `auth/kubernetes/role/*` (`create`, `read`, `update`, `delete`), and `sys/policies/acl/*` (`create`, `read`, `update`, `delete`), while explicitly denying `sys/policies/acl/vault-terraform` and granting zero `kv/*`, `transit/*`, `sys/storage/*`, `auth/kubernetes/login`, or mount create/delete access. **Trust boundary**: this token can still manage OpenBao ACL policies and Kubernetes auth roles, so treat both the token and the Windmill session as privileged control-plane credentials.
- **No secrets in Git or `.env`**: `.env` is strictly limited to non-secret config keys; `up.sh` rejects `.env` if any secret or unsupported key appears.

## 2. Prerequisites

1. **Docker & Docker Compose** (`docker compose` v2+).
2. **Cluster & GCS State Access**:
   - Port-forward OpenBao to localhost in a separate terminal:
     ```bash
     kubectl -n vault port-forward svc/openbao-service 8200:8200
     ```
   - Valid `kubeconfig` (defaults to `${KUBECONFIG}` or `~/.kube/config`, mounted `:ro` into `windmill_worker` at `/run/kube/config`) and GCP Application Default Credentials for `gs://nacfson-pipeline-tfstate` (defaults to `~/.config/gcloud`, mounted `:ro` at `/run/gcloud`).
   - Note on GKE exec plugins: `windmill_worker` is built on `ghcr.io/windmill-labs/windmill:1.901.0` + `hashicorp/terraform:1.17.2` and does not install `gke-gcloud-auth-plugin` inside the container; supply a bearer-token kubeconfig via `KUBECONFIG_HOST_PATH` if your default `~/.kube/config` invokes a host-only exec binary.
3. **Optional `systemd --user` session** (recommended on Linux workstations for kernel-managed TTL timers; `up.sh` automatically falls back to a detached watchdog process when unavailable).

## 3. Git-Reproducible Workspace Sync (Zero GUI Clicks)

All Windmill scripts and flows live in Git under [`workspace/`](workspace/) and use Windmill Community Edition features only:

- [`workspace/wmill.yaml`](workspace/wmill.yaml) — `wmill` CLI sync configuration (`includes: ["f/**"]`, skipping variables and secrets on sync so pushed scripts never clobber `f/vault/vault_token`).
- [`workspace/bootstrap-sync.sh`](workspace/bootstrap-sync.sh) — executed automatically by the one-shot `windmill_sync` Compose profile during `up.sh`; waits for `/api/version`, creates workspace `ops` (and binds `admin@windmill.dev`), rotates `admin@windmill.dev`'s password to the per-session `WINDMILL_ADMIN_PASSWORD` via `/api/users/set_password_of/admin%40windmill.dev`, writes a short-lived mode-`0600` `remotes.ndjson` so `wmill sync push --yes --skip-secrets --skip-variables` runs with zero tokens on CLI `argv`, and sets non-secret `f/vault/vault_addr`.
- [`workspace/f/vault/run_tf_plan.sh`](workspace/f/vault/run_tf_plan.sh) — runs `terraform init -lockfile=readonly` and `terraform plan -detailed-exitcode -out=...`, writing `plan_id`, `plan_sha256`, and `has_changes`.
- [`workspace/f/vault/run_tf_apply.sh`](workspace/f/vault/run_tf_apply.sh) — re-hashes `/var/lib/windmill-plans/<plan_id>.tfplan`, fails closed unless it matches `expected_plan_sha256`, runs `terraform apply`, and deletes the single-use `.tfplan` file.
- [`workspace/f/vault/tf_notify.sh`](workspace/f/vault/tf_notify.sh) — flow failure handler (`f/vault/tf_notify`) that reads OpenBao KV v2 `kv/data/notify/discord/windmill` with `f/vault/vault_notify_token` and posts a compact Discord embed without exposing secrets.
- [`workspace/f/vault/vault_tf_plan.flow/flow.yaml`](workspace/f/vault/vault_tf_plan.flow/flow.yaml) — standalone read-only plan flow (`f/vault/vault_tf_plan`) with flow-level `failure_module` wired to `f/vault/tf_notify`.
- [`workspace/f/vault/vault_tf_apply.flow/flow.yaml`](workspace/f/vault/vault_tf_apply.flow/flow.yaml) — directly triggered Community Edition apply flow (`f/vault/vault_tf_apply`) requiring `plan_id` and `plan_sha256` (`^[0-9a-f]{64}$`) plus optional `approver_note` and `kubeconfig_context`, with flow-level `failure_module` wired to `f/vault/tf_notify`.

Pinned container images:
- Windmill Community Edition server/worker/sync: `ghcr.io/windmill-labs/windmill:1.901.0`
- PostgreSQL: `postgres:16.8-alpine`
- Terraform CLI inside [`worker/Dockerfile`](worker/Dockerfile): `hashicorp/terraform:1.17.2` (matching [`infra/gcp/.terraform-version`](../../gcp/.terraform-version))

## 4. Starting & Stopping (`up.sh` / `down.sh`)

Copy `.env.example` to `.env` (gitignored) only if you want to override non-secret defaults:

```bash
cp infra/workstation/windmill/.env.example infra/workstation/windmill/.env
```

Start the stack (default 60-minute TTL):

```bash
./infra/workstation/windmill/up.sh
```

Override TTL, port, or OpenBao URL:

```bash
./infra/workstation/windmill/up.sh --ttl 30 --port 18080 --vault-addr http://host.docker.internal:8200
```

`up.sh` prints:
- `WINDMILL_URL=http://127.0.0.1:<port>`
- `WINDMILL_LOGIN_EMAIL=admin@windmill.dev`
- `WINDMILL_ADMIN_PASSWORD_FILE=<state_dir>/runtime.env` (read the per-session `WINDMILL_ADMIN_PASSWORD` from that `0600` file)
- `TTL_MINUTES=<ttl>`, `DEADLINE_UTC=<iso8601>`, `DEADLINE_LOCAL=<local-time>`
- `TEARDOWN_TIMER=<systemd-user-timer or detached-watchdog>`

Stop early (fails non-zero preserving `<state_dir>` if compose teardown fails):

```bash
./infra/workstation/windmill/down.sh
```

## 5. Loading the Two Required Values (`VAULT_ADDR` and `VAULT_TOKEN`)

1. **Install `vault-terraform` policy once with the bootstrap/root token, then mint a short-lived `vault-terraform` token**:
   ```bash
   VAULT_ADDR=http://127.0.0.1:8200 bao policy write vault-terraform deploy/platform/vault/policies/vault-terraform.hcl
   VAULT_ADDR=http://127.0.0.1:8200 bao token create -policy=vault-terraform -ttl=60m -field=token
   ```
2. **Set `VAULT_ADDR`** so the Linux container `windmill_worker` can reach the host's `kubectl port-forward` on `127.0.0.1:8200`:
   - `compose.yaml` configures `extra_hosts: ["host.docker.internal:host-gateway"]` and defaults `VAULT_ADDR=http://host.docker.internal:8200`.
   - If the container cannot reach `host.docker.internal`, bind `kubectl -n vault port-forward --address <docker0-ip> svc/openbao-service 8200:8200` strictly to the `docker0` bridge IP and pass `--vault-addr http://<docker0-ip>:8200` (keep `kubectl` unexposed to external interfaces).
3. **Load `VAULT_TOKEN` into the single Windmill secret variable `f/vault/vault_token`**:
   - Interactive hidden prompt (recommended — keeps token out of shell history and env):
     ```bash
     ./infra/workstation/windmill/load-vault-token.sh --provider prompt
     ```
   - Or from current shell environment during startup:
     ```bash
     VAULT_TOKEN="$(...)" ./infra/workstation/windmill/up.sh
     ```

**Single injection point**: Both `run_tf_plan.sh` and `run_tf_apply.sh` read `VAULT_TOKEN` solely from Windmill's encrypted workspace variable `f/vault/vault_token` via internal API (`BASE_INTERNAL_URL`). Flow inputs and `.env` never accept `VAULT_TOKEN`.

## 6. Two-Flow Plan & Apply Procedure (Community Edition)

1. Open `http://127.0.0.1:8000` (sign in with `admin@windmill.dev` and `WINDMILL_ADMIN_PASSWORD` from `$state_dir/runtime.env`, workspace `ops`).
2. Run **`f/vault/vault_tf_plan`**. It executes `run_tf_plan.sh`, saves `/var/lib/windmill-plans/<plan_id>.tfplan`, and prints `PLAN_ID=...`, `PLAN_SHA256=...`, and `HAS_CHANGES=true|false` along with the Terraform diff.
3. Inspect the Terraform diff in the `vault_tf_plan` run log. If `HAS_CHANGES=false`, stop here.
4. To authorize changes, copy `PLAN_ID` and the exact 64-character lowercase hex `PLAN_SHA256` from the plan output, open **`f/vault/vault_tf_apply`**, enter `plan_id`, `plan_sha256`, and optional `approver_note`, and run the flow (triggering `vault_tf_apply` with the verified digest is the approval step).
5. `run_tf_apply.sh` re-hashes `/var/lib/windmill-plans/<plan_id>.tfplan` on disk, fails closed unless it matches `plan_sha256` bit-for-bit, runs `terraform apply`, and deletes the single-use `.tfplan` file immediately afterward.
6. Run `./infra/workstation/windmill/down.sh` when finished (or let the 60-minute TTL timer tear the stack down automatically).

## 7. Failure Notifications (`f/vault/tf_notify`)

Both `f/vault/vault_tf_plan` and `f/vault/vault_tf_apply` attach a Community Edition flow-level `failure_module` (`id: failure`, pointing to `f/vault/tf_notify`). In Windmill Community Edition `1.901.0`, `failure_module` runs **once** after a failing step exhausts any retries, never runs on success, and keeps the overall flow status marked failed unless `{recover: true}` is returned (`tf_notify.sh` does not emit `recover: true`).

### Why `tf_notify.sh` reads OpenBao directly instead of calling `vault-notify-proxy`

`vault-notify-proxy` (`services/vault-proxies/cmd/notify-proxy/`) authenticates `POST /v1/notify/{channel}` callers strictly by resolving the peer Pod IP via the Kubernetes API (`podid.Resolver`) and checking `NOTIFY_GRANTS` plus `NetworkPolicy/notify-proxy-policy` (only in-cluster pods in namespace `observability` are permitted). Forwarding `svc/notify-gateway` from a workstation arrives at `vault-notify-proxy:8080` from `127.0.0.1`, which matches no Pod IP and fails with `403 Forbidden`.

To preserve the repository's secret boundary (Discord webhook URLs remain exclusively inside OpenBao, never in Git, `.env`, Windmill variables, or shell arguments):
- The Discord webhook URL lives in OpenBao KV v2 at **`kv/notify/discord/windmill`** (API path `kv/data/notify/discord/windmill`, field `url`, matching `vault-notify-proxy`'s `kv/notify/discord/<channel>` layout).
- Read access is granted by a separate single-path OpenBao policy, [`deploy/platform/vault/policies/windmill-notify.hcl`](../../../deploy/platform/vault/policies/windmill-notify.hcl) (managed by `infra/vault/policies.tf`), granting `read` on `kv/data/notify/discord/windmill` and nothing else. `vault-terraform.hcl` stays untouched with zero `kv/*` access.
- `tf_notify.sh` reuses the existing OpenBao loopback tunnel (`kubectl -n vault port-forward svc/openbao-service 8200:8200` -> `f/vault/vault_addr`) and authenticates with a separate short-lived token stored in Windmill secret variable **`f/vault/vault_notify_token`**.
- **Prerequisite for live Discord delivery**: the container running `windmill_worker` must have outbound HTTPS egress to `https://discord.com/api/webhooks/...` alongside its OpenBao tunnel (`VAULT_ADDR`). Because Windmill Community Edition passes `Error::ExitStatus` for failed bash scripts without setting `error.step_id`, each flow passes `error.step_id ?? "plan"` or `error.step_id ?? "apply"` as the failing step fallback.

### One-Time Webhook Registration & Ephemeral Notify Token Setup

1. **Register the Discord webhook URL out of band in OpenBao** (silent prompt + stdin so the URL never enters Git, shell history, or `argv`):
   ```bash
   read -r -s -p "Discord webhook URL: " u && echo && printf '%s' "$u" | VAULT_ADDR=http://127.0.0.1:8200 bao kv put kv/notify/discord/windmill url=- && unset u
   ```
   *(If `windmill-notify` has not yet been applied via `infra/vault`, write it first with `VAULT_ADDR=http://127.0.0.1:8200 bao policy write windmill-notify deploy/platform/vault/policies/windmill-notify.hcl`.)*

2. **Mint a short-lived `windmill-notify` token and load it into `f/vault/vault_notify_token`**:
   ```bash
   VAULT_ADDR=http://127.0.0.1:8200 bao token create -policy=windmill-notify -ttl=60m -field=token
   ./infra/workstation/windmill/load-vault-token.sh --target notify --provider prompt
   ```
   *(Or pass `VAULT_NOTIFY_TOKEN="$(...)" ./infra/workstation/windmill/load-vault-token.sh --target notify --provider env`.)*

## 8. Bitwarden Secrets Manager (`bws`) Seam (Not Yet Implemented)

[`load-vault-token.sh`](load-vault-token.sh) isolates token acquisition inside `resolve_vault_token()` keyed by `VAULT_TOKEN_PROVIDER` (`env`, `prompt`, or `bws`):

- Passing `--token-provider bws` to `up.sh` or `--provider bws` to `load-vault-token.sh` exits `2` with the target contract notice (`#215`).
- When Bitwarden Secrets Manager (`bws`) CLI integration lands in a follow-up PR, `resolve_vault_token()` will read `BWS_VAULT_TOKEN_SECRET_ID` using `BWS_ACCESS_TOKEN` and upsert the exact same Windmill variable `f/vault/vault_token` — requiring **zero changes** to `compose.yaml`, `run_tf_plan.sh`, `run_tf_apply.sh`, or either `flow.yaml`.
