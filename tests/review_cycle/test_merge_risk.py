import importlib.util
import json
import subprocess
import sys
import tempfile
import unittest
from pathlib import Path

ROOT = Path(__file__).resolve().parents[2]
SCRIPT = ROOT / "scripts" / "hooks" / "review-cycle.py"


def _load_engine():
    spec = importlib.util.spec_from_file_location("review_cycle_merge_risk", SCRIPT)
    mod = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(mod)
    return mod


def _axes(damage, blast, complexity, door="two-way"):
    return {
        "potential_damage": {"level": damage},
        "blast_radius": {"level": blast},
        "complexity": {"level": complexity},
        "revertibility": {"door": door},
    }


class TestMergeRiskAxes(unittest.TestCase):
    def setUp(self):
        self.eng = _load_engine()
        self.policy = json.loads((ROOT / "config/review-policy.json").read_text(encoding="utf-8"))

    def test_overall_is_the_maximum_of_the_three_axes(self):
        self.assertEqual(self.eng.derive_overall(_axes("low", "low", "low"))[0], "low")
        self.assertEqual(self.eng.derive_overall(_axes("low", "medium", "low"))[0], "medium")
        self.assertEqual(self.eng.derive_overall(_axes("high", "low", "low"))[0], "high")
        self.assertEqual(self.eng.derive_overall(_axes("low", "low", "high"))[0], "high")

    def test_one_way_door_escalates_an_otherwise_low_change(self):
        self.assertEqual(self.eng.derive_overall(_axes("low", "low", "low", "one-way"))[0], "medium")
        self.assertEqual(self.eng.derive_overall(_axes("medium", "low", "low", "one-way"))[0], "high")
        self.assertEqual(self.eng.derive_overall(_axes("high", "low", "low", "one-way"))[0], "high")

    def test_unknown_axis_is_never_low(self):
        overall, unknown = self.eng.derive_overall(_axes("low", "unknown", "low"))
        self.assertEqual(overall, "high")
        self.assertTrue(unknown)
        missing, unknown_missing = self.eng.derive_overall({})
        self.assertEqual(missing, "high")
        self.assertTrue(unknown_missing)

    def test_revertibility_is_one_way_for_stateful_paths_only(self):
        database = self.eng.derive_revertibility(["deploy/platform/database/postgres-init-job.yaml"], self.policy)
        self.assertEqual(database["door"], "one-way")
        docs = self.eng.derive_revertibility(["docs/platform-architecture.md"], self.policy)
        self.assertEqual(docs["door"], "two-way")
        manifest = self.eng.derive_revertibility(["deploy/platform/ingress/ingressroute.yaml"], self.policy)
        self.assertEqual(manifest["door"], "two-way")

    def test_complexity_flags_concurrency_and_ordering_constructs(self):
        locking = "+++ b/gateway/main.go\n+mu sync.Mutex\n+x.Lock()\n"
        self.assertEqual(self.eng.behavioral_complexity(locking, ["gateway/main.go"])["level"], "high")
        migration = "+ALTER TABLE users ADD COLUMN email text\n"
        self.assertEqual(self.eng.behavioral_complexity(migration, ["deploy/platform/database/x.yaml"])["level"], "high")
        mechanical = "".join(f"+line {i}\n" for i in range(4))
        self.assertEqual(self.eng.behavioral_complexity(mechanical, ["docs/a.md"])["level"], "low")

    def test_complexity_is_unknown_when_no_diff_was_read(self):
        self.assertEqual(self.eng.behavioral_complexity(None, ["gateway/main.go"])["level"], "unknown")

    def test_blast_radius_uses_the_consumer_count(self):
        counter = lambda needles: {"clusters/gke/layers.yaml", "clusters/local-k3s/layers.yaml"}
        result = self.eng.blast_radius(["deploy/platform/ingress/ingressroute.yaml"], self.policy, counter=counter)
        self.assertEqual(result["level"], "low")
        self.assertEqual(result["reach"], 2)
        self.assertEqual(result["units"], ["deploy/platform/ingress"])

        wide = lambda needles: {f"clusters/c{i}/layers.yaml" for i in range(11)}
        self.assertEqual(
            self.eng.blast_radius(["deploy/platform/ingress/ingressroute.yaml"], self.policy, counter=wide)["level"],
            "high",
        )

    def test_blast_radius_is_unknown_when_the_graph_cannot_be_read(self):
        result = self.eng.blast_radius(
            ["deploy/platform/ingress/ingressroute.yaml"], self.policy, counter=lambda needles: None
        )
        self.assertEqual(result["level"], "unknown")
        self.assertIsNone(result["reach"])

    def test_declared_blast_radius_override_beats_the_count(self):
        counter = lambda needles: set()
        result = self.eng.blast_radius(["scripts/hooks/review-cycle.py"], self.policy, counter=counter)
        self.assertTrue(result["declared"])
        self.assertEqual(result["level"], "medium")

    def test_single_root_unit_uses_a_path_shaped_needle(self):
        seen = {}

        def counter(needles):
            seen["needles"] = list(needles)
            return set()

        self.eng.blast_radius(["gateway/main.go"], self.policy, counter=counter)
        self.assertIn("gateway/", seen["needles"])
        self.assertNotIn("gateway", seen["needles"])

    def test_consumers_inside_the_changed_unit_are_not_counted(self):
        counter = lambda needles: {
            "gateway/main.go",
            "gateway/session.go",
            ".github/workflows/build-images.yaml",
        }
        result = self.eng.blast_radius(["gateway/main.go"], self.policy, counter=counter)
        self.assertEqual(result["reach"], 1)
        self.assertEqual(result["consumers"], [".github/workflows/build-images.yaml"])

    def test_root_level_file_contributes_no_unit(self):
        counter = lambda needles: {"deploy/platform/ingress/ingressroute.yaml"}
        result = self.eng.blast_radius(["CONTRIBUTING.md"], self.policy, counter=counter)
        self.assertEqual(result["units"], [])
        self.assertEqual(result["reach"], 0)
        self.assertEqual(result["level"], "low")

    def test_declared_override_is_a_floor_next_to_counting(self):
        calls = []

        def counter(needles):
            calls.append(list(needles))
            return {f"clusters/c{i}/layers.yaml" for i in range(12)}

        result = self.eng.blast_radius(
            ["scripts/hooks/review-cycle.py", "deploy/platform/ingress/ingressroute.yaml"],
            self.policy,
            counter=counter,
        )
        self.assertEqual(len(calls), 1)
        self.assertIn("deploy/platform/ingress", calls[0])
        self.assertEqual(result["reach"], 12)
        self.assertEqual(result["level"], "high")
        self.assertTrue(result["declared"])

    def test_declared_override_alone_does_not_invoke_the_counter(self):
        def counter(needles):
            raise AssertionError("counter should not run for declared-only paths")

        result = self.eng.blast_radius(["scripts/hooks/review-cycle.py"], self.policy, counter=counter)
        self.assertTrue(result["declared"])
        self.assertEqual(result["level"], "medium")
        self.assertIsNone(result["reach"])

    def test_engine_unknown_door_is_not_flattened(self):
        overrides = {"revertibility": {"door": "unknown", "why": "cannot prove a rollback"}}
        result = self.eng.merge_risk_axes(
            ["deploy/platform/ingress/ingressroute.yaml"], self.policy, diff_text="", overrides=overrides
        )
        self.assertEqual(result["axes"]["revertibility"]["door"], "unknown")
        self.assertEqual(result["overall"], "high")
        self.assertTrue(result["unknown"])

    def test_engine_unknown_door_cannot_displace_one_way(self):
        overrides = {"revertibility": {"door": "unknown"}}
        result = self.eng.merge_risk_axes(
            ["deploy/platform/database/postgres-init-job.yaml"], self.policy, diff_text="", overrides=overrides
        )
        self.assertEqual(result["axes"]["revertibility"]["door"], "one-way")

    def test_merge_risk_axes_keeps_docs_only_changes_low(self):
        result = self.eng.merge_risk_axes(["docs/notes.md"], self.policy, diff_text="")
        self.assertEqual(result["overall"], "low")
        self.assertFalse(result["unknown"])

    def test_merge_risk_axes_accepts_engine_axis_overrides(self):
        overrides = {"complexity": {"level": "high", "why": "concurrent reindex"}}
        result = self.eng.merge_risk_axes(["docs/notes.md"], self.policy, diff_text="", overrides=overrides)
        self.assertEqual(result["axes"]["complexity"]["level"], "high")
        self.assertEqual(result["axes"]["complexity"]["why"], "concurrent reindex")
        self.assertEqual(result["overall"], "high")

    def test_bad_override_field_is_ignored(self):
        overrides = {"potential_damage": {"level": "banana"}, "nonsense": {"level": "high"}}
        result = self.eng.merge_risk_axes(["docs/notes.md"], self.policy, diff_text="", overrides=overrides)
        self.assertEqual(result["overall"], "high")
        self.assertTrue(result["unknown"])

    def test_classifier_output_envelope_is_unwrapped(self):
        payload = {
            "classifier2_override": "High",
            "rationale": "ordering change",
            "axes": {"complexity": {"level": "high", "why": "changed ordering"}},
            "findings": [],
        }
        result = self.eng.merge_risk_axes(["docs/notes.md"], self.policy, diff_text="", overrides=payload)
        self.assertEqual(result["axes"]["complexity"]["level"], "high")
        self.assertEqual(result["overall"], "high")

    def test_override_cannot_lower_the_deterministic_axis(self):
        overrides = {"potential_damage": {"level": "low", "why": "reviewer says it is fine"}}
        result = self.eng.merge_risk_axes(
            ["deploy/platform/ingress/ingressroute.yaml"], self.policy, diff_text="", overrides=overrides
        )
        self.assertEqual(result["axes"]["potential_damage"]["level"], "high")
        self.assertEqual(result["overall"], "high")

    def test_override_cannot_downgrade_a_one_way_door(self):
        overrides = {"revertibility": {"door": "two-way"}}
        result = self.eng.merge_risk_axes(
            ["deploy/platform/database/postgres-init-job.yaml"], self.policy, diff_text="", overrides=overrides
        )
        self.assertEqual(result["axes"]["revertibility"]["door"], "one-way")

    def test_low_override_cannot_resolve_an_unknown_axis(self):
        overrides = {"complexity": {"level": "low"}}
        result = self.eng.merge_risk_axes(["gateway/main.go"], self.policy, diff_text=None, overrides=overrides)
        self.assertEqual(result["axes"]["complexity"]["level"], "unknown")
        self.assertEqual(result["overall"], "high")

    def test_docs_only_change_ignores_concurrency_words_in_prose(self):
        prose = "+The old code held a sync.Mutex while it selected over a channel.\n"
        result = self.eng.merge_risk_axes(["docs/review-notes.md"], self.policy, diff_text=prose)
        self.assertEqual(result["axes"]["complexity"]["level"], "low")
        self.assertEqual(result["overall"], "low")

    def test_exempt_test_fixtures_do_not_set_complexity(self):
        diff = (
            "+++ b/tests/review_cycle/test_merge_risk.py\n"
            '+    locking = "+mu sync.Mutex\\n+x.Lock()\\n"\n'
        )
        result = self.eng.merge_risk_axes(
            ["tests/review_cycle/test_merge_risk.py"], self.policy, diff_text=diff
        )
        self.assertEqual(result["axes"]["complexity"]["level"], "low")
        self.assertEqual(result["overall"], "medium")

    def test_locking_in_a_real_source_hunk_still_scores_high(self):
        diff = "+++ b/gateway/main.go\n+mu sync.Mutex\n+x.Lock()\n"
        result = self.eng.merge_risk_axes(["gateway/main.go"], self.policy, diff_text=diff)
        self.assertEqual(result["axes"]["complexity"]["level"], "high")

    def test_unreadable_branch_diff_is_not_low(self):
        result = self.eng.merge_risk_axes(["gateway/main.go"], self.policy, diff_text="", readable=False)
        self.assertEqual(result["overall"], "high")
        self.assertTrue(result["unknown"])
        for key in ("potential_damage", "blast_radius", "complexity"):
            self.assertEqual(result["axes"][key]["level"], "unknown")

    def test_empty_changeset_gets_its_own_rationale(self):
        result = self.eng.merge_risk_axes([], self.policy, diff_text="")
        self.assertEqual(result["overall"], "low")
        self.assertEqual(result["axes"]["potential_damage"]["why"], "no files changed in this scope")

    def test_override_can_confirm_high_on_an_unknown_axis(self):
        overrides = {"complexity": {"level": "high", "why": "concurrent reindex"}}
        result = self.eng.merge_risk_axes(
            ["gateway/main.go"], self.policy, diff_text=None, overrides=overrides
        )
        self.assertEqual(result["axes"]["complexity"]["level"], "high")
        self.assertEqual(result["axes"]["complexity"]["why"], "concurrent reindex")
        self.assertFalse(result["unknown"])

    def test_override_rationale_is_dropped_when_the_axis_stays_unknown(self):
        overrides = {"complexity": {"level": "low", "why": "concurrent reindex"}}
        result = self.eng.merge_risk_axes(
            ["gateway/main.go"], self.policy, diff_text=None, overrides=overrides
        )
        self.assertEqual(result["axes"]["complexity"]["level"], "unknown")
        self.assertEqual(result["axes"]["complexity"]["why"], "no diff was available to score")

    def test_deleted_file_hunks_are_scanned_in_a_mixed_diff(self):
        diff = (
            "diff --git a/gateway/legacy.go b/gateway/legacy.go\n"
            "deleted file mode 100644\n"
            "--- a/gateway/legacy.go\n"
            "+++ /dev/null\n"
            "@@ -1,2 +0,0 @@\n"
            "-mu sync.Mutex\n"
            "-x.Lock()\n"
            "diff --git a/docs/x.md b/docs/x.md\n"
            "--- a/docs/x.md\n"
            "+++ b/docs/x.md\n"
            "@@ -1 +1 @@\n"
            "-old\n"
            "+new\n"
        )
        result = self.eng.merge_risk_axes(["gateway/legacy.go", "docs/x.md"], self.policy, diff_text=diff)
        self.assertEqual(result["axes"]["complexity"]["level"], "high")

    def test_deleted_exempt_file_is_not_scanned(self):
        diff = (
            "diff --git a/tests/review_cycle/old_test.py b/tests/review_cycle/old_test.py\n"
            "deleted file mode 100644\n"
            "--- a/tests/review_cycle/old_test.py\n"
            "+++ /dev/null\n"
            "@@ -1 +0,0 @@\n"
            "-locking = \"sync.Mutex\"\n"
            "diff --git a/docs/x.md b/docs/x.md\n"
            "--- a/docs/x.md\n"
            "+++ b/docs/x.md\n"
            "@@ -1 +1 @@\n"
            "-old\n"
            "+new\n"
        )
        result = self.eng.merge_risk_axes(["tests/review_cycle/old_test.py", "docs/x.md"], self.policy, diff_text=diff)
        self.assertEqual(result["axes"]["complexity"]["level"], "low")


class TestBaseRef(unittest.TestCase):
    def test_base_ref_prefers_origin_over_a_stale_local_main(self):
        eng = _load_engine()
        with tempfile.TemporaryDirectory() as tmp:
            repo = Path(tmp)

            def git(*args):
                return subprocess.run(
                    ["git", "-c", "user.name=t", "-c", "user.email=t@example.com", *args],
                    cwd=repo,
                    check=True,
                    capture_output=True,
                    text=True,
                ).stdout

            git("init", "-q", "-b", "main")
            (repo / "a.txt").write_text("one\n")
            git("add", "a.txt")
            git("commit", "-qm", "one")
            stale = git("rev-parse", "HEAD").strip()

            (repo / "b.txt").write_text("two\n")
            git("add", "b.txt")
            git("commit", "-qm", "two")
            head = git("rev-parse", "HEAD").strip()
            git("update-ref", "refs/remotes/origin/main", head)

            self.assertEqual(eng._base_ref(cwd=repo), "origin/main")
            stale_diff = git("diff", f"{stale}...HEAD", "--name-only").split()
            fresh_diff = git("diff", f"{eng._base_ref(cwd=repo)}...HEAD", "--name-only").split()
            self.assertIn("b.txt", stale_diff)
            self.assertEqual(fresh_diff, [])

    def test_readability_requires_a_merge_base_not_just_a_base_ref(self):
        eng = _load_engine()
        with tempfile.TemporaryDirectory() as tmp:
            repo = Path(tmp)

            def git(*args):
                return subprocess.run(
                    ["git", "-c", "user.name=t", "-c", "user.email=t@example.com", *args],
                    cwd=repo,
                    check=True,
                    capture_output=True,
                    text=True,
                ).stdout

            git("init", "-q", "-b", "main")
            (repo / "a.txt").write_text("one\n")
            git("add", "-A")
            git("commit", "-qm", "one")
            git("checkout", "-q", "--orphan", "cutover")
            (repo / "b.txt").write_text("two\n")
            git("add", "-A")
            git("commit", "-qm", "two")

            base = git("rev-parse", "--verify", "main").strip()
            self.assertTrue(base)
            self.assertFalse(eng._branch_diff_readable(cwd=repo))

    def test_classify_risk_keeps_its_published_keys_when_axes_are_on(self):
        eng = _load_engine()
        policy = json.loads((ROOT / "config/review-policy.json").read_text(encoding="utf-8"))
        result = eng.classify_risk(
            ["deploy/platform/ingress/ingressroute.yaml"],
            policy,
            {"state": "CLOSED"},
            author="nacfson",
            diff_text="",
            with_axes=True,
        )
        for key in (
            "path_tier",
            "classifier2_override",
            "effective_tier",
            "required_human_approvals",
            "review_depth",
            "circuit_breaker",
            "merge_risk",
        ):
            self.assertIn(key, result)
        self.assertEqual(result["effective_tier"], "High")
        self.assertEqual(result["merge_risk"]["overall"], "high")

    def test_unreadable_diff_escalates_the_tier_too(self):
        eng = _load_engine()
        policy = json.loads((ROOT / "config/review-policy.json").read_text(encoding="utf-8"))
        result = eng.classify_risk(
            [],
            policy,
            {"state": "CLOSED"},
            author="nacfson",
            diff_text="",
            with_axes=True,
            readable=False,
        )
        self.assertEqual(result["effective_tier"], "High")
        self.assertEqual(result["required_human_approvals"], 2)
        self.assertEqual(result["review_depth"], "Deep")
        self.assertTrue(result["merge_risk"]["unknown"])


class TestAxesFileCli(unittest.TestCase):
    def _run(self, *args):
        return subprocess.run(
            [sys.executable, str(SCRIPT), "merge-risk", "--scope", "worktree", *args],
            cwd=ROOT,
            capture_output=True,
            text=True,
        )

    def test_missing_axes_file_reports_without_a_traceback(self):
        proc = self._run("--axes-file", "/nonexistent/axes.json")
        self.assertEqual(proc.returncode, 2)
        self.assertIn("cannot read axes file", proc.stderr)
        self.assertNotIn("Traceback", proc.stderr)

    def test_prose_instead_of_json_reports_without_a_traceback(self):
        with tempfile.TemporaryDirectory() as tmp:
            path = Path(tmp) / "axes.json"
            path.write_text("the reviewer says this is fine", encoding="utf-8")
            proc = self._run("--axes-file", str(path))
            self.assertEqual(proc.returncode, 2)
            self.assertIn("cannot read axes file", proc.stderr)
            self.assertNotIn("Traceback", proc.stderr)

    def test_json_array_is_rejected(self):
        with tempfile.TemporaryDirectory() as tmp:
            path = Path(tmp) / "axes.json"
            path.write_text("[]", encoding="utf-8")
            proc = self._run("--axes-file", str(path))
            self.assertEqual(proc.returncode, 2)
            self.assertIn("must contain a JSON object", proc.stderr)


if __name__ == "__main__":
    unittest.main()
