import importlib.util
import re
import unittest
from pathlib import Path

import yaml

REPO_ROOT = Path(__file__).resolve().parents[2]
INFRA_VAULT = REPO_ROOT / "infra" / "vault"
POLICIES_DIR = REPO_ROOT / "deploy" / "platform" / "vault" / "policies"
VAULT_DIR = REPO_ROOT / "deploy" / "platform" / "vault"
GOVERNANCE_DIR = REPO_ROOT / "deploy" / "platform" / "governance"

_spec = importlib.util.spec_from_file_location(
    "check_gcp_shared_values",
    REPO_ROOT / "scripts" / "ci" / "check-gcp-shared-values.py",
)
_checker = importlib.util.module_from_spec(_spec)
_spec.loader.exec_module(_checker)
strip_hcl_comments = _checker.strip_hcl_comments

EXPECTED_ROLES = {
    "postgres-server": ("postgres", "identity", "postgres-server"),
    "postgres-init": ("postgres-init", "identity", "postgres-init"),
    "postgres-backup": ("postgres-backup", "identity", "backup-job"),
    "keycloak": ("keycloak", "identity", "keycloak-broker"),
    "gateway": ("gateway", "identity", "gateway-transit"),
    "vault-db-proxy": ("vault-db-proxy", "vault", "db-proxy"),
    "vault-ai-proxy": ("vault-ai-proxy", "vault", "ai-proxy"),
    "vault-notify-proxy": ("vault-notify-proxy", "vault", "notify-proxy"),
    "openbao-backup": ("openbao-backup", "vault", "raft-snapshot"),
    "wg-slot-keygen": ("wg-slot-keygen", "oci-link", "wg-slot-keygen"),
}


class VaultTerraformContractTest(unittest.TestCase):
    def test_retired_shell_scripts_absent(self):
        self.assertFalse((REPO_ROOT / "scripts" / "vault" / "vault-configure-k8s-auth.sh").exists())
        self.assertFalse((REPO_ROOT / "scripts" / "ops" / "notify-ctl.sh").exists())

    def test_zero_comments_in_vault_terraform_and_notify_policy(self):
        files = sorted(INFRA_VAULT.glob("*.tf")) + [POLICIES_DIR / "notify-proxy.hcl"]
        self.assertTrue(files)
        for path in files:
            text = path.read_text(encoding="utf-8")
            self.assertEqual(
                strip_hcl_comments(text),
                text,
                f"forbidden comment found in {path.relative_to(REPO_ROOT)}",
            )

    def test_kubernetes_auth_uses_cluster_ip_and_local_sa_jwt(self):
        auth_tf = (INFRA_VAULT / "auth.tf").read_text(encoding="utf-8")
        variables_tf = (INFRA_VAULT / "variables.tf").read_text(encoding="utf-8")
        self.assertIn('resource "vault_auth_backend" "kubernetes"', auth_tf)
        self.assertIn('resource "vault_kubernetes_auth_backend_config" "this"', auth_tf)
        self.assertIn('data "kubernetes_service_v1" "apiserver"', auth_tf)
        self.assertIn('data "kubernetes_config_map_v1" "kube_root_ca"', auth_tf)
        self.assertIn('resource "terraform_data" "local_sa_jwt_mode"', auth_tf)
        self.assertIn("replace_triggered_by", auth_tf)
        self.assertIsNotNone(re.search(r"\bdisable_local_ca_jwt\s*=\s*false\b", auth_tf))
        self.assertNotIn("kubernetes.default.svc", auth_tf)
        self.assertNotIn("kubernetes_token_request_v1", auth_tf)
        self.assertIsNone(re.search(r"\btoken_reviewer_jwt(?:_wo)?\s*=", auth_tf))
        self.assertIn('variable "token_reviewer_jwt_version"', variables_tf)

    def test_openbao_rbac_and_statefulset_mount_local_sa_jwt(self):
        rbac_doc = yaml.safe_load((GOVERNANCE_DIR / "openbao-rbac.yaml").read_text(encoding="utf-8"))
        self.assertEqual(rbac_doc["metadata"]["name"], "openbao-auth-delegator")
        self.assertEqual(rbac_doc["roleRef"]["name"], "system:auth-delegator")
        self.assertEqual(
            rbac_doc["subjects"],
            [{"kind": "ServiceAccount", "name": "openbao", "namespace": "vault"}],
        )

        sts_doc = yaml.safe_load((VAULT_DIR / "openbao-statefulset.yaml").read_text(encoding="utf-8"))
        pod_spec = sts_doc["spec"]["template"]["spec"]
        self.assertEqual(pod_spec.get("serviceAccountName"), "openbao")
        self.assertIs(pod_spec.get("automountServiceAccountToken"), True)

        sa_docs = [
            doc
            for doc in yaml.safe_load_all((VAULT_DIR / "service-accounts.yaml").read_text(encoding="utf-8"))
            if doc
        ]
        sa_by_name = {doc["metadata"]["name"]: doc for doc in sa_docs if doc.get("kind") == "ServiceAccount"}
        self.assertIn("openbao", sa_by_name)
        self.assertIs(sa_by_name["openbao"].get("automountServiceAccountToken"), True)
        self.assertNotIn("openbao-token-reviewer", sa_by_name)

        policy_text = (GOVERNANCE_DIR / "manual-change-policy.yaml").read_text(encoding="utf-8")
        self.assertNotIn("openbao-token-reviewer", policy_text)
        self.assertIn("operator-readonly", policy_text)

    def test_policies_tf_loads_all_hcl_policies(self):
        policies_tf = (INFRA_VAULT / "policies.tf").read_text(encoding="utf-8")
        self.assertIn('resource "vault_policy" "this"', policies_tf)
        self.assertIn("deploy/platform/vault/policies", policies_tf)

    def test_roles_tf_declares_exact_ten_workload_roles(self):
        roles_tf = (INFRA_VAULT / "roles.tf").read_text(encoding="utf-8")
        self.assertNotIn("vault-registry-proxy", roles_tf)
        for role, (sa, ns, policy) in EXPECTED_ROLES.items():
            pattern = re.compile(
                rf'"{re.escape(role)}"\s*=\s*\{{[^}}]*service_account\s*=\s*"{re.escape(sa)}"'
                rf'[^}}]*namespace\s*=\s*"{re.escape(ns)}"[^}}]*policy\s*=\s*"{re.escape(policy)}"',
                re.S,
            )
            self.assertIsNotNone(pattern.search(roles_tf), f"missing or mismatched role {role}")
            self.assertTrue((POLICIES_DIR / f"{policy}.hcl").is_file(), f"missing policy file {policy}.hcl")

        blocks = re.findall(r'"([a-z0-9-]+)"\s*=\s*\{', roles_tf)
        self.assertEqual(set(blocks), set(EXPECTED_ROLES))

    def test_notify_proxy_policy_allows_unregister_delete(self):
        hcl = (POLICIES_DIR / "notify-proxy.hcl").read_text(encoding="utf-8")
        for path_prefix in ("kv/data/notify/*", "kv/metadata/notify/*"):
            m = re.search(rf'path\s+"{re.escape(path_prefix)}"\s*\{{([^}}]+)\}}', hcl, re.S)
            self.assertIsNotNone(m, f"missing {path_prefix}")
            self.assertIn('"delete"', m.group(1), f"{path_prefix} must permit delete")

    def test_versions_tf_pins_terraform_range(self):
        versions_tf = (INFRA_VAULT / "versions.tf").read_text(encoding="utf-8")
        self.assertIn('required_version = ">= 1.11.0, < 2.0.0"', versions_tf)

    def test_variables_tf_exposes_policies_dir_override(self):
        variables_tf = (INFRA_VAULT / "variables.tf").read_text(encoding="utf-8")
        self.assertIn('variable "policies_dir"', variables_tf)


if __name__ == "__main__":
    unittest.main()
