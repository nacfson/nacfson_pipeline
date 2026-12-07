# Ephemeral Local Windmill Ops Stack (`infra/workstation/windmill/`)

Throwaway loopback-only (`127.0.0.1`) Windmill stack for running 2-step `terraform plan` -> human approval -> `terraform apply` on [`infra/vault/`](../../vault/README.md) with a short-lived least-privilege OpenBao token instead of a standing root token (tracks issue `#215`).

## 1. Security & Ephemeral Guarantees

- **Loopback only**: `compose.yaml` binds the Windmill web UI strictly to `127.0.0.1:${WINDMILL_PORT:-8000}:8000`. PostgreSQL (`db`), `windmill_worker`, and `windmill_sync` publish zero host ports.
- **No persistence across sessions**: All services declare `restart: "no"`. `up.sh` generates per-session `WINDMILL_DB_PASSWORD`, `WINDMILL_SUPERADMIN_SECRET`, and `WINDMILL_ADMIN_PASSWORD` in mode-`0600` `.state/runtime.env` (rotating `admin@windmill.dev` away from Windmill's default password during bootstrap). `down.sh` runs `docker compose down -v --remove-orphans` and deletes `.state/`, wiping the ephemeral PostgreSQL database, Windmill job history, saved `.tfplan` volume, and per-run credentials.
- **Enforced TTL teardown**: `up.sh` defaults to `--ttl 60` minutes (range `1..240`), prints both UTC and local expiry deadlines, cleans up partial containers on startup failure or interrupt, and schedules teardown via `systemd-run --user --on-active=<ttl>s` (unit `nacfson-windmill-ttl.timer`) when a user systemd manager is running, or via a detached `nohup` watchdog process (`watchdog.pid`) as a portable fallback.
- **Read-only repository & ADC mounts**: The repo root mounts into `windmill_worker` at `/workspace:ro`. Terraform writes `.terraform` provider cache (`TF_DATA_DIR`) and `.tfplan` binaries exclusively inside the ephemeral `windmill_plans` volume (`/var/lib/windmill-plans`). `windmill_worker` sets `DISABLE_NSJAIL=true` and `WHITELIST_ENVS` for non-secret runtime paths, and `run_tf_plan.sh` / `run_tf_apply.sh` set `GOOGLE_APPLICATION_CREDENTIALS=/run/gcloud/application_default_credentials.json` when host ADC exists so Terraform `backend "gcs"` reads `/run/gcloud:ro`.
- **Least-privilege OpenBao policy**: [`deploy/platform/vault/policies/vault-terraform.hcl`](../../../deploy/platform/vault/policies/vault-terraform.hcl) grants access **only** to `sys/auth/kubernetes*`, `auth/kubernetes/*`, and `sys/policies/acl/*`, with zero `kv/data/*`, `transit/*`, `sys/mounts/*`, or `sys/storage/*` access.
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

All Windmill scripts and flows live in Git under [`workspace/`](workspace/):

- [`workspace/wmill.yaml`](workspace/wmill.yaml) — `wmill` CLI sync configuration (`includes: ["f/**"]`, skipping variables and secrets on sync so pushed scripts never clobber `f/vault/vault_token`).
- [`workspace/bootstrap-sync.sh`](workspace/bootstrap-sync.sh) — executed automatically by the one-shot `windmill_sync` Compose profile during `up.sh`; waits for `/api/version`, creates workspace `ops` (and binds `admin@windmill.dev`), rotates `admin@windmill.dev`'s password to the per-session `WINDMILL_ADMIN_PASSWORD` via `/api/users/set_password_of/admin%40windmill.dev`, writes a short-lived mode-`0600` `remotes.ndjson` so `wmill sync push --yes --skip-secrets --skip-variables` runs with zero tokens on CLI `argv`, and sets non-secret `f/vault/vault_addr`.
- [`workspace/f/vault/run_tf_plan.sh`](workspace/f/vault/run_tf_plan.sh) — runs `terraform init -lockfile=readonly` and `terraform plan -detailed-exitcode -out=...`, writing `plan_id`, `plan_sha256`, and `has_changes`.
- [`workspace/f/vault/approval_gate.sh`](workspace/f/vault/approval_gate.sh) — formats the human review checkpoint (`PLAN_ID`, `PLAN_SHA256`).
- [`workspace/f/vault/run_tf_apply.sh`](workspace/f/vault/run_tf_apply.sh) — re-hashes `/var/lib/windmill-plans/<plan_id>.tfplan`, fails closed unless it matches `expected_plan_sha256`, runs `terraform apply`, and deletes the single-use `.tfplan` file.
- [`workspace/f/vault/vault_tf_plan.flow/flow.yaml`](workspace/f/vault/vault_tf_plan.flow/flow.yaml) — standalone read-only plan flow (`f/vault/vault_tf_plan`).
- [`workspace/f/vault/vault_tf_apply.flow/flow.yaml`](workspace/f/vault/vault_tf_apply.flow/flow.yaml) — 2-step `plan` -> `suspend` approval -> `apply` flow (`f/vault/vault_tf_apply`).

Pinned container images:
- Windmill server/worker/sync: `ghcr.io/windmill-labs/windmill:1.901.0`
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

Stop early (idempotent — safe to run repeatedly even when already stopped):

```bash
./infra/workstation/windmill/down.sh
```

## 5. Loading the Two Required Values (`VAULT_ADDR` and `VAULT_TOKEN`)

1. **Mint a short-lived `vault-terraform` token** from an existing operator session (or break-glass ceremony during bootstrap before `vault-terraform` policy exists):
   ```bash
   VAULT_ADDR=http://127.0.0.1:8200 bao token create -policy=vault-terraform -ttl=60m -field=token
   ```
2. **Set `VAULT_ADDR`** so the Linux container `windmill_worker` can reach the host's `kubectl port-forward` on `127.0.0.1:8200`:
   - `compose.yaml` configures `extra_hosts: ["host.docker.internal:host-gateway"]` and defaults `VAULT_ADDR=http://host.docker.internal:8200`.
   - Start `kubectl -n vault port-forward --address 0.0.0.0 ...` only if Docker bridge cannot reach `127.0.0.1` via `host.docker.internal`, or bind `port-forward` to the `docker0` bridge IP and pass `--vault-addr http://<docker0-ip>:8200` (keep `kubectl` unexposed to external interfaces).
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

## 6. How the 2-Step Approval Flow Works

1. Open `http://127.0.0.1:8000` (sign in with `admin@windmill.dev` and `WINDMILL_ADMIN_PASSWORD` from `.state/runtime.env`, workspace `ops`).
2. Run **`f/vault/vault_tf_plan`** first if you only want to inspect drift, or run **`f/vault/vault_tf_apply`** directly.
3. Step 1 (`plan`) executes `run_tf_plan.sh` and writes `/var/lib/windmill-plans/<plan_id>.tfplan`, printing `PLAN_ID=...`, `PLAN_SHA256=...`, and `HAS_CHANGES=true|false`.
   - If `has_changes` is `false`, `stop_after_if` ends the flow cleanly without pausing for approval.
4. If `has_changes` is `true`, Step 2 (`approve`) runs `approval_gate.sh` and triggers Windmill's `suspend` gate (`required_events: 1`, `timeout: 1800`, `user_auth_required: true`, `show_on_home: true`).
5. Inspect the Step 1 Terraform diff in the Windmill run log, click **Approve / Resume**, and paste the exact 64-character hex `PLAN_SHA256` into `plan_sha256` on the `resume_form`.
6. Step 3 (`apply`) runs `run_tf_apply.sh`, verifies the saved binary `.tfplan` on disk matches `resume.plan_sha256` bit-for-bit, runs `terraform apply`, and deletes the `.tfplan` file immediately afterward.
7. Run `./infra/workstation/windmill/down.sh` when finished (or let the 60-minute TTL timer tear the stack down automatically).

## 7. Bitwarden Secrets Manager (`bws`) Seam (Not Yet Implemented)

[`load-vault-token.sh`](load-vault-token.sh) isolates token acquisition inside `resolve_vault_token()` keyed by `VAULT_TOKEN_PROVIDER` (`env`, `prompt`, or `bws`):

- Passing `--token-provider bws` to `up.sh` or `--provider bws` to `load-vault-token.sh` exits `2` with the target contract notice (`#215`).
- When Bitwarden Secrets Manager (`bws`) CLI integration lands in a follow-up PR, `resolve_vault_token()` will read `BWS_VAULT_TOKEN_SECRET_ID` using `BWS_ACCESS_TOKEN` and upsert the exact same Windmill variable `f/vault/vault_token` — requiring **zero changes** to `compose.yaml`, `run_tf_plan.sh`, `run_tf_apply.sh`, or either `flow.yaml`.
