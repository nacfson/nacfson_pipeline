from __future__ import annotations

import datetime as dt
import http.client
import queue
import socket
import ssl
import threading
import time
from dataclasses import dataclass, field
from typing import Any, Callable
from urllib.parse import urlparse

from loadtest.config import PhaseSpec, RouteSpec, TargetProfile, redact_text
from loadtest.interfaces import AuthProvider, FaultDriver, FaultError, FaultRecord, NoneAuthProvider
from loadtest.stats import LogHistogram, OutcomeCounts, StatsAccumulator, WindowSnapshot, classify_http_status

CHUNK_SIZE = 8192


class _PinnedHTTPConnection(http.client.HTTPConnection):
    def __init__(
        self,
        orig_host: str,
        pinned_ip: str,
        port: int,
        timeout: float,
    ) -> None:
        super().__init__(orig_host, port=port, timeout=timeout)
        self._pinned_ip = pinned_ip

    def connect(self) -> None:
        self.sock = socket.create_connection((self._pinned_ip, self.port), self.timeout)


class _PinnedHTTPSConnection(http.client.HTTPSConnection):
    def __init__(
        self,
        orig_host: str,
        pinned_ip: str,
        port: int,
        timeout: float,
        context: ssl.SSLContext,
    ) -> None:
        super().__init__(orig_host, port=port, timeout=timeout, context=context)
        self._pinned_ip = pinned_ip
        self._sni_host = orig_host

    def connect(self) -> None:
        raw_sock = socket.create_connection((self._pinned_ip, self.port), self.timeout)
        try:
            self.sock = self._context.wrap_socket(raw_sock, server_hostname=self._sni_host)
        except Exception:
            raw_sock.close()
            raise


@dataclass
class PhaseResult:
    name: str
    rps: float
    duration_sec: float
    connection_mode: str
    expect_saturation: bool
    allow_shedding: bool
    max_error_rate: float
    max_p99_ms: float
    outcomes: dict[str, int]
    offered: int
    achieved: int
    abandoned: int
    latency: dict[str, float]
    tx_bytes: int
    rx_bytes: int
    fault: dict[str, Any] = field(default_factory=dict)


class HttpLoadEngine:
    def __init__(
        self,
        profile: TargetProfile,
        pinned_ips: tuple[str, ...],
        stats: StatsAccumulator,
        auth: AuthProvider | None = None,
        stop_event: threading.Event | None = None,
        continuous_mode: bool = False,
    ) -> None:
        self._profile = profile
        self._pinned_ips = pinned_ips
        self._stats = stats
        self._auth = auth or NoneAuthProvider()
        self._stop_event = stop_event or threading.Event()
        self._continuous_mode = continuous_mode

        parsed = urlparse(profile.base_url)
        self._scheme = parsed.scheme
        self._orig_host = parsed.hostname or ""
        self._port = parsed.port or (443 if self._scheme == "https" else 80)
        self._base_path = parsed.path.rstrip("/")
        host_part = f"[{self._orig_host}]" if ":" in self._orig_host else self._orig_host
        if (self._scheme == "http" and self._port == 80) or (self._scheme == "https" and self._port == 443):
            self._host_header = host_part
        else:
            self._host_header = f"{host_part}:{self._port}"

        self._ssl_ctx: ssl.SSLContext | None = None
        if self._scheme == "https":
            ctx = ssl.create_default_context()
            if profile.tls_insecure_skip_verify:
                ctx.check_hostname = False
                ctx.verify_mode = ssl.CERT_NONE
            self._ssl_ctx = ctx

        self._routes = self._expand_weighted_routes(profile.routes)
        self._route_idx = 0
        self._ip_idx = 0
        self._idx_lock = threading.Lock()

        self._pool: queue.LifoQueue[http.client.HTTPConnection] = queue.LifoQueue(
            maxsize=max(1, profile.max_inflight)
        )
        self._active_lock = threading.Lock()
        self._active_conns: set[http.client.HTTPConnection] = set()
        self._abort_lock = threading.Lock()
        self._abort_reason: str | None = None
        self._unreverted_fault = False
        self._cap_throttled = 0

        self._inflight_sem = threading.Semaphore(profile.max_inflight)
        self._inflight_count = 0
        self._inflight_cond = threading.Condition()

        self._work_q: queue.Queue[tuple[Any, ...] | None] = queue.Queue()
        self._workers: list[threading.Thread] = []
        self._worker_lock = threading.Lock()
        self._run_start_mono = time.monotonic()

    @staticmethod
    def _expand_weighted_routes(routes: tuple[RouteSpec, ...]) -> tuple[RouteSpec, ...]:
        expanded: list[RouteSpec] = []
        for r in routes:
            expanded.extend([r] * max(1, r.weight))
        return tuple(expanded)

    def _next_route(self) -> RouteSpec:
        with self._idx_lock:
            r = self._routes[self._route_idx % len(self._routes)]
            self._route_idx += 1
            return r

    def _next_ip(self) -> str:
        with self._idx_lock:
            ip = self._pinned_ips[self._ip_idx % len(self._pinned_ips)]
            self._ip_idx += 1
            return ip

    @property
    def abort_reason(self) -> str | None:
        with self._abort_lock:
            return self._abort_reason

    @property
    def unreverted_fault(self) -> bool:
        with self._abort_lock:
            return self._unreverted_fault

    @property
    def cap_throttled(self) -> int:
        with self._abort_lock:
            return self._cap_throttled

    def mark_unreverted_fault(self) -> None:
        with self._abort_lock:
            self._unreverted_fault = True

    def abort(self, reason: str) -> None:
        with self._abort_lock:
            if self._abort_reason is None:
                self._abort_reason = redact_text(reason)
        self._stop_event.set()
        self.interrupt_active_connections()

    def interrupt_active_connections(self) -> None:
        with self._active_lock:
            conns = list(self._active_conns)
        for conn in conns:
            self._force_close_conn(conn)
        while True:
            try:
                pooled = self._pool.get_nowait()
            except queue.Empty:
                break
            self._force_close_conn(pooled)

    @staticmethod
    def _force_close_conn(conn: http.client.HTTPConnection) -> None:
        sock = getattr(conn, "sock", None)
        if sock is not None:
            try:
                sock.shutdown(socket.SHUT_RDWR)
            except OSError:
                pass
            try:
                sock.close()
            except OSError:
                pass
        try:
            conn.close()
        except Exception:
            pass

    def _new_conn(self, timeout: float) -> http.client.HTTPConnection:
        ip = self._next_ip()
        if self._scheme == "https":
            assert self._ssl_ctx is not None
            return _PinnedHTTPSConnection(
                orig_host=self._orig_host,
                pinned_ip=ip,
                port=self._port,
                timeout=timeout,
                context=self._ssl_ctx,
            )
        return _PinnedHTTPConnection(
            orig_host=self._orig_host,
            pinned_ip=ip,
            port=self._port,
            timeout=timeout,
        )

    def _acquire_conn(self, conn_mode: str, timeout: float) -> http.client.HTTPConnection:
        if conn_mode == "keep-alive":
            while True:
                try:
                    conn = self._pool.get_nowait()
                except queue.Empty:
                    break
                if getattr(conn, "sock", None) is not None:
                    conn.timeout = timeout
                    return conn
                self._force_close_conn(conn)
        return self._new_conn(timeout)

    def _release_conn(self, conn: http.client.HTTPConnection, conn_mode: str, reusable: bool) -> None:
        if not reusable or conn_mode != "keep-alive" or self._stop_event.is_set():
            self._force_close_conn(conn)
            return
        if getattr(conn, "sock", None) is None:
            self._force_close_conn(conn)
            return
        try:
            self._pool.put_nowait(conn)
        except queue.Full:
            self._force_close_conn(conn)

    def _set_remaining_timeout(self, conn: http.client.HTTPConnection, deadline: float) -> float:
        rem = deadline - time.monotonic()
        if rem <= 0:
            raise TimeoutError("request deadline exceeded")
        conn.timeout = rem
        if getattr(conn, "sock", None) is not None:
            conn.sock.settimeout(rem)
        return rem

    def probe_once(self, path: str, timeout_sec: float) -> tuple[str, float, int]:
        route = RouteSpec(path=path, method="GET")
        t0 = time.monotonic()
        outcome, _, status_code = self._execute_single_http(
            route=route,
            conn_mode="new-per-request",
            timeout_sec=timeout_sec,
            record_stats=False,
        )
        return outcome, (time.monotonic() - t0) * 1000.0, status_code

    def _execute_single_http(
        self,
        route: RouteSpec,
        conn_mode: str,
        timeout_sec: float,
        record_stats: bool = True,
        phase_hist: LogHistogram | None = None,
        phase_outcomes: OutcomeCounts | None = None,
        phase_bytes: list[int] | None = None,
        phase_lock: threading.Lock | None = None,
        scheduled_mono: float | None = None,
    ) -> tuple[str, int, int]:
        start_mono = scheduled_mono if scheduled_mono is not None else time.monotonic()
        deadline = time.monotonic() + timeout_sec
        full_path = f"{self._base_path}{route.path}" if self._base_path else route.path
        raw_headers: dict[str, str] = {}
        raw_headers.update(self._profile.headers)
        raw_headers.update(route.headers)
        raw_headers = self._auth.attach_headers(raw_headers)
        headers: dict[str, str] = {
            k: v for k, v in raw_headers.items() if k.strip().lower() not in ("host", "connection")
        }
        headers["Host"] = self._host_header
        headers["Connection"] = "keep-alive" if conn_mode == "keep-alive" else "close"
        has_accept_encoding = any(k.strip().lower() == "accept-encoding" for k in headers)

        tx_est = len(route.method) + len(full_path) + 12 + sum(len(k) + len(v) + 4 for k, v in headers.items())
        if record_stats:
            self._account_bytes(tx_est, 0, phase_bytes, phase_lock)

        conn: http.client.HTTPConnection | None = None
        reusable = False
        outcome = "conn_error"
        status_code = 0
        rx_total = 0

        try:
            if self._stop_event.is_set():
                return "conn_error", 0, 0
            rem = deadline - time.monotonic()
            if rem <= 0:
                raise TimeoutError("request deadline exceeded")
            conn = self._acquire_conn(conn_mode, rem)
            with self._active_lock:
                self._active_conns.add(conn)

            if self._stop_event.is_set():
                return "conn_error", 0, 0
            self._set_remaining_timeout(conn, deadline)
            if conn.sock is None:
                conn.connect()
            if self._stop_event.is_set():
                return "conn_error", 0, 0
            self._set_remaining_timeout(conn, deadline)
            conn.putrequest(route.method, full_path, skip_host=True, skip_accept_encoding=has_accept_encoding)
            for hk, hv in headers.items():
                conn.putheader(hk, hv)
            conn.endheaders()

            self._set_remaining_timeout(conn, deadline)
            resp = conn.getresponse()
            status_code = resp.status
            outcome = classify_http_status(status_code)

            hdr_bytes = sum(len(k) + len(v) + 4 for k, v in resp.getheaders())
            rx_total += hdr_bytes
            if record_stats:
                self._account_bytes(0, hdr_bytes, phase_bytes, phase_lock)

            body_read = 0
            truncated = False
            max_body = self._profile.max_response_bytes
            if route.method == "HEAD":
                resp.read()
                if not resp.isclosed():
                    resp.close()
            else:
                while True:
                    if self._stop_event.is_set():
                        truncated = True
                        break
                    self._set_remaining_timeout(conn, deadline)
                    to_read = min(CHUNK_SIZE, max_body - body_read + 1)
                    chunk = resp.read1(to_read)
                    if not chunk:
                        if not resp.isclosed():
                            resp.read()
                        break
                    chunk_len = len(chunk)
                    rx_total += chunk_len
                    if record_stats:
                        self._account_bytes(0, chunk_len, phase_bytes, phase_lock)
                    body_read += chunk_len
                    if body_read > max_body:
                        truncated = True
                        break

            if route.method != "HEAD" and not truncated and resp.length is not None and resp.length > 0:
                outcome = "conn_error"
                reusable = False
            elif not truncated and not resp.will_close and resp.isclosed() and conn_mode == "keep-alive":
                reusable = True
        except (TimeoutError, socket.timeout):
            outcome = "timeout"
            reusable = False
        except (OSError, http.client.HTTPException, ssl.SSLError):
            outcome = "conn_error"
            reusable = False
        finally:
            if conn is not None:
                with self._active_lock:
                    self._active_conns.discard(conn)
                self._release_conn(conn, conn_mode, reusable)

        latency_ms = max(0.0, (time.monotonic() - start_mono) * 1000.0)
        if record_stats:
            self._stats.record_result(outcome, latency_ms)
            if phase_hist is not None and phase_outcomes is not None and phase_lock is not None:
                with phase_lock:
                    phase_outcomes.increment(outcome)
                    phase_hist.record(latency_ms)
        return outcome, rx_total, status_code

    def _account_bytes(
        self,
        tx_bytes: int,
        rx_bytes: int,
        phase_bytes: list[int] | None,
        phase_lock: threading.Lock | None,
    ) -> None:
        now_m = time.monotonic()
        total_bytes, window_bytes = self._stats.record_bytes(tx_bytes, rx_bytes, now_m)
        if phase_bytes is not None and phase_lock is not None:
            with phase_lock:
                phase_bytes[0] += tx_bytes
                phase_bytes[1] += rx_bytes
        if not self._continuous_mode:
            if total_bytes > self._profile.max_tx_rx_bytes:
                self.abort(
                    f"max_tx_rx_bytes exceeded ({total_bytes} > {self._profile.max_tx_rx_bytes})"
                )
        else:
            if window_bytes > self._profile.max_window_tx_rx_bytes:
                with self._abort_lock:
                    self._cap_throttled += 1

    def _ensure_workers(self, desired: int) -> None:
        cap = min(max(1, desired), self._profile.max_inflight)
        with self._worker_lock:
            while len(self._workers) < cap:
                t = threading.Thread(target=self._worker_loop, daemon=True)
                t.start()
                self._workers.append(t)

    def _worker_loop(self) -> None:
        while True:
            item = self._work_q.get()
            if item is None:
                return
            route, conn_mode, scheduled_mono, phase_hist, phase_outcomes, phase_bytes, phase_lock = item
            try:
                if not self._stop_event.is_set():
                    self._execute_single_http(
                        route=route,
                        conn_mode=conn_mode,
                        timeout_sec=self._profile.request_timeout_sec,
                        record_stats=True,
                        phase_hist=phase_hist,
                        phase_outcomes=phase_outcomes,
                        phase_bytes=phase_bytes,
                        phase_lock=phase_lock,
                        scheduled_mono=scheduled_mono,
                    )
            finally:
                self._stats.dec_inflight()
                with self._inflight_cond:
                    self._inflight_count = max(0, self._inflight_count - 1)
                    if self._inflight_count == 0:
                        self._inflight_cond.notify_all()
                self._inflight_sem.release()

    def _dispatch_one(
        self,
        conn_mode: str,
        scheduled_mono: float,
        phase_hist: LogHistogram | None,
        phase_outcomes: OutcomeCounts | None,
        phase_bytes: list[int] | None,
        phase_lock: threading.Lock | None,
    ) -> bool:
        if self._continuous_mode:
            if self._stats.rolling_60s_bytes(time.monotonic()) >= self._profile.max_window_tx_rx_bytes:
                with self._abort_lock:
                    self._cap_throttled += 1
                return False
        if not self._inflight_sem.acquire(blocking=False):
            self._stats.record_dropped_local()
            if phase_outcomes is not None and phase_lock is not None:
                with phase_lock:
                    phase_outcomes.increment("dropped_local")
            return False
        self._stats.record_offered()
        self._stats.inc_inflight()
        with self._inflight_cond:
            self._inflight_count += 1
        route = self._next_route()
        self._work_q.put(
            (route, conn_mode, scheduled_mono, phase_hist, phase_outcomes, phase_bytes, phase_lock)
        )
        return True

    def drain_inflight(self, timeout_sec: float) -> bool:
        deadline = time.monotonic() + max(0.0, timeout_sec)
        with self._inflight_cond:
            while self._inflight_count > 0:
                rem = deadline - time.monotonic()
                if rem <= 0:
                    return False
                self._inflight_cond.wait(timeout=min(0.05, rem))
        return True

    def execute_phase(
        self,
        phase: PhaseSpec,
        fault_driver: FaultDriver,
        on_window: Callable[[WindowSnapshot], None] | None = None,
    ) -> PhaseResult:
        self._ensure_workers(self._profile.max_inflight)
        phase_hist = LogHistogram()
        phase_outcomes = OutcomeCounts()
        phase_bytes = [0, 0]
        phase_lock = threading.Lock()
        fault_record: FaultRecord | None = None

        if phase.fault.driver != "none" and not self._stop_event.is_set():
            try:
                fault_driver.inject()
            except FaultError as exc:
                fault_record = fault_driver.status()
                if exc.unreverted or fault_record.unreverted_fault:
                    self.mark_unreverted_fault()
                self.abort(str(exc))

        phase_start = time.monotonic()
        phase_end = phase_start + phase.duration_sec
        interval = 1.0 / phase.rps
        next_tick = phase_start + 1.0
        req_idx = 0
        dispatched = 0

        try:
            while not self._stop_event.is_set():
                now = time.monotonic()
                if not self._continuous_mode and (now - self._run_start_mono) > self._profile.max_duration_sec:
                    self.abort(f"max_duration_sec exceeded ({self._profile.max_duration_sec}s)")
                    break
                if now >= next_tick:
                    snap = self._stats.flush_window(
                        ts=dt.datetime.now(dt.timezone.utc).isoformat(timespec="seconds"),
                        phase=phase.name,
                    )
                    if on_window is not None:
                        on_window(snap)
                    next_tick += 1.0
                    continue
                scheduled = phase_start + (req_idx * interval)
                if scheduled >= phase_end:
                    break
                if now < scheduled:
                    sleep_for = min(0.02, scheduled - now, max(0.001, next_tick - now))
                    self._stop_event.wait(timeout=sleep_for)
                    continue
                if self._dispatch_one(
                    conn_mode=phase.connection_mode,
                    scheduled_mono=scheduled,
                    phase_hist=phase_hist,
                    phase_outcomes=phase_outcomes,
                    phase_bytes=phase_bytes,
                    phase_lock=phase_lock,
                ):
                    dispatched += 1
                req_idx += 1

            if self._stop_event.is_set():
                self.interrupt_active_connections()
            drained = self.drain_inflight(self._profile.drain_timeout_sec)
            if not drained:
                self.interrupt_active_connections()
        finally:
            if phase.fault.driver != "none":
                fault_record = fault_driver.revert()
                if fault_record.unreverted_fault:
                    self.mark_unreverted_fault()
                    self.abort(fault_record.error or "UNREVERTED_FAULT: revert_cmd failed")

        final_snap = self._stats.flush_window(
            ts=dt.datetime.now(dt.timezone.utc).isoformat(timespec="seconds"),
            phase=phase.name,
        )
        if on_window is not None and (final_snap.offered > 0 or final_snap.achieved > 0):
            on_window(final_snap)

        fault_dict: dict[str, Any] = {}
        if fault_record is not None:
            fault_dict = {
                "driver": fault_record.driver,
                "injected": fault_record.injected,
                "reverted": fault_record.reverted,
                "unreverted_fault": fault_record.unreverted_fault,
                "inject_output": fault_record.inject_output,
                "revert_output": fault_record.revert_output,
                "error": fault_record.error,
            }

        with phase_lock:
            achieved = phase_outcomes.total_completed
            abandoned = max(0, dispatched - achieved)
            return PhaseResult(
                name=phase.name,
                rps=phase.rps,
                duration_sec=phase.duration_sec,
                connection_mode=phase.connection_mode,
                expect_saturation=phase.expect_saturation,
                allow_shedding=phase.allow_shedding,
                max_error_rate=phase.max_error_rate,
                max_p99_ms=phase.max_p99_ms,
                outcomes=phase_outcomes.to_dict(),
                offered=dispatched + phase_outcomes.dropped_local,
                achieved=achieved,
                abandoned=abandoned,
                latency=phase_hist.summary_dict(),
                tx_bytes=phase_bytes[0],
                rx_bytes=phase_bytes[1],
                fault=fault_dict,
            )

    def run_continuous_loop(
        self,
        probe_rps: float,
        conn_mode: str,
        on_window: Callable[[WindowSnapshot], None] | None = None,
        on_initialized: Callable[[], None] | None = None,
    ) -> None:
        self._ensure_workers(min(self._profile.max_inflight, max(4, int(probe_rps * 2) + 2)))
        if on_initialized is not None:
            on_initialized()
        start = time.monotonic()
        interval = 1.0 / probe_rps
        next_tick = start + 1.0
        req_idx = 0
        while not self._stop_event.is_set():
            now = time.monotonic()
            if now >= next_tick:
                snap = self._stats.flush_window(
                    ts=dt.datetime.now(dt.timezone.utc).isoformat(timespec="seconds"),
                    phase="continuous",
                )
                if on_window is not None:
                    on_window(snap)
                next_tick += 1.0
                continue
            scheduled = start + (req_idx * interval)
            if now < scheduled:
                sleep_for = min(0.05, scheduled - now, max(0.005, next_tick - now))
                self._stop_event.wait(timeout=sleep_for)
                continue
            self._dispatch_one(
                conn_mode=conn_mode,
                scheduled_mono=scheduled,
                phase_hist=None,
                phase_outcomes=None,
                phase_bytes=None,
                phase_lock=None,
            )
            req_idx += 1

        if not self.drain_inflight(self._profile.drain_timeout_sec):
            self.interrupt_active_connections()

    def close(self) -> None:
        self.interrupt_active_connections()
        with self._worker_lock:
            workers = list(self._workers)
            self._workers.clear()
        for _ in workers:
            self._work_q.put(None)
        for worker in workers:
            worker.join(timeout=0.05)
