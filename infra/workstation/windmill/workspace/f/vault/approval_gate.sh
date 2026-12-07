#!/usr/bin/env bash

set -euo pipefail

plan_id="${1:-}"
plan_sha256="${2:-}"
has_changes="${3:-true}"

if [[ -z "${plan_id}" || -z "${plan_sha256}" ]]; then
  echo "ERROR: plan_id and plan_sha256 are required" >&2
  exit 1
fi

echo "APPROVAL_REQUIRED=true"
echo "PLAN_ID=${plan_id}"
echo "PLAN_SHA256=${plan_sha256}"
echo "HAS_CHANGES=${has_changes}"
echo "Review the step 1 terraform plan output, then enter PLAN_SHA256=${plan_sha256} in the Windmill approval form to authorize apply."

jq -n \
  --arg plan_id "${plan_id}" \
  --arg plan_sha256 "${plan_sha256}" \
  --arg has_changes "${has_changes}" \
  '{plan_id: $plan_id, plan_sha256: $plan_sha256, has_changes: ($has_changes == "true")}' > ./result.json
