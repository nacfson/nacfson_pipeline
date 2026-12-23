from __future__ import annotations

import builtins
import http.client
import http.server
import io
import json
import socket
import socketserver
import sys
import tempfile
import threading
import time
import unittest
from pathlib import Path
from unittest import mock

from loadtest.cli import main as cli_main
from loadtest.config import (
    ConfigError,
    EotSpec,
    FaultSpec,
    PhaseSpec,
    RouteSpec,
    ScenarioSpec,
    TargetProfile,
    _parse_yaml_subset,
    load_scenario_spec,
    load_structured_file,
    load_target_profile,
    redact_text,
    redact_value,
    resolve_and_pin_target,
    validate_pair,
)
from loadtest.engine import HttpLoadEngine
from loadtest.interfaces import CommandFaultDriver, FaultError, NoopTelemetryAdapter
from loadtest.runner import (
    EXIT_INVALID_RUN,
    EXIT_PASS,
    EXIT_SAFETY_ABORT,
    EXIT_SLO_FAIL,
    _SignalBridge,
    run_batch,
    run_serve,
)
from loadtest.stats import LogHistogram, OutcomeCounts, StatsAccumulator, classify_http_status

REPO_ROOT = Path(__file__).resolve().parents[2]
LOADTEST_DIR = REPO_ROOT / "loadtest"


class _ThreadedMockServer(socketserver.ThreadingMixIn, http.server.HTTPServer):
    daemon_threads = True
    allow_reuse_address = True


def _start_mock_server(handler_cls: type[http.server.BaseHTTPRequestHandler]) -> tuple[_ThreadedMockServer, int]:
    server = _ThreadedMockServer(("127.0.0.1", 0), handler_cls)
    port = int(server.server_address[1])
    thread = threading.Thread(target=server.serve_forever, kwargs={"poll_interval": 0.05}, daemon=True)
    thread.start()
    return server, port


def _make_profile(port: int, **overrides: object) -> TargetProfile:
    defaults: dict[str, object] = {
        "name": "mock-target",
        "base_url": f"http://127.0.0.1:{port}",
        "env_class": "local",
        "allowed_hosts": ("127.0.0.1", "localhost", "blog.example.com"),
        "allowed_cidrs": ("127.0.0.0/8", "::1/128"),
        "health_path": "/healthz",
        "routes": (RouteSpec(path="/"),),
        "request_timeout_sec": 2.0,
        "max_response_bytes": 65536,
        "max_tx_rx_bytes": 10485760,
        "max_window_tx_rx_bytes": 10485760,
        "max_duration_sec": 30.0,
        "drain_timeout_sec": 1.0,
        "max_inflight": 32,
        "max_rps": 500.0,
    }
    defaults.update(overrides)
    return TargetProfile(**defaults)


class TestConfigAndFallback(unittest.TestCase):
    def test_yaml_fallback_matches_pyyaml_for_all_shipped_configs(self) -> None:
        import yaml

        yaml_files = sorted(
            list((LOADTEST_DIR / "profiles").glob("*.yaml"))
            + list((LOADTEST_DIR / "scenarios").glob("*.yaml"))
        )
        self.assertGreaterEqual(len(yaml_files), 7)

        real_import = builtins.__import__

        def _block_yaml(name: str, *args: object, **kwargs: object) -> object:
            if name == "yaml" or name.startswith("yaml."):
                raise ImportError("yaml blocked for fallback test")
            return real_import(name, *args, **kwargs)

        for path in yaml_files:
            expected = yaml.safe_load(path.read_text(encoding="utf-8"))
            parsed_subset = _parse_yaml_subset(path.read_text(encoding="utf-8"))
            self.assertEqual(parsed_subset, expected, f"Fallback mismatch on {path}")
            with mock.patch.object(builtins, "__import__", side_effect=_block_yaml):
                loaded_without_pyyaml = load_structured_file(path)
            self.assertEqual(loaded_without_pyyaml, expected, f"Loader fallback mismatch on {path}")

    def test_json_config_loading_and_rejections(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            p_path = Path(td) / "profile.json"
            p_path.write_text(
                json.dumps(
                    {
                        "name": "json-test",
                        "base_url": "http://127.0.0.1:8080",
                        "env_class": "local",
                        "allowed_hosts": ["127.0.0.1"],
                        "allowed_cidrs": ["127.0.0.0/8"],
                    }
                ),
                encoding="utf-8",
            )
            prof = load_target_profile(p_path)
            self.assertEqual(prof.name, "json-test")

            cred_path = Path(td) / "cred.json"
            cred_path.write_text(
                json.dumps(
                    {
                        "name": "bad-cred",
                        "base_url": "http://alice:secret@127.0.0.1:8080",
                        "env_class": "local",
                        "allowed_hosts": ["127.0.0.1"],
                        "allowed_cidrs": ["127.0.0.0/8"],
                    }
                ),
                encoding="utf-8",
            )
            with self.assertRaises(ConfigError):
                load_target_profile(cred_path)

            hdr_path = Path(td) / "hdr.json"
            hdr_path.write_text(
                json.dumps(
                    {
                        "name": "bad-hdr",
                        "base_url": "http://127.0.0.1:8080",
                        "env_class": "local",
                        "allowed_hosts": ["127.0.0.1"],
                        "allowed_cidrs": ["127.0.0.0/8"],
                        "headers": {"Authorization": "Bearer supersecret"},
                    }
                ),
                encoding="utf-8",
            )
            with self.assertRaises(ConfigError):
                load_target_profile(hdr_path)

            tls_path = Path(td) / "tls.json"
            tls_path.write_text(
                json.dumps(
                    {
                        "name": "bad-tls",
                        "base_url": "https://127.0.0.1:8443",
                        "env_class": "staging",
                        "allowed_hosts": ["127.0.0.1"],
                        "allowed_cidrs": ["127.0.0.0/8"],
                        "tls_insecure_skip_verify": True,
                    }
                ),
                encoding="utf-8",
            )
            with self.assertRaises(ConfigError):
                load_target_profile(tls_path)

            for bad_num in ("NaN", "Infinity", "-Infinity"):
                nan_json = Path(td) / f"bad_{bad_num}.json"
                nan_json.write_text(
                    '{"name":"bad-num","base_url":"http://127.0.0.1:8080","env_class":"local",'
                    '"allowed_hosts":["127.0.0.1"],"allowed_cidrs":["127.0.0.0/8"],"max_rps":'
                    + bad_num
                    + "}",
                    encoding="utf-8",
                )
                with self.assertRaises(ConfigError):
                    load_target_profile(nan_json)

            nan_yaml = Path(td) / "nan_scenario.yaml"
            nan_yaml.write_text(
                "name: bad-nan\nmode: batch\ntier: L0\nphases:\n"
                "  - name: p1\n    rps: .inf\n    duration_sec: 1.0\n",
                encoding="utf-8",
            )
            with self.assertRaises(ConfigError):
                load_scenario_spec(nan_yaml)

            nan_err_yaml = Path(td) / "nan_err.yaml"
            nan_err_yaml.write_text(
                "name: bad-nan-err\nmode: batch\ntier: L0\nphases:\n"
                "  - name: p1\n    rps: 2.0\n    duration_sec: 1.0\n    max_error_rate: .nan\n",
                encoding="utf-8",
            )
            with self.assertRaises(ConfigError):
                load_scenario_spec(nan_err_yaml)

    def test_connect_host_and_multi_record_dns_allowlist_enforcement(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            bad_connect = Path(td) / "meta.json"
            bad_connect.write_text(
                json.dumps(
                    {
                        "name": "meta-bypass",
                        "base_url": "http://blog.example.com",
                        "env_class": "local",
                        "allowed_hosts": ["blog.example.com"],
                        "allowed_cidrs": ["127.0.0.0/8"],
                        "connect_host": "169.254.169.254",
                    }
                ),
                encoding="utf-8",
            )
            with self.assertRaises(ConfigError):
                load_target_profile(bad_connect)

        prof = TargetProfile(
            name="dns-multi",
            base_url="http://blog.example.com:8080",
            env_class="local",
            allowed_hosts=("blog.example.com",),
            allowed_cidrs=("127.0.0.0/8",),
        )
        fake_records = [
            (socket.AF_INET, socket.SOCK_STREAM, 6, "", ("127.0.0.1", 8080)),
            (socket.AF_INET, socket.SOCK_STREAM, 6, "", ("169.254.169.254", 8080)),
        ]
        with mock.patch("socket.getaddrinfo", return_value=fake_records):
            with self.assertRaises(ConfigError):
                resolve_and_pin_target(prof)

    def test_prod_restricted_gates(self) -> None:
        prod_profile = TargetProfile(
            name="prod-blog",
            base_url="https://blog.example.com",
            env_class="prod-restricted",
            allowed_hosts=("blog.example.com",),
            allowed_cidrs=("10.0.0.0/8",),
            max_rps=10.0,
        )
        l0_knee = load_scenario_spec(LOADTEST_DIR / "scenarios" / "l0-knee-discovery.yaml")
        with self.assertRaises(ConfigError):
            validate_pair(prod_profile, l0_knee)

        l1_spike = load_scenario_spec(LOADTEST_DIR / "scenarios" / "l1-overload-spike.yaml")
        with self.assertRaises(ConfigError):
            validate_pair(prod_profile, l1_spike)

        gentle_l0 = ScenarioSpec(
            name="gentle-smoke",
            mode="batch",
            tier="L0",
            phases=(PhaseSpec(name="smoke", rps=2.0, duration_sec=2.0),),
        )
        validate_pair(prod_profile, gentle_l0)

        fault_l0 = ScenarioSpec(
            name="fault-smoke",
            mode="batch",
            tier="L0",
            phases=(
                PhaseSpec(
                    name="smoke",
                    rps=2.0,
                    duration_sec=2.0,
                    fault=FaultSpec(driver="command", inject_cmd=("true",), revert_cmd=("true",)),
                ),
            ),
        )
        with self.assertRaises(ConfigError):
            validate_pair(prod_profile, fault_l0, allow_fault_commands=True)


class TestStatsAndTaxonomy(unittest.TestCase):
    def test_histogram_percentiles_and_taxonomy(self) -> None:
        h = LogHistogram()
        for ms in [1.0, 2.0, 5.0, 10.0, 50.0, 100.0, 200.0, 500.0, 1000.0, 2000.0]:
            h.record(ms)
        self.assertEqual(h.total, 10)
        self.assertLessEqual(h.percentile(50.0), 50.0)
        self.assertGreaterEqual(h.percentile(99.0), 1000.0)

        self.assertEqual(classify_http_status(200), "ok")
        self.assertEqual(classify_http_status(302), "redirect_3xx")
        self.assertEqual(classify_http_status(429), "shed_429")
        self.assertEqual(classify_http_status(503), "shed_503")
        self.assertEqual(classify_http_status(404), "client_4xx")
        self.assertEqual(classify_http_status(500), "server_5xx")

        counts = OutcomeCounts(ok=80, shed_429=10, shed_503=10)
        self.assertAlmostEqual(counts.error_rate(allow_shedding=True), 0.0)
        self.assertAlmostEqual(counts.error_rate(allow_shedding=False), 0.2)

        counts_with_500 = OutcomeCounts(ok=80, shed_503=10, server_5xx=10)
        self.assertAlmostEqual(counts_with_500.error_rate(allow_shedding=True), 0.1)


class TestEngineAndBatchExecution(unittest.TestCase):
    def test_connect_host_preserves_host_header_and_disables_redirects(self) -> None:
        observed_hosts: list[str] = []

        class _Handler(http.server.BaseHTTPRequestHandler):
            protocol_version = "HTTP/1.1"

            def log_message(self, format: str, *args: object) -> None:
                return None

            def do_GET(self) -> None:
                observed_hosts.append(self.headers.get("Host", ""))
                if self.path == "/healthz":
                    body = b"ok"
                    self.send_response(200)
                    self.send_header("Content-Length", str(len(body)))
                    self.end_headers()
                    self.wfile.write(body)
                    return
                self.send_response(302)
                self.send_header("Location", "http://169.254.169.254/latest/meta-data/")
                self.send_header("Content-Length", "0")
                self.end_headers()

        server, port = _start_mock_server(_Handler)
        try:
            profile = _make_profile(
                port,
                base_url=f"http://blog.example.com:{port}",
                connect_host="127.0.0.1",
                routes=(RouteSpec(path="/redirect"),),
            )
            scenario = ScenarioSpec(
                name="redirect-check",
                mode="batch",
                tier="L0",
                phases=(
                    PhaseSpec(
                        name="check",
                        rps=10.0,
                        duration_sec=0.5,
                        expect_saturation=True,
                    ),
                ),
                eot=load_scenario_spec(LOADTEST_DIR / "scenarios" / "l0-knee-discovery.yaml").eot.__class__(
                    duration_sec=0.0, rps=2.0
                ),
            )
            code, summary = run_batch(profile, scenario)
            self.assertEqual(code, EXIT_PASS)
            self.assertGreater(summary["totals"]["outcomes"]["redirect_3xx"], 0)
            self.assertTrue(all(h == f"blog.example.com:{port}" for h in observed_hosts))
        finally:
            server.shutdown()
            server.server_close()

    def test_keep_alive_truncation_discards_conn_and_reuses_cleanly(self) -> None:
        conn_headers: list[str] = []
        seq = {"n": 0}

        class _Handler(http.server.BaseHTTPRequestHandler):
            protocol_version = "HTTP/1.1"

            def log_message(self, format: str, *args: object) -> None:
                return None

            def do_GET(self) -> None:
                conn_headers.append(self.headers.get("Connection", ""))
                if self.path == "/healthz":
                    self.send_response(200)
                    self.send_header("Content-Length", "2")
                    self.end_headers()
                    self.wfile.write(b"ok")
                    return
                seq["n"] += 1
                body = b"A" * 16384 if seq["n"] == 1 else b"small"
                self.send_response(200)
                self.send_header("Content-Length", str(len(body)))
                self.end_headers()
                try:
                    self.wfile.write(body)
                except OSError:
                    pass

        server, port = _start_mock_server(_Handler)
        try:
            profile = _make_profile(port, max_response_bytes=1024, max_inflight=1)
            scenario = ScenarioSpec(
                name="truncation-check",
                mode="batch",
                tier="L0",
                phases=(
                    PhaseSpec(
                        name="ka",
                        rps=8.0,
                        duration_sec=0.8,
                        connection_mode="keep-alive",
                        max_error_rate=0.0,
                        max_p99_ms=1000.0,
                    ),
                ),
                eot=load_scenario_spec(LOADTEST_DIR / "scenarios" / "l0-knee-discovery.yaml").eot.__class__(
                    duration_sec=0.0, rps=2.0
                ),
            )
            code, summary = run_batch(profile, scenario)
            self.assertEqual(code, EXIT_PASS)
            self.assertGreaterEqual(summary["totals"]["outcomes"]["ok"], 4)
            self.assertEqual(summary["totals"]["outcomes"]["conn_error"], 0)
        finally:
            server.shutdown()
            server.server_close()

    def test_slow_drip_defeated_by_monotonic_deadline(self) -> None:
        class _SlowDripHandler(http.server.BaseHTTPRequestHandler):
            protocol_version = "HTTP/1.1"

            def log_message(self, format: str, *args: object) -> None:
                return None

            def do_GET(self) -> None:
                if self.path == "/healthz":
                    self.send_response(200)
                    self.send_header("Content-Length", "2")
                    self.end_headers()
                    self.wfile.write(b"ok")
                    return
                self.send_response(200)
                self.send_header("Content-Length", "20")
                self.end_headers()
                for _ in range(20):
                    try:
                        self.wfile.write(b"x")
                        self.wfile.flush()
                    except OSError:
                        return
                    time.sleep(0.06)

        server, port = _start_mock_server(_SlowDripHandler)
        try:
            profile = _make_profile(port, request_timeout_sec=0.2, drain_timeout_sec=0.5)
            scenario = ScenarioSpec(
                name="slow-drip",
                mode="batch",
                tier="L0",
                phases=(
                    PhaseSpec(
                        name="drip",
                        rps=4.0,
                        duration_sec=0.6,
                        connection_mode="new-per-request",
                        expect_saturation=False,
                        max_error_rate=0.0,
                    ),
                ),
                eot=load_scenario_spec(LOADTEST_DIR / "scenarios" / "l0-knee-discovery.yaml").eot.__class__(
                    duration_sec=0.0, rps=2.0
                ),
            )
            code, summary = run_batch(profile, scenario)
            self.assertEqual(code, EXIT_SLO_FAIL)
            self.assertGreater(summary["totals"]["outcomes"]["timeout"], 0)
        finally:
            server.shutdown()
            server.server_close()

    def test_shed_503_passes_burst_while_500_fails(self) -> None:
        mode = {"status": 503}

        class _ShedHandler(http.server.BaseHTTPRequestHandler):
            protocol_version = "HTTP/1.1"

            def log_message(self, format: str, *args: object) -> None:
                return None

            def do_GET(self) -> None:
                if self.path == "/healthz":
                    self.send_response(200)
                    self.send_header("Content-Length", "2")
                    self.end_headers()
                    self.wfile.write(b"ok")
                    return
                self.send_response(mode["status"])
                self.send_header("Content-Length", "4")
                self.end_headers()
                self.wfile.write(b"shed")

        server, port = _start_mock_server(_ShedHandler)
        try:
            profile = _make_profile(port)
            scenario = ScenarioSpec(
                name="shed-test",
                mode="batch",
                tier="L1",
                phases=(
                    PhaseSpec(
                        name="burst",
                        rps=10.0,
                        duration_sec=0.5,
                        allow_shedding=True,
                        max_error_rate=0.01,
                        max_p99_ms=1000.0,
                    ),
                ),
                eot=load_scenario_spec(LOADTEST_DIR / "scenarios" / "l0-knee-discovery.yaml").eot.__class__(
                    duration_sec=0.0, rps=2.0
                ),
            )
            code_503, sum_503 = run_batch(profile, scenario)
            self.assertEqual(code_503, EXIT_PASS)
            self.assertGreater(sum_503["totals"]["outcomes"]["shed_503"], 0)

            mode["status"] = 500
            code_500, sum_500 = run_batch(profile, scenario)
            self.assertEqual(code_500, EXIT_SLO_FAIL)
            self.assertGreater(sum_500["totals"]["outcomes"]["server_5xx"], 0)
        finally:
            server.shutdown()
            server.server_close()

    def test_safety_byte_cap_abort_flushes_partial_artifacts_and_redacts(self) -> None:
        class _BigBodyHandler(http.server.BaseHTTPRequestHandler):
            protocol_version = "HTTP/1.1"

            def log_message(self, format: str, *args: object) -> None:
                return None

            def do_GET(self) -> None:
                if self.path == "/healthz":
                    self.send_response(200)
                    self.send_header("Content-Length", "2")
                    self.end_headers()
                    self.wfile.write(b"ok")
                    return
                body = b"Z" * 8192
                self.send_response(200)
                self.send_header("Content-Length", str(len(body)))
                self.end_headers()
                try:
                    self.wfile.write(body)
                except OSError:
                    pass

        server, port = _start_mock_server(_BigBodyHandler)
        try:
            profile = _make_profile(port, max_tx_rx_bytes=4096, drain_timeout_sec=0.5)
            scenario = ScenarioSpec(
                name="byte-abort",
                mode="batch",
                tier="L0",
                phases=(PhaseSpec(name="big", rps=10.0, duration_sec=2.0, expect_saturation=True),),
                eot=load_scenario_spec(LOADTEST_DIR / "scenarios" / "l0-knee-discovery.yaml").eot.__class__(
                    duration_sec=0.0, rps=2.0
                ),
            )
            with tempfile.TemporaryDirectory() as td:
                code, summary = run_batch(profile, scenario, output_dir=td)
                self.assertEqual(code, EXIT_SAFETY_ABORT)
                self.assertIn("max_tx_rx_bytes", summary["abort_reason"])
                self.assertTrue((Path(td) / "summary.json").exists())
                self.assertTrue((Path(td) / "timeline.jsonl").exists())
                self.assertTrue((Path(td) / "report.md").exists())
        finally:
            server.shutdown()
            server.server_close()

    def test_sot_failure_and_dropped_local_return_exit_4(self) -> None:
        class _BadSotHandler(http.server.BaseHTTPRequestHandler):
            def log_message(self, format: str, *args: object) -> None:
                return None

            def do_GET(self) -> None:
                self.send_response(500)
                self.send_header("Content-Length", "0")
                self.end_headers()

        server, port = _start_mock_server(_BadSotHandler)
        try:
            profile = _make_profile(port)
            scenario = ScenarioSpec(
                name="bad-sot",
                mode="batch",
                tier="L0",
                phases=(PhaseSpec(name="p1", rps=5.0, duration_sec=0.5),),
            )
            code, summary = run_batch(profile, scenario)
            self.assertEqual(code, EXIT_INVALID_RUN)
            self.assertEqual(summary["verdict"], "INVALID")
        finally:
            server.shutdown()
            server.server_close()

        class _SlowHandler(http.server.BaseHTTPRequestHandler):
            def log_message(self, format: str, *args: object) -> None:
                return None

            def do_GET(self) -> None:
                if self.path == "/healthz":
                    self.send_response(200)
                    self.send_header("Content-Length", "2")
                    self.end_headers()
                    self.wfile.write(b"ok")
                    return
                time.sleep(0.25)
                self.send_response(200)
                self.send_header("Content-Length", "2")
                self.end_headers()
                self.wfile.write(b"ok")

        s2, p2 = _start_mock_server(_SlowHandler)
        try:
            profile = _make_profile(p2, max_inflight=1, request_timeout_sec=1.0)
            scenario = ScenarioSpec(
                name="drop-check",
                mode="batch",
                tier="L0",
                phases=(PhaseSpec(name="fast", rps=30.0, duration_sec=0.6, expect_saturation=True),),
                eot=load_scenario_spec(LOADTEST_DIR / "scenarios" / "l0-knee-discovery.yaml").eot.__class__(
                    duration_sec=0.0, rps=2.0
                ),
            )
            code, summary = run_batch(profile, scenario)
            self.assertEqual(code, EXIT_INVALID_RUN)
            self.assertGreater(summary["totals"]["outcomes"]["dropped_local"], 0)
        finally:
            s2.shutdown()
            s2.server_close()


class TestCommandFaultDriver(unittest.TestCase):
    def test_fault_driver_ttl_timeout_revert_and_redaction(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            marker = Path(td) / "reverted"
            spec = FaultSpec(
                driver="command",
                inject_cmd=(sys.executable, "-c", "print('Authorization: Bearer topsecret')"),
                revert_cmd=(sys.executable, "-c", f"open({str(marker)!r}, 'w').write('ok')"),
                ttl_sec=0.15,
                command_timeout_sec=2.0,
            )
            drv = CommandFaultDriver(spec, env_class="local", allow_fault_commands=True)
            drv.inject()
            time.sleep(0.3)
            rec = drv.status()
            self.assertTrue(rec.reverted)
            self.assertFalse(rec.unreverted_fault)
            self.assertTrue(marker.exists())
            self.assertNotIn("topsecret", rec.inject_output)
            self.assertIn("[REDACTED]", rec.inject_output)

            marker2 = Path(td) / "reverted2"
            timeout_spec = FaultSpec(
                driver="command",
                inject_cmd=(sys.executable, "-c", "import time; time.sleep(2)"),
                revert_cmd=(sys.executable, "-c", f"open({str(marker2)!r}, 'w').write('ok')"),
                ttl_sec=5.0,
                command_timeout_sec=0.1,
            )
            drv2 = CommandFaultDriver(timeout_spec, env_class="local", allow_fault_commands=True)
            with self.assertRaises(FaultError):
                drv2.inject()
            self.assertTrue(marker2.exists())

            fail_revert_spec = FaultSpec(
                driver="command",
                inject_cmd=(sys.executable, "-c", "print('ok')"),
                revert_cmd=(sys.executable, "-c", "import sys; sys.exit(1)"),
                ttl_sec=5.0,
                command_timeout_sec=2.0,
            )
            drv3 = CommandFaultDriver(fail_revert_spec, env_class="local", allow_fault_commands=True)
            drv3.inject()
            rec3 = drv3.revert()
            self.assertTrue(rec3.unreverted_fault)
            self.assertIn("UNREVERTED_FAULT", rec3.error)

        with self.assertRaises(FaultError):
            CommandFaultDriver(spec, env_class="prod-restricted", allow_fault_commands=True)
        with self.assertRaises(FaultError):
            CommandFaultDriver(spec, env_class="local", allow_fault_commands=False)


class TestContinuousServeAndSideBySide(unittest.TestCase):
    def test_serve_endpoints_concurrency_readyz_and_side_by_side_batch(self) -> None:
        target_state = {"fail": False}

        class _TargetHandler(http.server.BaseHTTPRequestHandler):
            protocol_version = "HTTP/1.1"

            def log_message(self, format: str, *args: object) -> None:
                return None

            def do_GET(self) -> None:
                if self.path == "/healthz":
                    self.send_response(200)
                    self.send_header("Content-Length", "2")
                    self.end_headers()
                    self.wfile.write(b"ok")
                    return
                if target_state["fail"]:
                    self.send_response(503)
                    self.send_header("Content-Length", "4")
                    self.end_headers()
                    self.wfile.write(b"busy")
                    return
                self.send_response(200)
                self.send_header("Content-Length", "2")
                self.end_headers()
                self.wfile.write(b"ok")

        target_srv, target_port = _start_mock_server(_TargetHandler)
        stop_ev = threading.Event()
        ready_ev = threading.Event()
        bound: dict[str, int] = {}
        serve_result: dict[str, int] = {}

        profile = _make_profile(target_port)
        cont_spec = ScenarioSpec(name="cont", mode="continuous", tier="L0", probe_rps=5.0)

        def _on_ready(_host: str, port: int, _srv: http.server.HTTPServer) -> None:
            bound["port"] = port
            ready_ev.set()

        def _run_srv() -> None:
            serve_result["code"] = run_serve(
                profile=profile,
                scenario=cont_spec,
                bind_host="127.0.0.1",
                bind_port=0,
                stop_event=stop_ev,
                ready_callback=_on_ready,
            )

        t = threading.Thread(target=_run_srv, daemon=True)
        t.start()
        try:
            self.assertTrue(ready_ev.wait(timeout=3.0))
            srv_port = bound["port"]

            slow_sock = socket.create_connection(("127.0.0.1", srv_port), timeout=2.0)
            try:
                slow_sock.sendall(b"GET /metrics HTTP/1.1\r\nHost: 127.0.0.1\r\n")
                conn = http.client.HTTPConnection("127.0.0.1", srv_port, timeout=2.0)
                conn.request("GET", "/healthz")
                r_health = conn.getresponse()
                self.assertEqual(r_health.status, 200)
                self.assertEqual(r_health.getheader("Cache-Control"), "no-store")
                r_health.read()
                conn.close()
            finally:
                slow_sock.close()

            target_state["fail"] = True
            batch_spec = ScenarioSpec(
                name="side-spike",
                mode="batch",
                tier="L1",
                phases=(
                    PhaseSpec(
                        name="spike",
                        rps=15.0,
                        duration_sec=1.2,
                        allow_shedding=True,
                        max_error_rate=0.05,
                        max_p99_ms=1000.0,
                    ),
                ),
                eot=load_scenario_spec(LOADTEST_DIR / "scenarios" / "l0-knee-discovery.yaml").eot.__class__(
                    duration_sec=0.0, rps=2.0
                ),
            )
            b_code, _ = run_batch(profile, batch_spec)
            self.assertEqual(b_code, EXIT_PASS)

            conn2 = http.client.HTTPConnection("127.0.0.1", srv_port, timeout=2.0)
            conn2.request("GET", "/readyz")
            r_ready = conn2.getresponse()
            self.assertEqual(r_ready.status, 200)
            r_ready.read()
            conn2.close()

            conn3 = http.client.HTTPConnection("127.0.0.1", srv_port, timeout=2.0)
            conn3.request("GET", "/status")
            r_status = conn3.getresponse()
            self.assertEqual(r_status.status, 200)
            status_data = json.loads(r_status.read().decode("utf-8"))
            conn3.close()
            self.assertGreater(status_data["totals"]["outcomes"]["shed_503"], 0)

            conn4 = http.client.HTTPConnection("127.0.0.1", srv_port, timeout=2.0)
            conn4.request("GET", "/metrics")
            r_metrics = conn4.getresponse()
            self.assertEqual(r_metrics.status, 200)
            metrics_body = r_metrics.read().decode("utf-8")
            conn4.close()
            self.assertIn('outcome="shed_503"', metrics_body)
            self.assertIn("loadtest_request_duration_seconds_bucket", metrics_body)
        finally:
            stop_ev.set()
            t.join(timeout=3.0)
            target_srv.shutdown()
            target_srv.server_close()

        self.assertEqual(serve_result.get("code"), EXIT_PASS)


class TestCliAndRedaction(unittest.TestCase):
    def test_cli_validate_and_redacted_error_output(self) -> None:
        buf_out = io.StringIO()
        buf_err = io.StringIO()
        with mock.patch("sys.stdout", buf_out), mock.patch("sys.stderr", buf_err):
            code = cli_main(
                [
                    "validate",
                    "--profile",
                    str(LOADTEST_DIR / "profiles" / "local-k3s-blog.yaml"),
                    "--spec",
                    str(LOADTEST_DIR / "scenarios" / "l0-knee-discovery.yaml"),
                ]
            )
        self.assertEqual(code, EXIT_PASS)
        self.assertEqual(json.loads(buf_out.getvalue())["status"], "valid")

        buf_err2 = io.StringIO()
        with mock.patch("sys.stderr", buf_err2):
            bad_code = cli_main(
                [
                    "validate",
                    "--profile",
                    str(LOADTEST_DIR / "profiles" / "local-mock-blog.yaml"),
                    "--spec",
                    str(LOADTEST_DIR / "scenarios" / "l0-knee-discovery.yaml"),
                    "--url",
                    "http://admin:mysecretpass@127.0.0.1:8080",
                ]
            )
        self.assertEqual(bad_code, EXIT_INVALID_RUN)
        self.assertNotIn("mysecretpass", buf_err2.getvalue())

        self.assertEqual(
            redact_text("Cookie: sid=abc123; Authorization: Bearer tok_xyz http://u:p@host/"),
            "Cookie: [REDACTED]; Authorization: [REDACTED] http://[REDACTED]@host/",
        )
        nested = redact_value(
            {
                "inject_output": redact_text("Authorization: Bearer topsecret"),
                "url": "http://bob:pw@example.com/path",
                "ok": True,
            }
        )
        parsed_roundtrip = json.loads(json.dumps(nested))
        self.assertEqual(parsed_roundtrip["inject_output"], "Authorization: [REDACTED]")
        self.assertEqual(parsed_roundtrip["url"], "http://[REDACTED]@example.com/path")
        self.assertTrue(parsed_roundtrip["ok"])


class TestDiffReviewRegressions(unittest.TestCase):
    def test_eot_convergence_pass_and_fail(self) -> None:
        state = {"eot_fail": False, "hits": 0}

        class _EotHandler(http.server.BaseHTTPRequestHandler):
            protocol_version = "HTTP/1.1"

            def log_message(self, format: str, *args: object) -> None:
                return None

            def do_GET(self) -> None:
                if self.path == "/healthz":
                    self.send_response(200)
                    self.send_header("Content-Length", "2")
                    self.end_headers()
                    self.wfile.write(b"ok")
                    return
                state["hits"] += 1
                code = 500 if (state["eot_fail"] and state["hits"] > 3) else 200
                body = b"err" if code == 500 else b"ok"
                self.send_response(code)
                self.send_header("Content-Length", str(len(body)))
                self.end_headers()
                self.wfile.write(body)

        srv, port = _start_mock_server(_EotHandler)
        try:
            profile = _make_profile(port)
            scenario = ScenarioSpec(
                name="eot-check",
                mode="batch",
                tier="L4",
                phases=(
                    PhaseSpec(
                        name="burst",
                        rps=6.0,
                        duration_sec=0.5,
                        expect_saturation=True,
                    ),
                ),
                eot=EotSpec(duration_sec=0.6, rps=6.0, max_error_rate=0.0, max_p99_ms=1000.0),
            )
            code_ok, sum_ok = run_batch(profile, scenario)
            self.assertEqual(code_ok, EXIT_PASS)
            self.assertTrue(sum_ok["eot"]["passed"])
            self.assertGreater(sum_ok["eot"]["achieved"], 0)

            state["hits"] = 0
            state["eot_fail"] = True
            code_fail, sum_fail = run_batch(profile, scenario)
            self.assertEqual(code_fail, EXIT_SLO_FAIL)
            self.assertFalse(sum_fail["eot"]["passed"])
        finally:
            srv.shutdown()
            srv.server_close()

    def test_head_keep_alive_single_accept_encoding_and_ipv6_host(self) -> None:
        captured: list[tuple[list[str], str]] = []

        class _HeadHandler(http.server.BaseHTTPRequestHandler):
            protocol_version = "HTTP/1.1"

            def log_message(self, format: str, *args: object) -> None:
                return None

            def do_GET(self) -> None:
                self.send_response(200)
                self.send_header("Content-Length", "2")
                self.end_headers()
                self.wfile.write(b"ok")

            def do_HEAD(self) -> None:
                captured.append((self.headers.get_all("Accept-Encoding") or [], self.headers.get("Host", "")))
                self.send_response(200)
                self.send_header("Content-Length", "1234")
                self.end_headers()

        srv, port = _start_mock_server(_HeadHandler)
        try:
            profile = _make_profile(
                port,
                routes=(RouteSpec(path="/post", method="HEAD"),),
                headers={"Accept-Encoding": "gzip", "host": "evil.example.com", "connection": "close"},
                max_inflight=1,
            )
            scenario = ScenarioSpec(
                name="head-ka",
                mode="batch",
                tier="L0",
                phases=(
                    PhaseSpec(
                        name="head",
                        rps=10.0,
                        duration_sec=0.6,
                        connection_mode="keep-alive",
                        max_error_rate=0.0,
                        max_p99_ms=1000.0,
                    ),
                ),
                eot=EotSpec(duration_sec=0.0, rps=2.0),
            )
            code, summary = run_batch(profile, scenario)
            self.assertEqual(code, EXIT_PASS)
            self.assertGreaterEqual(summary["totals"]["outcomes"]["ok"], 4)
            self.assertEqual(summary["totals"]["outcomes"]["conn_error"], 0)
            self.assertTrue(captured)
            for ae_list, host_val in captured:
                self.assertEqual(ae_list, ["gzip"])
                self.assertEqual(host_val, f"127.0.0.1:{port}")
        finally:
            srv.shutdown()
            srv.server_close()

        v6_profile = TargetProfile(
            name="v6-host",
            base_url="http://[::1]:8080",
            env_class="local",
            allowed_hosts=("::1",),
            allowed_cidrs=("::1/128",),
        )
        eng = HttpLoadEngine(v6_profile, ("::1",), StatsAccumulator())
        self.assertEqual(eng._host_header, "[::1]:8080")
        eng.close()

    def test_hung_target_zero_achieved_fails_slo_and_sot_stop_returns_exit_3(self) -> None:
        release = threading.Event()

        class _HangHandler(http.server.BaseHTTPRequestHandler):
            protocol_version = "HTTP/1.1"

            def log_message(self, format: str, *args: object) -> None:
                return None

            def do_GET(self) -> None:
                if self.path == "/healthz":
                    self.send_response(200)
                    self.send_header("Content-Length", "2")
                    self.end_headers()
                    self.wfile.write(b"ok")
                    return
                release.wait(timeout=3.0)

        srv, port = _start_mock_server(_HangHandler)
        try:
            profile = _make_profile(port, request_timeout_sec=5.0, drain_timeout_sec=0.15)
            scenario = ScenarioSpec(
                name="hang-check",
                mode="batch",
                tier="L0",
                phases=(
                    PhaseSpec(
                        name="hang",
                        rps=5.0,
                        duration_sec=0.3,
                        expect_saturation=False,
                        max_error_rate=0.0,
                        max_p99_ms=1000.0,
                    ),
                ),
                eot=EotSpec(duration_sec=0.0, rps=2.0),
            )
            code, summary = run_batch(profile, scenario)
            self.assertEqual(code, EXIT_SLO_FAIL)
            self.assertFalse(summary["phases"][0]["passed"])

            pre_stopped = threading.Event()
            pre_stopped.set()
            abort_code, abort_sum = run_batch(profile, scenario, stop_event=pre_stopped)
            self.assertEqual(abort_code, EXIT_SAFETY_ABORT)
            self.assertEqual(abort_sum["verdict"], "ABORTED")
        finally:
            release.set()
            srv.shutdown()
            srv.server_close()

    def test_batch_fault_integration_valid_json_and_concurrent_revert_serialization(self) -> None:
        class _OkHandler(http.server.BaseHTTPRequestHandler):
            protocol_version = "HTTP/1.1"

            def log_message(self, format: str, *args: object) -> None:
                return None

            def do_GET(self) -> None:
                self.send_response(200)
                self.send_header("Content-Length", "2")
                self.end_headers()
                self.wfile.write(b"ok")

        class _LeakyTelemetry(NoopTelemetryAdapter):
            def sample(self) -> dict[str, object]:
                return {"note": "Authorization: Bearer leak999 http://u:p@host/"}

        srv, port = _start_mock_server(_OkHandler)
        try:
            with tempfile.TemporaryDirectory() as td:
                marker = Path(td) / "once.flag"
                marker.write_text("armed", encoding="utf-8")
                non_idempotent_revert = (
                    sys.executable,
                    "-c",
                    f"import os, time; time.sleep(0.08); os.remove({str(marker)!r})",
                )
                fault = FaultSpec(
                    driver="command",
                    inject_cmd=(sys.executable, "-c", "print('Authorization: Bearer topsecret')"),
                    revert_cmd=non_idempotent_revert,
                    ttl_sec=0.1,
                    command_timeout_sec=2.0,
                )
                drv = CommandFaultDriver(fault, env_class="local", allow_fault_commands=True)
                drv.inject()
                results: list[bool] = []
                threads = [
                    threading.Thread(target=lambda: results.append(drv.revert().unreverted_fault))
                    for _ in range(4)
                ]
                for th in threads:
                    th.start()
                for th in threads:
                    th.join(timeout=3.0)
                self.assertEqual(results, [False, False, False, False])
                self.assertFalse(marker.exists())

                marker2 = Path(td) / "batch.flag"
                marker2.write_text("armed", encoding="utf-8")
                batch_fault = FaultSpec(
                    driver="command",
                    inject_cmd=(sys.executable, "-c", "print('Authorization: Bearer faulttok123')"),
                    revert_cmd=(sys.executable, "-c", f"import os; os.remove({str(marker2)!r})"),
                    ttl_sec=5.0,
                    command_timeout_sec=2.0,
                )
                profile = _make_profile(port)
                scenario = ScenarioSpec(
                    name="batch-fault",
                    mode="batch",
                    tier="L2",
                    phases=(
                        PhaseSpec(
                            name="fault-phase",
                            rps=8.0,
                            duration_sec=0.4,
                            fault=batch_fault,
                            max_error_rate=0.0,
                            max_p99_ms=1000.0,
                        ),
                    ),
                    eot=EotSpec(duration_sec=0.3, rps=5.0, max_error_rate=0.0, max_p99_ms=1000.0),
                )
                out_dir = Path(td) / "out"
                code, summary = run_batch(
                    profile,
                    scenario,
                    output_dir=out_dir,
                    allow_fault_commands=True,
                    telemetry=_LeakyTelemetry(),
                )
                self.assertEqual(code, EXIT_PASS)
                self.assertFalse(summary["unreverted_fault"])
                summary_raw = (out_dir / "summary.json").read_text(encoding="utf-8")
                parsed_sum = json.loads(summary_raw)
                self.assertNotIn("faulttok123", summary_raw)
                self.assertEqual(parsed_sum["phases"][0]["fault"]["inject_output"].strip(), "Authorization: [REDACTED]")
                timeline_raw = (out_dir / "timeline.jsonl").read_text(encoding="utf-8")
                self.assertNotIn("leak999", timeline_raw)
                for line in timeline_raw.strip().splitlines():
                    json.loads(line)
                report_raw = (out_dir / "report.md").read_text(encoding="utf-8")
                self.assertNotIn("faulttok123", report_raw)
        finally:
            srv.shutdown()
            srv.server_close()

    def test_serve_status_redaction_readyz_503_rolling_cap_and_worker_cleanup(self) -> None:
        hold_drain = {"slow": False}
        in_slow = threading.Event()
        release_slow = threading.Event()

        class _PayloadHandler(http.server.BaseHTTPRequestHandler):
            protocol_version = "HTTP/1.1"

            def log_message(self, format: str, *args: object) -> None:
                return None

            def do_GET(self) -> None:
                if hold_drain["slow"]:
                    in_slow.set()
                    release_slow.wait(timeout=2.0)
                body = b"X" * 2048
                self.send_response(200)
                self.send_header("Content-Length", str(len(body)))
                self.end_headers()
                try:
                    self.wfile.write(body)
                except OSError:
                    pass

        class _SecretTel(NoopTelemetryAdapter):
            def sample(self) -> dict[str, object]:
                return {"info": "Cookie: sess=secret777"}

        srv, port = _start_mock_server(_PayloadHandler)
        stop_ev = threading.Event()
        ready_ev = threading.Event()
        bound: dict[str, int] = {}
        serve_res: dict[str, int] = {}

        profile = _make_profile(port, max_window_tx_rx_bytes=1024, drain_timeout_sec=0.5)
        cont_spec = ScenarioSpec(name="cap-test", mode="continuous", tier="L0", probe_rps=10.0)

        def _on_ready(_h: str, p: int, _s: http.server.HTTPServer) -> None:
            bound["port"] = p
            ready_ev.set()

        t = threading.Thread(
            target=lambda: serve_res.__setitem__(
                "code",
                run_serve(
                    profile=profile,
                    scenario=cont_spec,
                    bind_host="127.0.0.1",
                    bind_port=0,
                    telemetry=_SecretTel(),
                    stop_event=stop_ev,
                    ready_callback=_on_ready,
                ),
            ),
            daemon=True,
        )
        t.start()
        try:
            self.assertTrue(ready_ev.wait(timeout=3.0))
            srv_port = bound["port"]
            time.sleep(1.2)
            c = http.client.HTTPConnection("127.0.0.1", srv_port, timeout=2.0)
            c.request("GET", "/status")
            r = c.getresponse()
            raw_status = r.read().decode("utf-8")
            c.close()
            self.assertNotIn("secret777", raw_status)
            parsed_status = json.loads(raw_status)
            self.assertGreater(parsed_status["cap_throttled"], 0)
        finally:
            stop_ev.set()
            t.join(timeout=3.0)
        self.assertEqual(serve_res.get("code"), EXIT_PASS)

        hold_drain["slow"] = True
        stop_ev2 = threading.Event()
        ready_ev2 = threading.Event()
        bound2: dict[str, int] = {}
        serve_res2: dict[str, int] = {}
        drain_profile = _make_profile(port, max_window_tx_rx_bytes=1048576, drain_timeout_sec=1.0, request_timeout_sec=2.0)
        t2 = threading.Thread(
            target=lambda: serve_res2.__setitem__(
                "code",
                run_serve(
                    profile=drain_profile,
                    scenario=ScenarioSpec(name="drain-test", mode="continuous", tier="L0", probe_rps=5.0),
                    bind_host="127.0.0.1",
                    bind_port=0,
                    stop_event=stop_ev2,
                    ready_callback=lambda _h, p, _s: (bound2.__setitem__("port", p), ready_ev2.set()),
                ),
            ),
            daemon=True,
        )
        t2.start()
        try:
            self.assertTrue(ready_ev2.wait(timeout=3.0))
            self.assertTrue(in_slow.wait(timeout=2.0))
            stop_ev2.set()
            c2 = http.client.HTTPConnection("127.0.0.1", bound2["port"], timeout=2.0)
            c2.request("GET", "/readyz")
            r2 = c2.getresponse()
            r2.read()
            c2.close()
            self.assertEqual(r2.status, 503)
        finally:
            release_slow.set()
            stop_ev2.set()
            t2.join(timeout=3.0)
            srv.shutdown()
            srv.server_close()
        self.assertEqual(serve_res2.get("code"), EXIT_PASS)

        eng = HttpLoadEngine(_make_profile(port, max_inflight=4), ("127.0.0.1",), StatsAccumulator())
        eng._ensure_workers(4)
        spawned = list(eng._workers)
        self.assertEqual(len(spawned), 4)
        eng.close()
        self.assertEqual(len(eng._workers), 0)
        self.assertTrue(all(not w.is_alive() for w in spawned))

        ev = threading.Event()
        seen: list[int] = []
        bridge = _SignalBridge(ev, lambda s: seen.append(s))
        bridge.install()
        bridge.restore()
        self.assertEqual(seen, [])

    def test_mid_run_stop_exits_3_and_abandoned_counted_in_totals_offered(self) -> None:
        release = threading.Event()

        class _SlowOkHandler(http.server.BaseHTTPRequestHandler):
            protocol_version = "HTTP/1.1"

            def log_message(self, format: str, *args: object) -> None:
                return None

            def do_GET(self) -> None:
                if self.path == "/healthz":
                    self.send_response(200)
                    self.send_header("Content-Length", "2")
                    self.end_headers()
                    self.wfile.write(b"ok")
                    return
                release.wait(timeout=2.0)
                self.send_response(200)
                self.send_header("Content-Length", "2")
                self.end_headers()
                try:
                    self.wfile.write(b"ok")
                except OSError:
                    pass

        srv, port = _start_mock_server(_SlowOkHandler)
        try:
            stop_ev = threading.Event()
            profile = _make_profile(port, request_timeout_sec=3.0, drain_timeout_sec=0.15)
            scenario = ScenarioSpec(
                name="mid-stop",
                mode="batch",
                tier="L0",
                phases=(
                    PhaseSpec(name="p1", rps=10.0, duration_sec=2.0, expect_saturation=True),
                    PhaseSpec(name="p2", rps=10.0, duration_sec=2.0, expect_saturation=True),
                ),
                eot=EotSpec(duration_sec=1.0, rps=5.0),
            )
            timer = threading.Timer(0.25, stop_ev.set)
            timer.daemon = True
            timer.start()
            code, summary = run_batch(profile, scenario, stop_event=stop_ev)
            self.assertEqual(code, EXIT_SAFETY_ABORT)
            self.assertEqual(summary["verdict"], "ABORTED")
            self.assertGreater(summary["totals"]["offered"], 0)
            self.assertGreaterEqual(summary["totals"]["offered"], summary["totals"]["achieved"])
        finally:
            release.set()
            srv.shutdown()
            srv.server_close()

    def test_truncated_content_length_eof_is_conn_error_and_not_reused(self) -> None:
        sock_srv = socket.socket(socket.AF_INET, socket.SOCK_STREAM)
        sock_srv.setsockopt(socket.SOL_SOCKET, socket.SO_REUSEADDR, 1)
        sock_srv.bind(("127.0.0.1", 0))
        sock_srv.listen(8)
        port = int(sock_srv.getsockname()[1])
        stop_srv = threading.Event()
        req_count = {"n": 0}

        def _serve_raw() -> None:
            sock_srv.settimeout(0.2)
            while not stop_srv.is_set():
                try:
                    conn, _ = sock_srv.accept()
                except socket.timeout:
                    continue
                except OSError:
                    return
                with conn:
                    conn.settimeout(1.0)
                    try:
                        data = conn.recv(4096)
                    except OSError:
                        continue
                    if b"GET /healthz" in data:
                        conn.sendall(b"HTTP/1.1 200 OK\r\nContent-Length: 2\r\nConnection: close\r\n\r\nok")
                        continue
                    req_count["n"] += 1
                    if req_count["n"] == 1:
                        conn.sendall(b"HTTP/1.1 200 OK\r\nContent-Length: 1000\r\n\r\nhello")
                    else:
                        conn.sendall(b"HTTP/1.1 200 OK\r\nContent-Length: 2\r\nConnection: close\r\n\r\nok")

        th = threading.Thread(target=_serve_raw, daemon=True)
        th.start()
        try:
            profile = _make_profile(port, max_inflight=1)
            scenario = ScenarioSpec(
                name="eof-trunc",
                mode="batch",
                tier="L0",
                phases=(
                    PhaseSpec(
                        name="eof",
                        rps=6.0,
                        duration_sec=0.5,
                        connection_mode="keep-alive",
                        expect_saturation=False,
                        max_error_rate=0.0,
                        max_p99_ms=1000.0,
                    ),
                ),
                eot=EotSpec(duration_sec=0.0, rps=2.0),
            )
            code, summary = run_batch(profile, scenario)
            self.assertEqual(code, EXIT_SLO_FAIL)
            self.assertGreaterEqual(summary["totals"]["outcomes"]["conn_error"], 1)
            self.assertGreaterEqual(summary["totals"]["outcomes"]["ok"], 1)
        finally:
            stop_srv.set()
            sock_srv.close()
            th.join(timeout=2.0)

    def test_malformed_yaml_bad_cli_flags_and_post_abort_worker_skip(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            bad_yaml = Path(td) / "bad.yaml"
            bad_yaml.write_text("name: [unclosed\nAuthorization: Bearer rawtok\n", encoding="utf-8")
            buf_err = io.StringIO()
            with mock.patch("sys.stderr", buf_err):
                code_yaml = cli_main(
                    [
                        "validate",
                        "--profile",
                        str(bad_yaml),
                        "--spec",
                        str(LOADTEST_DIR / "scenarios" / "l0-knee-discovery.yaml"),
                    ]
                )
            self.assertEqual(code_yaml, EXIT_INVALID_RUN)
            self.assertNotIn("rawtok", buf_err.getvalue())

        buf_err2 = io.StringIO()
        with mock.patch("sys.stderr", buf_err2):
            code_flag = cli_main(["run", "--nonexistent-flag"])
        self.assertEqual(code_flag, EXIT_INVALID_RUN)

        buf_out = io.StringIO()
        with mock.patch("sys.stdout", buf_out):
            code_help = cli_main(["--help"])
        self.assertEqual(code_help, EXIT_PASS)

        buf_err3 = io.StringIO()
        with mock.patch.dict("os.environ", {"LOADTEST_BIND_PORT": "notaport"}), mock.patch("sys.stderr", buf_err3):
            code_port = cli_main(
                [
                    "serve",
                    "--profile",
                    str(LOADTEST_DIR / "profiles" / "local-mock-blog.yaml"),
                    "--spec",
                    str(LOADTEST_DIR / "scenarios" / "continuous-canary.yaml"),
                ]
            )
        self.assertEqual(code_port, EXIT_INVALID_RUN)

        dialed = {"count": 0}
        stop_ev = threading.Event()
        stop_ev.set()
        eng = HttpLoadEngine(_make_profile(9, max_inflight=2), ("127.0.0.1",), StatsAccumulator(), stop_event=stop_ev)
        with mock.patch.object(eng, "_execute_single_http", side_effect=lambda *a, **kw: dialed.__setitem__("count", dialed["count"] + 1)):
            eng._ensure_workers(2)
            eng._dispatch_one("keep-alive", time.monotonic(), None, None, None, None)
            self.assertTrue(eng.drain_inflight(1.0))
        eng.close()
        self.assertEqual(dialed["count"], 0)

    def test_oserror_boundaries_and_broken_pipe_propagation(self) -> None:
        sock = socket.socket(socket.AF_INET, socket.SOCK_STREAM)
        sock.bind(("127.0.0.1", 0))
        sock.listen(1)
        occupied_port = int(sock.getsockname()[1])
        try:
            buf_err = io.StringIO()
            with mock.patch("sys.stderr", buf_err):
                serve_code = cli_main(
                    [
                        "serve",
                        "--profile",
                        str(LOADTEST_DIR / "profiles" / "local-mock-blog.yaml"),
                        "--spec",
                        str(LOADTEST_DIR / "scenarios" / "continuous-canary.yaml"),
                        "--bind-host",
                        "127.0.0.1",
                        "--bind-port",
                        str(occupied_port),
                        "--quiet",
                    ]
                )
            self.assertEqual(serve_code, EXIT_INVALID_RUN)
            self.assertIn("error: bind failed", buf_err.getvalue())
        finally:
            sock.close()

        class _OkHandler(http.server.BaseHTTPRequestHandler):
            protocol_version = "HTTP/1.1"

            def log_message(self, format: str, *args: object) -> None:
                return None

            def do_GET(self) -> None:
                self.send_response(200)
                self.send_header("Content-Length", "2")
                self.end_headers()
                self.wfile.write(b"ok")

        srv, port = _start_mock_server(_OkHandler)
        try:
            with tempfile.TemporaryDirectory() as td:
                spec_path = Path(td) / "quick.json"
                spec_path.write_text(
                    json.dumps(
                        {
                            "name": "quick-batch",
                            "mode": "batch",
                            "tier": "L0",
                            "phases": [
                                {
                                    "name": "p1",
                                    "rps": 10.0,
                                    "duration_sec": 0.3,
                                    "max_error_rate": 0.0,
                                    "max_p99_ms": 1000.0,
                                }
                            ],
                            "eot": {"duration_sec": 0.0, "rps": 2.0},
                        }
                    ),
                    encoding="utf-8",
                )
                blocker = Path(td) / "not-a-dir"
                blocker.write_text("file", encoding="utf-8")
                bad_out = blocker / "Bearer secretpath999" / "artifacts"

                buf_out = io.StringIO()
                buf_err2 = io.StringIO()
                with mock.patch("sys.stdout", buf_out), mock.patch("sys.stderr", buf_err2):
                    run_code = cli_main(
                        [
                            "run",
                            "--profile",
                            str(LOADTEST_DIR / "profiles" / "local-mock-blog.yaml"),
                            "--spec",
                            str(spec_path),
                            "--url",
                            f"http://127.0.0.1:{port}",
                            "--output-dir",
                            str(bad_out),
                            "--quiet",
                        ]
                    )
                self.assertEqual(run_code, EXIT_INVALID_RUN)
                err_text = buf_err2.getvalue()
                out_text = buf_out.getvalue()
                self.assertIn("error: cannot write artifacts", err_text)
                self.assertNotIn("secretpath999", err_text)
                self.assertNotIn("secretpath999", out_text)
                summary_json = json.loads(out_text)
                self.assertEqual(summary_json["verdict"], "INVALID")
                self.assertEqual(summary_json["exit_code"], EXIT_INVALID_RUN)
                self.assertGreater(summary_json["totals"]["achieved"], 0)
                self.assertTrue(
                    any(item.startswith("cannot write artifacts") for item in summary_json["failures"])
                )

                profile = _make_profile(port)
                scenario = ScenarioSpec(
                    name="abort-out-err",
                    mode="batch",
                    tier="L0",
                    phases=(PhaseSpec(name="p1", rps=5.0, duration_sec=0.3),),
                    eot=EotSpec(duration_sec=0.0, rps=2.0),
                )
                pre_stopped = threading.Event()
                pre_stopped.set()
                abort_code, abort_sum = run_batch(
                    profile,
                    scenario,
                    output_dir=blocker / "aborted-out",
                    stop_event=pre_stopped,
                )
                self.assertEqual(abort_code, EXIT_SAFETY_ABORT)
                self.assertEqual(abort_sum["verdict"], "ABORTED")
                self.assertEqual(abort_sum["exit_code"], EXIT_SAFETY_ABORT)
                self.assertTrue(
                    any(item.startswith("cannot write artifacts") for item in abort_sum["failures"])
                )

                buf_err3 = io.StringIO()
                with mock.patch("sys.stderr", buf_err3):
                    dir_code = cli_main(
                        [
                            "validate",
                            "--profile",
                            td,
                            "--spec",
                            str(LOADTEST_DIR / "scenarios" / "l0-knee-discovery.yaml"),
                        ]
                    )
                self.assertEqual(dir_code, EXIT_INVALID_RUN)
                self.assertIn("error:", buf_err3.getvalue())
        finally:
            srv.shutdown()
            srv.server_close()

        class _BrokenStdout:
            def write(self, _text: str) -> int:
                raise BrokenPipeError("broken pipe")

            def flush(self) -> None:
                return None

        with mock.patch("sys.stdout", _BrokenStdout()):
            with self.assertRaises(BrokenPipeError):
                cli_main(
                    [
                        "validate",
                        "--profile",
                        str(LOADTEST_DIR / "profiles" / "local-k3s-blog.yaml"),
                        "--spec",
                        str(LOADTEST_DIR / "scenarios" / "l0-knee-discovery.yaml"),
                    ]
                )


if __name__ == "__main__":
    unittest.main()
