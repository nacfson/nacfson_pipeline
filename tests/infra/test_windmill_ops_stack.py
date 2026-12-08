import ast
import copy
import hashlib
import http.server
import json
import os
import re
import shlex
import shutil
import signal
import stat
import subprocess
import tempfile
import threading
import time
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
RUN_TF_PLAN_SH = WORKSPACE_DIR / "f" / "vault" / "run_tf_plan.sh"
RUN_TF_APPLY_SH = WORKSPACE_DIR / "f" / "vault" / "run_tf_apply.sh"
RUN_TF_APPLY_YAML = WORKSPACE_DIR / "f" / "vault" / "run_tf_apply.script.yaml"
TF_NOTIFY_SH = WORKSPACE_DIR / "f" / "vault" / "tf_notify.sh"
TF_NOTIFY_YAML = WORKSPACE_DIR / "f" / "vault" / "tf_notify.script.yaml"
PLAN_FLOW_YAML = WORKSPACE_DIR / "f" / "vault" / "vault_tf_plan.flow" / "flow.yaml"
APPLY_FLOW_YAML = WORKSPACE_DIR / "f" / "vault" / "vault_tf_apply.flow" / "flow.yaml"
README_PATH = WINDMILL_DIR / "README.md"
VAULT_README_PATH = REPO_ROOT / "infra" / "vault" / "README.md"
ARCH_DOC_PATH = REPO_ROOT / "docs" / "platform-architecture.html"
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


def write_executable(path: Path, content: str) -> Path:
    path.write_text(content, encoding="utf-8")
    path.chmod(stat.S_IRWXU)
    return path


def bwrap_supports_windmill_plans(plans_dir: Path) -> bool:
    bwrap_bin = shutil.which("bwrap")
    if not bwrap_bin:
        return False
    probe = subprocess.run(
        [
            bwrap_bin,
            "--dev-bind",
            "/",
            "/",
            "--tmpfs",
            "/var/lib",
            "--bind",
            str(plans_dir),
            "/var/lib/windmill-plans",
            "--",
            "true",
        ],
        text=True,
        capture_output=True,
    )
    return probe.returncode == 0


def run_script_with_plans_dir(
    script_path: Path,
    plans_dir: Path,
    args: list[str],
    env: dict[str, str],
    cwd: Path,
) -> subprocess.CompletedProcess[str]:
    if bwrap_supports_windmill_plans(plans_dir):
        cmd = [
            "bwrap",
            "--dev-bind",
            "/",
            "/",
            "--tmpfs",
            "/var/lib",
            "--bind",
            str(plans_dir),
            "/var/lib/windmill-plans",
            "--",
            str(script_path),
            *args,
        ]
        return subprocess.run(cmd, env=env, cwd=str(cwd), text=True, capture_output=True)

    raw = script_path.read_text(encoding="utf-8")
    needle = 'plans_dir="/var/lib/windmill-plans"'
    if needle not in raw:
        raise AssertionError(f"Expected {needle!r} in {script_path}")
    wrapped = write_executable(
        cwd / f"_wrapped_{script_path.name}",
        raw.replace(needle, f"plans_dir={shlex.quote(str(plans_dir))}", 1),
    )
    return subprocess.run([str(wrapped), *args], env=env, cwd=str(cwd), text=True, capture_output=True)


class MockWindmillServer:
    def __init__(
        self,
        expected_token: str,
        workspace: str = "ops",
        variables: dict[str, dict] | None = None,
        fail_status: int | None = None,
    ):
        self.expected_token = expected_token
        self.workspace = workspace
        self.variables: dict[str, dict] = copy.deepcopy(variables) if variables else {}
        self.fail_status = fail_status
        self.requests: list[dict] = []
        self._lock = threading.Lock()
        self._httpd: http.server.ThreadingHTTPServer | None = None
        self._thread: threading.Thread | None = None
        self.port = 0

    @property
    def base_url(self) -> str:
        return f"http://127.0.0.1:{self.port}"

    def __enter__(self):
        parent = self

        class Handler(http.server.BaseHTTPRequestHandler):
            def log_message(self, format, *args):
                return

            def _send(self, code: int, payload: str) -> None:
                data = payload.encode("utf-8")
                self.send_response(code)
                self.send_header("Content-Type", "application/json")
                self.send_header("Content-Length", str(len(data)))
                self.end_headers()
                self.wfile.write(data)

            def _handle(self, method: str) -> None:
                length = int(self.headers.get("Content-Length", "0") or "0")
                raw_body = self.rfile.read(length).decode("utf-8") if length > 0 else ""
                auth = self.headers.get("Authorization", "")
                with parent._lock:
                    parent.requests.append(
                        {
                            "method": method,
                            "path": self.path,
                            "auth": auth,
                            "body": raw_body,
                        }
                    )
                    if auth != f"Bearer {parent.expected_token}":
                        self._send(401, '{"error":"unauthorized"}')
                        return
                    if parent.fail_status is not None:
                        self._send(parent.fail_status, '{"error":"injected failure"}')
                        return

                    prefix = f"/api/w/{parent.workspace}/variables/"
                    if method == "GET" and self.path.startswith(prefix + "exists/"):
                        var_path = self.path[len(prefix + "exists/") :]
                        self._send(200, "true" if var_path in parent.variables else "false")
                        return
                    if method == "GET" and self.path.startswith(prefix + "get_value/"):
                        var_path = self.path[len(prefix + "get_value/") :]
                        if var_path not in parent.variables:
                            self._send(404, '{"error":"not found"}')
                            return
                        self._send(200, json.dumps(parent.variables[var_path]["value"]))
                        return
                    if method == "POST" and self.path == prefix + "create":
                        parsed = json.loads(raw_body)
                        parent.variables[parsed["path"]] = {
                            "value": parsed["value"],
                            "is_secret": parsed["is_secret"],
                            "description": parsed.get("description", ""),
                        }
                        self._send(200, "{}")
                        return
                    if method == "POST" and self.path.startswith(prefix + "update/"):
                        var_path = self.path[len(prefix + "update/") :]
                        parsed = json.loads(raw_body)
                        parent.variables[var_path] = {
                            "value": parsed["value"],
                            "is_secret": parsed["is_secret"],
                            "description": parsed.get("description", ""),
                        }
                        self._send(200, "{}")
                        return
                    self._send(404, '{"error":"unknown endpoint"}')

            def do_GET(self):
                self._handle("GET")

            def do_POST(self):
                self._handle("POST")

        class ReusableHTTPServer(http.server.ThreadingHTTPServer):
            allow_reuse_address = True
            daemon_threads = True

        self._httpd = ReusableHTTPServer(("127.0.0.1", 0), Handler)
        self.port = self._httpd.server_address[1]
        self._thread = threading.Thread(target=self._httpd.serve_forever, daemon=True)
        self._thread.start()
        return self

    def __exit__(self, exc_type, exc, tb):
        if self._httpd is not None:
            self._httpd.shutdown()
            self._httpd.server_close()
        if self._thread is not None:
            self._thread.join(timeout=2)


class MockOpenBaoServer:
    def __init__(
        self,
        expected_token: str,
        kv_secrets: dict[str, dict] | None = None,
        fail_status: int | None = None,
    ):
        self.expected_token = expected_token
        self.kv_secrets: dict[str, dict] = copy.deepcopy(kv_secrets) if kv_secrets else {}
        self.fail_status = fail_status
        self.requests: list[dict] = []
        self._lock = threading.Lock()
        self._httpd: http.server.ThreadingHTTPServer | None = None
        self._thread: threading.Thread | None = None
        self.port = 0

    @property
    def base_url(self) -> str:
        return f"http://127.0.0.1:{self.port}"

    def __enter__(self):
        parent = self

        class Handler(http.server.BaseHTTPRequestHandler):
            def log_message(self, format, *args):
                return

            def _send(self, code: int, payload: str) -> None:
                data = payload.encode("utf-8")
                self.send_response(code)
                self.send_header("Content-Type", "application/json")
                self.send_header("Content-Length", str(len(data)))
                self.end_headers()
                self.wfile.write(data)

            def do_GET(self):
                token = self.headers.get("X-Vault-Token", "")
                with parent._lock:
                    parent.requests.append(
                        {
                            "method": "GET",
                            "path": self.path,
                            "vault_token": token,
                        }
                    )
                    if token != parent.expected_token:
                        self._send(403, '{"errors":["permission denied"]}')
                        return
                    if parent.fail_status is not None:
                        self._send(parent.fail_status, '{"errors":["injected failure"]}')
                        return
                    prefix = "/v1/kv/data/"
                    if not self.path.startswith(prefix):
                        self._send(404, '{"errors":[]}')
                        return
                    subpath = self.path[len(prefix) :]
                    if subpath not in parent.kv_secrets:
                        self._send(404, '{"errors":[]}')
                        return
                    self._send(200, json.dumps({"data": {"data": parent.kv_secrets[subpath]}}))

        class ReusableHTTPServer(http.server.ThreadingHTTPServer):
            allow_reuse_address = True
            daemon_threads = True

        self._httpd = ReusableHTTPServer(("127.0.0.1", 0), Handler)
        self.port = self._httpd.server_address[1]
        self._thread = threading.Thread(target=self._httpd.serve_forever, daemon=True)
        self._thread.start()
        return self

    def __exit__(self, exc_type, exc, tb):
        if self._httpd is not None:
            self._httpd.shutdown()
            self._httpd.server_close()
        if self._thread is not None:
            self._thread.join(timeout=2)


class MockWebhookCaptureServer:
    def __init__(self, response_status: int = 204):
        self.response_status = response_status
        self.requests: list[dict] = []
        self._lock = threading.Lock()
        self._httpd: http.server.ThreadingHTTPServer | None = None
        self._thread: threading.Thread | None = None
        self.port = 0

    @property
    def base_url(self) -> str:
        return f"http://127.0.0.1:{self.port}"

    def __enter__(self):
        parent = self

        class Handler(http.server.BaseHTTPRequestHandler):
            def log_message(self, format, *args):
                return

            def do_POST(self):
                length = int(self.headers.get("Content-Length", "0") or "0")
                raw_body = self.rfile.read(length).decode("utf-8") if length > 0 else ""
                parsed_json = None
                try:
                    parsed_json = json.loads(raw_body)
                except Exception:
                    parsed_json = None
                with parent._lock:
                    parent.requests.append(
                        {
                            "method": "POST",
                            "path": self.path,
                            "content_type": self.headers.get("Content-Type", ""),
                            "body": raw_body,
                            "json": parsed_json,
                        }
                    )
                    code = parent.response_status
                self.send_response(code)
                self.send_header("Content-Length", "0")
                self.end_headers()

        class ReusableHTTPServer(http.server.ThreadingHTTPServer):
            allow_reuse_address = True
            daemon_threads = True

        self._httpd = ReusableHTTPServer(("127.0.0.1", 0), Handler)
        self.port = self._httpd.server_address[1]
        self._thread = threading.Thread(target=self._httpd.serve_forever, daemon=True)
        self._thread.start()
        return self

    def __exit__(self, exc_type, exc, tb):
        if self._httpd is not None:
            self._httpd.shutdown()
            self._httpd.server_close()
        if self._thread is not None:
            self._thread.join(timeout=2)


def validate_compose_security(data: dict) -> list[str]:
    errors: list[str] = []
    networks = data.get("networks") or {}
    if isinstance(networks, dict):
        for net_name, net_cfg in networks.items():
            if isinstance(net_cfg, dict) and net_cfg.get("driver") == "host":
                errors.append(f"network {net_name} must not use host driver")

    services = data.get("services", {})
    expected_services = {"db", "windmill_server", "windmill_worker", "windmill_sync"}
    if set(services.keys()) != expected_services:
        errors.append(f"unexpected services: {sorted(services.keys())}")
        return errors

    loopback_port_re = re.compile(
        r"^127\.0\.0\.1:(?:\d+|\$\{[A-Za-z_][A-Za-z0-9_]*(?::-\d+)?\}):8000(?:/tcp)?$"
    )

    for name, svc in services.items():
        if not isinstance(svc, dict):
            errors.append(f"{name} service definition must be a mapping")
            continue
        if svc.get("restart") != "no":
            errors.append(f"{name} must disable restart")
        if "privileged" in svc:
            errors.append(f"{name} must not declare privileged")
        if "network_mode" in svc:
            errors.append(f"{name} must not declare network_mode ({svc.get('network_mode')})")
        for ns_key in ("pid", "ipc", "uts", "userns_mode"):
            if svc.get(ns_key) == "host":
                errors.append(f"{name} must not set {ns_key}: host")
        if svc.get("cap_add"):
            errors.append(f"{name} must not declare cap_add")
        for opt in svc.get("security_opt") or []:
            if "unconfined" in str(opt):
                errors.append(f"{name} must not disable confinement via security_opt")

        image = str(svc.get("image", ""))
        if not image:
            errors.append(f"{name} missing image")
        if ":latest" in image or ":main" in image:
            errors.append(f"{name} image must be pinned ({image})")

        for vol in svc.get("volumes") or []:
            vol_str = str(vol)
            if "docker.sock" in vol_str or "podman.sock" in vol_str:
                errors.append(f"{name} must not mount container runtime socket")

        ports = svc.get("ports") or []
        if name == "windmill_server":
            if not isinstance(ports, list) or len(ports) != 1:
                errors.append("windmill_server must publish exactly 1 loopback port")
            else:
                port_entry = ports[0]
                if isinstance(port_entry, str):
                    if (
                        not loopback_port_re.match(port_entry)
                        or "0.0.0.0" in port_entry
                        or "[::]" in port_entry
                    ):
                        errors.append(f"windmill_server port must bind 127.0.0.1 only: {port_entry}")
                elif isinstance(port_entry, dict):
                    if (
                        port_entry.get("host_ip") != "127.0.0.1"
                        or str(port_entry.get("target")) != "8000"
                        or port_entry.get("mode") == "host"
                    ):
                        errors.append(
                            f"windmill_server long port must bind 127.0.0.1 only: {port_entry}"
                        )
                else:
                    errors.append(f"windmill_server invalid port entry: {port_entry!r}")
        else:
            if ports:
                errors.append(f"{name} must publish zero ports")

    server_env = services["windmill_server"].get("environment", {})
    if not isinstance(server_env, dict) or not str(server_env.get("BASE_URL", "")).startswith(
        "http://127.0.0.1:"
    ):
        errors.append("windmill_server BASE_URL must bind http://127.0.0.1:")

    worker = services["windmill_worker"]
    worker_env = worker.get("environment", {})
    if not isinstance(worker_env, dict) or worker_env.get("DISABLE_NSJAIL") != "true":
        errors.append("windmill_worker DISABLE_NSJAIL must be 'true'")
    else:
        whitelist = str(worker_env.get("WHITELIST_ENVS", "")).split(",")
        for required_var in (
            "VAULT_ADDR",
            "TF_DATA_DIR",
            "KUBECONFIG",
            "GOOGLE_APPLICATION_CREDENTIALS",
        ):
            if required_var not in whitelist:
                errors.append(f"windmill_worker WHITELIST_ENVS missing {required_var}")
    volumes = worker.get("volumes") or []
    volume_strs = [str(v) for v in volumes]
    expected_ro_mounts = {
        "../../../infra/vault:/workspace/infra/vault:ro",
        "../../../deploy/platform/vault/policies:/workspace/deploy/platform/vault/policies:ro",
    }
    for req_mount in sorted(expected_ro_mounts):
        if req_mount not in volume_strs:
            errors.append(f"windmill_worker missing required narrowed read-only mount {req_mount}")
    for vol in volumes:
        if isinstance(vol, dict):
            src = str(vol.get("source", ""))
            dst = str(vol.get("target", ""))
            read_only = bool(vol.get("read_only"))
            vol_repr = f"{src}:{dst}"
        else:
            vol_repr = str(vol)
            parts = vol_repr.split(":")
            src = parts[0] if parts else ""
            dst = parts[1] if len(parts) > 1 else ""
            mode = parts[2] if len(parts) > 2 else ""
            read_only = mode == "ro"
        if src in ("../../..", "../..", "..", ".") or dst == "/workspace":
            errors.append(f"windmill_worker must not mount repo root: {vol_repr}")
        if ".state" in vol_repr or "runtime.env" in vol_repr or "infra/workstation/windmill" in vol_repr:
            errors.append(f"windmill_worker must not reference windmill state or repo dir: {vol_repr}")
        if dst.startswith("/workspace/") and not read_only:
            errors.append(f"windmill_worker workspace mount must be read-only: {vol_repr}")

    return errors


def collect_flow_modules(flow_value: dict) -> list[dict]:
    found: list[dict] = []

    def visit_module(mod: dict) -> None:
        if not isinstance(mod, dict):
            return
        found.append(mod)
        val = mod.get("value")
        if not isinstance(val, dict):
            return
        for nested in val.get("modules") or []:
            visit_module(nested)
        for branch in val.get("branches") or []:
            if isinstance(branch, dict):
                for nested in branch.get("modules") or []:
                    visit_module(nested)
        for nested in val.get("default") or []:
            visit_module(nested)

    if isinstance(flow_value, dict):
        for mod in flow_value.get("modules") or []:
            visit_module(mod)
        for special in ("failure_module", "preprocessor_module"):
            if isinstance(flow_value.get(special), dict):
                visit_module(flow_value[special])

    return found


class WindmillOpsStackTests(unittest.TestCase):
    def test_compose_loopback_ports_ephemeral_and_pinned(self):
        text = COMPOSE_PATH.read_text(encoding="utf-8")
        self.assertEqual(find_hash_comments(text), [])
        data = yaml.safe_load(text)
        self.assertEqual(validate_compose_security(data), [])

    def test_compose_security_validator_rejects_host_network_privileged_and_non_loopback_ports(self):
        base = yaml.safe_load(COMPOSE_PATH.read_text(encoding="utf-8"))
        self.assertEqual(validate_compose_security(base), [])

        host_worker = copy.deepcopy(base)
        host_worker["services"]["windmill_worker"]["network_mode"] = "host"
        self.assertTrue(validate_compose_security(host_worker))

        host_server = copy.deepcopy(base)
        host_server["services"]["windmill_server"]["network_mode"] = "host"
        self.assertTrue(validate_compose_security(host_server))

        privileged_worker = copy.deepcopy(base)
        privileged_worker["services"]["windmill_worker"]["privileged"] = True
        self.assertTrue(validate_compose_security(privileged_worker))

        for bad_port in ("8000:8000", "0.0.0.0:8000:8000", "[::]:8000:8000"):
            mut = copy.deepcopy(base)
            mut["services"]["windmill_server"]["ports"] = [bad_port]
            self.assertTrue(validate_compose_security(mut), f"expected rejection for {bad_port}")

        for bad_long_port in (
            {"target": 8000, "published": 8000},
            {"target": 8000, "published": 8000, "host_ip": "0.0.0.0"},
        ):
            mut = copy.deepcopy(base)
            mut["services"]["windmill_server"]["ports"] = [bad_long_port]
            self.assertTrue(
                validate_compose_security(mut), f"expected rejection for {bad_long_port}"
            )

        db_exposed = copy.deepcopy(base)
        db_exposed["services"]["db"]["ports"] = ["127.0.0.1:5432:5432"]
        self.assertTrue(validate_compose_security(db_exposed))

        pid_host = copy.deepcopy(base)
        pid_host["services"]["windmill_worker"]["pid"] = "host"
        self.assertTrue(validate_compose_security(pid_host))

        cap_add_worker = copy.deepcopy(base)
        cap_add_worker["services"]["windmill_worker"]["cap_add"] = ["NET_ADMIN"]
        self.assertTrue(validate_compose_security(cap_add_worker))

        repo_root_mount = copy.deepcopy(base)
        repo_root_mount["services"]["windmill_worker"]["volumes"] = [
            "../../..:/workspace:ro",
            "windmill_plans:/var/lib/windmill-plans",
        ]
        self.assertTrue(validate_compose_security(repo_root_mount))

        state_mount = copy.deepcopy(base)
        state_mount["services"]["windmill_worker"]["volumes"] = [
            *base["services"]["windmill_worker"]["volumes"][:-2],
            "./.state/empty-kubeconfig:/run/kube/config:ro",
            "./.state/empty-gcloud:/run/gcloud:ro",
        ]
        self.assertTrue(validate_compose_security(state_mount))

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
            self.assertNotIn("vault_notify_token", props)
            self.assertNotIn("VAULT_NOTIFY_TOKEN", props)
            self.assertNotIn("webhook_url", props)
            self.assertNotIn("WEBHOOK_URL", props)

        self.assertFalse((WORKSPACE_DIR / "f" / "vault" / "approval_gate.sh").exists())
        self.assertFalse((WORKSPACE_DIR / "f" / "vault" / "approval_gate.script.yaml").exists())

        apply_raw = APPLY_FLOW_YAML.read_text(encoding="utf-8")
        for forbidden in ("suspend", "resume_form", "user_auth_required", "approval_gate"):
            self.assertNotIn(forbidden, apply_raw)
        apply_flow = yaml.safe_load(apply_raw)
        modules = apply_flow["value"]["modules"]
        self.assertEqual([m["id"] for m in modules], ["apply"])
        self.assertEqual(modules[0]["value"]["path"], "f/vault/run_tf_apply")
        apply_transforms = modules[0]["value"]["input_transforms"]
        self.assertEqual(apply_transforms["plan_id"]["type"], "javascript")
        self.assertEqual(apply_transforms["plan_id"]["expr"], "flow_input.plan_id")
        self.assertEqual(apply_transforms["expected_plan_sha256"]["type"], "javascript")
        self.assertEqual(
            apply_transforms["expected_plan_sha256"]["expr"], "flow_input.plan_sha256"
        )
        self.assertEqual(
            apply_transforms["approver_note"]["expr"], 'flow_input.approver_note ?? ""'
        )
        apply_schema = apply_flow["schema"]
        self.assertTrue({"plan_id", "plan_sha256"} <= set(apply_schema["required"]))
        self.assertEqual(apply_schema["properties"]["plan_sha256"]["pattern"], "^[0-9a-f]{64}$")
        for req_key in ("plan_id", "plan_sha256"):
            self.assertNotIn("default", apply_schema["properties"][req_key])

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
        with tempfile.TemporaryDirectory() as xdg_tmp:
            xdg_dir = Path(xdg_tmp) / "xdg-runtime"
            base_env = {
                "PATH": os.environ.get("PATH", "/usr/bin:/bin"),
                "HOME": "/tmp",
                "XDG_RUNTIME_DIR": str(xdg_dir),
            }

            ok_default = subprocess.run(
                [str(UP_SH), "--validate-only"],
                env={**base_env, "WINDMILL_ENV_FILE": "/nonexistent/.env"},
                text=True,
                capture_output=True,
            )
            self.assertEqual(ok_default.returncode, 0, ok_default.stderr)
            self.assertIn("TTL_MINUTES=60\n", ok_default.stdout)
            self.assertRegex(
                ok_default.stdout, r"DEADLINE_UTC=\d{4}-\d{2}-\d{2}T\d{2}:\d{2}:\d{2}Z"
            )
            expected_default_state = xdg_dir / "nacfson-windmill"
            self.assertIn(f"STATE_DIR={expected_default_state}\n", ok_default.stdout)
            self.assertFalse(
                expected_default_state.resolve().is_relative_to(REPO_ROOT.resolve()),
                "default state_dir must live outside repository root",
            )

            no_xdg_env = {
                "PATH": os.environ.get("PATH", "/usr/bin:/bin"),
                "HOME": "/tmp",
                "WINDMILL_ENV_FILE": "/nonexistent/.env",
            }
            ok_no_xdg = subprocess.run(
                [str(UP_SH), "--validate-only"],
                env=no_xdg_env,
                text=True,
                capture_output=True,
            )
            self.assertEqual(ok_no_xdg.returncode, 0, ok_no_xdg.stderr)
            no_xdg_match = re.search(r"^STATE_DIR=(.+)$", ok_no_xdg.stdout, re.M)
            self.assertIsNotNone(no_xdg_match, ok_no_xdg.stdout)
            assert no_xdg_match is not None
            no_xdg_state = Path(no_xdg_match.group(1)).resolve()
            self.assertFalse(
                no_xdg_state.is_relative_to(REPO_ROOT.resolve()),
                "fallback state_dir without XDG_RUNTIME_DIR must live outside repository root",
            )

            load_default = subprocess.run(
                [str(LOAD_TOKEN_SH), "--provider", "env"],
                env={**base_env, "VAULT_TOKEN": "hvs.check-default-dir"},
                text=True,
                capture_output=True,
            )
            self.assertNotEqual(load_default.returncode, 0)
            self.assertIn(
                str(expected_default_state / "runtime.env"),
                load_default.stderr,
            )

        base_env = {"PATH": os.environ.get("PATH", "/usr/bin:/bin"), "HOME": "/tmp"}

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

    def test_up_sh_schedules_systemd_user_ttl_timer(self):
        with tempfile.TemporaryDirectory() as tmp:
            tmp_path = Path(tmp)
            mock_bin = tmp_path / "bin"
            mock_bin.mkdir()
            docker_log = tmp_path / "docker.log"
            systemctl_log = tmp_path / "systemctl.log"
            systemd_argv = tmp_path / "systemd_run.argv"
            write_executable(
                mock_bin / "docker",
                "#!/usr/bin/env bash\n"
                f'echo "$*" >> "{docker_log}"\n'
                "exit 0\n",
            )
            write_executable(
                mock_bin / "systemctl",
                "#!/usr/bin/env bash\n"
                f'echo "$*" >> "{systemctl_log}"\n'
                "exit 0\n",
            )
            write_executable(
                mock_bin / "systemd-run",
                "#!/usr/bin/env bash\n"
                f'printf "%s\\n" "$@" > "{systemd_argv}"\n'
                "exit 0\n",
            )
            state_dir = tmp_path / "state"
            xdg_dir = tmp_path / "xdg"
            docker_cfg = tmp_path / "docker-cfg"
            env = {
                "PATH": f"{mock_bin}:{os.environ.get('PATH', '/usr/bin:/bin')}",
                "HOME": str(tmp_path),
                "DOCKER_HOST": f"unix://{xdg_dir}/podman/podman.sock",
                "DOCKER_CONFIG": str(docker_cfg),
                "DOCKER_CONTEXT": "rootless-podman",
                "XDG_RUNTIME_DIR": str(xdg_dir),
                "WINDMILL_ENV_FILE": str(tmp_path / "nonexistent.env"),
            }
            res = subprocess.run(
                [str(UP_SH), "--ttl", "15", "--port", "18088", "--state-dir", str(state_dir)],
                env=env,
                text=True,
                capture_output=True,
            )
            self.assertEqual(res.returncode, 0, res.stderr)
            self.assertIn("TEARDOWN_TIMER=systemd-user-timer (nacfson-windmill-ttl.timer)\n", res.stdout)
            self.assertTrue(systemd_argv.is_file(), "systemd-run was not invoked")
            argv = systemd_argv.read_text(encoding="utf-8").splitlines()
            self.assertIn("--user", argv)
            self.assertIn("--unit=nacfson-windmill-ttl", argv)
            self.assertIn("--on-active=900s", argv)
            self.assertIn(f"--setenv=PATH={env['PATH']}", argv)
            self.assertIn(f"--setenv=DOCKER_HOST={env['DOCKER_HOST']}", argv)
            self.assertIn(f"--setenv=DOCKER_CONFIG={docker_cfg}", argv)
            self.assertIn("--setenv=DOCKER_CONTEXT=rootless-podman", argv)
            self.assertIn(f"--setenv=XDG_RUNTIME_DIR={xdg_dir}", argv)
            self.assertIn("--", argv)
            cmd_after = argv[argv.index("--") + 1 :]
            self.assertEqual(
                cmd_after,
                [str(DOWN_SH), "--reason", "ttl-expired", "--state-dir", str(state_dir.resolve())],
            )
            self.assertIn(
                "--user stop nacfson-windmill-ttl.timer nacfson-windmill-ttl.service",
                systemctl_log.read_text(encoding="utf-8"),
            )

    def test_up_sh_schedules_watchdog_fallback_when_systemd_unavailable(self):
        real_sleep = shutil.which("sleep")
        self.assertIsNotNone(real_sleep)
        with tempfile.TemporaryDirectory() as tmp:
            tmp_path = Path(tmp)
            mock_bin = tmp_path / "bin"
            mock_bin.mkdir()
            docker_log = tmp_path / "docker.log"
            sleep_log = tmp_path / "sleep.log"
            state_dir = tmp_path / "state"
            write_executable(
                mock_bin / "docker",
                "#!/usr/bin/env bash\n"
                f'echo "$*" >> "{docker_log}"\n'
                "exit 0\n",
            )
            write_executable(
                mock_bin / "systemctl",
                "#!/usr/bin/env bash\n"
                "exit 1\n",
            )
            write_executable(
                mock_bin / "sleep",
                "#!/usr/bin/env bash\n"
                f'echo "$1" >> "{sleep_log}"\n'
                f'for _ in $(seq 1 100); do [ -f "{state_dir}/watchdog.pid" ] && break; "{real_sleep}" 0.02; done\n'
                "exit 0\n",
            )
            env = {
                "PATH": f"{mock_bin}:{os.environ.get('PATH', '/usr/bin:/bin')}",
                "HOME": str(tmp_path),
                "WINDMILL_ENV_FILE": str(tmp_path / "nonexistent.env"),
            }
            watchdog_pid = None
            try:
                res = subprocess.run(
                    [str(UP_SH), "--ttl", "15", "--port", "18089", "--state-dir", str(state_dir)],
                    env=env,
                    text=True,
                    capture_output=True,
                )
                self.assertEqual(res.returncode, 0, res.stderr)
                match = re.search(r"TEARDOWN_TIMER=detached-watchdog \(pid=(\d+)\)", res.stdout)
                self.assertIsNotNone(match, res.stdout)
                assert match is not None
                watchdog_pid = int(match.group(1))
                self.assertGreater(watchdog_pid, 1, "watchdog pid must be a real process")

                deadline = time.monotonic() + 5.0
                while time.monotonic() < deadline:
                    if (
                        sleep_log.is_file()
                        and docker_log.is_file()
                        and "down -v --remove-orphans" in docker_log.read_text(encoding="utf-8")
                        and not state_dir.exists()
                    ):
                        break
                    time.sleep(0.05)

                self.assertTrue(sleep_log.is_file(), "watchdog sleep did not execute")
                self.assertEqual(sleep_log.read_text(encoding="utf-8").splitlines()[-1], "900")
                self.assertIn("down -v --remove-orphans", docker_log.read_text(encoding="utf-8"))
                self.assertFalse(state_dir.exists(), "watchdog did not clean up state_dir via down.sh")
            finally:
                if watchdog_pid is not None and watchdog_pid > 1:
                    try:
                        os.kill(watchdog_pid, signal.SIGTERM)
                    except ProcessLookupError:
                        pass

    def test_run_tf_apply_rejects_plan_sha256_mismatch_without_applying(self):
        plan_bytes = b"terraform-plan-bytes-v1\n"
        actual_sha = hashlib.sha256(plan_bytes).hexdigest()
        wrong_sha = ("0" if actual_sha[0] != "0" else "1") + actual_sha[1:]

        with MockWindmillServer(
            expected_token="wm-test-token",
            variables={
                "f/vault/vault_addr": {"value": "http://127.0.0.1:8200", "is_secret": False},
                "f/vault/vault_token": {"value": "hvs.test-token", "is_secret": True},
            },
        ) as server:
            with tempfile.TemporaryDirectory() as tmp:
                tmp_path = Path(tmp)
                mock_bin = tmp_path / "bin"
                mock_bin.mkdir()
                tf_log = tmp_path / "terraform.log"
                write_executable(
                    mock_bin / "terraform",
                    "#!/usr/bin/env bash\n"
                    f'echo "$*" >> "{tf_log}"\n'
                    "exit 0\n",
                )
                plans_dir = tmp_path / "plans"
                plans_dir.mkdir()
                plan_file = plans_dir / "plan-mismatch.tfplan"
                plan_file.write_bytes(plan_bytes)
                workdir = tmp_path / "work"
                workdir.mkdir()
                env = {
                    "PATH": f"{mock_bin}:{os.environ.get('PATH', '/usr/bin:/bin')}",
                    "HOME": str(tmp_path),
                    "WM_TOKEN": "wm-test-token",
                    "WM_WORKSPACE": "ops",
                    "BASE_INTERNAL_URL": server.base_url,
                }
                mismatch = run_script_with_plans_dir(
                    RUN_TF_APPLY_SH,
                    plans_dir,
                    ["plan-mismatch", wrong_sha, "note", ""],
                    env=env,
                    cwd=workdir,
                )
                self.assertNotEqual(mismatch.returncode, 0)
                self.assertIn("Plan SHA-256 mismatch", mismatch.stderr)
                self.assertFalse(tf_log.exists(), "terraform must not run on SHA mismatch")
                self.assertEqual(server.requests, [], "vault_token must not be fetched on SHA mismatch")
                self.assertTrue(plan_file.is_file())
                self.assertFalse((workdir / "result.json").exists())

                for bad_args in (
                    ["plan-mismatch", "", "note", ""],
                    ["plan-mismatch", "not-a-sha", "note", ""],
                    ["../escape", actual_sha, "note", ""],
                ):
                    res = run_script_with_plans_dir(
                        RUN_TF_APPLY_SH,
                        plans_dir,
                        bad_args,
                        env=env,
                        cwd=workdir,
                    )
                    self.assertNotEqual(res.returncode, 0, f"expected failure for {bad_args}")
                self.assertFalse(tf_log.exists())

    def test_run_tf_apply_succeeds_once_and_deletes_plan_for_single_use(self):
        plan_bytes = b"terraform-plan-single-use\n"
        good_sha = hashlib.sha256(plan_bytes).hexdigest()

        with MockWindmillServer(
            expected_token="wm-test-token",
            variables={
                "f/vault/vault_addr": {"value": "http://127.0.0.1:8200", "is_secret": False},
                "f/vault/vault_token": {"value": "hvs.test-token", "is_secret": True},
            },
        ) as server:
            with tempfile.TemporaryDirectory() as tmp:
                tmp_path = Path(tmp)
                mock_bin = tmp_path / "bin"
                mock_bin.mkdir()
                tf_log = tmp_path / "terraform.log"
                write_executable(
                    mock_bin / "terraform",
                    "#!/usr/bin/env bash\n"
                    'has_token=0\n'
                    'if [[ "${VAULT_TOKEN:-}" == "hvs.test-token" ]]; then has_token=1; fi\n'
                    f'echo "VAULT_TOKEN_OK=${{has_token}} $*" >> "{tf_log}"\n'
                    "exit 0\n",
                )
                plans_dir = tmp_path / "plans"
                plans_dir.mkdir()
                plan_file = plans_dir / "plan-once.tfplan"
                plan_file.write_bytes(plan_bytes)
                workdir = tmp_path / "work"
                workdir.mkdir()
                env = {
                    "PATH": f"{mock_bin}:{os.environ.get('PATH', '/usr/bin:/bin')}",
                    "HOME": str(tmp_path),
                    "WM_TOKEN": "wm-test-token",
                    "WM_WORKSPACE": "ops",
                    "BASE_INTERNAL_URL": server.base_url,
                }
                res1 = run_script_with_plans_dir(
                    RUN_TF_APPLY_SH,
                    plans_dir,
                    ["plan-once", good_sha, "approved by op", "gke-ctx"],
                    env=env,
                    cwd=workdir,
                )
                self.assertEqual(res1.returncode, 0, res1.stderr)
                tf_lines = tf_log.read_text(encoding="utf-8").splitlines()
                self.assertEqual(len(tf_lines), 2)
                self.assertIn("VAULT_TOKEN_OK=1", tf_lines[0])
                self.assertIn("init -lockfile=readonly -input=false", tf_lines[0])
                self.assertIn("VAULT_TOKEN_OK=1", tf_lines[1])
                self.assertIn("apply -input=false -no-color -auto-approve", tf_lines[1])
                self.assertIn("plan-once.tfplan", tf_lines[1])
                result_data = json.loads((workdir / "result.json").read_text(encoding="utf-8"))
                self.assertEqual(
                    result_data,
                    {
                        "plan_id": "plan-once",
                        "plan_sha256": good_sha,
                        "approver_note": "approved by op",
                        "kubeconfig_context": "gke-ctx",
                        "applied": True,
                    },
                )
                self.assertFalse(plan_file.exists(), "single-use plan file must be deleted after apply")

                res2 = run_script_with_plans_dir(
                    RUN_TF_APPLY_SH,
                    plans_dir,
                    ["plan-once", good_sha, "replay", "gke-ctx"],
                    env=env,
                    cwd=workdir,
                )
                self.assertNotEqual(res2.returncode, 0, "replaying apply on consumed plan must fail")
                self.assertIn("not found", res2.stderr)
                self.assertEqual(len(tf_log.read_text(encoding="utf-8").splitlines()), 2)

    def test_vault_tf_plan_flow_is_read_only_and_cannot_reach_apply(self):
        flow_files = sorted(
            str(p.relative_to(WORKSPACE_DIR)) for p in WORKSPACE_DIR.rglob("flow.yaml")
        )
        self.assertEqual(
            flow_files,
            ["f/vault/vault_tf_apply.flow/flow.yaml", "f/vault/vault_tf_plan.flow/flow.yaml"],
        )

        plan_flow = yaml.safe_load(PLAN_FLOW_YAML.read_text(encoding="utf-8"))
        plan_main_modules = plan_flow["value"]["modules"]
        self.assertEqual(len(plan_main_modules), 1)
        self.assertEqual(plan_main_modules[0]["id"], "plan")
        self.assertEqual(plan_main_modules[0]["value"]["type"], "script")
        self.assertEqual(plan_main_modules[0]["value"]["path"], "f/vault/run_tf_plan")
        plan_modules = collect_flow_modules(plan_flow["value"])
        self.assertEqual([m["id"] for m in plan_modules], ["plan", "failure"])
        for mod in plan_modules:
            self.assertNotIn("apply", str(mod.get("id", "")).lower())
            self.assertNotIn("apply", str((mod.get("value") or {}).get("path", "")).lower())
        self.assertIn("failure_module", plan_flow["value"])
        self.assertNotIn("preprocessor_module", plan_flow["value"])

        apply_flow = yaml.safe_load(APPLY_FLOW_YAML.read_text(encoding="utf-8"))
        apply_main_modules = apply_flow["value"]["modules"]
        self.assertEqual([m["id"] for m in apply_main_modules], ["apply"])
        apply_modules = collect_flow_modules(apply_flow["value"])
        self.assertEqual([m["id"] for m in apply_modules], ["apply", "failure"])
        apply_mod = apply_main_modules[0]
        self.assertEqual(apply_mod["value"]["type"], "script")
        self.assertEqual(apply_mod["value"]["path"], "f/vault/run_tf_apply")
        self.assertEqual(
            apply_mod["value"]["input_transforms"]["plan_id"]["expr"],
            "flow_input.plan_id",
        )
        self.assertEqual(
            apply_mod["value"]["input_transforms"]["expected_plan_sha256"]["type"],
            "javascript",
        )
        self.assertEqual(
            apply_mod["value"]["input_transforms"]["expected_plan_sha256"]["expr"],
            "flow_input.plan_sha256",
        )
        self.assertIn("failure_module", apply_flow["value"])
        self.assertNotIn("preprocessor_module", apply_flow["value"])

    def test_both_flows_wire_failure_module_to_tf_notify_only_on_failure(self):
        self.assertTrue(TF_NOTIFY_SH.is_file())
        self.assertTrue(os.access(TF_NOTIFY_SH, os.X_OK), f"{TF_NOTIFY_SH} must be executable")
        self.assertTrue(TF_NOTIFY_YAML.is_file())

        notify_meta = yaml.safe_load(TF_NOTIFY_YAML.read_text(encoding="utf-8"))
        self.assertEqual(notify_meta["kind"], "script")
        self.assertEqual(notify_meta["language"], "bash")
        self.assertEqual(
            notify_meta["schema"]["order"],
            ["flow_name", "run_id", "step_id", "error_message", "plan_id", "error_name"],
        )
        self.assertEqual(notify_meta["schema"]["required"], [])

        notify_sh = TF_NOTIFY_SH.read_text(encoding="utf-8")
        self.assertIn("variables/get_value/f/vault/vault_notify_token", notify_sh)
        self.assertNotIn("variables/get_value/f/vault/vault_token", notify_sh)
        self.assertIn("/v1/kv/data/notify/discord/windmill", notify_sh)

        for flow_path, expected_flow_name, expected_step_id in (
            (PLAN_FLOW_YAML, "f/vault/vault_tf_plan", "plan"),
            (APPLY_FLOW_YAML, "f/vault/vault_tf_apply", "apply"),
        ):
            flow = yaml.safe_load(flow_path.read_text(encoding="utf-8"))
            val = flow["value"]
            for mod in val["modules"]:
                self.assertNotIn("tf_notify", str((mod.get("value") or {}).get("path", "")))
                self.assertFalse(bool(mod.get("continue_on_error")))

            self.assertIn("failure_module", val, f"{flow_path} missing failure_module")
            fm = val["failure_module"]
            self.assertEqual(fm["id"], "failure")
            self.assertNotIn("retry", fm)
            fm_val = fm["value"]
            self.assertEqual(fm_val["type"], "script")
            self.assertEqual(fm_val["path"], "f/vault/tf_notify")
            transforms = fm_val["input_transforms"]
            self.assertEqual(
                transforms["flow_name"],
                {"type": "static", "value": expected_flow_name},
            )
            self.assertEqual(
                transforms["run_id"],
                {"type": "javascript", "expr": 'flow_job_id ?? ""'},
            )
            self.assertEqual(
                transforms["step_id"],
                {"type": "javascript", "expr": f'error.step_id ?? "{expected_step_id}"'},
            )
            self.assertEqual(
                transforms["error_message"],
                {"type": "javascript", "expr": 'error.message ?? ""'},
            )
            self.assertEqual(
                transforms["plan_id"],
                {"type": "javascript", "expr": 'flow_input.plan_id ?? ""'},
            )
            self.assertEqual(
                transforms["error_name"],
                {"type": "javascript", "expr": 'error.name ?? ""'},
            )

    def test_tf_notify_reads_openbao_kv_and_posts_compact_discord_payload(self):
        fake_notify_token = "hvs.notify-secret-token"
        fake_tf_token = "hvs.tf-secret-unused"
        long_err = (
            "Error calling 'https://discord.com/api/webhooks/1234567890/u027LEAKED-WH' "
            "with token hvs.LEAKED_VAULT_TOKEN_999 and Bearer eyJ.secret.jwt: "
            + ("X" * 500)
        )

        with MockWebhookCaptureServer(response_status=204) as webhook:
            webhook_url = f"{webhook.base_url}/api/webhooks/12345/fake-secret-hook"
            with MockOpenBaoServer(
                expected_token=fake_notify_token,
                kv_secrets={"notify/discord/windmill": {"url": webhook_url}},
            ) as openbao:
                with MockWindmillServer(
                    expected_token="wm-test-token",
                    variables={
                        "f/vault/vault_addr": {"value": openbao.base_url, "is_secret": False},
                        "f/vault/vault_token": {"value": fake_tf_token, "is_secret": True},
                        "f/vault/vault_notify_token": {"value": fake_notify_token, "is_secret": True},
                    },
                ) as windmill:
                    with tempfile.TemporaryDirectory() as tmp:
                        workdir = Path(tmp) / "work"
                        workdir.mkdir()
                        base_env = {
                            "PATH": os.environ.get("PATH", "/usr/bin:/bin"),
                            "HOME": tmp,
                            "WM_TOKEN": "wm-test-token",
                            "WM_WORKSPACE": "ops",
                            "BASE_INTERNAL_URL": windmill.base_url,
                        }
                        loopback_env = {
                            **base_env,
                            "TF_NOTIFY_ALLOW_LOOPBACK_WEBHOOK": "1",
                        }

                        res = subprocess.run(
                            [
                                str(TF_NOTIFY_SH),
                                "f/vault/vault_tf_apply",
                                "01945000-0000-7000-8000-000000000001",
                                "apply",
                                long_err,
                                "vault-20261207-plan1",
                                "ExitStatus",
                            ],
                            env=loopback_env,
                            cwd=str(workdir),
                            text=True,
                            capture_output=True,
                        )
                        self.assertEqual(res.returncode, 0, res.stderr)

                        for secret in (fake_notify_token, fake_tf_token, "fake-secret-hook", webhook_url):
                            self.assertNotIn(secret, res.stdout)
                            self.assertNotIn(secret, res.stderr)

                        result_text = (workdir / "result.json").read_text(encoding="utf-8")
                        for secret in (fake_notify_token, fake_tf_token, "fake-secret-hook", webhook_url):
                            self.assertNotIn(secret, result_text)
                        result_data = json.loads(result_text)
                        self.assertNotIn("recover", result_data)
                        self.assertEqual(
                            result_data,
                            {
                                "notified": True,
                                "flow": "f/vault/vault_tf_apply",
                                "run_id": "01945000-0000-7000-8000-000000000001",
                                "step_id": "apply",
                                "plan_id": "vault-20261207-plan1",
                                "http_status": 204,
                            },
                        )

                        wm_paths = [r["path"] for r in windmill.requests]
                        self.assertIn("/api/w/ops/variables/get_value/f/vault/vault_notify_token", wm_paths)
                        self.assertNotIn("/api/w/ops/variables/get_value/f/vault/vault_token", wm_paths)

                        self.assertEqual(len(openbao.requests), 1)
                        self.assertEqual(openbao.requests[0]["path"], "/v1/kv/data/notify/discord/windmill")
                        self.assertEqual(openbao.requests[0]["vault_token"], fake_notify_token)

                        self.assertEqual(len(webhook.requests), 1)
                        req = webhook.requests[0]
                        self.assertEqual(req["path"], "/api/webhooks/12345/fake-secret-hook")
                        self.assertEqual(req["content_type"], "application/json")
                        payload = req["json"]
                        self.assertIsInstance(payload, dict)
                        self.assertEqual(len(payload["embeds"]), 1)
                        embed = payload["embeds"][0]
                        self.assertEqual(embed["title"], "Windmill failure: f/vault/vault_tf_apply")
                        self.assertEqual(embed["color"], 15158332)
                        self.assertEqual(
                            embed["fields"],
                            [
                                {"name": "flow", "value": "f/vault/vault_tf_apply", "inline": True},
                                {"name": "run_id", "value": "01945000-0000-7000-8000-000000000001", "inline": True},
                                {"name": "step", "value": "apply", "inline": True},
                                {"name": "plan_id", "value": "vault-20261207-plan1", "inline": True},
                            ],
                        )
                        desc = embed["description"]
                        self.assertLessEqual(len(desc), 403)
                        self.assertTrue(desc.endswith("..."))
                        self.assertIn("'[REDACTED-WEBHOOK]'", desc)
                        self.assertIn("[REDACTED-TOKEN]", desc)
                        self.assertIn("Bearer [REDACTED]", desc)
                        for leaked in (
                            "1234567890",
                            "u027LEAKED-WH",
                            "LEAKED-WH",
                            "LEAKED_VAULT_TOKEN_999",
                            "eyJ.secret.jwt",
                        ):
                            self.assertNotIn(leaked, desc)

                        webhook.requests.clear()
                        res_no_plan = subprocess.run(
                            [
                                str(TF_NOTIFY_SH),
                                "f/vault/vault_tf_plan",
                                "01945000-0000-7000-8000-000000000002",
                                "plan",
                                "terraform plan failed",
                                "",
                                "ExitStatus",
                            ],
                            env=loopback_env,
                            cwd=str(workdir),
                            text=True,
                            capture_output=True,
                        )
                        self.assertEqual(res_no_plan.returncode, 0, res_no_plan.stderr)
                        self.assertEqual(len(webhook.requests), 1)
                        no_plan_fields = webhook.requests[0]["json"]["embeds"][0]["fields"]
                        self.assertEqual([f["name"] for f in no_plan_fields], ["flow", "run_id", "step"])

                        webhook.requests.clear()
                        res_no_loopback = subprocess.run(
                            [str(TF_NOTIFY_SH), "f/vault/vault_tf_plan", "run-3", "plan", "err", "", "ExitStatus"],
                            env=base_env,
                            cwd=str(workdir),
                            text=True,
                            capture_output=True,
                        )
                        self.assertNotEqual(res_no_loopback.returncode, 0)
                        self.assertIn("failed allowlist check", res_no_loopback.stderr)
                        self.assertEqual(webhook.requests, [])
                        self.assertNotIn("fake-secret-hook", res_no_loopback.stdout)
                        self.assertNotIn("fake-secret-hook", res_no_loopback.stderr)

                        for bad_url in (
                            "https://evil.example/api/webhooks/1/x",
                            "https://discord.com.evil.example/api/webhooks/1/x",
                        ):
                            openbao.kv_secrets["notify/discord/windmill"] = {"url": bad_url}
                            res_bad_url = subprocess.run(
                                [str(TF_NOTIFY_SH), "f/vault/vault_tf_plan", "run-4", "plan", "err", "", "ExitStatus"],
                                env=loopback_env,
                                cwd=str(workdir),
                                text=True,
                                capture_output=True,
                            )
                            self.assertNotEqual(res_bad_url.returncode, 0, bad_url)
                            self.assertIn("failed allowlist check", res_bad_url.stderr, bad_url)
                            self.assertNotIn(bad_url, res_bad_url.stderr)
                        self.assertEqual(webhook.requests, [])

                        openbao.kv_secrets["notify/discord/windmill"] = {"url": webhook_url}
                        windmill.variables["f/vault/vault_notify_token"]["value"] = "hvs.wrong-token"
                        res_403 = subprocess.run(
                            [str(TF_NOTIFY_SH), "f/vault/vault_tf_plan", "run-5", "plan", "err", "", "ExitStatus"],
                            env=loopback_env,
                            cwd=str(workdir),
                            text=True,
                            capture_output=True,
                        )
                        self.assertNotEqual(res_403.returncode, 0)
                        self.assertNotIn("hvs.wrong-token", res_403.stderr)
                        self.assertEqual(webhook.requests, [])

                        del windmill.variables["f/vault/vault_notify_token"]
                        openbao.requests.clear()
                        res_missing_var = subprocess.run(
                            [str(TF_NOTIFY_SH), "f/vault/vault_tf_plan", "run-6", "plan", "err", "", "ExitStatus"],
                            env=loopback_env,
                            cwd=str(workdir),
                            text=True,
                            capture_output=True,
                        )
                        self.assertNotEqual(res_missing_var.returncode, 0)
                        self.assertIn("vault_notify_token", res_missing_var.stderr)
                        self.assertEqual(openbao.requests, [])
                        self.assertEqual(webhook.requests, [])

        apply_script_meta = yaml.safe_load(RUN_TF_APPLY_YAML.read_text(encoding="utf-8"))
        self.assertTrue({"plan_id", "expected_plan_sha256"} <= set(apply_script_meta["schema"]["required"]))
        self.assertEqual(
            apply_script_meta["schema"]["properties"]["expected_plan_sha256"]["pattern"],
            "^[0-9a-f]{64}$",
        )
        for req_key in ("plan_id", "expected_plan_sha256"):
            self.assertNotIn("default", apply_script_meta["schema"]["properties"][req_key])

    def test_apply_flow_uses_community_edition_only_and_validates_plan_sha256(self):
        for yaml_path in sorted(WORKSPACE_DIR.rglob("*.yaml")):
            raw = yaml_path.read_text(encoding="utf-8")
            for ee_widget in ("suspend", "resume_form", "user_auth_required", "approval_gate"):
                self.assertNotIn(ee_widget, raw, f"forbidden widget {ee_widget} in {yaml_path}")
            parsed = yaml.safe_load(raw)
            self.assertNotEqual(parsed.get("kind"), "approval", f"forbidden kind: approval in {yaml_path}")

        apply_flow = yaml.safe_load(APPLY_FLOW_YAML.read_text(encoding="utf-8"))
        sha_prop = apply_flow["schema"]["properties"]["plan_sha256"]
        pattern = sha_prop["pattern"]
        self.assertEqual(pattern, "^[0-9a-f]{64}$")
        self.assertIsNotNone(re.fullmatch(pattern, "a" * 64))
        self.assertIsNotNone(re.fullmatch(pattern, "0123456789abcdef" * 4))
        for invalid in ("", "A" * 64, "a" * 63, "a" * 65, "g" + ("a" * 63)):
            self.assertIsNone(re.fullmatch(pattern, invalid), f"pattern unexpectedly matched {invalid!r}")

    def test_readme_forbids_all_interfaces_port_forward_and_least_privilege_claim(self):
        windmill_readme = README_PATH.read_text(encoding="utf-8")
        vault_readme = VAULT_README_PATH.read_text(encoding="utf-8")
        arch_doc = ARCH_DOC_PATH.read_text(encoding="utf-8")

        self.assertNotIn("0.0.0.0", windmill_readme)
        self.assertNotIn("0.0.0.0", vault_readme)
        self.assertIn("--address <docker0-ip>", windmill_readme)
        self.assertIsNone(re.search(r"least[- ]privilege", windmill_readme, re.I))
        self.assertIsNone(re.search(r"least[- ]privilege", vault_readme, re.I))
        for line in arch_doc.splitlines():
            if "vault-terraform" in line:
                self.assertIsNone(re.search(r"least[- ]privilege", line, re.I), line)
        for ee_ref in ("resume_form", "user_auth_required", "approval_gate"):
            self.assertNotIn(ee_ref, windmill_readme)
        for notify_doc in (
            "kv/notify/discord/windmill",
            "windmill-notify",
            "f/vault/vault_notify_token",
            "bao kv put",
        ):
            self.assertIn(notify_doc, windmill_readme)

    def test_down_sh_refuses_to_delete_state_when_compose_teardown_fails(self):
        with tempfile.TemporaryDirectory() as tmp:
            tmp_path = Path(tmp)
            mock_bin = tmp_path / "bin"
            mock_bin.mkdir()
            write_executable(
                mock_bin / "docker",
                "#!/usr/bin/env bash\n"
                'echo "simulated compose failure" >&2\n'
                "exit 42\n",
            )
            state_dir = tmp_path / "state_fail"
            state_dir.mkdir()
            runtime_env = state_dir / "runtime.env"
            runtime_env.write_text("WINDMILL_DB_PASSWORD=ephemeral\n", encoding="utf-8")

            res_fail = subprocess.run(
                [str(DOWN_SH), "--state-dir", str(state_dir)],
                env={"PATH": f"{mock_bin}:{os.environ.get('PATH', '/usr/bin:/bin')}", "HOME": str(tmp_path)},
                text=True,
                capture_output=True,
            )
            self.assertNotEqual(res_fail.returncode, 0)
            self.assertNotIn("torn down", res_fail.stdout)
            self.assertIn("preserving", res_fail.stderr)
            self.assertTrue(state_dir.is_dir(), "state_dir must be preserved when compose down fails")
            self.assertTrue(runtime_env.is_file(), "runtime.env must be preserved when compose down fails")

            no_docker_bin = tmp_path / "no_docker_bin"
            no_docker_bin.mkdir()
            for tool in ("bash", "dirname", "basename", "cat", "rm", "mkdir", "id", "env", "printf", "pwd", "kill"):
                resolved = shutil.which(tool)
                if resolved:
                    os.symlink(resolved, no_docker_bin / tool)

            res_missing = subprocess.run(
                [str(DOWN_SH), "--state-dir", str(state_dir)],
                env={"PATH": str(no_docker_bin), "HOME": str(tmp_path)},
                text=True,
                capture_output=True,
            )
            self.assertNotEqual(res_missing.returncode, 0)
            self.assertNotIn("torn down", res_missing.stdout)
            self.assertIn("docker", res_missing.stderr)
            self.assertTrue(state_dir.is_dir(), "state_dir must be preserved when docker is missing from PATH")
            self.assertTrue(runtime_env.is_file(), "runtime.env must be preserved when docker is missing from PATH")

            ok_bin = tmp_path / "ok_bin"
            ok_bin.mkdir()
            write_executable(
                ok_bin / "docker",
                "#!/usr/bin/env bash\nexit 0\n",
            )
            for bad_state in ("", "/", "//", "//.", "//..", "///", "/.", "/..", "/tmp", "/tmp/..", "/nonexistent/.."):
                bad_res = subprocess.run(
                    [str(DOWN_SH), "--state-dir", bad_state],
                    env={"PATH": f"{ok_bin}:{os.environ.get('PATH', '/usr/bin:/bin')}", "HOME": str(tmp_path)},
                    cwd=str(state_dir),
                    text=True,
                    capture_output=True,
                )
                self.assertNotEqual(bad_res.returncode, 0, f"expected failure for down.sh --state-dir {bad_state!r}")
                self.assertTrue(runtime_env.is_file(), f"--state-dir {bad_state!r} must not delete cwd")

                env_bad = subprocess.run(
                    [str(DOWN_SH)],
                    env={
                        "PATH": f"{ok_bin}:{os.environ.get('PATH', '/usr/bin:/bin')}",
                        "HOME": str(tmp_path),
                        "WINDMILL_STATE_DIR": bad_state,
                    },
                    cwd=str(state_dir),
                    text=True,
                    capture_output=True,
                )
                self.assertNotEqual(env_bad.returncode, 0, f"expected failure for down.sh WINDMILL_STATE_DIR={bad_state!r}")
                self.assertTrue(runtime_env.is_file(), f"WINDMILL_STATE_DIR={bad_state!r} must not delete cwd")

                up_bad = subprocess.run(
                    [str(UP_SH), "--validate-only", "--state-dir", bad_state],
                    env={"PATH": f"{ok_bin}:{os.environ.get('PATH', '/usr/bin:/bin')}", "HOME": str(tmp_path), "WINDMILL_ENV_FILE": "/nonexistent/.env"},
                    cwd=str(state_dir),
                    text=True,
                    capture_output=True,
                )
                self.assertNotEqual(up_bad.returncode, 0, f"expected failure for up.sh --state-dir {bad_state!r}")

                up_env_bad = subprocess.run(
                    [str(UP_SH), "--validate-only"],
                    env={
                        "PATH": f"{ok_bin}:{os.environ.get('PATH', '/usr/bin:/bin')}",
                        "HOME": str(tmp_path),
                        "WINDMILL_ENV_FILE": "/nonexistent/.env",
                        "WINDMILL_STATE_DIR": bad_state,
                    },
                    cwd=str(state_dir),
                    text=True,
                    capture_output=True,
                )
                self.assertNotEqual(up_env_bad.returncode, 0, f"expected failure for up.sh WINDMILL_STATE_DIR={bad_state!r}")

                load_bad = subprocess.run(
                    [str(LOAD_TOKEN_SH), "--provider", "env", "--state-dir", bad_state],
                    env={"PATH": f"{ok_bin}:{os.environ.get('PATH', '/usr/bin:/bin')}", "HOME": str(tmp_path), "VAULT_TOKEN": "hvs.test"},
                    cwd=str(state_dir),
                    text=True,
                    capture_output=True,
                )
                self.assertNotEqual(load_bad.returncode, 0, f"expected failure for load-vault-token.sh --state-dir {bad_state!r}")

                load_env_bad = subprocess.run(
                    [str(LOAD_TOKEN_SH), "--provider", "env"],
                    env={
                        "PATH": f"{ok_bin}:{os.environ.get('PATH', '/usr/bin:/bin')}",
                        "HOME": str(tmp_path),
                        "VAULT_TOKEN": "hvs.test",
                        "WINDMILL_STATE_DIR": bad_state,
                    },
                    cwd=str(state_dir),
                    text=True,
                    capture_output=True,
                )
                self.assertNotEqual(load_env_bad.returncode, 0, f"expected failure for load-vault-token.sh WINDMILL_STATE_DIR={bad_state!r}")

            symlink_target = tmp_path / "victim_dir"
            symlink_target.mkdir()
            (symlink_target / "sub").mkdir()
            (symlink_target / "keep.txt").write_text("do-not-delete\n", encoding="utf-8")
            (symlink_target / "runtime.env").write_text("WINDMILL_DB_PASSWORD=ephemeral\n", encoding="utf-8")
            symlink_state = tmp_path / "symlink_state"
            os.symlink(symlink_target, symlink_state)
            for sym_arg in (
                str(symlink_state),
                f"{symlink_state}//",
                f"{symlink_state}/.",
                f"{symlink_state}/sub/..",
            ):
                for script in (DOWN_SH, UP_SH, LOAD_TOKEN_SH):
                    args = ["--validate-only", "--state-dir", sym_arg] if script == UP_SH else ["--state-dir", sym_arg]
                    if script == LOAD_TOKEN_SH:
                        args = ["--provider", "env", "--state-dir", sym_arg]
                    sym_res = subprocess.run(
                        [str(script), *args],
                        env={"PATH": f"{ok_bin}:{os.environ.get('PATH', '/usr/bin:/bin')}", "HOME": str(tmp_path), "VAULT_TOKEN": "hvs.test", "WINDMILL_ENV_FILE": "/nonexistent/.env"},
                        text=True,
                        capture_output=True,
                    )
                    self.assertNotEqual(sym_res.returncode, 0, f"symlink state_dir {sym_arg!r} must fail in {script.name}")
            self.assertTrue((symlink_target / "keep.txt").is_file())
            self.assertTrue((symlink_target / "runtime.env").is_file())

            sym_env_state = tmp_path / "sym_env_state"
            sym_env_state.mkdir()
            os.symlink(symlink_target / "runtime.env", sym_env_state / "runtime.env")
            load_sym_env = subprocess.run(
                [str(LOAD_TOKEN_SH), "--provider", "env", "--state-dir", str(sym_env_state)],
                env={"PATH": f"{ok_bin}:{os.environ.get('PATH', '/usr/bin:/bin')}", "HOME": str(tmp_path), "VAULT_TOKEN": "hvs.test"},
                text=True,
                capture_output=True,
            )
            self.assertNotEqual(load_sym_env.returncode, 0)
            down_sym_env = subprocess.run(
                [str(DOWN_SH), "--state-dir", str(sym_env_state)],
                env={"PATH": f"{ok_bin}:{os.environ.get('PATH', '/usr/bin:/bin')}", "HOME": str(tmp_path)},
                text=True,
                capture_output=True,
            )
            self.assertNotEqual(down_sym_env.returncode, 0)
            self.assertTrue((symlink_target / "runtime.env").is_file())

            extra_dir = tmp_path / "non_empty_state"
            extra_dir.mkdir()
            (extra_dir / "runtime.env").write_text("WINDMILL_DB_PASSWORD=ephemeral\n", encoding="utf-8")
            (extra_dir / "unrelated-user-file.txt").write_text("keep\n", encoding="utf-8")
            partial_down = subprocess.run(
                [str(DOWN_SH), "--state-dir", str(extra_dir)],
                env={"PATH": f"{ok_bin}:{os.environ.get('PATH', '/usr/bin:/bin')}", "HOME": str(tmp_path)},
                text=True,
                capture_output=True,
            )
            self.assertEqual(partial_down.returncode, 0, partial_down.stderr)
            self.assertFalse((extra_dir / "runtime.env").exists())
            self.assertTrue((extra_dir / "unrelated-user-file.txt").is_file())

    def test_down_sh_cancels_systemd_user_ttl_timer_and_service(self):
        with tempfile.TemporaryDirectory() as tmp:
            tmp_path = Path(tmp)
            mock_bin = tmp_path / "bin"
            mock_bin.mkdir()
            docker_log = tmp_path / "docker.log"
            systemctl_log = tmp_path / "systemctl.log"
            write_executable(
                mock_bin / "docker",
                "#!/usr/bin/env bash\n"
                f'echo "$*" >> "{docker_log}"\n'
                "exit 0\n",
            )
            write_executable(
                mock_bin / "systemctl",
                "#!/usr/bin/env bash\n"
                f'echo "$*" >> "{systemctl_log}"\n'
                "exit 0\n",
            )
            env = {
                "PATH": f"{mock_bin}:{os.environ.get('PATH', '/usr/bin:/bin')}",
                "HOME": str(tmp_path),
            }

            state_manual = tmp_path / "state_manual"
            state_manual.mkdir()
            (state_manual / "runtime.env").write_text("WINDMILL_DB_PASSWORD=ephemeral\n", encoding="utf-8")
            res_manual = subprocess.run(
                [str(DOWN_SH), "--state-dir", str(state_manual)],
                env=env,
                text=True,
                capture_output=True,
            )
            self.assertEqual(res_manual.returncode, 0, res_manual.stderr)
            self.assertFalse(state_manual.exists())
            self.assertTrue(systemctl_log.is_file(), "systemctl was not called to cancel TTL timer")
            manual_calls = systemctl_log.read_text(encoding="utf-8").splitlines()
            self.assertIn("--user stop nacfson-windmill-ttl.timer", manual_calls)
            self.assertIn("--user stop nacfson-windmill-ttl.service", manual_calls)
            self.assertIn(
                "--user reset-failed nacfson-windmill-ttl.timer nacfson-windmill-ttl.service",
                manual_calls,
            )

            systemctl_log.unlink()
            state_ttl = tmp_path / "state_ttl"
            state_ttl.mkdir()
            (state_ttl / "runtime.env").write_text("WINDMILL_DB_PASSWORD=ephemeral\n", encoding="utf-8")
            res_ttl = subprocess.run(
                [str(DOWN_SH), "--reason", "ttl-expired", "--state-dir", str(state_ttl)],
                env=env,
                text=True,
                capture_output=True,
            )
            self.assertEqual(res_ttl.returncode, 0, res_ttl.stderr)
            self.assertFalse(state_ttl.exists())
            self.assertTrue(systemctl_log.is_file(), "systemctl was not called to cancel TTL timer")
            ttl_calls = systemctl_log.read_text(encoding="utf-8").splitlines()
            self.assertIn("--user stop nacfson-windmill-ttl.timer", ttl_calls)
            self.assertNotIn("--user stop nacfson-windmill-ttl.service", ttl_calls)
            self.assertIn(
                "--user reset-failed nacfson-windmill-ttl.timer nacfson-windmill-ttl.service",
                ttl_calls,
            )

    def test_down_sh_terminates_live_watchdog_pid(self):
        real_sleep = shutil.which("sleep")
        self.assertIsNotNone(real_sleep)
        assert real_sleep is not None
        with tempfile.TemporaryDirectory() as tmp:
            tmp_path = Path(tmp)
            mock_bin = tmp_path / "bin"
            mock_bin.mkdir()
            write_executable(
                mock_bin / "docker",
                "#!/usr/bin/env bash\n"
                "exit 0\n",
            )
            write_executable(
                mock_bin / "systemctl",
                "#!/usr/bin/env bash\n"
                "exit 1\n",
            )
            state_dir = tmp_path / "state"
            state_dir.mkdir()
            (state_dir / "runtime.env").write_text("WINDMILL_DB_PASSWORD=ephemeral\n", encoding="utf-8")

            watchdog = subprocess.Popen([real_sleep, "60"])
            try:
                (state_dir / "watchdog.pid").write_text(f"{watchdog.pid}\n", encoding="utf-8")
                res = subprocess.run(
                    [str(DOWN_SH), "--state-dir", str(state_dir)],
                    env={
                        "PATH": f"{mock_bin}:{os.environ.get('PATH', '/usr/bin:/bin')}",
                        "HOME": str(tmp_path),
                    },
                    text=True,
                    capture_output=True,
                )
                self.assertEqual(res.returncode, 0, res.stderr)
                self.assertFalse(state_dir.exists())
                try:
                    watchdog.wait(timeout=1.5)
                except subprocess.TimeoutExpired:
                    self.fail("down.sh did not terminate live watchdog process")
            finally:
                if watchdog.poll() is None:
                    watchdog.kill()
                    watchdog.wait(timeout=3)

    def test_load_vault_token_upserts_only_single_secret_variable(self):
        with MockWindmillServer(expected_token="superadmin-secret-xyz") as server:
            with tempfile.TemporaryDirectory() as tmp:
                tmp_path = Path(tmp)
                state_dir = tmp_path / "state"
                state_dir.mkdir()
                runtime_env = state_dir / "runtime.env"
                runtime_env.write_text(
                    f"WINDMILL_PORT={server.port}\n"
                    "WINDMILL_WORKSPACE=ops\n"
                    "WINDMILL_SUPERADMIN_SECRET=superadmin-secret-xyz\n",
                    encoding="utf-8",
                )
                base_env = {"PATH": os.environ.get("PATH", "/usr/bin:/bin"), "HOME": str(tmp_path)}

                res_create = subprocess.run(
                    [str(LOAD_TOKEN_SH), "--provider", "env", "--state-dir", str(state_dir)],
                    env={**base_env, "VAULT_TOKEN": "hvs.first-secret-111"},
                    text=True,
                    capture_output=True,
                )
                self.assertEqual(res_create.returncode, 0, res_create.stderr)
                self.assertNotIn("hvs.first-secret-111", res_create.stdout)
                self.assertNotIn("hvs.first-secret-111", res_create.stderr)
                self.assertNotIn("hvs.first-secret-111", runtime_env.read_text(encoding="utf-8"))
                self.assertEqual(set(server.variables.keys()), {"f/vault/vault_token"})
                self.assertEqual(
                    server.variables["f/vault/vault_token"]["value"],
                    "hvs.first-secret-111",
                )
                self.assertIs(server.variables["f/vault/vault_token"]["is_secret"], True)
                self.assertEqual(
                    [(r["method"], r["path"]) for r in server.requests],
                    [
                        ("GET", "/api/w/ops/variables/exists/f/vault/vault_token"),
                        ("POST", "/api/w/ops/variables/create"),
                    ],
                )

                server.requests.clear()
                res_update = subprocess.run(
                    [str(LOAD_TOKEN_SH), "--provider", "prompt", "--state-dir", str(state_dir)],
                    input="hvs.second-secret-222\n",
                    env=base_env,
                    text=True,
                    capture_output=True,
                )
                self.assertEqual(res_update.returncode, 0, res_update.stderr)
                self.assertNotIn("hvs.second-secret-222", res_update.stdout)
                self.assertNotIn("hvs.second-secret-222", res_update.stderr)
                self.assertEqual(set(server.variables.keys()), {"f/vault/vault_token"})
                self.assertEqual(
                    server.variables["f/vault/vault_token"]["value"],
                    "hvs.second-secret-222",
                )
                self.assertIs(server.variables["f/vault/vault_token"]["is_secret"], True)
                self.assertEqual(
                    [(r["method"], r["path"]) for r in server.requests],
                    [
                        ("GET", "/api/w/ops/variables/exists/f/vault/vault_token"),
                        ("POST", "/api/w/ops/variables/update/f/vault/vault_token"),
                    ],
                )

                server.requests.clear()
                res_addr = subprocess.run(
                    [
                        str(LOAD_TOKEN_SH),
                        "--provider",
                        "env",
                        "--vault-addr",
                        "http://host.docker.internal:8200",
                        "--state-dir",
                        str(state_dir),
                    ],
                    env={**base_env, "VAULT_TOKEN": "hvs.third-secret-333"},
                    text=True,
                    capture_output=True,
                )
                self.assertEqual(res_addr.returncode, 0, res_addr.stderr)
                self.assertEqual(
                    set(server.variables.keys()),
                    {"f/vault/vault_token", "f/vault/vault_addr"},
                )
                self.assertEqual(
                    server.variables["f/vault/vault_token"]["value"],
                    "hvs.third-secret-333",
                )
                self.assertIs(server.variables["f/vault/vault_token"]["is_secret"], True)
                self.assertEqual(
                    server.variables["f/vault/vault_addr"]["value"],
                    "http://host.docker.internal:8200",
                )
                self.assertIs(server.variables["f/vault/vault_addr"]["is_secret"], False)

                server.fail_status = 500
                res_err = subprocess.run(
                    [str(LOAD_TOKEN_SH), "--provider", "env", "--state-dir", str(state_dir)],
                    env={**base_env, "VAULT_TOKEN": "hvs.fail-secret"},
                    text=True,
                    capture_output=True,
                )
                self.assertNotEqual(res_err.returncode, 0)

                server.fail_status = None
                server.requests.clear()
                runtime_env.write_text(
                    f"WINDMILL_PORT={server.port}\n"
                    "WINDMILL_WORKSPACE=ops\n"
                    'WINDMILL_SUPERADMIN_SECRET=bad"quote\n',
                    encoding="utf-8",
                )
                res_bad_secret = subprocess.run(
                    [str(LOAD_TOKEN_SH), "--provider", "env", "--state-dir", str(state_dir)],
                    env={**base_env, "VAULT_TOKEN": "hvs.never-sent"},
                    text=True,
                    capture_output=True,
                )
                self.assertNotEqual(res_bad_secret.returncode, 0)
                self.assertEqual(server.requests, [])

    def test_load_vault_token_target_notify_upserts_notify_secret_variable(self):
        with MockWindmillServer(expected_token="superadmin-secret-notify") as server:
            with tempfile.TemporaryDirectory() as tmp:
                tmp_path = Path(tmp)
                state_dir = tmp_path / "state"
                state_dir.mkdir()
                runtime_env = state_dir / "runtime.env"
                runtime_env.write_text(
                    f"WINDMILL_PORT={server.port}\n"
                    "WINDMILL_WORKSPACE=ops\n"
                    "WINDMILL_SUPERADMIN_SECRET=superadmin-secret-notify\n",
                    encoding="utf-8",
                )
                base_env = {"PATH": os.environ.get("PATH", "/usr/bin:/bin"), "HOME": str(tmp_path)}

                res_env = subprocess.run(
                    [str(LOAD_TOKEN_SH), "--target", "notify", "--provider", "env", "--state-dir", str(state_dir)],
                    env={**base_env, "VAULT_NOTIFY_TOKEN": "hvs.notify-env-111"},
                    text=True,
                    capture_output=True,
                )
                self.assertEqual(res_env.returncode, 0, res_env.stderr)
                self.assertNotIn("hvs.notify-env-111", res_env.stdout)
                self.assertNotIn("hvs.notify-env-111", res_env.stderr)
                self.assertEqual(set(server.variables.keys()), {"f/vault/vault_notify_token"})
                self.assertEqual(server.variables["f/vault/vault_notify_token"]["value"], "hvs.notify-env-111")
                self.assertIs(server.variables["f/vault/vault_notify_token"]["is_secret"], True)

                res_prompt = subprocess.run(
                    [str(LOAD_TOKEN_SH), "--target", "notify", "--provider", "prompt", "--state-dir", str(state_dir)],
                    input="hvs.notify-prompt-222\n",
                    env=base_env,
                    text=True,
                    capture_output=True,
                )
                self.assertEqual(res_prompt.returncode, 0, res_prompt.stderr)
                self.assertNotIn("hvs.notify-prompt-222", res_prompt.stdout)
                self.assertNotIn("hvs.notify-prompt-222", res_prompt.stderr)
                self.assertEqual(set(server.variables.keys()), {"f/vault/vault_notify_token"})
                self.assertEqual(server.variables["f/vault/vault_notify_token"]["value"], "hvs.notify-prompt-222")
                self.assertIs(server.variables["f/vault/vault_notify_token"]["is_secret"], True)

                res_bad_target = subprocess.run(
                    [str(LOAD_TOKEN_SH), "--target", "invalid", "--provider", "env", "--state-dir", str(state_dir)],
                    env={**base_env, "VAULT_NOTIFY_TOKEN": "hvs.unused"},
                    text=True,
                    capture_output=True,
                )
                self.assertNotEqual(res_bad_target.returncode, 0)


if __name__ == "__main__":
    unittest.main()
