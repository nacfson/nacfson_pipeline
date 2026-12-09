import re
import unittest
from pathlib import Path

import yaml

REPO_ROOT = Path(__file__).resolve().parents[2]
OCI_LINK = REPO_ROOT / "clusters" / "gke" / "oci-link"
POLICIES = REPO_ROOT / "deploy" / "platform" / "vault" / "policies"
VAULT_NETPOL = REPO_ROOT / "deploy" / "platform" / "vault" / "network-policy.yaml"
ROLES_TF = REPO_ROOT / "infra" / "vault" / "roles.tf"
RUNBOOK = REPO_ROOT / "docs" / "operations-runbook.md"
GOVERNANCE_VAP = REPO_ROOT / "deploy" / "platform" / "governance" / "manual-change-policy.yaml"
KEYGEN_GO = REPO_ROOT / "services" / "wg-slot-agent" / "cmd" / "wg-slot-agent" / "keygen.go"


def policy_blocks(name: str) -> dict[str, set[str]]:
    text = (POLICIES / name).read_text(encoding="utf-8")
    return {
        path: set(re.findall(r'"([a-z]+)"', caps))
        for path, caps in re.findall(r'path\s+"([^"]+)"\s*\{\s*capabilities\s*=\s*\[([^\]]*)\]\s*\}', text)
    }


def docs(path: Path) -> list[dict]:
    return [d for d in yaml.safe_load_all(path.read_text(encoding="utf-8")) if d]


def by_kind_name(items: list[dict], kind: str, name: str) -> dict:
    return next(d for d in items if d.get("kind") == kind and d["metadata"]["name"] == name)


class SlotKeyPolicyTest(unittest.TestCase):
    def test_keygen_policy_is_create_read_on_slot_paths_only(self):
        self.assertEqual(policy_blocks("wg-slot-keygen.hcl"), {"kv/data/wireguard/gke/+": {"create", "read"}})

    def test_broker_policy_cannot_reach_slot_keys(self):
        self.assertEqual(
            policy_blocks("wireguard-keys.hcl"),
            {"kv/data/wireguard/+": {"create", "read", "update"}, "kv/data/wireguard/gke/*": {"deny"}},
        )

    def test_role_binds_keygen_service_account_to_keygen_policy(self):
        text = ROLES_TF.read_text(encoding="utf-8")
        self.assertRegex(
            text,
            r'"wg-slot-keygen"\s*=\s*\{\s*service_account\s*=\s*"wg-slot-keygen"\s*namespace\s*=\s*"oci-link"\s*policy\s*=\s*"wg-slot-keygen"\s*\}',
        )


class SlotKeyManifestTest(unittest.TestCase):
    def test_keygen_job_points_at_openbao_and_names_its_pod(self):
        job = by_kind_name(docs(OCI_LINK / "keygen-job.yaml"), "Job", "wg-slot-keygen")
        spec = job["spec"]["template"]["spec"]
        self.assertEqual(spec["serviceAccountName"], "wg-slot-keygen")
        self.assertIs(spec["automountServiceAccountToken"], True)
        env = {e["name"]: e for e in spec["containers"][0]["env"]}
        self.assertEqual(env["OPENBAO_ADDR"]["value"], "http://openbao-service.vault.svc:8200")
        self.assertEqual(env["OPENBAO_ROLE"]["value"], "wg-slot-keygen")
        self.assertEqual(env["OPENBAO_KV_PREFIX"]["value"], "kv/data/wireguard/gke")
        self.assertEqual(env["POD_NAME"]["valueFrom"]["fieldRef"]["fieldPath"], "metadata.name")
        self.assertFalse(any("secretKeyRef" in str(e) for e in env.values()))

    def test_keygen_role_may_create_events(self):
        role = by_kind_name(docs(OCI_LINK / "rbac.yaml"), "Role", "wg-slot-keygen")
        self.assertIn({"apiGroups": [""], "resources": ["events"], "verbs": ["create"]}, role["rules"])

    def test_gitops_admission_policy_lets_keygen_create_events_only(self):
        vap = by_kind_name(docs(GOVERNANCE_VAP), "ValidatingAdmissionPolicy", "gitops-managed-namespaces")
        expr = vap["spec"]["validations"][0]["expression"]
        start = expr.index("'system:serviceaccount:oci-link:wg-slot-keygen'")
        clause = expr[start : expr.index("'cc-kafka-runner@", start)]
        self.assertIn("request.namespace == 'oci-link'", clause)
        self.assertIn("request.resource.resource == 'events' && request.operation == 'CREATE'", clause)
        self.assertIn("request.name == 'wg-slot-keys'", clause)
        self.assertIn("request.name == 'wg-slot-public'", clause)
        self.assertNotIn("DELETE", clause)

    def test_keygen_egress_reaches_only_openbao_and_dns(self):
        policy = by_kind_name(docs(OCI_LINK / "network-policy.yaml"), "NetworkPolicy", "wg-slot-keygen-openbao")
        self.assertEqual(policy["spec"]["podSelector"], {"matchLabels": {"app.kubernetes.io/name": "wg-slot-keygen"}})
        self.assertEqual(policy["spec"]["policyTypes"], ["Egress"])
        rules = policy["spec"]["egress"]
        self.assertEqual(len(rules), 2)
        openbao, dns = rules
        self.assertEqual(openbao["to"][0]["namespaceSelector"]["matchLabels"], {"kubernetes.io/metadata.name": "vault"})
        self.assertEqual(openbao["to"][0]["podSelector"]["matchLabels"], {"app.kubernetes.io/name": "openbao"})
        self.assertEqual(openbao["ports"], [{"protocol": "TCP", "port": 8200}])
        self.assertEqual(dns["to"][0]["namespaceSelector"]["matchLabels"], {"kubernetes.io/metadata.name": "kube-system"})
        self.assertEqual({p["port"] for p in dns["ports"]}, {53})
        self.assertNotIn("ipBlock", yaml.dump(policy))

    def test_openbao_ingress_admits_only_keygen_pods_from_oci_link(self):
        policy = by_kind_name(docs(VAULT_NETPOL), "NetworkPolicy", "openbao-ingress-policy")
        oci_rules = [r for r in policy["spec"]["ingress"] if "oci-link" in yaml.dump(r)]
        self.assertEqual(len(oci_rules), 1)
        peer = oci_rules[0]["from"]
        self.assertEqual(len(peer), 1)
        self.assertEqual(peer[0]["namespaceSelector"]["matchLabels"], {"kubernetes.io/metadata.name": "oci-link"})
        self.assertEqual(peer[0]["podSelector"]["matchLabels"], {"app.kubernetes.io/name": "wg-slot-keygen"})
        self.assertEqual(oci_rules[0]["ports"], [{"protocol": "TCP", "port": 8200}])

    def test_committed_slot_pool_never_sets_bootstrap(self):
        kustomization = yaml.safe_load((OCI_LINK / "kustomization.yaml").read_text(encoding="utf-8"))
        pool = next(g for g in kustomization["configMapGenerator"] if g["name"] == "wg-slot-pool")
        self.assertFalse(any(str(lit).startswith("bootstrap") for lit in pool.get("literals", [])))
        self.assertNotIn("files", pool)

    def test_keygen_refusal_message_names_the_recovery_steps(self):
        text = KEYGEN_GO.read_text(encoding="utf-8")
        self.assertIn("restore the OpenBao snapshot", text)
        self.assertIn('bootstrap: \\"true\\"', text)


class SlotKeyRunbookTest(unittest.TestCase):
    def test_runbook_documents_slot_key_restore(self):
        text = RUNBOOK.read_text(encoding="utf-8")
        for needle in (
            "kv/data/wireguard/gke/slot-<n>",
            "wg-slot-keygen",
            "bootstrap=true",
            "SlotKeyConflict",
            "OpenBaoUnavailable",
            "Raft snapshot",
        ):
            self.assertIn(needle, text)


if __name__ == "__main__":
    unittest.main()
