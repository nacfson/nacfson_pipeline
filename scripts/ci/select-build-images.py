#!/usr/bin/env python3

from __future__ import annotations

import argparse
import json
import subprocess
import sys
from pathlib import Path, PurePosixPath

ZERO_SHA = "0" * 40

IMAGES: tuple[dict, ...] = (
    {
        "name": "vault-db-proxy",
        "context": "services/vault-proxies",
        "dockerfile": "services/vault-proxies/Dockerfile.db-proxy",
        "image_name": "vault-db-proxy",
        "cmd_pkg": "services/vault-proxies/cmd/db-proxy",
        "watch_paths": (
            "services/vault-proxies/Dockerfile.db-proxy",
            "services/vault-proxies/go.mod",
            "services/vault-proxies/go.sum",
            "services/vault-proxies/cmd/db-proxy/",
        ),
    },
    {
        "name": "vault-ai-proxy",
        "context": "services/vault-proxies",
        "dockerfile": "services/vault-proxies/Dockerfile.ai-proxy",
        "image_name": "vault-ai-proxy",
        "cmd_pkg": "services/vault-proxies/cmd/ai-proxy",
        "watch_paths": (
            "services/vault-proxies/Dockerfile.ai-proxy",
            "services/vault-proxies/go.mod",
            "services/vault-proxies/go.sum",
            "services/vault-proxies/cmd/ai-proxy/",
            "services/vault-proxies/internal/openbao/",
            "services/vault-proxies/internal/podid/",
        ),
    },
    {
        "name": "vault-notify-proxy",
        "context": "services/vault-proxies",
        "dockerfile": "services/vault-proxies/Dockerfile.notify-proxy",
        "image_name": "vault-notify-proxy",
        "cmd_pkg": "services/vault-proxies/cmd/notify-proxy",
        "watch_paths": (
            "services/vault-proxies/Dockerfile.notify-proxy",
            "services/vault-proxies/go.mod",
            "services/vault-proxies/go.sum",
            "services/vault-proxies/cmd/notify-proxy/",
            "services/vault-proxies/internal/openbao/",
            "services/vault-proxies/internal/podid/",
        ),
    },
    {
        "name": "error-detector",
        "context": "services/error-pipeline",
        "dockerfile": "services/error-pipeline/Dockerfile.error-detector",
        "image_name": "error-detector",
        "cmd_pkg": "services/error-pipeline/cmd/error-detector",
        "watch_paths": (
            "services/error-pipeline/Dockerfile.error-detector",
            "services/error-pipeline/go.mod",
            "services/error-pipeline/go.sum",
            "services/error-pipeline/cmd/error-detector/",
            "services/error-pipeline/internal/classify/",
            "services/error-pipeline/internal/detector/",
            "services/error-pipeline/internal/fingerprint/",
            "services/error-pipeline/internal/group/",
            "services/error-pipeline/internal/kafka/",
            "services/error-pipeline/internal/kafkaclient/",
            "services/error-pipeline/internal/notify/",
            "services/error-pipeline/internal/redact/",
            "services/error-pipeline/internal/state/",
            "services/error-pipeline/internal/vlogs/",
        ),
    },
    {
        "name": "ops-relay",
        "context": "services/error-pipeline",
        "dockerfile": "services/error-pipeline/Dockerfile.ops-relay",
        "image_name": "ops-relay",
        "cmd_pkg": "services/error-pipeline/cmd/ops-relay",
        "watch_paths": (
            "services/error-pipeline/Dockerfile.ops-relay",
            "services/error-pipeline/go.mod",
            "services/error-pipeline/go.sum",
            "services/error-pipeline/cmd/ops-relay/",
            "services/error-pipeline/internal/classify/",
            "services/error-pipeline/internal/fingerprint/",
            "services/error-pipeline/internal/group/",
            "services/error-pipeline/internal/kafkaclient/",
            "services/error-pipeline/internal/notify/",
            "services/error-pipeline/internal/opsrelay/",
            "services/error-pipeline/internal/redact/",
        ),
    },
    {
        "name": "logcheck",
        "context": "services/error-pipeline",
        "dockerfile": "services/error-pipeline/Dockerfile.logcheck",
        "image_name": "logcheck",
        "cmd_pkg": "services/error-pipeline/cmd/logcheck",
        "watch_paths": (
            "services/error-pipeline/Dockerfile.logcheck",
            "services/error-pipeline/go.mod",
            "services/error-pipeline/go.sum",
            "services/error-pipeline/cmd/logcheck/",
            "services/error-pipeline/internal/classify/",
            "services/error-pipeline/internal/conform/",
            "services/error-pipeline/internal/redact/",
        ),
    },
    {
        "name": "wg-slot-agent",
        "context": "services/wg-slot-agent",
        "dockerfile": "services/wg-slot-agent/Dockerfile",
        "image_name": "wg-slot-agent",
        "cmd_pkg": "services/wg-slot-agent/cmd/wg-slot-agent",
        "watch_paths": (
            "services/wg-slot-agent/Dockerfile",
            "services/wg-slot-agent/go.mod",
            "services/wg-slot-agent/go.sum",
            "services/wg-slot-agent/cmd/wg-slot-agent/",
            "services/wg-slot-agent/internal/kube/",
            "services/wg-slot-agent/internal/metrics/",
            "services/wg-slot-agent/internal/slots/",
            "services/wg-slot-agent/internal/wg/",
        ),
    },
    {
        "name": "blog-content-mirror",
        "context": "services/blog-content-mirror",
        "dockerfile": "services/blog-content-mirror/Dockerfile",
        "image_name": "blog-content-mirror",
        "cmd_pkg": "services/blog-content-mirror/cmd/blog-content-mirror",
        "watch_paths": (
            "services/blog-content-mirror/Dockerfile",
            "services/blog-content-mirror/go.mod",
            "services/blog-content-mirror/go.sum",
            "services/blog-content-mirror/cmd/blog-content-mirror/",
            "services/blog-content-mirror/internal/mirror/",
        ),
    },
    {
        "name": "status-page",
        "context": "services/status-page",
        "dockerfile": "services/status-page/Dockerfile",
        "image_name": "status-page",
        "cmd_pkg": "services/status-page/cmd/status-page",
        "watch_paths": (
            "services/status-page/Dockerfile",
            "services/status-page/go.mod",
            "services/status-page/cmd/status-page/",
            "services/status-page/internal/kube/",
            "services/status-page/internal/status/",
            "services/status-page/internal/store/",
            "services/status-page/internal/web/",
        ),
    },
    {
        "name": "platform-auth-gateway",
        "context": "gateway",
        "dockerfile": "gateway/Dockerfile",
        "image_name": "platform-auth-gateway",
        "cmd_pkg": "gateway/cmd/gateway",
        "watch_paths": (
            "gateway/Dockerfile",
            "gateway/go.mod",
            "gateway/go.sum",
            "gateway/cmd/gateway/",
            "gateway/internal/auth/",
            "gateway/internal/config/",
            "gateway/internal/keycloak/",
        ),
    },
)


def normalize_path(path: str) -> str:
    clean = path.strip().replace("\\", "/")
    while clean.startswith("./"):
        clean = clean[2:]
    return clean


def is_ignored_path(path: str) -> bool:
    norm = normalize_path(path)
    if not norm:
        return True
    posix = PurePosixPath(norm)
    if posix.name == ".DS_Store":
        return True
    if norm.endswith("_test.go") or norm.endswith(".md"):
        return True
    if "testdata" in posix.parts:
        return True
    return False


def matches_watch_path(changed: str, watch: str) -> bool:
    norm_changed = normalize_path(changed)
    if not norm_changed:
        return False
    if watch.endswith("/"):
        return norm_changed.startswith(watch)
    return norm_changed == watch


def matrix_entry(img: dict) -> dict:
    return {
        "name": img["name"],
        "context": img["context"],
        "dockerfile": img["dockerfile"],
        "image_name": img["image_name"],
    }


def select_images(
    event: str,
    changed_files: list[str] | None,
    requested_image: str = "",
    fallback_all: bool = False,
) -> list[dict]:
    if event == "workflow_dispatch":
        req = requested_image.strip()
        if not req:
            return [matrix_entry(img) for img in IMAGES]
        for img in IMAGES:
            if img["image_name"] == req:
                return [matrix_entry(img)]
        valid = ", ".join(img["image_name"] for img in IMAGES)
        raise ValueError(f"Unknown image {req!r}; valid images: {valid}")

    if fallback_all:
        return [matrix_entry(img) for img in IMAGES]

    relevant = [
        norm
        for path in (changed_files or [])
        if (norm := normalize_path(path)) and not is_ignored_path(norm)
    ]
    return [
        matrix_entry(img)
        for img in IMAGES
        if any(
            matches_watch_path(path, watch)
            for path in relevant
            for watch in img["watch_paths"]
        )
    ]


def _commit_exists(ref: str, repo_root: Path) -> bool:
    proc = subprocess.run(
        ["git", "rev-parse", "--verify", "--quiet", f"{ref}^{{commit}}"],
        cwd=repo_root,
        capture_output=True,
        text=True,
    )
    return proc.returncode == 0


def changed_files_from_git(
    before: str, after: str, repo_root: Path
) -> tuple[list[str], bool]:
    before_ref = (before or "").strip()
    after_ref = (after or "").strip()
    if (
        not before_ref
        or before_ref == ZERO_SHA
        or not after_ref
        or before_ref.startswith("-")
        or after_ref.startswith("-")
    ):
        return ([], True)
    if not _commit_exists(before_ref, repo_root) or not _commit_exists(
        after_ref, repo_root
    ):
        return ([], True)
    proc = subprocess.run(
        [
            "git",
            "diff",
            "--no-renames",
            "--name-only",
            "--diff-filter=ACDMRTUXB",
            before_ref,
            after_ref,
            "--",
        ],
        cwd=repo_root,
        capture_output=True,
        text=True,
    )
    if proc.returncode != 0:
        return ([], True)
    files = [line for line in proc.stdout.splitlines() if line.strip()]
    return (files, False)


def parse_args(argv: list[str] | None = None) -> argparse.Namespace:
    parser = argparse.ArgumentParser()
    parser.add_argument(
        "--event",
        required=True,
        choices=["push", "workflow_dispatch"],
    )
    parser.add_argument("--before", default="")
    parser.add_argument("--after", default="HEAD")
    parser.add_argument("--image", default="")
    parser.add_argument("--changed-file", action="append", default=None)
    parser.add_argument(
        "--repo-root",
        type=Path,
        default=Path(__file__).resolve().parents[2],
    )
    parser.add_argument("--github-output", type=Path, default=None)
    return parser.parse_args(argv)


def main(argv: list[str] | None = None) -> int:
    args = parse_args(argv)
    changed_files: list[str] | None = None
    fallback_all = False

    if args.event != "workflow_dispatch":
        if args.changed_file is not None:
            changed_files = args.changed_file
        else:
            changed_files, fallback_all = changed_files_from_git(
                args.before, args.after, args.repo_root
            )

    try:
        selected = select_images(
            event=args.event,
            changed_files=changed_files,
            requested_image=args.image,
            fallback_all=fallback_all,
        )
    except ValueError as exc:
        print(str(exc), file=sys.stderr)
        return 1

    matrix_json = json.dumps({"include": selected}, separators=(",", ":"))
    selected_names = ",".join(entry["image_name"] for entry in selected)
    has_images = "true" if selected else "false"

    if args.github_output is not None:
        with args.github_output.open("a", encoding="utf-8") as fh:
            fh.write(f"matrix={matrix_json}\n")
            fh.write(f"has_images={has_images}\n")
            fh.write(f"selected={selected_names}\n")

    print(
        f"Selected images ({len(selected)}): {selected_names or 'none'}"
        + (" [fallback_all]" if fallback_all and args.event != "workflow_dispatch" else ""),
        file=sys.stderr,
    )
    print(matrix_json)
    return 0


if __name__ == "__main__":
    sys.exit(main())
