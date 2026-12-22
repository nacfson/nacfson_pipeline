from __future__ import annotations

import subprocess
import threading
from dataclasses import dataclass
from typing import Any, Protocol

from loadtest.config import FaultSpec, redact_text

MAX_COMMAND_OUTPUT_BYTES = 4096


class FaultError(RuntimeError):
    def __init__(self, message: str, unreverted: bool = False) -> None:
        super().__init__(message)
        self.unreverted = unreverted


@dataclass(frozen=True)
class FaultRecord:
    driver: str
    injected: bool
    reverted: bool
    unreverted_fault: bool
    inject_output: str = ""
    revert_output: str = ""
    error: str = ""


class AuthProvider(Protocol):
    def attach_headers(self, headers: dict[str, str]) -> dict[str, str]: ...


class NoneAuthProvider:
    def attach_headers(self, headers: dict[str, str]) -> dict[str, str]:
        return dict(headers)


class TelemetryAdapter(Protocol):
    def sample(self) -> dict[str, Any]: ...


class NoopTelemetryAdapter:
    def sample(self) -> dict[str, Any]:
        return {}


class FaultDriver(Protocol):
    def inject(self) -> None: ...

    def revert(self) -> FaultRecord: ...

    def status(self) -> FaultRecord: ...


class NoopFaultDriver:
    def inject(self) -> None:
        return None

    def revert(self) -> FaultRecord:
        return FaultRecord(driver="none", injected=False, reverted=True, unreverted_fault=False)

    def status(self) -> FaultRecord:
        return FaultRecord(driver="none", injected=False, reverted=True, unreverted_fault=False)


class EngineAdapter(Protocol):
    def execute_phase(self, *args: Any, **kwargs: Any) -> Any: ...


def _cap_and_redact(stdout: str | bytes | None, stderr: str | bytes | None) -> str:
    parts: list[str] = []
    for raw in (stdout, stderr):
        if raw is None:
            continue
        text = raw.decode("utf-8", errors="replace") if isinstance(raw, bytes) else str(raw)
        if text:
            parts.append(text)
    combined = "\n".join(parts)
    if len(combined) > MAX_COMMAND_OUTPUT_BYTES:
        combined = combined[:MAX_COMMAND_OUTPUT_BYTES] + "...[TRUNCATED]"
    return redact_text(combined)


class CommandFaultDriver:
    def __init__(self, spec: FaultSpec, env_class: str, allow_fault_commands: bool) -> None:
        if env_class == "prod-restricted":
            raise FaultError("CommandFaultDriver is forbidden in prod-restricted", unreverted=False)
        if not allow_fault_commands:
            raise FaultError("CommandFaultDriver requires --allow-fault-commands", unreverted=False)
        if not spec.inject_cmd or not spec.revert_cmd:
            raise FaultError("CommandFaultDriver requires inject_cmd and revert_cmd", unreverted=False)
        self._spec = spec
        self._lock = threading.Lock()
        self._revert_lock = threading.Lock()
        self._injected = False
        self._reverted = False
        self._unreverted = False
        self._inject_output = ""
        self._revert_output = ""
        self._error = ""
        self._ttl_timer: threading.Timer | None = None

    def inject(self) -> None:
        try:
            proc = subprocess.run(
                list(self._spec.inject_cmd),
                shell=False,
                capture_output=True,
                text=True,
                timeout=self._spec.command_timeout_sec,
            )
        except subprocess.TimeoutExpired as exc:
            out = _cap_and_redact(exc.stdout, exc.stderr)
            with self._lock:
                self._injected = True
                self._inject_output = out
                self._error = f"inject_cmd timed out after {self._spec.command_timeout_sec}s"
            rec = self.revert()
            raise FaultError(
                f"inject_cmd timed out after {self._spec.command_timeout_sec}s",
                unreverted=rec.unreverted_fault,
            ) from exc
        except OSError as exc:
            with self._lock:
                self._error = redact_text(f"inject_cmd failed to start: {exc}")
            raise FaultError(self._error, unreverted=False) from exc

        out = _cap_and_redact(proc.stdout, proc.stderr)
        with self._lock:
            self._inject_output = out
            self._injected = True
        if proc.returncode != 0:
            with self._lock:
                self._error = f"inject_cmd exited with code {proc.returncode}"
            rec = self.revert()
            raise FaultError(
                f"inject_cmd exited with code {proc.returncode}",
                unreverted=rec.unreverted_fault,
            )

        timer = threading.Timer(self._spec.ttl_sec, self._on_ttl_expiry)
        timer.daemon = True
        with self._lock:
            self._ttl_timer = timer
        timer.start()

    def _on_ttl_expiry(self) -> None:
        try:
            self.revert()
        except FaultError:
            pass

    def revert(self) -> FaultRecord:
        with self._revert_lock:
            with self._lock:
                if self._ttl_timer is not None:
                    self._ttl_timer.cancel()
                    self._ttl_timer = None
                if not self._injected:
                    self._reverted = True
                    return self._record_locked()
                if self._reverted or self._unreverted:
                    return self._record_locked()

            try:
                proc = subprocess.run(
                    list(self._spec.revert_cmd),
                    shell=False,
                    capture_output=True,
                    text=True,
                    timeout=self._spec.command_timeout_sec,
                )
            except (subprocess.TimeoutExpired, OSError) as exc:
                out = ""
                if isinstance(exc, subprocess.TimeoutExpired):
                    out = _cap_and_redact(exc.stdout, exc.stderr)
                err_msg = redact_text(f"UNREVERTED_FAULT: revert_cmd failed: {exc}")
                with self._lock:
                    self._revert_output = out
                    self._unreverted = True
                    self._error = f"{self._error}; {err_msg}" if self._error else err_msg
                    return self._record_locked()

            out = _cap_and_redact(proc.stdout, proc.stderr)
            with self._lock:
                self._revert_output = out
                if proc.returncode != 0:
                    err_msg = f"UNREVERTED_FAULT: revert_cmd exited with code {proc.returncode}"
                    self._unreverted = True
                    self._error = f"{self._error}; {err_msg}" if self._error else err_msg
                else:
                    self._reverted = True
                return self._record_locked()

    def _record_locked(self) -> FaultRecord:
        return FaultRecord(
            driver="command",
            injected=self._injected,
            reverted=self._reverted,
            unreverted_fault=self._unreverted,
            inject_output=self._inject_output,
            revert_output=self._revert_output,
            error=self._error,
        )

    def status(self) -> FaultRecord:
        with self._lock:
            return self._record_locked()


def build_fault_driver(spec: FaultSpec, env_class: str, allow_fault_commands: bool) -> FaultDriver:
    if spec.driver == "command":
        return CommandFaultDriver(spec=spec, env_class=env_class, allow_fault_commands=allow_fault_commands)
    return NoopFaultDriver()
