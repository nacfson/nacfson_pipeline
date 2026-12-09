locals {
  workload_roles = {
    "postgres-server" = {
      service_account = "postgres"
      namespace       = "identity"
      policy          = "postgres-server"
    }
    "postgres-init" = {
      service_account = "postgres-init"
      namespace       = "identity"
      policy          = "postgres-init"
    }
    "postgres-backup" = {
      service_account = "postgres-backup"
      namespace       = "identity"
      policy          = "backup-job"
    }
    "keycloak" = {
      service_account = "keycloak"
      namespace       = "identity"
      policy          = "keycloak-broker"
    }
    "gateway" = {
      service_account = "gateway"
      namespace       = "identity"
      policy          = "gateway-transit"
    }
    "vault-db-proxy" = {
      service_account = "vault-db-proxy"
      namespace       = "vault"
      policy          = "db-proxy"
    }
    "vault-ai-proxy" = {
      service_account = "vault-ai-proxy"
      namespace       = "vault"
      policy          = "ai-proxy"
    }
    "vault-notify-proxy" = {
      service_account = "vault-notify-proxy"
      namespace       = "vault"
      policy          = "notify-proxy"
    }
    "openbao-backup" = {
      service_account = "openbao-backup"
      namespace       = "vault"
      policy          = "raft-snapshot"
    }
    "wg-slot-keygen" = {
      service_account = "wg-slot-keygen"
      namespace       = "oci-link"
      policy          = "wg-slot-keygen"
    }
  }
}

resource "vault_kubernetes_auth_backend_role" "workload" {
  for_each                         = local.workload_roles
  backend                          = vault_auth_backend.kubernetes.path
  role_name                        = each.key
  bound_service_account_names      = [each.value.service_account]
  bound_service_account_namespaces = [each.value.namespace]
  token_policies                   = [vault_policy.this[each.value.policy].name]
  token_ttl                        = 600
}
