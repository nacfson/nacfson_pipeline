import importlib.util
import re
import unittest
from pathlib import Path

REPO_ROOT = Path(__file__).resolve().parents[2]
INFRA_VAULT = REPO_ROOT / "infra" / "vault"
POLICIES_DIR = REPO_ROOT / "deploy" / "platform" / "vault" / "policies"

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

    def test_kubernetes_auth_uses_cluster_ip_and_write_only_ephemeral_token(self):
        auth_tf = (INFRA_VAULT / "auth.tf").read_text(encoding="utf-8")
        self.assertIn('resource "vault_auth_backend" "kubernetes"', auth_tf)
        self.assertIn('resource "vault_kubernetes_auth_backend_config" "this"', auth_tf)
        self.assertIn('data "kubernetes_service_v1" "apiserver"', auth_tf)
        self.assertIn('data "kubernetes_config_map_v1" "kube_root_ca"', auth_tf)
        self.assertIn('ephemeral "kubernetes_token_request_v1" "openbao_reviewer"', auth_tf)
        self.assertIn("token_reviewer_jwt_wo", auth_tf)
        self.assertIn("token_reviewer_jwt_wo_version", auth_tf)
        self.assertNotIn("kubernetes.default.svc", auth_tf)
        self.assertIsNone(re.search(r"\btoken_reviewer_jwt\s*=", auth_tf))

    def test_policies_tf_loads_all_hcl_policies(self):
        policies_tf = (INFRA_VAULT / "policies.tf").read_text(encoding="utf-8")
        self.assertIn('resource "vault_policy" "this"', policies_tf)
        self.assertIn("deploy/platform/vault/policies", policies_tf)

    def test_roles_tf_declares_exact_nine_workload_roles(self):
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

    def test_versions_tf_requires_terraform_1_11_for_write_only(self):
        versions_tf = (INFRA_VAULT / "versions.tf").read_text(encoding="utf-8")
        self.assertIn('required_version = ">= 1.11.0, < 2.0.0"', versions_tf)

    def test_variables_tf_exposes_policies_dir_override(self):
        variables_tf = (INFRA_VAULT / "variables.tf").read_text(encoding="utf-8")
        self.assertIn('variable "policies_dir"', variables_tf)

    def test_vault_reset_script_has_no_oracle_cloud_ssh_fallback(self):
        reset_sh = (REPO_ROOT / "scripts" / "vault" / "vault-reset-unseal-key.sh").read_text(encoding="utf-8")
        self.assertNotIn("oracleCloud", reset_sh)
        self.assertIn('VAULT_TF_TARGET="${VAULT_TF_TARGET:-local-k3s}"', reset_sh)
        self.assertNotIn('ln -s "${REPO_ROOT}/infra/vault/.terraform"', reset_sh)
        self.assertIn("-plugin-dir=", reset_sh)

    def test_cutover_bundle_uses_plugin_dir_not_shared_dot_terraform(self):
        cutover_sh = (REPO_ROOT / "scripts" / "ops" / "cutover-bundle.sh").read_text(encoding="utf-8")
        self.assertNotIn('ln -s "${REPO_ROOT}/infra/vault/.terraform"', cutover_sh)
        self.assertIn("-plugin-dir=", cutover_sh)


if __name__ == "__main__":
    unittest.main()
