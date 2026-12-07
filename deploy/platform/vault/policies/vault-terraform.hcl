path "sys/mounts/auth/kubernetes" {
  capabilities = ["read"]
}

path "sys/mounts/auth/kubernetes/tune" {
  capabilities = ["read", "update"]
}

path "auth/kubernetes/config" {
  capabilities = ["create", "read", "update"]
}

path "auth/kubernetes/role/*" {
  capabilities = ["create", "read", "update", "delete"]
}

path "sys/policies/acl/*" {
  capabilities = ["create", "read", "update", "delete"]
}

path "sys/policies/acl/vault-terraform" {
  capabilities = ["deny"]
}
