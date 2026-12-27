import importlib.util
import tempfile
import unittest
from pathlib import Path
from unittest import mock

ROOT = Path(__file__).resolve().parents[2]
SCRIPT = ROOT / "scripts" / "hooks" / "check-arch-doc-sync.py"

SPEC = importlib.util.spec_from_file_location("check_arch_doc_sync", SCRIPT)
MODULE = importlib.util.module_from_spec(SPEC)
assert SPEC.loader is not None
SPEC.loader.exec_module(MODULE)


class TestArchDocSync(unittest.TestCase):
    def test_constitution_version_from_root_file(self) -> None:
        self.assertEqual(MODULE.get_constitution_version(), "4.1.0")

    def test_spec_numbers_cover_baseline_and_ignore_drafts(self) -> None:
        nums = set(MODULE.get_spec_numbers())
        expected = {f"{n:03d}" for n in range(1, 16)}
        self.assertTrue(expected.issubset(nums))

        with tempfile.TemporaryDirectory() as tmp:
            designs = Path(tmp) / "docs" / "designs"
            designs.mkdir(parents=True)
            (designs / "spec099-sample.md").write_text("# Spec 099\n", encoding="utf-8")
            (designs / "spec098-sample-draft.md").write_text("# Draft 098\n", encoding="utf-8")
            (designs / "SITEMAP.md").write_text("# Sitemap\n", encoding="utf-8")
            with mock.patch.object(MODULE, "REPO_ROOT", Path(tmp)):
                self.assertEqual(MODULE.get_spec_numbers(), ["099"])

    def test_arch_affecting_paths_ignore_drafts(self) -> None:
        self.assertTrue(MODULE.is_arch_affecting("docs/governance/CONSTITUTION.md"))
        self.assertTrue(MODULE.is_arch_affecting("docs/reference/ARCHITECTURE.md"))
        self.assertTrue(MODULE.is_arch_affecting("docs/reference/DEPENDENCIES.md"))
        self.assertTrue(MODULE.is_arch_affecting("docs/designs/spec014-observability-and-ai-proxy.md"))
        self.assertFalse(MODULE.is_arch_affecting("docs/designs/spec016-private-admin-console-draft.md"))

    def test_spec_registry_invariants_detect_duplicates_and_unregistered(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            designs = Path(tmp) / "docs" / "designs"
            designs.mkdir(parents=True)
            (designs / "spec099-alpha.md").write_text("# Spec 099 Alpha\n", encoding="utf-8")
            (designs / "spec099-beta-draft.md").write_text("# Spec 099 Beta\n", encoding="utf-8")
            (designs / "SITEMAP.md").write_text("| [spec099-alpha.md](spec099-alpha.md) |\n", encoding="utf-8")
            with mock.patch.object(MODULE, "REPO_ROOT", Path(tmp)):
                errs = MODULE.check_spec_registry_invariants()
                self.assertTrue(any("Duplicate spec number 'spec099'" in e for e in errs), errs)
                self.assertTrue(any("spec099-beta-draft.md is not registered" in e for e in errs), errs)

        with tempfile.TemporaryDirectory() as tmp:
            designs = Path(tmp) / "docs" / "designs"
            designs.mkdir(parents=True)
            (designs / "spec099-alpha.md").write_text("# Spec 099 Alpha\n", encoding="utf-8")
            (designs / "spec100-beta-draft.md").write_text("# Spec 100 Beta\n", encoding="utf-8")
            (designs / "SITEMAP.md").write_text(
                "| [spec099-alpha.md](spec099-alpha.md) |\n"
                "| [spec100-beta-draft.md](spec100-beta-draft.md) |\n",
                encoding="utf-8",
            )
            with mock.patch.object(MODULE, "REPO_ROOT", Path(tmp)):
                self.assertEqual(MODULE.check_spec_registry_invariants(), [])

    def test_static_invariants_pass(self) -> None:
        self.assertEqual(MODULE.check_static_invariants(), [])

    def test_flux_layers_read_from_gke(self) -> None:
        layers = set(MODULE.get_flux_layer_names())
        self.assertIn("kafka-ca", layers)
        self.assertIn("oci-link", layers)

    def test_gke_allocatable_parsed_from_capacity(self) -> None:
        self.assertEqual(MODULE.get_gke_allocatable(), ("1930", "5800"))

    def test_branch_mode_detects_missing_handbook_update(self) -> None:
        with mock.patch.object(MODULE, "get_changed_files", return_value=["clusters/gke/layers.yaml"]):
            errs = MODULE.check_git_co_update("branch", base="origin/main")
            self.assertEqual(len(errs), 1)
            self.assertIn("docs/platform-architecture.html", errs[0])
        with mock.patch.object(MODULE, "get_changed_files", return_value=["clusters/gke/layers.yaml", "docs/platform-architecture.html"]):
            self.assertEqual(MODULE.check_git_co_update("branch", base="origin/main"), [])
        with mock.patch.object(MODULE, "get_changed_files", return_value=[]):
            self.assertEqual(MODULE.check_git_co_update("branch", base="origin/main"), [])


if __name__ == "__main__":
    unittest.main()
