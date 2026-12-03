from __future__ import annotations

from contextlib import contextmanager
from dataclasses import dataclass
import datetime as dt
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
import json
from pathlib import Path
import re
import ssl
import threading
from typing import Iterator
from urllib.parse import parse_qs, urlparse


DEFAULT_STREAM = {
    "topic": "logs.proj.valid",
    "k8s_namespace_name": "proj-blog",
    "k8s_container_name": "blog-web",
    "stream_kind": "structured",
}
DAY_RE = re.compile(r"^\d{4}-\d{2}-\d{2}$")
MATCHER_RE = re.compile(r'([a-zA-Z_][a-zA-Z0-9_]*)\s*=\s*"([^"]*)"')
LINE_FILTER_DQ_RE = re.compile(r'\|=\s*"([^"]*)"')
LINE_FILTER_BT_RE = re.compile(r'\|=\s*`([^`]*)`')
RFC3339_RE = re.compile(
    r"^(\d{4}-\d{2}-\d{2})[Tt](\d{2}:\d{2}:\d{2})(?:\.(\d+))?(?:([Zz])|([+-]\d{2}:\d{2}))$"
)


@dataclass(frozen=True)
class FixtureRecord:
    ts_ns: int
    stream: dict[str, str]
    line: str


def parse_rfc3339_ns(raw: str) -> int | None:
    text = raw.strip()
    if not text:
        return None
    match = RFC3339_RE.match(text)
    if match is None:
        return None
    date_part, time_part, frac_part, z_part, offset_part = match.groups()
    tz_part = "+00:00" if z_part is not None else offset_part
    try:
        parsed = dt.datetime.fromisoformat(f"{date_part}T{time_part}{tz_part}")
    except ValueError:
        return None
    utc_dt = parsed.astimezone(dt.timezone.utc)
    epoch = dt.datetime(1970, 1, 1, tzinfo=dt.timezone.utc)
    delta = utc_dt - epoch
    whole_ns = (delta.days * 86400 + delta.seconds) * 1_000_000_000
    frac_ns = int((frac_part or "").ljust(9, "0")[:9])
    return whole_ns + frac_ns


def parse_loki_query_expr(query_expr: str) -> tuple[dict[str, str], list[str]]:
    matchers: dict[str, str] = {}
    brace_start = query_expr.find("{")
    brace_end = query_expr.find("}", brace_start + 1) if brace_start >= 0 else -1
    if brace_start >= 0 and brace_end > brace_start:
        selector_body = query_expr[brace_start + 1 : brace_end]
        for key, val in MATCHER_RE.findall(selector_body):
            matchers[key] = val
    tail = query_expr[brace_end + 1 :] if brace_end >= 0 else query_expr
    filters = LINE_FILTER_DQ_RE.findall(tail) + LINE_FILTER_BT_RE.findall(tail)
    return matchers, filters


def load_fixture_records(fixture_path: Path) -> list[FixtureRecord]:
    records: list[FixtureRecord] = []
    fallback_ns = parse_rfc3339_ns(
        dt.datetime.now(dt.timezone.utc).replace(microsecond=0).isoformat()
    )
    assert fallback_ns is not None
    last_ts_ns = fallback_ns
    for raw_line in fixture_path.read_text(encoding="utf-8").splitlines():
        stripped = raw_line.strip()
        if not stripped:
            continue
        try:
            obj = json.loads(stripped)
        except json.JSONDecodeError:
            records.append(FixtureRecord(ts_ns=last_ts_ns, stream=dict(DEFAULT_STREAM), line=stripped))
            continue
        if isinstance(obj, dict) and "line" in obj and ("loki_ts_ns" in obj or "loki_ts" in obj):
            if "loki_ts_ns" in obj:
                ts_ns = int(obj["loki_ts_ns"])
            else:
                parsed_ns = parse_rfc3339_ns(str(obj["loki_ts"]))
                if parsed_ns is None:
                    raise ValueError(f"Invalid loki_ts in fixture: {obj['loki_ts']}")
                ts_ns = parsed_ns
            raw_stream = obj.get("stream") or DEFAULT_STREAM
            stream = {str(k): str(v) for k, v in raw_stream.items()}
            line_val = obj["line"]
            line_str = line_val if isinstance(line_val, str) else json.dumps(line_val, separators=(",", ":"))
            last_ts_ns = ts_ns
            records.append(FixtureRecord(ts_ns=ts_ns, stream=stream, line=line_str))
            continue
        ts_ns = None
        if isinstance(obj, dict):
            for key in ("time", "_time"):
                if isinstance(obj.get(key), str):
                    ts_ns = parse_rfc3339_ns(obj[key])
                    if ts_ns is not None:
                        break
            if ts_ns is None and isinstance(obj.get("analytics.day"), str) and DAY_RE.match(obj["analytics.day"]):
                ts_ns = parse_rfc3339_ns(f"{obj['analytics.day']}T12:00:00Z")
        resolved_ns = ts_ns if ts_ns is not None else last_ts_ns
        last_ts_ns = resolved_ns
        records.append(FixtureRecord(ts_ns=resolved_ns, stream=dict(DEFAULT_STREAM), line=stripped))
    return records


def infer_days_from_fixture(records: list[FixtureRecord]) -> list[str]:
    days: set[str] = set()
    for rec in records:
        try:
            obj = json.loads(rec.line)
        except json.JSONDecodeError:
            continue
        if isinstance(obj, dict) and obj.get("event.name") == "blog.analytics":
            day_val = obj.get("analytics.day")
            if isinstance(day_val, str) and DAY_RE.match(day_val):
                days.add(day_val)
    if days:
        return sorted(days)
    return [dt.datetime.now(dt.timezone.utc).date().isoformat()]


def parse_loki_bound_ns(raw_val: str | None) -> int | None:
    if not raw_val:
        return None
    if raw_val.isdigit():
        return int(raw_val)
    return parse_rfc3339_ns(raw_val)


@contextmanager
def run_mock_loki(
    records: list[FixtureRecord],
    expected_tenant: str | None,
    max_entries_limit_per_query: int | None = None,
    max_query_length_ns: int | None = None,
    captured_requests: list[dict[str, object]] | None = None,
    ssl_context: ssl.SSLContext | None = None,
) -> Iterator[str]:
    class MockLokiHandler(BaseHTTPRequestHandler):
        def _send_json_error(self, status_code: int, message: str) -> None:
            err_body = json.dumps({"status": "error", "error": message}).encode("utf-8")
            self.send_response(status_code)
            self.send_header("Content-Type", "application/json")
            self.send_header("Content-Length", str(len(err_body)))
            self.end_headers()
            self.wfile.write(err_body)

        def do_GET(self) -> None:
            parsed = urlparse(self.path)
            if parsed.path == "/ready":
                body = b"ready\n"
                self.send_response(200)
                self.send_header("Content-Type", "text/plain")
                self.send_header("Content-Length", str(len(body)))
                self.end_headers()
                self.wfile.write(body)
                return
            if parsed.path != "/loki/api/v1/query_range":
                self.send_error(404)
                return
            if expected_tenant:
                got_tenant = self.headers.get("X-Scope-OrgID", "")
                if got_tenant != expected_tenant:
                    self._send_json_error(401, "unauthorized tenant")
                    return

            qs = parse_qs(parsed.query)
            query_expr = qs.get("query", [""])[0]
            start_ns = parse_loki_bound_ns(qs.get("start", [None])[0])
            end_ns = parse_loki_bound_ns(qs.get("end", [None])[0])
            limit = int(qs.get("limit", ["5000"])[0])
            direction = qs.get("direction", ["backward"])[0]

            if captured_requests is not None:
                captured_requests.append(
                    {
                        "path": self.path,
                        "headers": dict(self.headers),
                        "start_ns": start_ns,
                        "end_ns": end_ns,
                        "limit": limit,
                    }
                )

            if max_entries_limit_per_query is not None and limit > max_entries_limit_per_query:
                self._send_json_error(400, "max entries limit per query exceeded")
                return

            if (
                max_query_length_ns is not None
                and start_ns is not None
                and end_ns is not None
                and (end_ns - start_ns) > max_query_length_ns
            ):
                self._send_json_error(400, "the query time range exceeds the limit")
                return

            matchers, line_filters = parse_loki_query_expr(query_expr)
            matched: list[FixtureRecord] = []
            for rec in records:
                if start_ns is not None and rec.ts_ns < start_ns:
                    continue
                if end_ns is not None and rec.ts_ns > end_ns:
                    continue
                if any(rec.stream.get(k) != v for k, v in matchers.items()):
                    continue
                if any(substr not in rec.line for substr in line_filters):
                    continue
                matched.append(rec)

            matched.sort(key=lambda r: r.ts_ns, reverse=(direction != "forward"))
            matched = matched[:limit]

            grouped: dict[tuple[tuple[str, str], ...], list[list[str]]] = {}
            for rec in matched:
                key = tuple(sorted(rec.stream.items()))
                grouped.setdefault(key, []).append([str(rec.ts_ns), rec.line])

            result = [
                {"stream": dict(stream_items), "values": values}
                for stream_items, values in grouped.items()
            ]
            payload = json.dumps(
                {"status": "success", "data": {"resultType": "streams", "result": result}}
            ).encode("utf-8")
            self.send_response(200)
            self.send_header("Content-Type", "application/json")
            self.send_header("Content-Length", str(len(payload)))
            self.end_headers()
            self.wfile.write(payload)

        def log_message(self, format: str, *args: object) -> None:
            return

    server = ThreadingHTTPServer(("127.0.0.1", 0), MockLokiHandler)
    if ssl_context is not None:
        server.socket = ssl_context.wrap_socket(server.socket, server_side=True)
    port = server.server_address[1]
    scheme = "https" if ssl_context is not None else "http"
    thread = threading.Thread(target=server.serve_forever, daemon=True)
    thread.start()
    try:
        yield f"{scheme}://127.0.0.1:{port}"
    finally:
        server.shutdown()
        server.server_close()
