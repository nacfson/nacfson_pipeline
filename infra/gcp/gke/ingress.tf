resource "google_compute_address" "ingress" {
  name         = local.shared.ingress.address_name
  region       = local.shared.region
  address_type = "EXTERNAL"
  network_tier = "PREMIUM"
  labels       = local.ingress_labels
}

resource "google_compute_firewall" "web_ingress" {
  name      = "${local.shared.network.vpc}-allow-web"
  network   = google_compute_network.gke.id
  direction = "INGRESS"
  priority  = 1000

  source_ranges           = ["0.0.0.0/0"]
  target_service_accounts = [google_service_account.gke_nodes.email]

  allow {
    protocol = "tcp"
    ports    = ["80", "443"]
  }
}

resource "google_service_account" "kubeip_agent" {
  account_id   = local.shared.ingress.gsa_account_id
  display_name = "kubeIP static ingress address agent"
}

resource "google_project_iam_custom_role" "kubeip_agent" {
  project     = local.shared.project_id
  role_id     = "kubeipAgent"
  title       = "kubeIP Agent"
  description = "Least-privilege permissions for kubeIP to assign the static ingress IP to a GKE node."
  permissions = [
    "compute.addresses.get",
    "compute.addresses.list",
    "compute.addresses.use",
    "compute.instances.get",
    "compute.instances.addAccessConfig",
    "compute.instances.deleteAccessConfig",
    "compute.projects.get",
    "compute.subnetworks.useExternalIp",
    "compute.zoneOperations.get",
  ]
}

resource "google_project_iam_member" "kubeip_agent_role" {
  project = local.shared.project_id
  role    = google_project_iam_custom_role.kubeip_agent.name
  member  = "serviceAccount:${google_service_account.kubeip_agent.email}"
}

resource "google_service_account_iam_member" "kubeip_workload_identity" {
  service_account_id = google_service_account.kubeip_agent.name
  role               = "roles/iam.workloadIdentityUser"
  member             = "serviceAccount:${local.shared.workload_pool}[${local.kubeip_ksa_namespace}/${local.kubeip_ksa_name}]"

  depends_on = [google_container_cluster.this]
}
