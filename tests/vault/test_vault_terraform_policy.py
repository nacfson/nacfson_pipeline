import fnmatch
import importlib.util
import re
import unittest
from pathlib import Path

REPO_ROOT = Path(__file__).resolve().parents[2]
POLICY_PATH = REPO_ROOT / "deploy" / "platform" / "vault" / "policies" / "vault-terraform.hcl"
NOTIFY_POLICY_PATH = REPO_ROOT / "deploy" / "platform" / "vault" / "policies" / "windmill-notify.hcl"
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

    def test_policy_grants_exact_narrowed_paths_and_capabilities(self):
        text = POLICY_PATH.read_text(encoding="utf-8")
        blocks = parse_hcl_policy(text)
        expected = {
            "sys/mounts/auth/kubernetes": {"read"},
            "sys/mounts/auth/kubernetes/tune": {"read", "update"},
            "auth/kubernetes/config": {"create", "read", "update"},
            "auth/kubernetes/role/*": {"create", "read", "update", "delete"},
            "sys/policies/acl/*": {"create", "read", "update", "delete"},
            "sys/policies/acl/vault-terraform": {"deny"},
        }
        self.assertEqual(set(blocks.keys()), set(expected.keys()))
        self.assertEqual(blocks, expected)

    def test_policy_forbids_mount_lifecycle_login_secrets_and_sudo(self):
        text = POLICY_PATH.read_text(encoding="utf-8")
        blocks = parse_hcl_policy(text)
        self.assertIn("sys/mounts/auth/kubernetes", blocks)
        self.assertEqual(blocks["sys/mounts/auth/kubernetes"], {"read"})

        for path_name, caps in blocks.items():
            self.assertFalse(path_name.startswith("sys/auth"), f"unexpected mount lifecycle path {path_name}")
            if path_name.startswith("sys/mounts"):
                self.assertNotIn("create", caps, f"mount create forbidden on {path_name}")
                self.assertNotIn("delete", caps, f"mount delete forbidden on {path_name}")
            self.assertNotIn("sudo", caps, f"sudo forbidden on {path_name}")
            self.assertNotIn("list", caps, f"list forbidden on {path_name}")
            if "deny" not in caps:
                self.assertFalse(
                    fnmatch.fnmatchcase("auth/kubernetes/login", path_name),
                    f"path {path_name} must not match auth/kubernetes/login",
                )

        self.assertNotIn("sys/mounts", blocks)
        self.assertNotIn("sys/mounts/*", blocks)
        self.assertNotIn("auth/kubernetes/*", blocks)
        self.assertNotIn("auth/kubernetes/login", blocks)
        self.assertEqual(blocks.get("sys/policies/acl/vault-terraform"), {"deny"})

        for forbidden in (
            "kv/",
            "kv/data/",
            "kv/metadata/",
            "transit/",
            "sys/storage",
            "auth/token",
            "auth/kubernetes/login",
            'path "*"',
            "path '*'",
            "sys/auth",
        ):
            self.assertNotIn(forbidden, text)

    def test_policies_tf_excludes_vault_terraform_hcl(self):
        tf_text = POLICIES_TF_PATH.read_text(encoding="utf-8")
        self.assertIn("deploy/platform/vault/policies", tf_text)
        self.assertIn('fileset(local.policies_dir, "*.hcl")', tf_text)
        self.assertIn('"vault-terraform.hcl"', tf_text)
        self.assertRegex(
            tf_text,
            r'setsubtract\(\s*fileset\(\s*local\.policies_dir\s*,\s*"\*\.hcl"\s*\)\s*,\s*local\.excluded_policy_files\s*\)',
        )

    def test_windmill_notify_policy_exists_and_has_zero_comments(self):
        self.assertTrue(NOTIFY_POLICY_PATH.is_file())
        text = NOTIFY_POLICY_PATH.read_text(encoding="utf-8")
        self.assertEqual(strip_hcl_comments(text), text)

    def test_windmill_notify_policy_grants_exact_webhook_read_only(self):
        text = NOTIFY_POLICY_PATH.read_text(encoding="utf-8")
        blocks = parse_hcl_policy(text)
        expected = {
            "kv/data/notify/discord/windmill": {"read"},
        }
        self.assertEqual(blocks, expected)
        for forbidden in (
            "*",
            "+",
            "create",
            "update",
            "delete",
            "list",
            "sudo",
            "kv/metadata",
            "sys/",
            "auth/",
            "errors",
            "ai-debug",
            "kafka",
        ):
            self.assertNotIn(forbidden, text)

    def test_policies_tf_manages_windmill_notify_and_excludes_vault_terraform(self):
        tf_text = POLICIES_TF_PATH.read_text(encoding="utf-8")
        self.assertIn('"vault-terraform.hcl"', tf_text)
        self.assertNotIn('"windmill-notify.hcl"', tf_text)


if __name__ == "__main__":
    unittest.main()
