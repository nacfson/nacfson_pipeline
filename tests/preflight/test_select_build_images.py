#!/usr/bin/env python3

from __future__ import annotations

from collections import deque
import importlib.util
import io
import json
import os
from pathlib import Path
import re
import subprocess
import sys
import tempfile
import unittest
from contextlib import redirect_stderr, redirect_stdout
import yaml

REPO_ROOT = Path(__file__).resolve().parents[2]
SCRIPT_PATH = REPO_ROOT / "scripts" / "ci" / "select-build-images.py"
WORKFLOW_PATH = REPO_ROOT / ".github" / "workflows" / "build-images.yaml"

_SPEC = importlib.util.spec_from_file_location("select_build_images", SCRIPT_PATH)
assert _SPEC is not None and _SPEC.loader is not None
selector = importlib.util.module_from_spec(_SPEC)
_SPEC.loader.exec_module(selector)


def _selected_names(changed_files: list[str]) -> list[str]:
    entries = selector.select_images(event="push", changed_files=changed_files)
    return [entry["image_name"] for entry in entries]


def _module_name(go_mod_path: Path) -> str:
    for line in go_mod_path.read_text(encoding="utf-8").splitlines():
        parts = line.strip().split()
        if len(parts) >= 2 and parts[0] == "module":
            return parts[1]
    raise AssertionError(f"Missing module declaration in {go_mod_path}")


def _package_imports(pkg_dir: Path, mod_name: str, mod_rel: str) -> set[str]:
    imports: set[str] = set()
    prefix = f"{mod_name}/"
    for go_file in pkg_dir.glob("*.go"):
        if go_file.name.endswith("_test.go"):
            continue
        text = go_file.read_text(encoding="utf-8")
        for imp in re.findall(r'"([^"]+)"', text):
            if imp.startswith(prefix):
                rel = imp[len(prefix) :]
                imports.add(f"{mod_rel}/{rel}")
    return imports


def _transitive_packages(cmd_pkg: str, mod_rel: str) -> set[str]:
    mod_dir = REPO_ROOT / mod_rel
    mod_name = _module_name(mod_dir / "go.mod")
    visited: set[str] = set()
    queue: deque[str] = deque([cmd_pkg])
    while queue:
        pkg = queue.popleft()
        if pkg in visited:
            continue
        visited.add(pkg)
        pkg_dir = REPO_ROOT / pkg
        if not pkg_dir.is_dir():
            continue
        for imported in _package_imports(pkg_dir, mod_name, mod_rel):
            if imported not in visited:
                queue.append(imported)
    return visited


class SelectBuildImagesTests(unittest.TestCase):
    def test_all_service_and_gateway_dockerfiles_are_registered(self):
        on_disk = {
            path.relative_to(REPO_ROOT).as_posix()
            for root_name in ("gateway", "services")
            for path in (REPO_ROOT / root_name).rglob("Dockerfile*")
            if path.is_file()
        }
        registered = {img["dockerfile"] for img in selector.IMAGES}
        self.assertEqual(on_disk, registered)

    def test_transitive_go_imports_are_covered_by_watch_paths(self):
        for img in selector.IMAGES:
            with self.subTest(image=img["image_name"]):
                closure = _transitive_packages(img["cmd_pkg"], img["context"])
                for pkg in sorted(closure):
                    self.assertTrue(
                        any(
                            selector.matches_watch_path(f"{pkg}/main.go", watch)
                            for watch in img["watch_paths"]
                        ),
                        f"{img['image_name']} missing watch_paths entry for {pkg}",
                    )

    def test_workflow_trigger_parity_and_wiring(self):
        workflow = yaml.safe_load(WORKFLOW_PATH.read_text(encoding="utf-8"))
        self.assertEqual(workflow["permissions"], {"contents": "read"})
        on_block = workflow.get("on") if "on" in workflow else workflow.get(True)
        self.assertIsInstance(on_block, dict)
        push_block = on_block["push"]
        self.assertEqual(push_block["branches"], ["main"])
        push_paths = set(push_block["paths"])
        for img in selector.IMAGES:
            self.assertIn(f"{img['context']}/**", push_paths)
        self.assertIn("scripts/ci/select-build-images.py", push_paths)
        self.assertIn(".github/workflows/build-images.yaml", push_paths)

        jobs = workflow["jobs"]
        detect_job = jobs["detect"]
        self.assertEqual(
            set(detect_job["outputs"].keys()),
            {"matrix", "has_images", "selected"},
        )
        checkout_step = detect_job["steps"][0]
        self.assertEqual(checkout_step["with"]["fetch-depth"], 0)
        self.assertIs(checkout_step["with"]["persist-credentials"], False)
        select_step = detect_job["steps"][1]
        self.assertEqual(
            set(select_step["env"].keys()),
            {"EVENT_NAME", "BEFORE_SHA", "AFTER_SHA", "INPUT_IMAGE"},
        )
        self.assertNotIn("${{", select_step["run"])

        build_job = jobs["build-and-push"]
        self.assertEqual(build_job["needs"], "detect")
        self.assertEqual(build_job["if"], "needs.detect.outputs.has_images == 'true'")
        self.assertEqual(
            build_job["permissions"],
            {"contents": "read", "packages": "write"},
        )
        self.assertEqual(
            build_job["strategy"]["matrix"],
            "${{ fromJson(needs.detect.outputs.matrix) }}",
        )

    def test_pr_195_test_only_change_selects_no_images(self):
        self.assertEqual(
            _selected_names(["services/wg-slot-agent/internal/wg/config_test.go"]),
            [],
        )

    def test_pr_212_notify_proxy_and_openbao_select_ai_and_notify_proxies(self):
        self.assertEqual(
            _selected_names(
                [
                    "services/vault-proxies/cmd/notify-proxy/server.go",
                    "services/vault-proxies/internal/openbao/openbao.go",
                    "services/error-pipeline/internal/opsrelay/status_test.go",
                ]
            ),
            ["vault-ai-proxy", "vault-notify-proxy"],
        )

    def test_pr_232_blog_content_mirror_only(self):
        self.assertEqual(
            _selected_names(
                [
                    ".github/workflows/build-images.yaml",
                    "services/blog-content-mirror/Dockerfile",
                    "services/blog-content-mirror/cmd/blog-content-mirror/main.go",
                ]
            ),
            ["blog-content-mirror"],
        )

    def test_status_page_only_and_embedded_template(self):
        self.assertEqual(
            _selected_names(
                [
                    "services/status-page/internal/web/templates/index.html",
                    "services/status-page/internal/status/evaluator_test.go",
                ]
            ),
            ["status-page"],
        )
        self.assertEqual(
            _selected_names(
                [
                    "services/status-page/internal/status/evaluator_test.go",
                ]
            ),
            [],
        )

    def test_pr_184_error_detector_and_ops_relay_only(self):
        self.assertEqual(
            _selected_names(
                [
                    "services/error-pipeline/cmd/error-detector/main.go",
                    "services/error-pipeline/cmd/ops-relay/main.go",
                    "services/error-pipeline/internal/opsrelay/state.go",
                ]
            ),
            ["error-detector", "ops-relay"],
        )

    def test_individual_and_shared_module_paths(self):
        self.assertEqual(
            _selected_names(["services/error-pipeline/internal/conform/conform.go"]),
            ["logcheck"],
        )
        self.assertEqual(
            _selected_names(["services/error-pipeline/internal/redact/redact.go"]),
            ["error-detector", "ops-relay", "logcheck"],
        )
        self.assertEqual(
            _selected_names(["services/error-pipeline/internal/notify/testdata/notification.json"]),
            [],
        )
        self.assertEqual(
            _selected_names(["gateway/pkg/projectauth/middleware.go"]),
            [],
        )
        self.assertEqual(
            _selected_names(["gateway/internal/auth/handler.go"]),
            ["platform-auth-gateway"],
        )
        self.assertEqual(
            _selected_names(["services/vault-proxies/cmd/db-proxy/main.go"]),
            ["vault-db-proxy"],
        )
        self.assertEqual(
            _selected_names(["services/vault-proxies/go.mod"]),
            ["vault-db-proxy", "vault-ai-proxy", "vault-notify-proxy"],
        )

    def test_workflow_dispatch_selection_and_validation(self):
        all_names = [img["image_name"] for img in selector.IMAGES]
        self.assertEqual(
            [e["image_name"] for e in selector.select_images("workflow_dispatch", None, "")],
            all_names,
        )
        self.assertEqual(
            [
                e["image_name"]
                for e in selector.select_images(
                    "workflow_dispatch", None, "blog-content-mirror"
                )
            ],
            ["blog-content-mirror"],
        )
        self.assertEqual(
            [
                e["image_name"]
                for e in selector.select_images(
                    "workflow_dispatch", None, "status-page"
                )
            ],
            ["status-page"],
        )
        with self.assertRaises(ValueError):
            selector.select_images("workflow_dispatch", None, "unknown-img")

        proc = subprocess.run(
            [
                sys.executable,
                str(SCRIPT_PATH),
                "--event",
                "workflow_dispatch",
                "--image",
                "unknown-img",
            ],
            capture_output=True,
            text=True,
        )
        self.assertNotEqual(proc.returncode, 0)
        self.assertIn("unknown-img", proc.stderr)

    def test_push_zero_or_unknown_before_sha_falls_back_to_all(self):
        all_names = [img["image_name"] for img in selector.IMAGES]
        for bad_sha in (selector.ZERO_SHA, "", "deadbeef" * 5):
            with self.subTest(before=bad_sha):
                files, fallback = selector.changed_files_from_git(
                    bad_sha, "HEAD", REPO_ROOT
                )
                self.assertEqual(files, [])
                self.assertTrue(fallback)
                selected = selector.select_images(
                    event="push", changed_files=files, fallback_all=fallback
                )
                self.assertEqual([e["image_name"] for e in selected], all_names)

    def test_github_output_non_empty_and_empty(self):
        with tempfile.TemporaryDirectory() as tmpdir:
            non_empty_out = Path(tmpdir) / "out_nonempty.txt"
            buf_out, buf_err = io.StringIO(), io.StringIO()
            with redirect_stdout(buf_out), redirect_stderr(buf_err):
                rc = selector.main(
                    [
                        "--event",
                        "push",
                        "--changed-file",
                        "gateway/internal/auth/handler.go",
                        "--github-output",
                        str(non_empty_out),
                    ]
                )
            self.assertEqual(rc, 0)
            lines = non_empty_out.read_text(encoding="utf-8").splitlines()
            expected_matrix = json.dumps(
                {
                    "include": [
                        {
                            "name": "platform-auth-gateway",
                            "context": "gateway",
                            "dockerfile": "gateway/Dockerfile",
                            "image_name": "platform-auth-gateway",
                        }
                    ]
                },
                separators=(",", ":"),
            )
            self.assertEqual(
                lines,
                [
                    f"matrix={expected_matrix}",
                    "has_images=true",
                    "selected=platform-auth-gateway",
                ],
            )
            self.assertEqual(json.loads(buf_out.getvalue()), json.loads(expected_matrix))

            empty_out = Path(tmpdir) / "out_empty.txt"
            buf_out, buf_err = io.StringIO(), io.StringIO()
            with redirect_stdout(buf_out), redirect_stderr(buf_err):
                rc = selector.main(
                    [
                        "--event",
                        "push",
                        "--changed-file",
                        "services/wg-slot-agent/internal/wg/config_test.go",
                        "--github-output",
                        str(empty_out),
                    ]
                )
            self.assertEqual(rc, 0)
            self.assertEqual(
                empty_out.read_text(encoding="utf-8").splitlines(),
                [
                    'matrix={"include":[]}',
                    "has_images=false",
                    "selected=",
                ],
            )

    def test_git_diff_no_renames_emits_source_and_dest_paths(self):
        with tempfile.TemporaryDirectory() as tmpdir:
            repo = Path(tmpdir)
            env = {
                **os.environ,
                "GIT_TERMINAL_PROMPT": "0",
                "GIT_CONFIG_GLOBAL": "/dev/null",
                "GIT_CONFIG_SYSTEM": "/dev/null",
            }
            subprocess.run(["git", "init", "-q"], cwd=repo, env=env, check=True)
            subprocess.run(
                ["git", "config", "user.name", "Test User"],
                cwd=repo,
                env=env,
                check=True,
            )
            subprocess.run(
                ["git", "config", "user.email", "test@example.com"],
                cwd=repo,
                env=env,
                check=True,
            )
            src_file = repo / "gateway" / "internal" / "auth" / "extra.go"
            src_file.parent.mkdir(parents=True, exist_ok=True)
            src_file.write_text(
                "package auth\n\nconst Marker = \"rename-test-content-1234567890\"\n",
                encoding="utf-8",
            )
            subprocess.run(
                ["git", "add", "gateway/internal/auth/extra.go"],
                cwd=repo,
                env=env,
                check=True,
            )
            subprocess.run(
                ["git", "commit", "-q", "-m", "add extra"],
                cwd=repo,
                env=env,
                check=True,
            )
            (repo / "docs").mkdir(parents=True, exist_ok=True)
            subprocess.run(
                ["git", "mv", "gateway/internal/auth/extra.go", "docs/moved.txt"],
                cwd=repo,
                env=env,
                check=True,
            )
            subprocess.run(
                ["git", "commit", "-q", "-m", "move extra out of watch_paths"],
                cwd=repo,
                env=env,
                check=True,
            )
            files, fallback = selector.changed_files_from_git("HEAD~1", "HEAD", repo)
            self.assertFalse(fallback)
            self.assertEqual(
                sorted(files),
                ["docs/moved.txt", "gateway/internal/auth/extra.go"],
            )
            selected = selector.select_images(
                event="push", changed_files=files, fallback_all=fallback
            )
            self.assertEqual(
                [e["image_name"] for e in selected],
                ["platform-auth-gateway"],
            )


if __name__ == "__main__":
    unittest.main()
