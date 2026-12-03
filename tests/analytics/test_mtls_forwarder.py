import http.client
import importlib.util
import json
from pathlib import Path
import ssl
import subprocess
import sys
import tempfile
import unittest
import urllib.error
import urllib.request

import duckdb


REPO_ROOT = Path(__file__).resolve().parents[2]
REFRESH_PY = REPO_ROOT / "analytics/duckdb/refresh.py"
FORWARDER_PY = REPO_ROOT / "analytics/duckdb/mtls_forwarder.py"
MOCK_LOKI_PY = REPO_ROOT / "tests/analytics/mock_loki.py"
FIXTURE_JSONL = REPO_ROOT / "tests/analytics/fixtures/blog_analytics_sample.jsonl"


def load_module(name: str, path: Path):
    spec = importlib.util.spec_from_file_location(name, path)
    assert spec is not None and spec.loader is not None
    module = importlib.util.module_from_spec(spec)
    sys.modules[name] = module
    spec.loader.exec_module(module)
    return module


def run_openssl(args: list[str]) -> None:
    res = subprocess.run(
        ["openssl", *args],
        capture_output=True,
        text=True,
        check=False,
    )
    if res.returncode != 0:
        raise RuntimeError(f"openssl {' '.join(args)} failed: {res.stderr}")


def create_mtls_pki(root: Path) -> dict[str, Path]:
    ca_key = root / "ca.key"
    ca_crt = root / "ca.crt"
    srv_key = root / "server.key"
    srv_csr = root / "server.csr"
    srv_crt = root / "server.crt"
    srv_ext = root / "server.ext"
    cli_key = root / "client.key"
    cli_csr = root / "client.csr"
    cli_crt = root / "client.crt"
    cli_ext = root / "client.ext"
    rogue_ca_key = root / "rogue-ca.key"
    rogue_ca_crt = root / "rogue-ca.crt"
    rogue_key = root / "rogue.key"
    rogue_csr = root / "rogue.csr"
    rogue_crt = root / "rogue.crt"

    run_openssl(["genrsa", "-out", str(ca_key), "2048"])
    run_openssl(
        [
            "req",
            "-x509",
            "-new",
            "-nodes",
            "-key",
            str(ca_key),
            "-sha256",
            "-days",
            "2",
            "-subj",
            "/CN=test-loki-ca",
            "-addext",
            "basicConstraints=critical,CA:TRUE",
            "-addext",
            "keyUsage=critical,keyCertSign,cRLSign",
            "-out",
            str(ca_crt),
        ]
    )

    srv_ext.write_text(
        "basicConstraints=CA:FALSE\nkeyUsage=digitalSignature,keyEncipherment\nextendedKeyUsage=serverAuth\nsubjectAltName=IP:127.0.0.1\n",
        encoding="utf-8",
    )
    run_openssl(["genrsa", "-out", str(srv_key), "2048"])
    run_openssl(["req", "-new", "-key", str(srv_key), "-subj", "/CN=loki-a1-2", "-out", str(srv_csr)])
    run_openssl(
        [
            "x509",
            "-req",
            "-in",
            str(srv_csr),
            "-CA",
            str(ca_crt),
            "-CAkey",
            str(ca_key),
            "-CAcreateserial",
            "-out",
            str(srv_crt),
            "-days",
            "2",
            "-sha256",
            "-extfile",
            str(srv_ext),
        ]
    )

    cli_ext.write_text(
        "basicConstraints=CA:FALSE\nkeyUsage=digitalSignature\nextendedKeyUsage=clientAuth\n",
        encoding="utf-8",
    )
    run_openssl(["genrsa", "-out", str(cli_key), "2048"])
    run_openssl(["req", "-new", "-key", str(cli_key), "-subj", "/CN=grafana-a1-1", "-out", str(cli_csr)])
    run_openssl(
        [
            "x509",
            "-req",
            "-in",
            str(cli_csr),
            "-CA",
            str(ca_crt),
            "-CAkey",
            str(ca_key),
            "-CAcreateserial",
            "-out",
            str(cli_crt),
            "-days",
            "2",
            "-sha256",
            "-extfile",
            str(cli_ext),
        ]
    )

    run_openssl(["genrsa", "-out", str(rogue_ca_key), "2048"])
    run_openssl(
        [
            "req",
            "-x509",
            "-new",
            "-nodes",
            "-key",
            str(rogue_ca_key),
            "-sha256",
            "-days",
            "2",
            "-subj",
            "/CN=rogue-ca",
            "-addext",
            "basicConstraints=critical,CA:TRUE",
            "-addext",
            "keyUsage=critical,keyCertSign,cRLSign",
            "-out",
            str(rogue_ca_crt),
        ]
    )
    run_openssl(["genrsa", "-out", str(rogue_key), "2048"])
    run_openssl(["req", "-new", "-key", str(rogue_key), "-subj", "/CN=rogue-client", "-out", str(rogue_csr)])
    run_openssl(
        [
            "x509",
            "-req",
            "-in",
            str(rogue_csr),
            "-CA",
            str(rogue_ca_crt),
            "-CAkey",
            str(rogue_ca_key),
            "-CAcreateserial",
            "-out",
            str(rogue_crt),
            "-days",
            "2",
            "-sha256",
            "-extfile",
            str(cli_ext),
        ]
    )

    return {
        "ca_crt": ca_crt,
        "srv_key": srv_key,
        "srv_crt": srv_crt,
        "cli_key": cli_key,
        "cli_crt": cli_crt,
        "rogue_key": rogue_key,
        "rogue_crt": rogue_crt,
    }


def make_server_ssl_context(pki: dict[str, Path]) -> ssl.SSLContext:
    ctx = ssl.SSLContext(ssl.PROTOCOL_TLS_SERVER)
    ctx.minimum_version = ssl.TLSVersion.TLSv1_2
    ctx.verify_mode = ssl.CERT_REQUIRED
    ctx.load_cert_chain(certfile=str(pki["srv_crt"]), keyfile=str(pki["srv_key"]))
    ctx.load_verify_locations(cafile=str(pki["ca_crt"]))
    return ctx


class LokiMtlsForwarderTests(unittest.TestCase):
    @classmethod
    def setUpClass(cls) -> None:
        cls.refresh = load_module("blog_analytics_refresh", REFRESH_PY)
        cls.forwarder = load_module("blog_analytics_mtls_forwarder", FORWARDER_PY)
        cls.mock_loki = load_module("blog_analytics_mock_loki", MOCK_LOKI_PY)

    def test_direct_tls_without_client_cert_fails_and_forwarder_enforces_auth_paths_and_e2e_refresh(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            pki = create_mtls_pki(root)
            server_ctx = make_server_ssl_context(pki)
            records = self.mock_loki.load_fixture_records(FIXTURE_JSONL)
            captured: list[dict[str, object]] = []

            with self.mock_loki.run_mock_loki(
                records,
                expected_tenant="proj",
                max_entries_limit_per_query=2000,
                captured_requests=captured,
                ssl_context=server_ctx,
            ) as https_url:
                no_client_ctx = ssl.create_default_context(cafile=str(pki["ca_crt"]))
                with self.assertRaises((ssl.SSLError, urllib.error.URLError)):
                    urllib.request.urlopen(f"{https_url}/ready", context=no_client_ctx, timeout=5)

                with self.forwarder.run_mtls_forwarder(
                    https_url,
                    pki["ca_crt"],
                    pki["cli_crt"],
                    pki["cli_key"],
                ) as (proxy_url, token):
                    self.assertTrue(proxy_url.startswith("http://127.0.0.1:"))
                    port = int(proxy_url.rsplit(":", 1)[1])

                    conn = http.client.HTTPConnection("127.0.0.1", port, timeout=5)
                    conn.request("GET", "/ready")
                    self.assertEqual(conn.getresponse().status, 403)
                    conn.close()

                    conn = http.client.HTTPConnection("127.0.0.1", port, timeout=5)
                    conn.request("GET", "/ready", headers={"Authorization": "Bearer wrong-token"})
                    self.assertEqual(conn.getresponse().status, 403)
                    conn.close()

                    for method in ("POST", "PUT", "DELETE"):
                        conn = http.client.HTTPConnection("127.0.0.1", port, timeout=5)
                        conn.request(method, "/loki/api/v1/query_range", headers={"Authorization": f"Bearer {token}"})
                        self.assertEqual(conn.getresponse().status, 405)
                        conn.close()

                    for bad_path in ("/loki/api/v1/push", "/../ready", "//ready"):
                        conn = http.client.HTTPConnection("127.0.0.1", port, timeout=5)
                        conn.request("GET", bad_path, headers={"Authorization": f"Bearer {token}"})
                        self.assertEqual(conn.getresponse().status, 403)
                        conn.close()

                    conn = http.client.HTTPConnection("127.0.0.1", port, timeout=5)
                    conn.request("GET", "/ready", headers={"Authorization": f"Bearer {token}"})
                    resp = conn.getresponse()
                    self.assertEqual(resp.status, 200)
                    self.assertEqual(resp.read(), b"ready\n")
                    conn.close()

                db_path = root / "analytics.duckdb"
                summary = self.refresh.run_refresh(
                    db_path=db_path,
                    days=["2026-11-25", "2026-11-26"],
                    loki_url=https_url,
                    loki_tenant="proj",
                    fixture_path=None,
                    selector=self.refresh.DEFAULT_SELECTOR,
                    limit=2000,
                    spillover_minutes=60,
                    storage_version="v1.5.0",
                    max_bytes=268435456,
                    allow_empty_overwrite=False,
                    loki_ca=pki["ca_crt"],
                    loki_cert=pki["cli_crt"],
                    loki_key=pki["cli_key"],
                )
                self.assertEqual(summary.days_refreshed, ["2026-11-25", "2026-11-26"])
                self.assertEqual(summary.rows_written, 13)
                self.assertTrue(captured)
                for req in captured:
                    lower_headers = {k.lower(): v for k, v in req["headers"].items()}
                    self.assertNotIn("authorization", lower_headers)
                    self.assertEqual(lower_headers.get("x-scope-orgid"), "proj")

                con = duckdb.connect(str(db_path), read_only=True)
                try:
                    rows = con.execute(
                        "SELECT analytics_day::VARCHAR, rollup_grain, views, unique_visitors FROM blog_analytics_daily ORDER BY analytics_day, rollup_grain, page_slug, page_topic"
                    ).fetchall()
                finally:
                    con.close()
                self.assertEqual(len(rows), 13)
                self.assertIn(("2026-11-25", "site", 7, 3), rows)
                self.assertIn(("2026-11-26", "site", 2, 1), rows)

    def test_untrusted_client_cert_results_in_502_and_validation_rejects_bad_args(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            pki = create_mtls_pki(root)
            server_ctx = make_server_ssl_context(pki)

            with self.mock_loki.run_mock_loki(
                [],
                expected_tenant="proj",
                ssl_context=server_ctx,
            ) as https_url:
                with self.forwarder.run_mtls_forwarder(
                    https_url,
                    pki["ca_crt"],
                    pki["rogue_crt"],
                    pki["rogue_key"],
                ) as (proxy_url, token):
                    port = int(proxy_url.rsplit(":", 1)[1])
                    conn = http.client.HTTPConnection("127.0.0.1", port, timeout=5)
                    conn.request("GET", "/ready", headers={"Authorization": f"Bearer {token}"})
                    resp = conn.getresponse()
                    body = json.loads(resp.read().decode("utf-8"))
                    conn.close()
                    self.assertEqual(resp.status, 502)
                    self.assertEqual(body.get("error"), "upstream request failed")

            with self.assertRaisesRegex(ValueError, "https://"):
                with self.forwarder.run_mtls_forwarder(
                    "http://10.200.0.12:3100",
                    pki["ca_crt"],
                    pki["cli_crt"],
                    pki["cli_key"],
                ):
                    pass

            with self.assertRaisesRegex(ValueError, "all three mTLS paths"):
                self.refresh.run_refresh(
                    db_path=root / "partial.duckdb",
                    days=["2026-11-25"],
                    loki_url="https://10.200.0.12:3100",
                    loki_tenant="proj",
                    fixture_path=None,
                    selector=self.refresh.DEFAULT_SELECTOR,
                    limit=2000,
                    spillover_minutes=60,
                    storage_version="v1.5.0",
                    max_bytes=268435456,
                    allow_empty_overwrite=False,
                    loki_ca=pki["ca_crt"],
                )

            with self.assertRaisesRegex(ValueError, "--fixture"):
                self.refresh.run_refresh(
                    db_path=root / "fixture-conflict.duckdb",
                    days=[],
                    loki_url=None,
                    loki_tenant="proj",
                    fixture_path=FIXTURE_JSONL,
                    selector=self.refresh.DEFAULT_SELECTOR,
                    limit=2000,
                    spillover_minutes=60,
                    storage_version="v1.5.0",
                    max_bytes=268435456,
                    allow_empty_overwrite=False,
                    loki_ca=pki["ca_crt"],
                    loki_cert=pki["cli_crt"],
                    loki_key=pki["cli_key"],
                )

    def test_init_empty_creates_schema_once_and_preserves_existing_db(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            db_path = root / "analytics.duckdb"

            rc = self.refresh.main(["--init-empty", "--db", str(db_path)])
            self.assertEqual(rc, 0)
            self.assertTrue(db_path.is_file())
            self.assertFalse(Path(f"{db_path}.wal").exists())

            con = duckdb.connect(str(db_path), read_only=True)
            try:
                count = con.execute("SELECT COUNT(*) FROM blog_analytics_daily").fetchone()[0]
                self.assertEqual(count, 0)
            finally:
                con.close()

            self.refresh.run_refresh(
                db_path=db_path,
                days=["2026-11-25"],
                loki_url=None,
                loki_tenant="proj",
                fixture_path=FIXTURE_JSONL,
                selector=self.refresh.DEFAULT_SELECTOR,
                limit=2000,
                spillover_minutes=60,
                storage_version="v1.5.0",
                max_bytes=268435456,
                allow_empty_overwrite=False,
            )

            rc2 = self.refresh.main(["--init-empty", "--db", str(db_path)])
            self.assertEqual(rc2, 0)
            con2 = duckdb.connect(str(db_path), read_only=True)
            try:
                count_after = con2.execute("SELECT COUNT(*) FROM blog_analytics_daily").fetchone()[0]
                self.assertGreater(count_after, 0)
            finally:
                con2.close()


if __name__ == "__main__":
    unittest.main()
