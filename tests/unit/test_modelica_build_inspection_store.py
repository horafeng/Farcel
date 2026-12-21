from pathlib import Path
from tempfile import TemporaryDirectory
import unittest
from unittest.mock import patch

from farcel.contracts import EngineError, ModelicaBuildStatus
from farcel.infrastructure.project import modelica_build_inspection_store as inspection_store
from farcel.infrastructure.project.modelica_build_inspection_store import LocalModelicaBuildInspectionStore, _safe_stat


BUILD_ID = "b" * 32


class ModelicaBuildInspectionStoreTests(unittest.TestCase):
    def setUp(self) -> None:
        self.temp = TemporaryDirectory()
        self.addCleanup(self.temp.cleanup)
        self.root = Path(self.temp.name)
        self.store = LocalModelicaBuildInspectionStore()

    def package(self) -> Path:
        package = self.root / "modelica-builds" / f"build-{BUILD_ID}"
        (package / "source").mkdir(parents=True)
        (package / "model").mkdir()
        (package / ".farcel-modelica-staging").write_text(BUILD_ID)
        (package / "source/model.mo").write_text("source")
        (package / "model/model.fmu").write_bytes(b"fmu")
        return package

    def test_missing_staging_and_duplicate(self) -> None:
        self.assertIs(self.store.inspect(self.root, BUILD_ID).state, ModelicaBuildStatus.NOT_FOUND)
        staging = self.root / ".farcel-modelica-staging" / f"build-{BUILD_ID}"
        staging.mkdir(parents=True)
        (staging / ".farcel-modelica-staging").write_text(BUILD_ID)
        self.assertIs(self.store.inspect(self.root, BUILD_ID).state, ModelicaBuildStatus.STAGING)
        self.package()
        self.assertIs(self.store.inspect(self.root, BUILD_ID).state, ModelicaBuildStatus.CONFLICTED)

    def test_invalid_ids_never_create_directories(self) -> None:
        for value in ("../a", "C:\\tmp", "A" * 32, "a/" * 16, None):
            with self.subTest(value=value), self.assertRaises(EngineError):
                self.store.inspect(self.root, value)
        self.assertEqual([], list(self.root.iterdir()))

    def test_parent_rejected_before_filesystem_lookup(self) -> None:
        with patch.object(Path, "lstat", side_effect=AssertionError("unexpected lookup")):
            with self.assertRaises(EngineError):
                self.store.inspect(self.root / "link/..", BUILD_ID)

    def test_marker_and_layout_fail_closed(self) -> None:
        package = self.package()
        marker = package / ".farcel-modelica-staging"
        marker.write_text("bad")
        self.assertIs(self.store.inspect(self.root, BUILD_ID).state, ModelicaBuildStatus.UNKNOWN)
        marker.write_text(BUILD_ID)
        (package / "extra").write_text("keep")
        self.assertIs(self.store.inspect(self.root, BUILD_ID).state, ModelicaBuildStatus.UNKNOWN)
        self.assertEqual("keep", (package / "extra").read_text())

    def test_missing_marker_and_files_are_not_success(self) -> None:
        package = self.package()
        (package / ".farcel-modelica-staging").unlink()
        self.assertIs(self.store.inspect(self.root, BUILD_ID).state, ModelicaBuildStatus.CORRUPTED)

    def test_marker_directory_is_rejected_without_removal(self) -> None:
        package = self.package()
        marker = package / ".farcel-modelica-staging"
        marker.unlink()
        marker.mkdir()
        (marker / "keep").write_text("user data")
        self.assertIs(self.store.inspect(self.root, BUILD_ID).state, ModelicaBuildStatus.UNKNOWN)
        self.assertEqual("user data", (marker / "keep").read_text())

    def test_missing_source_reports_presence_separately(self) -> None:
        package = self.package()
        (package / "source/model.mo").unlink()
        result = self.store.inspect(self.root, BUILD_ID)
        self.assertIs(result.state, ModelicaBuildStatus.CORRUPTED)
        self.assertFalse(result.source_exists)
        self.assertTrue(result.fmu_exists)

    def test_fmu_directory_is_rejected(self) -> None:
        package = self.package()
        fmu = package / "model/model.fmu"
        fmu.unlink()
        fmu.mkdir()
        self.assertIs(self.store.inspect(self.root, BUILD_ID).state, ModelicaBuildStatus.UNKNOWN)

    def test_reparse_attribute_is_rejected_without_link_privileges(self) -> None:
        class Reparse:
            st_mode = 0o40755
            st_file_attributes = 0x400
        with patch.object(Path, "lstat", return_value=Reparse()):
            with self.assertRaises(ValueError):
                _safe_stat(self.root, True)

    def test_read_failure_is_unknown(self) -> None:
        self.package()
        with patch("farcel.infrastructure.project.modelica_build_inspection_store._read", side_effect=PermissionError("blocked")):
            result = self.store.inspect(self.root, BUILD_ID)
        self.assertIs(result.state, ModelicaBuildStatus.UNKNOWN)

    def test_missing_fmu_reports_presence_separately(self) -> None:
        package = self.package()
        (package / "model/model.fmu").unlink()
        result = self.store.inspect(self.root, BUILD_ID)
        self.assertIs(result.state, ModelicaBuildStatus.CORRUPTED)
        self.assertTrue(result.source_exists)
        self.assertFalse(result.fmu_exists)

    def test_regular_file_as_source_directory_is_unknown(self) -> None:
        package = self.root / "modelica-builds" / f"build-{BUILD_ID}"
        package.mkdir(parents=True)
        (package / "source").write_text("user data")
        self.assertIs(self.store.inspect(self.root, BUILD_ID).state, ModelicaBuildStatus.UNKNOWN)

    def test_file_changed_during_hash_is_not_accepted(self) -> None:
        package = self.package()
        source = package / "source/model.mo"
        original = inspection_store._read

        def read_then_change(path: Path, *, marker: bool = False) -> str:
            result = original(path, marker=marker)
            if path == source:
                source.write_text("changed during inspection")
            return result

        with patch.object(inspection_store, "_read", side_effect=read_then_change):
            self.assertIs(self.store.inspect(self.root, BUILD_ID).state, ModelicaBuildStatus.UNKNOWN)

    def test_source_symlink_rejected_when_supported(self) -> None:
        package = self.package()
        source = package / "source/model.mo"
        source.unlink()
        try:
            source.symlink_to(package / "model/model.fmu")
        except OSError as exc:
            self.skipTest(str(exc))
        self.assertIs(self.store.inspect(self.root, BUILD_ID).state, ModelicaBuildStatus.UNKNOWN)
