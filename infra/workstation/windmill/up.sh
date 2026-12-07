#!/usr/bin/env bash

set -euo pipefail

SCRIPT_DIR="$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd)"

cli_ttl=""
cli_port=""
cli_vault_addr=""
cli_workspace=""
cli_token_provider=""
cli_state_dir=""
validate_only=0

usage() {
  cat <<'EOF'
Usage: up.sh [OPTIONS]

Starts the ephemeral loopback-only Windmill ops stack on 127.0.0.1, syncs the
versioned OpenBao Terraform flows, and schedules guaranteed teardown at TTL.

Options:
  --ttl <minutes>                   Stack lifetime in minutes, 1-240 (default: 60)
  --port <port>                     Loopback HTTP port on 127.0.0.1 (default: 8000)
  --vault-addr <url>                OpenBao URL for worker (default: http://host.docker.internal:8200)
  --workspace <name>                Windmill workspace id (default: ops)
  --token-provider <env|prompt|bws> VAULT_TOKEN loader seam (default: env)
  --state-dir <dir>                 Ephemeral runtime state dir (default: .state)
  --validate-only                   Validate config/TTL and print deadline without starting Docker
  -h, --help                        Show this help message
EOF
}

while [[ $# -gt 0 ]]; do
  case "$1" in
    --ttl)
      [[ $# -ge 2 ]] || { echo "ERROR: --ttl requires a value" >&2; exit 1; }
      cli_ttl="$2"
      shift 2
      ;;
    --port)
      [[ $# -ge 2 ]] || { echo "ERROR: --port requires a value" >&2; exit 1; }
      cli_port="$2"
      shift 2
      ;;
    --vault-addr)
      [[ $# -ge 2 ]] || { echo "ERROR: --vault-addr requires a value" >&2; exit 1; }
      cli_vault_addr="$2"
      shift 2
      ;;
    --workspace)
      [[ $# -ge 2 ]] || { echo "ERROR: --workspace requires a value" >&2; exit 1; }
      cli_workspace="$2"
      shift 2
      ;;
    --token-provider)
      [[ $# -ge 2 ]] || { echo "ERROR: --token-provider requires a value" >&2; exit 1; }
      cli_token_provider="$2"
      shift 2
      ;;
    --state-dir)
      [[ $# -ge 2 ]] || { echo "ERROR: --state-dir requires a value" >&2; exit 1; }
      cli_state_dir="$2"
      shift 2
      ;;
    --validate-only)
      validate_only=1
      shift
      ;;
    -h|--help)
      usage
      exit 0
      ;;
    *)
      echo "ERROR: Unknown option '$1'" >&2
      usage >&2
      exit 1
      ;;
  esac
done

to_abs_path() {
  local p="$1"
  local parent
  local base
  if [[ "${p}" == /* ]]; then
    printf '%s' "${p}"
    return 0
  fi
  if [[ -d "${p}" ]]; then
    (cd -- "${p}" && pwd -P)
    return 0
  fi
  parent="$(dirname -- "${p}")"
  base="$(basename -- "${p}")"
  if [[ -d "${parent}" ]]; then
    parent="$(cd -- "${parent}" && pwd -P)"
    printf '%s/%s' "${parent%/}" "${base}"
  else
    printf '%s/%s' "${PWD%/}" "${p#./}"
  fi
}

env_file="$(to_abs_path "${WINDMILL_ENV_FILE:-${SCRIPT_DIR}/.env}")"
env_windmill_image=""
env_postgres_image=""
env_port=""
env_workspace=""
env_ttl=""
env_vault_addr=""
env_token_provider=""
env_kubeconfig_host_path=""
env_gcloud_config_host_dir=""

strip_quotes() {
  local val="$1"
  if [[ "${#val}" -ge 2 ]]; then
    if [[ "${val:0:1}" == '"' && "${val: -1}" == '"' ]]; then
      val="${val:1:${#val}-2}"
    elif [[ "${val:0:1}" == "'" && "${val: -1}" == "'" ]]; then
      val="${val:1:${#val}-2}"
    fi
  fi
  printf '%s' "${val}"
}

if [[ -f "${env_file}" ]]; then
  while IFS= read -r raw_line || [[ -n "${raw_line}" ]]; do
    line="${raw_line%$'\r'}"
    [[ -n "${line//[[:space:]]/}" ]] || continue
    [[ ! "${line}" =~ ^[[:space:]]*# ]] || continue
    if [[ "${line}" != *=* ]]; then
      echo "ERROR: Malformed line in ${env_file}: expected KEY=VALUE" >&2
      exit 1
    fi
    key="${line%%=*}"
    key="${key//[[:space:]]/}"
    val="$(strip_quotes "${line#*=}")"
    case "${key}" in
      WINDMILL_IMAGE)
        env_windmill_image="${val}"
        ;;
      POSTGRES_IMAGE)
        env_postgres_image="${val}"
        ;;
      WINDMILL_PORT)
        env_port="${val}"
        ;;
      WINDMILL_WORKSPACE)
        env_workspace="${val}"
        ;;
      WINDMILL_TTL_MINUTES)
        env_ttl="${val}"
        ;;
      VAULT_ADDR)
        env_vault_addr="${val}"
        ;;
      VAULT_TOKEN_PROVIDER)
        env_token_provider="${val}"
        ;;
      KUBECONFIG_HOST_PATH)
        env_kubeconfig_host_path="${val}"
        ;;
      GCLOUD_CONFIG_HOST_DIR)
        env_gcloud_config_host_dir="${val}"
        ;;
      *)
        echo "ERROR: Forbidden or unsupported key '${key}' in ${env_file}; .env must contain non-secret configuration only" >&2
        exit 1
        ;;
    esac
  done < "${env_file}"
fi

windmill_image="${WINDMILL_IMAGE:-${env_windmill_image:-ghcr.io/windmill-labs/windmill:1.901.0}}"
postgres_image="${POSTGRES_IMAGE:-${env_postgres_image:-postgres:16.8-alpine}}"
port="${cli_port:-${WINDMILL_PORT:-${env_port:-8000}}}"
workspace="${cli_workspace:-${WINDMILL_WORKSPACE:-${env_workspace:-ops}}}"
ttl_minutes="${cli_ttl:-${WINDMILL_TTL_MINUTES:-${env_ttl:-60}}}"
vault_addr="${cli_vault_addr:-${VAULT_ADDR:-${env_vault_addr:-http://host.docker.internal:8200}}}"
token_provider="${cli_token_provider:-${VAULT_TOKEN_PROVIDER:-${env_token_provider:-env}}}"
kubeconfig_host_path="${KUBECONFIG_HOST_PATH:-${env_kubeconfig_host_path:-}}"
gcloud_config_host_dir="${GCLOUD_CONFIG_HOST_DIR:-${env_gcloud_config_host_dir:-}}"
state_dir="$(to_abs_path "${cli_state_dir:-${SCRIPT_DIR}/.state}")"

if [[ ! "${ttl_minutes}" =~ ^[0-9]+$ ]] || (( 10#${ttl_minutes} < 1 || 10#${ttl_minutes} > 240 )); then
  echo "ERROR: --ttl must be an integer between 1 and 240 minutes (got '${ttl_minutes}')" >&2
  exit 1
fi
ttl_minutes=$((10#${ttl_minutes}))
ttl_seconds=$((ttl_minutes * 60))

if [[ ! "${port}" =~ ^[0-9]+$ ]] || (( 10#${port} < 1024 || 10#${port} > 65535 )); then
  echo "ERROR: --port must be an unprivileged TCP port between 1024 and 65535 (got '${port}')" >&2
  exit 1
fi
port=$((10#${port}))

if [[ ! "${workspace}" =~ ^[A-Za-z0-9][A-Za-z0-9_-]{0,63}$ ]]; then
  echo "ERROR: --workspace must match ^[A-Za-z0-9][A-Za-z0-9_-]{0,63}$ (got '${workspace}')" >&2
  exit 1
fi

if [[ -z "${vault_addr}" ]]; then
  echo "ERROR: --vault-addr / VAULT_ADDR must not be empty" >&2
  exit 1
fi

case "${token_provider}" in
  env|prompt)
    ;;
  bws)
    echo "ERROR: VAULT_TOKEN_PROVIDER=bws (Bitwarden Secrets Manager) is a named seam not implemented in this PR (tracking #215)." >&2
    echo "Target contract: resolve BWS_VAULT_TOKEN_SECRET_ID via BWS_ACCESS_TOKEN and upsert Windmill secret variable f/vault/vault_token with zero flow changes." >&2
    exit 2
    ;;
  *)
    echo "ERROR: --token-provider must be one of env, prompt, or bws (got '${token_provider}')" >&2
    exit 1
    ;;
esac

compute_deadlines() {
  local mins="$1"
  if deadline_utc=$(date -u -d "+${mins} minutes" +%Y-%m-%dT%H:%M:%SZ 2>/dev/null); then
    deadline_local=$(date -d "+${mins} minutes" '+%Y-%m-%d %H:%M:%S %Z')
  elif deadline_utc=$(date -u -v+"${mins}"M +%Y-%m-%dT%H:%M:%SZ 2>/dev/null); then
    deadline_local=$(date -v+"${mins}"M '+%Y-%m-%d %H:%M:%S %Z')
  else
    deadline_utc=$(python3 -c 'import datetime,sys; print((datetime.datetime.now(datetime.timezone.utc)+datetime.timedelta(minutes=int(sys.argv[1]))).strftime("%Y-%m-%dT%H:%M:%SZ"))' "${mins}")
    deadline_local=$(python3 -c 'import datetime,sys; print((datetime.datetime.now().astimezone()+datetime.timedelta(minutes=int(sys.argv[1]))).strftime("%Y-%m-%d %H:%M:%S %Z"))' "${mins}")
  fi
}

deadline_utc=""
deadline_local=""
compute_deadlines "${ttl_minutes}"

if [[ "${validate_only}" -eq 1 ]]; then
  echo "VALIDATE_ONLY=true"
  echo "STATE_DIR=${state_dir}"
  echo "TTL_MINUTES=${ttl_minutes}"
  echo "TTL_SECONDS=${ttl_seconds}"
  echo "DEADLINE_UTC=${deadline_utc}"
  echo "DEADLINE_LOCAL=${deadline_local}"
  echo "WINDMILL_URL=http://127.0.0.1:${port}"
  echo "WINDMILL_WORKSPACE=${workspace}"
  echo "VAULT_ADDR=${vault_addr}"
  echo "VAULT_TOKEN_PROVIDER=${token_provider}"
  exit 0
fi

command -v docker >/dev/null 2>&1 || { echo "ERROR: docker is required" >&2; exit 1; }
docker compose version >/dev/null 2>&1 || { echo "ERROR: docker compose plugin is required" >&2; exit 1; }

random_hex_32() {
  if command -v openssl >/dev/null 2>&1; then
    openssl rand -hex 32
  else
    od -An -tx1 -N32 /dev/urandom | tr -d ' \n'
  fi
}

read_existing_secret() {
  local key="$1"
  local file="$2"
  local line
  if [[ -f "${file}" ]]; then
    line=$(grep -E "^${key}=" "${file}" | tail -n 1 || true)
    printf '%s' "${line#*=}"
  fi
}

mkdir -p "${state_dir}"
chmod 700 "${state_dir}"

runtime_env="${state_dir}/runtime.env"
db_password=$(read_existing_secret "WINDMILL_DB_PASSWORD" "${runtime_env}")
if [[ -z "${db_password}" ]]; then
  db_password=$(random_hex_32)
fi

superadmin_secret=$(read_existing_secret "WINDMILL_SUPERADMIN_SECRET" "${runtime_env}")
if [[ -z "${superadmin_secret}" ]]; then
  superadmin_secret=$(random_hex_32)
fi

admin_password=$(read_existing_secret "WINDMILL_ADMIN_PASSWORD" "${runtime_env}")
if [[ -z "${admin_password}" ]]; then
  admin_password=$(random_hex_32)
fi

if [[ -n "${kubeconfig_host_path}" ]]; then
  kubeconfig_host_path="$(to_abs_path "${kubeconfig_host_path}")"
  [[ -f "${kubeconfig_host_path}" ]] || { echo "ERROR: KUBECONFIG_HOST_PATH not found: ${kubeconfig_host_path}" >&2; exit 1; }
  kubeconfig_mount_source="${kubeconfig_host_path}"
elif [[ -n "${KUBECONFIG:-}" && "${KUBECONFIG}" != *:* && -f "${KUBECONFIG}" ]]; then
  kubeconfig_mount_source="$(to_abs_path "${KUBECONFIG}")"
elif [[ -f "${HOME}/.kube/config" ]]; then
  kubeconfig_mount_source="$(to_abs_path "${HOME}/.kube/config")"
else
  kubeconfig_mount_source="${state_dir}/empty-kubeconfig"
  : > "${kubeconfig_mount_source}"
  chmod 600 "${kubeconfig_mount_source}"
fi

if [[ -n "${gcloud_config_host_dir}" ]]; then
  gcloud_config_host_dir="$(to_abs_path "${gcloud_config_host_dir}")"
  [[ -d "${gcloud_config_host_dir}" ]] || { echo "ERROR: GCLOUD_CONFIG_HOST_DIR not found: ${gcloud_config_host_dir}" >&2; exit 1; }
  gcloud_mount_source="${gcloud_config_host_dir}"
elif [[ -d "${CLOUDSDK_CONFIG:-${HOME}/.config/gcloud}" ]]; then
  gcloud_mount_source="$(to_abs_path "${CLOUDSDK_CONFIG:-${HOME}/.config/gcloud}")"
else
  gcloud_mount_source="${state_dir}/empty-gcloud"
  mkdir -p "${gcloud_mount_source}"
  chmod 700 "${gcloud_mount_source}"
fi

(
  umask 077
  cat > "${runtime_env}" <<EOF
WINDMILL_IMAGE=${windmill_image}
POSTGRES_IMAGE=${postgres_image}
WINDMILL_PORT=${port}
WINDMILL_WORKSPACE=${workspace}
WINDMILL_TTL_MINUTES=${ttl_minutes}
VAULT_ADDR=${vault_addr}
WINDMILL_DB_PASSWORD=${db_password}
WINDMILL_SUPERADMIN_SECRET=${superadmin_secret}
WINDMILL_ADMIN_PASSWORD=${admin_password}
KUBECONFIG_MOUNT_SOURCE=${kubeconfig_mount_source}
GCLOUD_CONFIG_MOUNT_SOURCE=${gcloud_mount_source}
EOF
)

cancel_prior_timers() {
  if command -v systemctl >/dev/null 2>&1 && systemctl --user show-environment >/dev/null 2>&1; then
    systemctl --user stop nacfson-windmill-ttl.timer nacfson-windmill-ttl.service >/dev/null 2>&1 || true
    systemctl --user reset-failed nacfson-windmill-ttl.timer nacfson-windmill-ttl.service >/dev/null 2>&1 || true
  fi
  if [[ -f "${state_dir}/watchdog.pid" ]]; then
    local old_pid
    old_pid=$(cat "${state_dir}/watchdog.pid" 2>/dev/null || true)
    if [[ "${old_pid}" =~ ^[0-9]+$ ]] && kill -0 "${old_pid}" 2>/dev/null; then
      kill "${old_pid}" 2>/dev/null || true
    fi
    rm -f "${state_dir}/watchdog.pid"
  fi
}

cancel_prior_timers

up_complete=0
on_startup_abort() {
  local rc=$?
  trap - ERR INT TERM
  if [[ "${up_complete}" -eq 0 ]]; then
    echo "ERROR: Windmill startup failed or interrupted; tearing down partial stack..." >&2
    "${SCRIPT_DIR}/down.sh" --reason startup-failed --state-dir "${state_dir}" >&2 || true
  fi
  exit "${rc}"
}
trap on_startup_abort ERR INT TERM

docker compose \
  --project-name nacfson-windmill \
  -f "${SCRIPT_DIR}/compose.yaml" \
  --env-file "${runtime_env}" \
  up -d --build --wait

docker compose \
  --project-name nacfson-windmill \
  -f "${SCRIPT_DIR}/compose.yaml" \
  --env-file "${runtime_env}" \
  --profile sync \
  run --rm windmill_sync

token_status="not loaded (run ${SCRIPT_DIR}/load-vault-token.sh --provider prompt)"
if [[ "${token_provider}" == "env" && -n "${VAULT_TOKEN:-}" ]]; then
  "${SCRIPT_DIR}/load-vault-token.sh" \
    --provider env \
    --vault-addr "${vault_addr}" \
    --port "${port}" \
    --workspace "${workspace}" \
    --state-dir "${state_dir}"
  token_status="loaded into f/vault/vault_token (provider=env)"
elif [[ "${token_provider}" == "prompt" ]]; then
  "${SCRIPT_DIR}/load-vault-token.sh" \
    --provider prompt \
    --vault-addr "${vault_addr}" \
    --port "${port}" \
    --workspace "${workspace}" \
    --state-dir "${state_dir}"
  token_status="loaded into f/vault/vault_token (provider=prompt)"
fi

compute_deadlines "${ttl_minutes}"

if command -v systemd-run >/dev/null 2>&1 && command -v systemctl >/dev/null 2>&1 && systemctl --user show-environment >/dev/null 2>&1; then
  systemd-run \
    --user \
    --unit=nacfson-windmill-ttl \
    --on-active="${ttl_seconds}s" \
    --timer-property=AccuracySec=1s \
    --description="Ephemeral Windmill ops stack TTL teardown" \
    -- "${SCRIPT_DIR}/down.sh" --reason ttl-expired --state-dir "${state_dir}" >/dev/null
  teardown_mechanism="systemd-user-timer (nacfson-windmill-ttl.timer)"
else
  # shellcheck disable=SC2016
  nohup bash -c 'sleep "$1" && exec "$2" --reason ttl-expired --state-dir "$3"' _ \
    "${ttl_seconds}" "${SCRIPT_DIR}/down.sh" "${state_dir}" >/dev/null 2>&1 < /dev/null &
  watchdog_pid=$!
  printf '%s\n' "${watchdog_pid}" > "${state_dir}/watchdog.pid"
  teardown_mechanism="detached-watchdog (pid=${watchdog_pid})"
fi

up_complete=1
trap - ERR INT TERM

echo "WINDMILL_URL=http://127.0.0.1:${port}"
echo "WINDMILL_WORKSPACE=${workspace}"
echo "WINDMILL_LOGIN_EMAIL=admin@windmill.dev"
echo "WINDMILL_ADMIN_PASSWORD_FILE=${runtime_env}"
echo "VAULT_ADDR=${vault_addr}"
echo "VAULT_TOKEN_STATUS=${token_status}"
echo "TTL_MINUTES=${ttl_minutes}"
echo "DEADLINE_UTC=${deadline_utc}"
echo "DEADLINE_LOCAL=${deadline_local}"
echo "TEARDOWN_TIMER=${teardown_mechanism}"
echo "SYNCED_FLOWS=f/vault/vault_tf_plan,f/vault/vault_tf_apply"
