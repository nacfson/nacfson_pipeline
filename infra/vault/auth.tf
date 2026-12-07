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

resource "terraform_data" "local_sa_jwt_mode" {
  input = "local-pod-sa-jwt"
}

resource "vault_kubernetes_auth_backend_config" "this" {
  backend                = vault_auth_backend.kubernetes.path
  kubernetes_host        = local.kubernetes_host
  kubernetes_ca_cert     = data.kubernetes_config_map_v1.kube_root_ca.data["ca.crt"]
  disable_local_ca_jwt   = false
  disable_iss_validation = true

  lifecycle {
    replace_triggered_by = [terraform_data.local_sa_jwt_mode]
  }
}
