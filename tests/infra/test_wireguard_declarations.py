import base64
import importlib.util
import json
import os
import re
import shutil
import stat
import subprocess
import sys
import tempfile
import tomllib
import unittest
from pathlib import Path

import yaml

REPO_ROOT = Path(__file__).resolve().parents[2]
DECL_SCRIPT = REPO_ROOT / "scripts" / "ci" / "wireguard-declarations.py"
SYNC_SCRIPT = REPO_ROOT / "scripts" / "ops" / "wg-sync.py"
RELOAD_SCRIPT = REPO_ROOT / "infra" / "oci" / "ansible" / "roles" / "wireguard" / "files" / "wg-reload-sync"
WG_CONF_J2 = REPO_ROOT / "infra" / "oci" / "ansible" / "roles" / "wireguard" / "templates" / "wg0.conf.j2"
NFTABLES_J2 = REPO_ROOT / "infra" / "oci" / "ansible" / "roles" / "base" / "templates" / "nftables.conf.j2"
WG_TASKS = REPO_ROOT / "infra" / "oci" / "ansible" / "roles" / "wireguard" / "tasks" / "main.yml"
EXPORT_TASK = REPO_ROOT / "infra" / "oci" / "ansible" / "roles" / "wireguard" / "tasks" / "export-pubkey.yml"
GITLEAKS_TOML = REPO_ROOT / ".gitleaks.toml"
PRE_COMMIT = REPO_ROOT / ".githooks" / "pre-commit"


def load_module(name: str, path: Path):
    spec = importlib.util.spec_from_file_location(name, path)
    assert spec is not None and spec.loader is not None
    mod = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(mod)
    return mod


DECL = load_module("wireguard_declarations", DECL_SCRIPT)
SYNC = load_module("wg_sync", SYNC_SCRIPT)


def fake_wg_key(byte_val: int) -> str:
    return base64.b64encode(bytes([byte_val]) * 32).decode("ascii")


def find_jinja_python() -> Path | None:
    try:
        import jinja2
        _ = jinja2
        return Path(sys.executable)
    except ImportError:
        pass
    ansible_bin = shutil.which("ansible-playbook")
    if ansible_bin:
        candidate = Path(ansible_bin).resolve().parent / "python"
        if candidate.exists():
            return candidate
    return None


def copy_minimal_repo(dst: Path) -> None:
    for rel in (
        "infra/wireguard/peers.yaml",
        "infra/kafka/cluster.yaml",
        "clusters/gke/oci-link/kustomization.yaml",
        "clusters/gke/oci-link/wg-peers.json",
        "infra/oci/ansible/group_vars/all/wireguard.generated.yml",
    ):
        src = REPO_ROOT / rel
        target = dst / rel
        target.parent.mkdir(parents=True, exist_ok=True)
        target.write_text(src.read_text(encoding="utf-8"), encoding="utf-8")


class WireGuardDeclarationsTests(unittest.TestCase):
    def test_repo_check_and_idempotent_render(self):
        brokers, slots, ops = DECL.check_all(REPO_ROOT)
        self.assertEqual(brokers, 3)
        self.assertEqual(slots, 4)
        self.assertEqual(ops, 0)
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            copy_minimal_repo(root)
            before_gke = (root / DECL.WG_PEERS_OUT).read_text(encoding="utf-8")
            before_ans = (root / DECL.ANSIBLE_OUT).read_text(encoding="utf-8")
            DECL.render_targets(root, "all")
            self.assertEqual((root / DECL.WG_PEERS_OUT).read_text(encoding="utf-8"), before_gke)
            self.assertEqual((root / DECL.ANSIBLE_OUT).read_text(encoding="utf-8"), before_ans)

    def test_rejects_private_key_fields_and_bad_keys(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            copy_minimal_repo(root)
            peers_path = root / DECL.DECLARATIONS
            doc = yaml.safe_load(peers_path.read_text(encoding="utf-8"))
            doc["brokers"][0]["private_key"] = fake_wg_key(99)
            peers_path.write_text(yaml.safe_dump(doc, sort_keys=False), encoding="utf-8")
            with self.assertRaisesRegex(DECL.WireGuardDeclarationError, "forbidden key field"):
                DECL.load_and_validate(root)

            del doc["brokers"][0]["private_key"]
            doc["brokers"][0]["public_key"] = "not-a-valid-key"
            peers_path.write_text(yaml.safe_dump(doc, sort_keys=False), encoding="utf-8")
            with self.assertRaisesRegex(DECL.WireGuardDeclarationError, "invalid base64"):
                DECL.load_and_validate(root)

    def test_rejects_duplicate_keys_and_cidr_violations(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            copy_minimal_repo(root)
            peers_path = root / DECL.DECLARATIONS
            doc = yaml.safe_load(peers_path.read_text(encoding="utf-8"))
            doc["gke_slots"][1]["public_key"] = doc["gke_slots"][0]["public_key"]
            peers_path.write_text(yaml.safe_dump(doc, sort_keys=False), encoding="utf-8")
            with self.assertRaisesRegex(DECL.WireGuardDeclarationError, "duplicate public_key"):
                DECL.load_and_validate(root)

            doc = yaml.safe_load((REPO_ROOT / DECL.DECLARATIONS).read_text(encoding="utf-8"))
            doc["brokers"][1]["roles"] = ["kafka", "obs_ui"]
            doc["operators"] = [{"name": "laptop", "address": "10.201.0.5/32", "public_key": fake_wg_key(55)}]
            peers_path.write_text(yaml.safe_dump(doc, sort_keys=False), encoding="utf-8")
            with self.assertRaisesRegex(DECL.WireGuardDeclarationError, "10.201.1.0/28"):
                DECL.load_and_validate(root)

    def test_role_based_obs_ui_and_jinja_templates(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            copy_minimal_repo(root)
            peers_path = root / DECL.DECLARATIONS
            doc = yaml.safe_load(peers_path.read_text(encoding="utf-8"))
            doc["brokers"][1]["roles"] = ["kafka", "obs_ui"]
            doc["operators"] = [{"name": "laptop", "address": "10.201.1.1/32", "public_key": fake_wg_key(42)}]
            peers_path.write_text(yaml.safe_dump(doc, sort_keys=False), encoding="utf-8")
            DECL.render_targets(root, "all")
            rendered = yaml.safe_load((root / DECL.ANSIBLE_OUT).read_text(encoding="utf-8"))
            self.assertEqual(rendered["wireguard_obs_ui_hosts"], ["a1-2"])
            self.assertEqual(rendered["wireguard_operator_ports_by_host"], {"a1-2": [3000]})

            jpy = find_jinja_python()
            if jpy is not None:
                script = (
                    "import json, sys, yaml\n"
                    "from pathlib import Path\n"
                    "from jinja2 import Template\n"
                    "vars_doc = yaml.safe_load(Path(sys.argv[1]).read_text())\n"
                    "wg_tmpl = Template(Path(sys.argv[2]).read_text())\n"
                    "nft_tmpl = Template(Path(sys.argv[3]).read_text())\n"
                    "hosts = {'a1-1': '10.200.0.11', 'a1-2': '10.200.0.12'}\n"
                    "out = {}\n"
                    "for h, ip in hosts.items():\n"
                    "    ctx = dict(vars_doc, inventory_hostname=h, ansible_host=ip, kafka_client_port=9092, kafka_controller_port=9093, kafka_vcn_cidr='10.200.0.0/24', groups={'brokers': ['a1-1', 'a1-2', 'micro-1']})\n"
                    "    out[h] = {'wg': wg_tmpl.render(**ctx), 'nft': nft_tmpl.render(**ctx)}\n"
                    "print(json.dumps(out))\n"
                )
                res = subprocess.run(
                    [str(jpy), "-c", script, str(root / DECL.ANSIBLE_OUT), str(WG_CONF_J2), str(NFTABLES_J2)],
                    capture_output=True,
                    text=True,
                    check=True,
                )
                rendered_hosts = json.loads(res.stdout)
                self.assertIn(fake_wg_key(42), rendered_hosts["a1-2"]["wg"])
                self.assertNotIn(fake_wg_key(42), rendered_hosts["a1-1"]["wg"])
                self.assertIn("ip saddr 10.201.1.0/28 ip daddr 10.200.0.12 tcp dport 3000 accept", rendered_hosts["a1-2"]["nft"])
                self.assertNotIn("3000", rendered_hosts["a1-1"]["nft"])


class WireGuardReloadSyncTests(unittest.TestCase):
    def _make_stub(self, bin_dir: Path, name: str, body: str) -> None:
        path = bin_dir / name
        path.write_text("#!/usr/bin/env bash\nset -euo pipefail\n" + body, encoding="utf-8")
        path.chmod(stat.S_IRWXU)

    def test_wg_reload_sync_injects_private_key_when_up_and_starts_when_down(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            bin_dir = root / "bin"
            bin_dir.mkdir()
            log_file = root / "calls.log"
            synced_conf = root / "synced.conf"
            key_file = root / "private.key"
            conf_file = root / "wg0.conf"
            priv_key = fake_wg_key(77)
            key_file.write_text(priv_key + "\n", encoding="utf-8")
            conf_file.write_text(
                "[Interface]\nListenPort = 51820\nPostUp = wg set %i private-key /etc/wireguard/private.key\n\n[Peer]\nPublicKey = "
                + fake_wg_key(10)
                + "\nAllowedIPs = 10.201.0.1/32\n",
                encoding="utf-8",
            )

            self._make_stub(bin_dir, "wg-quick", 'echo "wg-quick $*" >> "$STUB_LOG"\ngrep -v "^PostUp" "$2"\n')
            self._make_stub(
                bin_dir,
                "wg",
                'echo "wg $1 $2" >> "$STUB_LOG"\ncat "$3" > "$SYNCED_OUT"\n',
            )
            self._make_stub(bin_dir, "systemctl", 'echo "systemctl $*" >> "$STUB_LOG"\n')

            self._make_stub(bin_dir, "ip", 'echo "ip $*" >> "$STUB_LOG"\nexit 0\n')
            env = {
                **os.environ,
                "PATH": f"{bin_dir}:{os.environ['PATH']}",
                "WG_IFACE": "wg0",
                "WG_CONF": str(conf_file),
                "WG_KEY_FILE": str(key_file),
                "STUB_LOG": str(log_file),
                "SYNCED_OUT": str(synced_conf),
            }
            res_up = subprocess.run([str(RELOAD_SCRIPT)], env=env, capture_output=True, text=True, check=True)
            self.assertEqual(res_up.returncode, 0)
            synced_text = synced_conf.read_text(encoding="utf-8")
            self.assertIn(f"PrivateKey = {priv_key}", synced_text)
            self.assertEqual(synced_text.count("[Interface]"), 1)
            self.assertNotIn("PostUp", synced_text)
            calls_up = log_file.read_text(encoding="utf-8")
            self.assertIn("wg syncconf wg0", calls_up)
            self.assertNotIn("systemctl start", calls_up)

            log_file.unlink()
            self._make_stub(bin_dir, "ip", 'echo "ip $*" >> "$STUB_LOG"\nexit 1\n')
            res_down = subprocess.run([str(RELOAD_SCRIPT)], env=env, capture_output=True, text=True, check=True)
            self.assertEqual(res_down.returncode, 0)
            calls_down = log_file.read_text(encoding="utf-8")
            self.assertIn("systemctl start wg-quick@wg0", calls_down)
            self.assertNotIn("wg syncconf", calls_down)


class AnsibleGuardsAndSyncCliTests(unittest.TestCase):
    def test_rotation_single_broker_guard_and_fail_closed_pretasks(self):
        tasks = yaml.safe_load(WG_TASKS.read_text(encoding="utf-8"))
        assert_tasks = [t for t in tasks if isinstance(t, dict) and "ansible.builtin.assert" in t]
        self.assertTrue(any("ansible_play_hosts_all | length == 1" in str(t) for t in assert_tasks))
        self.assertTrue(any("wireguard_rotate_key" in str(t) for t in assert_tasks))
        for pb in ("site.yml", "rebuild-node.yml", "replace-controller.yml"):
            text = (REPO_ROOT / "infra" / "oci" / "ansible" / pb).read_text(encoding="utf-8")
            self.assertIn("wireguard_slots | default([]) | length", text, pb)
            self.assertIn("ubuntu_ssh_authorized_keys | default([]) | length", text, pb)

    def test_export_pubkey_serial_merge_preserves_other_brokers(self):
        tasks = yaml.safe_load(EXPORT_TASK.read_text(encoding="utf-8"))
        py_script = tasks[0]["ansible.builtin.command"]["argv"][2]
        with tempfile.TemporaryDirectory() as tmp:
            out_file = Path(tmp) / "build" / "wg-pubkeys.json"
            subprocess.run([sys.executable, "-c", py_script, str(out_file), "a1-1", fake_wg_key(1)], check=True)
            subprocess.run([sys.executable, "-c", py_script, str(out_file), "a1-2", fake_wg_key(2)], check=True)
            data = json.loads(out_file.read_text(encoding="utf-8"))
            self.assertEqual(data, {"a1-1": fake_wg_key(1), "a1-2": fake_wg_key(2)})

    def test_wg_sync_cli_workflows(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            copy_minimal_repo(root)

            slot_cm = root / "slot-cm.json"
            new_slot0 = fake_wg_key(88)
            slot_cm.write_text(
                json.dumps({
                    "data": {
                        "slot-0.pub": new_slot0,
                        "slot-1.pub": fake_wg_key(11),
                        "slot-2.pub": fake_wg_key(12),
                        "slot-3.pub": fake_wg_key(13),
                    }
                }),
                encoding="utf-8",
            )
            self.assertEqual(SYNC.main(["--root", str(root), "sync-gke", "--from-file", str(slot_cm)]), 0)
            self.assertEqual(SYNC.main(["--root", str(root), "pre-ansible", "--skip-git-check", "--from-file", str(slot_cm)]), 0)

            pubkeys_file = root / "pubkeys.json"
            new_a1_1 = fake_wg_key(91)
            pubkeys_file.write_text(json.dumps({"a1-1": new_a1_1}), encoding="utf-8")
            self.assertEqual(SYNC.main(["--root", str(root), "sync-oci", "--pubkeys-file", str(pubkeys_file)]), 0)
            peers_json = json.loads((root / DECL.WG_PEERS_OUT).read_text(encoding="utf-8"))
            self.assertEqual(peers_json[0]["publicKey"], new_a1_1)
            self.assertEqual(peers_json[0]["endpoint"], "158.180.95.47:51820")

            tf_file = root / "tf.json"
            tf_file.write_text(json.dumps({"a1-1": "203.0.113.10"}), encoding="utf-8")
            self.assertEqual(
                SYNC.main(["--root", str(root), "sync-oci", "--pubkeys-file", str(pubkeys_file), "--tf-output-file", str(tf_file)]),
                0,
            )
            peers_json = json.loads((root / DECL.WG_PEERS_OUT).read_text(encoding="utf-8"))
            self.assertEqual(peers_json[0]["endpoint"], "203.0.113.10:51820")

            peers_doc = yaml.safe_load((root / DECL.DECLARATIONS).read_text(encoding="utf-8"))
            peers_doc["brokers"][0]["roles"] = ["kafka", "obs_ui"]
            (root / DECL.DECLARATIONS).write_text(yaml.safe_dump(peers_doc, sort_keys=False), encoding="utf-8")
            DECL.render_targets(root, "all")

            key_dir = root / "op-keys"
            key_dir.mkdir()
            (key_dir / "laptop.key").write_text(fake_wg_key(61) + "\n", encoding="utf-8")
            op_pub = fake_wg_key(62)
            out_conf = root / "laptop.conf"
            self.assertEqual(
                SYNC.main([
                    "--root", str(root),
                    "operator", "enroll",
                    "--name", "laptop",
                    "--key-dir", str(key_dir),
                    "--pubkey", op_pub,
                    "--out-conf", str(out_conf),
                ]),
                0,
            )
            self.assertIn("Address = 10.201.1.1/32", out_conf.read_text(encoding="utf-8"))
            self.assertIn(f"PublicKey = {new_a1_1}", out_conf.read_text(encoding="utf-8"))

            self.assertEqual(
                SYNC.main([
                    "--root", str(root),
                    "operator", "refresh",
                    "--name", "laptop",
                    "--key-dir", str(key_dir),
                    "--out-conf", str(out_conf),
                ]),
                0,
            )
            self.assertEqual(SYNC.main(["--root", str(root), "operator", "revoke", "--name", "laptop"]), 0)
            after_doc = yaml.safe_load((root / DECL.DECLARATIONS).read_text(encoding="utf-8"))
            self.assertEqual(after_doc["operators"], [])


class SecretScannerAllowlistTests(unittest.TestCase):
    def test_gitleaks_toml_scopes_public_keys_strictly(self):
        cfg = tomllib.loads(GITLEAKS_TOML.read_text(encoding="utf-8"))
        allowlists = cfg.get("allowlists", [])
        self.assertGreaterEqual(len(allowlists), 3)
        ssh_rule = next(a for a in allowlists if "SSH public keys" in a.get("description", ""))
        wg_rule = next(a for a in allowlists if "WireGuard public keys" in a.get("description", ""))

        for rule in (ssh_rule, wg_rule):
            self.assertEqual(rule.get("condition"), "AND")
            self.assertEqual(rule.get("regexTarget"), "line")
            self.assertTrue(rule.get("paths"))
            self.assertTrue(rule.get("regexes"))

        ssh_regexes = [re.compile(r) for r in ssh_rule["regexes"]]
        self.assertEqual(len(ssh_regexes), 2)
        ssh_file_text = (REPO_ROOT / "infra" / "oci" / "ansible" / "group_vars" / "all" / "ssh_authorized_keys.yml").read_text(encoding="utf-8")
        blob_lines = [line for line in ssh_file_text.splitlines() if "AAAAB3NzaC1yc2E" in line]
        self.assertGreaterEqual(len(blob_lines), 1)
        for line in blob_lines:
            self.assertTrue(any(rx.search(line) for rx in ssh_regexes), line)
        single_line_ed = "  - ssh-ed25519 AAAAC3NzaC1lZDI1NTE5AAAAIMockKeyDataHere1234567890 operator-1"
        self.assertTrue(any(rx.search(single_line_ed) for rx in ssh_regexes))
        self.assertFalse(any(rx.search("  - -----BEGIN OPENSSH PRIVATE KEY-----") for rx in ssh_regexes))
        self.assertFalse(any(rx.search("  - AIzaSyFakeToken12345678901234567890") for rx in ssh_regexes))

        wg_line_re = re.compile(wg_rule["regexes"][0])
        self.assertIsNotNone(wg_line_re.search(f"  public_key: {fake_wg_key(1)}"))
        self.assertIsNotNone(wg_line_re.search(f'  {{"name": "broker-1", "publicKey": "{fake_wg_key(1)}"}}'))
        self.assertIsNone(wg_line_re.search(f"  private_key: {fake_wg_key(1)}"))
        self.assertIsNone(wg_line_re.search(f"PrivateKey = {fake_wg_key(1)}"))

    def test_pre_commit_hook_blocks_wg_private_keys_only(self):
        import shlex

        hook_text = PRE_COMMIT.read_text(encoding="utf-8")
        line = next(
            l for l in hook_text.splitlines()
            if l.strip().startswith('check_pattern "WireGuard Private Key"')
        )
        parts = shlex.split(line.strip())
        self.assertEqual(len(parts), 3)
        ere = parts[2]
        self.assertEqual(
            subprocess.run(["grep", "-E", "-q", "-e", ere], input=f"PrivateKey = {fake_wg_key(5)}\n", text=True).returncode,
            0,
        )
        self.assertEqual(
            subprocess.run(["grep", "-E", "-q", "-e", ere], input=f'private_key: "{fake_wg_key(5)}"\n', text=True).returncode,
            0,
        )
        self.assertNotEqual(
            subprocess.run(["grep", "-E", "-q", "-e", ere], input=f"public_key: {fake_wg_key(5)}\n", text=True).returncode,
            0,
        )


if __name__ == "__main__":
    unittest.main()
