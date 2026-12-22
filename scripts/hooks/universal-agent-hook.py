#!/usr/bin/env python3

from __future__ import annotations

import argparse
import importlib.util
import json
import os
import sys
from pathlib import Path

SCRIPT_DIR = Path(__file__).resolve().parent
_spec = importlib.util.spec_from_file_location(
    "check_arch_doc_sync", SCRIPT_DIR / "check-arch-doc-sync.py"
)
sync_checker = importlib.util.module_from_spec(_spec)
assert _spec and _spec.loader
_spec.loader.exec_module(sync_checker)

_review_spec = importlib.util.spec_from_file_location(
    "review_cycle", SCRIPT_DIR / "review-cycle.py"
)
review_cycle = importlib.util.module_from_spec(_review_spec)
assert _review_spec and _review_spec.loader
_review_spec.loader.exec_module(review_cycle)

_fetch_spec = importlib.util.spec_from_file_location(
    "agent_start_git_fetch", SCRIPT_DIR / "agent-start-git-fetch.py"
)
agent_start_fetch = importlib.util.module_from_spec(_fetch_spec)
assert _fetch_spec and _fetch_spec.loader
_fetch_spec.loader.exec_module(agent_start_fetch)

_cli_guard_spec = importlib.util.spec_from_file_location(
    "check_cluster_cli_guard", SCRIPT_DIR / "check-cluster-cli-guard.py"
)
cluster_cli_guard = importlib.util.module_from_spec(_cli_guard_spec)
assert _cli_guard_spec and _cli_guard_spec.loader
_cli_guard_spec.loader.exec_module(cluster_cli_guard)


def load_stdin_json() -> dict:
    try:
        if sys.stdin.isatty():
            return {}
        raw = sys.stdin.read().strip()
        if not raw:
            return {}
        return json.loads(raw)
    except Exception:
        return {}


def extract_command(payload: dict) -> str:
    tool_call = payload.get("toolCall")
    if isinstance(tool_call, dict):
        tc_args = tool_call.get("args")
        if isinstance(tc_args, dict):
            for key in ("CommandLine", "command", "cmd", "script"):
                val = tc_args.get(key)
                if isinstance(val, str) and val:
                    return val
    tool_input = payload.get("toolInput") or payload.get("tool_input") or {}
    if isinstance(tool_input, dict):
        for key in ("CommandLine", "command", "cmd", "script"):
            val = tool_input.get(key)
            if isinstance(val, str) and val:
                return val
    cmd = payload.get("command")
    return cmd if isinstance(cmd, str) else ""


def is_git_commit_command(cmd: str) -> bool:
    if not cmd:
        return False
    return "git commit" in cmd or "git-commit" in cmd


def print_allow(agent: str) -> None:
    print(json.dumps({} if agent == "claude" else {"decision": "allow"}))


def emit_block(agent: str, event: str, reason: str) -> int:
    if agent == "antigravity":
        if event == "PreToolUse":
            print(json.dumps({"decision": "deny", "reason": reason}))
        else:
            print(json.dumps({"decision": "continue", "reason": reason}))
        return 0

    if agent in ("claude", "codex", "grok", "cursor"):
        print(json.dumps({"decision": "block", "reason": reason}))
        return 2 if event == "PreToolUse" else 0

    print(json.dumps({"ok": False, "decision": "block", "reason": reason}))
    print(reason, file=sys.stderr)
    return 1


def run_session_start(agent: str) -> int:
    result = agent_start_fetch.fetch()
    message = str(result.get("message") or "")
    if not message or result.get("status") == "skipped":
        if agent == "antigravity":
            print(json.dumps({}))
        return 0

    if agent == "antigravity":
        print(
            json.dumps(
                {
                    "injectSteps": [
                        {
                            "systemMessage": {
                                "systemMessage": message,
                            }
                        }
                    ]
                }
            )
        )
    elif agent in ("claude", "codex", "grok"):
        print(
            json.dumps(
                {
                    "hookSpecificOutput": {
                        "hookEventName": "SessionStart",
                        "additionalContext": message,
                    }
                }
            )
        )
    elif agent == "cursor":
        print(json.dumps({"additional_context": message}))
    else:
        print(message)
    return 0


def main() -> int:
    parser = argparse.ArgumentParser(description="Universal multi-agent hook adapter.")
    parser.add_argument(
        "--agent",
        choices=["auto", "antigravity", "claude", "codex", "grok", "cursor", "generic"],
        default="auto",
    )
    parser.add_argument(
        "--event",
        choices=["auto", "SessionStart", "PreToolUse", "Stop"],
        default="auto",
    )
    args = parser.parse_args()

    payload = load_stdin_json()

    event = args.event
    if event == "auto":
        raw_event = (
            payload.get("hookEventName")
            or payload.get("hook_event_name")
            or payload.get("event")
            or "Stop"
        )
        normalized_event = str(raw_event).lower()
        if normalized_event in ("sessionstart", "session_start"):
            event = "SessionStart"
        elif normalized_event in ("pretooluse", "pre_tool_use", "beforeshellexecution"):
            event = "PreToolUse"
        else:
            event = "Stop"

    agent = args.agent
    if agent == "auto":
        if (
            "toolCall" in payload
            or "continuationActive" in payload
            or "hookEventName" in payload
            or "toolInput" in payload
            or "stopHookActive" in payload
        ):
            agent = "antigravity"
        elif "hook_event_name" in payload or "tool_input" in payload or "stop_hook_active" in payload:
            agent = "claude"
        else:
            agent = "generic"

    if event == "Stop" and (
        payload.get("continuationActive") is True
        or payload.get("stopHookActive") is True
        or payload.get("stop_hook_active") is True
    ):
        print_allow(agent)
        return 0

    if event == "SessionStart":
        return run_session_start(agent)

    arch_errors: list[str] = []
    review_errors: list[str] = []

    if event == "PreToolUse":
        cmd = extract_command(payload)
        allowed, cli_reason = cluster_cli_guard.check_command(cmd, os.environ)
        if not allowed:
            return emit_block(agent, event, cli_reason)
        if not is_git_commit_command(cmd):
            print_allow(agent)
            return 0

        if os.environ.get("SKIP_REVIEW_GATE") != "1" and "SKIP_REVIEW_GATE=1" not in cmd:
            override_receipt = os.environ.get("REVIEW_RECEIPT_PATH")
            receipt_path = Path(override_receipt) if override_receipt else review_cycle.get_receipt_path()
            force_changed = (
                [x.strip() for x in os.environ["REVIEW_FORCE_CHANGED"].split(",") if x.strip()]
                if "REVIEW_FORCE_CHANGED" in os.environ
                else None
            )
            force_diff = os.environ.get("REVIEW_FORCE_DIFF")
            ok, gate_errs = review_cycle.check_gate(
                "staged",
                receipt_path,
                diff_text_override=force_diff,
                changed_files_override=force_changed,
                require_pipeline=review_cycle.CODE_REVIEW_PIPELINE,
            )
            if not ok:
                review_errors.extend(gate_errs)
    else:
        arch_errors = sync_checker.check_static_invariants()
        arch_errors.extend(sync_checker.check_git_co_update("worktree"))

    if not arch_errors and not review_errors:
        print_allow(agent)
        return 0

    reason_parts: list[str] = []
    if arch_errors:
        reason_parts.append("[ARCH-DOC-SYNC REQUIRED] " + " | ".join(arch_errors))
    if review_errors:
        reason_parts.append("[REVIEW-CYCLE REQUIRED] " + " | ".join(review_errors))
    reason = " | ".join(reason_parts)

    return emit_block(agent, event, reason)


if __name__ == "__main__":
    sys.exit(main())
