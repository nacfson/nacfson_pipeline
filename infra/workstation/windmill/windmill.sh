#!/usr/bin/env bash
set -Eeuo pipefail
SCRIPT_DIR="$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd -P)"
usage="Usage: windmill.sh <up|down> [--ttl 1-240] [--port 1024-65535] [--vault-addr url] [--state-dir dir] [--reason text]"
cmd="${1:-}"; shift || true
case "${cmd}" in up|down) ;; -h|--help) echo "${usage}"; exit 0 ;; *) echo "${usage}" >&2; exit 1 ;; esac
ttl="${WINDMILL_TTL_MINUTES:-60}"; port="${WINDMILL_PORT:-8000}"; vault_addr="${VAULT_ADDR:-http://host.docker.internal:8200}"; workspace="${WINDMILL_WORKSPACE:-ops}"; reason="manual"
state_dir="${WINDMILL_STATE_DIR-${XDG_RUNTIME_DIR:-/tmp}/nacfson-windmill-$(id -u)}"; windmill_image="${WINDMILL_IMAGE:-ghcr.io/windmill-labs/windmill:1.901.0}"; postgres_image="${POSTGRES_IMAGE:-postgres:16.8-alpine}"
while [[ $# -gt 0 ]]; do case "$1" in
  --ttl) [[ $# -ge 2 ]] || { echo "ERROR: --ttl requires a value" >&2; exit 1; }; ttl="$2"; shift 2 ;; --port) [[ $# -ge 2 ]] || { echo "ERROR: --port requires a value" >&2; exit 1; }; port="$2"; shift 2 ;;
  --vault-addr) [[ $# -ge 2 ]] || { echo "ERROR: --vault-addr requires a value" >&2; exit 1; }; vault_addr="$2"; shift 2 ;; --state-dir) [[ $# -ge 2 ]] || { echo "ERROR: --state-dir requires a value" >&2; exit 1; }; state_dir="$2"; shift 2 ;;
  --reason) [[ $# -ge 2 ]] || { echo "ERROR: --reason requires a value" >&2; exit 1; }; reason="$2"; shift 2 ;; -h|--help) echo "${usage}"; exit 0 ;;
  *) echo "ERROR: Unknown option '$1'" >&2; echo "${usage}" >&2; exit 1 ;;
esac; done
if ! { [[ -n "${state_dir}" ]] && state_lex="$(realpath -s -m "${state_dir}")" && [[ ! -L "${state_lex}" ]]; }; then echo "ERROR: Invalid or symlinked state_dir '${state_dir}'" >&2; exit 1; fi
state_dir="$(realpath -m "${state_lex}")"
for bad in / /tmp /var/tmp "$(realpath -m /tmp)" "$(realpath -m /var/tmp)" "${SCRIPT_DIR}" "$(realpath -m "${SCRIPT_DIR}/../../..")" "${HOME:+$(realpath -m "${HOME}")}" "${XDG_RUNTIME_DIR:+$(realpath -m "${XDG_RUNTIME_DIR}")}"; do [[ -n "${bad}" && "${state_dir}" == "${bad}" ]] && { echo "ERROR: Invalid state_dir '${state_dir}'" >&2; exit 1; }; done
repo_root="$(realpath -m "${SCRIPT_DIR}/../../..")"; git_root="$(git -C "${SCRIPT_DIR}" rev-parse --show-toplevel 2>/dev/null || true)"; if [[ -n "${git_root}" ]]; then git_root="$(realpath -m "${git_root}")"; fi
for root in "${repo_root}" "${git_root}"; do [[ -n "${root}" && "${root}" != "/" && "${state_dir}/" == "${root}/"* ]] && { echo "ERROR: Invalid state_dir '${state_dir}' (must be outside the repository)" >&2; exit 1; }; done
if [[ -e "${state_dir}" && ( ! -d "${state_dir}" || -L "${state_dir}" || ! -O "${state_dir}" ) ]]; then echo "ERROR: Refusing untrusted state_dir: ${state_dir}" >&2; exit 1; fi
runtime_env="${state_dir}/runtime.env"
if [[ -L "${runtime_env}" || ( -e "${runtime_env}" && ( ! -f "${runtime_env}" || ! -O "${runtime_env}" ) ) ]]; then echo "ERROR: Refusing untrusted runtime.env: ${runtime_env}" >&2; exit 1; fi
if ! command -v docker >/dev/null 2>&1 || ! docker compose version >/dev/null 2>&1; then echo "ERROR: docker compose plugin is required; see README" >&2; exit 1; fi
if [[ "${cmd}" == "up" ]]; then for t in jq curl; do command -v "${t}" >/dev/null 2>&1 || { echo "ERROR: ${t} is required; see README" >&2; exit 1; }; done; fi
compose() { local -a e=(); if [[ -f "${runtime_env}" ]]; then e=(--env-file "${runtime_env}"); fi; docker compose --project-name nacfson-windmill -f "${SCRIPT_DIR}/compose.yaml" "${e[@]}" "$@"; }
if [[ "${cmd}" == "down" ]]; then
  rc=0; WINDMILL_DB_PASSWORD="${WINDMILL_DB_PASSWORD:-ephemeral}" WINDMILL_SUPERADMIN_SECRET="" WINDMILL_ADMIN_PASSWORD="" compose down -v --remove-orphans || rc=$?; if [[ "${rc}" -ne 0 ]]; then echo "ERROR: docker compose down failed (exit ${rc}); preserving ${state_dir}" >&2; exit "${rc}"; fi
  if command -v systemctl >/dev/null 2>&1 && systemctl --user show-environment >/dev/null 2>&1; then systemctl --user stop nacfson-windmill-ttl.timer >/dev/null 2>&1 || true; if [[ "${reason}" != "ttl-expired" ]]; then systemctl --user stop nacfson-windmill-ttl.service >/dev/null 2>&1 || true; fi; systemctl --user reset-failed nacfson-windmill-ttl.timer nacfson-windmill-ttl.service >/dev/null 2>&1 || true; fi
  if [[ -f "${state_dir}/watchdog.pid" && ! -L "${state_dir}/watchdog.pid" && -O "${state_dir}/watchdog.pid" ]]; then
    old_pid=$(cat "${state_dir}/watchdog.pid" 2>/dev/null || true)
    if [[ "${old_pid}" =~ ^[0-9]+$ && "${old_pid}" != "$$" ]] && (( 10#${old_pid} > 1 )) && kill -0 "${old_pid}" 2>/dev/null; then
      wd_cmd="$(if [[ -r "/proc/${old_pid}/cmdline" ]]; then tr '\0' ' ' < "/proc/${old_pid}/cmdline" 2>/dev/null; else ps -ww -o args= -p "${old_pid}" 2>/dev/null; fi || true)"
      if [[ "${wd_cmd% }" == *" nacfson-windmill-watchdog "* && "${wd_cmd% }" == *" ${SCRIPT_DIR}/windmill.sh ${state_dir}" ]]; then kill "${old_pid}" 2>/dev/null || true; fi
    fi
  fi
  if [[ -d "${state_dir}" && ! -L "${state_dir}" ]]; then rm -f "${state_dir}/runtime.env" "${state_dir}/watchdog.pid" "${state_dir}/empty-kubeconfig"; if [[ -L "${state_dir}/empty-gcloud" ]]; then rm -f "${state_dir}/empty-gcloud"; else rm -rf "${state_dir}/empty-gcloud"; fi; rmdir "${state_dir}" 2>/dev/null || true; fi
  echo "Windmill ephemeral ops stack torn down (reason=${reason})."; exit 0
fi
if [[ ! "${ttl}" =~ ^[0-9]+$ ]] || (( 10#${ttl} < 1 || 10#${ttl} > 240 )); then echo "ERROR: --ttl must be 1..240" >&2; exit 1; fi; ttl=$((10#${ttl}))
if [[ ! "${port}" =~ ^[0-9]+$ ]] || (( 10#${port} < 1024 || 10#${port} > 65535 )); then echo "ERROR: --port must be 1024..65535" >&2; exit 1; fi; port=$((10#${port}))
[[ "${workspace}" =~ ^[A-Za-z0-9][A-Za-z0-9_-]{0,63}$ && -n "${vault_addr}" ]] || { echo "ERROR: Invalid workspace or VAULT_ADDR" >&2; exit 1; }
[[ -z "${KUBECONFIG_HOST_PATH:-}" || -f "${KUBECONFIG_HOST_PATH}" ]] || { echo "ERROR: KUBECONFIG_HOST_PATH not found" >&2; exit 1; }
[[ -z "${GCLOUD_CONFIG_HOST_DIR:-}" || -d "${GCLOUD_CONFIG_HOST_DIR}" ]] || { echo "ERROR: GCLOUD_CONFIG_HOST_DIR not found" >&2; exit 1; }
vault_token="${VAULT_TOKEN:-}"; unset VAULT_TOKEN WINDMILL_IMAGE POSTGRES_IMAGE WINDMILL_PORT WINDMILL_WORKSPACE WINDMILL_TTL_MINUTES VAULT_ADDR WINDMILL_DB_PASSWORD WINDMILL_SUPERADMIN_SECRET WINDMILL_ADMIN_PASSWORD KUBECONFIG_MOUNT_SOURCE GCLOUD_CONFIG_MOUNT_SOURCE
"${SCRIPT_DIR}/windmill.sh" down --reason clean-start --state-dir "${state_dir}" >/dev/null; (umask 077 && mkdir -p "${state_dir}"); chmod 700 "${state_dir}"
if [[ -n "${KUBECONFIG_HOST_PATH:-}" ]]; then kube_src="$(realpath "${KUBECONFIG_HOST_PATH}")"
elif [[ -n "${KUBECONFIG:-}" && "${KUBECONFIG}" != *:* && -f "${KUBECONFIG}" ]]; then kube_src="$(realpath "${KUBECONFIG}")"
elif [[ -n "${HOME:-}" && -f "${HOME}/.kube/config" ]]; then kube_src="$(realpath "${HOME}/.kube/config")"
else kube_src="${state_dir}/empty-kubeconfig"; [[ ! -L "${kube_src}" ]] || exit 1; (umask 077 && : > "${kube_src}"); chmod 600 "${kube_src}"; fi
if [[ -n "${GCLOUD_CONFIG_HOST_DIR:-}" ]]; then gcloud_src="$(realpath "${GCLOUD_CONFIG_HOST_DIR}")"
elif [[ -n "${CLOUDSDK_CONFIG:-}${HOME:-}" && -d "${CLOUDSDK_CONFIG:-${HOME:-}/.config/gcloud}" ]]; then gcloud_src="$(realpath "${CLOUDSDK_CONFIG:-${HOME:-}/.config/gcloud}")"
else gcloud_src="${state_dir}/empty-gcloud"; [[ ! -L "${gcloud_src}" ]] || exit 1; (umask 077 && mkdir -p "${gcloud_src}"); [[ -d "${gcloud_src}" && ! -L "${gcloud_src}" && -O "${gcloud_src}" ]] || exit 1; chmod 700 "${gcloud_src}"; fi
rand_hex() { openssl rand -hex 32 2>/dev/null || od -An -tx1 -N32 /dev/urandom | tr -d ' \n'; }
db_password="$(rand_hex)"; superadmin_secret="$(rand_hex)"; admin_password="$(rand_hex)"
(umask 077 && printf 'WINDMILL_IMAGE=%s\nPOSTGRES_IMAGE=%s\nWINDMILL_PORT=%s\nWINDMILL_WORKSPACE=%s\nWINDMILL_TTL_MINUTES=%s\nVAULT_ADDR=%s\nWINDMILL_DB_PASSWORD=%s\nWINDMILL_SUPERADMIN_SECRET=%s\nWINDMILL_ADMIN_PASSWORD=%s\nKUBECONFIG_MOUNT_SOURCE=%s\nGCLOUD_CONFIG_MOUNT_SOURCE=%s\n' "${windmill_image}" "${postgres_image}" "${port}" "${workspace}" "${ttl}" "${vault_addr}" "${db_password}" "${superadmin_secret}" "${admin_password}" "${kube_src}" "${gcloud_src}" > "${runtime_env}"); chmod 600 "${runtime_env}"
cleanup_on_err() { local rc=$?; trap - ERR INT TERM; if [[ "${rc}" -eq 0 ]]; then rc=1; fi; unset vault_token; echo "ERROR: Windmill startup failed; tearing down partial stack." >&2; "${SCRIPT_DIR}/windmill.sh" down --reason startup-failed --state-dir "${state_dir}" >&2 || true; exit "${rc}"; }
trap cleanup_on_err ERR INT TERM
compose up -d --build --wait
base="http://127.0.0.1:${port}"
ready=0; for _ in $(seq 1 30); do if curl -fsS "${base}/api/version" >/dev/null 2>&1; then ready=1; break; fi; sleep 1; done; [[ "${ready}" -eq 1 ]]
api() { local out rc=0; out="$(curl -sS --fail-with-body -K <(printf 'header = "Authorization: Bearer %s"\n' "${superadmin_secret}") -H 'Content-Type: application/json' "$@")" || rc=$?; if [[ "${rc}" -ne 0 ]]; then printf 'ERROR: Windmill API %s failed (exit %s)%s\n' "${!#}" "${rc}" "${out:+: ${out}}" >&2; return "${rc}"; fi; printf '%s' "${out}"; }
jq -cn --arg i "${workspace}" '{id:$i,name:$i}' | api -X POST --data-binary @- "${base}/api/workspaces/create" >/dev/null
jq -cn --arg w "${workspace}" '{workspace_id:$w,email:"admin@windmill.dev",is_admin:true,operator:false,role:"developer"}' | api -X POST --data-binary @- "${base}/api/w/${workspace}/workspaces/add_user" >/dev/null || true
WM_P="${admin_password}" jq -cn '{password:env.WM_P}' | api -X POST --data-binary @- "${base}/api/users/set_password_of/admin%40windmill.dev" >/dev/null
compose --profile sync run --rm --no-deps -T windmill_sync
set_var() { WM_V="$3" jq -cn --arg p "$1" --argjson s "$2" '{path:$p,value:env.WM_V,is_secret:$s,description:""}' | api -X POST --data-binary @- "${base}/api/w/${workspace}/variables/create" >/dev/null; }
set_var "f/vault/vault_addr" false "${vault_addr}"
if [[ -n "${vault_token}" ]]; then set_var "f/vault/vault_token" true "${vault_token}"; fi; unset vault_token
if command -v systemd-run >/dev/null 2>&1 && command -v systemctl >/dev/null 2>&1 && systemctl --user show-environment >/dev/null 2>&1; then
  sd_env=(--setenv="PATH=${PATH}"); for v in DOCKER_HOST DOCKER_CONFIG DOCKER_CONTEXT XDG_RUNTIME_DIR; do if [[ -n "${!v:-}" ]]; then sd_env+=(--setenv="${v}=${!v}"); fi; done
  systemd-run --user --unit=nacfson-windmill-ttl --on-active="${ttl}m" --timer-property=AccuracySec=1s "${sd_env[@]}" -- "${SCRIPT_DIR}/windmill.sh" down --reason ttl-expired --state-dir "${state_dir}" >/dev/null; teardown_timer="systemd-user-timer (nacfson-windmill-ttl.timer)"
else
  # shellcheck disable=SC2016
  nohup bash -c 'trap "kill \"\${sp:-}\" 2>/dev/null || true; exit 0" TERM INT; sleep "$1" & sp=$!; wait "${sp}" && exec "$2" down --reason ttl-expired --state-dir "$3"' nacfson-windmill-watchdog "$((ttl * 60))" "${SCRIPT_DIR}/windmill.sh" "${state_dir}" >/dev/null 2>&1 </dev/null &
  watchdog_pid=$!; printf '%s\n' "${watchdog_pid}" > "${state_dir}/watchdog.pid"; teardown_timer="detached-watchdog (pid=${watchdog_pid})"
fi
trap - ERR INT TERM
printf 'WINDMILL_URL=%s\nWINDMILL_WORKSPACE=%s\nWINDMILL_LOGIN_EMAIL=admin@windmill.dev\nWINDMILL_ADMIN_PASSWORD_FILE=%s\nTTL_MINUTES=%s\nTEARDOWN_TIMER=%s\n' "${base}" "${workspace}" "${runtime_env}" "${ttl}" "${teardown_timer}"
