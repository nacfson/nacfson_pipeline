#!/usr/bin/env bash

set -euo pipefail

SCRIPT_DIR="$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd)"

reason="manual"
state_dir="${SCRIPT_DIR}/.state"

usage() {
  cat <<'EOF'
Usage: down.sh [OPTIONS]

Idempotently tears down the ephemeral local Windmill ops stack, deletes its
named Docker volumes (Postgres DB and saved plans), cancels active TTL timers,
and removes local runtime state.

Options:
  --reason <text>     Teardown reason tag (default: manual)
  --state-dir <dir>   Override stack state directory (default: .state)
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
      [[ $# -ge 2 ]] || { echo "ERROR: --state-dir requires a value" >&2; exit 1; }
      state_dir="$2"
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

state_dir="$(to_abs_path "${state_dir}")"

if command -v systemctl >/dev/null 2>&1 && systemctl --user show-environment >/dev/null 2>&1; then
  systemctl --user stop nacfson-windmill-ttl.timer >/dev/null 2>&1 || true
  if [[ "${reason}" != "ttl-expired" ]]; then
    systemctl --user stop nacfson-windmill-ttl.service >/dev/null 2>&1 || true
  fi
  systemctl --user reset-failed nacfson-windmill-ttl.timer nacfson-windmill-ttl.service >/dev/null 2>&1 || true
fi

if [[ -f "${state_dir}/watchdog.pid" ]]; then
  old_pid=$(cat "${state_dir}/watchdog.pid" 2>/dev/null || true)
  if [[ "${old_pid}" =~ ^[0-9]+$ ]] && [[ "${old_pid}" != "$$" ]] && kill -0 "${old_pid}" 2>/dev/null; then
    kill "${old_pid}" 2>/dev/null || true
  fi
fi

runtime_env="${state_dir}/runtime.env"
if command -v docker >/dev/null 2>&1 && docker compose version >/dev/null 2>&1; then
  if [[ -f "${runtime_env}" ]]; then
    docker compose \
      --project-name nacfson-windmill \
      -f "${SCRIPT_DIR}/compose.yaml" \
      --env-file "${runtime_env}" \
      down -v --remove-orphans
  else
    WINDMILL_DB_PASSWORD=ephemeral \
    WINDMILL_SUPERADMIN_SECRET="" \
    WINDMILL_ADMIN_PASSWORD="" \
    docker compose \
      --project-name nacfson-windmill \
      -f "${SCRIPT_DIR}/compose.yaml" \
      down -v --remove-orphans
  fi
fi

rm -rf "${state_dir}"

echo "Windmill ephemeral ops stack torn down (reason=${reason})."
