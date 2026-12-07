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

variable "token_reviewer_jwt_version" {
  type        = number
  description = "Deprecated compatibility no-op retained for Windmill callers; OpenBao reads its kubelet-rotated pod JWT via disable_local_ca_jwt = false."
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
