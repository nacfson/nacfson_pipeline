from __future__ import annotations

import datetime as dt
import http.server
import json
import os
import signal
import socketserver
import threading
from pathlib import Path
from typing import Any, Callable

from loadtest.config import (
    ConfigError,
    PhaseSpec,
    ScenarioSpec,
    TargetProfile,
    redact_headers,
    redact_text,
    redact_value,
    resolve_and_pin_target,
    validate_pair,
)
from loadtest.engine import HttpLoadEngine, PhaseResult
from loadtest.interfaces import (
    AuthProvider,
    NoneAuthProvider,
    NoopTelemetryAdapter,
    TelemetryAdapter,
    build_fault_driver,
)
from loadtest.stats import OutcomeCounts, StatsAccumulator, WindowSnapshot

EXIT_PASS = 0
EXIT_SLO_FAIL = 2
EXIT_SAFETY_ABORT = 3
EXIT_INVALID_RUN = 4
MAX_DROPPED_LOCAL_RATIO = 0.001


class _SignalBridge:
    def __init__(self, stop_event: threading.Event, on_signal: Callable[[int], None]) -> None:
        self._stop_event = stop_event
        self._on_signal = on_signal
        self._previous: dict[int, Any] = {}
        self._r_fd: int | None = None
        self._w_fd: int | None = None
        self._thread: threading.Thread | None = None
        self._active = False

    def install(self) -> None:
        if threading.current_thread() is not threading.main_thread():
            return
        r_fd, w_fd = os.pipe()
        os.set_blocking(w_fd, False)
        self._r_fd = r_fd
        self._w_fd = w_fd
        self._active = True

        def _watch() -> None:
            while True:
                try:
                    data = os.read(r_fd, 1)
                except OSError:
                    return
                if not data:
                    return
                signum = data[0]
                if signum == 0:
                    return
                self._on_signal(signum)
                self._stop_event.set()

        self._thread = threading.Thread(target=_watch, daemon=True)
        self._thread.start()

        for sig in (signal.SIGINT, signal.SIGTERM):
            self._previous[sig] = signal.getsignal(sig)

            def _handler(signum: int, _frame: Any, _fd: int = w_fd) -> None:
                try:
                    os.write(_fd, bytes([signum & 0xFF]))
                except OSError:
                    pass

            signal.signal(sig, _handler)

    def restore(self) -> None:
        if not self._active:
            return
        self._active = False
        if threading.current_thread() is threading.main_thread():
            for sig, handler in self._previous.items():
                signal.signal(sig, handler)
        if self._w_fd is not None:
            try:
                os.write(self._w_fd, b"\x00")
            except OSError:
                pass
            try:
                os.close(self._w_fd)
            except OSError:
                pass
            self._w_fd = None
        if self._thread is not None:
            self._thread.join(timeout=1.0)
            self._thread = None
        if self._r_fd is not None:
            try:
                os.close(self._r_fd)
            except OSError:
                pass
            self._r_fd = None


def _evaluate_phase_slo(res: PhaseResult) -> tuple[bool, list[str]]:
    if res.expect_saturation:
        return True, []
    reasons: list[str] = []
    if res.achieved == 0:
        reasons.append(f"phase '{res.name}' completed 0 requests")
        return False, reasons
    if res.abandoned > 0:
        reasons.append(f"phase '{res.name}' abandoned {res.abandoned} unfinished in-flight requests")
    counts = OutcomeCounts(**res.outcomes)
    err_rate = counts.error_rate(allow_shedding=res.allow_shedding)
    if err_rate > res.max_error_rate:
        reasons.append(
            f"phase '{res.name}' error_rate {err_rate:.4f} > max_error_rate {res.max_error_rate:.4f}"
        )
    p99 = res.latency.get("p99_ms", 0.0)
    if p99 > res.max_p99_ms:
        reasons.append(f"phase '{res.name}' p99_ms {p99:.1f} > max_p99_ms {res.max_p99_ms:.1f}")
    return len(reasons) == 0, reasons


def _estimate_knee_rps(phase_results: list[PhaseResult]) -> float:
    best_rps = 0.0
    for res in phase_results:
        counts = OutcomeCounts(**res.outcomes)
        err_rate = counts.error_rate(allow_shedding=False)
        p99 = res.latency.get("p99_ms", 0.0)
        if err_rate <= 0.01 and p99 <= res.max_p99_ms and res.achieved > 0:
            achieved_rps = res.achieved / max(res.duration_sec, 0.001)
            if achieved_rps > best_rps:
                best_rps = achieved_rps
    return round(best_rps, 2)


def _render_markdown_report(summary: dict[str, Any]) -> str:
    lines = [
        f"# Loadtest Report: {summary['scenario']} -> {summary['target']}",
        "",
        f"- **Verdict:** `{summary['verdict']}` (exit `{summary['exit_code']}`)",
        "",
        f"- **Tier / Env:** `{summary['tier']}` / `{summary['env_class']}`",
        "",
        f"- **Base URL:** `{summary['base_url']}` (pinned IPs: `{', '.join(summary['pinned_ips'])}`)",
        "",
        f"- **Offered / Achieved / Dropped Local:** `{summary['totals']['offered']}` / `{summary['totals']['achieved']}` / `{summary['totals']['outcomes']['dropped_local']}`",
        "",
        f"- **Estimated Safe Knee RPS:** `{summary['estimated_knee_rps']}`",
        "",
        f"- **TX / RX Bytes:** `{summary['totals']['tx_bytes']}` / `{summary['totals']['rx_bytes']}`",
        "",
        f"- **Overall Latency (ms):** p50=`{summary['totals']['latency']['p50_ms']}`, p95=`{summary['totals']['latency']['p95_ms']}`, p99=`{summary['totals']['latency']['p99_ms']}`, p99.9=`{summary['totals']['latency']['p999_ms']}`",
        "",
    ]
    if summary.get("abort_reason"):
        lines.extend([f"- **Abort Reason:** `{summary['abort_reason']}`", ""])
    if summary.get("unreverted_fault"):
        lines.extend(["- **Alert:** `UNREVERTED_FAULT` detected; manual fault cleanup required.", ""])
    if summary.get("failures"):
        lines.append("## Failures")
        lines.append("")
        for item in summary["failures"]:
            lines.append(f"- {item}")
            lines.append("")
    lines.extend(
        [
            "## Phase Breakdown",
            "",
            "| Phase | RPS | Mode | Offered | Achieved | OK | 429 | 503 | 5xx | Timeout | ConnErr | p99 (ms) | Pass |",
            "| :--- | ---: | :--- | ---: | ---: | ---: | ---: | ---: | ---: | ---: | ---: | ---: | :--- |",
        ]
    )
    for ph in summary.get("phases", []):
        o = ph["outcomes"]
        lines.append(
            f"| {ph['name']} | {ph['rps']} | {ph['connection_mode']} | {ph['offered']} | {ph['achieved']} | "
            f"{o['ok']} | {o['shed_429']} | {o['shed_503']} | {o['server_5xx']} | {o['timeout']} | "
            f"{o['conn_error']} | {ph['latency']['p99_ms']} | {'PASS' if ph['passed'] else 'FAIL'} |"
        )
    lines.append("")
    return "\n".join(lines)


def _write_batch_artifacts(
    output_dir: str | Path,
    summary: dict[str, Any],
    windows: list[dict[str, Any]],
) -> None:
    out_path = Path(output_dir)
    out_path.mkdir(parents=True, exist_ok=True)
    safe_summary = redact_value(summary)
    summary_text = json.dumps(safe_summary, indent=2, sort_keys=True)
    (out_path / "summary.json").write_text(summary_text + "\n", encoding="utf-8")
    timeline_lines = [json.dumps(redact_value(w), sort_keys=True) for w in windows]
    (out_path / "timeline.jsonl").write_text(
        ("\n".join(timeline_lines) + "\n") if timeline_lines else "", encoding="utf-8"
    )
    report_md = redact_text(_render_markdown_report(safe_summary))
    (out_path / "report.md").write_text(report_md, encoding="utf-8")


def run_batch(
    profile: TargetProfile,
    scenario: ScenarioSpec,
    output_dir: str | Path | None = None,
    allow_fault_commands: bool = False,
    on_window: Callable[[WindowSnapshot], None] | None = None,
    telemetry: TelemetryAdapter | None = None,
    auth: AuthProvider | None = None,
    stop_event: threading.Event | None = None,
) -> tuple[int, dict[str, Any]]:
    if scenario.mode != "batch":
        raise ConfigError(f"run requires a batch scenario, got mode='{scenario.mode}'")
    validate_pair(profile, scenario, allow_fault_commands=allow_fault_commands)
    pinned_ips = resolve_and_pin_target(profile)

    started_at = dt.datetime.now(dt.timezone.utc).isoformat(timespec="seconds")
    stats = StatsAccumulator()
    local_stop = stop_event or threading.Event()
    engine = HttpLoadEngine(
        profile=profile,
        pinned_ips=pinned_ips,
        stats=stats,
        auth=auth or NoneAuthProvider(),
        stop_event=local_stop,
        continuous_mode=False,
    )
    tel = telemetry or NoopTelemetryAdapter()
    windows: list[dict[str, Any]] = []

    def _window_hook(snap: WindowSnapshot) -> None:
        d = snap.to_dict()
        d["telemetry"] = tel.sample()
        windows.append(d)
        if on_window is not None:
            on_window(snap)

    def _on_sig(signum: int) -> None:
        engine.abort(f"operator signal received ({signum})")

    sig_bridge = _SignalBridge(local_stop, _on_sig)
    sig_bridge.install()
    phase_summaries: list[dict[str, Any]] = []
    phase_results: list[PhaseResult] = []
    failures: list[str] = []
    sot_outcome = "ok"
    sot_status = 0
    sot_latency_ms = 0.0
    eot_summary: dict[str, Any] = {}
    exit_code = EXIT_PASS
    verdict = "PASS"

    try:
        if local_stop.is_set() and engine.abort_reason is None:
            engine.abort("operator stop requested")
        if engine.abort_reason is None:
            sot_outcome, sot_latency_ms, sot_status = engine.probe_once(
                path=profile.health_path,
                timeout_sec=scenario.sot_timeout_sec,
            )
        if engine.abort_reason is not None or local_stop.is_set():
            if engine.abort_reason is None:
                engine.abort("operator stop requested during SoT")
            exit_code = EXIT_SAFETY_ABORT
            verdict = "ABORTED"
        elif sot_outcome != "ok":
            failures.append(
                f"SoT pre-flight failed on {profile.health_path}: outcome={sot_outcome} status={sot_status}"
            )
            exit_code = EXIT_INVALID_RUN
            verdict = "INVALID"
        else:
            for phase in scenario.phases:
                if local_stop.is_set() or engine.abort_reason is not None:
                    break
                fault_driver = build_fault_driver(
                    spec=phase.fault,
                    env_class=profile.env_class,
                    allow_fault_commands=allow_fault_commands,
                )
                res = engine.execute_phase(phase=phase, fault_driver=fault_driver, on_window=_window_hook)
                phase_results.append(res)
                passed, ph_reasons = _evaluate_phase_slo(res)
                failures.extend(ph_reasons)
                phase_summaries.append(
                    {
                        "name": res.name,
                        "rps": res.rps,
                        "duration_sec": res.duration_sec,
                        "connection_mode": res.connection_mode,
                        "expect_saturation": res.expect_saturation,
                        "allow_shedding": res.allow_shedding,
                        "offered": res.offered,
                        "achieved": res.achieved,
                        "abandoned": res.abandoned,
                        "outcomes": res.outcomes,
                        "latency": res.latency,
                        "tx_bytes": res.tx_bytes,
                        "rx_bytes": res.rx_bytes,
                        "fault": res.fault,
                        "passed": passed,
                        "reasons": ph_reasons,
                    }
                )

            if scenario.eot.duration_sec > 0 and not local_stop.is_set() and engine.abort_reason is None:
                eot_phase = PhaseSpec(
                    name="eot-convergence",
                    rps=scenario.eot.rps,
                    duration_sec=scenario.eot.duration_sec,
                    connection_mode="keep-alive",
                    expect_saturation=False,
                    allow_shedding=False,
                    max_error_rate=scenario.eot.max_error_rate,
                    max_p99_ms=scenario.eot.max_p99_ms,
                )
                eot_res = engine.execute_phase(
                    phase=eot_phase,
                    fault_driver=build_fault_driver(eot_phase.fault, profile.env_class, False),
                    on_window=_window_hook,
                )
                eot_passed, eot_reasons = _evaluate_phase_slo(eot_res)
                failures.extend(eot_reasons)
                eot_summary = {
                    "offered": eot_res.offered,
                    "achieved": eot_res.achieved,
                    "abandoned": eot_res.abandoned,
                    "outcomes": eot_res.outcomes,
                    "latency": eot_res.latency,
                    "passed": eot_passed,
                    "reasons": eot_reasons,
                }
                phase_summaries.append(
                    {
                        "name": eot_res.name,
                        "rps": eot_res.rps,
                        "duration_sec": eot_res.duration_sec,
                        "connection_mode": eot_res.connection_mode,
                        "expect_saturation": False,
                        "allow_shedding": False,
                        "offered": eot_res.offered,
                        "achieved": eot_res.achieved,
                        "abandoned": eot_res.abandoned,
                        "outcomes": eot_res.outcomes,
                        "latency": eot_res.latency,
                        "tx_bytes": eot_res.tx_bytes,
                        "rx_bytes": eot_res.rx_bytes,
                        "fault": {},
                        "passed": eot_passed,
                        "reasons": eot_reasons,
                    }
                )

            totals = stats.snapshot_totals()
            dropped_ratio = totals["outcomes"]["dropped_local"] / max(1, totals["offered"])
            if engine.abort_reason is not None or engine.unreverted_fault or local_stop.is_set():
                if engine.abort_reason is None and local_stop.is_set():
                    engine.abort("operator stop requested")
                exit_code = EXIT_SAFETY_ABORT
                verdict = "ABORTED"
            elif dropped_ratio > MAX_DROPPED_LOCAL_RATIO:
                failures.append(
                    f"generator saturated: dropped_local ratio {dropped_ratio:.4f} > {MAX_DROPPED_LOCAL_RATIO}"
                )
                exit_code = EXIT_INVALID_RUN
                verdict = "INVALID"
            elif failures:
                exit_code = EXIT_SLO_FAIL
                verdict = "FAIL"
            else:
                exit_code = EXIT_PASS
                verdict = "PASS"
    finally:
        engine.close()
        sig_bridge.restore()

    totals = stats.snapshot_totals()
    summary: dict[str, Any] = redact_value(
        {
            "started_at": started_at,
            "finished_at": dt.datetime.now(dt.timezone.utc).isoformat(timespec="seconds"),
            "target": profile.name,
            "base_url": profile.base_url,
            "pinned_ips": list(pinned_ips),
            "env_class": profile.env_class,
            "headers": redact_headers(profile.headers),
            "scenario": scenario.name,
            "tier": scenario.tier,
            "verdict": verdict,
            "exit_code": exit_code,
            "abort_reason": engine.abort_reason or "",
            "unreverted_fault": engine.unreverted_fault,
            "sot": {
                "path": profile.health_path,
                "outcome": sot_outcome,
                "status_code": sot_status,
                "latency_ms": round(sot_latency_ms, 3),
            },
            "eot": eot_summary,
            "estimated_knee_rps": _estimate_knee_rps(phase_results),
            "totals": totals,
            "phases": phase_summaries,
            "failures": failures,
        }
    )

    if output_dir is not None:
        try:
            _write_batch_artifacts(output_dir=output_dir, summary=summary, windows=windows)
        except OSError as exc:
            err_msg = redact_text(f"cannot write artifacts to {output_dir}: {exc}")
            summary["failures"].append(err_msg)
            if exit_code != EXIT_SAFETY_ABORT:
                exit_code = EXIT_INVALID_RUN
                summary["verdict"] = "INVALID"
                summary["exit_code"] = exit_code
    return exit_code, summary


class _ThreadedHTTPServer(socketserver.ThreadingMixIn, http.server.HTTPServer):
    daemon_threads = True
    allow_reuse_address = True


def run_serve(
    profile: TargetProfile,
    scenario: ScenarioSpec,
    bind_host: str = "127.0.0.1",
    bind_port: int = 9108,
    on_window: Callable[[WindowSnapshot], None] | None = None,
    telemetry: TelemetryAdapter | None = None,
    auth: AuthProvider | None = None,
    stop_event: threading.Event | None = None,
    ready_callback: Callable[[str, int, http.server.HTTPServer], None] | None = None,
) -> int:
    if scenario.mode != "continuous":
        raise ConfigError(f"serve requires a continuous scenario, got mode='{scenario.mode}'")
    validate_pair(profile, scenario, allow_fault_commands=False)
    pinned_ips = resolve_and_pin_target(profile)

    stats = StatsAccumulator()
    local_stop = stop_event or threading.Event()
    engine = HttpLoadEngine(
        profile=profile,
        pinned_ips=pinned_ips,
        stats=stats,
        auth=auth or NoneAuthProvider(),
        stop_event=local_stop,
        continuous_mode=True,
    )
    tel = telemetry or NoopTelemetryAdapter()

    state_lock = threading.Lock()
    state: dict[str, Any] = {
        "initialized": False,
        "draining": False,
        "status_bytes": b"{}",
    }

    def _build_status_bytes(latest: dict[str, Any] | None) -> bytes:
        payload = redact_value(
            {
                "target": profile.name,
                "base_url": profile.base_url,
                "pinned_ips": list(pinned_ips),
                "env_class": profile.env_class,
                "scenario": scenario.name,
                "probe_rps": scenario.probe_rps,
                "headers": redact_headers(profile.headers),
                "cap_throttled": engine.cap_throttled,
                "totals": stats.snapshot_totals(),
                "latest_window": latest,
                "telemetry": tel.sample(),
            }
        )
        return (json.dumps(payload, sort_keys=True) + "\n").encode("utf-8")

    with state_lock:
        state["status_bytes"] = _build_status_bytes(None)

    class _Handler(http.server.BaseHTTPRequestHandler):
        protocol_version = "HTTP/1.1"

        def setup(self) -> None:
            self.request.settimeout(5.0)
            super().setup()

        def log_message(self, format: str, *args: Any) -> None:
            return None

        def _send_bytes(self, code: int, content_type: str, body: bytes) -> None:
            try:
                self.send_response(code)
                self.send_header("Content-Type", content_type)
                self.send_header("Content-Length", str(len(body)))
                self.send_header("Cache-Control", "no-store")
                self.send_header("Connection", "close")
                self.end_headers()
                self.wfile.write(body)
            except OSError:
                return None

        def do_GET(self) -> None:
            path = self.path.split("?", 1)[0]
            if path == "/healthz":
                self._send_bytes(200, "application/json", b'{"status":"ok"}\n')
                return
            if path == "/readyz":
                with state_lock:
                    ready = bool(state["initialized"]) and not bool(state["draining"]) and not local_stop.is_set()
                if ready:
                    self._send_bytes(200, "application/json", b'{"status":"ready"}\n')
                else:
                    self._send_bytes(503, "application/json", b'{"status":"not_ready"}\n')
                return
            if path == "/status":
                with state_lock:
                    body = state["status_bytes"]
                self._send_bytes(200, "application/json", body)
                return
            if path == "/metrics":
                metrics_text = stats.render_openmetrics(
                    target_name=profile.name,
                    mode="continuous",
                    cap_throttled=engine.cap_throttled,
                )
                self._send_bytes(
                    200,
                    "text/plain; version=0.0.4; charset=utf-8",
                    metrics_text.encode("utf-8"),
                )
                return
            self._send_bytes(404, "application/json", b'{"error":"not_found"}\n')

    try:
        server = _ThreadedHTTPServer((bind_host, bind_port), _Handler)
    except OSError as exc:
        engine.close()
        raise ConfigError(redact_text(f"bind failed on {bind_host}:{bind_port}: {exc}")) from exc
    actual_host, actual_port = server.server_address[0], server.server_address[1]
    server_thread = threading.Thread(target=server.serve_forever, kwargs={"poll_interval": 0.1}, daemon=True)
    server_thread.start()

    def _on_window(snap: WindowSnapshot) -> None:
        raw_bytes = _build_status_bytes(snap.to_dict())
        with state_lock:
            state["status_bytes"] = raw_bytes
        if on_window is not None:
            on_window(snap)

    def _on_init() -> None:
        with state_lock:
            state["initialized"] = True
        if ready_callback is not None:
            ready_callback(str(actual_host), int(actual_port), server)

    def _on_sig(_signum: int) -> None:
        with state_lock:
            state["draining"] = True
        engine.interrupt_active_connections()

    sig_bridge = _SignalBridge(local_stop, _on_sig)
    sig_bridge.install()
    try:
        engine.run_continuous_loop(
            probe_rps=scenario.probe_rps,
            conn_mode=scenario.probe_connection_mode,
            on_window=_on_window,
            on_initialized=_on_init,
        )
    finally:
        with state_lock:
            state["draining"] = True
        engine.close()
        server.shutdown()
        server.server_close()
        server_thread.join(timeout=2.0)
        sig_bridge.restore()
    return EXIT_PASS
