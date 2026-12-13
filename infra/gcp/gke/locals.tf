locals {
  node_pools = { for p in local.shared.node_pools : p.name => p }

  kms_ksa_namespace = split("/", local.shared.kms.ksa)[0]
  kms_ksa_name      = split("/", local.shared.kms.ksa)[1]

  kubeip_ksa_namespace = split("/", local.shared.ingress.ksa)[0]
  kubeip_ksa_name      = split("/", local.shared.ingress.ksa)[1]
  ingress_labels = {
    (local.shared.ingress.label_key) = local.shared.ingress.label_value
  }
}
