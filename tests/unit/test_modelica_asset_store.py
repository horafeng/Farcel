from __future__ import annotations

from dataclasses import replace
import hashlib
import os
from pathlib import Path
import shutil
import tempfile
import unittest
from types import SimpleNamespace
from unittest.mock import Mock, patch

from farcel.contracts import EngineError, ErrorCode, ModelicaBuildStatus
from farcel.contracts.modelica_manifest import (
    ModelicaBuildManifest, ModelicaManifestCompiler, ModelicaManifestFile, ModelicaManifestFmi,
)
from farcel.infrastructure.project import modelica_asset_store as asset_store
from farcel.infrastructure.project.modelica_asset_store import LocalModelicaAssetStore
from farcel.infrastructure.project.modelica_build_inspection_store import LocalModelicaBuildInspectionStore
from farcel.infrastructure.project.modelica_manifest import decode_manifest, write_verified_manifest


_BUILD_ID = "a" * 32


class LocalModelicaAssetStoreTests(unittest.TestCase):
    def setUp(self) -> None:
        self._temporary_directory = tempfile.TemporaryDirectory()
        self.root = Path(self._temporary_directory.name) / "Project"
        self.root.mkdir()
        self.source = Path(self._temporary_directory.name) / "Source.mo"
        self.source.write_text("model Source end Source;", encoding="utf-8")
        self.store = LocalModelicaAssetStore()

    def tearDown(self) -> None:
        self._temporary_directory.cleanup()

    def publish_candidate(self, workspace, fmu, digest):
        manifest = ModelicaBuildManifest(
            "1.0", _BUILD_ID, "Source", workspace.source_snapshot,
            ModelicaManifestFile(workspace.fmu_relative_path, digest),
            ModelicaManifestCompiler("TestCompiler", "1.0"), ModelicaManifestFmi("2.0", "cs"),
        )
        return self.store.publish_verified_build(workspace, fmu, digest, manifest=manifest)

    def test_snapshots_source_and_publishes_verified_fmu_as_one_build_directory(self) -> None:
        workspace = self.store.prepare_source_snapshot(self.root, self.source, _BUILD_ID)
        fmu = workspace.compiler_output_directory / "Source.fmu"
        fmu.write_bytes(b"verified-fmu")
        digest = _sha256(fmu)

        published = self.publish_candidate(workspace, fmu, digest)

        self.assertEqual(
            f"modelica-builds/build-{_BUILD_ID}/source/model.mo",
            workspace.source_snapshot.relative_path,
        )
        saved_source = published.parent.parent / "source" / "model.mo"
        self.assertEqual(_sha256(saved_source), workspace.source_snapshot.sha256)
        self.assertEqual(b"verified-fmu", published.read_bytes())
        self.assertEqual(digest, _sha256(published))
        self.assertFalse(workspace.workspace_path.exists())
        self.assertTrue(saved_source.is_file())
        final_directory = published.parent.parent
        self.assertTrue((final_directory / ".farcel-modelica-staging").is_file())
        self.assertFalse((final_directory / "compiler-output").exists())
        self.assertEqual(
            {".farcel-modelica-staging", "source", "model", "manifest.json"},
            {entry.name for entry in final_directory.iterdir()},
        )
        self.assertEqual({"model.mo"}, {entry.name for entry in saved_source.parent.iterdir()})
        self.assertEqual({"model.fmu"}, {entry.name for entry in published.parent.iterdir()})

    @unittest.skipUnless(os.name == "nt", "Windows 8.3 path aliases only")
    def test_short_path_project_root_is_accepted_and_verified(self) -> None:
        import ctypes

        def windows_path(api, path: Path) -> Path:
            buffer = ctypes.create_unicode_buffer(32768)
            size = api(str(path), buffer, len(buffer))
            if not size:
                raise ctypes.WinError()
            self.assertLess(size, len(buffer))
            return Path(buffer.value)

        project = self.root / "Modelica project with spaces"
        project.mkdir()
        kernel32 = ctypes.windll.kernel32
        long_root = windows_path(kernel32.GetLongPathNameW, project)
        short_root = windows_path(kernel32.GetShortPathNameW, long_root)
        if short_root == long_root:
            self.skipTest("The filesystem returned no distinct 8.3 alias for the project")
        self.assertTrue(os.path.samefile(short_root, long_root))
        self.assertNotEqual(short_root, long_root)

        workspace = self.store.prepare_source_snapshot(short_root, self.source, _BUILD_ID)
        self.assertEqual(short_root, workspace.original_root)
        self.assertEqual(long_root, workspace.project_root)
        self.store.verify_source_snapshot(workspace)
        fmu = workspace.compiler_output_directory / "Source.fmu"
        fmu.write_bytes(b"synthetic-fmu")
        published = self.publish_candidate(workspace, fmu, _sha256(fmu))

        package = long_root / "modelica-builds" / f"build-{_BUILD_ID}"
        self.assertEqual(package / "model/model.fmu", published)
        self.assertEqual(
            {".farcel-modelica-staging", "manifest.json", "source", "model"},
            {entry.name for entry in package.iterdir()},
        )
        self.assertEqual(_BUILD_ID, (package / ".farcel-modelica-staging").read_text())
        self.assertEqual(self.source.read_bytes(), (package / "source/model.mo").read_bytes())
        self.assertEqual(b"synthetic-fmu", published.read_bytes())
        manifest = decode_manifest((package / "manifest.json").read_bytes())
        self.assertEqual(_BUILD_ID, manifest.build_id)
        self.assertEqual(_sha256(self.source), manifest.source.sha256)
        self.assertEqual(_sha256(published), manifest.fmu.sha256)
        self.store.verify_published_build(workspace, manifest)

    def test_source_change_during_copy_is_rejected_and_owned_workspace_is_cleaned(self) -> None:
        original_copy = __import__(
            "farcel.infrastructure.project.modelica_asset_store", fromlist=["_copy_file_exclusive"]
        )._copy_file_exclusive

        def copy_then_mutate(source: Path, destination: Path) -> None:
            original_copy(source, destination)
            source.write_text("model Changed end Changed;", encoding="utf-8")

        with patch(
            "farcel.infrastructure.project.modelica_asset_store._copy_file_exclusive",
            side_effect=copy_then_mutate,
        ):
            with self.assertRaises(EngineError) as raised:
                self.store.prepare_source_snapshot(self.root, self.source, _BUILD_ID)

        self.assertEqual(ErrorCode.MODELICA_STAGING_ERROR, raised.exception.code)
        self.assertFalse((self.root / ".farcel-modelica-staging").exists())

    def test_rejects_fmu_outside_current_compiler_output_and_hash_mismatch(self) -> None:
        workspace = self.store.prepare_source_snapshot(self.root, self.source, _BUILD_ID)
        outside = Path(self._temporary_directory.name) / "outside.fmu"
        outside.write_bytes(b"outside")
        with self.assertRaises(EngineError) as outside_error:
            self.publish_candidate(workspace, outside, _sha256(outside))
        self.assertEqual(ErrorCode.MODELICA_STAGING_ERROR, outside_error.exception.code)

        fmu = workspace.compiler_output_directory / "Source.fmu"
        fmu.write_bytes(b"inside")
        with self.assertRaises(EngineError) as digest_error:
            self.publish_candidate(workspace, fmu, "b" * 64)
        self.assertEqual(ErrorCode.MODELICA_STAGING_ERROR, digest_error.exception.code)

    def test_existing_formal_build_directory_is_never_overwritten(self) -> None:
        workspace = self.store.prepare_source_snapshot(self.root, self.source, _BUILD_ID)
        fmu = workspace.compiler_output_directory / "Source.fmu"
        fmu.write_bytes(b"new")
        existing = self.root / "modelica-builds" / f"build-{_BUILD_ID}"
        existing.mkdir(parents=True)
        sentinel = existing / "keep.txt"
        sentinel.write_text("keep", encoding="utf-8")

        with self.assertRaises(EngineError) as raised:
            self.publish_candidate(workspace, fmu, _sha256(fmu))

        self.assertEqual(ErrorCode.MODELICA_OUTPUT_CONFLICT, raised.exception.code)
        self.assertEqual("keep", sentinel.read_text(encoding="utf-8"))
        self.store.discard_workspace(workspace)

    def test_partial_publish_failure_only_leaves_a_cleanable_owned_workspace(self) -> None:
        workspace = self.store.prepare_source_snapshot(self.root, self.source, _BUILD_ID)
        fmu = workspace.compiler_output_directory / "Source.fmu"
        fmu.write_bytes(b"new")
        with patch(
            "farcel.infrastructure.project.modelica_asset_store._copy_file_exclusive",
            side_effect=OSError("simulated write failure"),
        ):
            with self.assertRaises(EngineError) as raised:
                self.publish_candidate(workspace, fmu, _sha256(fmu))

        self.assertEqual(ErrorCode.MODELICA_STAGING_ERROR, raised.exception.code)
        self.assertFalse((self.root / "modelica-builds").exists())
        self.store.discard_workspace(workspace)
        self.assertFalse(workspace.workspace_path.exists())

    def test_compiler_output_cleanup_failure_prevents_publication_and_preserves_other_builds(self) -> None:
        workspace = self.store.prepare_source_snapshot(self.root, self.source, _BUILD_ID)
        fmu = workspace.compiler_output_directory / "Source.fmu"
        fmu.write_bytes(b"new")
        other = self.root / "modelica-builds" / ("build-" + "b" * 32)
        other.mkdir(parents=True)
        sentinel = other / "keep.txt"
        sentinel.write_text("keep", encoding="utf-8")
        with patch.object(Path, "rmdir", side_effect=OSError("simulated cleanup failure")):
            with self.assertRaises(EngineError) as raised:
                self.publish_candidate(workspace, fmu, _sha256(fmu))

        self.assertEqual(ErrorCode.MODELICA_STAGING_ERROR, raised.exception.code)
        self.assertFalse((self.root / "modelica-builds" / f"build-{_BUILD_ID}").exists())
        self.assertEqual("keep", sentinel.read_text(encoding="utf-8"))
        self.assertTrue(workspace.workspace_path.is_dir())
        self.store.discard_workspace(workspace)

    def test_cleanup_only_removes_marker_owned_workspace(self) -> None:
        workspace = self.store.prepare_source_snapshot(self.root, self.source, _BUILD_ID)
        self.store.discard_workspace(workspace)
        self.assertFalse(workspace.workspace_path.exists())

        unknown = self.root / ".farcel-modelica-staging" / "build-unknown"
        unknown.mkdir(parents=True)
        (unknown / "keep.txt").write_text("keep", encoding="utf-8")
        self.store.discard_published_build(self.root, _BUILD_ID)
        self.assertTrue(unknown.is_dir())

    def test_source_symlink_is_rejected_when_supported(self) -> None:
        linked = Path(self._temporary_directory.name) / "linked.mo"
        try:
            linked.symlink_to(self.source)
        except OSError as error:
            self.skipTest(f"symlink creation is unavailable: {error}")

        with self.assertRaises(EngineError) as raised:
            self.store.prepare_source_snapshot(self.root, linked, _BUILD_ID)

        self.assertEqual(ErrorCode.MODELICA_STAGING_ERROR, raised.exception.code)

    def test_symlinked_formal_build_parent_is_rejected_when_supported(self) -> None:
        outside = Path(self._temporary_directory.name) / "Outside"
        outside.mkdir()
        target = self.root / "modelica-builds"
        try:
            target.symlink_to(outside, target_is_directory=True)
        except OSError as error:
            self.skipTest(f"symlink creation is unavailable: {error}")
        workspace = self.store.prepare_source_snapshot(self.root, self.source, _BUILD_ID)
        fmu = workspace.compiler_output_directory / "Source.fmu"
        fmu.write_bytes(b"new")

        with self.assertRaises(EngineError) as raised:
            self.publish_candidate(workspace, fmu, _sha256(fmu))

        self.assertEqual(ErrorCode.MODELICA_STAGING_ERROR, raised.exception.code)
        self.assertEqual([], list(outside.iterdir()))
        self.store.discard_workspace(workspace)

    def test_symlinked_compiler_output_is_never_removed_when_supported(self) -> None:
        workspace = self.store.prepare_source_snapshot(self.root, self.source, _BUILD_ID)
        outside = Path(self._temporary_directory.name) / "Outside"
        outside.mkdir()
        sentinel = outside / "keep.txt"
        sentinel.write_text("keep", encoding="utf-8")
        shutil.rmtree(workspace.compiler_output_directory)
        try:
            workspace.compiler_output_directory.symlink_to(outside, target_is_directory=True)
        except OSError as error:
            self.skipTest(f"symlink creation is unavailable: {error}")

        fmu = outside / "Source.fmu"
        fmu.write_bytes(b"new")
        with self.assertRaises(EngineError) as raised:
            self.publish_candidate(workspace, workspace.compiler_output_directory / fmu.name, _sha256(fmu))

        self.assertEqual(ErrorCode.MODELICA_STAGING_ERROR, raised.exception.code)
        self.assertEqual("keep", sentinel.read_text(encoding="utf-8"))


class ManifestPublicationTests(unittest.TestCase):
    def setUp(self) -> None:
        temp = tempfile.TemporaryDirectory()
        self.addCleanup(temp.cleanup)
        self.root = Path(temp.name) / "项目"
        self.root.mkdir()
        source = self.root / "Example.mo"
        source.write_bytes(b"model Example end Example;")
        self.store = LocalModelicaAssetStore()
        self.workspace = self.store.prepare_source_snapshot(self.root, source, _BUILD_ID)
        self.directory = self.workspace.workspace_path
        # The publication target uses the resolved root even when TEMP is an 8.3 path.
        self.target = self.root.resolve(strict=True) / "modelica-builds" / self.directory.name
        self.fmu = self.workspace.compiler_output_directory / "Example.fmu"
        self.fmu.write_bytes(b"test-fmu")
        self.digest = _sha256(self.fmu)
        self.manifest = ModelicaBuildManifest(
            "1.0", _BUILD_ID, "Example", self.workspace.source_snapshot,
            ModelicaManifestFile(self.workspace.fmu_relative_path, self.digest),
            ModelicaManifestCompiler("TestCompiler", "1.0"), ModelicaManifestFmi("2.0", "cs"),
        )

    def publish(self):
        return self.store.publish_verified_build(
            self.workspace, self.fmu, self.digest, manifest=self.manifest,
        )

    def reject(self, stage=None):
        with self.assertRaises(EngineError) as raised:
            self.publish()
        error = raised.exception
        self.assertIs(error.code, ErrorCode.MODELICA_STAGING_ERROR)
        self.assertEqual(error.details["build_id"], _BUILD_ID)
        self.assertTrue(error.details["stage"])
        if stage:
            self.assertEqual(error.details["stage"], stage)
        self.assertFalse(self.target.exists())
        self.assertTrue(self.directory.is_dir())
        return error

    def test_explicit_manifest_has_exact_layout_and_verified_hashes(self) -> None:
        published = self.publish()
        self.assertEqual(self.target / "model/model.fmu", published)
        self.assertFalse(self.directory.exists())
        self.assertEqual(
            {".farcel-modelica-staging", "source", "model", "manifest.json"},
            {p.name for p in self.target.iterdir()},
        )
        self.assertEqual({"model.mo"}, {p.name for p in (self.target / "source").iterdir()})
        self.assertEqual({"model.fmu"}, {p.name for p in published.parent.iterdir()})
        raw = (self.target / "manifest.json").read_bytes()
        self.assertNotIn(str(self.root).encode(), raw)
        self.assertNotIn(self.root.as_posix().encode(), raw)
        manifest = decode_manifest(raw)
        self.assertEqual(self.manifest, manifest)
        self.assertEqual(_sha256(self.target / "source/model.mo"), manifest.source.sha256)
        self.assertEqual(_sha256(published), manifest.fmu.sha256)
        self.assertEqual(_BUILD_ID, (self.target / ".farcel-modelica-staging").read_text())
        files = LocalModelicaBuildInspectionStore().inspect(self.root, _BUILD_ID)
        self.assertIs(files.state, ModelicaBuildStatus.PUBLISHED_UNREGISTERED)
        self.assertEqual(self.manifest, files.manifest)

    def test_manifest_is_required_keyword_only_and_none_cannot_publish(self) -> None:
        with self.assertRaises(TypeError):
            self.store.publish_verified_build(self.workspace, self.fmu, self.digest, self.manifest)
        with self.assertRaises(TypeError):
            self.store.publish_verified_build(self.workspace, self.fmu, self.digest)
        with self.assertRaises(EngineError):
            self.store.publish_verified_build(self.workspace, self.fmu, self.digest, manifest=None)
        self.assertFalse(self.target.exists())
        self.assertTrue(self.fmu.exists())

    def test_default_rejects_unexpected_manifest(self) -> None:
        path = self.directory / "manifest.json"
        path.write_bytes(b"keep")
        with self.assertRaises(EngineError):
            self.publish()
        self.assertEqual(b"keep", path.read_bytes())
        self.assertFalse(self.target.exists())

    def test_existing_manifest_never_overwritten(self) -> None:
        path = self.directory / "manifest.json"
        path.write_bytes(b"keep")
        error = self.reject("manifest_create")
        self.assertEqual("manifest", error.details["field"])
        self.assertEqual(b"keep", path.read_bytes())
        self.assertTrue(self.fmu.is_file())

    def test_exclusive_create_refuses_late_collision(self) -> None:
        original = Path.open

        def collide(path, mode="r", *args, **kwargs):
            if path.name == "manifest.json" and "x" in mode:
                with original(path, "xb") as stream:
                    stream.write(b"keep")
            return original(path, mode, *args, **kwargs)

        with patch.object(Path, "open", collide):
            self.reject("manifest_create")
        self.assertEqual(b"keep", (self.directory / "manifest.json").read_bytes())

    def test_target_conflict_preserves_existing_package(self) -> None:
        self.target.mkdir(parents=True)
        sentinel = self.target / "manifest.json"
        sentinel.write_bytes(b"existing")
        with self.assertRaises(EngineError) as raised:
            self.publish()
        self.assertIs(raised.exception.code, ErrorCode.MODELICA_OUTPUT_CONFLICT)
        self.assertEqual(b"existing", sentinel.read_bytes())
        self.assertEqual([sentinel], list(self.target.iterdir()))

    def test_wrong_build_id_and_digests_rejected_before_copy(self) -> None:
        m = self.manifest
        other = "d" * 32
        for field, candidate in (
            ("build_id", replace(
                m, build_id=other,
                source=replace(m.source, relative_path=m.source.relative_path.replace(_BUILD_ID, other)),
                fmu=replace(m.fmu, relative_path=m.fmu.relative_path.replace(_BUILD_ID, other)),
            )),
            ("source.sha256", replace(m, source=replace(m.source, sha256="f" * 64))),
            ("fmu.sha256", replace(m, fmu=replace(m.fmu, sha256="f" * 64))),
        ):
            self.manifest = candidate
            error = self.reject("manifest_validation")
            self.assertEqual("manifest." + field, error.details["field"])
            self.assertFalse((self.directory / "model").exists())

    def test_workspace_path_disagreements_are_not_used_for_io(self) -> None:
        original = self.workspace
        for field, changed in (
            ("source.relative_path", replace(original, source_snapshot=replace(
                original.source_snapshot, relative_path="elsewhere.mo"))),
            ("fmu.relative_path", replace(original, fmu_relative_path="elsewhere.fmu")),
        ):
            self.workspace = changed
            error = self.reject("manifest_validation")
            self.assertEqual("manifest." + field, error.details["field"])

    def test_different_original_root_identity_is_rejected(self) -> None:
        other = self.root.parent / "OtherProject"
        other.mkdir()
        self.assertFalse(os.path.samefile(self.root, other))
        self.workspace = replace(self.workspace, original_root=other)
        with self.assertRaises(EngineError) as raised:
            self.store.verify_source_snapshot(self.workspace)
        self.assertIs(raised.exception.code, ErrorCode.MODELICA_STAGING_ERROR)
        self.assertEqual("snapshot_verify", raised.exception.details["stage"])
        self.reject("workspace_verify")
        self.store.discard_workspace(self.workspace)
        self.assertTrue(self.fmu.is_file())

    def test_original_parent_component_not_hidden_by_resolve(self) -> None:
        child = self.root / "child"
        child.mkdir()
        root = child / ".."
        with self.assertRaises(EngineError):
            self.store.prepare_source_snapshot(root, self.root / "Example.mo", "d" * 32)
        self.assertFalse((self.directory.parent / ("build-" + "d" * 32)).exists())
        self.workspace = replace(self.workspace, original_root=root)
        with self.assertRaises(EngineError) as raised:
            self.publish()
        self.assertEqual("workspace_verify", raised.exception.details["stage"])
        self.assertTrue(self.fmu.exists())
        self.assertFalse((self.root / "modelica-builds").exists())

    def test_replaced_workspace_with_matching_marker_preserved(self) -> None:
        original = self.directory.with_name("original")
        self.directory.rename(original)
        shutil.copytree(original, self.directory)
        self.reject("workspace_verify")
        self.store.discard_workspace(self.workspace)
        self.assertTrue(self.fmu.is_file())
        self.assertTrue((original / "compiler-output/Example.fmu").is_file())

    def test_bad_marker_preserves_workspace(self) -> None:
        marker = self.directory / ".farcel-modelica-staging"
        marker.write_bytes(b"untrusted")
        self.reject("workspace_verify")
        self.assertEqual(b"untrusted", marker.read_bytes())

    def test_unknown_compiler_output_is_not_removed(self) -> None:
        sentinel = self.fmu.parent / "keep.txt"
        sentinel.write_bytes(b"user")
        self.reject()
        self.assertEqual(b"user", sentinel.read_bytes())
        self.assertTrue(self.fmu.exists())

    def test_compiler_side_files_block_publication_and_are_preserved(self) -> None:
        extras = ("intermediate.c", "compile.log", "temporary.bin")
        for name in extras:
            (self.fmu.parent / name).write_bytes(b"temporary")
        self.reject("fmu_verify")
        for name in extras:
            self.assertEqual(b"temporary", (self.fmu.parent / name).read_bytes())

    def test_extra_source_entry_blocks_publication(self) -> None:
        sentinel = self.directory / "source/keep"
        sentinel.write_bytes(b"keep")
        self.reject()
        self.assertEqual(b"keep", sentinel.read_bytes())
        self.assertTrue(self.fmu.exists())

    def test_unexpected_file_cannot_be_consumed_as_compiler_output(self) -> None:
        self.fmu = self.fmu.rename(self.fmu.with_name("keep.txt"))
        self.reject("fmu_verify")
        self.assertEqual(b"test-fmu", self.fmu.read_bytes())

    def test_reparse_output_is_never_followed(self) -> None:
        original = Path.lstat

        def lstat(path):
            if path == self.fmu.parent:
                return SimpleNamespace(st_mode=0o40755, st_file_attributes=0x400)
            return original(path)

        with patch.object(Path, "lstat", lstat):
            self.reject()
        self.assertEqual(b"test-fmu", self.fmu.read_bytes())

    def test_fmu_outside_workspace_is_untouched(self) -> None:
        self.fmu = self.root / "other.fmu"
        self.fmu.write_bytes(b"test-fmu")
        self.reject()
        self.assertEqual(b"test-fmu", self.fmu.read_bytes())

    def test_fsync_error_preserves_other_package(self) -> None:
        sentinel = self.target.parent / ("build-" + "b" * 32) / "keep"
        sentinel.parent.mkdir(parents=True)
        sentinel.write_bytes(b"other")
        with patch.object(os, "fsync", side_effect=OSError("disk")):
            self.reject("manifest_fsync")
        self.assertEqual(b"other", sentinel.read_bytes())

    def inject_io_failure(self, stage: str) -> None:
        original = Path.open

        def open_file(path, mode="r", *args, **kwargs):
            if path.name != "manifest.json":
                return original(path, mode, *args, **kwargs)
            if mode == "xb" and stage == "create":
                raise PermissionError("denied")
            stream = original(path, mode, *args, **kwargs)
            method = {"write": "write", "flush": "flush", "readback": "read"}[stage]
            if mode == ("rb" if method == "read" else "xb"):
                setattr(stream, method, Mock(side_effect=OSError("disk")))
            return stream

        with patch.object(Path, "open", open_file):
            self.reject("manifest_" + stage)

    def test_create_failure(self) -> None:
        self.inject_io_failure("create")

    def test_write_failure(self) -> None:
        self.inject_io_failure("write")

    def test_flush_failure(self) -> None:
        self.inject_io_failure("flush")

    def test_readback_failure(self) -> None:
        self.inject_io_failure("readback")

    def test_invalid_json_on_readback(self) -> None:
        original = Path.open

        def invalid_read(path, mode="r", *args, **kwargs):
            stream = original(path, mode, *args, **kwargs)
            if path.name == "manifest.json" and mode == "rb":
                stream.read = Mock(return_value=b"{" * os.fstat(stream.fileno()).st_size)
            return stream

        with patch.object(Path, "open", invalid_read):
            self.reject("manifest_readback")

    def test_valid_but_different_manifest_on_readback(self) -> None:
        original = Path.open

        def change_model(path, mode="r", *args, **kwargs):
            stream = original(path, mode, *args, **kwargs)
            if path.name == "manifest.json" and mode == "rb":
                read = stream.read
                stream.read = lambda size: read(size).replace(b"Example", b"Changed")
            return stream

        with patch.object(Path, "open", change_model):
            self.reject("manifest_readback")

    def check_digest_recomputed_after_readback(self, relative, field):
        read = asset_store._read

        def changed_digest(path, **kwargs):
            if path == self.directory / relative and (self.directory / "manifest.json").exists():
                return "0" * 64
            return read(path, **kwargs)

        with patch.object(asset_store, "_read", changed_digest):
            error = self.reject("manifest_verify")
        self.assertEqual(field, error.details["field"])

    def test_source_digest_recomputed_after_readback(self) -> None:
        self.check_digest_recomputed_after_readback("source/model.mo", "manifest.source.sha256")

    def test_fmu_digest_recomputed_after_readback(self) -> None:
        self.check_digest_recomputed_after_readback("model/model.fmu", "manifest.fmu.sha256")

    def mutate_after_write(self, operation) -> None:
        def write_then_mutate(directory, candidate):
            identity = write_verified_manifest(directory, candidate)
            operation(directory)
            return identity

        with patch.object(asset_store, "write_verified_manifest", write_then_mutate):
            self.reject()

    def test_post_write_source_change(self) -> None:
        self.mutate_after_write(lambda d: (d / "source/model.mo").write_bytes(b"changed"))

    def test_post_write_fmu_change(self) -> None:
        self.mutate_after_write(lambda d: (d / "model/model.fmu").write_bytes(b"changed"))

    def test_manifest_hard_link_rejected(self) -> None:
        alias = self.root / "alias"
        self.mutate_after_write(lambda d: os.link(d / "manifest.json", alias))
        self.assertTrue(alias.exists())
        self.assertTrue(alias.samefile(self.directory / "manifest.json"))
        self.assertEqual(2, alias.stat().st_nlink)

    def test_identical_manifest_replacement_rejected(self) -> None:
        def replace_manifest(directory):
            path = directory / "manifest.json"
            temporary = self.root / "new"
            temporary.write_bytes(path.read_bytes())
            temporary.replace(path)

        self.mutate_after_write(replace_manifest)

    def test_same_size_manifest_rewrite_with_restored_mtime(self) -> None:
        def change_manifest(directory):
            path = directory / "manifest.json"
            before = path.stat()
            path.write_bytes(path.read_bytes().replace(b"Example", b"Changed"))
            os.utime(path, ns=(before.st_atime_ns, before.st_mtime_ns))

        self.mutate_after_write(change_manifest)

    def test_replaced_compiler_directory_keeps_both_copies(self) -> None:
        original = self.directory / "compiler-output"
        saved = self.root / "saved"
        original.rename(saved)
        shutil.copytree(saved, original)
        self.reject("fmu_verify")
        self.assertEqual(b"test-fmu", self.fmu.read_bytes())
        self.assertEqual(b"test-fmu", (saved / self.fmu.name).read_bytes())

    def test_late_extra_entry_not_deleted(self) -> None:
        self.mutate_after_write(lambda d: (d / "model/unknown").write_bytes(b"keep"))
        self.assertEqual(b"keep", (self.directory / "model/unknown").read_bytes())

    def test_rename_failure_never_retries_or_falls_back(self) -> None:
        with patch.object(os, "rename", side_effect=PermissionError("denied")) as rename:
            self.reject("publish")
        rename.assert_called_once_with(self.directory, self.target)
        self.assertEqual(self.manifest, decode_manifest((self.directory / "manifest.json").read_bytes()))
        self.assertEqual(self.digest, _sha256(self.directory / "model/model.fmu"))


def _sha256(path: Path) -> str:
    return hashlib.sha256(path.read_bytes()).hexdigest()
