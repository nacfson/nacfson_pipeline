# Ephemeral Local Windmill Ops Stack (`infra/workstation/windmill/`)

Throwaway loopback-only (`127.0.0.1`) Windmill Community Edition stack for running a two-flow `terraform plan` -> operator SHA-256 verification -> `terraform apply` workflow on [`infra/vault/`](../../vault/README.md) with a short-lived `vault-terraform` OpenBao token instead of keeping a standing root token in shell env (tracks issue `#215`).

## 1. Security & Ephemeral Guarantees

- **Loopback only**: `compose.yaml` binds the Windmill web UI strictly to `127.0.0.1:${WINDMILL_PORT:-8000}:8000`. PostgreSQL (`db`), `windmill_worker`, and `windmill_sync` publish zero host ports.
- **Out-of-repo runtime state & strict teardown**: All services declare `restart: "no"`. Every `windmill.sh up` invocation (plain `windmill.sh` with no arguments runs `up`) tears down any prior stack (`docker compose down -v --remove-orphans`), generates fresh per-session `WINDMILL_DB_PASSWORD`, `WINDMILL_SUPERADMIN_SECRET`, and `WINDMILL_ADMIN_PASSWORD` under `umask 077` into mode-`0600` `runtime.env` inside `$state_dir` outside the repository (`WINDMILL_STATE_DIR`, default `${XDG_RUNTIME_DIR:-/tmp}/nacfson-windmill-<uid>`, mode `0700`), and rotates `admin@windmill.dev`'s password away from Windmill's default during startup. `windmill.sh down` runs `docker compose down -v --remove-orphans`, fails loudly preserving `$state_dir` if teardown errors, and deletes `$state_dir` only after teardown succeeds.
- **Enforced TTL teardown**: `windmill.sh up` defaults to `WINDMILL_TTL_MINUTES=60` (range `1..240`), tears down partial containers on startup error or `SIGINT`/`SIGTERM`, and schedules teardown via `systemd-run --user --on-active=<ttl>m` (unit `nacfson-windmill-ttl.timer`, setting `WINDMILL_STATE_DIR=<state_dir>` and `WINDMILL_TEARDOWN_REASON=ttl-expired`, and forwarding `PATH`, `DOCKER_HOST`, `DOCKER_CONFIG`, `DOCKER_CONTEXT`, and `XDG_RUNTIME_DIR` when set) when a user systemd manager is running, or via a detached `nohup` watchdog process (`watchdog.pid`, same `WINDMILL_STATE_DIR` and `WINDMILL_TEARDOWN_REASON` environment) as a fallback.
- **Minimal read-only worker mounts**: `windmill_worker` bind-mounts **only** `infra/vault` (`/workspace/infra/vault:ro`) and `deploy/platform/vault/policies` (`/workspace/deploy/platform/vault/policies:ro`), never the repository root or `$state_dir`, so Windmill jobs cannot read `runtime.env`. Terraform writes `.terraform` provider cache (`TF_DATA_DIR`) and `.tfplan` binaries exclusively inside the ephemeral `windmill_plans` volume (`/var/lib/windmill-plans`). `windmill_worker` sets `DISABLE_NSJAIL=true` and `WHITELIST_ENVS` for non-secret runtime paths, and `run_tf_plan.sh` / `run_tf_apply.sh` set `GOOGLE_APPLICATION_CREDENTIALS=/run/gcloud/application_default_credentials.json` when host ADC exists so Terraform `backend "gcs"` reads `/run/gcloud:ro`.
- **Scoped OpenBao policy & trust boundary**: [`deploy/platform/vault/policies/vault-terraform.hcl`](../../../deploy/platform/vault/policies/vault-terraform.hcl) is excluded from `infra/vault/policies.tf` and installed once with the bootstrap/root token so a normal Terraform run never modifies its own ACL. It grants `sys/mounts/auth/kubernetes` (`read`), `sys/mounts/auth/kubernetes/tune` (`read`, `update`), `auth/kubernetes/config` (`create`, `read`, `update`), `auth/kubernetes/role/*` (`create`, `read`, `update`, `delete`), and `sys/policies/acl/*` (`create`, `read`, `update`, `delete`), while explicitly denying `sys/policies/acl/vault-terraform` and granting zero `kv/*`, `transit/*`, `sys/storage/*`, `auth/kubernetes/login`, or mount create/delete access. **Trust boundary**: this token can still manage OpenBao ACL policies and Kubernetes auth roles, so treat both the token and the Windmill session as privileged control-plane credentials.
- **No secrets in Git**: Configuration overrides (`WINDMILL_PORT`, `WINDMILL_TTL_MINUTES`, `VAULT_ADDR`, `WINDMILL_WORKSPACE`, `WINDMILL_STATE_DIR`, `WINDMILL_TEARDOWN_REASON`) come only from environment variables, whose defaults are declared in one block at the top of `windmill.sh`; `windmill.sh` accepts no flags. Secrets exist only inside ephemeral `$state_dir/runtime.env`.

## 2. Prerequisites

1. **Docker Engine & Docker Compose v2 plugin (`docker compose`)**, with the operator user in the `docker` group (or an active `DOCKER_HOST` context). `windmill.sh` fails immediately if `docker` or `docker compose` is unavailable.
2. **Host CLI utilities (`jq`, `curl`)** on `PATH` (`windmill.sh` / `windmill.sh up` preflights `docker`, `docker compose`, `jq`, and `curl` before tearing down any prior stack or writing state).
3. **Cluster & GCS State Access**:
   - Port-forward OpenBao to localhost in a separate terminal:
     ```bash
     kubectl -n vault port-forward svc/openbao-service 8200:8200
     ```
   - Valid `kubeconfig` (defaults to `${KUBECONFIG}` or `~/.kube/config`, mounted `:ro` into `windmill_worker` at `/run/kube/config`) and GCP Application Default Credentials for `gs://nacfson-pipeline-tfstate` (defaults to `~/.config/gcloud`, mounted `:ro` at `/run/gcloud`).
   - Note on GKE exec plugins: `windmill_worker` is built on `ghcr.io/windmill-labs/windmill:1.901.0` + `hashicorp/terraform:1.17.2` and does not install `gke-gcloud-auth-plugin` inside the container; supply a bearer-token kubeconfig via `KUBECONFIG_HOST_PATH` if your default `~/.kube/config` invokes a host-only exec binary.
4. **Optional `systemd --user` session** (recommended on Linux workstations for kernel-managed TTL timers; `windmill.sh` falls back to a detached watchdog process when unavailable).

## 3. Git-Reproducible Workspace Sync (Zero GUI Clicks)

All Windmill scripts and flows live in Git under [`workspace/`](workspace/) and use Windmill Community Edition features only:

- [`workspace/wmill.yaml`](workspace/wmill.yaml) — `wmill` CLI sync configuration (`includes: ["f/**"]`, skipping variables and secrets on sync so pushed scripts never clobber `f/vault/vault_token`).
- `windmill_sync` service in [`compose.yaml`](compose.yaml) — runs `wmill --config-dir /tmp/wmill sync push --workspace "$WINDMILL_WORKSPACE" --yes --skip-secrets --skip-variables` inline after `windmill.sh up` waits for `/api/version`, creates workspace `ops`, binds `admin@windmill.dev`, and rotates `admin@windmill.dev`'s password to the per-session `WINDMILL_ADMIN_PASSWORD` (writing `remotes.ndjson` under `umask 077` so zero tokens appear on CLI `argv`). `windmill.sh up` then creates `f/vault/vault_addr` (and `f/vault/vault_token` when `VAULT_TOKEN` is set in env).
- [`workspace/f/vault/run_tf_plan.sh`](workspace/f/vault/run_tf_plan.sh) — runs `terraform init -lockfile=readonly` and `terraform plan -detailed-exitcode -out=...`, writing `plan_id`, `plan_sha256`, and `has_changes`.
- [`workspace/f/vault/run_tf_apply.sh`](workspace/f/vault/run_tf_apply.sh) — re-hashes `/var/lib/windmill-plans/<plan_id>.tfplan`, fails closed unless it matches `expected_plan_sha256`, runs `terraform apply`, and deletes the single-use `.tfplan` file.
- [`workspace/f/vault/vault_tf_plan.flow/flow.yaml`](workspace/f/vault/vault_tf_plan.flow/flow.yaml) — standalone read-only plan flow (`f/vault/vault_tf_plan`).
- [`workspace/f/vault/vault_tf_apply.flow/flow.yaml`](workspace/f/vault/vault_tf_apply.flow/flow.yaml) — directly triggered Community Edition apply flow (`f/vault/vault_tf_apply`) requiring `plan_id` and `plan_sha256` (`^[0-9a-f]{64}$`) plus optional `approver_note` and `kubeconfig_context`.

Pinned container images:
- Windmill Community Edition server/worker/sync: `ghcr.io/windmill-labs/windmill:1.901.0`
- PostgreSQL: `postgres:16.8-alpine`
- Terraform CLI inside [`worker/Dockerfile`](worker/Dockerfile): `hashicorp/terraform:1.17.2` (matching [`infra/gcp/.terraform-version`](../../gcp/.terraform-version))

## 4. Starting & Stopping (`windmill.sh`)

`windmill.sh` takes one optional verb and no flags: no arguments (or `up`) starts the stack, `down` stops it, and `-h`/`--help` prints usage. Any other verb or any extra argument prints usage and exits `1`.

Start a clean stack (default 60-minute TTL):

```bash
./infra/workstation/windmill/windmill.sh
```

All configuration comes from environment variables; unset variables fall back to the defaults declared at the top of `windmill.sh`:

| Variable | Default | Notes |
| :--- | :--- | :--- |
| `WINDMILL_TTL_MINUTES` | `60` | Must be `1..240`. |
| `WINDMILL_PORT` | `8000` | Must be `1024..65535`; bound to `127.0.0.1` only. |
| `VAULT_ADDR` | `http://host.docker.internal:8200` | OpenBao URL as seen from `windmill_worker`. |
| `WINDMILL_WORKSPACE` | `ops` | Windmill workspace id. |
| `WINDMILL_STATE_DIR` | `${XDG_RUNTIME_DIR:-/tmp}/nacfson-windmill-<uid>` | Must be outside the repository and not a symlink. |
| `WINDMILL_TEARDOWN_REASON` | `manual` | Label printed by `down`; internal callers set `clean-start`, `startup-failed`, or `ttl-expired`. |
| `WINDMILL_IMAGE`, `POSTGRES_IMAGE` | pinned tags (see §3) | Container image pins. |

Override TTL, port, or OpenBao URL:

```bash
WINDMILL_TTL_MINUTES=30 WINDMILL_PORT=18080 VAULT_ADDR=http://host.docker.internal:8200 ./infra/workstation/windmill/windmill.sh
```

`windmill.sh up` prints:
- `WINDMILL_URL=http://127.0.0.1:<port>`
- `WINDMILL_WORKSPACE=<workspace>`
- `WINDMILL_LOGIN_EMAIL=admin@windmill.dev`
- `WINDMILL_ADMIN_PASSWORD_FILE=<state_dir>/runtime.env` (read the fresh per-session `WINDMILL_ADMIN_PASSWORD` from that `0600` file)
- `TTL_MINUTES=<ttl>`, `TEARDOWN_TIMER=<systemd-user-timer or detached-watchdog>`

Stop early (fails non-zero preserving `<state_dir>` if compose teardown fails; export the same `WINDMILL_STATE_DIR` used at startup if you overrode it):

```bash
./infra/workstation/windmill/windmill.sh down
```

## 5. Loading `VAULT_ADDR` and `VAULT_TOKEN`

1. **Install `vault-terraform` policy once with the bootstrap/root token, then mint a short-lived `vault-terraform` token**:
   ```bash
   VAULT_ADDR=http://127.0.0.1:8200 bao policy write vault-terraform deploy/platform/vault/policies/vault-terraform.hcl
   VAULT_ADDR=http://127.0.0.1:8200 bao token create -policy=vault-terraform -ttl=60m -field=token
   ```
2. **Set `VAULT_ADDR`** so the Linux container `windmill_worker` can reach the host's `kubectl port-forward` on `127.0.0.1:8200`:
   - `compose.yaml` configures `extra_hosts: ["host.docker.internal:host-gateway"]` and defaults `VAULT_ADDR=http://host.docker.internal:8200`.
   - If the container cannot reach `host.docker.internal`, bind `kubectl -n vault port-forward --address <docker0-ip> svc/openbao-service 8200:8200` strictly to the `docker0` bridge IP and start with `VAULT_ADDR=http://<docker0-ip>:8200 ./infra/workstation/windmill/windmill.sh` (keep `kubectl` unexposed to external interfaces).
3. **Pass `VAULT_TOKEN` at startup** so `windmill.sh up` stores it in encrypted workspace variable `f/vault/vault_token` (and unsets it from shell env before containers or TTL timers spawn):
   ```bash
   VAULT_TOKEN="$(...)" ./infra/workstation/windmill/windmill.sh
   ```

**Single injection point**: Both `run_tf_plan.sh` and `run_tf_apply.sh` read `VAULT_TOKEN` solely from Windmill's encrypted workspace variable `f/vault/vault_token` via internal API (`BASE_INTERNAL_URL`). Flow inputs never accept `VAULT_TOKEN`.

## 6. Two-Flow Plan & Apply Procedure (Community Edition)

1. Open `http://127.0.0.1:8000` (sign in with `admin@windmill.dev` and `WINDMILL_ADMIN_PASSWORD` from `$state_dir/runtime.env`, workspace `ops`).
2. Run **`f/vault/vault_tf_plan`**. It executes `run_tf_plan.sh`, saves `/var/lib/windmill-plans/<plan_id>.tfplan`, and prints `PLAN_ID=...`, `PLAN_SHA256=...`, and `HAS_CHANGES=true|false` along with the Terraform diff.
3. Inspect the Terraform diff in the `vault_tf_plan` run log. If `HAS_CHANGES=false`, stop here.
4. To authorize changes, copy `PLAN_ID` and the exact 64-character lowercase hex `PLAN_SHA256` from the plan output, open **`f/vault/vault_tf_apply`**, enter `plan_id`, `plan_sha256`, and optional `approver_note`, and run the flow (triggering `vault_tf_apply` with the verified digest is the approval step).
5. `run_tf_apply.sh` re-hashes `/var/lib/windmill-plans/<plan_id>.tfplan` on disk, fails closed unless it matches `plan_sha256` bit-for-bit, runs `terraform apply`, and deletes the single-use `.tfplan` file immediately afterward.
6. Run `./infra/workstation/windmill/windmill.sh down` when finished (or let the 60-minute TTL timer tear the stack down automatically).

## 7. Non-goals

The stack is started and driven manually, so failures are read directly from the run output in the UI by the operator who started the run. There is deliberately no notification or webhook integration: failure notifications only earn their keep once runs become scheduled or unattended. If notifications are ever needed, the estate's path is `vault-notify-proxy`, which cannot be used from a local workstation because it authorizes callers by pod identity and its `NetworkPolicy` admits only observability pods in the cluster.

Other deliberate omissions:

- **Alternative container engines**: Docker Engine plus the Compose v2 plugin (`docker compose`) only; there is no container-engine abstraction or fallback runtime.
- **Bash-side self-verification**: `windmill.sh up` spawns the stack, waits for `/api/version`, creates the workspace, syncs flows once, seeds variables, schedules TTL teardown, and exits; runtime and workflow checks belong in Windmill, not bash.
- **Persistent state or secret reuse**: Every `windmill.sh up` tears down any prior instance and generates fresh ephemeral credentials and an empty database.
- **`.env` file configuration or standing secrets**: `windmill.sh` never reads `.env` (`--env-file` points strictly to ephemeral `$state_dir/runtime.env`), and no secret-provider plugin or standing token file is maintained; configuration comes solely from shell environment variables.
- **Windmill Enterprise Edition features**: Approval gates and workspace flows rely exclusively on Community Edition primitives (the two-flow plan -> SHA-256 -> apply pattern).
