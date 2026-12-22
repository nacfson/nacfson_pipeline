from __future__ import annotations

import bisect
import threading
from collections import deque
from dataclasses import dataclass, field
from typing import Any

HISTOGRAM_BOUNDS_MS: tuple[float, ...] = (
    0.5,
    1.0,
    2.0,
    5.0,
    10.0,
    20.0,
    35.0,
    50.0,
    75.0,
    100.0,
    150.0,
    200.0,
    300.0,
    500.0,
    750.0,
    1000.0,
    1500.0,
    2000.0,
    3000.0,
    5000.0,
    10000.0,
    30000.0,
    60000.0,
)

OUTCOME_KEYS: tuple[str, ...] = (
    "ok",
    "redirect_3xx",
    "shed_429",
    "shed_503",
    "client_4xx",
    "server_5xx",
    "timeout",
    "conn_error",
    "dropped_local",
)


def classify_http_status(status_code: int) -> str:
    if 200 <= status_code <= 299:
        return "ok"
    if 300 <= status_code <= 399:
        return "redirect_3xx"
    if status_code == 429:
        return "shed_429"
    if status_code == 503:
        return "shed_503"
    if 400 <= status_code <= 499:
        return "client_4xx"
    if 500 <= status_code <= 599:
        return "server_5xx"
    return "conn_error"


class LogHistogram:
    def __init__(self) -> None:
        self._bounds = HISTOGRAM_BOUNDS_MS
        self._counts = [0] * (len(self._bounds) + 1)
        self._total = 0
        self._sum_ms = 0.0
        self._max_ms = 0.0

    def record(self, value_ms: float) -> None:
        v = max(0.0, float(value_ms))
        idx = bisect.bisect_left(self._bounds, v)
        self._counts[idx] += 1
        self._total += 1
        self._sum_ms += v
        if v > self._max_ms:
            self._max_ms = v

    @property
    def total(self) -> int:
        return self._total

    @property
    def sum_ms(self) -> float:
        return self._sum_ms

    @property
    def max_ms(self) -> float:
        return self._max_ms

    def percentile(self, p: float) -> float:
        if self._total == 0:
            return 0.0
        target = max(1, int((p / 100.0) * self._total + 0.999999))
        cumulative = 0
        for idx, count in enumerate(self._counts):
            cumulative += count
            if cumulative >= target:
                if idx < len(self._bounds):
                    return self._bounds[idx]
                return round(self._max_ms, 3)
        return round(self._max_ms, 3)

    def cumulative_buckets_sec(self) -> list[tuple[str, int]]:
        out: list[tuple[str, int]] = []
        running = 0
        for idx, bound_ms in enumerate(self._bounds):
            running += self._counts[idx]
            out.append((f"{bound_ms / 1000.0:g}", running))
        running += self._counts[-1]
        out.append(("+Inf", running))
        return out

    def summary_dict(self) -> dict[str, float]:
        return {
            "p50_ms": round(self.percentile(50.0), 3),
            "p95_ms": round(self.percentile(95.0), 3),
            "p99_ms": round(self.percentile(99.0), 3),
            "p999_ms": round(self.percentile(99.9), 3),
            "max_ms": round(self._max_ms, 3),
            "avg_ms": round(self._sum_ms / self._total, 3) if self._total else 0.0,
        }


@dataclass
class OutcomeCounts:
    ok: int = 0
    redirect_3xx: int = 0
    shed_429: int = 0
    shed_503: int = 0
    client_4xx: int = 0
    server_5xx: int = 0
    timeout: int = 0
    conn_error: int = 0
    dropped_local: int = 0

    def increment(self, key: str, delta: int = 1) -> None:
        setattr(self, key, getattr(self, key) + delta)

    def to_dict(self) -> dict[str, int]:
        return {key: getattr(self, key) for key in OUTCOME_KEYS}

    @property
    def total_completed(self) -> int:
        return (
            self.ok
            + self.redirect_3xx
            + self.shed_429
            + self.shed_503
            + self.client_4xx
            + self.server_5xx
            + self.timeout
            + self.conn_error
        )

    @property
    def total_offered(self) -> int:
        return self.total_completed + self.dropped_local

    def error_rate(self, allow_shedding: bool = False) -> float:
        denom = self.total_completed
        if denom == 0:
            return 0.0
        if allow_shedding:
            errs = self.redirect_3xx + self.client_4xx + self.server_5xx + self.timeout + self.conn_error
        else:
            errs = denom - self.ok
        return errs / denom


@dataclass
class WindowSnapshot:
    ts: str
    phase: str
    offered: int
    achieved: int
    inflight: int
    tx_bytes: int
    rx_bytes: int
    p50_ms: float
    p95_ms: float
    p99_ms: float
    p999_ms: float
    outcomes: dict[str, int] = field(default_factory=dict)

    def to_dict(self) -> dict[str, Any]:
        return {
            "ts": self.ts,
            "phase": self.phase,
            "offered_rps": self.offered,
            "achieved_rps": self.achieved,
            "inflight": self.inflight,
            "tx_bytes": self.tx_bytes,
            "rx_bytes": self.rx_bytes,
            "p50_ms": self.p50_ms,
            "p95_ms": self.p95_ms,
            "p99_ms": self.p99_ms,
            "p999_ms": self.p999_ms,
            "outcomes": dict(self.outcomes),
        }


class StatsAccumulator:
    def __init__(self) -> None:
        self._lock = threading.Lock()
        self._total_hist = LogHistogram()
        self._total_outcomes = OutcomeCounts()
        self._total_offered = 0
        self._total_tx = 0
        self._total_rx = 0
        self._win_hist = LogHistogram()
        self._win_outcomes = OutcomeCounts()
        self._win_offered = 0
        self._win_tx = 0
        self._win_rx = 0
        self._inflight = 0
        self._byte_window: deque[tuple[float, int]] = deque()
        self._byte_window_sum = 0

    def record_offered(self) -> None:
        with self._lock:
            self._total_offered += 1
            self._win_offered += 1

    def record_dropped_local(self) -> None:
        with self._lock:
            self._total_offered += 1
            self._win_offered += 1
            self._total_outcomes.increment("dropped_local")
            self._win_outcomes.increment("dropped_local")

    def inc_inflight(self) -> None:
        with self._lock:
            self._inflight += 1

    def dec_inflight(self) -> None:
        with self._lock:
            self._inflight = max(0, self._inflight - 1)

    def record_bytes(self, tx_bytes: int, rx_bytes: int, now_mono: float) -> tuple[int, int]:
        delta = max(0, tx_bytes) + max(0, rx_bytes)
        with self._lock:
            self._total_tx += max(0, tx_bytes)
            self._total_rx += max(0, rx_bytes)
            self._win_tx += max(0, tx_bytes)
            self._win_rx += max(0, rx_bytes)
            if delta > 0:
                self._byte_window.append((now_mono, delta))
                self._byte_window_sum += delta
            cutoff = now_mono - 60.0
            while self._byte_window and self._byte_window[0][0] < cutoff:
                _, old_bytes = self._byte_window.popleft()
                self._byte_window_sum -= old_bytes
            return self._total_tx + self._total_rx, self._byte_window_sum

    def rolling_60s_bytes(self, now_mono: float) -> int:
        with self._lock:
            cutoff = now_mono - 60.0
            while self._byte_window and self._byte_window[0][0] < cutoff:
                _, old_bytes = self._byte_window.popleft()
                self._byte_window_sum -= old_bytes
            return self._byte_window_sum

    def record_result(self, outcome: str, latency_ms: float) -> None:
        with self._lock:
            self._total_outcomes.increment(outcome)
            self._win_outcomes.increment(outcome)
            if outcome != "dropped_local":
                self._total_hist.record(latency_ms)
                self._win_hist.record(latency_ms)

    def flush_window(self, ts: str, phase: str) -> WindowSnapshot:
        with self._lock:
            snap = WindowSnapshot(
                ts=ts,
                phase=phase,
                offered=self._win_offered,
                achieved=self._win_outcomes.total_completed,
                inflight=self._inflight,
                tx_bytes=self._win_tx,
                rx_bytes=self._win_rx,
                p50_ms=round(self._win_hist.percentile(50.0), 3),
                p95_ms=round(self._win_hist.percentile(95.0), 3),
                p99_ms=round(self._win_hist.percentile(99.0), 3),
                p999_ms=round(self._win_hist.percentile(99.9), 3),
                outcomes=self._win_outcomes.to_dict(),
            )
            self._win_hist = LogHistogram()
            self._win_outcomes = OutcomeCounts()
            self._win_offered = 0
            self._win_tx = 0
            self._win_rx = 0
            return snap

    def snapshot_totals(self) -> dict[str, Any]:
        with self._lock:
            return {
                "outcomes": self._total_outcomes.to_dict(),
                "offered": max(self._total_offered, self._total_outcomes.total_offered),
                "achieved": self._total_outcomes.total_completed,
                "tx_bytes": self._total_tx,
                "rx_bytes": self._total_rx,
                "inflight": self._inflight,
                "latency": self._total_hist.summary_dict(),
            }

    def render_openmetrics(self, target_name: str, mode: str, cap_throttled: int = 0) -> str:
        with self._lock:
            t = target_name.replace('"', "")
            m = mode.replace('"', "")
            lines = [
                "# HELP loadtest_up Loadtest process availability.",
                "# TYPE loadtest_up gauge",
                f'loadtest_up{{target="{t}",mode="{m}"}} 1',
                "# HELP loadtest_inflight_requests Current in-flight HTTP requests.",
                "# TYPE loadtest_inflight_requests gauge",
                f'loadtest_inflight_requests{{target="{t}",mode="{m}"}} {self._inflight}',
                "# HELP loadtest_requests_total Total HTTP requests by outcome.",
                "# TYPE loadtest_requests_total counter",
            ]
            for key in OUTCOME_KEYS:
                val = getattr(self._total_outcomes, key)
                lines.append(f'loadtest_requests_total{{target="{t}",mode="{m}",outcome="{key}"}} {val}')
            lines.extend(
                [
                    "# HELP loadtest_bytes_total Total bytes transferred by direction.",
                    "# TYPE loadtest_bytes_total counter",
                    f'loadtest_bytes_total{{target="{t}",mode="{m}",direction="tx"}} {self._total_tx}',
                    f'loadtest_bytes_total{{target="{t}",mode="{m}",direction="rx"}} {self._total_rx}',
                    "# HELP loadtest_window_cap_throttled_total Rolling byte-cap throttled probe ticks.",
                    "# TYPE loadtest_window_cap_throttled_total counter",
                    f'loadtest_window_cap_throttled_total{{target="{t}",mode="{m}"}} {cap_throttled}',
                    "# HELP loadtest_request_duration_seconds Request latency histogram in seconds.",
                    "# TYPE loadtest_request_duration_seconds histogram",
                ]
            )
            for le, count in self._total_hist.cumulative_buckets_sec():
                lines.append(
                    f'loadtest_request_duration_seconds_bucket{{target="{t}",mode="{m}",le="{le}"}} {count}'
                )
            lines.append(
                f'loadtest_request_duration_seconds_sum{{target="{t}",mode="{m}"}} {self._total_hist.sum_ms / 1000.0:.6f}'
            )
            lines.append(
                f'loadtest_request_duration_seconds_count{{target="{t}",mode="{m}"}} {self._total_hist.total}'
            )
            lines.append("# EOF")
            return "\n".join(lines) + "\n"
