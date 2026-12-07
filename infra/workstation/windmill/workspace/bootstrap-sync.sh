#!/usr/bin/env bash

set -euo pipefail

if [[ -z "${WINDMILL_SUPERADMIN_SECRET:-}" ]]; then
  echo "ERROR: WINDMILL_SUPERADMIN_SECRET must be set" >&2
  exit 1
fi

if [[ -z "${WINDMILL_ADMIN_PASSWORD:-}" ]]; then
  echo "ERROR: WINDMILL_ADMIN_PASSWORD must be set" >&2
  exit 1
fi

case "${WINDMILL_SUPERADMIN_SECRET}" in
  *\"*|*$'\n'*|*$'\r'*)
    echo "ERROR: WINDMILL_SUPERADMIN_SECRET contains invalid control characters" >&2
    exit 1
    ;;
esac

case "${WINDMILL_ADMIN_PASSWORD}" in
  *\"*|*$'\n'*|*$'\r'*)
    echo "ERROR: WINDMILL_ADMIN_PASSWORD contains invalid control characters" >&2
    exit 1
    ;;
esac

cleanup() {
  rm -rf /tmp/.config/windmill /tmp/ws_create.out
}
trap cleanup EXIT

base_url="${WINDMILL_INTERNAL_URL:-http://windmill_server:8000}"
workspace="${WINDMILL_WORKSPACE:-ops}"
vault_addr="${VAULT_ADDR:-http://host.docker.internal:8200}"

auth_curl() {
  curl -fsS -K <(printf 'header = "Authorization: Bearer %s"\n' "${WINDMILL_SUPERADMIN_SECRET}") "$@"
}

ready=0
for _ in $(seq 1 30); do
  if curl -fsS "${base_url}/api/version" >/dev/null 2>&1; then
    ready=1
    break
  fi
  sleep 2
done

if [[ "${ready}" -ne 1 ]]; then
  echo "ERROR: Windmill server did not become ready at ${base_url}" >&2
  exit 1
fi

create_body=$(jq -n --arg id "${workspace}" --arg name "${workspace}" '{id: $id, name: $name, username: "admin"}')
http_code=$(curl -sS \
  -K <(printf 'header = "Authorization: Bearer %s"\n' "${WINDMILL_SUPERADMIN_SECRET}") \
  -o /tmp/ws_create.out \
  -w '%{http_code}' \
  -H "Content-Type: application/json" \
  -X POST \
  --data-binary "${create_body}" \
  "${base_url}/api/workspaces/create")

if [[ "${http_code}" != "200" && "${http_code}" != "201" ]]; then
  if ! auth_curl "${base_url}/api/w/${workspace}/folders/list" >/dev/null 2>&1; then
    echo "ERROR: Failed to create or access workspace '${workspace}' (HTTP ${http_code}): $(cat /tmp/ws_create.out)" >&2
    exit 1
  fi
fi
rm -f /tmp/ws_create.out

add_user_body='{"email":"admin@windmill.dev","username":"admin","is_admin":true}'
curl -sS \
  -K <(printf 'header = "Authorization: Bearer %s"\n' "${WINDMILL_SUPERADMIN_SECRET}") \
  -o /dev/null \
  -H "Content-Type: application/json" \
  -X POST \
  --data-binary "${add_user_body}" \
  "${base_url}/api/w/${workspace}/workspaces/add_user" || true

jq -n '{password: env.WINDMILL_ADMIN_PASSWORD}' | \
  auth_curl \
    -H "Content-Type: application/json" \
    -X POST \
    --data-binary @- \
    "${base_url}/api/users/set_password_of/admin%40windmill.dev" >/dev/null

rm -rf /tmp/sync
mkdir -p /tmp/sync
cp -a /sync/. /tmp/sync/
cd /tmp/sync

export HOME=/tmp
export XDG_CONFIG_HOME=/tmp/.config
wm_cfg_dir="${XDG_CONFIG_HOME}/windmill"
mkdir -p "${wm_cfg_dir}"
chmod 700 "${wm_cfg_dir}"
(
  umask 077
  jq -cn \
    --arg name "${workspace}" \
    --arg workspaceId "${workspace}" \
    --arg remote "${base_url%/}/" \
    '{name: $name, workspaceId: $workspaceId, remote: $remote, token: env.WINDMILL_SUPERADMIN_SECRET}' > "${wm_cfg_dir}/remotes.ndjson"
  printf '%s' "${workspace}" > "${wm_cfg_dir}/activeWorkspace"
)

wmill sync push \
  --workspace "${workspace}" \
  --yes \
  --skip-secrets \
  --skip-variables

rm -rf "${wm_cfg_dir}"

exists_resp=$(auth_curl "${base_url}/api/w/${workspace}/variables/exists/f/vault/vault_addr")
if [[ "${exists_resp}" == "true" ]]; then
  update_body=$(jq -n --arg value "${vault_addr}" '{value: $value, is_secret: false, description: "OpenBao VAULT_ADDR reachable from Windmill worker"}')
  auth_curl \
    -H "Content-Type: application/json" \
    -X POST \
    --data-binary "${update_body}" \
    "${base_url}/api/w/${workspace}/variables/update/f/vault/vault_addr" >/dev/null
else
  create_var_body=$(jq -n --arg value "${vault_addr}" '{path: "f/vault/vault_addr", value: $value, is_secret: false, description: "OpenBao VAULT_ADDR reachable from Windmill worker"}')
  auth_curl \
    -H "Content-Type: application/json" \
    -X POST \
    --data-binary "${create_var_body}" \
    "${base_url}/api/w/${workspace}/variables/create" >/dev/null
fi

echo "Synced workspace '${workspace}' (VAULT_ADDR=${vault_addr}, admin@windmill.dev password rotated)"
