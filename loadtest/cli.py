from __future__ import annotations

import argparse
import json
import os
import sys
from typing import Sequence

from loadtest.config import (
    ConfigError,
    load_scenario_spec,
    load_target_profile,
    redact_text,
    redact_value,
    validate_pair,
)
from loadtest.runner import EXIT_INVALID_RUN, EXIT_PASS, run_batch, run_serve
from loadtest.stats import WindowSnapshot


def _build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(prog="loadtest")
    sub = parser.add_subparsers(dest="command", required=True)

    for name in ("validate", "run", "serve"):
        sp = sub.add_parser(name)
        sp.add_argument("--profile", required=True)
        sp.add_argument("--spec", required=True)
        sp.add_argument("--url", default=None)
        sp.add_argument("--connect-host", default=None)
        if name in ("validate", "run"):
            sp.add_argument("--allow-fault-commands", action="store_true", default=False)
        if name == "run":
            sp.add_argument("--output-dir", default=None)
            sp.add_argument("--quiet", action="store_true", default=False)
        if name == "serve":
            sp.add_argument("--bind-host", default=os.environ.get("LOADTEST_BIND_HOST", "127.0.0.1"))
            sp.add_argument("--bind-port", type=int, default=None)
            sp.add_argument("--quiet", action="store_true", default=False)
    return parser


def _format_window_line(snap: WindowSnapshot) -> str:
    o = snap.outcomes
    return (
        f"[{snap.ts}] phase={snap.phase} offered={snap.offered} achieved={snap.achieved} "
        f"inflight={snap.inflight} p50={snap.p50_ms}ms p99={snap.p99_ms}ms "
        f"ok={o['ok']} 3xx={o['redirect_3xx']} 429={o['shed_429']} 503={o['shed_503']} "
        f"5xx={o['server_5xx']} timeout={o['timeout']} conn_err={o['conn_error']} drop={o['dropped_local']}"
    )


def main(argv: Sequence[str] | None = None) -> int:
    parser = _build_parser()
    try:
        args = parser.parse_args(argv)
    except SystemExit as exc:
        return EXIT_PASS if exc.code == 0 else EXIT_INVALID_RUN

    try:
        profile = load_target_profile(
            args.profile,
            base_url_override=args.url,
            connect_host_override=args.connect_host,
        )
        scenario = load_scenario_spec(args.spec)
        allow_faults = bool(getattr(args, "allow_fault_commands", False))
        validate_pair(profile, scenario, allow_fault_commands=allow_faults)

        if args.command == "validate":
            result = redact_value(
                {
                    "status": "valid",
                    "target": profile.name,
                    "env_class": profile.env_class,
                    "scenario": scenario.name,
                    "mode": scenario.mode,
                    "tier": scenario.tier,
                }
            )
            sys.stdout.write(json.dumps(result, sort_keys=True) + "\n")
            return EXIT_PASS

        if args.command == "run":
            out_dir = args.output_dir or os.environ.get("LOADTEST_OUTPUT_DIR")

            def _batch_tick(snap: WindowSnapshot) -> None:
                if not args.quiet:
                    sys.stderr.write(redact_text(_format_window_line(snap)) + "\n")
                    sys.stderr.flush()

            code, summary = run_batch(
                profile=profile,
                scenario=scenario,
                output_dir=out_dir,
                allow_fault_commands=allow_faults,
                on_window=_batch_tick,
            )
            if summary.get("unreverted_fault"):
                sys.stderr.write("UNREVERTED_FAULT: manual cleanup required for injected fault\n")
                sys.stderr.flush()
            for failure in summary.get("failures", []):
                if isinstance(failure, str) and failure.startswith("cannot write artifacts"):
                    sys.stderr.write(redact_text(f"error: {failure}") + "\n")
                    sys.stderr.flush()
            sys.stdout.write(json.dumps(redact_value(summary), sort_keys=True) + "\n")
            sys.stdout.flush()
            return code

        if args.command == "serve":
            raw_port = args.bind_port if args.bind_port is not None else int(os.environ.get("LOADTEST_BIND_PORT", "9108"))
            if raw_port < 0 or raw_port > 65535:
                raise ConfigError(f"Invalid bind port: {raw_port}")

            def _serve_tick(snap: WindowSnapshot) -> None:
                if not args.quiet:
                    sys.stdout.write(json.dumps(redact_value(snap.to_dict()), sort_keys=True) + "\n")
                    sys.stdout.flush()

            return run_serve(
                profile=profile,
                scenario=scenario,
                bind_host=args.bind_host,
                bind_port=raw_port,
                on_window=_serve_tick,
            )

        return EXIT_INVALID_RUN
    except (ConfigError, ValueError) as exc:
        sys.stderr.write(redact_text(f"error: {exc}") + "\n")
        sys.stderr.flush()
        return EXIT_INVALID_RUN
