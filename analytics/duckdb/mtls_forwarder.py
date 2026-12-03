from __future__ import annotations

from contextlib import contextmanager
import hmac
import http.client
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
import json
from pathlib import Path
import secrets
import ssl
import threading
from typing import Iterator
from urllib.parse import urlsplit


ALLOWED_READ_PATHS = frozenset(
    {
        "/ready",
        "/loki/api/v1/query_range",
        "/loki/api/v1/query",
        "/loki/api/v1/labels",
        "/loki/api/v1/series",
    }
)
FORWARDED_REQUEST_HEADERS = (
    "X-Scope-OrgID",
    "Accept",
    "Accept-Encoding",
    "User-Agent",
)
FORWARDED_RESPONSE_HEADERS = (
    "Content-Type",
    "Content-Encoding",
)


def parse_upstream_https_url(upstream_url: str) -> tuple[str, int, str]:
    parsed = urlsplit(upstream_url.strip())
    if parsed.scheme != "https":
        raise ValueError(f"Upstream Loki URL must use https:// when mTLS is enabled, got: {upstream_url}")
    if not parsed.hostname:
        raise ValueError(f"Upstream Loki URL is missing hostname: {upstream_url}")
    if parsed.username is not None or parsed.password is not None:
        raise ValueError("Upstream Loki URL must not embed credentials")
    if parsed.query or parsed.fragment:
        raise ValueError("Upstream Loki URL must not contain query parameters or fragments")
    port = parsed.port if parsed.port is not None else 443
    base_path = parsed.path.rstrip("/")
    return parsed.hostname, port, base_path


def build_client_ssl_context(ca_file: Path, cert_file: Path, key_file: Path) -> ssl.SSLContext:
    for label, path in (("CA", ca_file), ("client certificate", cert_file), ("client key", key_file)):
        if not path.is_file():
            raise FileNotFoundError(f"Loki mTLS {label} file not found: {path}")
    ctx = ssl.create_default_context(ssl.Purpose.SERVER_AUTH, cafile=str(ca_file))
    ctx.minimum_version = ssl.TLSVersion.TLSv1_2
    ctx.check_hostname = True
    ctx.verify_mode = ssl.CERT_REQUIRED
    ctx.load_cert_chain(certfile=str(cert_file), keyfile=str(key_file))
    return ctx


def is_allowed_read_path(raw_path: str) -> bool:
    if not raw_path.startswith("/") or "//" in raw_path:
        return False
    segments = raw_path.split("/")
    if ".." in segments or "." in segments:
        return False
    return raw_path in ALLOWED_READ_PATHS


@contextmanager
def run_mtls_forwarder(
    upstream_url: str,
    ca_file: Path,
    cert_file: Path,
    key_file: Path,
    timeout_seconds: float = 30.0,
) -> Iterator[tuple[str, str]]:
    if timeout_seconds <= 0:
        raise ValueError(f"timeout_seconds must be greater than 0, got {timeout_seconds}")
    host, port, base_path = parse_upstream_https_url(upstream_url)
    ssl_ctx = build_client_ssl_context(ca_file, cert_file, key_file)
    proxy_token = secrets.token_urlsafe(32)
    expected_auth = f"Bearer {proxy_token}"

    class MtlsForwarderHandler(BaseHTTPRequestHandler):
        def _send_json_error(self, status_code: int, message: str) -> None:
            payload = json.dumps({"status": "error", "error": message}).encode("utf-8")
            self.send_response(status_code)
            self.send_header("Content-Type", "application/json")
            self.send_header("Content-Length", str(len(payload)))
            self.end_headers()
            self.wfile.write(payload)

        def _reject_write_method(self) -> None:
            self._send_json_error(405, "method not allowed")

        def do_GET(self) -> None:
            auth_header = self.headers.get("Authorization", "")
            if not hmac.compare_digest(auth_header, expected_auth):
                self._send_json_error(403, "forbidden")
                return

            parsed = urlsplit(self.path)
            raw_line = self.raw_requestline.decode("iso-8859-1", "replace")
            raw_parts = raw_line.split()
            raw_target = raw_parts[1] if len(raw_parts) >= 2 else self.path
            raw_path = urlsplit(raw_target).path
            if raw_path != parsed.path or not is_allowed_read_path(parsed.path):
                self._send_json_error(403, "path not allowed")
                return

            target = f"{base_path}{parsed.path}"
            if parsed.query:
                target = f"{target}?{parsed.query}"

            outbound_headers: dict[str, str] = {}
            for header_name in FORWARDED_REQUEST_HEADERS:
                val = self.headers.get(header_name)
                if val is not None:
                    outbound_headers[header_name] = val

            conn = http.client.HTTPSConnection(host, port, timeout=timeout_seconds, context=ssl_ctx)
            try:
                conn.request("GET", target, headers=outbound_headers)
                resp = conn.getresponse()
                resp_body = resp.read()
                self.send_response(resp.status)
                for header_name in FORWARDED_RESPONSE_HEADERS:
                    val = resp.getheader(header_name)
                    if val is not None:
                        self.send_header(header_name, val)
                self.send_header("Content-Length", str(len(resp_body)))
                self.end_headers()
                self.wfile.write(resp_body)
            except (OSError, ssl.SSLError, http.client.HTTPException):
                self._send_json_error(502, "upstream request failed")
            finally:
                conn.close()

        def do_POST(self) -> None:
            self._reject_write_method()

        def do_PUT(self) -> None:
            self._reject_write_method()

        def do_DELETE(self) -> None:
            self._reject_write_method()

        def do_PATCH(self) -> None:
            self._reject_write_method()

        def do_HEAD(self) -> None:
            self._reject_write_method()

        def do_OPTIONS(self) -> None:
            self._reject_write_method()

        def log_message(self, format: str, *args: object) -> None:
            return

    server = ThreadingHTTPServer(("127.0.0.1", 0), MtlsForwarderHandler)
    server.daemon_threads = True
    thread = threading.Thread(target=server.serve_forever, daemon=True)
    thread.start()
    try:
        yield f"http://127.0.0.1:{server.server_port}", proxy_token
    finally:
        server.shutdown()
        thread.join(timeout=5.0)
        server.server_close()
