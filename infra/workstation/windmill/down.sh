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

reason="manual"
cli_state_dir=""
cli_state_dir_set=0

usage() {
  cat <<'EOF'
Usage: down.sh [OPTIONS]

Tears down the ephemeral local Windmill ops stack, deletes its named Docker
volumes (Postgres DB and saved plans), cancels active TTL timers, and removes
local runtime state only after compose teardown succeeds.

Options:
  --reason <text>     Teardown reason tag (default: manual)
  --state-dir <dir>   Override stack state directory (default: ${XDG_RUNTIME_DIR}/nacfson-windmill or /tmp/nacfson-windmill-<uid>)
  -h, --help          Show this help message
EOF
}

while [[ $# -gt 0 ]]; do
  case "$1" in
    --reason)
      [[ $# -ge 2 ]] || { echo "ERROR: --reason requires a value" >&2; exit 1; }
      reason="$2"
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
if [[ -e "${state_dir}" && ( ! -d "${state_dir}" || -L "${state_dir}" || ! -O "${state_dir}" ) ]]; then
  echo "ERROR: Refusing untrusted state_dir: ${state_dir}" >&2
  exit 1
fi

if ! command -v docker >/dev/null 2>&1; then
  echo "ERROR: docker not found in PATH; refusing to delete ${state_dir}" >&2
  exit 1
fi

runtime_env="${state_dir}/runtime.env"
if [[ -L "${runtime_env}" || ( -e "${runtime_env}" && ! -O "${runtime_env}" ) ]]; then
  echo "ERROR: Refusing untrusted runtime.env: ${runtime_env}" >&2
  exit 1
fi
compose_rc=0
if [[ -f "${runtime_env}" ]]; then
  docker compose \
    --project-name nacfson-windmill \
    -f "${SCRIPT_DIR}/compose.yaml" \
    --env-file "${runtime_env}" \
    down -v --remove-orphans || compose_rc=$?
else
  WINDMILL_DB_PASSWORD=ephemeral \
  WINDMILL_SUPERADMIN_SECRET="" \
  WINDMILL_ADMIN_PASSWORD="" \
  docker compose \
    --project-name nacfson-windmill \
    -f "${SCRIPT_DIR}/compose.yaml" \
    down -v --remove-orphans || compose_rc=$?
fi

if [[ "${compose_rc}" -ne 0 ]]; then
  echo "ERROR: docker compose down failed (exit ${compose_rc}); preserving ${state_dir}" >&2
  exit "${compose_rc}"
fi

if command -v systemctl >/dev/null 2>&1 && systemctl --user show-environment >/dev/null 2>&1; then
  systemctl --user stop nacfson-windmill-ttl.timer >/dev/null 2>&1 || true
  if [[ "${reason}" != "ttl-expired" ]]; then
    systemctl --user stop nacfson-windmill-ttl.service >/dev/null 2>&1 || true
  fi
  systemctl --user reset-failed nacfson-windmill-ttl.timer nacfson-windmill-ttl.service >/dev/null 2>&1 || true
fi

if [[ -f "${state_dir}/watchdog.pid" && ! -L "${state_dir}/watchdog.pid" && -O "${state_dir}/watchdog.pid" ]]; then
  old_pid=$(cat "${state_dir}/watchdog.pid" 2>/dev/null || true)
  if [[ "${old_pid}" =~ ^[0-9]+$ ]] && [[ "${old_pid}" != "$$" ]] && kill -0 "${old_pid}" 2>/dev/null; then
    kill "${old_pid}" 2>/dev/null || true
  fi
fi

if [[ -d "${state_dir}" && ! -L "${state_dir}" ]]; then
  rm -f "${state_dir}/runtime.env" "${state_dir}/watchdog.pid" "${state_dir}/empty-kubeconfig"
  if [[ -L "${state_dir}/empty-gcloud" ]]; then
    rm -f "${state_dir}/empty-gcloud"
  else
    rm -rf "${state_dir}/empty-gcloud"
  fi
  rmdir "${state_dir}" 2>/dev/null || true
fi

echo "Windmill ephemeral ops stack torn down (reason=${reason})."
