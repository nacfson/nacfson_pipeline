variable "vault_address" {
  type        = string
  description = "OpenBao HTTP endpoint (falls back to VAULT_ADDR environment variable when null)."
  default     = null
}

variable "kubeconfig_path" {
  type        = string
  description = "Path to kubeconfig file (falls back to KUBECONFIG or ~/.kube/config when null)."
  default     = null
}

variable "kubeconfig_context" {
  type        = string
  description = "Kubeconfig context name (uses current context when null)."
  default     = null
}

variable "vault_namespace" {
  type        = string
  description = "Kubernetes namespace hosting OpenBao and openbao-token-reviewer."
  default     = "vault"
}

variable "token_reviewer_service_account" {
  type        = string
  description = "ServiceAccount name used by OpenBao for Kubernetes TokenReview calls."
  default     = "openbao-token-reviewer"
}

variable "token_reviewer_expiration_seconds" {
  type        = number
  description = "Lifetime in seconds for the generated token reviewer JWT."
  default     = 315360000
}

variable "token_reviewer_jwt_version" {
  type        = number
  description = "Monotonic counter incremented to rotate the write-only token reviewer JWT in OpenBao."
  default     = 1
}

variable "kubernetes_host_override" {
  type        = string
  description = "Explicit Kubernetes API URL override when not derived from default/kubernetes Service."
  default     = null
}

variable "policies_dir" {
  type        = string
  description = "Optional directory containing *.hcl OpenBao ACL policies (defaults to deploy/platform/vault/policies)."
  default     = null
}
