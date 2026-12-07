path "sys/auth/kubernetes*" {
  capabilities = ["create", "read", "update", "delete", "list", "sudo"]
}

path "auth/kubernetes/*" {
  capabilities = ["create", "read", "update", "delete", "list"]
}

path "sys/policies/acl/*" {
  capabilities = ["create", "read", "update", "delete", "list"]
}
