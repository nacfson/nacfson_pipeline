path "kv/data/notify/*" {
  capabilities = ["create", "read", "update", "delete"]
}

path "kv/metadata/notify/*" {
  capabilities = ["read", "list", "delete"]
}
