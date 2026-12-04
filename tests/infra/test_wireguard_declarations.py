import base64
import contextlib
import importlib.util
import io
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
from unittest import mock

import yaml

REPO_ROOT = Path(__file__).resolve().parents[2]
DECL_SCRIPT = REPO_ROOT / "scripts" / "ci" / "wireguard-declarations.py"
SYNC_SCRIPT = REPO_ROOT / "scripts" / "ops" / "wg-sync.py"
RELOAD_SCRIPT = REPO_ROOT / "infra" / "oci" / "ansible" / "roles" / "wireguard" / "files" / "wg-reload-sync"
WG_CONF_J2 = REPO_ROOT / "infra" / "oci" / "ansible" / "roles" / "wireguard" / "templates" / "wg0.conf.j2"
NFTABLES_J2 = REPO_ROOT / "infra" / "oci" / "ansible" / "roles" / "base" / "templates" / "nftables.conf.j2"
WG_TASKS = REPO_ROOT / "infra" / "oci" / "ansible" / "roles" / "wireguard" / "tasks" / "main.yml"
EXPORT_PLAYBOOK = REPO_ROOT / "infra" / "oci" / "ansible" / "export-wg-pubkeys.yml"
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
        declared_ops = yaml.safe_load((REPO_ROOT / DECL.DECLARATIONS).read_text(encoding="utf-8")).get("operators", [])
        self.assertEqual(brokers, 3)
        self.assertEqual(slots, 4)
        self.assertEqual(ops, len(declared_ops))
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
            doc["brokers"][0]["roles"] = ["kafka"]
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
            doc["brokers"][0]["roles"] = ["kafka"]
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
            peer1 = fake_wg_key(10)
            peer2 = fake_wg_key(11)
            conf_file.write_text(
                "[Interface]\nListenPort = 51820\nPostUp = wg set %i private-key /etc/wireguard/private.key\n\n[Peer]\nPublicKey = "
                + peer1
                + "\nAllowedIPs = 10.201.0.1/32\n\n[Peer]\nPublicKey = "
                + peer2
                + "\nAllowedIPs = 10.201.1.1/32\n",
                encoding="utf-8",
            )

            self._make_stub(bin_dir, "wg-quick", 'echo "wg-quick $*" >> "$STUB_LOG"\ngrep -v "^PostUp" "$2"\n')
            self._make_stub(
                bin_dir,
                "wg",
                'if [ "${1:-}" = "syncconf" ]; then\n'
                '  echo "wg $1 $2" >> "$STUB_LOG"\n'
                '  cat "$3" > "$SYNCED_OUT"\n'
                "  exit 0\n"
                "fi\n"
                'if [ "${1:-}" = "show" ] && [ "${3:-}" = "allowed-ips" ]; then\n'
                '  echo "wg $1 $2 $3" >> "$STUB_LOG"\n'
                '  printf "%s\\t10.201.0.1/32\\n%s\\t10.201.1.1/32\\n" "$PEER1" "$PEER2"\n'
                "  exit 0\n"
                "fi\n"
                "exit 1\n",
            )
            self._make_stub(bin_dir, "systemctl", 'echo "systemctl $*" >> "$STUB_LOG"\n')

            self._make_stub(
                bin_dir,
                "ip",
                'echo "ip $*" >> "$STUB_LOG"\n'
                'if [ "${1:-}" = "-4" ] && [ "${2:-}" = "route" ] && [ "${3:-}" = "show" ]; then\n'
                '  printf "10.201.0.1 scope link\\n10.201.1.9 scope link\\n10.200.0.0/24 proto kernel scope link\\n"\n'
                "fi\n"
                "exit 0\n",
            )
            env = {
                **os.environ,
                "PATH": f"{bin_dir}:{os.environ['PATH']}",
                "WG_IFACE": "wg0",
                "WG_CONF": str(conf_file),
                "WG_KEY_FILE": str(key_file),
                "STUB_LOG": str(log_file),
                "SYNCED_OUT": str(synced_conf),
                "PEER1": peer1,
                "PEER2": peer2,
            }
            res_up = subprocess.run([str(RELOAD_SCRIPT)], env=env, capture_output=True, text=True, check=True)
            self.assertEqual(res_up.returncode, 0)
            synced_text = synced_conf.read_text(encoding="utf-8")
            self.assertIn(f"PrivateKey = {priv_key}", synced_text)
            self.assertEqual(synced_text.count("[Interface]"), 1)
            self.assertNotIn("PostUp", synced_text)
            calls_up = log_file.read_text(encoding="utf-8")
            self.assertIn("wg syncconf wg0", calls_up)
            self.assertIn("ip -4 route replace 10.201.0.1/32 dev wg0", calls_up)
            self.assertIn("ip -4 route replace 10.201.1.1/32 dev wg0", calls_up)
            self.assertIn("ip -4 route del 10.201.1.9/32 dev wg0", calls_up)
            self.assertNotIn("ip -4 route del 10.200.0.0/24", calls_up)
            self.assertNotIn("ip -4 route del 10.201.0.1/32", calls_up)
            self.assertNotIn("systemctl start", calls_up)

            log_file.unlink()
            self._make_stub(bin_dir, "ip", 'echo "ip $*" >> "$STUB_LOG"\nexit 1\n')
            res_down = subprocess.run([str(RELOAD_SCRIPT)], env=env, capture_output=True, text=True, check=True)
            self.assertEqual(res_down.returncode, 0)
            calls_down = log_file.read_text(encoding="utf-8")
            self.assertIn("systemctl start wg-quick@wg0", calls_down)
            self.assertNotIn("wg syncconf", calls_down)


class AnsibleGuardsAndSyncCliTests(unittest.TestCase):
    def _make_wg_stub(self, bin_dir: Path, mapping: dict[str, str], genkey_out: str | None = None) -> None:
        bin_dir.mkdir(parents=True, exist_ok=True)
        cases = "\n".join(f'    "{priv}") printf "%s\\n" "{pub}" ;;' for priv, pub in mapping.items())
        genkey_block = (
            'if [ "${1:-}" = "genkey" ]; then\n'
            f'  printf "%s\\n" "{genkey_out}"\n'
            "  exit 0\n"
            "fi\n"
            if genkey_out is not None
            else ""
        )
        script = (
            "#!/usr/bin/env bash\n"
            "set -euo pipefail\n"
            f"{genkey_block}"
            'if [ "${1:-}" = "pubkey" ]; then\n'
            '  priv="$(tr -d "[:space:]")"\n'
            '  case "$priv" in\n'
            f"{cases}\n"
            '    *) echo "unknown test key" >&2; exit 1 ;;\n'
            "  esac\n"
            "  exit 0\n"
            "fi\n"
            'echo "unsupported wg subcommand: ${1:-}" >&2\n'
            "exit 1\n"
        )
        wg_path = bin_dir / "wg"
        wg_path.write_text(script, encoding="utf-8")
        wg_path.chmod(stat.S_IRWXU)

    def test_rotation_single_broker_guard_and_fail_closed_pretasks(self):
        tasks = yaml.safe_load(WG_TASKS.read_text(encoding="utf-8"))
        assert_tasks = [t for t in tasks if isinstance(t, dict) and "ansible.builtin.assert" in t]
        self.assertTrue(any("ansible_play_hosts_all | length == 1" in str(t) for t in assert_tasks))
        self.assertTrue(any("wireguard_rotate_key" in str(t) for t in assert_tasks))
        by_name = {t.get("name"): t for t in tasks if isinstance(t, dict)}
        self.assertEqual(by_name["Install zero-drop WireGuard sync helper"].get("notify"), "Restart wg0")
        self.assertEqual(by_name["Generate the VM's WireGuard key on the VM"].get("notify"), "Restart wg0")
        self.assertEqual(by_name["Rotate the VM's WireGuard key atomically when requested"].get("notify"), "Restart wg0")
        self.assertIn("groups['brokers']", str(by_name["Export broker WireGuard public key to workstation build cache"].get("when", "")))
        export_plays = yaml.safe_load(EXPORT_PLAYBOOK.read_text(encoding="utf-8"))
        self.assertEqual(export_plays[0].get("serial"), 1)
        export_tasks = yaml.safe_load(EXPORT_TASK.read_text(encoding="utf-8"))
        self.assertEqual(export_tasks[0].get("throttle"), 1)
        self.assertIn("groups['brokers']", str(export_tasks[0].get("when", "")))
        inv = yaml.safe_load((REPO_ROOT / "infra" / "oci" / "ansible" / "inventory" / "oci.yml").read_text(encoding="utf-8"))
        inv_brokers = sorted(inv["all"]["children"]["brokers"]["hosts"].keys())
        decl_brokers = sorted(b["vm"] for b in DECL.load_and_validate(REPO_ROOT)["brokers"])
        self.assertEqual(inv_brokers, decl_brokers)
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

            concurrent_file = Path(tmp) / "concurrent" / "wg-pubkeys.json"
            for round_idx in range(5):
                expected = {
                    "a1-1": fake_wg_key(10 + round_idx),
                    "a1-2": fake_wg_key(20 + round_idx),
                    "micro-1": fake_wg_key(30 + round_idx),
                }
                procs = [
                    subprocess.Popen([sys.executable, "-c", py_script, str(concurrent_file), vm, key])
                    for vm, key in expected.items()
                ]
                for proc in procs:
                    self.assertEqual(proc.wait(), 0)
                merged = json.loads(concurrent_file.read_text(encoding="utf-8"))
                self.assertEqual(merged, expected)

    def test_wg_sync_cli_workflows(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp) / "repo"
            root.mkdir()
            work_dir = Path(tmp) / "workstation"
            work_dir.mkdir()
            copy_minimal_repo(root)

            slot_cm = work_dir / "slot-cm.json"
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
            peers_doc["operators"] = []
            (root / DECL.DECLARATIONS).write_text(yaml.safe_dump(peers_doc, sort_keys=False), encoding="utf-8")
            DECL.render_targets(root, "all")

            bin_dir = work_dir / "bin"
            self._make_wg_stub(
                bin_dir,
                {
                    fake_wg_key(61): fake_wg_key(62),
                    fake_wg_key(63): fake_wg_key(64),
                },
            )
            key_dir = work_dir / "op-keys"
            key_dir.mkdir()
            (key_dir / "laptop.key").write_text(fake_wg_key(61) + "\n", encoding="utf-8")
            op_pub = fake_wg_key(62)
            out_conf = work_dir / "laptop.conf"

            with mock.patch.dict(os.environ, {"PATH": f"{bin_dir}:{os.environ['PATH']}"}):
                err_buf = io.StringIO()
                with contextlib.redirect_stderr(err_buf):
                    rc_mismatch_enroll = SYNC.main([
                        "--root", str(root),
                        "operator", "enroll",
                        "--name", "laptop",
                        "--key-dir", str(key_dir),
                        "--pubkey", fake_wg_key(64),
                        "--out-conf", str(out_conf),
                    ])
                self.assertEqual(rc_mismatch_enroll, 1)
                self.assertIn("does not match local private key", err_buf.getvalue())
                self.assertFalse(out_conf.exists())
                self.assertEqual(
                    yaml.safe_load((root / DECL.DECLARATIONS).read_text(encoding="utf-8")).get("operators", []),
                    [],
                )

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
                conf_text = out_conf.read_text(encoding="utf-8")
                self.assertIn("Address = 10.201.1.1/32", conf_text)
                self.assertIn(f"PrivateKey = {fake_wg_key(61)}", conf_text)
                self.assertIn(f"PublicKey = {new_a1_1}", conf_text)

                phone_conf = work_dir / "phone.conf"
                err_buf = io.StringIO()
                with contextlib.redirect_stderr(err_buf):
                    rc_phone_out_conf = SYNC.main([
                        "--root", str(root),
                        "operator", "enroll",
                        "--name", "phone",
                        "--key-dir", str(key_dir),
                        "--pubkey", fake_wg_key(65),
                        "--out-conf", str(phone_conf),
                    ])
                self.assertEqual(rc_phone_out_conf, 1)
                self.assertIn("requires local private key", err_buf.getvalue())
                self.assertFalse(phone_conf.exists())
                self.assertEqual(
                    [op["name"] for op in yaml.safe_load((root / DECL.DECLARATIONS).read_text(encoding="utf-8")).get("operators", [])],
                    ["laptop"],
                )

                self.assertEqual(
                    SYNC.main([
                        "--root", str(root),
                        "operator", "enroll",
                        "--name", "phone",
                        "--key-dir", str(key_dir),
                        "--pubkey", fake_wg_key(65),
                    ]),
                    0,
                )
                self.assertFalse((key_dir / "phone.conf").exists())
                self.assertFalse(phone_conf.exists())
                enrolled_ops = yaml.safe_load((root / DECL.DECLARATIONS).read_text(encoding="utf-8"))["operators"]
                self.assertEqual(
                    [(op["name"], op["address"], op["public_key"]) for op in enrolled_ops],
                    [
                        ("laptop", "10.201.1.1/32", op_pub),
                        ("phone", "10.201.1.2/32", fake_wg_key(65)),
                    ],
                )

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
                saved_conf = out_conf.read_text(encoding="utf-8")

                (key_dir / "laptop.key").write_text(fake_wg_key(63) + "\n", encoding="utf-8")
                err_buf = io.StringIO()
                with contextlib.redirect_stderr(err_buf):
                    rc_mismatch_refresh = SYNC.main([
                        "--root", str(root),
                        "operator", "refresh",
                        "--name", "laptop",
                        "--key-dir", str(key_dir),
                        "--out-conf", str(out_conf),
                    ])
                self.assertEqual(rc_mismatch_refresh, 1)
                self.assertIn("does not match declared public_key", err_buf.getvalue())
                self.assertEqual(out_conf.read_text(encoding="utf-8"), saved_conf)

            self.assertEqual(SYNC.main(["--root", str(root), "operator", "revoke", "--name", "laptop"]), 0)
            self.assertEqual(SYNC.main(["--root", str(root), "operator", "revoke", "--name", "phone"]), 0)
            after_doc = yaml.safe_load((root / DECL.DECLARATIONS).read_text(encoding="utf-8"))
            self.assertEqual(after_doc["operators"], [])

    def test_maybe_open_pr_commits_only_synced_files(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            origin = root / "origin.git"
            repo = root / "repo"
            subprocess.run(["git", "init", "--bare", str(origin)], check=True, capture_output=True)
            subprocess.run(["git", "init", "-b", "main", str(repo)], check=True, capture_output=True)
            subprocess.run(["git", "-C", str(repo), "config", "user.name", "Test User"], check=True)
            subprocess.run(["git", "-C", str(repo), "config", "user.email", "test@example.com"], check=True)
            subprocess.run(["git", "-C", str(repo), "config", "commit.gpgsign", "false"], check=True)
            subprocess.run(["git", "-C", str(repo), "config", "core.hooksPath", "/dev/null"], check=True)
            subprocess.run(["git", "-C", str(repo), "remote", "add", "origin", str(origin)], check=True)

            copy_minimal_repo(repo)
            subprocess.run(["git", "-C", str(repo), "add", "."], check=True)
            subprocess.run(["git", "-C", str(repo), "commit", "-m", "initial"], check=True, capture_output=True)
            subprocess.run(["git", "-C", str(repo), "push", "-u", "origin", "main"], check=True, capture_output=True)

            (repo / "unrelated.txt").write_text("unrelated change\n", encoding="utf-8")
            subprocess.run(["git", "-C", str(repo), "add", "unrelated.txt"], check=True)

            pubkeys_file = root / "pubkeys.json"
            pubkeys_file.write_text(json.dumps({"a1-1": fake_wg_key(95)}), encoding="utf-8")

            bin_dir = root / "bin"
            bin_dir.mkdir()
            gh_stub = bin_dir / "gh"
            gh_stub.write_text("#!/usr/bin/env bash\necho 'https://example.test/pr/1'\n", encoding="utf-8")
            gh_stub.chmod(stat.S_IRWXU)

            with mock.patch.dict(os.environ, {"PATH": f"{bin_dir}:{os.environ['PATH']}"}):
                rc = SYNC.main(["--root", str(repo), "sync-oci", "--pubkeys-file", str(pubkeys_file), "--open-pr"])
            self.assertEqual(rc, 0)
            self.assertEqual(
                subprocess.run(
                    ["git", "-C", str(repo), "rev-parse", "--abbrev-ref", "HEAD"],
                    check=True,
                    capture_output=True,
                    text=True,
                ).stdout.strip(),
                "main",
            )
            branches = subprocess.run(
                ["git", "-C", str(repo), "for-each-ref", "--format=%(refname:short)", "refs/heads/chore/wg-sync-oci-*"],
                check=True,
                capture_output=True,
                text=True,
            ).stdout.splitlines()
            self.assertEqual(len(branches), 1)
            pr_branch = branches[0]
            self.assertEqual(
                subprocess.run(["git", "-C", str(repo), "rev-parse", f"{pr_branch}^"], check=True, capture_output=True, text=True).stdout.strip(),
                subprocess.run(["git", "-C", str(repo), "rev-parse", "origin/main"], check=True, capture_output=True, text=True).stdout.strip(),
            )

            committed = subprocess.run(
                ["git", "-C", str(repo), "show", "--name-only", "--format=", pr_branch],
                check=True,
                capture_output=True,
                text=True,
            ).stdout.splitlines()
            self.assertEqual(sorted(committed), sorted([str(DECL.DECLARATIONS), str(DECL.WG_PEERS_OUT)]))
            self.assertNotIn("unrelated.txt", committed)

            still_staged = subprocess.run(
                ["git", "-C", str(repo), "diff", "--cached", "--name-only"],
                check=True,
                capture_output=True,
                text=True,
            ).stdout.splitlines()
            self.assertEqual(still_staged, ["unrelated.txt"])

    def test_maybe_open_pr_repeatable_with_unique_branches(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            origin = root / "origin.git"
            repo = root / "repo"
            subprocess.run(["git", "init", "--bare", str(origin)], check=True, capture_output=True)
            subprocess.run(["git", "init", "-b", "main", str(repo)], check=True, capture_output=True)
            subprocess.run(["git", "-C", str(repo), "config", "user.name", "Test User"], check=True)
            subprocess.run(["git", "-C", str(repo), "config", "user.email", "test@example.com"], check=True)
            subprocess.run(["git", "-C", str(repo), "config", "commit.gpgsign", "false"], check=True)
            subprocess.run(["git", "-C", str(repo), "config", "core.hooksPath", "/dev/null"], check=True)
            subprocess.run(["git", "-C", str(repo), "remote", "add", "origin", str(origin)], check=True)

            copy_minimal_repo(repo)
            subprocess.run(["git", "-C", str(repo), "add", "."], check=True)
            subprocess.run(["git", "-C", str(repo), "commit", "-m", "initial"], check=True, capture_output=True)
            subprocess.run(["git", "-C", str(repo), "push", "-u", "origin", "main"], check=True, capture_output=True)
            subprocess.run(["git", "-C", str(repo), "branch", "chore/wg-sync-oci"], check=True)

            bin_dir = root / "bin"
            bin_dir.mkdir()
            gh_log = root / "gh-calls.log"
            gh_stub = bin_dir / "gh"
            gh_stub.write_text(
                f"#!/usr/bin/env bash\nprintf '%s\\n' \"$*\" >> '{gh_log}'\necho 'https://example.test/pr/1'\n",
                encoding="utf-8",
            )
            gh_stub.chmod(stat.S_IRWXU)

            pubkeys_file = root / "pubkeys.json"
            pubkeys_file.write_text(json.dumps({"a1-1": fake_wg_key(95)}), encoding="utf-8")
            with mock.patch.dict(os.environ, {"PATH": f"{bin_dir}:{os.environ['PATH']}"}):
                self.assertEqual(
                    SYNC.main(["--root", str(repo), "sync-oci", "--pubkeys-file", str(pubkeys_file), "--open-pr"]),
                    0,
                )
            self.assertEqual(
                subprocess.run(
                    ["git", "-C", str(repo), "rev-parse", "--abbrev-ref", "HEAD"],
                    check=True,
                    capture_output=True,
                    text=True,
                ).stdout.strip(),
                "main",
            )
            oci_branches = subprocess.run(
                ["git", "-C", str(repo), "for-each-ref", "--format=%(refname:short)", "refs/heads/chore/wg-sync-oci-*"],
                check=True,
                capture_output=True,
                text=True,
            ).stdout.splitlines()
            self.assertEqual(len(oci_branches), 1)
            branch1 = oci_branches[0]
            subprocess.run(
                ["git", "-C", str(origin), "show-ref", "--verify", "--quiet", f"refs/heads/{branch1}"],
                check=True,
            )

            subprocess.run(["git", "-C", str(repo), "push", "origin", f"{branch1}:main"], check=True, capture_output=True)
            subprocess.run(["git", "-C", str(repo), "reset", "--hard", "origin/main"], check=True, capture_output=True)
            noop_out = io.StringIO()
            with contextlib.redirect_stdout(noop_out), mock.patch.dict(os.environ, {"PATH": f"{bin_dir}:{os.environ['PATH']}"}):
                self.assertEqual(
                    SYNC.main(["--root", str(repo), "sync-oci", "--pubkeys-file", str(pubkeys_file), "--open-pr"]),
                    0,
                )
            self.assertIn("skipping PR", noop_out.getvalue())
            self.assertEqual(
                subprocess.run(
                    ["git", "-C", str(repo), "rev-parse", "--abbrev-ref", "HEAD"],
                    check=True,
                    capture_output=True,
                    text=True,
                ).stdout.strip(),
                "main",
            )
            self.assertEqual(
                subprocess.run(
                    ["git", "-C", str(repo), "for-each-ref", "--format=%(refname:short)", "refs/heads/chore/wg-sync-oci-*"],
                    check=True,
                    capture_output=True,
                    text=True,
                ).stdout.splitlines(),
                [branch1],
            )

            pubkeys_file.write_text(json.dumps({"a1-1": fake_wg_key(96)}), encoding="utf-8")
            with mock.patch.dict(os.environ, {"PATH": f"{bin_dir}:{os.environ['PATH']}"}):
                self.assertEqual(
                    SYNC.main(["--root", str(repo), "sync-oci", "--pubkeys-file", str(pubkeys_file), "--open-pr"]),
                    0,
                )
            self.assertEqual(
                subprocess.run(
                    ["git", "-C", str(repo), "rev-parse", "--abbrev-ref", "HEAD"],
                    check=True,
                    capture_output=True,
                    text=True,
                ).stdout.strip(),
                "main",
            )
            oci_branches_after = subprocess.run(
                ["git", "-C", str(repo), "for-each-ref", "--format=%(refname:short)", "refs/heads/chore/wg-sync-oci-*"],
                check=True,
                capture_output=True,
                text=True,
            ).stdout.splitlines()
            self.assertEqual(len(oci_branches_after), 2)
            branch2 = next(b for b in oci_branches_after if b != branch1)
            subprocess.run(
                ["git", "-C", str(origin), "show-ref", "--verify", "--quiet", f"refs/heads/{branch2}"],
                check=True,
            )
            committed = subprocess.run(
                ["git", "-C", str(repo), "show", "--name-only", "--format=", branch2],
                check=True,
                capture_output=True,
                text=True,
            ).stdout.splitlines()
            self.assertEqual(sorted(committed), sorted([str(DECL.DECLARATIONS), str(DECL.WG_PEERS_OUT)]))

            subprocess.run(["git", "-C", str(repo), "branch", "chore/wg-sync-gke"], check=True)
            slot_cm = root / "slot-cm.json"
            gke_branches: list[str] = []
            for base_val in (71, 75):
                slot_cm.write_text(
                    json.dumps({
                        "data": {
                            "slot-0.pub": fake_wg_key(base_val),
                            "slot-1.pub": fake_wg_key(base_val + 1),
                            "slot-2.pub": fake_wg_key(base_val + 2),
                            "slot-3.pub": fake_wg_key(base_val + 3),
                        }
                    }),
                    encoding="utf-8",
                )
                with mock.patch.dict(os.environ, {"PATH": f"{bin_dir}:{os.environ['PATH']}"}):
                    self.assertEqual(
                        SYNC.main(["--root", str(repo), "sync-gke", "--from-file", str(slot_cm), "--open-pr"]),
                        0,
                    )
                self.assertEqual(
                    subprocess.run(
                        ["git", "-C", str(repo), "rev-parse", "--abbrev-ref", "HEAD"],
                        check=True,
                        capture_output=True,
                        text=True,
                    ).stdout.strip(),
                    "main",
                )
                found_gke = subprocess.run(
                    ["git", "-C", str(repo), "for-each-ref", "--format=%(refname:short)", "refs/heads/chore/wg-sync-gke-*"],
                    check=True,
                    capture_output=True,
                    text=True,
                ).stdout.splitlines()
                new_gke = [b for b in found_gke if b not in gke_branches]
                self.assertEqual(len(new_gke), 1)
                gke_branch = new_gke[0]
                subprocess.run(
                    ["git", "-C", str(origin), "show-ref", "--verify", "--quiet", f"refs/heads/{gke_branch}"],
                    check=True,
                )
                gke_branches.append(gke_branch)
            self.assertNotEqual(gke_branches[0], gke_branches[1])

            gh_calls = gh_log.read_text(encoding="utf-8")
            for expected_branch in (branch1, branch2, gke_branches[0], gke_branches[1]):
                self.assertIn(f"--base main --head {expected_branch}", gh_calls)

    def test_wg_sync_validation_failure_leaves_ssot_unchanged(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp) / "repo"
            root.mkdir()
            work_dir = Path(tmp) / "workstation"
            work_dir.mkdir()
            copy_minimal_repo(root)
            peers_doc = yaml.safe_load((root / DECL.DECLARATIONS).read_text(encoding="utf-8"))
            peers_doc["brokers"][0]["roles"] = ["kafka", "obs_ui"]
            peers_doc["operators"] = []
            (root / DECL.DECLARATIONS).write_text(yaml.dump(peers_doc, Dumper=DECL.IndentedSafeDumper, sort_keys=False), encoding="utf-8")
            DECL.render_targets(root, "all")

            before_peers = (root / DECL.DECLARATIONS).read_bytes()
            before_gke = (root / DECL.WG_PEERS_OUT).read_bytes()
            before_ans = (root / DECL.ANSIBLE_OUT).read_bytes()

            bad_slot_cm = root / "bad-slot-cm.json"
            bad_slot_cm.write_text(
                json.dumps({
                    "data": {
                        "slot-0.pub": fake_wg_key(10),
                        "slot-1.pub": fake_wg_key(11),
                        "slot-2.pub": fake_wg_key(12),
                        "slot-99.pub": fake_wg_key(88),
                    }
                }),
                encoding="utf-8",
            )
            err_buf = io.StringIO()
            with contextlib.redirect_stderr(err_buf):
                rc_gke = SYNC.main(["--root", str(root), "sync-gke", "--from-file", str(bad_slot_cm)])
            self.assertEqual(rc_gke, 1)
            self.assertEqual((root / DECL.DECLARATIONS).read_bytes(), before_peers)
            self.assertEqual((root / DECL.WG_PEERS_OUT).read_bytes(), before_gke)
            self.assertEqual((root / DECL.ANSIBLE_OUT).read_bytes(), before_ans)

            dup_slot_cm = root / "dup-slot-cm.json"
            dup_slot_cm.write_text(
                json.dumps({
                    "data": {
                        "slot-0.pub": fake_wg_key(10),
                        "slot-00.pub": fake_wg_key(11),
                        "slot-1.pub": fake_wg_key(12),
                        "slot-2.pub": fake_wg_key(13),
                    }
                }),
                encoding="utf-8",
            )
            err_buf = io.StringIO()
            with contextlib.redirect_stderr(err_buf):
                rc_dup_slot = SYNC.main(["--root", str(root), "sync-gke", "--from-file", str(dup_slot_cm)])
            self.assertEqual(rc_dup_slot, 1)
            self.assertIn("duplicate slot 0", err_buf.getvalue())
            self.assertEqual((root / DECL.DECLARATIONS).read_bytes(), before_peers)
            self.assertEqual((root / DECL.WG_PEERS_OUT).read_bytes(), before_gke)
            self.assertEqual((root / DECL.ANSIBLE_OUT).read_bytes(), before_ans)

            pubkeys_file = root / "pubkeys.json"
            pubkeys_file.write_text(json.dumps({"a1-1": fake_wg_key(91)}), encoding="utf-8")
            bad_tf_file = root / "bad-tf.json"
            bad_tf_file.write_text(json.dumps({"a1-1": "not-an-ip"}), encoding="utf-8")
            err_buf = io.StringIO()
            with contextlib.redirect_stderr(err_buf):
                rc_oci = SYNC.main([
                    "--root", str(root),
                    "sync-oci",
                    "--pubkeys-file", str(pubkeys_file),
                    "--tf-output-file", str(bad_tf_file),
                ])
            self.assertEqual(rc_oci, 1)
            self.assertEqual((root / DECL.DECLARATIONS).read_bytes(), before_peers)
            self.assertEqual((root / DECL.WG_PEERS_OUT).read_bytes(), before_gke)
            self.assertEqual((root / DECL.ANSIBLE_OUT).read_bytes(), before_ans)

            dup_pubkeys_file = root / "dup-pubkeys.json"
            dup_pubkeys_file.write_text(json.dumps({"a1-1": peers_doc["brokers"][1]["public_key"]}), encoding="utf-8")
            err_buf = io.StringIO()
            with contextlib.redirect_stderr(err_buf):
                rc_oci_dup = SYNC.main([
                    "--root", str(root),
                    "sync-oci",
                    "--pubkeys-file", str(dup_pubkeys_file),
                ])
            self.assertEqual(rc_oci_dup, 1)
            self.assertIn("duplicate public_key", err_buf.getvalue())
            self.assertEqual((root / DECL.DECLARATIONS).read_bytes(), before_peers)
            self.assertEqual((root / DECL.WG_PEERS_OUT).read_bytes(), before_gke)
            self.assertEqual((root / DECL.ANSIBLE_OUT).read_bytes(), before_ans)

            key_dir = work_dir / "op-keys"
            key_dir.mkdir()
            for bad_name in ("Bad Name!", "../evil"):
                err_buf = io.StringIO()
                with contextlib.redirect_stderr(err_buf):
                    rc_bad_name = SYNC.main([
                        "--root", str(root),
                        "operator", "enroll",
                        "--name", bad_name,
                        "--key-dir", str(key_dir),
                        "--pubkey", fake_wg_key(65),
                    ])
                self.assertEqual(rc_bad_name, 1)
                self.assertIn("invalid operator name", err_buf.getvalue())
                self.assertEqual(list(key_dir.iterdir()), [])
                self.assertEqual((root / DECL.DECLARATIONS).read_bytes(), before_peers)
                self.assertEqual((root / DECL.WG_PEERS_OUT).read_bytes(), before_gke)
                self.assertEqual((root / DECL.ANSIBLE_OUT).read_bytes(), before_ans)

            broker_pub = peers_doc["brokers"][0]["public_key"]
            err_buf = io.StringIO()
            with contextlib.redirect_stderr(err_buf):
                rc_dup_key = SYNC.main([
                    "--root", str(root),
                    "operator", "enroll",
                    "--name", "laptop",
                    "--key-dir", str(key_dir),
                    "--pubkey", broker_pub,
                ])
            self.assertEqual(rc_dup_key, 1)
            self.assertIn("duplicate public_key", err_buf.getvalue())
            self.assertEqual(list(key_dir.iterdir()), [])
            self.assertEqual((root / DECL.DECLARATIONS).read_bytes(), before_peers)
            self.assertEqual((root / DECL.WG_PEERS_OUT).read_bytes(), before_gke)
            self.assertEqual((root / DECL.ANSIBLE_OUT).read_bytes(), before_ans)

            bin_dir = work_dir / "bin"
            self._make_wg_stub(bin_dir, {fake_wg_key(61): broker_pub})
            (key_dir / "laptop.key").write_text(fake_wg_key(61) + "\n", encoding="utf-8")
            out_conf = work_dir / "laptop-dup.conf"
            err_buf = io.StringIO()
            with contextlib.redirect_stderr(err_buf), mock.patch.dict(os.environ, {"PATH": f"{bin_dir}:{os.environ['PATH']}"}):
                rc_dup_local = SYNC.main([
                    "--root", str(root),
                    "operator", "enroll",
                    "--name", "laptop",
                    "--key-dir", str(key_dir),
                    "--pubkey", broker_pub,
                    "--out-conf", str(out_conf),
                ])
            self.assertEqual(rc_dup_local, 1)
            self.assertIn("duplicate public_key", err_buf.getvalue())
            self.assertFalse(out_conf.exists())
            self.assertEqual((root / DECL.DECLARATIONS).read_bytes(), before_peers)
            self.assertEqual((root / DECL.WG_PEERS_OUT).read_bytes(), before_gke)
            self.assertEqual((root / DECL.ANSIBLE_OUT).read_bytes(), before_ans)

            unknown_pubkeys_file = root / "unknown-pubkeys.json"
            unknown_pubkeys_file.write_text(
                json.dumps({"a1-1": fake_wg_key(91), "unknown-vm": fake_wg_key(92)}),
                encoding="utf-8",
            )
            err_buf = io.StringIO()
            with contextlib.redirect_stderr(err_buf):
                rc_unknown_vm = SYNC.main([
                    "--root", str(root),
                    "sync-oci",
                    "--pubkeys-file", str(unknown_pubkeys_file),
                ])
            self.assertEqual(rc_unknown_vm, 1)
            self.assertIn("unknown broker vm", err_buf.getvalue())
            self.assertEqual((root / DECL.DECLARATIONS).read_bytes(), before_peers)
            self.assertEqual((root / DECL.WG_PEERS_OUT).read_bytes(), before_gke)
            self.assertEqual((root / DECL.ANSIBLE_OUT).read_bytes(), before_ans)

            unknown_tf_file = root / "unknown-tf.json"
            unknown_tf_file.write_text(json.dumps({"unknown-vm": "203.0.113.10"}), encoding="utf-8")
            err_buf = io.StringIO()
            with contextlib.redirect_stderr(err_buf):
                rc_unknown_tf = SYNC.main([
                    "--root", str(root),
                    "sync-oci",
                    "--pubkeys-file", str(pubkeys_file),
                    "--tf-output-file", str(unknown_tf_file),
                ])
            self.assertEqual(rc_unknown_tf, 1)
            self.assertIn("unknown broker vm", err_buf.getvalue())
            self.assertEqual((root / DECL.DECLARATIONS).read_bytes(), before_peers)
            self.assertEqual((root / DECL.WG_PEERS_OUT).read_bytes(), before_gke)
            self.assertEqual((root / DECL.ANSIBLE_OUT).read_bytes(), before_ans)

    def test_operator_enroll_protects_existing_key_without_rotate(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp) / "repo"
            root.mkdir()
            work_dir = Path(tmp) / "workstation"
            work_dir.mkdir()
            copy_minimal_repo(root)
            peers_doc = yaml.safe_load((root / DECL.DECLARATIONS).read_text(encoding="utf-8"))
            peers_doc["brokers"][0]["roles"] = ["kafka", "obs_ui"]
            peers_doc["operators"] = []
            (root / DECL.DECLARATIONS).write_text(yaml.dump(peers_doc, Dumper=DECL.IndentedSafeDumper, sort_keys=False), encoding="utf-8")
            DECL.render_targets(root, "all")

            bin_dir = work_dir / "bin"
            self._make_wg_stub(
                bin_dir,
                {
                    fake_wg_key(61): fake_wg_key(62),
                    fake_wg_key(63): fake_wg_key(64),
                    fake_wg_key(67): fake_wg_key(68),
                },
                genkey_out=fake_wg_key(67),
            )
            key_dir = work_dir / "op-keys"
            key_dir.mkdir()
            (key_dir / "laptop.key").write_text(fake_wg_key(61) + "\n", encoding="utf-8")
            conf_dir = work_dir / "conf-dir"
            conf_dir.mkdir()
            conf_dir.chmod(0o755)
            out_conf = conf_dir / "laptop.conf"

            with mock.patch.dict(os.environ, {"PATH": f"{bin_dir}:{os.environ['PATH']}"}):
                self.assertEqual(
                    SYNC.main([
                        "--root", str(root),
                        "operator", "enroll",
                        "--name", "laptop",
                        "--key-dir", str(key_dir),
                        "--out-conf", str(out_conf),
                    ]),
                    0,
                )
                self.assertEqual(stat.S_IMODE(conf_dir.stat().st_mode), 0o755)
                before_peers = (root / DECL.DECLARATIONS).read_bytes()

                self.assertEqual(
                    SYNC.main([
                        "--root", str(root),
                        "operator", "enroll",
                        "--name", "laptop",
                        "--key-dir", str(key_dir),
                        "--out-conf", str(out_conf),
                    ]),
                    0,
                )
                enrolled = yaml.safe_load((root / DECL.DECLARATIONS).read_text(encoding="utf-8"))["operators"]
                self.assertEqual(enrolled, [{"name": "laptop", "address": "10.201.1.1/32", "public_key": fake_wg_key(62)}])

                self.assertEqual(
                    SYNC.main([
                        "--root", str(root),
                        "operator", "enroll",
                        "--name", "laptop",
                        "--key-dir", str(key_dir),
                        "--out-conf", str(out_conf),
                        "--rotate",
                    ]),
                    0,
                )
                self.assertEqual((key_dir / "laptop.key").read_text(encoding="utf-8").strip(), fake_wg_key(67))
                self.assertEqual((key_dir / "laptop.pub").read_text(encoding="utf-8").strip(), fake_wg_key(68))
                auto_rotated = yaml.safe_load((root / DECL.DECLARATIONS).read_text(encoding="utf-8"))["operators"]
                self.assertEqual(auto_rotated, [{"name": "laptop", "address": "10.201.1.1/32", "public_key": fake_wg_key(68)}])
                self.assertIn(f"PrivateKey = {fake_wg_key(67)}", out_conf.read_text(encoding="utf-8"))
                before_peers = (root / DECL.DECLARATIONS).read_bytes()

                err_buf = io.StringIO()
                with contextlib.redirect_stderr(err_buf):
                    rc_rotate_mismatch = SYNC.main([
                        "--root", str(root),
                        "operator", "enroll",
                        "--name", "laptop",
                        "--key-dir", str(key_dir),
                        "--pubkey", fake_wg_key(64),
                        "--out-conf", str(out_conf),
                        "--rotate",
                    ])
                self.assertEqual(rc_rotate_mismatch, 1)
                self.assertIn("does not match local private key", err_buf.getvalue())
                self.assertEqual((key_dir / "laptop.key").read_text(encoding="utf-8").strip(), fake_wg_key(67))
                self.assertEqual((root / DECL.DECLARATIONS).read_bytes(), before_peers)

                fresh_key_dir = work_dir / "fresh-op-keys"
                fresh_key_dir.mkdir()
                err_buf = io.StringIO()
                with contextlib.redirect_stderr(err_buf):
                    rc_missing_key = SYNC.main([
                        "--root", str(root),
                        "operator", "enroll",
                        "--name", "laptop",
                        "--key-dir", str(fresh_key_dir),
                    ])
                self.assertEqual(rc_missing_key, 1)
                self.assertIn("--rotate", err_buf.getvalue())
                self.assertEqual(list(fresh_key_dir.iterdir()), [])
                self.assertEqual((root / DECL.DECLARATIONS).read_bytes(), before_peers)

                err_buf = io.StringIO()
                with contextlib.redirect_stderr(err_buf):
                    rc_mismatch_pub = SYNC.main([
                        "--root", str(root),
                        "operator", "enroll",
                        "--name", "laptop",
                        "--key-dir", str(fresh_key_dir),
                        "--pubkey", fake_wg_key(64),
                    ])
                self.assertEqual(rc_mismatch_pub, 1)
                self.assertIn("--rotate", err_buf.getvalue())
                self.assertEqual((root / DECL.DECLARATIONS).read_bytes(), before_peers)

                (key_dir / "laptop.key").write_text(fake_wg_key(63) + "\n", encoding="utf-8")
                err_buf = io.StringIO()
                with contextlib.redirect_stderr(err_buf):
                    rc_different_local = SYNC.main([
                        "--root", str(root),
                        "operator", "enroll",
                        "--name", "laptop",
                        "--key-dir", str(key_dir),
                        "--out-conf", str(out_conf),
                    ])
                self.assertEqual(rc_different_local, 1)
                self.assertIn("--rotate", err_buf.getvalue())
                self.assertEqual((root / DECL.DECLARATIONS).read_bytes(), before_peers)

                self.assertEqual(
                    SYNC.main([
                        "--root", str(root),
                        "operator", "enroll",
                        "--name", "laptop",
                        "--key-dir", str(key_dir),
                        "--pubkey", fake_wg_key(64),
                        "--out-conf", str(out_conf),
                        "--rotate",
                    ]),
                    0,
                )
                rotated = yaml.safe_load((root / DECL.DECLARATIONS).read_text(encoding="utf-8"))["operators"]
                self.assertEqual(rotated, [{"name": "laptop", "address": "10.201.1.1/32", "public_key": fake_wg_key(64)}])
                self.assertIn(f"PrivateKey = {fake_wg_key(63)}", out_conf.read_text(encoding="utf-8"))

    def test_operator_guards_repo_root_private_key_and_relative_from_file(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp) / "repo"
            root.mkdir()
            work_dir = Path(tmp) / "workstation"
            work_dir.mkdir()
            copy_minimal_repo(root)
            peers_doc = yaml.safe_load((root / DECL.DECLARATIONS).read_text(encoding="utf-8"))
            peers_doc["brokers"][0]["roles"] = ["kafka", "obs_ui"]
            peers_doc["operators"] = []
            (root / DECL.DECLARATIONS).write_text(yaml.dump(peers_doc, Dumper=DECL.IndentedSafeDumper, sort_keys=False), encoding="utf-8")
            DECL.render_targets(root, "all")

            bin_dir = work_dir / "bin"
            self._make_wg_stub(
                bin_dir,
                {
                    fake_wg_key(61): fake_wg_key(62),
                    fake_wg_key(63): fake_wg_key(64),
                },
                genkey_out=fake_wg_key(63),
            )
            in_repo_key_dir = root / "infra" / "wireguard"
            before_wg_files = sorted(p.name for p in in_repo_key_dir.iterdir())
            before_peers = (root / DECL.DECLARATIONS).read_bytes()

            with mock.patch.dict(os.environ, {"PATH": f"{bin_dir}:{os.environ['PATH']}"}):
                err_buf = io.StringIO()
                with contextlib.redirect_stderr(err_buf):
                    rc_in_repo_dir = SYNC.main([
                        "--root", str(root),
                        "operator", "enroll",
                        "--name", "laptop",
                        "--key-dir", str(in_repo_key_dir),
                    ])
                self.assertEqual(rc_in_repo_dir, 1)
                self.assertIn("must be outside repository root", err_buf.getvalue())
                self.assertEqual(sorted(p.name for p in in_repo_key_dir.iterdir()), before_wg_files)
                self.assertEqual((root / DECL.DECLARATIONS).read_bytes(), before_peers)

                key_dir = work_dir / "op-keys"
                key_dir.mkdir()
                in_repo_conf = root / "laptop.conf"
                err_buf = io.StringIO()
                with contextlib.redirect_stderr(err_buf):
                    rc_in_repo_conf = SYNC.main([
                        "--root", str(root),
                        "operator", "enroll",
                        "--name", "laptop",
                        "--key-dir", str(key_dir),
                        "--out-conf", str(in_repo_conf),
                    ])
                self.assertEqual(rc_in_repo_conf, 1)
                self.assertIn("must be outside repository root", err_buf.getvalue())
                self.assertFalse(in_repo_conf.exists())
                self.assertEqual((root / DECL.DECLARATIONS).read_bytes(), before_peers)

                symlink_dir = work_dir / "repo-link"
                symlink_dir.symlink_to(in_repo_key_dir)
                err_buf = io.StringIO()
                with contextlib.redirect_stderr(err_buf):
                    rc_symlink = SYNC.main([
                        "--root", str(root),
                        "operator", "enroll",
                        "--name", "laptop",
                        "--key-dir", str(symlink_dir),
                    ])
                self.assertEqual(rc_symlink, 1)
                self.assertIn("must be outside repository root", err_buf.getvalue())
                self.assertEqual(sorted(p.name for p in in_repo_key_dir.iterdir()), before_wg_files)
                self.assertEqual((root / DECL.DECLARATIONS).read_bytes(), before_peers)

                (key_dir / "laptop.key").write_text(fake_wg_key(61) + "\n", encoding="utf-8")
                out_conf = work_dir / "laptop.conf"
                self.assertEqual(
                    SYNC.main([
                        "--root", str(root),
                        "operator", "enroll",
                        "--name", "laptop",
                        "--key-dir", str(key_dir),
                        "--out-conf", str(out_conf),
                    ]),
                    0,
                )
                enrolled_peers = (root / DECL.DECLARATIONS).read_bytes()

                err_buf = io.StringIO()
                with contextlib.redirect_stderr(err_buf):
                    rc_refresh_dir = SYNC.main([
                        "--root", str(root),
                        "operator", "refresh",
                        "--name", "laptop",
                        "--key-dir", str(root / "op-keys"),
                    ])
                self.assertEqual(rc_refresh_dir, 1)
                self.assertIn("must be outside repository root", err_buf.getvalue())

                err_buf = io.StringIO()
                with contextlib.redirect_stderr(err_buf):
                    rc_refresh_conf = SYNC.main([
                        "--root", str(root),
                        "operator", "refresh",
                        "--name", "laptop",
                        "--key-dir", str(key_dir),
                        "--out-conf", str(in_repo_conf),
                    ])
                self.assertEqual(rc_refresh_conf, 1)
                self.assertIn("must be outside repository root", err_buf.getvalue())
                self.assertFalse(in_repo_conf.exists())

                for argv in (
                    [
                        "--root", str(root),
                        "operator", "enroll",
                        "--name", "phone",
                        "--key-dir", str(key_dir),
                        "--pubkey", fake_wg_key(61),
                    ],
                    [
                        "--root", str(root),
                        "operator", "enroll",
                        "--name", "laptop",
                        "--key-dir", str(key_dir),
                        "--pubkey", fake_wg_key(61),
                    ],
                    [
                        "--root", str(root),
                        "operator", "enroll",
                        "--name", "laptop",
                        "--key-dir", str(key_dir),
                        "--pubkey", fake_wg_key(61),
                        "--rotate",
                    ],
                ):
                    err_buf = io.StringIO()
                    with contextlib.redirect_stderr(err_buf):
                        rc_priv_as_pub = SYNC.main(argv)
                    self.assertEqual(rc_priv_as_pub, 1)
                    self.assertIn("private key material", err_buf.getvalue())
                    self.assertEqual((root / DECL.DECLARATIONS).read_bytes(), enrolled_peers)

                err_buf = io.StringIO()
                with contextlib.redirect_stderr(err_buf):
                    rc_same_rotate = SYNC.main([
                        "--root", str(root),
                        "operator", "enroll",
                        "--name", "laptop",
                        "--key-dir", str(key_dir),
                        "--pubkey", fake_wg_key(62),
                        "--rotate",
                    ])
                self.assertEqual(rc_same_rotate, 1)
                self.assertIn("matches existing public_key", err_buf.getvalue())
                self.assertEqual((root / DECL.DECLARATIONS).read_bytes(), enrolled_peers)

                sibling_key_dir = Path(tmp) / "repo-keys"
                self.assertEqual(
                    SYNC.main([
                        "--root", str(root),
                        "operator", "enroll",
                        "--name", "sibling",
                        "--key-dir", str(sibling_key_dir),
                    ]),
                    0,
                )
                self.assertTrue((sibling_key_dir / "sibling.key").exists())

            (root / "slots.json").write_text(
                json.dumps({
                    "data": {
                        "slot-0.pub": fake_wg_key(88),
                        "slot-1.pub": fake_wg_key(11),
                        "slot-2.pub": fake_wg_key(12),
                        "slot-3.pub": fake_wg_key(13),
                    }
                }),
                encoding="utf-8",
            )
            old_cwd = Path.cwd()
            try:
                os.chdir(work_dir)
                self.assertEqual(
                    SYNC.main(["--root", str(root), "sync-gke", "--from-file", "slots.json"]),
                    0,
                )
                err_buf = io.StringIO()
                with contextlib.redirect_stderr(err_buf):
                    rc_missing_file = SYNC.main(["--root", str(root), "sync-gke", "--from-file", "missing.json"])
                self.assertEqual(rc_missing_file, 1)
                self.assertIn("missing slot public keys file", err_buf.getvalue())
            finally:
                os.chdir(old_cwd)
            updated_slots = yaml.safe_load((root / DECL.DECLARATIONS).read_text(encoding="utf-8"))["gke_slots"]
            self.assertEqual(updated_slots[0]["public_key"], fake_wg_key(88))

    def test_open_pr_bases_on_origin_main_and_restores_head(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            origin = root / "origin.git"
            repo = root / "repo"
            subprocess.run(["git", "init", "--bare", str(origin)], check=True, capture_output=True)
            subprocess.run(["git", "init", "-b", "main", str(repo)], check=True, capture_output=True)
            subprocess.run(["git", "-C", str(repo), "config", "user.name", "Test User"], check=True)
            subprocess.run(["git", "-C", str(repo), "config", "user.email", "test@example.com"], check=True)
            subprocess.run(["git", "-C", str(repo), "config", "commit.gpgsign", "false"], check=True)
            subprocess.run(["git", "-C", str(repo), "config", "core.hooksPath", "/dev/null"], check=True)
            subprocess.run(["git", "-C", str(repo), "remote", "add", "origin", str(origin)], check=True)

            copy_minimal_repo(repo)
            subprocess.run(["git", "-C", str(repo), "add", "."], check=True)
            subprocess.run(["git", "-C", str(repo), "commit", "-m", "initial"], check=True, capture_output=True)
            subprocess.run(["git", "-C", str(repo), "push", "-u", "origin", "main"], check=True, capture_output=True)
            main_sha = subprocess.run(
                ["git", "-C", str(repo), "rev-parse", "origin/main"],
                check=True,
                capture_output=True,
                text=True,
            ).stdout.strip()

            subprocess.run(["git", "-C", str(repo), "checkout", "-b", "feat/unrelated"], check=True, capture_output=True)
            (repo / "feature.txt").write_text("unrelated feature commit\n", encoding="utf-8")
            subprocess.run(["git", "-C", str(repo), "add", "feature.txt"], check=True)
            subprocess.run(["git", "-C", str(repo), "commit", "-m", "unrelated feature"], check=True, capture_output=True)

            bin_dir = root / "bin"
            bin_dir.mkdir()
            gh_stub = bin_dir / "gh"
            gh_stub.write_text("#!/usr/bin/env bash\necho 'https://example.test/pr/1'\n", encoding="utf-8")
            gh_stub.chmod(stat.S_IRWXU)

            pubkeys_file = root / "pubkeys.json"
            pubkeys_file.write_text(json.dumps({"a1-1": fake_wg_key(95)}), encoding="utf-8")
            with mock.patch.dict(os.environ, {"PATH": f"{bin_dir}:{os.environ['PATH']}"}):
                self.assertEqual(
                    SYNC.main(["--root", str(repo), "sync-oci", "--pubkeys-file", str(pubkeys_file), "--open-pr"]),
                    0,
                )
            self.assertEqual(
                subprocess.run(
                    ["git", "-C", str(repo), "rev-parse", "--abbrev-ref", "HEAD"],
                    check=True,
                    capture_output=True,
                    text=True,
                ).stdout.strip(),
                "feat/unrelated",
            )
            branches = subprocess.run(
                ["git", "-C", str(repo), "for-each-ref", "--format=%(refname:short)", "refs/heads/chore/wg-sync-oci-*"],
                check=True,
                capture_output=True,
                text=True,
            ).stdout.splitlines()
            self.assertEqual(len(branches), 1)
            pr_branch = branches[0]
            self.assertEqual(
                subprocess.run(["git", "-C", str(repo), "rev-parse", f"{pr_branch}^"], check=True, capture_output=True, text=True).stdout.strip(),
                main_sha,
            )
            tree_files = subprocess.run(
                ["git", "-C", str(repo), "ls-tree", "-r", "--name-only", pr_branch],
                check=True,
                capture_output=True,
                text=True,
            ).stdout.splitlines()
            self.assertNotIn("feature.txt", tree_files)

            peers_path = repo / DECL.DECLARATIONS
            saved_peers = peers_path.read_text(encoding="utf-8")
            peers_path.write_text(saved_peers + "\n", encoding="utf-8")
            err_buf = io.StringIO()
            with contextlib.redirect_stderr(err_buf), mock.patch.dict(os.environ, {"PATH": f"{bin_dir}:{os.environ['PATH']}"}):
                rc_dirty = SYNC.main(["--root", str(repo), "sync-oci", "--pubkeys-file", str(pubkeys_file), "--open-pr"])
            self.assertEqual(rc_dirty, 1)
            self.assertIn("uncommitted WireGuard changes", err_buf.getvalue())
            self.assertEqual(peers_path.read_text(encoding="utf-8"), saved_peers + "\n")
            self.assertEqual(
                subprocess.run(
                    ["git", "-C", str(repo), "rev-parse", "--abbrev-ref", "HEAD"],
                    check=True,
                    capture_output=True,
                    text=True,
                ).stdout.strip(),
                "feat/unrelated",
            )
            peers_path.write_text(saved_peers, encoding="utf-8")

            gh_stub.write_text("#!/usr/bin/env bash\necho 'gh error' >&2\nexit 1\n", encoding="utf-8")
            pubkeys_file.write_text(json.dumps({"a1-1": fake_wg_key(96)}), encoding="utf-8")
            err_buf = io.StringIO()
            with contextlib.redirect_stderr(err_buf), mock.patch.dict(os.environ, {"PATH": f"{bin_dir}:{os.environ['PATH']}"}):
                rc_gh_fail = SYNC.main(["--root", str(repo), "sync-oci", "--pubkeys-file", str(pubkeys_file), "--open-pr"])
            self.assertEqual(rc_gh_fail, 1)
            self.assertEqual(
                subprocess.run(
                    ["git", "-C", str(repo), "rev-parse", "--abbrev-ref", "HEAD"],
                    check=True,
                    capture_output=True,
                    text=True,
                ).stdout.strip(),
                "feat/unrelated",
            )

            gh_stub.write_text("#!/usr/bin/env bash\necho 'https://example.test/pr/2'\n", encoding="utf-8")
            pre_receive = origin / "hooks" / "pre-receive"
            pre_receive.write_text("#!/usr/bin/env bash\necho 'push rejected' >&2\nexit 1\n", encoding="utf-8")
            pre_receive.chmod(stat.S_IRWXU)
            pubkeys_file.write_text(json.dumps({"a1-1": fake_wg_key(97)}), encoding="utf-8")
            before_branches = set(
                subprocess.run(
                    ["git", "-C", str(repo), "for-each-ref", "--format=%(refname:short)", "refs/heads/chore/wg-sync-oci-*"],
                    check=True,
                    capture_output=True,
                    text=True,
                ).stdout.splitlines()
            )
            err_buf = io.StringIO()
            with contextlib.redirect_stderr(err_buf), mock.patch.dict(os.environ, {"PATH": f"{bin_dir}:{os.environ['PATH']}"}):
                rc_push_fail = SYNC.main(["--root", str(repo), "sync-oci", "--pubkeys-file", str(pubkeys_file), "--open-pr"])
            self.assertEqual(rc_push_fail, 1)
            self.assertEqual(
                subprocess.run(
                    ["git", "-C", str(repo), "rev-parse", "--abbrev-ref", "HEAD"],
                    check=True,
                    capture_output=True,
                    text=True,
                ).stdout.strip(),
                "feat/unrelated",
            )
            after_branches = set(
                subprocess.run(
                    ["git", "-C", str(repo), "for-each-ref", "--format=%(refname:short)", "refs/heads/chore/wg-sync-oci-*"],
                    check=True,
                    capture_output=True,
                    text=True,
                ).stdout.splitlines()
            )
            self.assertEqual(after_branches, before_branches)

            pre_receive.unlink()
            hooks_dir = root / "hooks"
            hooks_dir.mkdir()
            pre_commit = hooks_dir / "pre-commit"
            pre_commit.write_text("#!/usr/bin/env bash\necho 'pre-commit rejected' >&2\nexit 1\n", encoding="utf-8")
            pre_commit.chmod(stat.S_IRWXU)
            subprocess.run(["git", "-C", str(repo), "config", "core.hooksPath", str(hooks_dir)], check=True)
            pubkeys_file.write_text(json.dumps({"a1-1": fake_wg_key(98)}), encoding="utf-8")
            err_buf = io.StringIO()
            with contextlib.redirect_stderr(err_buf), mock.patch.dict(os.environ, {"PATH": f"{bin_dir}:{os.environ['PATH']}"}):
                rc_commit_fail = SYNC.main(["--root", str(repo), "sync-oci", "--pubkeys-file", str(pubkeys_file), "--open-pr"])
            self.assertEqual(rc_commit_fail, 1)
            self.assertEqual(
                subprocess.run(
                    ["git", "-C", str(repo), "rev-parse", "--abbrev-ref", "HEAD"],
                    check=True,
                    capture_output=True,
                    text=True,
                ).stdout.strip(),
                "feat/unrelated",
            )
            after_commit_fail_branches = set(
                subprocess.run(
                    ["git", "-C", str(repo), "for-each-ref", "--format=%(refname:short)", "refs/heads/chore/wg-sync-oci-*"],
                    check=True,
                    capture_output=True,
                    text=True,
                ).stdout.splitlines()
            )
            self.assertEqual(after_commit_fail_branches, before_branches)
            synced_status = subprocess.run(
                [
                    "git",
                    "-C",
                    str(repo),
                    "status",
                    "--porcelain",
                    "--",
                    str(DECL.DECLARATIONS),
                    str(DECL.WG_PEERS_OUT),
                    str(DECL.ANSIBLE_OUT),
                ],
                check=True,
                capture_output=True,
                text=True,
            ).stdout.strip()
            self.assertEqual(synced_status, "")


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

        with tempfile.TemporaryDirectory() as tmp:
            hook_repo = Path(tmp) / "hook-repo"
            hook_repo.mkdir()
            subprocess.run(["git", "init", "-b", "main", str(hook_repo)], check=True, capture_output=True)
            scripts_dir = hook_repo / "scripts" / "hooks"
            scripts_dir.mkdir(parents=True)
            arch_stub = scripts_dir / "check-arch-doc-sync.py"
            arch_stub.write_text("#!/usr/bin/env python3\nimport sys\nsys.exit(0)\n", encoding="utf-8")
            arch_stub.chmod(stat.S_IRWXU)

            wg_dir = hook_repo / "infra" / "wireguard"
            wg_dir.mkdir(parents=True)
            hook_env = {**os.environ, "SKIP_REVIEW_GATE": "1"}

            key_file = wg_dir / "laptop.key"
            key_file.write_text(fake_wg_key(5) + "\n", encoding="utf-8")
            subprocess.run(["git", "-C", str(hook_repo), "add", "-f", "infra/wireguard/laptop.key"], check=True)
            res_bare_key = subprocess.run([str(PRE_COMMIT)], cwd=str(hook_repo), env=hook_env, capture_output=True, text=True)
            self.assertNotEqual(res_bare_key.returncode, 0)
            self.assertIn("Bare WireGuard Key", res_bare_key.stderr)

            subprocess.run(["git", "-C", str(hook_repo), "reset"], check=True, capture_output=True)
            conf_file = hook_repo / "laptop.conf"
            conf_file.write_text(f"[Interface]\nPrivateKey = {fake_wg_key(5)}\n", encoding="utf-8")
            subprocess.run(["git", "-C", str(hook_repo), "add", "-f", "laptop.conf"], check=True)
            res_conf = subprocess.run([str(PRE_COMMIT)], cwd=str(hook_repo), env=hook_env, capture_output=True, text=True)
            self.assertNotEqual(res_conf.returncode, 0)
            self.assertIn("WireGuard Private Key", res_conf.stderr)

            subprocess.run(["git", "-C", str(hook_repo), "reset"], check=True, capture_output=True)
            peers_file = wg_dir / "peers.yaml"
            peers_file.write_text(f"operators:\n  - public_key: {fake_wg_key(5)}\n", encoding="utf-8")
            subprocess.run(["git", "-C", str(hook_repo), "add", "infra/wireguard/peers.yaml"], check=True)
            res_pub = subprocess.run([str(PRE_COMMIT)], cwd=str(hook_repo), env=hook_env, capture_output=True, text=True)
            self.assertEqual(res_pub.returncode, 0, res_pub.stderr)


if __name__ == "__main__":
    unittest.main()
