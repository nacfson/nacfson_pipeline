from __future__ import annotations

import argparse
import http.client
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
import json
from pathlib import Path
import posixpath
import re
import ssl
from typing import Any
from urllib.parse import unquote, urlsplit


DEFAULT_LISTEN_HOST = "10.200.0.12"
DEFAULT_LISTEN_PORT = 8428
DEFAULT_UPSTREAM_HOST = "127.0.0.1"
DEFAULT_UPSTREAM_PORT = 8428
DEFAULT_MAX_BODY_BYTES = 16 * 1024 * 1024
DEFAULT_UPSTREAM_TIMEOUT = 30.0
READ_CHUNK_BYTES = 65536

GRAFANA_ALLOWED_PATHS = frozenset(
    {
        "/api/v1/query",
        "/api/v1/query_range",
        "/api/v1/series",
        "/api/v1/labels",
        "/api/v1/metadata",
        "/api/v1/status/buildinfo",
        "/api/v1/status/tsdb",
    }
)
GRAFANA_LABEL_VALUES_RE = re.compile(r"^/api/v1/label/[A-Za-z0-9_.:-]+/values$")

FORWARDED_REQUEST_HEADERS = (
    "Content-Type",
    "Content-Encoding",
    "Accept",
    "Accept-Encoding",
    "User-Agent",
    "X-Prometheus-Remote-Write-Version",
)
FORWARDED_RESPONSE_HEADERS = (
    "Content-Type",
    "Content-Encoding",
)


class PayloadTooLargeError(Exception):
    pass


def extract_peer_cn(peercert: dict[str, Any] | None) -> str:
    if not peercert:
        return ""
    for rdn in peercert.get("subject", ()):
        for key, value in rdn:
            if key == "commonName" and isinstance(value, str):
                return value
    return ""


def authorize_request(cn: str, method: str, raw_path: str) -> bool:
    if not cn or not method or not raw_path:
        return False
    if "\\" in raw_path or "\x00" in raw_path:
        return False
    path_only = urlsplit(raw_path).path
    if not path_only.startswith("/") or "//" in path_only or "\\" in path_only:
        return False
    decoded = unquote(path_only)
    if "\\" in decoded or "\x00" in decoded or "//" in decoded:
        return False
    raw_segments = path_only.split("/")
    decoded_segments = decoded.split("/")
    if ".." in raw_segments or "." in raw_segments or ".." in decoded_segments or "." in decoded_segments:
        return False
    normalized = posixpath.normpath(path_only)
    if normalized != path_only or posixpath.normpath(decoded) != decoded:
        return False

    verb = method.upper()
    if cn == "vmagent-gke":
        return verb == "POST" and normalized == "/api/v1/write"
    if cn == "grafana-a1-1":
        if verb not in ("GET", "POST"):
            return False
        if normalized in GRAFANA_ALLOWED_PATHS:
            return True
        if decoded == normalized and GRAFANA_LABEL_VALUES_RE.fullmatch(normalized):
            return True
        return False
    return False


def build_server_ssl_context(ca_file: Path, cert_file: Path, key_file: Path) -> ssl.SSLContext:
    for label, path in (("CA", ca_file), ("server certificate", cert_file), ("server key", key_file)):
        if not path.is_file():
            raise FileNotFoundError(f"VictoriaMetrics mTLS {label} file not found: {path}")
    ctx = ssl.SSLContext(ssl.PROTOCOL_TLS_SERVER)
    ctx.minimum_version = ssl.TLSVersion.TLSv1_2
    ctx.verify_mode = ssl.CERT_REQUIRED
    ctx.load_verify_locations(cafile=str(ca_file))
    ctx.load_cert_chain(certfile=str(cert_file), keyfile=str(key_file))
    return ctx


def read_bounded_body(rfile: Any, headers: Any, max_body_bytes: int) -> bytes:
    transfer_encoding = (headers.get("Transfer-Encoding") or "").lower()
    if "chunked" in transfer_encoding:
        chunks: list[bytes] = []
        total = 0
        while True:
            size_line = rfile.readline(65536)
            if not size_line:
                raise ValueError("unexpected EOF reading chunk size")
            size_token = size_line.split(b";", 1)[0].strip()
            chunk_size = int(size_token, 16)
            if chunk_size < 0:
                raise ValueError("negative chunk size")
            if chunk_size == 0:
                while True:
                    trailer = rfile.readline(65536)
                    if not trailer or trailer in (b"\r\n", b"\n"):
                        break
                break
            total += chunk_size
            if total > max_body_bytes:
                raise PayloadTooLargeError("request body exceeds limit")
            remaining = chunk_size
            while remaining > 0:
                part = rfile.read(min(remaining, READ_CHUNK_BYTES))
                if not part:
                    raise ValueError("unexpected EOF reading chunk body")
                chunks.append(part)
                remaining -= len(part)
            crlf = rfile.read(2)
            if crlf != b"\r\n":
                raise ValueError("missing chunk terminator")
        return b"".join(chunks)

    content_length_raw = headers.get("Content-Length")
    if content_length_raw is None:
        return b""
    content_length = int(content_length_raw.strip())
    if content_length < 0:
        raise ValueError("negative content length")
    if content_length > max_body_bytes:
        raise PayloadTooLargeError("request body exceeds limit")
    buf: list[bytes] = []
    remaining = content_length
    while remaining > 0:
        part = rfile.read(min(remaining, READ_CHUNK_BYTES))
        if not part:
            raise ValueError("unexpected EOF reading body")
        buf.append(part)
        remaining -= len(part)
    return b"".join(buf)


class MtlsThreadingHTTPServer(ThreadingHTTPServer):
    allow_reuse_address = True
    daemon_threads = True

    def __init__(
        self,
        server_address: tuple[str, int],
        handler_cls: type[BaseHTTPRequestHandler],
        ssl_context: ssl.SSLContext,
    ) -> None:
        super().__init__(server_address, handler_cls)
        self.socket = ssl_context.wrap_socket(
            self.socket,
            server_side=True,
            do_handshake_on_connect=False,
        )


def make_handler(
    upstream_host: str,
    upstream_port: int,
    max_body_bytes: int,
    upstream_timeout: float,
) -> type[BaseHTTPRequestHandler]:
    class VmMtlsProxyHandler(BaseHTTPRequestHandler):
        protocol_version = "HTTP/1.1"

        def setup(self) -> None:
            self.request.settimeout(upstream_timeout)
            super().setup()

        def handle(self) -> None:
            try:
                self.connection.do_handshake()
                super().handle()
            except (ssl.SSLError, OSError):
                return

        def _send_json_error(self, status_code: int, message: str) -> None:
            payload = json.dumps({"status": "error", "error": message}).encode("utf-8")
            self.send_response(status_code)
            self.send_header("Content-Type", "application/json")
            self.send_header("Content-Length", str(len(payload)))
            self.send_header("Connection", "close")
            self.end_headers()
            self.wfile.write(payload)
            self.close_connection = True

        def _proxy(self) -> None:
            peercert = self.connection.getpeercert()
            cn = extract_peer_cn(peercert)

            parsed = urlsplit(self.path)
            raw_line = self.raw_requestline.decode("iso-8859-1", "replace")
            raw_parts = raw_line.split()
            raw_target = raw_parts[1] if len(raw_parts) >= 2 else self.path
            raw_path = urlsplit(raw_target).path
            if raw_path != parsed.path or not authorize_request(cn, self.command, raw_path):
                self._send_json_error(403, "forbidden")
                return

            try:
                body = read_bounded_body(self.rfile, self.headers, max_body_bytes)
            except PayloadTooLargeError:
                self._send_json_error(413, "payload too large")
                return
            except ValueError:
                self._send_json_error(400, "bad request")
                return

            target = parsed.path
            if parsed.query:
                target = f"{target}?{parsed.query}"

            outbound_headers: dict[str, str] = {}
            for header_name in FORWARDED_REQUEST_HEADERS:
                val = self.headers.get(header_name)
                if val is not None:
                    outbound_headers[header_name] = val
            if body or self.command.upper() == "POST":
                outbound_headers["Content-Length"] = str(len(body))

            conn = http.client.HTTPConnection(upstream_host, upstream_port, timeout=upstream_timeout)
            try:
                conn.request(self.command, target, body=body if body else None, headers=outbound_headers)
                resp = conn.getresponse()
                resp_status = resp.status
                resp_headers = [
                    (header_name, val)
                    for header_name in FORWARDED_RESPONSE_HEADERS
                    if (val := resp.getheader(header_name)) is not None
                ]
                resp_body = resp.read()
            except (OSError, http.client.HTTPException):
                self._send_json_error(502, "upstream unavailable")
                return
            finally:
                conn.close()

            try:
                self.send_response(resp_status)
                for header_name, val in resp_headers:
                    self.send_header(header_name, val)
                self.send_header("Content-Length", str(len(resp_body)))
                self.send_header("Connection", "close")
                self.end_headers()
                if resp_body:
                    self.wfile.write(resp_body)
            except OSError:
                pass
            self.close_connection = True

        def do_GET(self) -> None:
            self._proxy()

        def do_POST(self) -> None:
            self._proxy()

        def do_PUT(self) -> None:
            self._proxy()

        def do_DELETE(self) -> None:
            self._proxy()

        def do_PATCH(self) -> None:
            self._proxy()

        def do_HEAD(self) -> None:
            self._proxy()

        def do_OPTIONS(self) -> None:
            self._proxy()

        def log_message(self, format: str, *args: Any) -> None:
            return

    return VmMtlsProxyHandler


def create_server(
    listen_host: str,
    listen_port: int,
    upstream_host: str,
    upstream_port: int,
    ca_file: Path,
    cert_file: Path,
    key_file: Path,
    max_body_bytes: int = DEFAULT_MAX_BODY_BYTES,
    upstream_timeout: float = DEFAULT_UPSTREAM_TIMEOUT,
) -> MtlsThreadingHTTPServer:
    ssl_ctx = build_server_ssl_context(ca_file, cert_file, key_file)
    handler_cls = make_handler(upstream_host, upstream_port, max_body_bytes, upstream_timeout)
    return MtlsThreadingHTTPServer((listen_host, listen_port), handler_cls, ssl_ctx)


def parse_args(argv: list[str] | None = None) -> argparse.Namespace:
    parser = argparse.ArgumentParser()
    parser.add_argument("--listen-host", default=DEFAULT_LISTEN_HOST)
    parser.add_argument("--listen-port", type=int, default=DEFAULT_LISTEN_PORT)
    parser.add_argument("--upstream-host", default=DEFAULT_UPSTREAM_HOST)
    parser.add_argument("--upstream-port", type=int, default=DEFAULT_UPSTREAM_PORT)
    parser.add_argument("--ca-file", required=True)
    parser.add_argument("--cert-file", required=True)
    parser.add_argument("--key-file", required=True)
    parser.add_argument("--max-body-bytes", type=int, default=DEFAULT_MAX_BODY_BYTES)
    parser.add_argument("--upstream-timeout", type=float, default=DEFAULT_UPSTREAM_TIMEOUT)
    return parser.parse_args(argv)


def main(argv: list[str] | None = None) -> None:
    args = parse_args(argv)
    server = create_server(
        listen_host=args.listen_host,
        listen_port=args.listen_port,
        upstream_host=args.upstream_host,
        upstream_port=args.upstream_port,
        ca_file=Path(args.ca_file),
        cert_file=Path(args.cert_file),
        key_file=Path(args.key_file),
        max_body_bytes=args.max_body_bytes,
        upstream_timeout=args.upstream_timeout,
    )
    try:
        server.serve_forever()
    finally:
        server.server_close()


if __name__ == "__main__":
    main()
