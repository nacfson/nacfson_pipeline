output "kubernetes_host" {
  description = "Kubernetes API endpoint configured in OpenBao Kubernetes auth."
  value       = local.kubernetes_host
}

output "policies" {
  description = "OpenBao ACL policies managed by Terraform."
  value       = sort(keys(vault_policy.this))
}

output "roles" {
  description = "OpenBao Kubernetes auth workload roles managed by Terraform."
  value       = sort(keys(vault_kubernetes_auth_backend_role.workload))
}
