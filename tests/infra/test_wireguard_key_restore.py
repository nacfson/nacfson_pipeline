import base64
import json
import os
import re
import shutil
import stat
import subprocess
import sys
import tempfile
import threading
import unittest
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path

import yaml

REPO_ROOT = Path(__file__).resolve().parents[2]
ROLE_DIR = REPO_ROOT / "infra" / "oci" / "ansible" / "roles" / "wireguard"
TASKS_DIR = ROLE_DIR / "tasks"
POLICY = REPO_ROOT / "deploy" / "platform" / "vault" / "policies" / "wireguard-keys.hcl"
RUNBOOK = REPO_ROOT / "docs" / "operations-runbook.md"
HOST = "micro-9"
TOKEN = "fixture-token"
KV_PATH = f"/v1/kv/data/wireguard/{HOST}"


def fixture_key(byte_val: int) -> str:
    return base64.b64encode(bytes([byte_val]) * 32).decode("ascii")


class FakeOpenBao:
    def __init__(self) -> None:
        self.store: dict[str, dict] = {}
        self.writes: list[dict] = []
        self.reads = 0
        owner = self

        class Handler(BaseHTTPRequestHandler):
            def log_message(self, *args) -> None:
                return

            def _reply(self, code: int, body: dict | None = None) -> None:
                raw = json.dumps(body or {}).encode("utf-8")
                self.send_response(code)
                self.send_header("Content-Type", "application/json")
                self.send_header("Content-Length", str(len(raw)))
                self.end_headers()
                self.wfile.write(raw)

            def do_GET(self) -> None:
                if self.headers.get("X-Vault-Token") != TOKEN:
                    self._reply(403, {"errors": ["permission denied"]})
                    return
                owner.reads += 1
                if self.path in owner.store:
                    self._reply(200, {"data": {"data": owner.store[self.path], "metadata": {"version": 1}}})
                else:
                    self._reply(404, {"errors": []})

            def do_POST(self) -> None:
                if self.headers.get("X-Vault-Token") != TOKEN:
                    self._reply(403, {"errors": ["permission denied"]})
                    return
                body = json.loads(self.rfile.read(int(self.headers.get("Content-Length", "0"))) or b"{}")
                owner.writes.append({"path": self.path, "body": body})
                cas = body.get("options", {}).get("cas")
                if cas == 0 and self.path in owner.store:
                    self._reply(400, {"errors": ["check-and-set parameter did not match the current version"]})
                    return
                owner.store[self.path] = body["data"]
                self._reply(200, {"data": {"version": 1}})

        self.server = ThreadingHTTPServer(("127.0.0.1", 0), Handler)
        self.thread = threading.Thread(target=self.server.serve_forever, daemon=True)

    @property
    def addr(self) -> str:
        return f"http://127.0.0.1:{self.server.server_address[1]}"

    def __enter__(self) -> "FakeOpenBao":
        self.thread.start()
        return self

    def __exit__(self, *exc) -> None:
        self.server.shutdown()
        self.server.server_close()


def load_tasks(name: str) -> list[dict]:
    return yaml.safe_load((TASKS_DIR / name).read_text(encoding="utf-8"))


class WireguardKeyRoleStructureTest(unittest.TestCase):
    def test_main_restores_before_generate_and_stores_after_rotate(self):
        names = [t.get("name") for t in load_tasks("main.yml")]
        restore = names.index("Restore the VM's WireGuard key from OpenBao when the disk has none")
        generate = names.index("Generate the VM's WireGuard key on the VM")
        rotate = names.index("Rotate the VM's WireGuard key atomically when requested")
        store = names.index("Store a new or rotated WireGuard key in OpenBao for the next rebuild")
        pubkey = names.index("Read the VM's WireGuard public key")
        self.assertLess(restore, generate)
        self.assertLess(generate, rotate)
        self.assertLess(rotate, store)
        self.assertLess(store, pubkey)
        by_name = {t.get("name"): t for t in load_tasks("main.yml")}
        self.assertEqual(by_name[names[restore]].get("ansible.builtin.import_tasks"), "restore-key.yml")
        self.assertEqual(by_name[names[store]].get("ansible.builtin.import_tasks"), "store-key.yml")
        self.assertEqual(by_name[names[generate]]["args"]["creates"], "/etc/wireguard/private.key")
        self.assertIn("wireguard_key_restored is not changed", str(by_name[names[generate]].get("when")))

    def test_openbao_calls_run_on_controller_without_logging_keys(self):
        for name in ("restore-key.yml", "store-key.yml"):
            for task in load_tasks(name):
                if "ansible.builtin.uri" in task:
                    self.assertEqual(task.get("delegate_to"), "localhost", task["name"])
                    self.assertIs(task.get("become"), False, task["name"])
                    self.assertIn("/v1/kv/data/wireguard/{{ inventory_hostname }}", task["ansible.builtin.uri"]["url"])
                touches_secret = any(k in str(task) for k in ("private_key", "wireguard_vault_token"))
                module = next(k for k in task if k.startswith("ansible.builtin."))
                if module in ("ansible.builtin.uri", "ansible.builtin.slurp", "ansible.builtin.copy") or (
                    module == "ansible.builtin.set_fact" and touches_secret
                ):
                    self.assertIs(task.get("no_log"), True, task["name"])
        restore = {t["name"]: t for t in load_tasks("restore-key.yml")}
        copy = restore["Restore the WireGuard private key from OpenBao"]["ansible.builtin.copy"]
        self.assertEqual(copy["dest"], "/etc/wireguard/private.key")
        self.assertEqual(copy["mode"], "0600")
        lookup = restore["Read the stored WireGuard private key from OpenBao on the controller"]
        self.assertIs(lookup.get("check_mode"), False)
        self.assertEqual(lookup["ansible.builtin.uri"]["method"], "GET")

    def test_policy_grants_read_create_update_on_broker_paths_only(self):
        text = POLICY.read_text(encoding="utf-8")
        blocks = {
            path: set(re.findall(r'"([a-z]+)"', caps))
            for path, caps in re.findall(r'path\s+"([^"]+)"\s*\{\s*capabilities\s*=\s*\[([^\]]*)\]\s*\}', text)
        }
        self.assertEqual(
            blocks,
            {"kv/data/wireguard/+": {"create", "read", "update"}, "kv/data/wireguard/gke/*": {"deny"}},
        )
        self.assertNotIn("list", text)
        self.assertNotIn("delete", text)
        self.assertNotIn("metadata", text)

    def test_runbook_documents_broker_rebuild_restore(self):
        text = RUNBOOK.read_text(encoding="utf-8")
        self.assertIn("kubectl -n vault port-forward svc/openbao-service 8200:8200", text)
        self.assertIn("kv/data/wireguard/<host>", text)
        self.assertIn("wireguard-keys", text)


@unittest.skipUnless(shutil.which("ansible-playbook"), "ansible-playbook is not installed")
class WireguardKeyRoleFixtureTest(unittest.TestCase):
    def setUp(self) -> None:
        self._tmp = tempfile.TemporaryDirectory()
        self.root = Path(self._tmp.name)
        self.key_dir = self.root / "etc-wireguard"
        self.key_file = self.key_dir / "private.key"
        self.genkey_log = self.root / "genkey.log"
        self.generated_key = fixture_key(0x47)
        role = self.root / "roles" / "wireguard"
        shutil.copytree(ROLE_DIR, role)
        for task_file in (role / "tasks").glob("*.yml"):
            text = task_file.read_text(encoding="utf-8").replace("/etc/wireguard", str(self.key_dir))
            task_file.write_text(text, encoding="utf-8")
        (role / "handlers" / "main.yml").write_text(
            "- name: Restart wg0\n  ansible.builtin.debug:\n    msg: fixture handler wg0 restart\n",
            encoding="utf-8",
        )
        bin_dir = self.root / "bin"
        bin_dir.mkdir()
        wg = bin_dir / "wg"
        wg.write_text(
            "#!/bin/sh\n"
            'if [ "${1:-}" = "genkey" ]; then\n'
            '  echo genkey >> "$FAKE_WG_LOG"\n'
            '  printf "%s\\n" "$FAKE_WG_GENKEY"\n'
            "  exit 0\n"
            "fi\n"
            "exit 1\n",
            encoding="utf-8",
        )
        wg.chmod(stat.S_IRWXU)
        self.bin_dir = bin_dir
        (self.root / "inventory.ini").write_text(
            f"{HOST} ansible_connection=local ansible_python_interpreter={sys.executable}\n"
            f"localhost ansible_connection=local ansible_python_interpreter={sys.executable}\n",
            encoding="utf-8",
        )
        (self.root / "play.yml").write_text(
            f"- hosts: {HOST}\n  gather_facts: false\n  become: false\n  roles:\n    - role: wireguard\n",
            encoding="utf-8",
        )
        (self.root / "ansible.cfg").write_text(
            f"[defaults]\nroles_path = {self.root / 'roles'}\nretry_files_enabled = false\nnocows = true\n",
            encoding="utf-8",
        )

    def tearDown(self) -> None:
        self._tmp.cleanup()

    def run_role(self, bao: FakeOpenBao | None, *extra: str) -> subprocess.CompletedProcess:
        env = dict(os.environ)
        env.pop("VAULT_ADDR", None)
        env.pop("VAULT_TOKEN", None)
        if bao is not None:
            env["VAULT_ADDR"] = bao.addr + "/"
            env["VAULT_TOKEN"] = TOKEN
        env.update(
            {
                "ANSIBLE_CONFIG": str(self.root / "ansible.cfg"),
                "ANSIBLE_HOME": str(self.root / ".ansible"),
                "ANSIBLE_LOCAL_TEMP": str(self.root / ".ansible-tmp"),
                "ANSIBLE_FORCE_COLOR": "0",
                "NO_COLOR": "1",
                "PATH": f"{self.bin_dir}{os.pathsep}{env.get('PATH', '')}",
                "FAKE_WG_LOG": str(self.genkey_log),
                "FAKE_WG_GENKEY": self.generated_key,
            }
        )
        proc = subprocess.run(
            ["ansible-playbook", "-i", str(self.root / "inventory.ini"), str(self.root / "play.yml"), "--tags", "wireguard_key", *extra],
            cwd=self.root,
            env=env,
            capture_output=True,
            text=True,
            timeout=300,
        )
        if os.environ.get("WG_KEY_FIXTURE_VERBOSE"):
            sys.stderr.write(f"\n===== ansible-playbook {' '.join(extra)} =====\n{proc.stdout}{proc.stderr}")
        for key in (self.generated_key, fixture_key(0x41), fixture_key(0x43), fixture_key(0x44)):
            self.assertNotIn(key, proc.stdout + proc.stderr, "key material leaked into Ansible output")
        self.assertNotIn(TOKEN, proc.stdout + proc.stderr, "OpenBao token leaked into Ansible output")
        return proc

    def assert_ok(self, proc: subprocess.CompletedProcess) -> None:
        self.assertEqual(proc.returncode, 0, proc.stdout + proc.stderr)

    def genkey_calls(self) -> int:
        return len(self.genkey_log.read_text(encoding="utf-8").splitlines()) if self.genkey_log.exists() else 0

    def task_status(self, output: str, task_name: str) -> str:
        m = re.search(rf"TASK \[wireguard : {re.escape(task_name)}\] \**\n(\w+)", output)
        self.assertIsNotNone(m, f"task {task_name!r} missing from output:\n{output}")
        return m.group(1)

    def write_disk_key(self, key: str) -> None:
        self.key_dir.mkdir(mode=0o700, exist_ok=True)
        self.key_file.write_text(key + "\n", encoding="utf-8")
        self.key_file.chmod(0o600)

    def test_a_key_in_openbao_is_restored(self):
        stored = fixture_key(0x41)
        with FakeOpenBao() as bao:
            bao.store[KV_PATH] = {"private_key": stored}
            proc = self.run_role(bao)
            self.assert_ok(proc)
            self.assertEqual(self.key_file.read_text(encoding="utf-8"), stored + "\n")
            self.assertEqual(stat.S_IMODE(self.key_file.stat().st_mode), 0o600)
            self.assertEqual(self.genkey_calls(), 0)
            self.assertEqual(bao.writes, [])
            self.assertIn("OpenBao (restore)", proc.stdout)
            self.assertEqual(self.task_status(proc.stdout, "Restore the WireGuard private key from OpenBao"), "changed")
            self.assertEqual(self.task_status(proc.stdout, "Generate the VM's WireGuard key on the VM"), "skipping")
            self.assertIn("fixture handler wg0 restart", proc.stdout)

    def test_b_key_absent_everywhere_is_generated_and_stored(self):
        with FakeOpenBao() as bao:
            proc = self.run_role(bao)
            self.assert_ok(proc)
            self.assertEqual(self.key_file.read_text(encoding="utf-8").strip(), self.generated_key)
            self.assertEqual(self.genkey_calls(), 1)
            self.assertEqual(len(bao.writes), 1)
            self.assertEqual(bao.writes[0]["path"], KV_PATH)
            self.assertEqual(bao.writes[0]["body"], {"data": {"private_key": self.generated_key}, "options": {"cas": 0}})
            self.assertIn("none (generate and store)", proc.stdout)

            rerun = self.run_role(bao)
            self.assert_ok(rerun)
            self.assertEqual(self.genkey_calls(), 1)
            self.assertEqual(len(bao.writes), 1)

            self.key_file.unlink()
            rebuilt = self.run_role(bao)
            self.assert_ok(rebuilt)
            self.assertEqual(self.key_file.read_text(encoding="utf-8").strip(), self.generated_key)
            self.assertEqual(self.genkey_calls(), 1)
            self.assertEqual(len(bao.writes), 1)

    def test_c_key_on_disk_is_untouched(self):
        on_disk = fixture_key(0x43)
        self.write_disk_key(on_disk)
        before = self.key_file.stat()
        with FakeOpenBao() as bao:
            bao.store[KV_PATH] = {"private_key": on_disk}
            proc = self.run_role(bao)
            self.assert_ok(proc)
            after = self.key_file.stat()
            self.assertEqual(self.key_file.read_text(encoding="utf-8"), on_disk + "\n")
            self.assertEqual((before.st_ino, before.st_mtime_ns), (after.st_ino, after.st_mtime_ns))
            self.assertEqual(self.genkey_calls(), 0)
            self.assertEqual(bao.writes, [])
            self.assertIn("disk (kept)", proc.stdout)
            self.assertRegex(proc.stdout, rf"{HOST}\s*:\s*ok=\d+\s+changed=0")

    def test_c_key_on_disk_is_backfilled_when_openbao_is_empty(self):
        on_disk = fixture_key(0x43)
        self.write_disk_key(on_disk)
        before = self.key_file.stat()
        with FakeOpenBao() as bao:
            self.assert_ok(self.run_role(bao))
            self.assertEqual(self.key_file.stat().st_mtime_ns, before.st_mtime_ns)
            self.assertEqual(self.genkey_calls(), 0)
            self.assertEqual(bao.writes, [{"path": KV_PATH, "body": {"data": {"private_key": on_disk}, "options": {"cas": 0}}}])

    def test_c_key_on_disk_without_openbao_env_is_untouched(self):
        on_disk = fixture_key(0x43)
        self.write_disk_key(on_disk)
        proc = self.run_role(None)
        self.assert_ok(proc)
        self.assertEqual(self.key_file.read_text(encoding="utf-8"), on_disk + "\n")
        self.assertEqual(self.genkey_calls(), 0)

    def test_disk_and_openbao_mismatch_fails_closed(self):
        self.write_disk_key(fixture_key(0x43))
        with FakeOpenBao() as bao:
            bao.store[KV_PATH] = {"private_key": fixture_key(0x44)}
            proc = self.run_role(bao)
            self.assertNotEqual(proc.returncode, 0)
            self.assertEqual(self.key_file.read_text(encoding="utf-8"), fixture_key(0x43) + "\n")
            self.assertEqual(bao.writes, [])

    def test_missing_openbao_env_refuses_to_generate(self):
        proc = self.run_role(None)
        self.assertNotEqual(proc.returncode, 0)
        self.assertIn("kubectl -n vault port-forward svc/openbao-service 8200:8200", proc.stdout)
        self.assertFalse(self.key_file.exists())
        self.assertEqual(self.genkey_calls(), 0)

    def test_rotation_overwrites_openbao(self):
        self.write_disk_key(fixture_key(0x43))
        with FakeOpenBao() as bao:
            bao.store[KV_PATH] = {"private_key": fixture_key(0x43)}
            self.assert_ok(self.run_role(bao, "-e", "wireguard_rotate_key=true"))
            self.assertEqual(self.key_file.read_text(encoding="utf-8").strip(), self.generated_key)
            self.assertEqual(bao.writes, [{"path": KV_PATH, "body": {"data": {"private_key": self.generated_key}}}])

    def test_rotation_without_openbao_env_refuses(self):
        self.write_disk_key(fixture_key(0x43))
        before = self.key_file.stat()
        proc = self.run_role(None, "-e", "wireguard_rotate_key=true")
        self.assertNotEqual(proc.returncode, 0)
        self.assertIn("rotates its WireGuard key", proc.stdout)
        self.assertEqual(self.key_file.read_text(encoding="utf-8"), fixture_key(0x43) + "\n")
        self.assertEqual(self.key_file.stat().st_mtime_ns, before.st_mtime_ns)
        self.assertEqual(self.genkey_calls(), 0)

    def test_check_mode_reports_each_branch_without_writing(self):
        stored = fixture_key(0x41)
        with FakeOpenBao() as bao:
            bao.store[KV_PATH] = {"private_key": stored}
            proc = self.run_role(bao, "--check")
            self.assert_ok(proc)
            self.assertIn("OpenBao (restore)", proc.stdout)
            self.assertEqual(self.task_status(proc.stdout, "Restore the WireGuard private key from OpenBao"), "changed")
            self.assertEqual(self.task_status(proc.stdout, "Generate the VM's WireGuard key on the VM"), "skipping")
            self.assertFalse(self.key_file.exists())
            self.assertEqual(bao.writes, [])

        with FakeOpenBao() as bao:
            proc = self.run_role(bao, "--check")
            self.assert_ok(proc)
            self.assertIn("none (generate and store)", proc.stdout)
            self.assertEqual(self.task_status(proc.stdout, "Restore the WireGuard private key from OpenBao"), "skipping")
            self.assertFalse(self.key_file.exists())
            self.assertEqual(self.genkey_calls(), 0)
            self.assertEqual(bao.writes, [])

        on_disk = fixture_key(0x43)
        self.write_disk_key(on_disk)
        with FakeOpenBao() as bao:
            bao.store[KV_PATH] = {"private_key": on_disk}
            proc = self.run_role(bao, "--check")
            self.assert_ok(proc)
            self.assertIn("disk (kept)", proc.stdout)
            self.assertRegex(proc.stdout, rf"{HOST}\s*:\s*ok=\d+\s+changed=0")
            self.assertEqual(self.key_file.read_text(encoding="utf-8"), on_disk + "\n")
            self.assertEqual(bao.writes, [])


if __name__ == "__main__":
    unittest.main()
