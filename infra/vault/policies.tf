locals {
  policies_dir = coalesce(var.policies_dir, "${path.module}/../../deploy/platform/vault/policies")
  policy_files = fileset(local.policies_dir, "*.hcl")
}

resource "vault_policy" "this" {
  for_each = { for f in local.policy_files : trimsuffix(f, ".hcl") => "${local.policies_dir}/${f}" }
  name     = each.key
  policy   = file(each.value)
}
