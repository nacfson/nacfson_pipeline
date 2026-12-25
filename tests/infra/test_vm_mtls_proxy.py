import http.client
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
import importlib.util
from pathlib import Path
import ssl
import subprocess
import tempfile
import threading
import unittest

REPO_ROOT = Path(__file__).resolve().parents[2]
PROXY_PATH = REPO_ROOT / "infra" / "oci" / "ansible" / "roles" / "victoriametrics" / "files" / "vm_mtls_proxy.py"

spec = importlib.util.spec_from_file_location("vm_mtls_proxy", PROXY_PATH)
vm_mtls_proxy = importlib.util.module_from_spec(spec)
spec.loader.exec_module(vm_mtls_proxy)


def _run_openssl(args: list[str], cwd: Path) -> None:
    subprocess.run(
        ["openssl", *args],
        cwd=str(cwd),
        check=True,
        capture_output=True,
        text=True,
    )


def _generate_mtls_pki(tmp: Path) -> dict[str, Path]:
    ca_key = tmp / "ca.key"
    ca_crt = tmp / "ca.crt"
    _run_openssl(["ecparam", "-name", "prime256v1", "-genkey", "-noout", "-out", str(ca_key)], tmp)
    _run_openssl(
        [
            "req",
            "-x509",
            "-new",
            "-key",
            str(ca_key),
            "-subj",
            "/CN=test-ca",
            "-days",
            "2",
            "-addext",
            "basicConstraints=critical,CA:TRUE",
            "-addext",
            "keyUsage=critical,keyCertSign,cRLSign",
            "-out",
            str(ca_crt),
        ],
        tmp,
    )

    server_ext = tmp / "server.ext"
    server_ext.write_text("subjectAltName=IP:127.0.0.1\nextendedKeyUsage=serverAuth\n", encoding="utf-8")
    server_key = tmp / "server.key"
    server_csr = tmp / "server.csr"
    server_crt = tmp / "server.crt"
    _run_openssl(["ecparam", "-name", "prime256v1", "-genkey", "-noout", "-out", str(server_key)], tmp)
    _run_openssl(["req", "-new", "-key", str(server_key), "-subj", "/CN=victoriametrics-a1-2", "-out", str(server_csr)], tmp)
    _run_openssl(
        ["x509", "-req", "-in", str(server_csr), "-CA", str(ca_crt), "-CAkey", str(ca_key), "-CAcreateserial", "-out", str(server_crt), "-days", "2", "-extfile", str(server_ext)],
        tmp,
    )

    client_ext = tmp / "client.ext"
    client_ext.write_text("extendedKeyUsage=clientAuth\n", encoding="utf-8")
    paths: dict[str, Path] = {
        "ca_crt": ca_crt,
        "server_crt": server_crt,
        "server_key": server_key,
    }
    for cn in ("vmagent-gke", "grafana-a1-1", "rogue-client"):
        key = tmp / f"{cn}.key"
        csr = tmp / f"{cn}.csr"
        crt = tmp / f"{cn}.crt"
        _run_openssl(["ecparam", "-name", "prime256v1", "-genkey", "-noout", "-out", str(key)], tmp)
        _run_openssl(["req", "-new", "-key", str(key), "-subj", f"/CN={cn}", "-out", str(csr)], tmp)
        _run_openssl(
            ["x509", "-req", "-in", str(csr), "-CA", str(ca_crt), "-CAkey", str(ca_key), "-CAcreateserial", "-out", str(crt), "-days", "2", "-extfile", str(client_ext)],
            tmp,
        )
        paths[f"{cn}_crt"] = crt
        paths[f"{cn}_key"] = key
    return paths


class VmMtlsProxyAuthorizeTests(unittest.TestCase):
    def test_vmagent_allow_and_deny(self):
        self.assertTrue(vm_mtls_proxy.authorize_request("vmagent-gke", "POST", "/api/v1/write"))
        denied = [
            ("GET", "/api/v1/write"),
            ("PUT", "/api/v1/write"),
            ("DELETE", "/api/v1/write"),
            ("POST", "/api/v1/query"),
            ("GET", "/api/v1/query"),
            ("POST", "/api/v1/admin/tsdb/delete_series"),
            ("POST", "/snapshot/create"),
            ("GET", "/internal/resetRollupResultCache"),
            ("POST", "/api/v1/import"),
            ("POST", "/api/v1/import/prometheus"),
            ("GET", "/metrics"),
            ("POST", "/api/v1/write/../admin/tsdb/delete_series"),
            ("POST", "/api/v1/write/%2e%2e/query"),
            ("POST", "//api/v1/write"),
            ("POST", "/api/v1/write/"),
        ]
        for method, path in denied:
            with self.subTest(method=method, path=path):
                self.assertFalse(vm_mtls_proxy.authorize_request("vmagent-gke", method, path))

    def test_grafana_allow_and_deny(self):
        allowed_paths = [
            "/api/v1/query",
            "/api/v1/query_range",
            "/api/v1/series",
            "/api/v1/labels",
            "/api/v1/metadata",
            "/api/v1/status/buildinfo",
            "/api/v1/status/tsdb",
            "/api/v1/label/service/values",
            "/api/v1/label/__name__/values",
            "/api/v1/label/code.status-1:a/values",
        ]
        for path in allowed_paths:
            for method in ("GET", "POST"):
                with self.subTest(method=method, path=path):
                    self.assertTrue(vm_mtls_proxy.authorize_request("grafana-a1-1", method, path))

        denied = [
            ("DELETE", "/api/v1/query"),
            ("PUT", "/api/v1/query"),
            ("POST", "/api/v1/write"),
            ("GET", "/api/v1/write"),
            ("POST", "/api/v1/admin/tsdb/delete_series"),
            ("GET", "/api/v1/admin/tsdb/delete_series"),
            ("POST", "/snapshot/create"),
            ("GET", "/internal/resetRollupResultCache"),
            ("POST", "/api/v1/import"),
            ("GET", "/metrics"),
            ("GET", "/api/v1/label//values"),
            ("GET", "/api/v1/label/../values"),
            ("GET", "/api/v1/label/%2e%2e/values"),
            ("GET", "/api/v1/label/a/b/values"),
            ("GET", "/api/v1/label/a%2fb/values"),
            ("GET", "/api/v1/query/../admin/tsdb/delete_series"),
        ]
        for method, path in denied:
            with self.subTest(method=method, path=path):
                self.assertFalse(vm_mtls_proxy.authorize_request("grafana-a1-1", method, path))

    def test_unknown_cn_denied(self):
        for cn in ("", "loki-a1-2", "ops-relay", "victoriametrics-a1-2"):
            self.assertFalse(vm_mtls_proxy.authorize_request(cn, "POST", "/api/v1/write"))
            self.assertFalse(vm_mtls_proxy.authorize_request(cn, "GET", "/api/v1/query"))


class VmMtlsProxyLoopbackIntegrationTests(unittest.TestCase):
    def test_mtls_enforcement_and_routing(self):
        seen: list[tuple[str, str, bytes]] = []

        class StubUpstream(BaseHTTPRequestHandler):
            def _reply(self) -> None:
                length = int(self.headers.get("Content-Length", "0"))
                body = self.rfile.read(length) if length else b""
                seen.append((self.command, self.path, body))
                if self.path == "/api/v1/write":
                    self.send_response(204)
                    self.send_header("Content-Length", "0")
                    self.end_headers()
                    return
                payload = b'{"status":"success"}'
                self.send_response(200)
                self.send_header("Content-Type", "application/json")
                self.send_header("Content-Length", str(len(payload)))
                self.end_headers()
                self.wfile.write(payload)

            def do_GET(self) -> None:
                self._reply()

            def do_POST(self) -> None:
                self._reply()

            def log_message(self, format, *args) -> None:
                return

        with tempfile.TemporaryDirectory() as tmpdir:
            pki = _generate_mtls_pki(Path(tmpdir))
            upstream = ThreadingHTTPServer(("127.0.0.1", 0), StubUpstream)
            upstream_port = upstream.server_address[1]
            upstream_thread = threading.Thread(target=upstream.serve_forever, daemon=True)
            upstream_thread.start()

            proxy = vm_mtls_proxy.create_server(
                listen_host="127.0.0.1",
                listen_port=0,
                upstream_host="127.0.0.1",
                upstream_port=upstream_port,
                ca_file=pki["ca_crt"],
                cert_file=pki["server_crt"],
                key_file=pki["server_key"],
                max_body_bytes=64,
                upstream_timeout=5.0,
            )
            proxy_port = proxy.server_address[1]
            proxy_thread = threading.Thread(target=proxy.serve_forever, daemon=True)
            proxy_thread.start()

            try:
                no_cert_ctx = ssl.create_default_context(ssl.Purpose.SERVER_AUTH, cafile=str(pki["ca_crt"]))
                with self.assertRaises((ssl.SSLError, OSError)):
                    conn = http.client.HTTPSConnection("127.0.0.1", proxy_port, context=no_cert_ctx, timeout=5)
                    try:
                        conn.request("GET", "/api/v1/query")
                        conn.getresponse()
                    finally:
                        conn.close()

                def call(cn: str, method: str, path: str, body: bytes | None = None) -> tuple[int, bytes]:
                    ctx = ssl.create_default_context(ssl.Purpose.SERVER_AUTH, cafile=str(pki["ca_crt"]))
                    ctx.load_cert_chain(certfile=str(pki[f"{cn}_crt"]), keyfile=str(pki[f"{cn}_key"]))
                    conn = http.client.HTTPSConnection("127.0.0.1", proxy_port, context=ctx, timeout=5)
                    try:
                        headers = {"Content-Type": "application/x-protobuf"} if body is not None else {}
                        conn.request(method, path, body=body, headers=headers)
                        resp = conn.getresponse()
                        return resp.status, resp.read()
                    finally:
                        conn.close()

                status, _ = call("vmagent-gke", "POST", "/api/v1/write", b"metric-payload")
                self.assertEqual(status, 204)

                status, _ = call("vmagent-gke", "POST", "/api/v1/write", b"x" * 65)
                self.assertEqual(status, 413)

                status, _ = call("vmagent-gke", "GET", "/api/v1/query?query=up")
                self.assertEqual(status, 403)

                status, body = call("grafana-a1-1", "GET", "/api/v1/query?query=up")
                self.assertEqual(status, 200)
                self.assertEqual(body, b'{"status":"success"}')

                status, body = call("grafana-a1-1", "GET", "/api/v1/label/service/values")
                self.assertEqual(status, 200)
                self.assertEqual(body, b'{"status":"success"}')

                status, _ = call("grafana-a1-1", "POST", "/api/v1/write", b"blocked")
                self.assertEqual(status, 403)

                status, _ = call("grafana-a1-1", "POST", "/snapshot/create")
                self.assertEqual(status, 403)

                status, _ = call("rogue-client", "GET", "/api/v1/query")
                self.assertEqual(status, 403)

                self.assertEqual(
                    seen,
                    [
                        ("POST", "/api/v1/write", b"metric-payload"),
                        ("GET", "/api/v1/query?query=up", b""),
                        ("GET", "/api/v1/label/service/values", b""),
                    ],
                )
            finally:
                proxy.shutdown()
                proxy.server_close()
                upstream.shutdown()
                upstream.server_close()


if __name__ == "__main__":
    unittest.main()
