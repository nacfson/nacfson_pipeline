import importlib.util
import re
import unittest
from pathlib import Path

REPO_ROOT = Path(__file__).resolve().parents[2]
POLICY_PATH = REPO_ROOT / "deploy" / "platform" / "vault" / "policies" / "vault-terraform.hcl"
POLICIES_TF_PATH = REPO_ROOT / "infra" / "vault" / "policies.tf"

_spec = importlib.util.spec_from_file_location(
    "check_gcp_shared_values",
    REPO_ROOT / "scripts" / "ci" / "check-gcp-shared-values.py",
)
_checker = importlib.util.module_from_spec(_spec)
assert _spec is not None and _spec.loader is not None
_spec.loader.exec_module(_checker)
strip_hcl_comments = _checker.strip_hcl_comments


def parse_hcl_policy(text: str) -> dict[str, set[str]]:
    blocks: dict[str, set[str]] = {}
    for path_name, body in re.findall(r'path\s+"([^"]+)"\s*\{([^}]*)\}', text, re.S):
        cap_match = re.search(r'capabilities\s*=\s*\[([^\]]*)\]', body, re.S)
        caps = set(re.findall(r'"([^"]+)"', cap_match.group(1))) if cap_match else set()
        blocks[path_name] = caps
    return blocks


class VaultTerraformPolicyTests(unittest.TestCase):
    def test_policy_file_exists_and_has_zero_comments(self):
        self.assertTrue(POLICY_PATH.is_file())
        text = POLICY_PATH.read_text(encoding="utf-8")
        self.assertEqual(strip_hcl_comments(text), text)

    def test_policy_grants_exact_three_paths_and_capabilities(self):
        text = POLICY_PATH.read_text(encoding="utf-8")
        blocks = parse_hcl_policy(text)
        expected = {
            "sys/auth/kubernetes*": {"create", "read", "update", "delete", "list", "sudo"},
            "auth/kubernetes/*": {"create", "read", "update", "delete", "list"},
            "sys/policies/acl/*": {"create", "read", "update", "delete", "list"},
        }
        self.assertEqual(set(blocks.keys()), set(expected.keys()))
        self.assertEqual(blocks, expected)

    def test_policy_denies_kv_transit_mounts_storage_tokens_and_wildcards(self):
        text = POLICY_PATH.read_text(encoding="utf-8")
        for forbidden in (
            "kv/",
            "kv/data/",
            "kv/metadata/",
            "transit/",
            "sys/mounts",
            "sys/storage",
            "auth/token",
            'path "*"',
            "path '*'",
        ):
            self.assertNotIn(forbidden, text)
        blocks = parse_hcl_policy(text)
        self.assertNotIn("sudo", blocks["auth/kubernetes/*"])
        self.assertNotIn("sudo", blocks["sys/policies/acl/*"])

    def test_policies_tf_autoloads_hcl_files(self):
        tf_text = POLICIES_TF_PATH.read_text(encoding="utf-8")
        self.assertIn("deploy/platform/vault/policies", tf_text)
        self.assertIn('fileset(local.policies_dir, "*.hcl")', tf_text)


if __name__ == "__main__":
    unittest.main()
