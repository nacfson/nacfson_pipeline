import gzip
import hashlib
import io
import json
import os
import shutil
import socket
import subprocess
import tarfile
import tempfile
import unittest

REPO = os.path.abspath(os.path.join(os.path.dirname(__file__), "..", ".."))
SCRIPT = os.path.join(REPO, "scripts", "ops", "cutover-bundle.sh")
SCRIPT_LIB = os.path.join(REPO, "scripts", "lib")
STATUS_FIXTURES = os.path.join(REPO, "tests", "fixtures", "openbao", "2.0.0", "status")

LIVE_HCL = """ui = false

storage "raft" {
  path = "/var/lib/openbao/data"
  node_id = "openbao-0"
}

listener "tcp" {
  address = "0.0.0.0:8200"
  cluster_address = "0.0.0.0:8201"
  tls_disable = 1
}

seal "gcpckms" {
  project    = "nacfson-pipeline"
  region     = "asia-northeast3"
  key_ring   = "nacfson-vault"
  crypto_key = "openbao-unseal"
}

api_addr = "http://openbao-service.vault.svc:8200"
cluster_addr = "http://openbao-0.openbao-internal.vault.svc:8201"
"""

KUBECTL_STUB = r"""#!/usr/bin/env bash
set -u
STATE="__STATE__"
printf '%s\n' "$*" >> "$STATE/calls.log"
args=("$@")
while [[ "${args[0]:-}" == --as* ]]; do args=("${args[@]:1}"); done
joined="${args[*]}"
case "$joined" in
  "get configmap openbao-config -n vault -o jsonpath="*)
    cat "$STATE/live.hcl"
    ;;
  "patch configmap openbao-config -n vault --type=merge -p "*)
    printf '%s\n' "${args[-1]}" >> "$STATE/cm-patches.log"
    ;;
  *"bao status -format=json"*)
    bao_state="$(cat "$STATE/bao-state")"
    if [[ "$bao_state" == "unreachable" ]]; then
      echo 'error: unable to upgrade connection: container not found ("openbao")' >&2
      exit 1
    fi
    cat "__FIXTURES__/$bao_state.json"
    case "$bao_state" in
      unsealed-*) exit 0 ;;
      *) exit 2 ;;
    esac
    ;;
  "delete pod -n vault openbao-0"*)
    if [[ -f "$STATE/cm-patches.log" ]]; then
      config="$(tail -n 1 "$STATE/cm-patches.log")"
    else
      config="$(cat "$STATE/live.hcl")"
    fi
    kms="false"
    [[ "$config" == *gcpckms* ]] && kms="true"
    case "$(cat "$STATE/bao-state")" in
      sealed-shamir | unsealed-shamir | sealed-migration)
        if [[ "$kms" == "true" ]]; then echo sealed-migration; else echo sealed-shamir; fi > "$STATE/bao-state"
        ;;
      sealed-auto | unsealed-auto)
        if [[ "$kms" == "true" ]]; then echo unsealed-auto; else echo unreachable; fi > "$STATE/bao-state"
        ;;
    esac
    ;;
  *"bao operator init"*)
    echo sealed-shamir > "$STATE/bao-state"
    echo '{"unseal_keys_b64":["temp-key"],"root_token":"temp-root"}'
    ;;
  *"bao operator unseal -migrate"*)
    echo unsealed-auto > "$STATE/bao-state"
    ;;
  *"bao operator unseal"*)
    echo unsealed-shamir > "$STATE/bao-state"
    ;;
  "exec -i -n vault openbao-0 -- tee /tmp/openbao.snap")
    cat > /dev/null
    ;;
  "get configmap cutover-restore-state -n vault -o jsonpath="*)
    [[ -f "$STATE/marker" ]] && cat "$STATE/marker"
    ;;
  "get deployment vault-db-proxy -n vault -o jsonpath="*)
    [[ -f "$STATE/db-proxy-avail" ]] && cat "$STATE/db-proxy-avail"
    ;;
  "get deployment vault-ai-proxy -n vault -o jsonpath="*)
    [[ -f "$STATE/ai-avail" ]] && cat "$STATE/ai-avail"
    ;;
  "get deployment vault-notify-proxy -n vault -o jsonpath="*)
    [[ -f "$STATE/notify-avail" ]] && cat "$STATE/notify-avail"
    ;;
  "get job postgres-init-job -n identity -o jsonpath="*)
    [[ -f "$STATE/init-job-failed" ]] && cat "$STATE/init-job-failed"
    ;;
  "get pod postgres-0 -n identity -o jsonpath="*)
    [[ -f "$STATE/pg-ready" ]] && cat "$STATE/pg-ready"
    ;;
  "create configmap cutover-restore-state "*)
    for a in "${args[@]}"; do
      [[ "$a" == --from-literal=bundle-sha256=* ]] && printf 'bundle-sha256: %s\n' "${a#--from-literal=bundle-sha256=}"
    done
    ;;
  "apply -f "*)
    if grep -q '^bundle-sha256: ' "${args[-1]}" 2>/dev/null; then
      sed -n 's/^bundle-sha256: //p' "${args[-1]}" | tr -d '\n' > "$STATE/marker"
    fi
    ;;
  *" port-forward "*)
    pf_spec="${args[-1]}"
    local_port="${pf_spec%%:*}"
    exec python3 -c "import socket,signal,sys; s=socket.socket(); s.setsockopt(socket.SOL_SOCKET,socket.SO_REUSEADDR,1); s.bind(('127.0.0.1', int(sys.argv[1]))); s.listen(5); signal.pause()" "$local_port"
    ;;
esac
exit 0
"""

HELPER_STUB = """#!/usr/bin/env bash
printf '%s %s\\n' "$(basename "$0")" "$*" >> "__STATE__/calls.log"
exit 0
"""

TERRAFORM_STUB = """#!/usr/bin/env bash
set -u
chdir=""
for arg in "$@"; do
  case "$arg" in
    -chdir=*) chdir="${arg#-chdir=}" ;;
  esac
done
backend_present="false"
if [[ -n "$chdir" && -f "$chdir/backend.tf" ]]; then
  backend_present="true"
fi
printf 'terraform %s backend_tf=%s\\n' "$*" "$backend_present" >> "__STATE__/calls.log"
case "$*" in
  *" state show "*) exit 1 ;;
esac
exit 0
"""


def _write_executable(path, body):
    with open(path, "w", encoding="utf-8") as fh:
        fh.write(body)
    os.chmod(path, 0o755)


def _gz_bytes(text):
    buf = io.BytesIO()
    with gzip.GzipFile(fileobj=buf, mode="wb", mtime=0) as gz:
        gz.write(text.encode())
    return buf.getvalue()


def _make_bundle(bundle_dir):
    os.makedirs(bundle_dir, mode=0o700)
    os.chmod(bundle_dir, 0o700)
    files = {
        "openbao.snap": b"snapshot",
        "keycloak.dump.gz": _gz_bytes("keycloak"),
        "proj_pn.dump.gz": _gz_bytes("pn"),
        "proj_health.dump.gz": _gz_bytes("health"),
        "edge-tls-secrets.yaml": b"apiVersion: v1\nkind: Secret\nmetadata:\n  name: auth-tls\n  namespace: platform\n",
    }
    tar_buf = io.BytesIO()
    with tarfile.open(fileobj=tar_buf, mode="w") as tar:
        info = tarfile.TarInfo("logs.txt")
        data = b"log"
        info.size = len(data)
        tar.addfile(info, io.BytesIO(data))
    gz_buf = io.BytesIO()
    with gzip.GzipFile(fileobj=gz_buf, mode="wb", mtime=0) as gz:
        gz.write(tar_buf.getvalue())
    files["victoria-logs-data.tar.gz"] = gz_buf.getvalue()
    lines = []
    for name, data in files.items():
        with open(os.path.join(bundle_dir, name), "wb") as fh:
            fh.write(data)
        lines.append(f"{hashlib.sha256(data).hexdigest()}  {name}")
    with open(os.path.join(bundle_dir, "manifest.sha256"), "w", encoding="utf-8") as fh:
        fh.write("\n".join(lines) + "\n")


class CutoverRestoreOrderTest(unittest.TestCase):
    def _run_restore(
        self,
        target,
        extra_args=(),
        bao_state="uninitialized",
        marker=None,
        db_proxy_avail=None,
        ai_avail=None,
        notify_avail=None,
        init_job_failed=None,
        pg_ready=None,
        openbao_local_port=None,
    ):
        tmp = tempfile.mkdtemp()
        self.addCleanup(shutil.rmtree, tmp)
        repo = os.path.join(tmp, "repo")
        scripts = os.path.join(repo, "scripts")
        scripts_ops = os.path.join(scripts, "ops")
        scripts_vault = os.path.join(scripts, "vault")
        infra_vault_dst = os.path.join(repo, "infra", "vault")
        os.makedirs(scripts_ops)
        os.makedirs(scripts_vault)
        os.makedirs(infra_vault_dst)
        os.makedirs(os.path.join(repo, "deploy", "platform", "vault", "policies"))
        for fname in os.listdir(os.path.join(REPO, "infra", "vault")):
            if fname.endswith(".tf") or fname == ".terraform.lock.hcl":
                shutil.copy(os.path.join(REPO, "infra", "vault", fname), os.path.join(infra_vault_dst, fname))
        shutil.copy(SCRIPT, os.path.join(scripts_ops, "cutover-bundle.sh"))
        shutil.copytree(SCRIPT_LIB, os.path.join(scripts, "lib"))
        state = os.path.join(tmp, "state")
        os.makedirs(state)
        with open(os.path.join(state, "live.hcl"), "w", encoding="utf-8") as fh:
            fh.write(LIVE_HCL)
        with open(os.path.join(state, "bao-state"), "w", encoding="utf-8") as fh:
            fh.write(bao_state)
        if marker is not None:
            with open(os.path.join(state, "marker"), "w", encoding="utf-8") as fh:
                fh.write(marker)
        for fname, val in (
            ("db-proxy-avail", db_proxy_avail),
            ("ai-avail", ai_avail),
            ("notify-avail", notify_avail),
            ("init-job-failed", init_job_failed),
            ("pg-ready", pg_ready),
        ):
            if val is not None:
                with open(os.path.join(state, fname), "w", encoding="utf-8") as fh:
                    fh.write(val)
        _write_executable(os.path.join(scripts_ops, "db-migrate-dump.sh"), HELPER_STUB.replace("__STATE__", state))
        for helper in ("vault-reconcile.sh",):
            _write_executable(os.path.join(scripts_vault, helper), HELPER_STUB.replace("__STATE__", state))
        bin_dir = os.path.join(tmp, "bin")
        os.makedirs(bin_dir)
        _write_executable(os.path.join(bin_dir, "kubectl"), KUBECTL_STUB.replace("__STATE__", state).replace("__FIXTURES__", STATUS_FIXTURES))
        _write_executable(os.path.join(bin_dir, "terraform"), TERRAFORM_STUB.replace("__STATE__", state))
        bundle = os.path.join(tmp, "bundle")
        _make_bundle(bundle)
        if openbao_local_port is None:
            with socket.socket() as sock:
                sock.bind(("127.0.0.1", 0))
                openbao_local_port = sock.getsockname()[1]
        env = {
            **os.environ,
            "PATH": f"{bin_dir}:{os.environ['PATH']}",
            "VAULT_TOKEN": "old-root",
            "UNSEAL_KEY": "old-unseal",
            "CUTOVER_POLL_SECONDS": "0",
            "OPENBAO_LOCAL_PORT": str(openbao_local_port),
        }
        result = subprocess.run(
            ["bash", os.path.join(scripts_ops, "cutover-bundle.sh"), "restore", "--bundle-dir", bundle,
             "--target", target, "--yes", *extra_args],
            capture_output=True, text=True, env=env, timeout=60,
        )
        calls_path = os.path.join(state, "calls.log")
        calls = open(calls_path, encoding="utf-8").read().splitlines() if os.path.exists(calls_path) else []
        patches_path = os.path.join(state, "cm-patches.log")
        patches = open(patches_path, encoding="utf-8").read().splitlines() if os.path.exists(patches_path) else []
        marker_path = os.path.join(state, "marker")
        self.marker = open(marker_path, encoding="utf-8").read() if os.path.exists(marker_path) else None
        with open(os.path.join(bundle, "manifest.sha256"), "rb") as fh:
            self.bundle_sha = hashlib.sha256(fh.read()).hexdigest()
        return result, calls, patches

    @staticmethod
    def _index(calls, needle):
        for i, call in enumerate(calls):
            if needle in call:
                return i
        raise AssertionError(f"call containing {needle!r} not found in:\n" + "\n".join(calls))

    def test_gke_restore_order_lets_postgres_start_before_database_load(self):
        result, calls, _ = self._run_restore("gke")
        self.assertEqual(result.returncode, 0, result.stdout + result.stderr)
        idx = lambda needle: self._index(calls, needle)
        suspend_vault = idx('patch kustomization vault -n flux-system --type=merge -p {"spec":{"suspend":true}}')
        suspend_identity = idx('patch kustomization identity -n flux-system --type=merge -p {"spec":{"suspend":true}}')
        snapshot = idx("raft snapshot restore")
        migrate = idx("bao operator unseal -migrate")
        resume_vault = idx('patch kustomization vault -n flux-system --type=merge -p {"spec":{"suspend":false}}')
        wait_database = idx("wait kustomization/database -n flux-system --for=condition=Ready")
        first_db_load = idx("db-migrate-dump.sh --keycloak")
        resume_identity = idx('patch kustomization identity -n flux-system --type=merge -p {"spec":{"suspend":false}}')
        wait_identity = idx("wait kustomization/identity -n flux-system --for=condition=Ready")
        self.assertLess(suspend_vault, snapshot)
        self.assertLess(suspend_identity, resume_vault)
        self.assertLess(snapshot, migrate)
        self.assertLess(migrate, resume_vault)
        self.assertLess(resume_vault, wait_database)
        self.assertLess(wait_database, first_db_load)
        self.assertLess(first_db_load, resume_identity)
        self.assertLess(resume_identity, wait_identity)

    def test_gke_seal_configs_keep_the_live_storage_path(self):
        result, _, patches = self._run_restore("gke")
        self.assertEqual(result.returncode, 0, result.stdout + result.stderr)
        self.assertEqual(len(patches), 2, patches)
        shamir_hcl = json.loads(patches[0])["data"]["openbao.hcl"]
        kms_hcl = json.loads(patches[1])["data"]["openbao.hcl"]
        self.assertNotIn('seal "gcpckms"', shamir_hcl)
        self.assertIn('path = "/var/lib/openbao/data"', shamir_hcl)
        self.assertEqual(kms_hcl, LIVE_HCL)
        self.assertNotIn("/openbao/data\"", kms_hcl.replace("/var/lib/openbao/data", ""))

    def test_gke_rejects_no_migrate_kms(self):
        result, calls, _ = self._run_restore("gke", ["--no-migrate-kms"])
        self.assertNotEqual(result.returncode, 0)
        self.assertIn("--no-migrate-kms", result.stderr)
        self.assertFalse(any("suspend" in c for c in calls), calls)

    def test_gke_migration_is_detected_from_the_recovery_seal(self):
        result, _, _ = self._run_restore("gke")
        self.assertEqual(result.returncode, 0, result.stdout + result.stderr)
        self.assertIn("PASS: openbao-0 runs on unattended Cloud KMS auto-unseal", result.stdout)
        self.assertEqual(self.marker, self.bundle_sha)

    def test_gke_rerun_after_migration_resumes_without_touching_openbao(self):
        result, calls, patches = self._run_restore("gke", bao_state="unsealed-auto")
        self.assertEqual(result.returncode, 0, result.stdout + result.stderr)
        self.assertIn("[4/7] Skipped", result.stdout)
        self.assertEqual(patches, [])
        self.assertFalse(any("raft snapshot restore" in c or "unseal" in c or "delete pod" in c for c in calls), calls)
        self.assertLess(self._index(calls, "init -reconfigure"), self._index(calls, "import -input=false"))
        self.assertLess(self._index(calls, "vault_auth_backend.kubernetes kubernetes"), self._index(calls, "apply -auto-approve"))
        self.assertLess(self._index(calls, "apply -auto-approve"), self._index(calls, "db-migrate-dump.sh --keycloak"))
        self.assertEqual(self.marker, self.bundle_sha)

    def test_gke_rerun_with_the_same_bundle_marker_resumes(self):
        self._run_restore("gke")
        same = self.bundle_sha
        result, calls, _ = self._run_restore("gke", bao_state="unsealed-auto", marker=same)
        self.assertEqual(result.returncode, 0, result.stdout + result.stderr)
        self.assertFalse(any("raft snapshot restore" in c for c in calls), calls)

    def test_gke_refuses_to_resume_onto_data_from_another_bundle(self):
        result, calls, patches = self._run_restore("gke", bao_state="unsealed-auto", marker="0" * 64)
        self.assertEqual(result.returncode, 1, result.stdout + result.stderr)
        self.assertIn("another bundle", result.stderr)
        self.assertEqual(patches, [])
        self.assertFalse(any("suspend" in c or "apply -f" in c for c in calls), calls)

    def _assert_read_only(self, calls):
        for call in calls:
            self.assertTrue(
                call.startswith("get configmap openbao-config") or "bao status -format=json" in call,
                f"mutating call before the status pre-check passed: {call!r}\n" + "\n".join(calls),
            )

    def test_gke_aborts_before_any_mutation_when_status_is_unreachable(self):
        result, calls, patches = self._run_restore("gke", bao_state="unreachable")
        self.assertEqual(result.returncode, 1, result.stdout + result.stderr)
        self.assertIn("cannot read the openbao-0 status", result.stderr)
        self.assertNotIn("Traceback", result.stderr)
        self.assertEqual(patches, [])
        self._assert_read_only(calls)

    def test_gke_refuses_the_shamir_switch_for_sealed_kms_data(self):
        result, calls, patches = self._run_restore("gke", bao_state="sealed-auto")
        self.assertEqual(result.returncode, 1, result.stdout + result.stderr)
        self.assertIn("openbao-0 is 'sealed-auto'", result.stderr)
        self.assertEqual(patches, [])
        self._assert_read_only(calls)

    def test_gke_takes_the_shamir_switch_from_every_shamir_state(self):
        for state in ("uninitialized", "sealed-shamir", "unsealed-shamir", "sealed-migration"):
            with self.subTest(state=state):
                result, _, patches = self._run_restore("gke", bao_state=state)
                self.assertEqual(result.returncode, 0, result.stdout + result.stderr)
                self.assertEqual(len(patches), 2, patches)

    def test_local_k3s_stops_before_restoring_when_status_stays_unreachable(self):
        result, calls, _ = self._run_restore("local-k3s", bao_state="unreachable")
        self.assertEqual(result.returncode, 1, result.stdout + result.stderr)
        self.assertIn("'unreachable' before the snapshot restore", result.stderr)
        self.assertFalse(any("operator init" in c or "snapshot restore" in c for c in calls), calls)

    def test_local_k3s_restore_does_not_touch_seal_config(self):
        result, calls, patches = self._run_restore("local-k3s")
        self.assertEqual(result.returncode, 0, result.stdout + result.stderr)
        self.assertEqual(patches, [])
        self.assertFalse(any("unseal -migrate" in c for c in calls), calls)
        self.assertLess(self._index(calls, "wait kustomization/database -n flux-system --for=condition=Ready"),
                        self._index(calls, "db-migrate-dump.sh --keycloak"))

    def test_local_k3s_restore_uses_ephemeral_state_without_backend_tf(self):
        result, calls, _ = self._run_restore("local-k3s")
        self.assertEqual(result.returncode, 0, result.stdout + result.stderr)
        tf_apply = next(c for c in calls if c.startswith("terraform ") and "apply -auto-approve" in c)
        self.assertIn("backend_tf=false", tf_apply)
        self.assertIn("policies_dir=", tf_apply)

    def test_restore_refuses_prebound_openbao_local_port(self):
        blocker = socket.socket()
        blocker.bind(("127.0.0.1", 0))
        blocker.listen(1)
        self.addCleanup(blocker.close)
        port = blocker.getsockname()[1]
        result, calls, _ = self._run_restore("gke", bao_state="unsealed-auto", openbao_local_port=port)
        self.assertNotEqual(result.returncode, 0)
        self.assertIn("already in use", result.stderr)
        self.assertFalse(any(c.startswith("terraform ") for c in calls), calls)

    def test_step5_recovers_failed_init_job_and_crashlooping_workloads(self):
        result, calls, _ = self._run_restore(
            "gke",
            bao_state="unsealed-auto",
            db_proxy_avail="False",
            ai_avail="False",
            notify_avail="True",
            init_job_failed="True",
            pg_ready="False",
        )
        self.assertEqual(result.returncode, 0, result.stdout + result.stderr)
        idx = lambda needle: self._index(calls, needle)
        wait_vault = idx("wait kustomization/vault -n flux-system --for=condition=Ready")
        delete_init_job = idx("delete job postgres-init-job -n identity --cascade=background --ignore-not-found")
        restart_pg = idx("rollout restart statefulset/postgres -n identity")
        reconcile_db = idx("annotate kustomization database -n flux-system")
        rollout_pg = idx("rollout status statefulset/postgres -n identity --timeout=600s")
        restart_db_proxy = idx("rollout restart deployment/vault-db-proxy -n vault")
        restart_ai_proxy = idx("rollout restart deployment/vault-ai-proxy -n vault")
        reconcile_proxies = idx("annotate kustomization vault-proxies -n flux-system")
        rollout_db_proxy = idx("rollout status deployment/vault-db-proxy -n vault --timeout=300s")
        rollout_ai_proxy = idx("rollout status deployment/vault-ai-proxy -n vault --timeout=300s")
        wait_proxies = idx("wait kustomization/vault-proxies -n flux-system --for=condition=Ready")
        first_db_load = idx("db-migrate-dump.sh --keycloak")
        self.assertLess(wait_vault, delete_init_job)
        self.assertLess(delete_init_job, reconcile_db)
        self.assertLess(wait_vault, restart_pg)
        self.assertLess(restart_pg, reconcile_db)
        self.assertLess(rollout_pg, restart_db_proxy)
        self.assertLess(restart_db_proxy, reconcile_proxies)
        self.assertLess(rollout_pg, restart_ai_proxy)
        self.assertLess(restart_ai_proxy, reconcile_proxies)
        self.assertLess(reconcile_proxies, rollout_db_proxy)
        self.assertLess(reconcile_proxies, rollout_ai_proxy)
        self.assertLess(rollout_db_proxy, wait_proxies)
        self.assertLess(rollout_ai_proxy, wait_proxies)
        self.assertLess(wait_proxies, first_db_load)
        self.assertFalse(any("rollout restart deployment/vault-notify-proxy" in c for c in calls), calls)
        self.assertFalse(any("rollout status deployment/vault-notify-proxy" in c for c in calls), calls)

    def test_step5_skips_recovery_when_workloads_are_healthy(self):
        result, calls, _ = self._run_restore(
            "gke",
            bao_state="unsealed-auto",
            db_proxy_avail="True",
            ai_avail="True",
            notify_avail="True",
            init_job_failed="False",
            pg_ready="True",
        )
        self.assertEqual(result.returncode, 0, result.stdout + result.stderr)
        self.assertFalse(
            any(
                "rollout restart deployment/vault-" in c
                or "annotate kustomization vault-proxies" in c
                or "delete job postgres-init-job" in c
                or "rollout restart statefulset/postgres" in c
                for c in calls
            ),
            calls,
        )


if __name__ == "__main__":
    unittest.main()
