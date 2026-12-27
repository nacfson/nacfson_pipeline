#!/usr/bin/env python3

from __future__ import annotations

import argparse
import json
import re
import subprocess
import sys
from pathlib import Path

REPO_ROOT = Path(__file__).resolve().parents[2]
HTML_REL_PATH = "docs/platform-architecture.html"
HTML_PATH = REPO_ROOT / HTML_REL_PATH

ARCH_WATCH_PREFIXES = (
    "deploy/",
    "clusters/",
    "gateway/",
    "services/",
    "contracts/",
    "docs/designs/",
    "docs/governance/CONSTITUTION.md",
    "scripts/ci/platform-preflight.py",
    "scripts/ci/render-invariants.py",
    "docs/reference/ARCHITECTURE.md",
    "docs/reference/DEPENDENCIES.md",
)

REQUIRED_TABS = (
    "id=\"tab-topology\"",
    "id=\"tab-flows\"",
    "id=\"tab-cni\"",
    "id=\"tab-authsim\"",
    "id=\"tab-dag\"",
    "id=\"tab-oss\"",
    "id=\"tab-budget\"",
    "id=\"tab-junior\"",
)

REQUIRED_FLOW_KEYS = (
    "oidc:",
    "vault:",
    "bootstrap:",
    "gitops:",
    "tls:",
    "cni:",
    "probes:",
)


def get_constitution_version() -> str | None:
    const_path = REPO_ROOT / "docs/governance/CONSTITUTION.md"
    if not const_path.exists():
        return None
    text = const_path.read_text(encoding="utf-8")
    m = re.search(r"\*\*Version\*\*:\s*([0-9]+\.[0-9]+\.[0-9]+)", text)
    return m.group(1) if m else None


def get_all_spec_files() -> list[tuple[str, str]]:
    designs_dir = REPO_ROOT / "docs/designs"
    if not designs_dir.exists():
        return []
    specs: list[tuple[str, str]] = []
    for entry in sorted(designs_dir.iterdir()):
        if entry.is_file() and entry.suffix == ".md":
            m = re.match(r"^spec(\d{3})-", entry.name)
            if m:
                specs.append((m.group(1), entry.name))
    return specs


def check_spec_registry_invariants() -> list[str]:
    errors: list[str] = []
    all_specs = get_all_spec_files()
    by_num: dict[str, list[str]] = {}
    for num, name in all_specs:
        by_num.setdefault(num, []).append(name)

    for num, names in sorted(by_num.items()):
        if len(names) > 1:
            joined = ", ".join(names)
            errors.append(
                f"Duplicate spec number 'spec{num}' in docs/designs/: {joined}."
            )

    sitemap_path = REPO_ROOT / "docs/designs/SITEMAP.md"
    if all_specs:
        if not sitemap_path.exists():
            errors.append("Missing docs/designs/SITEMAP.md spec registry.")
        else:
            sitemap_text = sitemap_path.read_text(encoding="utf-8")
            for _num, name in all_specs:
                if name not in sitemap_text:
                    errors.append(
                        f"docs/designs/{name} is not registered in docs/designs/SITEMAP.md."
                    )

    return errors


def get_spec_numbers() -> list[str]:
    designs_dir = REPO_ROOT / "docs/designs"
    if not designs_dir.exists():
        return []
    nums: set[str] = set()
    for entry in sorted(designs_dir.iterdir()):
        if entry.is_file() and entry.suffix == ".md" and not entry.name.endswith("-draft.md"):
            m = re.match(r"^spec(\d{3})-", entry.name)
            if m:
                nums.add(m.group(1))
    return sorted(nums)


def get_flux_layer_names() -> list[str]:
    layers_file = REPO_ROOT / "clusters/gke/layers.yaml"
    if not layers_file.exists():
        return []
    text = layers_file.read_text(encoding="utf-8")
    names = []
    for doc in text.split("---"):
        if "kind: Kustomization" in doc and "kustomize.toolkit.fluxcd.io" in doc:
            m = re.search(r"metadata:\s*\n\s*name:\s*([a-z0-9-]+)", doc)
            if m:
                names.append(m.group(1))
    return names


def get_gke_allocatable() -> tuple[str, str] | None:
    cap_file = REPO_ROOT / "clusters/gke/capacity.yaml"
    if not cap_file.exists():
        return None
    text = cap_file.read_text(encoding="utf-8")
    m = re.search(
        r"^allocatable:\s*\n\s*cpuMillicores:\s*([0-9]+)\s*\n\s*memoryMib:\s*([0-9]+)",
        text,
        re.MULTILINE,
    )
    if not m:
        return None
    return m.group(1), m.group(2)


def check_static_invariants() -> list[str]:
    errors: list[str] = []
    if not HTML_PATH.exists():
        return [f"Missing canonical handbook: {HTML_REL_PATH}"]

    html = HTML_PATH.read_text(encoding="utf-8")

    version = get_constitution_version()
    if version and f"v{version}" not in html:
        errors.append(
            f"{HTML_REL_PATH} is missing current Constitution version 'v{version}' "
            f"(from docs/governance/CONSTITUTION.md)."
        )

    errors.extend(check_spec_registry_invariants())

    for spec_num in get_spec_numbers():
        if f"Spec {spec_num}" not in html and f"Specs 001–{spec_num}" not in html:
            errors.append(
                f"{HTML_REL_PATH} does not reference 'Spec {spec_num}' from docs/designs/spec{spec_num}-*.md."
            )

    for layer in get_flux_layer_names():
        if f"'{layer}'" not in html and f"selectDagLayer('{layer}')" not in html:
            errors.append(
                f"{HTML_REL_PATH} DAG_LAYERS is missing Flux Kustomization layer '{layer}' "
                f"(defined in clusters/gke/layers.yaml)."
            )

    for tab_marker in REQUIRED_TABS:
        if tab_marker not in html:
            errors.append(f"{HTML_REL_PATH} is missing required interactive tab {tab_marker}.")

    for flow_key in REQUIRED_FLOW_KEYS:
        if flow_key not in html:
            errors.append(f"{HTML_REL_PATH} FLOWS object is missing flow '{flow_key}'.")

    alloc = get_gke_allocatable()
    if alloc:
        cpu_m, mem_mi = alloc
        if cpu_m not in html or mem_mi not in html:
            errors.append(
                f"{HTML_REL_PATH} budget calculator does not match GKE allocatable "
                f"({cpu_m}m CPU / {mem_mi} MiB from clusters/gke/capacity.yaml)."
            )

    return errors


def get_changed_files(mode: str, base: str = "origin/main") -> list[str]:
    try:
        if mode == "staged":
            out = subprocess.check_output(
                ["git", "diff", "--cached", "--name-only"],
                cwd=REPO_ROOT,
                text=True,
                stderr=subprocess.DEVNULL,
            )
            return [line.strip() for line in out.splitlines() if line.strip()]
        if mode == "branch":
            out = subprocess.check_output(
                ["git", "diff", "--name-only", f"{base}...HEAD"],
                cwd=REPO_ROOT,
                text=True,
                stderr=subprocess.DEVNULL,
            )
            return [line.strip() for line in out.splitlines() if line.strip()]
        if mode == "worktree":
            out = subprocess.check_output(
                ["git", "status", "--porcelain"],
                cwd=REPO_ROOT,
                text=True,
                stderr=subprocess.DEVNULL,
            )
            files = []
            for line in out.splitlines():
                if len(line) > 3:
                    path_part = line[3:].strip()
                    if " -> " in path_part:
                        path_part = path_part.split(" -> ", 1)[1]
                    files.append(path_part)
            return files
    except Exception:
        return []
    return []


def is_arch_affecting(rel_path: str) -> bool:
    if rel_path.startswith("docs/designs/") and rel_path.endswith("-draft.md"):
        return False
    for prefix in ARCH_WATCH_PREFIXES:
        if rel_path == prefix or rel_path.startswith(prefix):
            return True
    return False


def check_git_co_update(mode: str, base: str = "origin/main") -> list[str]:
    changed = get_changed_files(mode, base=base)
    if not changed:
        return []

    arch_touched = [f for f in changed if is_arch_affecting(f)]
    if arch_touched and HTML_REL_PATH not in changed:
        sample = ", ".join(arch_touched[:5])
        more = f" (+{len(arch_touched) - 5} more)" if len(arch_touched) > 5 else ""
        stage_hint = (
            f"Update and `git add {HTML_REL_PATH}` before committing."
            if mode == "staged"
            else f"Update `{HTML_REL_PATH}` to reflect your changes before finishing."
        )
        return [
            f"Architecture-affecting files were modified ({sample}{more}) "
            f"without updating `{HTML_REL_PATH}`. {stage_hint}"
        ]
    return []


def main() -> int:
    parser = argparse.ArgumentParser(description="Verify docs/platform-architecture.html synchronization.")
    parser.add_argument(
        "--staged",
        action="store_true",
        help="Check Git staged index for co-updates (used by .githooks/pre-commit).",
    )
    parser.add_argument(
        "--worktree",
        action="store_true",
        help="Check Git working tree + index for co-updates (used by AI agent Stop hooks).",
    )
    parser.add_argument(
        "--branch",
        action="store_true",
        help="Check committed branch diff against --base for co-updates (used by CI).",
    )
    parser.add_argument(
        "--base",
        default="origin/main",
        help="Base git ref for --branch diff (default: origin/main).",
    )
    parser.add_argument(
        "--json",
        action="store_true",
        help="Output result as JSON.",
    )
    args = parser.parse_args()

    errors = check_static_invariants()
    if args.staged:
        errors.extend(check_git_co_update("staged"))
    elif args.branch:
        errors.extend(check_git_co_update("branch", base=args.base))
    elif args.worktree:
        errors.extend(check_git_co_update("worktree"))

    if args.json:
        print(json.dumps({"ok": len(errors) == 0, "errors": errors}, indent=2))
    else:
        if errors:
            print("[ARCH-DOC-SYNC FAILED]", file=sys.stderr)
            for err in errors:
                print(f"  - {err}", file=sys.stderr)
        else:
            print("[ARCH-DOC-SYNC PASS] docs/platform-architecture.html is synchronized.")

    return 1 if errors else 0


if __name__ == "__main__":
    sys.exit(main())
