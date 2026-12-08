#!/usr/bin/env bash

set -euo pipefail

SCRIPT_DIR="$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd)"

default_state_dir() {
  if [[ -n "${XDG_RUNTIME_DIR:-}" ]]; then
    printf '%s/nacfson-windmill' "${XDG_RUNTIME_DIR%/}"
  else
    printf '/tmp/nacfson-windmill-%s' "$(id -u)"
  fi
}

target="terraform"
provider="${VAULT_TOKEN_PROVIDER:-env}"
vault_addr=""
port=""
workspace=""
cli_state_dir=""
cli_state_dir_set=0

usage() {
  cat <<'EOF'
Usage: load-vault-token.sh [OPTIONS]

Loads an ephemeral OpenBao token into the running ephemeral Windmill stack
(f/vault/vault_token or f/vault/vault_notify_token) and optionally updates
f/vault/vault_addr.

Options:
  --target <terraform|notify>  Target OpenBao token slot (default: terraform)
  --provider <env|prompt|bws>  Token source (default: env or VAULT_TOKEN_PROVIDER)
  --vault-addr <url>           Also update Windmill variable f/vault/vault_addr
  --port <port>                Override Windmill loopback port from runtime.env
  --workspace <name>           Override Windmill workspace from runtime.env
  --state-dir <dir>            Override stack state directory (default: ${XDG_RUNTIME_DIR}/nacfson-windmill or /tmp/nacfson-windmill-<uid>)
  -h, --help                   Show this help message
EOF
}

while [[ $# -gt 0 ]]; do
  case "$1" in
    --target)
      [[ $# -ge 2 ]] || { echo "ERROR: --target requires a value" >&2; exit 1; }
      target="$2"
      shift 2
      ;;
    --provider)
      [[ $# -ge 2 ]] || { echo "ERROR: --provider requires a value" >&2; exit 1; }
      provider="$2"
      shift 2
      ;;
    --vault-addr)
      [[ $# -ge 2 ]] || { echo "ERROR: --vault-addr requires a value" >&2; exit 1; }
      vault_addr="$2"
      shift 2
      ;;
    --port)
      [[ $# -ge 2 ]] || { echo "ERROR: --port requires a value" >&2; exit 1; }
      port="$2"
      shift 2
      ;;
    --workspace)
      [[ $# -ge 2 ]] || { echo "ERROR: --workspace requires a value" >&2; exit 1; }
      workspace="$2"
      shift 2
      ;;
    --state-dir)
      [[ $# -ge 2 && -n "$2" ]] || { echo "ERROR: --state-dir requires a non-empty value" >&2; exit 1; }
      cli_state_dir="$2"
      cli_state_dir_set=1
      shift 2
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

case "${target}" in
  terraform)
    token_env_name="VAULT_TOKEN"
    var_path="f/vault/vault_token"
    var_desc="Ephemeral OpenBao vault-terraform token"
    prompt_label="Enter OpenBao VAULT_TOKEN (input hidden): "
    ;;
  notify)
    token_env_name="VAULT_NOTIFY_TOKEN"
    var_path="f/vault/vault_notify_token"
    var_desc="Ephemeral OpenBao windmill-notify token"
    prompt_label="Enter OpenBao VAULT_NOTIFY_TOKEN (input hidden): "
    ;;
  *)
    echo "ERROR: Unsupported target '${target}' (expected terraform or notify)" >&2
    exit 1
    ;;
esac

token=""

cleanup() {
  unset token VAULT_TOKEN VAULT_NOTIFY_TOKEN
}
trap cleanup EXIT

resolve_vault_token() {
  local env_val
  case "${provider}" in
    env)
      env_val="${!token_env_name:-}"
      if [[ -z "${env_val}" ]]; then
        echo "ERROR: ${token_env_name} is unset or empty; export ${token_env_name} or pass --provider prompt" >&2
        return 1
      fi
      token="${env_val}"
      ;;
    prompt)
      if [[ -t 0 ]]; then
        printf '%s' "${prompt_label}" >&2
        IFS= read -r -s token || true
        printf '\n' >&2
      else
        IFS= read -r token || true
      fi
      if [[ -z "${token}" ]]; then
        echo "ERROR: Empty ${token_env_name} received from prompt" >&2
        return 1
      fi
      ;;
    bws)
      echo "ERROR: VAULT_TOKEN_PROVIDER=bws (Bitwarden Secrets Manager) is a named seam not implemented in this PR (tracking #215)." >&2
      echo "Target contract: resolve BWS_VAULT_TOKEN_SECRET_ID via BWS_ACCESS_TOKEN and upsert Windmill secret variable f/vault/vault_token with zero flow changes." >&2
      echo "Use --provider env or --provider prompt until bws integration lands." >&2
      return 2
      ;;
    *)
      echo "ERROR: Unsupported token provider '${provider}' (expected env, prompt, or bws)" >&2
      return 1
      ;;
  esac
}

read_runtime_var() {
  local key="$1"
  local file="$2"
  local line
  line=$(grep -E "^${key}=" "${file}" | tail -n 1 || true)
  printf '%s' "${line#*=}"
}

upsert_windmill_var() {
  local base="$1"
  local ws="$2"
  local auth_secret="$3"
  local var_path="$4"
  local var_val="$5"
  local is_secret="$6"
  local desc="$7"
  local exists

  exists=$(curl -fsS -K <(printf 'header = "Authorization: Bearer %s"\n' "${auth_secret}") \
    "${base}/api/w/${ws}/variables/exists/${var_path}")

  if [[ "${exists}" == "true" ]]; then
    WM_VAR_VALUE="${var_val}" jq -n \
      --argjson is_secret "${is_secret}" \
      --arg description "${desc}" \
      '{value: env.WM_VAR_VALUE, is_secret: $is_secret, description: $description}' | \
      curl -fsS -K <(printf 'header = "Authorization: Bearer %s"\n' "${auth_secret}") \
        -H "Content-Type: application/json" \
        -X POST \
        --data-binary @- \
        "${base}/api/w/${ws}/variables/update/${var_path}" >/dev/null
  else
    WM_VAR_VALUE="${var_val}" jq -n \
      --arg path "${var_path}" \
      --argjson is_secret "${is_secret}" \
      --arg description "${desc}" \
      '{path: $path, value: env.WM_VAR_VALUE, is_secret: $is_secret, description: $description}' | \
      curl -fsS -K <(printf 'header = "Authorization: Bearer %s"\n' "${auth_secret}") \
        -H "Content-Type: application/json" \
        -X POST \
        --data-binary @- \
        "${base}/api/w/${ws}/variables/create" >/dev/null
  fi
}

resolve_vault_token

normalize_abs_path() {
  local raw="$1"
  local IFS='/'
  local -a parts stack=()
  local part
  read -r -a parts <<< "${raw}"
  for part in "${parts[@]}"; do
    if [[ -z "${part}" || "${part}" == "." ]]; then
      continue
    elif [[ "${part}" == ".." ]]; then
      if (( ${#stack[@]} > 0 )); then
        unset "stack[$((${#stack[@]} - 1))]"
      fi
    else
      stack+=("${part}")
    fi
  done
  if (( ${#stack[@]} == 0 )); then
    printf '/'
  else
    printf '/%s' "${stack[*]}"
  fi
}

to_abs_path() {
  local p="$1"
  local parent
  local base
  local resolved
  [[ -n "${p}" ]] || return 1
  if [[ -d "${p}" ]]; then
    resolved="$(cd -- "${p}" && pwd -P)"
    normalize_abs_path "${resolved}"
    return 0
  fi
  parent="$(dirname -- "${p}")"
  base="$(basename -- "${p}")"
  if [[ -d "${parent}" ]]; then
    parent="$(cd -- "${parent}" && pwd -P)"
    normalize_abs_path "${parent%/}/${base}"
  elif [[ "${p}" == /* ]]; then
    normalize_abs_path "${p}"
  else
    normalize_abs_path "${PWD%/}/${p}"
  fi
}

if [[ "${cli_state_dir_set}" -eq 1 ]]; then
  raw_state_dir="${cli_state_dir}"
else
  if [[ "${WINDMILL_STATE_DIR+set}" == "set" && -z "${WINDMILL_STATE_DIR}" ]]; then
    echo "ERROR: WINDMILL_STATE_DIR must not be empty" >&2
    exit 1
  fi
  raw_state_dir="${WINDMILL_STATE_DIR:-$(default_state_dir)}"
fi

if [[ -z "${raw_state_dir}" ]]; then
  echo "ERROR: state_dir must not be empty" >&2
  exit 1
fi
if [[ "${raw_state_dir}" == /* ]]; then
  lexical_state_dir="$(normalize_abs_path "${raw_state_dir}")"
else
  lexical_state_dir="$(normalize_abs_path "${PWD%/}/${raw_state_dir}")"
fi
if [[ -L "${lexical_state_dir}" ]]; then
  echo "ERROR: Refusing symlinked state_dir '${raw_state_dir}'" >&2
  exit 1
fi

state_dir="$(to_abs_path "${lexical_state_dir}")"
repo_root="$(to_abs_path "${SCRIPT_DIR}/../../..")"
script_dir_abs="$(to_abs_path "${SCRIPT_DIR}")"
tmp_abs="$(to_abs_path "/tmp")"
var_tmp_abs="$(to_abs_path "/var/tmp")"
home_abs=""
if [[ -n "${HOME:-}" ]]; then
  home_abs="$(to_abs_path "${HOME}")"
fi
xdg_abs=""
if [[ -n "${XDG_RUNTIME_DIR:-}" ]]; then
  xdg_abs="$(to_abs_path "${XDG_RUNTIME_DIR}")"
fi

if [[ -z "${state_dir}" || "${state_dir}" == "/" || "${state_dir}" == "/tmp" || "${state_dir}" == "/var/tmp" || "${state_dir}" == "${tmp_abs}" || "${state_dir}" == "${var_tmp_abs}" || "${state_dir}" == "${script_dir_abs}" || "${state_dir}" == "${repo_root}" ]] || [[ -n "${home_abs}" && "${state_dir}" == "${home_abs}" ]] || [[ -n "${xdg_abs}" && "${state_dir}" == "${xdg_abs}" ]]; then
  echo "ERROR: Invalid state_dir '${state_dir}'" >&2
  exit 1
fi
if [[ -L "${state_dir}" ]]; then
  echo "ERROR: Refusing symlinked state_dir '${state_dir}'" >&2
  exit 1
fi
runtime_env="${state_dir}/runtime.env"
if [[ ! -d "${state_dir}" ]]; then
  echo "ERROR: Stack state not found at ${runtime_env}; run ${SCRIPT_DIR}/up.sh first" >&2
  exit 1
fi
if [[ -L "${state_dir}" || ! -O "${state_dir}" ]]; then
  echo "ERROR: Refusing untrusted state_dir: ${state_dir}" >&2
  exit 1
fi
if [[ -L "${runtime_env}" ]]; then
  echo "ERROR: Refusing symlinked runtime.env: ${runtime_env}" >&2
  exit 1
fi
if [[ ! -f "${runtime_env}" || ! -O "${runtime_env}" ]]; then
  echo "ERROR: Stack state not found or untrusted at ${runtime_env}; run ${SCRIPT_DIR}/up.sh first" >&2
  exit 1
fi

superadmin_secret=$(read_runtime_var "WINDMILL_SUPERADMIN_SECRET" "${runtime_env}")
if [[ -z "${superadmin_secret}" ]]; then
  echo "ERROR: WINDMILL_SUPERADMIN_SECRET missing from ${runtime_env}" >&2
  exit 1
fi

case "${superadmin_secret}" in
  *\"*|*$'\n'*|*$'\r'*)
    echo "ERROR: WINDMILL_SUPERADMIN_SECRET contains invalid control characters" >&2
    exit 1
    ;;
esac

if [[ -z "${port}" ]]; then
  port=$(read_runtime_var "WINDMILL_PORT" "${runtime_env}")
fi
if [[ -z "${workspace}" ]]; then
  workspace=$(read_runtime_var "WINDMILL_WORKSPACE" "${runtime_env}")
fi
port="${port:-8000}"
workspace="${workspace:-ops}"
base_url="http://127.0.0.1:${port}"

upsert_windmill_var \
  "${base_url}" \
  "${workspace}" \
  "${superadmin_secret}" \
  "${var_path}" \
  "${token}" \
  "true" \
  "${var_desc}"

if [[ -n "${vault_addr}" ]]; then
  upsert_windmill_var \
    "${base_url}" \
    "${workspace}" \
    "${superadmin_secret}" \
    "f/vault/vault_addr" \
    "${vault_addr}" \
    "false" \
    "OpenBao VAULT_ADDR reachable from Windmill worker"
fi

echo "Loaded ${var_path} into workspace '${workspace}' via provider '${provider}'."
