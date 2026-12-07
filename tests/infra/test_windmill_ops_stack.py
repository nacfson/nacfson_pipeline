import ast
import os
import stat
import subprocess
import tempfile
import unittest
from pathlib import Path

import yaml

REPO_ROOT = Path(__file__).resolve().parents[2]
WINDMILL_DIR = REPO_ROOT / "infra" / "workstation" / "windmill"
COMPOSE_PATH = WINDMILL_DIR / "compose.yaml"
DOCKERFILE_PATH = WINDMILL_DIR / "worker" / "Dockerfile"
ENV_EXAMPLE_PATH = WINDMILL_DIR / ".env.example"
UP_SH = WINDMILL_DIR / "up.sh"
DOWN_SH = WINDMILL_DIR / "down.sh"
LOAD_TOKEN_SH = WINDMILL_DIR / "load-vault-token.sh"
WORKSPACE_DIR = WINDMILL_DIR / "workspace"
TF_VERSION_FILE = REPO_ROOT / "infra" / "gcp" / ".terraform-version"


def find_hash_comments(text: str, allow_shebang: bool = False) -> list[str]:
    found: list[str] = []
    for idx, line in enumerate(text.splitlines(), start=1):
        stripped = line.lstrip()
        if allow_shebang and idx == 1 and stripped.startswith("#!"):
            continue
        if stripped.startswith("# shellcheck "):
            continue
        if stripped.startswith("#"):
            found.append(f"line {idx}: {line}")
            continue
        in_single = False
        in_double = False
        escaped = False
        for pos, ch in enumerate(line):
            if escaped:
                escaped = False
                continue
            if ch == "\\" and in_double:
                escaped = True
                continue
            if ch == "'" and not in_double:
                in_single = not in_single
            elif ch == '"' and not in_single:
                in_double = not in_double
            elif ch == "#" and not in_single and not in_double:
                prev = line[pos - 1] if pos > 0 else " "
                if prev in (" ", "\t") and not line[pos:].startswith("#!"):
                    found.append(f"line {idx}: {line}")
                    break
    return found


def find_python_docstrings(path: Path) -> list[str]:
    tree = ast.parse(path.read_text(encoding="utf-8"))
    hits: list[str] = []
    for node in ast.walk(tree):
        if isinstance(node, (ast.Module, ast.ClassDef, ast.FunctionDef, ast.AsyncFunctionDef)):
            if ast.get_docstring(node) is not None:
                hits.append(type(node).__name__)
    return hits


class WindmillOpsStackTests(unittest.TestCase):
    def test_compose_loopback_ports_ephemeral_and_pinned(self):
        text = COMPOSE_PATH.read_text(encoding="utf-8")
        self.assertEqual(find_hash_comments(text), [])
        data = yaml.safe_load(text)
        services = data.get("services", {})
        self.assertEqual(
            set(services.keys()),
            {"db", "windmill_server", "windmill_worker", "windmill_sync"},
        )

        for name, svc in services.items():
            self.assertEqual(svc.get("restart"), "no", f"{name} must disable restart")
            self.assertNotIn("privileged", svc, f"{name} must not run privileged")
            image = svc.get("image", "")
            self.assertTrue(image, f"{name} missing image")
            self.assertNotIn(":latest", image)
            self.assertNotIn(":main", image)
            ports = svc.get("ports", [])
            if name == "windmill_server":
                self.assertEqual(len(ports), 1)
                self.assertTrue(str(ports[0]).startswith("127.0.0.1:"))
                self.assertNotIn("0.0.0.0", str(ports[0]))
            else:
                self.assertEqual(ports, [], f"{name} must publish zero ports")

        worker = services["windmill_worker"]
        worker_env = worker.get("environment", {})
        self.assertEqual(worker_env.get("DISABLE_NSJAIL"), "true")
        whitelist = str(worker_env.get("WHITELIST_ENVS", "")).split(",")
        for required_var in (
            "VAULT_ADDR",
            "TF_DATA_DIR",
            "KUBECONFIG",
            "GOOGLE_APPLICATION_CREDENTIALS",
        ):
            self.assertIn(required_var, whitelist)
        volumes = [str(v) for v in worker.get("volumes", [])]
        self.assertTrue(any(v.endswith(":/workspace:ro") for v in volumes))
        self.assertFalse(any("docker.sock" in v for v in volumes))

    def test_worker_dockerfile_pins_matching_terraform_version(self):
        pinned_tf = TF_VERSION_FILE.read_text(encoding="utf-8").strip()
        df_text = DOCKERFILE_PATH.read_text(encoding="utf-8")
        self.assertEqual(find_hash_comments(df_text), [])
        self.assertIn(f"FROM hashicorp/terraform:{pinned_tf}", df_text)
        self.assertIn("FROM ghcr.io/windmill-labs/windmill:1.901.0", df_text)

    def test_env_example_contains_no_comments_or_secrets(self):
        text = ENV_EXAMPLE_PATH.read_text(encoding="utf-8")
        self.assertEqual(find_hash_comments(text), [])
        for forbidden in (
            "VAULT_TOKEN=",
            "PASSWORD",
            "SECRET",
            "WEBHOOK",
            "API_KEY",
            "BWS_ACCESS_TOKEN",
        ):
            self.assertNotIn(forbidden, text)
        self.assertIn("VAULT_ADDR=", text)

    def test_workspace_yaml_scripts_and_flows_contract(self):
        yaml_files = sorted(WORKSPACE_DIR.rglob("*.yaml"))
        self.assertTrue(yaml_files)
        for path in yaml_files:
            text = path.read_text(encoding="utf-8")
            self.assertEqual(find_hash_comments(text), [], f"comment in {path}")
            parsed = yaml.safe_load(text)
            self.assertIsInstance(parsed, dict)
            props = (parsed.get("schema") or {}).get("properties") or {}
            self.assertNotIn("vault_token", props)
            self.assertNotIn("VAULT_TOKEN", props)

        apply_flow = yaml.safe_load(
            (WORKSPACE_DIR / "f" / "vault" / "vault_tf_apply.flow" / "flow.yaml").read_text(
                encoding="utf-8"
            )
        )
        modules = apply_flow["value"]["modules"]
        self.assertEqual([m["id"] for m in modules], ["plan", "approve", "apply"])
        self.assertEqual(modules[0]["value"]["path"], "f/vault/run_tf_plan")
        self.assertIn("stop_after_if", modules[0])
        suspend = modules[1]["suspend"]
        self.assertGreaterEqual(suspend["required_events"], 1)
        self.assertIs(suspend["user_auth_required"], True)
        self.assertIn("plan_sha256", suspend["resume_form"]["schema"]["required"])
        apply_transforms = modules[2]["value"]["input_transforms"]
        self.assertEqual(apply_transforms["expected_plan_sha256"]["expr"], "resume.plan_sha256")

        plan_sh = (WORKSPACE_DIR / "f" / "vault" / "run_tf_plan.sh").read_text(encoding="utf-8")
        apply_sh = (WORKSPACE_DIR / "f" / "vault" / "run_tf_apply.sh").read_text(encoding="utf-8")
        self.assertIn("variables/get_value/f/vault/vault_token", plan_sh)
        self.assertIn("variables/get_value/f/vault/vault_token", apply_sh)
        self.assertIn("GOOGLE_APPLICATION_CREDENTIALS", plan_sh)
        self.assertIn("GOOGLE_APPLICATION_CREDENTIALS", apply_sh)

        sync_sh = (WORKSPACE_DIR / "bootstrap-sync.sh").read_text(encoding="utf-8")
        self.assertNotIn("--token", sync_sh)
        self.assertIn("set_password_of/admin%40windmill.dev", sync_sh)
        self.assertIn("remotes.ndjson", sync_sh)

        up_text = UP_SH.read_text(encoding="utf-8")
        self.assertNotIn("changeme", up_text)
        self.assertIn("WINDMILL_ADMIN_PASSWORD", up_text)

    def test_zero_comments_in_shell_and_python_files(self):
        sh_files = sorted(WINDMILL_DIR.rglob("*.sh"))
        self.assertEqual(len(sh_files), 7)
        for path in sh_files:
            text = path.read_text(encoding="utf-8")
            self.assertEqual(find_hash_comments(text, allow_shebang=True), [], f"comment in {path}")
            self.assertTrue(os.access(path, os.X_OK), f"{path} must be executable")

        py_files = [
            Path(__file__).resolve(),
            REPO_ROOT / "tests" / "vault" / "test_vault_terraform_policy.py",
        ]
        for path in py_files:
            text = path.read_text(encoding="utf-8")
            self.assertEqual(find_hash_comments(text), [], f"comment in {path}")
            self.assertEqual(find_python_docstrings(path), [], f"docstring in {path}")

    def test_up_sh_validate_only_ttl_port_bws_and_secret_env_guard(self):
        base_env = {"PATH": os.environ.get("PATH", "/usr/bin:/bin"), "HOME": "/tmp"}

        ok_default = subprocess.run(
            [str(UP_SH), "--validate-only"],
            env={**base_env, "WINDMILL_ENV_FILE": "/nonexistent/.env"},
            text=True,
            capture_output=True,
        )
        self.assertEqual(ok_default.returncode, 0, ok_default.stderr)
        self.assertIn("TTL_MINUTES=60\n", ok_default.stdout)
        self.assertRegex(ok_default.stdout, r"DEADLINE_UTC=\d{4}-\d{2}-\d{2}T\d{2}:\d{2}:\d{2}Z")

        ok_custom = subprocess.run(
            [str(UP_SH), "--validate-only", "--ttl", "30", "--port", "18080", "--state-dir", "./rel-state"],
            env={**base_env, "WINDMILL_ENV_FILE": "/nonexistent/.env"},
            cwd=str(REPO_ROOT),
            text=True,
            capture_output=True,
        )
        self.assertEqual(ok_custom.returncode, 0, ok_custom.stderr)
        self.assertIn("TTL_MINUTES=30\n", ok_custom.stdout)
        self.assertIn("WINDMILL_URL=http://127.0.0.1:18080\n", ok_custom.stdout)
        self.assertIn(f"STATE_DIR={REPO_ROOT / 'rel-state'}\n", ok_custom.stdout)

        for bad_ttl in ("0", "-5", "abc", "241"):
            res = subprocess.run(
                [str(UP_SH), "--validate-only", "--ttl", bad_ttl],
                env={**base_env, "WINDMILL_ENV_FILE": "/nonexistent/.env"},
                text=True,
                capture_output=True,
            )
            self.assertNotEqual(res.returncode, 0, f"expected failure for --ttl {bad_ttl}")

        for bad_port in ("80", "70000", "abc"):
            res = subprocess.run(
                [str(UP_SH), "--validate-only", "--port", bad_port],
                env={**base_env, "WINDMILL_ENV_FILE": "/nonexistent/.env"},
                text=True,
                capture_output=True,
            )
            self.assertNotEqual(res.returncode, 0, f"expected failure for --port {bad_port}")

        bws_res = subprocess.run(
            [str(UP_SH), "--validate-only", "--token-provider", "bws"],
            env={**base_env, "WINDMILL_ENV_FILE": "/nonexistent/.env"},
            text=True,
            capture_output=True,
        )
        self.assertEqual(bws_res.returncode, 2)
        self.assertIn("bws", bws_res.stderr)
        self.assertIn("#215", bws_res.stderr)

        with tempfile.TemporaryDirectory() as tmp:
            bad_env_file = Path(tmp) / ".env"
            bad_env_file.write_text("VAULT_TOKEN=secret\n", encoding="utf-8")
            env_res = subprocess.run(
                [str(UP_SH), "--validate-only"],
                env={**base_env, "WINDMILL_ENV_FILE": str(bad_env_file)},
                text=True,
                capture_output=True,
            )
            self.assertNotEqual(env_res.returncode, 0)
            self.assertIn("VAULT_TOKEN", env_res.stderr)

    def test_load_vault_token_seam_and_down_sh_idempotency(self):
        bws_res = subprocess.run(
            [str(LOAD_TOKEN_SH), "--provider", "bws"],
            text=True,
            capture_output=True,
        )
        self.assertEqual(bws_res.returncode, 2)
        self.assertIn("bws", bws_res.stderr)
        self.assertIn("#215", bws_res.stderr)

        missing_env = subprocess.run(
            [str(LOAD_TOKEN_SH), "--provider", "env"],
            env={"PATH": os.environ.get("PATH", "/usr/bin:/bin")},
            text=True,
            capture_output=True,
        )
        self.assertNotEqual(missing_env.returncode, 0)

        no_newline_prompt = subprocess.run(
            [str(LOAD_TOKEN_SH), "--provider", "prompt", "--state-dir", "/nonexistent/state"],
            input="hvs.no-newline-token",
            text=True,
            capture_output=True,
        )
        self.assertNotEqual(no_newline_prompt.returncode, 0)
        self.assertIn("Stack state not found", no_newline_prompt.stderr)

        empty_prompt = subprocess.run(
            [str(LOAD_TOKEN_SH), "--provider", "prompt", "--state-dir", "/nonexistent/state"],
            input="",
            text=True,
            capture_output=True,
        )
        self.assertNotEqual(empty_prompt.returncode, 0)
        self.assertIn("Empty VAULT_TOKEN", empty_prompt.stderr)

        with tempfile.TemporaryDirectory() as tmp:
            tmp_path = Path(tmp)
            mock_bin = tmp_path / "bin"
            mock_bin.mkdir()
            docker_log = tmp_path / "docker.log"
            mock_docker = mock_bin / "docker"
            mock_docker.write_text(
                "#!/usr/bin/env bash\n"
                f'echo "$*" >> "{docker_log}"\n'
                "exit 0\n",
                encoding="utf-8",
            )
            mock_docker.chmod(stat.S_IRWXU)

            state_dir = tmp_path / "state"
            state_dir.mkdir()
            (state_dir / "runtime.env").write_text(
                "WINDMILL_DB_PASSWORD=ephemeral\nWINDMILL_SUPERADMIN_SECRET=\n",
                encoding="utf-8",
            )

            env = {
                "PATH": f"{mock_bin}:{os.environ.get('PATH', '/usr/bin:/bin')}",
                "HOME": str(tmp_path),
            }
            res1 = subprocess.run(
                [str(DOWN_SH), "--state-dir", "state"],
                env=env,
                cwd=str(tmp_path),
                text=True,
                capture_output=True,
            )
            self.assertEqual(res1.returncode, 0, res1.stderr)
            self.assertFalse(state_dir.exists())

            res2 = subprocess.run(
                [str(DOWN_SH), "--state-dir", str(state_dir)],
                env=env,
                text=True,
                capture_output=True,
            )
            self.assertEqual(res2.returncode, 0, res2.stderr)
            logged = docker_log.read_text(encoding="utf-8")
            self.assertIn("down -v --remove-orphans", logged)


if __name__ == "__main__":
    unittest.main()
