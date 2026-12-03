data "kubernetes_config_map_v1" "kube_root_ca" {
  metadata {
    name      = "kube-root-ca.crt"
    namespace = "kube-system"
  }
}

data "kubernetes_service_v1" "apiserver" {
  metadata {
    name      = "kubernetes"
    namespace = "default"
  }
}

ephemeral "kubernetes_token_request_v1" "openbao_reviewer" {
  metadata {
    name      = var.token_reviewer_service_account
    namespace = var.vault_namespace
  }
  spec {
    expiration_seconds = var.token_reviewer_expiration_seconds
  }
}

locals {
  apiserver_ip        = data.kubernetes_service_v1.apiserver.spec[0].cluster_ip
  apiserver_port      = data.kubernetes_service_v1.apiserver.spec[0].port[0].port
  apiserver_host_part = strcontains(local.apiserver_ip, ":") ? "[${local.apiserver_ip}]" : local.apiserver_ip
  kubernetes_host     = coalesce(var.kubernetes_host_override, "https://${local.apiserver_host_part}:${local.apiserver_port}")
}

resource "vault_auth_backend" "kubernetes" {
  type = "kubernetes"
  path = "kubernetes"
}

resource "vault_kubernetes_auth_backend_config" "this" {
  backend                       = vault_auth_backend.kubernetes.path
  kubernetes_host               = local.kubernetes_host
  kubernetes_ca_cert            = data.kubernetes_config_map_v1.kube_root_ca.data["ca.crt"]
  token_reviewer_jwt_wo         = ephemeral.kubernetes_token_request_v1.openbao_reviewer.token
  token_reviewer_jwt_wo_version = var.token_reviewer_jwt_version
  disable_iss_validation        = true
}
