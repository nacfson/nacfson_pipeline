#!/usr/bin/env bash

set -euo pipefail

VAULT_NS="${VAULT_NS:-vault}"
VAULT_POD="${VAULT_POD:-openbao-0}"
IDENTITY_NS="${IDENTITY_NS:-identity}"
POSTGRES_POD="${POSTGRES_POD:-postgres-0}"
KUBE_EXEC="${KUBE_EXEC:-kubectl}"

VAULT_TF_TARGET="${VAULT_TF_TARGET:-local-k3s}"
SCRIPT_DIR="$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd)"
REPO_ROOT="$(cd "${SCRIPT_DIR}/../.." && pwd)"

if ! ${KUBE_EXEC} --request-timeout=5s get pod -n "${VAULT_NS}" "${VAULT_POD}" >/dev/null 2>&1; then
  echo "Error: cannot reach pod ${VAULT_NS}/${VAULT_POD} via '${KUBE_EXEC}'. Point KUBECONFIG at the target cluster directly." >&2
  exit 1
fi

KUBE_BG="${KUBE_EXEC} --as=system:admin --as-group=platform:break-glass"

echo "================================================================================"
echo "ZERO-DATA-LOSS OPENBAO UNSEAL KEY REGENERATION"
echo "  - Wipes ONLY OpenBao Raft storage (/var/lib/openbao/data/* in ${VAULT_NS}/${VAULT_POD})"
echo "  - Generates a brand-new Shamir Unseal Key for your password manager"
echo "  - Re-seeds internal passwords & syncs them into ${IDENTITY_NS}/${POSTGRES_POD}"
echo "  - Preserves 100% of PostgreSQL tables and rows (${IDENTITY_NS}/${POSTGRES_POD})"
echo "================================================================================"
read -r -p "Type 'RESET-OPENBAO' to confirm and regenerate a new Unseal Key: " CONFIRM
if [ "${CONFIRM}" != "RESET-OPENBAO" ]; then
  echo "Aborted."
  exit 1
fi

echo "=== [1/6] Wiping OpenBao storage in ${VAULT_NS}/${VAULT_POD} and restarting pod ==="
${KUBE_BG} exec -n "${VAULT_NS}" "${VAULT_POD}" -- rm -rf /var/lib/openbao/data/vault.db /var/lib/openbao/data/raft
${KUBE_BG} delete pod -n "${VAULT_NS}" "${VAULT_POD}" --grace-period=0 --force --wait=true 2>/dev/null || \
  ${KUBE_BG} delete pod -n "${VAULT_NS}" "${VAULT_POD}" --wait=true

echo "Waiting for recreated ${VAULT_NS}/${VAULT_POD} container to start..."
READY_FOR_INIT=false
for _ in $(seq 1 60); do
  STATUS_JSON=$(${KUBE_BG} exec -n "${VAULT_NS}" "${VAULT_POD}" -- env VAULT_ADDR="http://127.0.0.1:8200" bao status -format=json 2>/dev/null || true)
  if echo "${STATUS_JSON}" | grep -Eq '"initialized":[[:space:]]*false'; then
    READY_FOR_INIT=true
    break
  fi
  sleep 2
done
if [ "${READY_FOR_INIT}" != "true" ]; then
  echo "ERROR: Timed out waiting for ${VAULT_NS}/${VAULT_POD} to enter uninitialized state."
  exit 1
fi

echo "=== [2/6] Initializing fresh OpenBao & generating new Unseal Key ==="
INIT_OUTPUT=$(${KUBE_BG} exec -n "${VAULT_NS}" "${VAULT_POD}" -- env VAULT_ADDR="http://127.0.0.1:8200" bao operator init -key-shares=1 -key-threshold=1 -format=json)
INIT_COMPACT=$(printf "%s" "${INIT_OUTPUT}" | tr -d '\r\n ')
UNSEAL_KEY=$(printf "%s" "${INIT_COMPACT}" | grep -o '"unseal_keys_b64":\["[^"]*"' | cut -d'"' -f4)
ROOT_TOKEN=$(printf "%s" "${INIT_COMPACT}" | grep -o '"root_token":"[^"]*"' | cut -d'"' -f4)

cleanup_root_token() {
  if [ -n "${ROOT_TOKEN:-}" ]; then
    ${KUBE_BG} exec -n "${VAULT_NS}" "${VAULT_POD}" -- \
      env VAULT_ADDR="http://127.0.0.1:8200" VAULT_TOKEN="${ROOT_TOKEN}" \
      bao token revoke -self >/dev/null 2>&1 || true
    ROOT_TOKEN=""
  fi
}
trap cleanup_root_token EXIT

echo ""
echo "********************************************************************************"
echo "CRITICAL: SAVE THIS NEW SHAMIR UNSEAL KEY IN YOUR PASSWORD MANAGER IMMEDIATELY!"
echo "New Unseal Key: ${UNSEAL_KEY}"
echo "********************************************************************************"
echo ""

${KUBE_BG} exec -n "${VAULT_NS}" "${VAULT_POD}" -- env VAULT_ADDR="http://127.0.0.1:8200" bao operator unseal "${UNSEAL_KEY}" >/dev/null
${KUBE_BG} wait --for=condition=Ready pod/"${VAULT_POD}" -n "${VAULT_NS}" --timeout=60s
echo "PASS: OpenBao unsealed and Ready with new Unseal Key."

echo "=== [3/6] Enabling KV v2 & Transit Engines and Configuring Least-Privilege K8s Auth ==="
${KUBE_BG} exec -n "${VAULT_NS}" "${VAULT_POD}" -- env VAULT_ADDR="http://127.0.0.1:8200" VAULT_TOKEN="${ROOT_TOKEN}" \
  bao secrets enable -version=2 kv 2>/dev/null || true
${KUBE_BG} exec -n "${VAULT_NS}" "${VAULT_POD}" -- env VAULT_ADDR="http://127.0.0.1:8200" VAULT_TOKEN="${ROOT_TOKEN}" \
  bao secrets enable transit 2>/dev/null || true

VAULT_LOCAL_PORT="${VAULT_LOCAL_PORT:-18200}"
if (echo >"/dev/tcp/127.0.0.1/${VAULT_LOCAL_PORT}") >/dev/null 2>&1; then
  echo "Error: local port 127.0.0.1:${VAULT_LOCAL_PORT} is already in use; refusing to forward OpenBao or send ROOT_TOKEN." >&2
  exit 1
fi

${KUBE_BG} port-forward --address 127.0.0.1 "pod/${VAULT_POD}" -n "${VAULT_NS}" "${VAULT_LOCAL_PORT}:8200" >/dev/null 2>&1 &
VAULT_PF_PID=$!
VAULT_PF_READY=0
for _ in $(seq 1 25); do
  if ! kill -0 "${VAULT_PF_PID}" 2>/dev/null; then
    break
  fi
  if (echo >"/dev/tcp/127.0.0.1/${VAULT_LOCAL_PORT}") >/dev/null 2>&1; then
    VAULT_PF_READY=1
    break
  fi
  sleep 0.2
done
if [ "${VAULT_PF_READY}" -ne 1 ] || ! kill -0 "${VAULT_PF_PID}" 2>/dev/null; then
  kill "${VAULT_PF_PID}" >/dev/null 2>&1 || true
  wait "${VAULT_PF_PID}" >/dev/null 2>&1 || true
  echo "Error: OpenBao loopback port-forward on 127.0.0.1:${VAULT_LOCAL_PORT} failed to become ready." >&2
  exit 1
fi

VAULT_TF_DIR="${REPO_ROOT}/infra/vault"
VAULT_TF_WORKDIR=""
VAULT_TF_INIT_FLAGS=(-reconfigure -lockfile=readonly -input=false)
VAULT_TF_VAR_ARGS=(-var="token_reviewer_jwt_version=$(date +%s)")

if [ "${VAULT_TF_TARGET}" != "gke" ]; then
  VAULT_TF_WORKDIR="$(mktemp -d)"
  for tf_file in "${REPO_ROOT}/infra/vault"/*.tf; do
    tf_base="$(basename "${tf_file}")"
    if [ "${tf_base}" != "backend.tf" ]; then
      cp "${tf_file}" "${VAULT_TF_WORKDIR}/${tf_base}"
    fi
  done
  cp "${REPO_ROOT}/infra/vault/.terraform.lock.hcl" "${VAULT_TF_WORKDIR}/.terraform.lock.hcl"
  VAULT_TF_DIR="${VAULT_TF_WORKDIR}"
  VAULT_TF_INIT_FLAGS=(-lockfile=readonly -input=false)
  if [ -d "${REPO_ROOT}/infra/vault/.terraform/providers" ]; then
    VAULT_TF_INIT_FLAGS+=("-plugin-dir=${REPO_ROOT}/infra/vault/.terraform/providers")
  fi
  VAULT_TF_VAR_ARGS+=(-var="policies_dir=${REPO_ROOT}/deploy/platform/vault/policies")
fi

VAULT_TF_RC=0
VAULT_ADDR="http://127.0.0.1:${VAULT_LOCAL_PORT}" VAULT_TOKEN="${ROOT_TOKEN}" \
  terraform -chdir="${VAULT_TF_DIR}" init "${VAULT_TF_INIT_FLAGS[@]}" || VAULT_TF_RC=$?

if [ "${VAULT_TF_RC}" -eq 0 ]; then
  if ! VAULT_ADDR="http://127.0.0.1:${VAULT_LOCAL_PORT}" VAULT_TOKEN="${ROOT_TOKEN}" \
    terraform -chdir="${VAULT_TF_DIR}" state show vault_auth_backend.kubernetes >/dev/null 2>&1; then
    VAULT_ADDR="http://127.0.0.1:${VAULT_LOCAL_PORT}" VAULT_TOKEN="${ROOT_TOKEN}" \
      terraform -chdir="${VAULT_TF_DIR}" import -input=false "${VAULT_TF_VAR_ARGS[@]}" \
      vault_auth_backend.kubernetes kubernetes >/dev/null 2>&1 || true
  fi
  if ! VAULT_ADDR="http://127.0.0.1:${VAULT_LOCAL_PORT}" VAULT_TOKEN="${ROOT_TOKEN}" \
    terraform -chdir="${VAULT_TF_DIR}" state show vault_kubernetes_auth_backend_config.this >/dev/null 2>&1; then
    VAULT_ADDR="http://127.0.0.1:${VAULT_LOCAL_PORT}" VAULT_TOKEN="${ROOT_TOKEN}" \
      terraform -chdir="${VAULT_TF_DIR}" import -input=false "${VAULT_TF_VAR_ARGS[@]}" \
      vault_kubernetes_auth_backend_config.this auth/kubernetes/config >/dev/null 2>&1 || true
  fi
  VAULT_ADDR="http://127.0.0.1:${VAULT_LOCAL_PORT}" VAULT_TOKEN="${ROOT_TOKEN}" \
    terraform -chdir="${VAULT_TF_DIR}" apply -auto-approve -input=false "${VAULT_TF_VAR_ARGS[@]}" || VAULT_TF_RC=$?
fi

kill "${VAULT_PF_PID}" >/dev/null 2>&1 || true
wait "${VAULT_PF_PID}" >/dev/null 2>&1 || true
if [ -n "${VAULT_TF_WORKDIR}" ]; then
  rm -rf "${VAULT_TF_WORKDIR}"
fi
if [ "${VAULT_TF_RC}" -ne 0 ]; then
  exit "${VAULT_TF_RC}"
fi

echo "=== [4/6] Seeding Fresh Internal Credentials into OpenBao ==="
VAULT_TOKEN="${ROOT_TOKEN}" KUBE_EXEC="${KUBE_BG}" ./scripts/vault/vault-seed-inventory.sh --force

echo "=== [5/6] Syncing New Database Role Passwords & Keycloak Client Secrets into ${IDENTITY_NS}/${POSTGRES_POD} ==="
NEW_PG_ADMIN=$(${KUBE_BG} exec -n "${VAULT_NS}" "${VAULT_POD}" -- \
  env VAULT_ADDR="http://127.0.0.1:8200" VAULT_TOKEN="${ROOT_TOKEN}" \
  bao kv get -field=password kv/database/postgres-admin | tr -d '\r\n')

if [[ ! "${NEW_PG_ADMIN}" =~ ^[0-9a-fA-F]+$ ]]; then
  echo "ERROR: Unexpected format for generated postgres-admin password." >&2
  exit 1
fi

printf "ALTER ROLE postgres WITH PASSWORD '%s';\n" "${NEW_PG_ADMIN}" | \
  ${KUBE_BG} exec -i -n "${IDENTITY_NS}" "${POSTGRES_POD}" -- \
  psql -U postgres -d postgres -v ON_ERROR_STOP=1 >/dev/null
echo "PASS: Synced postgres administrator password via local Unix socket."

${KUBE_BG} delete job -n "${IDENTITY_NS}" postgres-init-job --ignore-not-found
kubectl kustomize deploy/platform/database | ${KUBE_BG} apply -f -
${KUBE_BG} wait --for=condition=complete job/postgres-init-job -n "${IDENTITY_NS}" --timeout=120s
echo "PASS: postgres-init-job synced keycloak_user, user_pn, and backup_role passwords."

GW_SECRET=$(${KUBE_BG} exec -n "${VAULT_NS}" "${VAULT_POD}" -- env VAULT_ADDR="http://127.0.0.1:8200" VAULT_TOKEN="${ROOT_TOKEN}" bao kv get -field=client_secret kv/gateway/client-secret | tr -d '\r\n')
REV_SECRET=$(${KUBE_BG} exec -n "${VAULT_NS}" "${VAULT_POD}" -- env VAULT_ADDR="http://127.0.0.1:8200" VAULT_TOKEN="${ROOT_TOKEN}" bao kv get -field=client_secret kv/gateway/session-revocation-secret | tr -d '\r\n')
PN_SECRET=$(${KUBE_BG} exec -n "${VAULT_NS}" "${VAULT_POD}" -- env VAULT_ADDR="http://127.0.0.1:8200" VAULT_TOKEN="${ROOT_TOKEN}" bao kv get -field=client_secret kv/projects/pn/client-secret | tr -d '\r\n')
HL_SECRET=$(${KUBE_BG} exec -n "${VAULT_NS}" "${VAULT_POD}" -- env VAULT_ADDR="http://127.0.0.1:8200" VAULT_TOKEN="${ROOT_TOKEN}" bao kv get -field=client_secret kv/projects/health/client-secret | tr -d '\r\n')

cat <<EOF | ${KUBE_BG} exec -i -n "${IDENTITY_NS}" "${POSTGRES_POD}" -- psql -U postgres -d keycloak -v ON_ERROR_STOP=1 >/dev/null
UPDATE client SET secret = '${GW_SECRET}' WHERE realm_id = (SELECT id FROM realm WHERE name = 'platform') AND client_id = 'gateway-client';
UPDATE client SET secret = '${REV_SECRET}' WHERE realm_id = (SELECT id FROM realm WHERE name = 'platform') AND client_id = 'session-revocation-client';
UPDATE client SET secret = '${PN_SECRET}' WHERE realm_id = (SELECT id FROM realm WHERE name = 'platform') AND client_id = 'project-pn';
UPDATE client SET secret = '${HL_SECRET}' WHERE realm_id = (SELECT id FROM realm WHERE name = 'platform') AND client_id = 'project-health';
EOF
echo "PASS: Synced rotated OIDC client secrets into Keycloak PostgreSQL database."

EXISTING_GOOGLE_ID=$(${KUBE_BG} exec -n "${IDENTITY_NS}" "${POSTGRES_POD}" -- psql -U postgres -d keycloak -Atc "SELECT value FROM identity_provider_config WHERE name = 'clientId' AND identity_provider_id IN (SELECT internal_id FROM identity_provider WHERE provider_alias = 'google');" 2>/dev/null | tr -d '\r\n ' || true)
EXISTING_GOOGLE_SECRET=$(${KUBE_BG} exec -n "${IDENTITY_NS}" "${POSTGRES_POD}" -- psql -U postgres -d keycloak -Atc "SELECT value FROM identity_provider_config WHERE name = 'clientSecret' AND identity_provider_id IN (SELECT internal_id FROM identity_provider WHERE provider_alias = 'google');" 2>/dev/null | tr -d '\r\n ' || true)
if [ -n "${EXISTING_GOOGLE_ID}" ] && [ "${EXISTING_GOOGLE_ID}" != "google-apps.apps.googleusercontent.com" ] && [ -n "${EXISTING_GOOGLE_SECRET}" ]; then
  ${KUBE_BG} exec -n "${VAULT_NS}" "${VAULT_POD}" -- \
    env VAULT_ADDR="http://127.0.0.1:8200" VAULT_TOKEN="${ROOT_TOKEN}" \
    bao kv put kv/identity/google-oauth client_id="${EXISTING_GOOGLE_ID}" client_secret="${EXISTING_GOOGLE_SECRET}" >/dev/null
  echo "PASS: Preserved existing Google OAuth credentials in OpenBao kv/identity/google-oauth."
fi

echo "=== [6/6] Revoking Initial Root Token & Rolling Dependent Proxies ==="
cleanup_root_token

${KUBE_BG} rollout restart deployment/vault-db-proxy deployment/vault-ai-proxy deployment/vault-notify-proxy -n "${VAULT_NS}" 2>/dev/null || true
${KUBE_BG} rollout restart deployment/keycloak deployment/gateway -n "${IDENTITY_NS}" 2>/dev/null || true

echo "================================================================================"
echo "SUCCESS: OpenBao reset complete with zero PostgreSQL data loss!"
echo "********************************************************************************"
echo "SAVE THIS NEW SHAMIR UNSEAL KEY IN YOUR PASSWORD MANAGER:"
echo "New Unseal Key: ${UNSEAL_KEY}"
echo "********************************************************************************"
echo "Next steps for external API keys:"
echo "  1. ./scripts/ops/ai-gateway-ctl.sh set-key"
echo "  2. ./scripts/vault/vault-set-google-oauth.sh"
echo "================================================================================"
