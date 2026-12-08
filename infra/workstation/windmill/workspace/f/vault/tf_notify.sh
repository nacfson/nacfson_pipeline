#!/usr/bin/env bash

set -euo pipefail

flow_name="${1:-}"
run_id="${2:-}"
step_id="${3:-}"
error_message="${4:-}"
plan_id="${5:-}"
error_name="${6:-}"

notify_token=""
webhook_url=""
vault_body_file=""

cleanup() {
  if [[ -n "${vault_body_file:-}" && -f "${vault_body_file}" ]]; then
    rm -f "${vault_body_file}"
  fi
  unset notify_token webhook_url vault_body_file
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

vault_addr_from_var=$(printf 'header = "Authorization: Bearer %s"\n' "${WM_TOKEN}" | \
  curl -fsS -K - "${BASE_INTERNAL_URL%/}/api/w/${WM_WORKSPACE}/variables/get_value/f/vault/vault_addr" | \
  jq -r 'if type == "string" then . else "" end' 2>/dev/null || true)
if [[ -n "${vault_addr_from_var}" ]]; then
  export VAULT_ADDR="${vault_addr_from_var}"
fi
if [[ -z "${VAULT_ADDR:-}" ]]; then
  echo "ERROR: VAULT_ADDR is not configured in f/vault/vault_addr or worker environment" >&2
  exit 1
fi

notify_token=$(printf 'header = "Authorization: Bearer %s"\n' "${WM_TOKEN}" | \
  curl -fsS -K - "${BASE_INTERNAL_URL%/}/api/w/${WM_WORKSPACE}/variables/get_value/f/vault/vault_notify_token" | \
  jq -er 'if type == "string" and length > 0 then . else empty end') || {
  echo "ERROR: Windmill secret variable f/vault/vault_notify_token is missing or empty; run load-vault-token.sh --target notify first" >&2
  exit 1
}

case "${notify_token}" in
  *\"*|*$'\n'*|*$'\r'*)
    echo "ERROR: f/vault/vault_notify_token contains invalid control characters" >&2
    exit 1
    ;;
esac

vault_body_file=$(umask 077 && mktemp)
vault_curl_rc=0
vault_http_code=$(printf 'header = "X-Vault-Token: %s"\n' "${notify_token}" | \
  curl -sS --max-time 15 --max-redirs 0 -K - -o "${vault_body_file}" -w '%{http_code}' \
  "${VAULT_ADDR%/}/v1/kv/data/notify/discord/windmill" 2>/dev/null) || vault_curl_rc=$?
unset notify_token

if [[ "${vault_curl_rc}" -ne 0 ]]; then
  echo "ERROR: Failed to reach OpenBao at ${VAULT_ADDR%/}/v1/kv/data/notify/discord/windmill (curl exit ${vault_curl_rc})" >&2
  exit 1
fi
if [[ "${vault_http_code}" != "200" ]]; then
  echo "ERROR: OpenBao returned HTTP ${vault_http_code} reading kv/data/notify/discord/windmill" >&2
  exit 1
fi

webhook_url=$(jq -er 'if (.data.data.url? | type) == "string" and (.data.data.url | length) > 0 then .data.data.url else empty end' "${vault_body_file}" 2>/dev/null) || {
  echo "ERROR: OpenBao secret kv/data/notify/discord/windmill is missing non-empty string field 'url'" >&2
  exit 1
}
rm -f "${vault_body_file}"
vault_body_file=""

case "${webhook_url}" in
  *\"*|*$'\n'*|*$'\r'*|*[[:space:]]*|*..*)
    echo "ERROR: Invalid Discord webhook URL format in OpenBao" >&2
    exit 1
    ;;
esac

curl_proto="=https"
if [[ "${webhook_url}" =~ ^https://discord\.com/api/webhooks/[A-Za-z0-9_./-]+$ ]]; then
  curl_proto="=https"
elif [[ "${TF_NOTIFY_ALLOW_LOOPBACK_WEBHOOK:-0}" == "1" && "${webhook_url}" =~ ^http://127\.0\.0\.1:[0-9]+/api/webhooks/[A-Za-z0-9_./-]+$ ]]; then
  curl_proto="=http"
else
  echo "ERROR: Discord webhook URL in OpenBao failed allowlist check" >&2
  exit 1
fi

flow_name="${flow_name:-${WM_FLOW_PATH:-unknown}}"
run_id="${run_id:-${WM_FLOW_JOB_ID:-${WM_JOB_ID:-unknown}}}"
step_id="${step_id:-unknown}"

if [[ -n "${error_name}" && -n "${error_message}" ]]; then
  if [[ "${error_message}" == "${error_name}: "* ]]; then
    raw_error="${error_message}"
  else
    raw_error="${error_name}: ${error_message}"
  fi
elif [[ -n "${error_message}" ]]; then
  raw_error="${error_message}"
elif [[ -n "${error_name}" ]]; then
  raw_error="${error_name}"
else
  raw_error="No error message provided"
fi

payload=$(jq -cn \
  --arg flow "${flow_name}" \
  --arg run_id "${run_id}" \
  --arg step "${step_id}" \
  --arg plan_id "${plan_id}" \
  --arg raw_error "${raw_error}" \
  --argjson max_error_chars 400 \
  '
  def trunc($n):
    if length > $n then .[0:($n - 3)] + "..." else . end;
  def scrub:
    gsub("https?://[^[:space:]\"\u0027>)]*/api/webhooks/[^[:space:]\"\u0027>)]+"; "[REDACTED-WEBHOOK]")
    | gsub("hvs\\.[A-Za-z0-9._-]+"; "[REDACTED-TOKEN]")
    | gsub("Bearer[[:space:]]+[A-Za-z0-9._-]+"; "Bearer [REDACTED]");
  ($raw_error | scrub | if length > $max_error_chars then .[0:$max_error_chars] + "..." else . end) as $excerpt
  | ([
      {"name": "flow", "value": ($flow | trunc(1024)), "inline": true},
      {"name": "run_id", "value": ($run_id | trunc(1024)), "inline": true},
      {"name": "step", "value": ($step | trunc(1024)), "inline": true}
    ]
    + (if $plan_id != "" then [{"name": "plan_id", "value": ($plan_id | trunc(1024)), "inline": true}] else [] end))
    as $fields
  | {
      "embeds": [
        {
          "title": (("Windmill failure: " + $flow) | trunc(256)),
          "description": $excerpt,
          "color": 15158332,
          "fields": $fields
        }
      ]
    }
  ')

discord_curl_rc=0
discord_http_code=$(printf 'url = "%s"\n' "${webhook_url}" | \
  curl -sS --max-time 15 --max-redirs 0 --proto "${curl_proto}" -K - \
  -o /dev/null -w '%{http_code}' \
  -H 'Content-Type: application/json' \
  -X POST \
  --data-binary "${payload}" 2>/dev/null) || discord_curl_rc=$?
unset webhook_url

if [[ "${discord_curl_rc}" -ne 0 ]]; then
  echo "ERROR: Failed to post Discord notification (curl exit ${discord_curl_rc})" >&2
  exit 1
fi
if [[ ! "${discord_http_code}" =~ ^2[0-9][0-9]$ ]]; then
  echo "ERROR: Discord webhook returned HTTP ${discord_http_code}" >&2
  exit 1
fi

echo "NOTIFIED_FLOW=${flow_name} RUN_ID=${run_id} STEP_ID=${step_id} HTTP_STATUS=${discord_http_code}"

jq -n \
  --arg flow "${flow_name}" \
  --arg run_id "${run_id}" \
  --arg step_id "${step_id}" \
  --arg plan_id "${plan_id}" \
  --argjson http_status "${discord_http_code}" \
  '{notified: true, flow: $flow, run_id: $run_id, step_id: $step_id, plan_id: $plan_id, http_status: $http_status}' > ./result.json
