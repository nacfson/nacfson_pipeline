from __future__ import annotations

import ipaddress
import json
import math
import os
import re
import socket
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any
from urllib.parse import urlparse

ENV_CLASSES = ("local", "staging", "prod-restricted")
TIERS = ("L0", "L1", "L2", "L3", "L4")
CONNECTION_MODES = ("keep-alive", "new-per-request")
VALID_MODES = ("batch", "continuous")
SENSITIVE_HEADER_KEYS = frozenset(
    {
        "authorization",
        "proxy-authorization",
        "cookie",
        "set-cookie",
        "x-api-key",
        "x-auth-token",
        "x-load-test-token",
    }
)
SENSITIVE_FIELD_KEYS = frozenset(
    {
        "token",
        "password",
        "secret",
        "cookie",
        "api_key",
        "private_key",
    }
)
URL_USERINFO_RE = re.compile(r"(https?://)([^/\s@]+)@", re.IGNORECASE)
INLINE_SECRET_RE = re.compile(
    r"""(?i)\b(authorization|proxy-authorization|cookie|set-cookie|x-api-key|x-auth-token|x-load-test-token)\s*[:=]\s*(?:\[REDACTED\]|(?:(?:Bearer|Basic|Digest)\s+)?[^\s,;\"'}\]]+)"""
)
BEARER_RE = re.compile(r"(?i)\b(Bearer|Basic)\s+[A-Za-z0-9._~+/=-]+")


class ConfigError(ValueError):
    pass


def redact_text(text: str) -> str:
    if not text:
        return text
    cleaned = URL_USERINFO_RE.sub(r"\1[REDACTED]@", text)
    cleaned = INLINE_SECRET_RE.sub(lambda m: f"{m.group(1)}: [REDACTED]", cleaned)
    cleaned = BEARER_RE.sub(lambda m: f"{m.group(1)} [REDACTED]", cleaned)
    return cleaned


def redact_headers(headers: dict[str, str] | None) -> dict[str, str]:
    if not headers:
        return {}
    out: dict[str, str] = {}
    for k, v in headers.items():
        if k.strip().lower() in SENSITIVE_HEADER_KEYS:
            out[k] = "[REDACTED]"
        else:
            out[k] = redact_text(str(v))
    return out


def redact_value(value: Any) -> Any:
    if isinstance(value, str):
        return redact_text(value)
    if isinstance(value, dict):
        out: dict[Any, Any] = {}
        for k, v in value.items():
            k_low = str(k).strip().lower()
            if k_low in SENSITIVE_HEADER_KEYS or k_low in SENSITIVE_FIELD_KEYS:
                out[k] = "[REDACTED]"
            else:
                out[k] = redact_value(v)
        return out
    if isinstance(value, list):
        return [redact_value(item) for item in value]
    if isinstance(value, tuple):
        return [redact_value(item) for item in value]
    return value


def _parse_scalar(raw: str) -> Any:
    val = raw.strip()
    if val == "":
        return ""
    if val == "[]":
        return []
    if val == "{}":
        return {}
    if val.startswith("[") and val.endswith("]"):
        inner = val[1:-1].strip()
        if not inner:
            return []
        return [_parse_scalar(part) for part in _split_inline_list(inner)]
    if (val.startswith('"') and val.endswith('"')) or (val.startswith("'") and val.endswith("'")):
        if val.startswith('"'):
            return json.loads(val)
        return val[1:-1].replace("''", "'")
    low = val.lower()
    if low == "true":
        return True
    if low == "false":
        return False
    if low in ("null", "~"):
        return None
    if re.fullmatch(r"-?[0-9]+", val):
        return int(val)
    if re.fullmatch(r"-?[0-9]+\.[0-9]+", val):
        return float(val)
    if val.startswith("&") or val.startswith("*") or val.startswith("!"):
        raise ConfigError(f"Unsupported YAML directive or anchor syntax: {val}")
    return val


def _split_inline_list(inner: str) -> list[str]:
    items: list[str] = []
    buf: list[str] = []
    quote: str | None = None
    escape = False
    for ch in inner:
        if escape:
            buf.append(ch)
            escape = False
            continue
        if ch == "\\" and quote == '"':
            buf.append(ch)
            escape = True
            continue
        if quote is not None:
            buf.append(ch)
            if ch == quote:
                quote = None
            continue
        if ch in ('"', "'"):
            quote = ch
            buf.append(ch)
            continue
        if ch == ",":
            items.append("".join(buf).strip())
            buf = []
            continue
        buf.append(ch)
    if quote is not None:
        raise ConfigError("Unterminated quote in YAML inline list")
    if buf:
        items.append("".join(buf).strip())
    return items


def _split_key_value(line: str) -> tuple[str, str]:
    quote: str | None = None
    for idx, ch in enumerate(line):
        if quote is not None:
            if ch == quote:
                quote = None
            continue
        if ch in ('"', "'"):
            quote = ch
            continue
        if ch == ":" and (idx + 1 == len(line) or line[idx + 1] == " "):
            key = line[:idx].strip()
            if (key.startswith('"') and key.endswith('"')) or (key.startswith("'") and key.endswith("'")):
                key = key[1:-1]
            return key, line[idx + 1 :].strip()
    raise ConfigError(f"Invalid YAML mapping line: {line}")


def _parse_yaml_subset(text: str) -> Any:
    raw_lines: list[tuple[int, str]] = []
    for raw_line in text.splitlines():
        if "\t" in raw_line:
            raise ConfigError("Tabs are not allowed in YAML indentation")
        stripped = raw_line.strip()
        if not stripped or stripped == "---" or stripped == "...":
            continue
        if stripped.startswith("#"):
            raise ConfigError("Comments are forbidden in YAML config files")
        indent = len(raw_line) - len(raw_line.lstrip(" "))
        raw_lines.append((indent, stripped))
    if not raw_lines:
        return {}

    def parse_block(index: int, expected_indent: int) -> tuple[Any, int]:
        if index >= len(raw_lines):
            return {}, index
        indent, content = raw_lines[index]
        if indent != expected_indent:
            raise ConfigError(f"Unexpected YAML indentation at: {content}")
        if content.startswith("- ") or content == "-":
            result_list: list[Any] = []
            while index < len(raw_lines):
                cur_indent, cur_content = raw_lines[index]
                if cur_indent < expected_indent:
                    break
                if cur_indent > expected_indent:
                    raise ConfigError(f"Unexpected list indentation at: {cur_content}")
                if not (cur_content.startswith("- ") or cur_content == "-"):
                    break
                after_dash = cur_content[1:].strip()
                if not after_dash:
                    index += 1
                    if index < len(raw_lines) and raw_lines[index][0] > expected_indent:
                        item, index = parse_block(index, raw_lines[index][0])
                        result_list.append(item)
                    else:
                        result_list.append(None)
                elif _looks_like_mapping(after_dash):
                    k, v_str = _split_key_value(after_dash)
                    item_dict: dict[str, Any] = {}
                    index += 1
                    if v_str != "":
                        item_dict[k] = _parse_scalar(v_str)
                    elif index < len(raw_lines) and raw_lines[index][0] > expected_indent + 2:
                        item_dict[k], index = parse_block(index, raw_lines[index][0])
                    elif index < len(raw_lines) and raw_lines[index][0] == expected_indent + 2 and (
                        raw_lines[index][1].startswith("- ") or raw_lines[index][1] == "-"
                    ):
                        item_dict[k], index = parse_block(index, raw_lines[index][0])
                    else:
                        item_dict[k] = {}
                    item_indent = expected_indent + 2
                    while index < len(raw_lines) and raw_lines[index][0] == item_indent:
                        if raw_lines[index][1].startswith("- ") or raw_lines[index][1] == "-":
                            break
                        nk, nv_str = _split_key_value(raw_lines[index][1])
                        index += 1
                        if nv_str != "":
                            item_dict[nk] = _parse_scalar(nv_str)
                        elif index < len(raw_lines) and raw_lines[index][0] > item_indent:
                            item_dict[nk], index = parse_block(index, raw_lines[index][0])
                        else:
                            item_dict[nk] = {}
                    result_list.append(item_dict)
                else:
                    result_list.append(_parse_scalar(after_dash))
                    index += 1
            return result_list, index

        result_dict: dict[str, Any] = {}
        while index < len(raw_lines):
            cur_indent, cur_content = raw_lines[index]
            if cur_indent < expected_indent:
                break
            if cur_indent > expected_indent:
                raise ConfigError(f"Unexpected mapping indentation at: {cur_content}")
            if cur_content.startswith("- ") or cur_content == "-":
                break
            key, val_str = _split_key_value(cur_content)
            index += 1
            if val_str != "":
                result_dict[key] = _parse_scalar(val_str)
            elif index < len(raw_lines) and raw_lines[index][0] > expected_indent:
                result_dict[key], index = parse_block(index, raw_lines[index][0])
            else:
                result_dict[key] = {}
        return result_dict, index

    parsed, next_idx = parse_block(0, raw_lines[0][0])
    if next_idx != len(raw_lines):
        raise ConfigError("Trailing unparsed content in YAML document")
    return parsed


def _looks_like_mapping(text: str) -> bool:
    quote: str | None = None
    for idx, ch in enumerate(text):
        if quote is not None:
            if ch == quote:
                quote = None
            continue
        if ch in ('"', "'"):
            quote = ch
            continue
        if ch == ":" and (idx + 1 == len(text) or text[idx + 1] == " "):
            return True
    return False


def load_structured_file(path: str | Path) -> dict[str, Any]:
    file_path = Path(path)
    try:
        text = file_path.read_text(encoding="utf-8")
    except FileNotFoundError as exc:
        raise ConfigError(redact_text(f"Config file not found: {file_path}")) from exc
    except OSError as exc:
        raise ConfigError(redact_text(f"Cannot read config file {file_path}: {exc}")) from exc
    suffix = file_path.suffix.lower()
    if suffix == ".json":
        try:
            data = json.loads(text)
        except json.JSONDecodeError as exc:
            raise ConfigError(redact_text(f"Invalid JSON in {file_path}: {exc}")) from exc
    elif suffix in (".yaml", ".yml"):
        try:
            import yaml
        except ImportError:
            data = _parse_yaml_subset(text)
        else:
            try:
                data = yaml.safe_load(text)
            except yaml.YAMLError as exc:
                raise ConfigError(redact_text(f"Invalid YAML in {file_path}: {exc}")) from exc
    else:
        raise ConfigError(f"Unsupported config extension '{suffix}': expected .yaml, .yml, or .json")
    if not isinstance(data, dict):
        raise ConfigError(f"Config root in {file_path} must be a mapping")
    return data


@dataclass(frozen=True)
class RouteSpec:
    path: str
    method: str = "GET"
    weight: int = 1
    headers: dict[str, str] = field(default_factory=dict)


@dataclass(frozen=True)
class FaultSpec:
    driver: str = "none"
    inject_cmd: tuple[str, ...] = ()
    revert_cmd: tuple[str, ...] = ()
    ttl_sec: float = 15.0
    command_timeout_sec: float = 10.0


@dataclass(frozen=True)
class PhaseSpec:
    name: str
    rps: float
    duration_sec: float
    connection_mode: str = "keep-alive"
    expect_saturation: bool = False
    allow_shedding: bool = False
    max_error_rate: float = 0.01
    max_p99_ms: float = 500.0
    fault: FaultSpec = field(default_factory=FaultSpec)


@dataclass(frozen=True)
class EotSpec:
    duration_sec: float = 5.0
    rps: float = 2.0
    max_error_rate: float = 0.01
    max_p99_ms: float = 500.0


@dataclass(frozen=True)
class TargetProfile:
    name: str
    base_url: str
    env_class: str
    allowed_hosts: tuple[str, ...]
    allowed_cidrs: tuple[str, ...]
    health_path: str = "/healthz"
    routes: tuple[RouteSpec, ...] = field(default_factory=lambda: (RouteSpec(path="/"),))
    auth_mode: str = "none"
    connect_host: str | None = None
    tls_insecure_skip_verify: bool = False
    request_timeout_sec: float = 5.0
    max_response_bytes: int = 1048576
    max_tx_rx_bytes: int = 52428800
    max_window_tx_rx_bytes: int = 10485760
    max_duration_sec: float = 300.0
    drain_timeout_sec: float = 5.0
    max_inflight: int = 128
    max_rps: float = 500.0
    headers: dict[str, str] = field(default_factory=dict)


@dataclass(frozen=True)
class ScenarioSpec:
    name: str
    mode: str
    tier: str
    phases: tuple[PhaseSpec, ...] = ()
    eot: EotSpec = field(default_factory=EotSpec)
    probe_rps: float = 2.0
    probe_connection_mode: str = "keep-alive"
    sot_timeout_sec: float = 5.0


def _ensure_no_plaintext_secrets(data: dict[str, Any], path_prefix: str = "") -> None:
    for k, v in data.items():
        key_low = str(k).strip().lower()
        full_key = f"{path_prefix}.{k}" if path_prefix else str(k)
        if key_low in SENSITIVE_FIELD_KEYS:
            raise ConfigError(f"Plaintext secret field '{full_key}' is forbidden in config files")
        if key_low == "headers" and isinstance(v, dict):
            for hk in v:
                if str(hk).strip().lower() in SENSITIVE_HEADER_KEYS:
                    raise ConfigError(f"Sensitive header '{hk}' is forbidden in config files")
        elif isinstance(v, dict):
            _ensure_no_plaintext_secrets(v, full_key)
        elif isinstance(v, list):
            for idx, item in enumerate(v):
                if isinstance(item, dict):
                    _ensure_no_plaintext_secrets(item, f"{full_key}[{idx}]")


def _as_positive_float(val: Any, name: str) -> float:
    if isinstance(val, bool) or not isinstance(val, (int, float)):
        raise ConfigError(f"'{name}' must be a finite positive number")
    num = float(val)
    if not math.isfinite(num) or num <= 0:
        raise ConfigError(f"'{name}' must be a finite positive number")
    return num


def _as_positive_int(val: Any, name: str) -> int:
    if isinstance(val, bool) or not isinstance(val, int) or val <= 0:
        raise ConfigError(f"'{name}' must be a positive integer")
    return val


def _as_non_negative_float(val: Any, name: str) -> float:
    if isinstance(val, bool) or not isinstance(val, (int, float)):
        raise ConfigError(f"'{name}' must be a finite non-negative number")
    num = float(val)
    if not math.isfinite(num) or num < 0:
        raise ConfigError(f"'{name}' must be a finite non-negative number")
    return num


def _parse_fault_spec(raw: Any, phase_name: str) -> FaultSpec:
    if not raw:
        return FaultSpec()
    if not isinstance(raw, dict):
        raise ConfigError(f"Phase '{phase_name}' fault must be a mapping")
    driver = str(raw.get("driver", "none")).strip()
    if driver not in ("none", "command"):
        raise ConfigError(f"Unsupported fault driver '{driver}' in phase '{phase_name}'")
    if driver == "none":
        return FaultSpec(driver="none")
    inject_cmd = raw.get("inject_cmd")
    revert_cmd = raw.get("revert_cmd")
    if not isinstance(inject_cmd, list) or not inject_cmd or not all(isinstance(x, str) and x for x in inject_cmd):
        raise ConfigError(f"Phase '{phase_name}' command fault requires non-empty string list 'inject_cmd'")
    if not isinstance(revert_cmd, list) or not revert_cmd or not all(isinstance(x, str) and x for x in revert_cmd):
        raise ConfigError(f"Phase '{phase_name}' command fault requires non-empty string list 'revert_cmd'")
    for label, cmd in (("inject_cmd", inject_cmd), ("revert_cmd", revert_cmd)):
        if Path(cmd[0]).name in ("sh", "bash", "zsh", "dash", "ksh") and "-c" in cmd[1:]:
            raise ConfigError(f"Shell wrapper invocation is forbidden in phase '{phase_name}' {label}")
    ttl_sec = _as_positive_float(raw.get("ttl_sec", 15.0), f"phases.{phase_name}.fault.ttl_sec")
    cmd_timeout = _as_positive_float(
        raw.get("command_timeout_sec", 10.0), f"phases.{phase_name}.fault.command_timeout_sec"
    )
    return FaultSpec(
        driver="command",
        inject_cmd=tuple(inject_cmd),
        revert_cmd=tuple(revert_cmd),
        ttl_sec=ttl_sec,
        command_timeout_sec=cmd_timeout,
    )


def load_target_profile(
    path: str | Path,
    base_url_override: str | None = None,
    connect_host_override: str | None = None,
) -> TargetProfile:
    raw = load_structured_file(path)
    _ensure_no_plaintext_secrets(raw)

    name = str(raw.get("name", "")).strip()
    if not name:
        raise ConfigError("Target profile requires non-empty 'name'")

    base_url = (base_url_override or os.environ.get("LOADTEST_BASE_URL") or str(raw.get("base_url", ""))).strip()
    if not base_url:
        raise ConfigError("Target profile requires non-empty 'base_url'")
    parsed = urlparse(base_url)
    if parsed.scheme not in ("http", "https") or not parsed.hostname:
        raise ConfigError("Target profile 'base_url' must be a valid http or https URL with hostname")
    if parsed.username is not None or parsed.password is not None:
        raise ConfigError("Embedded URL credentials are forbidden in 'base_url'")

    env_class = str(raw.get("env_class", "")).strip()
    if env_class not in ENV_CLASSES:
        raise ConfigError(f"Target profile 'env_class' must be one of {ENV_CLASSES}")

    raw_hosts = raw.get("allowed_hosts")
    if not isinstance(raw_hosts, list) or not raw_hosts or not all(isinstance(h, str) and h.strip() for h in raw_hosts):
        raise ConfigError("Target profile requires non-empty string list 'allowed_hosts'")
    allowed_hosts = tuple(h.strip().lower() for h in raw_hosts)
    if parsed.hostname.lower() not in allowed_hosts:
        raise ConfigError(f"Target host '{parsed.hostname}' is not in profile allowed_hosts")

    raw_cidrs = raw.get("allowed_cidrs")
    if not isinstance(raw_cidrs, list) or not raw_cidrs or not all(isinstance(c, str) and c.strip() for c in raw_cidrs):
        raise ConfigError("Target profile requires non-empty string list 'allowed_cidrs'")
    allowed_cidrs: list[str] = []
    networks = []
    for c in raw_cidrs:
        try:
            net = ipaddress.ip_network(c.strip(), strict=False)
        except ValueError as exc:
            raise ConfigError(f"Invalid CIDR in allowed_cidrs: {c}") from exc
        allowed_cidrs.append(str(net))
        networks.append(net)

    connect_host_val = connect_host_override or os.environ.get("LOADTEST_CONNECT_HOST") or raw.get("connect_host")
    connect_host = str(connect_host_val).strip() if connect_host_val else None
    if connect_host:
        try:
            ip_obj = ipaddress.ip_address(connect_host)
        except ValueError:
            pass
        else:
            if not any(ip_obj in net for net in networks):
                raise ConfigError(f"connect_host IP '{connect_host}' is outside allowed_cidrs")

    tls_skip = bool(raw.get("tls_insecure_skip_verify", False))
    if tls_skip and env_class != "local":
        raise ConfigError("tls_insecure_skip_verify is permitted only when env_class is 'local'")

    auth_mode = str(raw.get("auth_mode", "none")).strip()
    if auth_mode != "none":
        raise ConfigError(f"Unsupported auth_mode '{auth_mode}' in v1 (supported: 'none')")

    health_path = str(raw.get("health_path", "/healthz")).strip()
    if not health_path.startswith("/"):
        raise ConfigError("Target profile 'health_path' must start with '/'")

    raw_routes = raw.get("routes")
    routes: list[RouteSpec] = []
    if raw_routes is None:
        routes.append(RouteSpec(path="/"))
    else:
        if not isinstance(raw_routes, list) or not raw_routes:
            raise ConfigError("Target profile 'routes' must be a non-empty list")
        for r in raw_routes:
            if not isinstance(r, dict):
                raise ConfigError("Each route entry must be a mapping")
            r_path = str(r.get("path", "")).strip()
            if not r_path.startswith("/"):
                raise ConfigError(f"Route path '{r_path}' must start with '/'")
            r_method = str(r.get("method", "GET")).strip().upper()
            if r_method not in ("GET", "HEAD", "POST", "PUT", "DELETE", "OPTIONS"):
                raise ConfigError(f"Unsupported HTTP method '{r_method}'")
            r_weight = _as_positive_int(r.get("weight", 1), "routes.weight")
            r_headers = r.get("headers") or {}
            if not isinstance(r_headers, dict):
                raise ConfigError("Route 'headers' must be a mapping")
            routes.append(
                RouteSpec(
                    path=r_path,
                    method=r_method,
                    weight=r_weight,
                    headers={str(k): str(v) for k, v in r_headers.items()},
                )
            )

    top_headers = raw.get("headers") or {}
    if not isinstance(top_headers, dict):
        raise ConfigError("Profile 'headers' must be a mapping")

    request_timeout_sec = _as_positive_float(raw.get("request_timeout_sec", 5.0), "request_timeout_sec")
    max_response_bytes = _as_positive_int(raw.get("max_response_bytes", 1048576), "max_response_bytes")
    max_tx_rx_bytes = _as_positive_int(raw.get("max_tx_rx_bytes", 52428800), "max_tx_rx_bytes")
    max_window_tx_rx_bytes = _as_positive_int(
        raw.get("max_window_tx_rx_bytes", 10485760), "max_window_tx_rx_bytes"
    )
    max_duration_sec = _as_positive_float(raw.get("max_duration_sec", 300.0), "max_duration_sec")
    drain_timeout_sec = _as_positive_float(raw.get("drain_timeout_sec", 5.0), "drain_timeout_sec")
    max_inflight = _as_positive_int(raw.get("max_inflight", 128), "max_inflight")
    max_rps = _as_positive_float(raw.get("max_rps", 500.0), "max_rps")

    return TargetProfile(
        name=name,
        base_url=base_url,
        env_class=env_class,
        allowed_hosts=allowed_hosts,
        allowed_cidrs=tuple(allowed_cidrs),
        health_path=health_path,
        routes=tuple(routes),
        auth_mode=auth_mode,
        connect_host=connect_host,
        tls_insecure_skip_verify=tls_skip,
        request_timeout_sec=request_timeout_sec,
        max_response_bytes=max_response_bytes,
        max_tx_rx_bytes=max_tx_rx_bytes,
        max_window_tx_rx_bytes=max_window_tx_rx_bytes,
        max_duration_sec=max_duration_sec,
        drain_timeout_sec=drain_timeout_sec,
        max_inflight=max_inflight,
        max_rps=max_rps,
        headers={str(k): str(v) for k, v in top_headers.items()},
    )


def load_scenario_spec(path: str | Path) -> ScenarioSpec:
    raw = load_structured_file(path)
    _ensure_no_plaintext_secrets(raw)

    name = str(raw.get("name", "")).strip()
    if not name:
        raise ConfigError("Scenario spec requires non-empty 'name'")

    mode = str(raw.get("mode", "batch")).strip()
    if mode not in VALID_MODES:
        raise ConfigError(f"Scenario 'mode' must be one of {VALID_MODES}")

    tier = str(raw.get("tier", "L0")).strip()
    if tier not in TIERS:
        raise ConfigError(f"Scenario 'tier' must be one of {TIERS}")

    sot_timeout_sec = _as_positive_float(raw.get("sot_timeout_sec", 5.0), "sot_timeout_sec")

    if mode == "continuous":
        probe_rps = _as_positive_float(raw.get("probe_rps", 2.0), "probe_rps")
        conn_mode = str(raw.get("probe_connection_mode", "keep-alive")).strip()
        if conn_mode not in CONNECTION_MODES:
            raise ConfigError(f"probe_connection_mode must be one of {CONNECTION_MODES}")
        return ScenarioSpec(
            name=name,
            mode="continuous",
            tier=tier,
            probe_rps=probe_rps,
            probe_connection_mode=conn_mode,
            sot_timeout_sec=sot_timeout_sec,
        )

    raw_phases = raw.get("phases")
    if not isinstance(raw_phases, list) or not raw_phases:
        raise ConfigError("Batch scenario requires non-empty 'phases' list")
    phases: list[PhaseSpec] = []
    for idx, p in enumerate(raw_phases):
        if not isinstance(p, dict):
            raise ConfigError(f"Phase at index {idx} must be a mapping")
        p_name = str(p.get("name", f"phase-{idx + 1}")).strip()
        rps = _as_positive_float(p.get("rps"), f"phases[{idx}].rps")
        dur = _as_positive_float(p.get("duration_sec"), f"phases[{idx}].duration_sec")
        conn_mode = str(p.get("connection_mode", "keep-alive")).strip()
        if conn_mode not in CONNECTION_MODES:
            raise ConfigError(f"Phase '{p_name}' connection_mode must be one of {CONNECTION_MODES}")
        max_err = _as_non_negative_float(p.get("max_error_rate", 0.01), f"phases[{idx}].max_error_rate")
        if max_err > 1.0:
            raise ConfigError(f"Phase '{p_name}' max_error_rate must be <= 1.0")
        max_p99 = _as_positive_float(p.get("max_p99_ms", 500.0), f"phases[{idx}].max_p99_ms")
        fault = _parse_fault_spec(p.get("fault"), p_name)
        phases.append(
            PhaseSpec(
                name=p_name,
                rps=rps,
                duration_sec=dur,
                connection_mode=conn_mode,
                expect_saturation=bool(p.get("expect_saturation", False)),
                allow_shedding=bool(p.get("allow_shedding", False)),
                max_error_rate=max_err,
                max_p99_ms=max_p99,
                fault=fault,
            )
        )

    raw_eot = raw.get("eot") or {}
    if not isinstance(raw_eot, dict):
        raise ConfigError("Scenario 'eot' must be a mapping")
    eot_dur = _as_non_negative_float(raw_eot.get("duration_sec", 3.0), "eot.duration_sec")
    eot_rps = _as_positive_float(raw_eot.get("rps", 2.0), "eot.rps")
    eot_err = _as_non_negative_float(raw_eot.get("max_error_rate", 0.01), "eot.max_error_rate")
    if eot_err > 1.0:
        raise ConfigError("eot.max_error_rate must be <= 1.0")
    eot_p99 = _as_positive_float(raw_eot.get("max_p99_ms", 500.0), "eot.max_p99_ms")

    return ScenarioSpec(
        name=name,
        mode="batch",
        tier=tier,
        phases=tuple(phases),
        eot=EotSpec(
            duration_sec=eot_dur,
            rps=eot_rps,
            max_error_rate=eot_err,
            max_p99_ms=eot_p99,
        ),
        sot_timeout_sec=sot_timeout_sec,
    )


def validate_pair(
    profile: TargetProfile,
    scenario: ScenarioSpec,
    allow_fault_commands: bool = False,
) -> None:
    if scenario.mode == "continuous":
        if scenario.probe_rps > profile.max_rps:
            raise ConfigError(
                f"Scenario probe_rps ({scenario.probe_rps}) exceeds profile max_rps ({profile.max_rps})"
            )
        if profile.env_class == "prod-restricted":
            if scenario.tier != "L0":
                raise ConfigError("prod-restricted rejects non-L0 scenarios")
            if scenario.probe_rps > 5.0:
                raise ConfigError("prod-restricted caps probe_rps at 5.0")
        return

    total_duration = sum(p.duration_sec for p in scenario.phases) + scenario.eot.duration_sec
    if total_duration > profile.max_duration_sec:
        raise ConfigError(
            f"Scenario total duration ({total_duration:.1f}s) exceeds profile max_duration_sec ({profile.max_duration_sec:.1f}s)"
        )

    for p in scenario.phases:
        if p.rps > profile.max_rps:
            raise ConfigError(f"Phase '{p.name}' rps ({p.rps}) exceeds profile max_rps ({profile.max_rps})")
        if p.fault.driver == "command":
            if profile.env_class == "prod-restricted":
                raise ConfigError(f"CommandFaultDriver is forbidden in prod-restricted (phase '{p.name}')")
            if not allow_fault_commands:
                raise ConfigError(
                    f"Phase '{p.name}' declares a command fault; pass --allow-fault-commands to opt in"
                )
        if profile.env_class == "prod-restricted":
            if scenario.tier != "L0":
                raise ConfigError("prod-restricted rejects non-L0 scenarios")
            if p.expect_saturation or p.allow_shedding:
                raise ConfigError(
                    f"prod-restricted rejects saturation/shedding phases (phase '{p.name}')"
                )
            if p.rps > 5.0:
                raise ConfigError(f"prod-restricted caps phase rps at 5.0 (phase '{p.name}' has {p.rps})")

    if scenario.eot.rps > profile.max_rps:
        raise ConfigError(f"Scenario eot.rps ({scenario.eot.rps}) exceeds profile max_rps ({profile.max_rps})")
    if profile.env_class == "prod-restricted" and scenario.eot.rps > 5.0:
        raise ConfigError("prod-restricted caps eot.rps at 5.0")


def resolve_and_pin_target(profile: TargetProfile) -> tuple[str, ...]:
    parsed = urlparse(profile.base_url)
    dial_host = profile.connect_host or parsed.hostname
    if not dial_host:
        raise ConfigError("Missing dial hostname")
    port = parsed.port or (443 if parsed.scheme == "https" else 80)
    networks = [ipaddress.ip_network(c, strict=False) for c in profile.allowed_cidrs]

    resolved_ips: list[str] = []
    try:
        ip_literal = ipaddress.ip_address(dial_host)
    except ValueError:
        try:
            infos = socket.getaddrinfo(dial_host, port, type=socket.SOCK_STREAM)
        except socket.gaierror as exc:
            raise ConfigError(f"Failed to resolve target host '{dial_host}': {exc}") from exc
        seen: set[str] = set()
        for info in infos:
            addr = info[4][0]
            if addr not in seen:
                seen.add(addr)
                resolved_ips.append(addr)
    else:
        resolved_ips.append(str(ip_literal))

    if not resolved_ips:
        raise ConfigError(f"No IP addresses resolved for '{dial_host}'")

    for ip_str in resolved_ips:
        ip_obj = ipaddress.ip_address(ip_str)
        if not any(ip_obj in net for net in networks):
            raise ConfigError(
                f"Resolved IP '{ip_str}' for '{dial_host}' is outside profile allowed_cidrs"
            )
    return tuple(resolved_ips)
