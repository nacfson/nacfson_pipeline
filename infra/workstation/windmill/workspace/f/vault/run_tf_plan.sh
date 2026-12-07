#!/usr/bin/env bash

set -euo pipefail

kubeconfig_context="${1:-}"
plan_id="${2:-}"

cleanup() {
  unset VAULT_TOKEN
}
trap cleanup EXIT

if [[ -z "${WM_TOKEN:-}" || -z "${WM_WORKSPACE:-}" || -z "${BASE_INTERNAL_URL:-}" ]]; then
  echo "ERROR: Windmill job context (WM_TOKEN, WM_WORKSPACE, BASE_INTERNAL_URL) is required" >&2
  exit 1
fi

case "${WM_TOKEN}" in
  *\"*|*$'\n'*|*$'\r'*)
    echo "ERROR: WM_TOKEN contains invalid control characters" >&2
    exit 1
    ;;
esac

if [[ -z "${plan_id}" ]]; then
  rand_hex=$(od -An -tx1 -N4 /dev/urandom | tr -d ' \n')
  plan_id="vault-$(date -u +%Y%m%dT%H%M%SZ)-${rand_hex}"
fi

if [[ ! "${plan_id}" =~ ^[A-Za-z0-9][A-Za-z0-9_.-]{0,63}$ ]] || [[ "${plan_id}" == *".."* ]]; then
  echo "ERROR: Invalid plan_id '${plan_id}'" >&2
  exit 1
fi

vault_addr_from_var=$(printf 'header = "Authorization: Bearer %s"\n' "${WM_TOKEN}" | \
  curl -fsS -K - "${BASE_INTERNAL_URL}/api/w/${WM_WORKSPACE}/variables/get_value/f/vault/vault_addr" | \
  jq -r 'if type == "string" then . else "" end' 2>/dev/null || true)
if [[ -n "${vault_addr_from_var}" ]]; then
  export VAULT_ADDR="${vault_addr_from_var}"
fi
if [[ -z "${VAULT_ADDR:-}" ]]; then
  echo "ERROR: VAULT_ADDR is not configured in f/vault/vault_addr or worker environment" >&2
  exit 1
fi

vault_token=$(printf 'header = "Authorization: Bearer %s"\n' "${WM_TOKEN}" | \
  curl -fsS -K - "${BASE_INTERNAL_URL}/api/w/${WM_WORKSPACE}/variables/get_value/f/vault/vault_token" | \
  jq -er 'if type == "string" and length > 0 then . else empty end') || {
  echo "ERROR: Windmill secret variable f/vault/vault_token is missing or empty; export VAULT_TOKEN and run windmill.sh up (or set f/vault/vault_token in Windmill)" >&2
  exit 1
}
export VAULT_TOKEN="${vault_token}"
unset vault_token

plans_dir="/var/lib/windmill-plans"
mkdir -p "${plans_dir}"
export TF_IN_AUTOMATION="true"
export TF_CLI_ARGS="-no-color"
export TF_DATA_DIR="${TF_DATA_DIR:-${plans_dir}/tf-data}"
export KUBECONFIG="${KUBECONFIG:-/run/kube/config}"
if [[ -z "${GOOGLE_APPLICATION_CREDENTIALS:-}" && -f /run/gcloud/application_default_credentials.json ]]; then
  export GOOGLE_APPLICATION_CREDENTIALS="/run/gcloud/application_default_credentials.json"
fi
plan_file="${plans_dir}/${plan_id}.tfplan"

terraform -chdir=/workspace/infra/vault init -lockfile=readonly -input=false

tf_var_args=()
if [[ -n "${kubeconfig_context}" ]]; then
  tf_var_args+=(-var="kubeconfig_context=${kubeconfig_context}")
fi

rc=0
terraform -chdir=/workspace/infra/vault plan \
  -input=false \
  -no-color \
  -detailed-exitcode \
  -out="${plan_file}" \
  ${tf_var_args[@]+"${tf_var_args[@]}"} || rc=$?

case "${rc}" in
  0)
    has_changes=false
    ;;
  2)
    has_changes=true
    ;;
  *)
    rm -f "${plan_file}"
    exit "${rc}"
    ;;
esac

plan_sha256=$(sha256sum "${plan_file}" | awk '{print $1}')

echo "PLAN_ID=${plan_id}"
echo "PLAN_SHA256=${plan_sha256}"
echo "HAS_CHANGES=${has_changes}"

jq -n \
  --arg plan_id "${plan_id}" \
  --arg plan_sha256 "${plan_sha256}" \
  --argjson has_changes "${has_changes}" \
  --argjson exit_code "${rc}" \
  '{plan_id: $plan_id, plan_sha256: $plan_sha256, has_changes: $has_changes, exit_code: $exit_code}' > ./result.json
