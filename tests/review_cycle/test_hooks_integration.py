import json
import os
import subprocess
import tempfile
import unittest
from pathlib import Path

ROOT = Path(__file__).resolve().parents[2]
HOOK_SCRIPT = ROOT / "scripts" / "hooks" / "universal-agent-hook.py"


class TestHooksIntegration(unittest.TestCase):
    def test_hook_allows_clean_worktree(self):
        proc = subprocess.run(
            ["python3", str(HOOK_SCRIPT), "--agent", "antigravity", "--event", "PreToolUse"],
            input=json.dumps({"toolCall": {"name": "run_command", "args": {"CommandLine": "git status"}}}),
            text=True,
            capture_output=True,
            cwd=ROOT,
            check=False,
        )
        self.assertEqual(proc.returncode, 0)
        data = json.loads(proc.stdout.strip())
        self.assertEqual(data["decision"], "allow")
        self.assertNotIn("systemMessage", data)

    def test_hook_blocks_git_commit_when_staged_receipt_missing(self):
        with tempfile.TemporaryDirectory() as tmp:
            env = dict(os.environ, REVIEW_RECEIPT_PATH=str(Path(tmp) / "missing.json"), REVIEW_FORCE_CHANGED="scripts/hooks/review-cycle.py", REVIEW_FORCE_DIFF="+x\n")
            proc = subprocess.run(
                ["python3", str(HOOK_SCRIPT), "--agent", "antigravity", "--event", "PreToolUse"],
                input=json.dumps({"toolCall": {"name": "run_command", "args": {"CommandLine": "git commit -m 'test'"}}}),
                text=True,
                capture_output=True,
                cwd=ROOT,
                env=env,
                check=False,
            )
            data = json.loads(proc.stdout.strip())
            self.assertEqual(data["decision"], "deny")
            self.assertNotIn("systemMessage", data)
            self.assertIn("REVIEW-CYCLE", data["reason"])
            self.assertIn("code-review skill", data["reason"])
            self.assertNotIn("record-receipt", data["reason"])

    def test_precommit_calls_review_cycle_check_gate(self):
        pc_text = (ROOT / ".githooks/pre-commit").read_text(encoding="utf-8")
        self.assertIn("review-cycle.py check-gate --scope staged", pc_text)
        self.assertIn("--require-pipeline code-review", pc_text)
        self.assertIn(".agents/skills/code-review/SKILL.md", pc_text)
        self.assertNotIn("record-receipt", pc_text)
        self.assertIn("SKIP_REVIEW_GATE", pc_text)

    def test_secret_scan_ignores_alg_none_example_and_keeps_real_jwt(self):
        import re

        pc_text = (ROOT / ".githooks/pre-commit").read_text(encoding="utf-8")
        found = re.search(
            r'check_pattern "Raw JWT Token" "([^"]+)" "([^"]+)"',
            pc_text,
        )
        self.assertIsNotNone(found)
        jwt, ignore = found.group(1), found.group(2)
        fake = "eyJhbGciOiJub25lIn0.eyJzdWIiOiJwcm9qZWN0OnBuOndvcmtsb2FkOmJhY2tlbmQifQ.invalidsig"
        real = "eyJhbGciOiJIUzI1NiJ9." + "eyJzdWIiOiJhbGljZSIsImlhdCI6MX0." + "dBjftJeZ4CVP-mB92K27uhbUJU1p1r_wW1gFWFOEjXk"
        self.assertRegex(fake, jwt)
        self.assertRegex(fake, ignore)
        self.assertRegex(real, jwt)
        self.assertNotRegex(real, ignore)
