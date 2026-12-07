#!/usr/bin/env bash

set -euo pipefail

plan_id="${1:-}"
expected_plan_sha256="${2:-}"
approver_note="${3:-}"
kubeconfig_context="${4:-}"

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

if [[ ! "${plan_id}" =~ ^[A-Za-z0-9][A-Za-z0-9_.-]{0,63}$ ]] || [[ "${plan_id}" == *".."* ]]; then
  echo "ERROR: Invalid plan_id '${plan_id}'" >&2
  exit 1
fi

if [[ ! "${expected_plan_sha256}" =~ ^[0-9a-f]{64}$ ]]; then
  echo "ERROR: expected_plan_sha256 must be a lowercase 64-character SHA-256 hex digest" >&2
  exit 1
fi

plans_dir="/var/lib/windmill-plans"
export TF_IN_AUTOMATION="true"
export TF_CLI_ARGS="-no-color"
export TF_DATA_DIR="${TF_DATA_DIR:-${plans_dir}/tf-data}"
export KUBECONFIG="${KUBECONFIG:-/run/kube/config}"
if [[ -z "${GOOGLE_APPLICATION_CREDENTIALS:-}" && -f /run/gcloud/application_default_credentials.json ]]; then
  export GOOGLE_APPLICATION_CREDENTIALS="/run/gcloud/application_default_credentials.json"
fi
plan_file="${plans_dir}/${plan_id}.tfplan"

if [[ ! -f "${plan_file}" ]]; then
  echo "ERROR: Saved plan file '${plan_file}' not found" >&2
  exit 1
fi

actual_sha256=$(sha256sum "${plan_file}" | awk '{print $1}')
if [[ "${actual_sha256}" != "${expected_plan_sha256}" ]]; then
  echo "ERROR: Plan SHA-256 mismatch (expected ${expected_plan_sha256}, found ${actual_sha256})" >&2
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

terraform -chdir=/workspace/infra/vault init -lockfile=readonly -input=false
terraform -chdir=/workspace/infra/vault apply -input=false -no-color -auto-approve "${plan_file}"
rm -f "${plan_file}"

echo "APPLIED_PLAN_ID=${plan_id}"
echo "APPLIED_PLAN_SHA256=${actual_sha256}"

jq -n \
  --arg plan_id "${plan_id}" \
  --arg plan_sha256 "${actual_sha256}" \
  --arg approver_note "${approver_note}" \
  --arg kubeconfig_context "${kubeconfig_context}" \
  '{plan_id: $plan_id, plan_sha256: $plan_sha256, approver_note: $approver_note, kubeconfig_context: $kubeconfig_context, applied: true}' > ./result.json
