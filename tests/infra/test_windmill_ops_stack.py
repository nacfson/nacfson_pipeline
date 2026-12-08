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
import sys
import tempfile
import threading
import time
import unittest
import urllib.error
import urllib.request
from pathlib import Path

import yaml

REPO_ROOT = Path(__file__).resolve().parents[2]
WINDMILL_DIR = REPO_ROOT / "infra" / "workstation" / "windmill"
COMPOSE_PATH = WINDMILL_DIR / "compose.yaml"
DOCKERFILE_PATH = WINDMILL_DIR / "worker" / "Dockerfile"
WINDMILL_SH = WINDMILL_DIR / "windmill.sh"
WORKSPACE_DIR = WINDMILL_DIR / "workspace"
RUN_TF_PLAN_SH = WORKSPACE_DIR / "f" / "vault" / "run_tf_plan.sh"
RUN_TF_APPLY_SH = WORKSPACE_DIR / "f" / "vault" / "run_tf_apply.sh"
RUN_TF_APPLY_YAML = WORKSPACE_DIR / "f" / "vault" / "run_tf_apply.script.yaml"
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


def is_pid_running(pid: int) -> bool:
    try:
        os.kill(pid, 0)
    except ProcessLookupError:
        return False
    except PermissionError:
        return True
    status_path = Path(f"/proc/{pid}/status")
    if status_path.exists():
        try:
            for line in status_path.read_text(encoding="utf-8", errors="ignore").splitlines():
                if line.startswith("State:"):
                    return not line.split(":", 1)[1].lstrip().startswith(("Z", "X"))
        except OSError:
            return False
    return True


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
        expected_token: str = "",
        workspace: str = "ops",
        variables: dict[str, dict] | None = None,
        fail_status: int | None = None,
        expected_token_file: Path | None = None,
        add_user_status: int | None = None,
        fail_body: str = '{"error":"injected failure"}',
        fail_path: str | None = None,
    ):
        self.expected_token = expected_token
        self.expected_token_file = expected_token_file
        self.workspace = workspace
        self.variables: dict[str, dict] = copy.deepcopy(variables) if variables else {}
        self.fail_status = fail_status
        self.fail_body = fail_body
        self.fail_path = fail_path
        self.add_user_status = add_user_status
        self.requests: list[dict] = []
        self._lock = threading.Lock()
        self._httpd: http.server.ThreadingHTTPServer | None = None
        self._thread: threading.Thread | None = None
        self.port = 0

    def _current_expected_token(self) -> str:
        if self.expected_token_file is not None and self.expected_token_file.is_file():
            for line in self.expected_token_file.read_text(encoding="utf-8").splitlines():
                if line.startswith("WINDMILL_SUPERADMIN_SECRET="):
                    return line.split("=", 1)[1]
        return self.expected_token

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
                    if method == "GET" and self.path == "/api/version":
                        self._send(200, "CE")
                        return
                    if auth != f"Bearer {parent._current_expected_token()}":
                        self._send(401, '{"error":"unauthorized"}')
                        return
                    if parent.fail_status is not None and (
                        parent.fail_path is None or self.path == parent.fail_path
                    ):
                        self._send(parent.fail_status, parent.fail_body)
                        return
                    if method == "POST":
                        ctype = self.headers.get("Content-Type", "").split(";", 1)[0].strip().lower()
                        if ctype != "application/json":
                            self._send(
                                415,
                                "Expected request with `Content-Type: application/json`",
                            )
                            return

                    if method == "POST" and self.path == "/api/workspaces/create":
                        try:
                            parsed = json.loads(raw_body)
                        except json.JSONDecodeError:
                            self._send(400, '{"error":"invalid json"}')
                            return
                        if (
                            not isinstance(parsed, dict)
                            or "username" in parsed
                            or not isinstance(parsed.get("id"), str)
                            or not parsed["id"]
                            or not isinstance(parsed.get("name"), str)
                            or not parsed["name"]
                            or not (set(parsed.keys()) <= {"id", "name", "color"})
                            or (
                                "color" in parsed
                                and parsed["color"] is not None
                                and not isinstance(parsed["color"], str)
                            )
                        ):
                            self._send(400, '{"error":"invalid create workspace body"}')
                            return
                        self._send(200, "{}")
                        return
                    if method == "POST" and self.path == f"/api/w/{parent.workspace}/workspaces/add_user":
                        if parent.add_user_status is not None:
                            self._send(parent.add_user_status, '{"error":"injected add_user failure"}')
                            return
                        try:
                            parsed = json.loads(raw_body)
                        except json.JSONDecodeError:
                            self._send(422, '{"error":"invalid json"}')
                            return
                        if (
                            not isinstance(parsed, dict)
                            or not (
                                set(parsed.keys())
                                <= {"workspace_id", "email", "is_admin", "operator", "role", "username"}
                            )
                            or parsed.get("workspace_id") != parent.workspace
                            or not isinstance(parsed.get("email"), str)
                            or not parsed.get("email")
                            or not isinstance(parsed.get("is_admin"), bool)
                            or not isinstance(parsed.get("operator"), bool)
                            or parsed.get("role") not in ("developer", "operator")
                        ):
                            self._send(422, '{"error":"invalid WorkspaceInvite"}')
                            return
                        self._send(201, "{}")
                        return
                    if method == "POST" and self.path == "/api/users/set_password_of/admin%40windmill.dev":
                        try:
                            parsed = json.loads(raw_body)
                        except json.JSONDecodeError:
                            self._send(422, '{"error":"invalid json"}')
                            return
                        if not isinstance(parsed, dict) or "password" not in parsed:
                            self._send(
                                422,
                                "Failed to deserialize the JSON body into the target type: missing field `password`",
                            )
                            return
                        if (
                            not isinstance(parsed.get("password"), str)
                            or not parsed["password"]
                            or set(parsed.keys()) != {"password"}
                        ):
                            self._send(422, '{"error":"invalid set_password body"}')
                            return
                        self._send(200, "{}")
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
                        try:
                            parsed = json.loads(raw_body)
                        except json.JSONDecodeError:
                            self._send(422, '{"error":"invalid json"}')
                            return
                        if not isinstance(parsed, dict):
                            self._send(422, '{"error":"invalid CreateVariable body"}')
                            return
                        missing = next(
                            (k for k in ("path", "value", "is_secret", "description") if k not in parsed),
                            None,
                        )
                        if missing is not None:
                            self._send(
                                422,
                                f"Failed to deserialize the JSON body into the target type: missing field `{missing}`",
                            )
                            return
                        allowed_var_keys = {
                            "path",
                            "value",
                            "is_secret",
                            "description",
                            "is_oauth",
                            "is_expired",
                            "account",
                        }
                        if (
                            not isinstance(parsed["path"], str)
                            or not parsed["path"]
                            or not isinstance(parsed["value"], str)
                            or not isinstance(parsed["is_secret"], bool)
                            or not isinstance(parsed["description"], str)
                            or not (set(parsed.keys()) <= allowed_var_keys)
                            or (
                                "is_oauth" in parsed
                                and parsed["is_oauth"] is not None
                                and not isinstance(parsed["is_oauth"], bool)
                            )
                            or (
                                "is_expired" in parsed
                                and parsed["is_expired"] is not None
                                and not isinstance(parsed["is_expired"], bool)
                            )
                            or (
                                "account" in parsed
                                and parsed["account"] is not None
                                and (isinstance(parsed["account"], bool) or not isinstance(parsed["account"], int))
                            )
                        ):
                            self._send(422, '{"error":"invalid CreateVariable body"}')
                            return
                        if parsed["path"] in parent.variables:
                            self._send(400, '{"error":"variable already exists"}')
                            return
                        parent.variables[parsed["path"]] = {
                            "value": parsed["value"],
                            "is_secret": parsed["is_secret"],
                            "description": parsed["description"],
                        }
                        self._send(201, "{}")
                        return
                    if method == "POST" and self.path.startswith(prefix + "update/"):
                        var_path = self.path[len(prefix + "update/") :]
                        try:
                            parsed = json.loads(raw_body)
                        except json.JSONDecodeError:
                            self._send(422, '{"error":"invalid json"}')
                            return
                        allowed_update_keys = {
                            "path",
                            "value",
                            "is_secret",
                            "description",
                            "is_oauth",
                            "is_expired",
                            "account",
                        }
                        if (
                            not isinstance(parsed, dict)
                            or not (set(parsed.keys()) <= allowed_update_keys)
                            or ("path" in parsed and (not isinstance(parsed["path"], str) or not parsed["path"]))
                            or ("value" in parsed and not isinstance(parsed["value"], str))
                            or ("is_secret" in parsed and not isinstance(parsed["is_secret"], bool))
                            or ("description" in parsed and not isinstance(parsed["description"], str))
                        ):
                            self._send(422, '{"error":"invalid EditVariable body"}')
                            return
                        existing = parent.variables.get(var_path, {"value": "", "is_secret": False, "description": ""})
                        parent.variables[var_path] = {
                            "value": parsed.get("value", existing["value"]),
                            "is_secret": parsed.get("is_secret", existing["is_secret"]),
                            "description": parsed.get("description", existing["description"]),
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

        self.assertFalse((WINDMILL_DIR / ".env.example").exists())
        self.assertFalse((WINDMILL_DIR / "up.sh").exists())
        self.assertFalse((WINDMILL_DIR / "down.sh").exists())
        self.assertFalse((WINDMILL_DIR / "load-vault-token.sh").exists())
        self.assertFalse((WORKSPACE_DIR / "bootstrap-sync.sh").exists())

        compose_data = yaml.safe_load(COMPOSE_PATH.read_text(encoding="utf-8"))
        sync_svc = compose_data["services"]["windmill_sync"]
        sync_cmd = " ".join(str(c) for c in sync_svc.get("command") or [])
        self.assertIn("wmill", sync_cmd)
        self.assertIn("sync push", sync_cmd)
        self.assertNotIn("--token", sync_cmd)
        self.assertIn("remotes.ndjson", sync_cmd)
        self.assertNotIn("bootstrap-sync.sh", COMPOSE_PATH.read_text(encoding="utf-8"))

        wm_text = WINDMILL_SH.read_text(encoding="utf-8")
        self.assertNotIn("changeme", wm_text)
        self.assertNotIn("podman", wm_text.lower())
        self.assertNotIn("WINDMILL_ENGINE", wm_text)
        self.assertNotIn("--engine", wm_text)
        self.assertNotIn('"username"', wm_text)
        self.assertIn("WINDMILL_ADMIN_PASSWORD", wm_text)
        self.assertIn("set_password_of/admin%40windmill.dev", wm_text)

    def test_zero_comments_in_shell_and_python_files(self):
        sh_files = sorted(WINDMILL_DIR.rglob("*.sh"))
        self.assertEqual(len(sh_files), 3)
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

    def test_windmill_sh_line_budget_docker_only_and_missing_docker_guard(self):
        lines = WINDMILL_SH.read_text(encoding="utf-8").splitlines()
        self.assertLessEqual(len(lines), 80, f"windmill.sh has {len(lines)} lines (max 80)")
        compose_defs = [l for l in lines if l.startswith("compose()")]
        self.assertEqual(len(compose_defs), 1, "windmill.sh must define exactly one compose() helper")

        other_lines = []
        for line in lines:
            if line.startswith("compose()"):
                continue
            cleaned = re.sub(r'"ERROR:[^"]*"|docker compose version|docker compose down', "", line)
            self.assertNotIn("docker compose", cleaned, f"stray docker compose outside compose(): {line}")
            other_lines.append(line)
        outside = "\n".join(other_lines)
        self.assertRegex(outside, r"\bcompose\s+(?:up|down|--profile)\b")

        with tempfile.TemporaryDirectory() as tmp:
            tmp_path = Path(tmp)
            state_dir = tmp_path / "state"
            state_dir.mkdir()
            runtime_env = state_dir / "runtime.env"
            runtime_env.write_text("WINDMILL_DB_PASSWORD=ephemeral\n", encoding="utf-8")

            no_docker_bin = tmp_path / "no_docker"
            no_docker_bin.mkdir()
            for tool in ("bash", "dirname", "realpath", "cat", "rm", "rmdir", "mkdir", "id", "printf", "pwd"):
                resolved = shutil.which(tool)
                if resolved:
                    os.symlink(resolved, no_docker_bin / tool)

            for subcmd in ("up", "down"):
                res = subprocess.run(
                    [str(WINDMILL_SH), subcmd],
                    env={"PATH": str(no_docker_bin), "HOME": str(tmp_path), "WINDMILL_STATE_DIR": str(state_dir)},
                    text=True,
                    capture_output=True,
                )
                self.assertNotEqual(res.returncode, 0)
                self.assertIn("docker compose plugin is required; see README", res.stderr)
                self.assertTrue(runtime_env.is_file())

            no_plugin_bin = tmp_path / "no_plugin"
            no_plugin_bin.mkdir()
            write_executable(
                no_plugin_bin / "docker",
                "#!/usr/bin/env bash\n"
                'if [[ "${1:-}" == "compose" && "${2:-}" == "version" ]]; then exit 1; fi\n'
                "exit 0\n",
            )
            res_no_plugin = subprocess.run(
                [str(WINDMILL_SH), "up"],
                env={"PATH": f"{no_plugin_bin}:{no_docker_bin}", "HOME": str(tmp_path), "WINDMILL_STATE_DIR": str(state_dir)},
                text=True,
                capture_output=True,
            )
            self.assertNotEqual(res_no_plugin.returncode, 0)
            self.assertIn("docker compose plugin is required; see README", res_no_plugin.stderr)

            for bad_sub in (["bogus"], ["up", "extra"]):
                res_sub = subprocess.run(
                    [str(WINDMILL_SH), *bad_sub],
                    env={"PATH": f"{no_plugin_bin}:{no_docker_bin}", "HOME": str(tmp_path), "WINDMILL_STATE_DIR": str(state_dir)},
                    text=True,
                    capture_output=True,
                )
                self.assertEqual(res_sub.returncode, 1)
                self.assertIn("Usage:", res_sub.stderr)

    def _sandbox_env_without_docker(self, tmp_path: Path) -> dict[str, str]:
        no_docker_bin = tmp_path / "no_docker"
        no_docker_bin.mkdir()
        for tool in ("bash", "dirname", "readlink", "realpath", "cat", "rm", "rmdir", "mkdir", "id", "printf", "pwd"):
            resolved = shutil.which(tool)
            if resolved:
                os.symlink(resolved, no_docker_bin / tool)
        return {
            "PATH": str(no_docker_bin),
            "HOME": str(tmp_path),
            "XDG_RUNTIME_DIR": str(tmp_path / "xdg"),
            "WINDMILL_STATE_DIR": str(tmp_path / "state"),
        }

    def test_windmill_sh_no_arguments_takes_up_path(self):
        with tempfile.TemporaryDirectory() as tmp:
            tmp_path = Path(tmp)
            env = self._sandbox_env_without_docker(tmp_path)
            res = subprocess.run([str(WINDMILL_SH)], env=env, text=True, capture_output=True)
            self.assertEqual(res.returncode, 1, res.stderr)
            self.assertIn("ERROR: docker compose plugin is required; see README", res.stderr)
            self.assertNotIn("Usage:", res.stdout + res.stderr)
            self.assertFalse((tmp_path / "state").exists())

            docker_bin = tmp_path / "docker_only"
            docker_bin.mkdir()
            docker_log = tmp_path / "docker.log"
            write_executable(
                docker_bin / "docker",
                "#!/usr/bin/env bash\n"
                f'echo "$*" >> "{docker_log}"\n'
                "exit 0\n",
            )
            res_up = subprocess.run(
                [str(WINDMILL_SH)],
                env={**env, "PATH": f"{docker_bin}:{env['PATH']}"},
                text=True,
                capture_output=True,
            )
            self.assertEqual(res_up.returncode, 1, res_up.stderr)
            self.assertIn("ERROR: jq is required; see README", res_up.stderr)
            self.assertNotIn("Usage:", res_up.stdout + res_up.stderr)
            self.assertEqual(docker_log.read_text(encoding="utf-8").splitlines(), ["compose version"])
            self.assertFalse((tmp_path / "state").exists())

    def test_windmill_sh_rejects_removed_flags_and_extra_arguments_with_usage(self):
        with tempfile.TemporaryDirectory() as tmp:
            tmp_path = Path(tmp)
            env = self._sandbox_env_without_docker(tmp_path)
            for argv in (
                ["--ttl", "30"],
                ["up", "--ttl", "30"],
                ["up", "--port", "18080"],
                ["up", "--vault-addr", "http://127.0.0.1:8200"],
                ["down", "--state-dir", str(tmp_path / "flag_state")],
                ["down", "--reason", "ttl-expired"],
                ["up", "extra"],
                ["down", "extra"],
                ["bogus"],
            ):
                res = subprocess.run([str(WINDMILL_SH), *argv], env=env, text=True, capture_output=True)
                self.assertEqual(res.returncode, 1, f"{argv}: {res.stderr}")
                self.assertIn("Usage:", res.stderr, f"{argv} must print usage")
                self.assertNotIn("docker compose plugin is required", res.stderr, f"{argv} must be rejected before preflight")
                self.assertFalse((tmp_path / "flag_state").exists())
                self.assertFalse((tmp_path / "state").exists())

    def test_windmill_sh_up_fresh_secrets_api_calls_clean_start_and_trap(self):
        with tempfile.TemporaryDirectory() as tmp:
            tmp_path = Path(tmp)
            xdg_dir = tmp_path / "xdg"
            expected_default_state = xdg_dir / f"nacfson-windmill-{os.getuid()}"
            runtime_file = expected_default_state / "runtime.env"

            with MockWindmillServer(expected_token_file=runtime_file) as server:
                mock_bin = tmp_path / "bin"
                mock_bin.mkdir()
                docker_log = tmp_path / "docker.log"
                env_dump = tmp_path / "compose_env.log"
                write_executable(
                    mock_bin / "docker",
                    "#!/usr/bin/env bash\n"
                    f'if [[ " $* " == *" up "* ]]; then env > "{env_dump}"; fi\n'
                    f'echo "$*" >> "{docker_log}"\n'
                    'if [[ "${MOCK_FAIL_UP:-0}" == "1" && " $* " == *" up "* ]]; then exit 33; fi\n'
                    'if [[ "${MOCK_SLEEP_UP:-0}" == "1" && " $* " == *" up "* ]]; then\n'
                    f'  touch "{tmp_path / "in_up"}"\n'
                    "  exec sleep 0.5\n"
                    "fi\n"
                    "exit 0\n",
                )
                write_executable(mock_bin / "systemctl", "#!/usr/bin/env bash\nexit 0\n")
                write_executable(mock_bin / "systemd-run", "#!/usr/bin/env bash\nexit 0\n")

                base_env = {
                    "PATH": f"{mock_bin}:{os.environ.get('PATH', '/usr/bin:/bin')}",
                    "HOME": str(tmp_path),
                    "XDG_RUNTIME_DIR": str(xdg_dir),
                }

                help_res = subprocess.run([str(WINDMILL_SH), "--help"], env=base_env, text=True, capture_output=True)
                self.assertEqual(help_res.returncode, 0, help_res.stderr)
                self.assertIn("Usage:", help_res.stdout)
                for flag in ("--ttl", "--port", "--vault-addr", "--state-dir", "--reason"):
                    self.assertNotIn(flag, help_res.stdout)
                for env_name in ("WINDMILL_TTL_MINUTES", "WINDMILL_PORT", "VAULT_ADDR", "WINDMILL_STATE_DIR", "WINDMILL_TEARDOWN_REASON"):
                    self.assertIn(env_name, help_res.stdout)

                run1 = subprocess.run(
                    [str(WINDMILL_SH), "up"],
                    env={
                        **base_env,
                        "VAULT_TOKEN": "test-token-1",
                        "VAULT_ADDR": "http://127.0.0.1:9999",
                        "WINDMILL_PORT": str(server.port),
                        "WINDMILL_DB_PASSWORD": "stale-caller-secret",
                    },
                    text=True,
                    capture_output=True,
                )
                self.assertEqual(run1.returncode, 0, run1.stderr)
                self.assertFalse(expected_default_state.resolve().is_relative_to(REPO_ROOT.resolve()))
                self.assertEqual(stat.S_IMODE(expected_default_state.stat().st_mode), 0o700)
                self.assertEqual(stat.S_IMODE(runtime_file.stat().st_mode), 0o600)
                self.assertIn(f"WINDMILL_URL=http://127.0.0.1:{server.port}\n", run1.stdout)
                self.assertIn("WINDMILL_LOGIN_EMAIL=admin@windmill.dev\n", run1.stdout)
                self.assertIn(f"WINDMILL_ADMIN_PASSWORD_FILE={runtime_file}\n", run1.stdout)

                dumped_env = env_dump.read_text(encoding="utf-8")
                for scrubbed in ("VAULT_TOKEN=", "VAULT_ADDR=", "WINDMILL_PORT=", "WINDMILL_DB_PASSWORD="):
                    self.assertNotIn(scrubbed, dumped_env)

                secrets1 = dict(l.split("=", 1) for l in runtime_file.read_text(encoding="utf-8").splitlines() if "=" in l)
                for key in ("WINDMILL_DB_PASSWORD", "WINDMILL_SUPERADMIN_SECRET", "WINDMILL_ADMIN_PASSWORD"):
                    self.assertRegex(secrets1[key], r"^[0-9a-f]{64}$")
                    self.assertNotIn(secrets1[key], run1.stdout)
                    self.assertNotIn(secrets1[key], run1.stderr)
                self.assertNotIn("test-token-1", run1.stdout)
                self.assertNotIn("test-token-1", run1.stderr)

                self.assertEqual(
                    [(r["method"], r["path"]) for r in server.requests],
                    [
                        ("GET", "/api/version"),
                        ("POST", "/api/workspaces/create"),
                        ("POST", "/api/w/ops/workspaces/add_user"),
                        ("POST", "/api/users/set_password_of/admin%40windmill.dev"),
                        ("POST", "/api/w/ops/variables/create"),
                        ("POST", "/api/w/ops/variables/create"),
                    ],
                )
                create_req = next(r for r in server.requests if r["path"] == "/api/workspaces/create")
                self.assertEqual(json.loads(create_req["body"]), {"id": "ops", "name": "ops"})
                add_user_req = next(
                    r for r in server.requests if r["path"] == "/api/w/ops/workspaces/add_user"
                )
                self.assertEqual(
                    json.loads(add_user_req["body"]),
                    {
                        "workspace_id": "ops",
                        "email": "admin@windmill.dev",
                        "is_admin": True,
                        "operator": False,
                        "role": "developer",
                    },
                )
                set_pw_req = next(
                    r
                    for r in server.requests
                    if r["path"] == "/api/users/set_password_of/admin%40windmill.dev"
                )
                self.assertEqual(
                    json.loads(set_pw_req["body"]),
                    {"password": secrets1["WINDMILL_ADMIN_PASSWORD"]},
                )
                var_reqs = [
                    json.loads(r["body"])
                    for r in server.requests
                    if r["path"] == "/api/w/ops/variables/create"
                ]
                self.assertEqual(
                    var_reqs,
                    [
                        {
                            "path": "f/vault/vault_addr",
                            "value": "http://127.0.0.1:9999",
                            "is_secret": False,
                            "description": "",
                        },
                        {
                            "path": "f/vault/vault_token",
                            "value": "test-token-1",
                            "is_secret": True,
                            "description": "",
                        },
                    ],
                )
                for bad_path, bad_body, expected_code, expected_substr in (
                    (
                        "/api/workspaces/create",
                        {"id": "ops", "name": "ops", "username": "admin"},
                        400,
                        "invalid create workspace body",
                    ),
                    (
                        "/api/workspaces/create",
                        {"id": "ops"},
                        400,
                        "invalid create workspace body",
                    ),
                    (
                        "/api/workspaces/create",
                        {"id": "ops", "name": "ops", "extra": 1},
                        400,
                        "invalid create workspace body",
                    ),
                    (
                        "/api/w/ops/workspaces/add_user",
                        {"email": "admin@windmill.dev", "is_admin": True},
                        422,
                        "invalid WorkspaceInvite",
                    ),
                    (
                        "/api/users/set_password_of/admin%40windmill.dev",
                        {},
                        422,
                        "missing field `password`",
                    ),
                    (
                        "/api/users/set_password_of/admin%40windmill.dev",
                        {"password": ""},
                        422,
                        "invalid set_password body",
                    ),
                    (
                        "/api/w/ops/variables/create",
                        {
                            "path": "f/vault/vault_addr",
                            "value": "http://host.docker.internal:8200",
                            "is_secret": False,
                        },
                        422,
                        "missing field `description`",
                    ),
                    (
                        "/api/w/ops/variables/create",
                        {
                            "path": "f/vault/x",
                            "value": "v",
                            "is_secret": False,
                            "description": None,
                        },
                        422,
                        "invalid CreateVariable body",
                    ),
                    (
                        "/api/w/ops/variables/create",
                        {
                            "path": "f/vault/x",
                            "value": "v",
                            "description": "",
                        },
                        422,
                        "missing field `is_secret`",
                    ),
                    (
                        "/api/w/ops/variables/create",
                        {
                            "path": "f/vault/x",
                            "value": "v",
                            "is_secret": False,
                            "description": "",
                            "unknown": 1,
                        },
                        422,
                        "invalid CreateVariable body",
                    ),
                ):
                    req = urllib.request.Request(
                        f"{server.base_url}{bad_path}",
                        data=json.dumps(bad_body).encode("utf-8"),
                        headers={
                            "Authorization": f"Bearer {secrets1['WINDMILL_SUPERADMIN_SECRET']}",
                            "Content-Type": "application/json",
                        },
                        method="POST",
                    )
                    with self.assertRaises(urllib.error.HTTPError) as ctx:
                        urllib.request.urlopen(req, timeout=5)
                    self.assertEqual(ctx.exception.code, expected_code)
                    err_body = ctx.exception.read().decode("utf-8")
                    ctx.exception.close()
                    self.assertIn(expected_substr, err_body)
                no_ctype_req = urllib.request.Request(
                    f"{server.base_url}/api/w/ops/variables/create",
                    data=b"{}",
                    headers={
                        "Authorization": f"Bearer {secrets1['WINDMILL_SUPERADMIN_SECRET']}",
                    },
                    method="POST",
                )
                with self.assertRaises(urllib.error.HTTPError) as ctype_ctx:
                    urllib.request.urlopen(no_ctype_req, timeout=5)
                self.assertEqual(ctype_ctx.exception.code, 415)
                ctype_ctx.exception.close()
                self.assertEqual(server.variables["f/vault/vault_addr"]["value"], "http://127.0.0.1:9999")
                self.assertIs(server.variables["f/vault/vault_addr"]["is_secret"], False)
                self.assertEqual(server.variables["f/vault/vault_addr"]["description"], "")
                self.assertEqual(server.variables["f/vault/vault_token"]["value"], "test-token-1")
                self.assertIs(server.variables["f/vault/vault_token"]["is_secret"], True)
                self.assertEqual(server.variables["f/vault/vault_token"]["description"], "")

                docker_log.unlink()
                server.requests.clear()
                server.variables.clear()
                run2 = subprocess.run(
                    [str(WINDMILL_SH)],
                    env={**base_env, "WINDMILL_PORT": str(server.port), "VAULT_ADDR": "http://host.docker.internal:8200"},
                    text=True,
                    capture_output=True,
                )
                self.assertEqual(run2.returncode, 0, run2.stderr)
                docker_calls2 = docker_log.read_text(encoding="utf-8")
                self.assertIn("down -v --remove-orphans", docker_calls2)
                self.assertIn("up -d --build --wait", docker_calls2)
                self.assertIn("--profile sync run --rm --no-deps -T windmill_sync", docker_calls2)
                self.assertLess(docker_calls2.index("down -v --remove-orphans"), docker_calls2.index("up -d --build --wait"))
                secrets2 = dict(l.split("=", 1) for l in runtime_file.read_text(encoding="utf-8").splitlines() if "=" in l)
                for key in ("WINDMILL_DB_PASSWORD", "WINDMILL_SUPERADMIN_SECRET", "WINDMILL_ADMIN_PASSWORD"):
                    self.assertRegex(secrets2[key], r"^[0-9a-f]{64}$")
                    self.assertNotEqual(secrets1[key], secrets2[key])
                self.assertEqual(set(server.variables.keys()), {"f/vault/vault_addr"})

                subprocess.run([str(WINDMILL_SH), "down"], env=base_env, check=True, text=True, capture_output=True)
                self.assertFalse(expected_default_state.exists())

                err_state = tmp_path / "state_add_user_err"
                err_runtime = err_state / "runtime.env"
                docker_log.unlink()
                with MockWindmillServer(
                    expected_token_file=err_runtime, add_user_status=400
                ) as err_server:
                    res_nonfatal = subprocess.run(
                        [str(WINDMILL_SH), "up"],
                        env={**base_env, "WINDMILL_PORT": str(err_server.port), "WINDMILL_STATE_DIR": str(err_state)},
                        text=True,
                        capture_output=True,
                    )
                    self.assertEqual(res_nonfatal.returncode, 0, res_nonfatal.stderr)
                    self.assertTrue(err_state.is_dir())
                    self.assertTrue(err_runtime.is_file())
                    self.assertIn("--profile sync run --rm --no-deps -T windmill_sync", docker_log.read_text(encoding="utf-8"))
                    self.assertEqual(
                        [(r["method"], r["path"]) for r in err_server.requests],
                        [
                            ("GET", "/api/version"),
                            ("POST", "/api/workspaces/create"),
                            ("POST", "/api/w/ops/workspaces/add_user"),
                            ("POST", "/api/users/set_password_of/admin%40windmill.dev"),
                            ("POST", "/api/w/ops/variables/create"),
                        ],
                    )
                    self.assertEqual(
                        err_server.variables["f/vault/vault_addr"]["value"],
                        "http://host.docker.internal:8200",
                    )
                subprocess.run(
                    [str(WINDMILL_SH), "down"],
                    env={**base_env, "WINDMILL_STATE_DIR": str(err_state)},
                    check=True,
                    text=True,
                    capture_output=True,
                )
                self.assertFalse(err_state.exists())

                fail_state = tmp_path / "fail_state"
                fail_res = subprocess.run(
                    [str(WINDMILL_SH), "up"],
                    env={**base_env, "MOCK_FAIL_UP": "1", "WINDMILL_STATE_DIR": str(fail_state)},
                    text=True,
                    capture_output=True,
                )
                self.assertNotEqual(fail_res.returncode, 0)
                self.assertIn("startup failed", fail_res.stderr)
                self.assertFalse(fail_state.exists())

                sig_state = tmp_path / "state_sig"
                proc = subprocess.Popen(
                    [str(WINDMILL_SH), "up"],
                    env={**base_env, "MOCK_SLEEP_UP": "1", "WINDMILL_STATE_DIR": str(sig_state)},
                    text=True,
                    stdout=subprocess.PIPE,
                    stderr=subprocess.PIPE,
                )
                try:
                    deadline = time.monotonic() + 5.0
                    while time.monotonic() < deadline and not (tmp_path / "in_up").exists():
                        time.sleep(0.05)
                    self.assertTrue((tmp_path / "in_up").exists())
                    proc.send_signal(signal.SIGTERM)
                    sig_out, sig_err = proc.communicate(timeout=10)
                finally:
                    if proc.poll() is None:
                        proc.kill()
                        proc.wait(timeout=3)
                self.assertNotEqual(proc.returncode, 0, f"SIGTERM must exit non-zero (stdout={sig_out}, stderr={sig_err})")
                self.assertIn("startup failed", sig_err)
                self.assertFalse(sig_state.exists())

                for bad_ttl in ("0", "-5", "abc", "241"):
                    res = subprocess.run([str(WINDMILL_SH), "up"], env={**base_env, "WINDMILL_TTL_MINUTES": bad_ttl}, text=True, capture_output=True)
                    self.assertNotEqual(res.returncode, 0, f"expected failure for WINDMILL_TTL_MINUTES={bad_ttl}")
                    self.assertIn("WINDMILL_TTL_MINUTES must be 1..240", res.stderr)
                for bad_port in ("80", "70000", "abc"):
                    res = subprocess.run([str(WINDMILL_SH), "up"], env={**base_env, "WINDMILL_PORT": bad_port}, text=True, capture_output=True)
                    self.assertNotEqual(res.returncode, 0, f"expected failure for WINDMILL_PORT={bad_port}")
                    self.assertIn("WINDMILL_PORT must be 1024..65535", res.stderr)
                bad_opt = subprocess.run([str(WINDMILL_SH), "up", "--bogus"], env=base_env, text=True, capture_output=True)
                self.assertEqual(bad_opt.returncode, 1)
                self.assertIn("Usage:", bad_opt.stderr)

    def test_windmill_sh_up_surfaces_api_error_body_and_tears_down_on_bootstrap_failure(self):
        with tempfile.TemporaryDirectory() as tmp:
            tmp_path = Path(tmp)
            mock_bin = tmp_path / "bin"
            mock_bin.mkdir()
            docker_log = tmp_path / "docker.log"
            write_executable(
                mock_bin / "docker",
                "#!/usr/bin/env bash\n"
                f'echo "$*" >> "{docker_log}"\n'
                "exit 0\n",
            )
            write_executable(mock_bin / "systemctl", "#!/usr/bin/env bash\nexit 0\n")
            write_executable(mock_bin / "systemd-run", "#!/usr/bin/env bash\nexit 0\n")

            base_env = {
                "PATH": f"{mock_bin}:{os.environ.get('PATH', '/usr/bin:/bin')}",
                "HOME": str(tmp_path),
                "XDG_RUNTIME_DIR": str(tmp_path / "xdg"),
            }

            state_dir = tmp_path / "state_var_err"
            err_msg = "Failed to deserialize the JSON body into the target type: missing field `description`"
            with MockWindmillServer(
                expected_token_file=state_dir / "runtime.env",
                fail_status=422,
                fail_path="/api/w/ops/variables/create",
                fail_body=err_msg,
            ) as server:
                res = subprocess.run(
                    [str(WINDMILL_SH), "up"],
                    env={
                        **base_env,
                        "VAULT_TOKEN": "secret-do-not-leak",
                        "WINDMILL_PORT": str(server.port),
                        "WINDMILL_STATE_DIR": str(state_dir),
                    },
                    text=True,
                    capture_output=True,
                )
            self.assertNotEqual(res.returncode, 0)
            self.assertIn(err_msg, res.stderr)
            self.assertIn("/api/w/ops/variables/create", res.stderr)
            self.assertIn("startup failed", res.stderr)
            self.assertNotIn("secret-do-not-leak", res.stdout)
            self.assertNotIn("secret-do-not-leak", res.stderr)
            self.assertFalse(state_dir.exists())
            docker_calls = docker_log.read_text(encoding="utf-8")
            self.assertIn("up -d --build --wait", docker_calls)
            self.assertIn("down -v --remove-orphans", docker_calls)
            self.assertGreater(
                docker_calls.rindex("down -v --remove-orphans"),
                docker_calls.index("up -d --build --wait"),
            )

            docker_log.unlink()
            state_dir2 = tmp_path / "state_ws_err"
            ws_err = '{"error":"workspace id ops already exists"}'
            with MockWindmillServer(
                expected_token_file=state_dir2 / "runtime.env",
                fail_status=400,
                fail_path="/api/workspaces/create",
                fail_body=ws_err,
            ) as server2:
                res2 = subprocess.run(
                    [str(WINDMILL_SH), "up"],
                    env={**base_env, "WINDMILL_PORT": str(server2.port), "WINDMILL_STATE_DIR": str(state_dir2)},
                    text=True,
                    capture_output=True,
                )
            self.assertNotEqual(res2.returncode, 0)
            self.assertIn(ws_err, res2.stderr)
            self.assertIn("/api/workspaces/create", res2.stderr)
            self.assertIn("startup failed", res2.stderr)
            self.assertFalse(state_dir2.exists())

    def test_windmill_sh_ttl_timer_and_watchdog_lifecycle(self):
        real_sleep = shutil.which("sleep")
        self.assertIsNotNone(real_sleep)
        assert real_sleep is not None
        with tempfile.TemporaryDirectory() as tmp:
            tmp_path = Path(tmp)
            state_dir = tmp_path / "state"
            runtime_file = state_dir / "runtime.env"
            with MockWindmillServer(expected_token_file=runtime_file) as server:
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
                xdg_dir = tmp_path / "xdg"
                docker_cfg = tmp_path / "docker-cfg"
                env = {
                    "PATH": f"{mock_bin}:{os.environ.get('PATH', '/usr/bin:/bin')}",
                    "HOME": str(tmp_path),
                    "DOCKER_HOST": f"unix://{xdg_dir}/docker.sock",
                    "DOCKER_CONFIG": str(docker_cfg),
                    "DOCKER_CONTEXT": "default",
                    "XDG_RUNTIME_DIR": str(xdg_dir),
                }
                res = subprocess.run(
                    [str(WINDMILL_SH), "up"],
                    env={
                        **env,
                        "WINDMILL_TTL_MINUTES": "15",
                        "WINDMILL_PORT": str(server.port),
                        "WINDMILL_STATE_DIR": str(state_dir),
                    },
                    text=True,
                    capture_output=True,
                )
                self.assertEqual(res.returncode, 0, res.stderr)
                self.assertIn("TEARDOWN_TIMER=systemd-user-timer (nacfson-windmill-ttl.timer)\n", res.stdout)
                argv = systemd_argv.read_text(encoding="utf-8").splitlines()
                self.assertIn("--user", argv)
                self.assertIn("--unit=nacfson-windmill-ttl", argv)
                self.assertIn("--on-active=15m", argv)
                self.assertIn(f"--setenv=PATH={env['PATH']}", argv)
                self.assertIn(f"--setenv=DOCKER_HOST={env['DOCKER_HOST']}", argv)
                self.assertIn(f"--setenv=DOCKER_CONFIG={docker_cfg}", argv)
                self.assertIn("--setenv=DOCKER_CONTEXT=default", argv)
                self.assertIn(f"--setenv=XDG_RUNTIME_DIR={xdg_dir}", argv)
                self.assertIn(f"--setenv=WINDMILL_STATE_DIR={state_dir.resolve()}", argv)
                self.assertIn("--setenv=WINDMILL_TEARDOWN_REASON=ttl-expired", argv)
                self.assertLess(argv.index(f"--setenv=WINDMILL_STATE_DIR={state_dir.resolve()}"), argv.index("--"))
                cmd_after = argv[argv.index("--") + 1 :]
                self.assertEqual(cmd_after, [str(WINDMILL_SH), "down"])

                systemctl_log.unlink()
                res_manual = subprocess.run(
                    [str(WINDMILL_SH), "down"], env={**env, "WINDMILL_STATE_DIR": str(state_dir)}, text=True, capture_output=True
                )
                self.assertIn("reason=manual", res_manual.stdout)
                self.assertEqual(res_manual.returncode, 0, res_manual.stderr)
                manual_calls = systemctl_log.read_text(encoding="utf-8").splitlines()
                self.assertIn("--user stop nacfson-windmill-ttl.timer", manual_calls)
                self.assertIn("--user stop nacfson-windmill-ttl.service", manual_calls)
                self.assertIn("--user reset-failed nacfson-windmill-ttl.timer nacfson-windmill-ttl.service", manual_calls)

                systemctl_log.unlink()
                state_ttl = tmp_path / "state_ttl"
                state_ttl.mkdir()
                (state_ttl / "runtime.env").write_text("WINDMILL_DB_PASSWORD=ephemeral\n", encoding="utf-8")
                res_ttl = subprocess.run(
                    [str(WINDMILL_SH), "down"],
                    env={**env, "WINDMILL_TEARDOWN_REASON": "ttl-expired", "WINDMILL_STATE_DIR": str(state_ttl)},
                    text=True,
                    capture_output=True,
                )
                self.assertEqual(res_ttl.returncode, 0, res_ttl.stderr)
                self.assertIn("reason=ttl-expired", res_ttl.stdout)
                self.assertFalse(state_ttl.exists())
                ttl_calls = systemctl_log.read_text(encoding="utf-8").splitlines()
                self.assertIn("--user stop nacfson-windmill-ttl.timer", ttl_calls)
                self.assertNotIn("--user stop nacfson-windmill-ttl.service", ttl_calls)

                sleep_log = tmp_path / "sleep.log"
                watchdog_env_dump = tmp_path / "watchdog_env.log"
                state_wd = tmp_path / "state_wd"
                runtime_wd = state_wd / "runtime.env"
                with MockWindmillServer(expected_token_file=runtime_wd) as wd_server:
                    write_executable(mock_bin / "systemctl", "#!/usr/bin/env bash\nexit 1\n")
                    write_executable(
                        mock_bin / "sleep",
                        "#!/usr/bin/env bash\n"
                        f'echo "$1" >> "{sleep_log}"\n'
                        f'env > "{watchdog_env_dump}"\n'
                        f'for _ in $(seq 1 100); do [ -f "{state_wd}/watchdog.pid" ] && break; "{real_sleep}" 0.02; done\n'
                        "exit 0\n",
                    )
                    watchdog_pid = None
                    try:
                        res_wd = subprocess.run(
                            [str(WINDMILL_SH), "up"],
                            env={
                                "PATH": env["PATH"],
                                "HOME": str(tmp_path),
                                "VAULT_TOKEN": "test-token-2",
                                "WINDMILL_TTL_MINUTES": "15",
                                "WINDMILL_PORT": str(wd_server.port),
                                "WINDMILL_STATE_DIR": str(state_wd),
                            },
                            text=True,
                            capture_output=True,
                        )
                        self.assertEqual(res_wd.returncode, 0, res_wd.stderr)
                        match = re.search(r"TEARDOWN_TIMER=detached-watchdog \(pid=(\d+)\)", res_wd.stdout)
                        self.assertIsNotNone(match, res_wd.stdout)
                        assert match is not None
                        watchdog_pid = int(match.group(1))
                        deadline = time.monotonic() + 5.0
                        while time.monotonic() < deadline and (not watchdog_env_dump.is_file() or state_wd.exists()):
                            time.sleep(0.05)
                        self.assertEqual(sleep_log.read_text(encoding="utf-8").splitlines()[-1], "900")
                        watchdog_env = watchdog_env_dump.read_text(encoding="utf-8").splitlines()
                        self.assertNotIn("VAULT_TOKEN=", "\n".join(watchdog_env))
                        self.assertIn(f"WINDMILL_STATE_DIR={state_wd.resolve()}", watchdog_env)
                        self.assertIn("WINDMILL_TEARDOWN_REASON=ttl-expired", watchdog_env)
                        self.assertFalse(state_wd.exists())
                    finally:
                        if watchdog_pid is not None and watchdog_pid > 1:
                            try:
                                os.kill(watchdog_pid, signal.SIGTERM)
                            except ProcessLookupError:
                                pass

                state_live_wd = tmp_path / "state_live_wd"
                with MockWindmillServer(expected_token_file=state_live_wd / "runtime.env") as live_server:
                    write_executable(
                        mock_bin / "sleep",
                        "#!/usr/bin/env bash\n"
                        f'exec "{real_sleep}" "$1"\n',
                    )
                    live_wd_pid = None
                    try:
                        res_live_up = subprocess.run(
                            [str(WINDMILL_SH), "up"],
                            env={
                                "PATH": env["PATH"],
                                "HOME": str(tmp_path),
                                "WINDMILL_TTL_MINUTES": "15",
                                "WINDMILL_PORT": str(live_server.port),
                                "WINDMILL_STATE_DIR": str(state_live_wd),
                            },
                            text=True,
                            capture_output=True,
                        )
                        self.assertEqual(res_live_up.returncode, 0, res_live_up.stderr)
                        live_match = re.search(r"TEARDOWN_TIMER=detached-watchdog \(pid=(\d+)\)", res_live_up.stdout)
                        self.assertIsNotNone(live_match, res_live_up.stdout)
                        assert live_match is not None
                        live_wd_pid = int(live_match.group(1))
                        self.assertTrue(is_pid_running(live_wd_pid))

                        res_kill = subprocess.run(
                            [str(WINDMILL_SH), "down"],
                            env={"PATH": env["PATH"], "HOME": str(tmp_path), "WINDMILL_STATE_DIR": str(state_live_wd)},
                            text=True,
                            capture_output=True,
                        )
                        self.assertEqual(res_kill.returncode, 0, res_kill.stderr)
                        self.assertFalse(state_live_wd.exists())
                        deadline = time.monotonic() + 2.0
                        still_alive = True
                        while time.monotonic() < deadline:
                            if not is_pid_running(live_wd_pid):
                                still_alive = False
                                break
                            time.sleep(0.05)
                        self.assertFalse(still_alive, f"real watchdog pid {live_wd_pid} was not terminated on down")
                    finally:
                        if live_wd_pid is not None and live_wd_pid > 1:
                            try:
                                os.kill(live_wd_pid, signal.SIGKILL)
                            except ProcessLookupError:
                                pass

                sig_marker = tmp_path / "unrelated_signaled.txt"
                ready_marker = tmp_path / "unrelated_ready.txt"
                unrelated = subprocess.Popen(
                    [
                        sys.executable,
                        "-c",
                        (
                            "import pathlib, signal, sys, time\n"
                            "def _on_term(signum, frame):\n"
                            "    pathlib.Path(sys.argv[1]).write_text('SIGNALED\\n', encoding='utf-8')\n"
                            "    sys.exit(0)\n"
                            "signal.signal(signal.SIGTERM, _on_term)\n"
                            "pathlib.Path(sys.argv[2]).write_text('READY\\n', encoding='utf-8')\n"
                            "time.sleep(60)\n"
                        ),
                        str(sig_marker),
                        str(ready_marker),
                    ]
                )
                try:
                    deadline = time.monotonic() + 5.0
                    while time.monotonic() < deadline and not ready_marker.is_file():
                        time.sleep(0.02)
                    self.assertTrue(ready_marker.is_file())

                    stale_down_state = tmp_path / "state_stale_down"
                    stale_down_state.mkdir()
                    (stale_down_state / "runtime.env").write_text("WINDMILL_DB_PASSWORD=ephemeral\n", encoding="utf-8")
                    (stale_down_state / "watchdog.pid").write_text(f"{unrelated.pid}\n", encoding="utf-8")
                    res_stale_down = subprocess.run(
                        [str(WINDMILL_SH), "down"],
                        env={"PATH": env["PATH"], "HOME": str(tmp_path), "WINDMILL_STATE_DIR": str(stale_down_state)},
                        text=True,
                        capture_output=True,
                    )
                    self.assertEqual(res_stale_down.returncode, 0, res_stale_down.stderr)
                    self.assertFalse(stale_down_state.exists())
                    time.sleep(0.1)
                    self.assertIsNone(unrelated.poll(), "stale watchdog.pid must never signal an unrelated live process")
                    self.assertFalse(sig_marker.exists())

                    stale_up_state = tmp_path / "state_stale_up"
                    stale_up_state.mkdir()
                    (stale_up_state / "runtime.env").write_text("WINDMILL_DB_PASSWORD=ephemeral\n", encoding="utf-8")
                    (stale_up_state / "watchdog.pid").write_text(f"{unrelated.pid}\n", encoding="utf-8")
                    write_executable(mock_bin / "systemctl", "#!/usr/bin/env bash\nexit 0\n")
                    with MockWindmillServer(expected_token_file=stale_up_state / "runtime.env") as stale_up_server:
                        res_stale_up = subprocess.run(
                            [str(WINDMILL_SH), "up"],
                            env={
                                "PATH": env["PATH"],
                                "HOME": str(tmp_path),
                                "WINDMILL_PORT": str(stale_up_server.port),
                                "WINDMILL_STATE_DIR": str(stale_up_state),
                            },
                            text=True,
                            capture_output=True,
                        )
                        self.assertEqual(res_stale_up.returncode, 0, res_stale_up.stderr)
                        time.sleep(0.1)
                        self.assertIsNone(unrelated.poll(), "up clean-start must never signal an unrelated live process")
                        self.assertFalse(sig_marker.exists())
                    subprocess.run(
                        [str(WINDMILL_SH), "down"],
                        env={"PATH": env["PATH"], "HOME": str(tmp_path), "WINDMILL_STATE_DIR": str(stale_up_state)},
                        check=True,
                        text=True,
                        capture_output=True,
                    )
                finally:
                    if unrelated.poll() is None:
                        unrelated.kill()
                        unrelated.wait(timeout=3)

                dead_proc = subprocess.Popen([sys.executable, "-c", "pass"])
                dead_proc.wait(timeout=5)
                dead_state = tmp_path / "state_dead_pid"
                dead_state.mkdir()
                (dead_state / "runtime.env").write_text("WINDMILL_DB_PASSWORD=ephemeral\n", encoding="utf-8")
                (dead_state / "watchdog.pid").write_text(f"{dead_proc.pid}\n", encoding="utf-8")
                res_dead = subprocess.run(
                    [str(WINDMILL_SH), "down"],
                    env={"PATH": env["PATH"], "HOME": str(tmp_path), "WINDMILL_STATE_DIR": str(dead_state)},
                    text=True,
                    capture_output=True,
                )
                self.assertEqual(res_dead.returncode, 0, res_dead.stderr)
                self.assertFalse(dead_state.exists())

    def test_windmill_sh_preflight_blocks_before_teardown_on_missing_jq_or_curl(self):
        with tempfile.TemporaryDirectory() as tmp:
            tmp_path = Path(tmp)
            prior_state = tmp_path / "prior_state"
            prior_state.mkdir()
            sentinel = "WINDMILL_DB_PASSWORD=ephemeral\nWINDMILL_PORT=18111\n"
            runtime_env = prior_state / "runtime.env"
            runtime_env.write_text(sentinel, encoding="utf-8")
            docker_log = tmp_path / "docker.log"

            base_tools_bin = tmp_path / "base_tools"
            base_tools_bin.mkdir()
            for tool in (
                "bash",
                "dirname",
                "realpath",
                "cat",
                "rm",
                "rmdir",
                "mkdir",
                "id",
                "printf",
                "pwd",
                "git",
                "tr",
                "chmod",
                "seq",
                "sleep",
                "od",
                "ps",
                "touch",
                "mv",
            ):
                resolved = shutil.which(tool)
                if resolved:
                    os.symlink(resolved, base_tools_bin / tool)
            write_executable(
                base_tools_bin / "docker",
                "#!/usr/bin/env bash\n"
                f'echo "$*" >> "{docker_log}"\n'
                'if [[ "${1:-}" == "compose" && "${2:-}" == "version" ]]; then exit 0; fi\n'
                "exit 0\n",
            )

            no_jq_bin = tmp_path / "no_jq_bin"
            no_jq_bin.mkdir()
            curl_bin = shutil.which("curl")
            self.assertIsNotNone(curl_bin)
            assert curl_bin is not None
            os.symlink(curl_bin, no_jq_bin / "curl")

            res_no_jq = subprocess.run(
                [str(WINDMILL_SH), "up"],
                env={"PATH": f"{no_jq_bin}:{base_tools_bin}", "HOME": str(tmp_path), "WINDMILL_STATE_DIR": str(prior_state)},
                text=True,
                capture_output=True,
            )
            self.assertNotEqual(res_no_jq.returncode, 0)
            self.assertIn("jq is required", res_no_jq.stderr)
            self.assertEqual(runtime_env.read_text(encoding="utf-8"), sentinel)
            no_jq_calls = docker_log.read_text(encoding="utf-8").splitlines()
            self.assertEqual(no_jq_calls, ["compose version"])

            docker_log.unlink()
            no_curl_bin = tmp_path / "no_curl_bin"
            no_curl_bin.mkdir()
            jq_bin = shutil.which("jq")
            self.assertIsNotNone(jq_bin)
            assert jq_bin is not None
            os.symlink(jq_bin, no_curl_bin / "jq")

            res_no_curl = subprocess.run(
                [str(WINDMILL_SH), "up"],
                env={"PATH": f"{no_curl_bin}:{base_tools_bin}", "HOME": str(tmp_path), "WINDMILL_STATE_DIR": str(prior_state)},
                text=True,
                capture_output=True,
            )
            self.assertNotEqual(res_no_curl.returncode, 0)
            self.assertIn("curl is required", res_no_curl.stderr)
            self.assertEqual(runtime_env.read_text(encoding="utf-8"), sentinel)
            no_curl_calls = docker_log.read_text(encoding="utf-8").splitlines()
            self.assertEqual(no_curl_calls, ["compose version"])

            docker_log.unlink()
            res_bad_kube = subprocess.run(
                [str(WINDMILL_SH), "up"],
                env={
                    "PATH": f"{no_jq_bin}:{no_curl_bin}:{base_tools_bin}",
                    "HOME": str(tmp_path),
                    "WINDMILL_STATE_DIR": str(prior_state),
                    "KUBECONFIG_HOST_PATH": str(tmp_path / "missing-kubeconfig"),
                },
                text=True,
                capture_output=True,
            )
            self.assertNotEqual(res_bad_kube.returncode, 0)
            self.assertIn("KUBECONFIG_HOST_PATH not found", res_bad_kube.stderr)
            self.assertEqual(runtime_env.read_text(encoding="utf-8"), sentinel)
            self.assertEqual(docker_log.read_text(encoding="utf-8").splitlines(), ["compose version"])

    def test_windmill_sh_rejects_state_dir_inside_repository_before_writing(self):
        with tempfile.TemporaryDirectory() as tmp:
            tmp_path = Path(tmp)
            mock_bin = tmp_path / "bin"
            mock_bin.mkdir()
            docker_log = tmp_path / "docker.log"
            write_executable(
                mock_bin / "docker",
                "#!/usr/bin/env bash\n"
                f'echo "$*" >> "{docker_log}"\n'
                "exit 0\n",
            )
            write_executable(mock_bin / "systemctl", "#!/usr/bin/env bash\nexit 1\n")
            repo_symlink = tmp_path / "repo_link"
            os.symlink(WINDMILL_DIR, repo_symlink)
            env = {
                "PATH": f"{mock_bin}:{os.environ.get('PATH', '/usr/bin:/bin')}",
                "HOME": str(tmp_path),
            }
            candidates = [
                (WINDMILL_DIR / "tmp_test_state_rel", "infra/workstation/windmill/tmp_test_state_rel", REPO_ROOT),
                (WINDMILL_DIR / "tmp_test_state_abs", str(WINDMILL_DIR / "tmp_test_state_abs"), tmp_path),
                (REPO_ROOT / ".tmp_test_windmill_state", str(REPO_ROOT / ".tmp_test_windmill_state"), tmp_path),
                (WINDMILL_DIR / "tmp_test_sym_nested", str(repo_symlink / "tmp_test_sym_nested"), tmp_path),
            ]
            for abs_target, arg_value, cwd in candidates:
                self.assertFalse(abs_target.exists(), f"preexisting test artifact {abs_target}")
                try:
                    for subcmd in ("up", "down"):
                        res_env = subprocess.run(
                            [str(WINDMILL_SH), subcmd],
                            env={**env, "WINDMILL_STATE_DIR": arg_value},
                            cwd=str(cwd),
                            text=True,
                            capture_output=True,
                        )
                        self.assertNotEqual(res_env.returncode, 0, f"{subcmd} WINDMILL_STATE_DIR={arg_value!r} must fail")
                        self.assertIn("Invalid state_dir", res_env.stderr)
                        self.assertIn("outside the repository", res_env.stderr)
                        self.assertFalse(abs_target.exists(), f"{subcmd} env created {abs_target}")
                finally:
                    shutil.rmtree(abs_target, ignore_errors=True)
            self.assertFalse(docker_log.exists(), "docker must not be called for invalid in-repo state_dir")

    def test_run_tf_apply_rejects_plan_sha256_mismatch_without_applying(self):
        plan_bytes = b"terraform-plan-bytes-v1\n"
        actual_sha = hashlib.sha256(plan_bytes).hexdigest()
        wrong_sha = ("0" if actual_sha[0] != "0" else "1") + actual_sha[1:]

        with MockWindmillServer(
            expected_token="wm-test-token",
            variables={
                "f/vault/vault_addr": {"value": "http://127.0.0.1:8200", "is_secret": False},
                "f/vault/vault_token": {"value": "test-token", "is_secret": True},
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
                "f/vault/vault_token": {"value": "test-token", "is_secret": True},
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
                    'if [[ "${VAULT_TOKEN:-}" == "test-token" ]]; then has_token=1; fi\n'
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
        plan_modules = collect_flow_modules(plan_flow["value"])
        self.assertEqual(len(plan_modules), 1)
        self.assertEqual(plan_modules[0]["id"], "plan")
        self.assertEqual(plan_modules[0]["value"]["type"], "script")
        self.assertEqual(plan_modules[0]["value"]["path"], "f/vault/run_tf_plan")
        for mod in plan_modules:
            self.assertNotIn("apply", str(mod.get("id", "")).lower())
            self.assertNotIn("apply", str((mod.get("value") or {}).get("path", "")).lower())
        self.assertNotIn("failure_module", plan_flow["value"])
        self.assertNotIn("preprocessor_module", plan_flow["value"])

        apply_flow = yaml.safe_load(APPLY_FLOW_YAML.read_text(encoding="utf-8"))
        apply_modules = collect_flow_modules(apply_flow["value"])
        self.assertEqual([m["id"] for m in apply_modules], ["apply"])
        apply_mod = apply_modules[0]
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
        self.assertNotIn("failure_module", apply_flow["value"])
        self.assertNotIn("preprocessor_module", apply_flow["value"])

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
        for obsolete in (
            "resume_form",
            "user_auth_required",
            "approval_gate",
            "up.sh",
            "down.sh",
            "load-vault-token.sh",
            "bootstrap-sync.sh",
            "podman",
            "WINDMILL_ENGINE",
            "--engine",
        ):
            self.assertNotIn(obsolete, windmill_readme)
        self.assertIn("windmill.sh up", windmill_readme)
        self.assertIn("windmill.sh down", windmill_readme)
        for removed_flag in ("--ttl", "--port", "--vault-addr", "--state-dir", "--reason"):
            self.assertNotIn(removed_flag, windmill_readme)
        for env_name in ("WINDMILL_TTL_MINUTES", "WINDMILL_PORT", "VAULT_ADDR", "WINDMILL_STATE_DIR", "WINDMILL_TEARDOWN_REASON"):
            self.assertIn(env_name, windmill_readme)
        self.assertIn("jq", windmill_readme)
        self.assertIn("curl", windmill_readme)
        self.assertIn("Non-goals", windmill_readme)
        self.assertNotIn(".env.example", windmill_readme)

    def test_windmill_sh_down_strict_teardown_and_state_dir_guards(self):
        with tempfile.TemporaryDirectory() as tmp:
            tmp_path = Path(tmp)
            mock_bin = tmp_path / "bin"
            mock_bin.mkdir()
            write_executable(
                mock_bin / "docker",
                "#!/usr/bin/env bash\n"
                'if [[ "${1:-}" == "compose" && "${2:-}" == "version" ]]; then exit 0; fi\n'
                'echo "simulated compose failure" >&2\n'
                "exit 42\n",
            )
            state_dir = tmp_path / "state_fail"
            state_dir.mkdir()
            runtime_env = state_dir / "runtime.env"
            runtime_env.write_text("WINDMILL_DB_PASSWORD=ephemeral\n", encoding="utf-8")

            res_fail = subprocess.run(
                [str(WINDMILL_SH), "down"],
                env={
                    "PATH": f"{mock_bin}:{os.environ.get('PATH', '/usr/bin:/bin')}",
                    "HOME": str(tmp_path),
                    "WINDMILL_STATE_DIR": str(state_dir),
                },
                text=True,
                capture_output=True,
            )
            self.assertNotEqual(res_fail.returncode, 0)
            self.assertNotIn("torn down", res_fail.stdout)
            self.assertIn("preserving", res_fail.stderr)
            self.assertTrue(state_dir.is_dir())
            self.assertTrue(runtime_env.is_file())

            ok_bin = tmp_path / "ok_bin"
            ok_bin.mkdir()
            docker_log = tmp_path / "ok_docker.log"
            write_executable(
                ok_bin / "docker",
                "#!/usr/bin/env bash\n"
                f'echo "$*" >> "{docker_log}"\n'
                "exit 0\n",
            )
            for bad_state in ("", "/", "//", "//.", "//..", "///", "/.", "/..", "/tmp", "/tmp/..", "/nonexistent/.."):
                for subcmd in ("down", "up"):
                    env_bad = subprocess.run(
                        [str(WINDMILL_SH), subcmd],
                        env={
                            "PATH": f"{ok_bin}:{os.environ.get('PATH', '/usr/bin:/bin')}",
                            "HOME": str(tmp_path),
                            "WINDMILL_STATE_DIR": bad_state,
                        },
                        cwd=str(state_dir),
                        text=True,
                        capture_output=True,
                    )
                    self.assertNotEqual(env_bad.returncode, 0, f"expected failure for {subcmd} WINDMILL_STATE_DIR={bad_state!r}")
                    self.assertTrue(runtime_env.is_file())

            symlink_target = tmp_path / "victim_dir"
            symlink_target.mkdir()
            (symlink_target / "sub").mkdir()
            (symlink_target / "keep.txt").write_text("do-not-delete\n", encoding="utf-8")
            (symlink_target / "runtime.env").write_text("WINDMILL_DB_PASSWORD=ephemeral\n", encoding="utf-8")
            symlink_state = tmp_path / "symlink_state"
            os.symlink(symlink_target, symlink_state)
            for sym_arg in (str(symlink_state), f"{symlink_state}//", f"{symlink_state}/.", f"{symlink_state}/sub/.."):
                for subcmd in ("down", "up"):
                    sym_res = subprocess.run(
                        [str(WINDMILL_SH), subcmd],
                        env={
                            "PATH": f"{ok_bin}:{os.environ.get('PATH', '/usr/bin:/bin')}",
                            "HOME": str(tmp_path),
                            "WINDMILL_STATE_DIR": sym_arg,
                        },
                        text=True,
                        capture_output=True,
                    )
                    self.assertNotEqual(sym_res.returncode, 0, f"symlink state_dir {sym_arg!r} must fail in {subcmd}")
            self.assertTrue((symlink_target / "keep.txt").is_file())
            self.assertTrue((symlink_target / "runtime.env").is_file())

            sym_parent = tmp_path / "sym_windmill_dir"
            os.symlink(WINDMILL_DIR, sym_parent)
            res_sym_script_dir = subprocess.run(
                [str(sym_parent / "windmill.sh"), "down"],
                env={
                    "PATH": f"{ok_bin}:{os.environ.get('PATH', '/usr/bin:/bin')}",
                    "HOME": str(tmp_path),
                    "WINDMILL_STATE_DIR": str(WINDMILL_DIR),
                },
                text=True,
                capture_output=True,
            )
            self.assertNotEqual(res_sym_script_dir.returncode, 0)
            self.assertIn("Invalid state_dir", res_sym_script_dir.stderr)

            sym_env_state = tmp_path / "sym_env_state"
            sym_env_state.mkdir()
            os.symlink(symlink_target / "runtime.env", sym_env_state / "runtime.env")
            down_sym_env = subprocess.run(
                [str(WINDMILL_SH), "down"],
                env={
                    "PATH": f"{ok_bin}:{os.environ.get('PATH', '/usr/bin:/bin')}",
                    "HOME": str(tmp_path),
                    "WINDMILL_STATE_DIR": str(sym_env_state),
                },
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
                [str(WINDMILL_SH), "down"],
                env={
                    "PATH": f"{ok_bin}:{os.environ.get('PATH', '/usr/bin:/bin')}",
                    "HOME": str(tmp_path),
                    "WINDMILL_STATE_DIR": str(extra_dir),
                },
                text=True,
                capture_output=True,
            )
            self.assertEqual(partial_down.returncode, 0, partial_down.stderr)
            self.assertFalse((extra_dir / "runtime.env").exists())
            self.assertTrue((extra_dir / "unrelated-user-file.txt").is_file())

            idem_down = subprocess.run(
                [str(WINDMILL_SH), "down"],
                env={
                    "PATH": f"{ok_bin}:{os.environ.get('PATH', '/usr/bin:/bin')}",
                    "HOME": str(tmp_path),
                    "WINDMILL_STATE_DIR": str(tmp_path / "nonexistent_state"),
                },
                text=True,
                capture_output=True,
            )
            self.assertEqual(idem_down.returncode, 0, idem_down.stderr)
            self.assertIn("down -v --remove-orphans", docker_log.read_text(encoding="utf-8"))

    def test_windmill_sh_invoked_through_file_symlink_uses_real_compose_path(self):
        with tempfile.TemporaryDirectory() as tmp:
            tmp_path = Path(tmp)
            mock_bin = tmp_path / "bin"
            mock_bin.mkdir()
            argv_log = tmp_path / "docker_argv.log"
            write_executable(
                mock_bin / "docker",
                "#!/usr/bin/env bash\n"
                'if [[ "${1:-}" == "compose" && "${2:-}" == "version" ]]; then exit 0; fi\n'
                f'printf \'%s\\n\' "$@" > "{argv_log}"\n'
                "exit 0\n",
            )
            write_executable(mock_bin / "systemctl", "#!/usr/bin/env bash\nexit 1\n")
            link_dir = tmp_path / "Automate"
            link_dir.mkdir()
            link = link_dir / "windmill.sh"
            os.symlink(WINDMILL_SH, link)
            state_dir = tmp_path / "state"
            res = subprocess.run(
                [str(link), "down"],
                env={
                    "PATH": f"{mock_bin}:{os.environ.get('PATH', '/usr/bin:/bin')}",
                    "HOME": str(tmp_path),
                    "WINDMILL_STATE_DIR": str(state_dir),
                },
                text=True,
                capture_output=True,
            )
            self.assertTrue(argv_log.is_file(), res.stderr)
            argv = argv_log.read_text(encoding="utf-8").splitlines()
            self.assertIn("-f", argv)
            self.assertEqual(argv[argv.index("-f") + 1], str(COMPOSE_PATH.resolve()))
            self.assertEqual(res.returncode, 0, res.stderr)


if __name__ == "__main__":
    unittest.main()
