path "kv/data/wireguard/+" {
  capabilities = ["create", "read", "update"]
}

path "kv/data/wireguard/gke/*" {
  capabilities = ["deny"]
}
