import hashlib
import os
from pathlib import Path
import shutil
from types import SimpleNamespace
from tempfile import TemporaryDirectory
import unittest
from unittest.mock import patch

from farcel.contracts import EngineError, ModelicaBuildStatus, ModelicaSourceSnapshot
from farcel.contracts.modelica_inspection import ManifestStatus
from farcel.contracts.modelica_manifest import (
    ModelicaBuildManifest, ModelicaManifestCompiler, ModelicaManifestFile, ModelicaManifestFmi,
)
from farcel.infrastructure.project.modelica_manifest import encode_manifest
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

    def v1(self) -> Path:
        package = self.package()
        prefix = f"modelica-builds/build-{BUILD_ID}"
        self.manifest = ModelicaBuildManifest(
            "1.0", BUILD_ID, "Example",
            ModelicaSourceSnapshot(prefix + "/source/model.mo", hashlib.sha256(b"source").hexdigest()),
            ModelicaManifestFile(prefix + "/model/model.fmu", hashlib.sha256(b"fmu").hexdigest()),
            ModelicaManifestCompiler("OpenModelica", "1.26.3"), ModelicaManifestFmi("2.0", "cs"),
        )
        path = package / "manifest.json"
        path.write_bytes(encode_manifest(self.manifest))
        return path

    def observe(self):
        return self.store.inspect(self.root, BUILD_ID)

    def test_legacy_has_exact_layout_without_manifest(self):
        package = self.package()
        result = self.observe()
        self.assertIs(result.state, ModelicaBuildStatus.PUBLISHED_UNREGISTERED)
        self.assertIs(result.manifest_status, ManifestStatus.ABSENT)
        self.assertIsNone(result.manifest)
        self.assertEqual({".farcel-modelica-staging", "source", "model"}, {p.name for p in package.iterdir()})

    def test_manifest_bytes_identity_and_bounded_read(self):
        path = self.v1()
        raw = path.read_bytes().rjust(65536)
        path.write_bytes(raw)
        result = self.observe()
        self.assertIs(result.state, ModelicaBuildStatus.PUBLISHED_UNREGISTERED)
        self.assertIs(result.manifest_status, ManifestStatus.CONSISTENT)
        self.assertEqual(result.manifest, self.manifest)
        self.assertEqual(result.manifest_sha256, hashlib.sha256(raw).hexdigest())
        self.assertEqual(result.manifest_identity[-1], 1)
        self.assertIn(result.manifest_identity[:-1], result.identity)

    def test_unsupported_and_oversize_are_unknown(self):
        path = self.v1()
        for raw in (b'{"manifest_schema_version":"2.0","new":true}', b"x" * 65537):
            path.write_bytes(raw)
            result = self.observe()
            self.assertIs(result.state, ModelicaBuildStatus.UNKNOWN)
            self.assertIs(result.manifest_status, ManifestStatus.UNSUPPORTED)

    def test_invalid_manifest_never_falls_back_to_legacy(self):
        path = self.v1()
        raw = path.read_bytes()
        for bad in (b"{", b"{}", b"[]", b"\xff", raw.replace(b'"build_id":', br'"build\u005fid":1,"build_id":'),
                    raw.replace(b"model.mo", b"other.mo"), raw.replace(b"model.fmu", b"other.fmu"),
                    raw.replace(BUILD_ID.encode(), b"a" * 32),
                    raw.replace(b'"1.0"', b"true"), raw.replace(b'"cs"', b'"me"')):
            with self.subTest(data=bad[:50]):
                path.write_bytes(bad)
                result = self.observe()
                self.assertIs(result.state, ModelicaBuildStatus.CORRUPTED)
                self.assertIs(result.manifest_status, ManifestStatus.INVALID)
                self.assertEqual(path.read_bytes(), bad)

    def test_both_hashes_are_compared(self):
        path = self.v1()
        for name in ("source/model.mo", "model/model.fmu"):
            (path.parent / name).write_bytes(b"changed")
        result = self.observe()
        self.assertIs(result.state, ModelicaBuildStatus.CORRUPTED)
        self.assertEqual({"manifest.source.sha256", "manifest.fmu.sha256"},
                         {i.field for i in result.issues if i.code == "MANIFEST_HASH_MISMATCH"})

    def test_four_entry_extra_files_and_marker_rejected(self):
        package = self.v1().parent
        for parent in (package, package / "source", package / "model"):
            extra = parent / "extra"
            extra.write_bytes(b"keep")
            self.assertIs(self.observe().state, ModelicaBuildStatus.UNKNOWN)
            extra.unlink()
        (package / ".farcel-modelica-staging").write_bytes(BUILD_ID.encode() + b"\n")
        self.assertIs(self.observe().state, ModelicaBuildStatus.UNKNOWN)

    def test_manifest_alias_and_directory_are_not_legacy(self):
        path = self.v1()
        path.rename(path.with_name("MANIFEST.JSON"))
        self.assertIs(self.observe().state, ModelicaBuildStatus.UNKNOWN)
        path.with_name("MANIFEST.JSON").unlink()
        path.mkdir()
        self.assertIs(self.observe().state, ModelicaBuildStatus.UNKNOWN)

    def test_each_v1_file_requires_one_link(self):
        package = self.v1().parent
        for name in (".farcel-modelica-staging", "source/model.mo", "model/model.fmu", "manifest.json"):
            alias = self.root / "alias"
            os.link(package / name, alias)
            self.assertIs(self.observe().state, ModelicaBuildStatus.UNKNOWN)
            alias.unlink()

    def test_symlink_and_reparse_manifest_not_opened(self):
        path = self.v1()
        original = Path.lstat
        for mode, attributes in ((0o120777, 0), (0o100644, 0x400)):
            def lstat(item):
                if item == path:
                    return SimpleNamespace(st_mode=mode, st_file_attributes=attributes)
                return original(item)
            with patch.object(Path, "lstat", lstat), patch.object(inspection_store, "_read_manifest_bytes") as read:
                self.assertIs(self.observe().manifest_status, ManifestStatus.UNSAFE)
                read.assert_not_called()

    def test_missing_or_duplicate_file_id(self):
        path = self.v1()
        original = Path.lstat
        for inode in (0, (path.parent / "model/model.fmu").stat().st_ino):
            def lstat(item):
                info = original(item)
                if item == path:
                    return SimpleNamespace(st_mode=info.st_mode, st_dev=info.st_dev, st_ino=inode, st_nlink=1)
                return info
            with patch.object(Path, "lstat", lstat):
                self.assertIs(self.observe().manifest_status, ManifestStatus.UNSAFE)

    def test_manifest_replaced_during_read(self):
        path = self.v1()
        original = Path.open
        replacement = self.root / "replacement"
        replacement.write_bytes(path.read_bytes())
        def swap(item, *args, **kwargs):
            if item == path:
                replacement.replace(item)
            return original(item, *args, **kwargs)
        with patch.object(Path, "open", swap):
            self.assertIs(self.observe().manifest_status, ManifestStatus.UNSAFE)

    def test_short_read_even_with_valid_json_is_unsafe(self):
        path = self.v1()
        original = Path.open
        def short_read(item, *args, **kwargs):
            stream = original(item, *args, **kwargs)
            if item == path:
                read = stream.read
                stream.read = lambda size: read(size)[:-1]
            return stream
        with patch.object(Path, "open", short_read):
            self.assertIs(self.observe().manifest_status, ManifestStatus.UNSAFE)

    def test_case_alias_for_build_directory_cannot_succeed(self):
        package = self.v1().parent
        package.rename(package.with_name(package.name.upper()))
        self.assertIs(self.observe().state, ModelicaBuildStatus.UNKNOWN if package.exists()
                      else ModelicaBuildStatus.NOT_FOUND)

    def test_directory_replaced_after_read(self):
        path = self.v1()
        original = inspection_store._read_manifest_bytes
        def swap(item, info):
            data = original(item, info)
            saved = self.root / "saved"
            path.parent.rename(saved)
            shutil.copytree(saved, path.parent)
            return data
        with patch.object(inspection_store, "_read_manifest_bytes", swap):
            self.assertIs(self.observe().state, ModelicaBuildStatus.UNKNOWN)

    def test_directory_enumeration_rechecked(self):
        path = self.v1()
        original = Path.iterdir
        def entries(item):
            yield from original(item)
            if item == path.parent:
                (item / "extra").write_bytes(b"keep")
        with patch.object(Path, "iterdir", entries):
            self.assertIs(self.observe().state, ModelicaBuildStatus.UNKNOWN)
