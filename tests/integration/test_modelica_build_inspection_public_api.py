from __future__ import annotations

from contextlib import ExitStack, contextmanager
from dataclasses import replace
import hashlib
import os
from pathlib import Path
import shutil
from tempfile import TemporaryDirectory
import unittest
from types import SimpleNamespace
from unittest.mock import patch

from farcel import create_backend
from farcel.application.modelica_asset_staging import build_manifest_candidate
from farcel.infrastructure.project import LocalJsonProjectRepository
from farcel.infrastructure.project.modelica_manifest import encode_manifest
from farcel.contracts import (
    EngineError, ErrorCode, HistoricalHashStatus, ModelAsset, ModelicaBuildProvenance,
    GraphSimulationConfig, ModelicaBuildStatus, ModelicaSourceSnapshot, ModelNode,
    ProjectRunRecord, SimulationCase, SimulationGraph, SimulationProject, SimulationState,
)

FMU = Path(__file__).resolve().parents[2] / "examples/fmus/VanDerPol.fmu"
BUILD_ID = "a" * 32


def digest(path: Path) -> str:
    return hashlib.sha256(path.read_bytes()).hexdigest()


class ModelicaBuildInspectionPublicTests(unittest.TestCase):
    def setUp(self) -> None:
        self.temp = TemporaryDirectory()
        self.addCleanup(self.temp.cleanup)
        self.root = Path(self.temp.name)
        self.backend = create_backend()
        self.package = self.root / "modelica-builds" / f"build-{BUILD_ID}"
        (self.package / "source").mkdir(parents=True)
        (self.package / "model").mkdir()
        (self.package / ".farcel-modelica-staging").write_text(BUILD_ID, encoding="utf-8")
        (self.package / "source/model.mo").write_text("model Example end Example;", encoding="utf-8")
        shutil.copyfile(FMU, self.package / "model/model.fmu")
        self.asset = ModelAsset("custom-asset", "Demo", f"modelica-builds/build-{BUILD_ID}/model/model.fmu", digest(self.package / "model/model.fmu"))
        self.provenance = ModelicaBuildProvenance(BUILD_ID, ModelicaSourceSnapshot(f"modelica-builds/build-{BUILD_ID}/source/model.mo", digest(self.package / "source/model.mo")), "Example", "OpenModelica", "1.26.3", "2.0", "cs", self.asset.asset_id)
        self.project = SimulationProject("p", "Project", (self.asset,), schema_version="1.1", modelica_build_provenance=(self.provenance,))
        self.backend.save_project(self.root, self.project)

    def snapshot(self) -> dict[str, bytes | None]:
        return {p.relative_to(self.root).as_posix(): (p.read_bytes() if p.is_file() else None) for p in self.root.rglob("*")}

    @contextmanager
    def read_only(self):
        before = self.snapshot()
        models = dict(self.backend._models)
        repo = self.backend._project_repository
        with ExitStack() as stack:
            spies = [
                stack.enter_context(patch.object(obj, method, side_effect=AssertionError(method)))
                for obj, method in (
                    (repo, "save"), (repo, "save_if_unchanged"),
                    (self.backend._modelica_service._compiler, "compile"),
                    (self.backend, "load_fmu"), (self.backend, "run_fmu"), (self.backend._session_factory, "create"),
                )
            ]
            for target in (
                "farcel.infrastructure.fmpy.session.FMU2Slave.instantiate",
                "farcel.infrastructure.project.modelica_asset_store.LocalModelicaAssetStore.discard_workspace",
                "farcel.infrastructure.project.modelica_asset_store.LocalModelicaAssetStore.discard_published_build",
            ):
                spies.append(stack.enter_context(patch(target, side_effect=AssertionError(target))))
            yield
            for spy in spies:
                spy.assert_not_called()
        self.assertEqual(before, self.snapshot())
        self.assertEqual(models, self.backend._models)

    def assert_early_rejection(self, root: Path) -> None:
        repo = self.backend._project_repository
        with self.read_only(), patch.object(repo, "load_with_revision", wraps=repo.load_with_revision) as read, \
             patch.object(self.backend._importer, "load", wraps=self.backend._importer.load) as load:
            with self.assertRaises(EngineError) as raised:
                self.backend.inspect_project_modelica_build(root, BUILD_ID)
            self.assertIs(raised.exception.code, ErrorCode.PROJECT_IO_ERROR)
            read.assert_not_called()
            load.assert_not_called()

    def test_relative_root_pinned_for_every_dependency(self) -> None:
        original = Path.cwd()
        self.addCleanup(os.chdir, original)
        os.chdir(self.root.parent)
        store = self.backend._modelica_build_inspection_service._store
        repo = self.backend._project_repository
        with self.read_only(), patch.object(store, "inspect", wraps=store.inspect) as inspect, \
             patch.object(repo, "load_with_revision", wraps=repo.load_with_revision) as read, \
             patch.object(self.backend._importer, "load", wraps=self.backend._importer.load) as load:
            result = self.backend.inspect_project_modelica_build(Path(self.root.name), BUILD_ID)
        self.assertIs(result.status, ModelicaBuildStatus.REGISTERED)
        for operation in (inspect, read):
            self.assertEqual([self.root, self.root], [call.args[0] for call in operation.call_args_list])
        load.assert_called_once_with(self.root / self.asset.relative_path)

    def test_parent_component_rejected(self) -> None:
        self.assert_early_rejection(self.root / "modelica-builds/..")

    def test_missing_component_before_parent_rejected(self) -> None:
        self.assert_early_rejection(self.root / "missing/..")

    def make_link(self, path: Path, target: Path) -> None:
        try:
            path.symlink_to(target, target_is_directory=target.is_dir())
        except OSError as exc:
            if getattr(exc, "winerror", None) == 1314:
                self.skipTest(str(exc))
            raise

    def test_real_directory_link_with_parent_rejected(self) -> None:
        target = self.root / "another/child"
        target.mkdir(parents=True)
        self.backend.save_project(target.parent, SimulationProject("other", "Other"))
        link = self.root / "link"
        self.make_link(link, target)
        self.assert_early_rejection(link / "..")

    def test_real_root_and_ancestor_links_rejected(self) -> None:
        with TemporaryDirectory() as folder:
            link = Path(folder) / "link"
            self.make_link(link, self.root)
            self.assert_early_rejection(link)
            self.assert_early_rejection(link / "modelica-builds")

    def test_document_link_to_other_project_rejected(self) -> None:
        with TemporaryDirectory() as folder:
            target = Path(folder) / "project.json"
            self.backend.save_project(target.parent, SimulationProject("other", "Other"))
            document = self.root / "project.json"
            document.unlink()
            self.make_link(document, target)
            self.assert_early_rejection(self.root)

    def test_reparse_root_ancestor_and_document_rejected_without_privileges(self) -> None:
        original = Path.lstat
        for unsafe in (self.root, self.root.parent, self.root / "project.json"):
            def lstat(path):
                info = original(path)
                if path == unsafe:
                    return SimpleNamespace(st_mode=info.st_mode, st_file_attributes=0x400)
                return info

            with self.subTest(path=unsafe), patch.object(Path, "lstat", lstat):
                self.assert_early_rejection(self.root)

    def test_missing_document_rejected_before_repository(self) -> None:
        (self.root / "project.json").unlink()
        self.assert_early_rejection(self.root)

    def test_directory_document_rejected_before_repository(self) -> None:
        document = self.root / "project.json"
        document.unlink()
        document.mkdir()
        self.assert_early_rejection(self.root)

    def test_document_hard_link_to_another_project_rejected(self) -> None:
        with TemporaryDirectory() as folder:
            os.link(self.root / "project.json", Path(folder) / "project.json")
            self.assert_early_rejection(self.root)

    def test_replacement_after_first_read_prevents_import(self) -> None:
        self.seed_document(SimulationProject("p", "P"))
        original = self.backend._project_repository.load_with_revision

        def load(root):
            revision = original(root)
            document = root / "project.json"
            replacement = root / "replacement"
            replacement.write_bytes(document.read_bytes())
            replacement.replace(document)
            return revision

        with self.read_only(), patch.object(self.backend._project_repository, "load_with_revision", load), \
             patch.object(self.backend._importer, "load") as importer:
            result = self.backend.inspect_project_modelica_build(self.root, BUILD_ID)
            importer.assert_not_called()
        self.assertIs(result.status, ModelicaBuildStatus.CONFLICTED)

    def test_invalid_document_keeps_format_error(self) -> None:
        (self.root / "project.json").write_bytes(b"{")
        with self.read_only(), self.assertRaises(EngineError) as raised:
            self.backend.inspect_project_modelica_build(self.root, BUILD_ID)
        self.assertIs(raised.exception.code, ErrorCode.PROJECT_FORMAT_ERROR)

    def test_identical_document_replaced_during_final_read(self) -> None:
        document = self.root / "project.json"
        original = self.backend._project_repository.load_with_revision
        calls = 0

        def load(root):
            nonlocal calls
            revision = original(root)
            calls += 1
            if calls == 2:
                replacement = self.root / "replacement"
                replacement.write_bytes(document.read_bytes())
                replacement.replace(document)
            return revision

        with self.read_only(), patch.object(self.backend._project_repository, "load_with_revision", load):
            result = self.backend.inspect_project_modelica_build(self.root, BUILD_ID)
        self.assertEqual(calls, 2)
        self.assertIs(result.status, ModelicaBuildStatus.CONFLICTED)
        self.assertIsNone(result.metadata)
        self.assertIs(result.fmu_hash_status, HistoricalHashStatus.NOT_CHECKED)

    def seed_document(self, project):
        # Inspection fixtures deliberately include downgraded or unregistered
        # documents that ordinary editor saves must no longer produce.
        LocalJsonProjectRepository().save(self.root, project)

    def inspect_with_project(self, project):
        self.seed_document(project)
        with self.read_only():
            return self.backend.inspect_project_modelica_build(self.root, BUILD_ID)

    def test_case_alias_on_actual_filesystem(self) -> None:
        other = replace(self.asset, asset_id="other", relative_path=self.asset.relative_path.upper())
        alias = self.root / other.relative_path
        if os.name == "nt":
            self.assertTrue(alias.samefile(self.root / self.asset.relative_path))
        result = self.inspect_with_project(SimulationProject("p", "P", (other,)))
        expected = ModelicaBuildStatus.CONFLICTED if alias.exists() else ModelicaBuildStatus.PUBLISHED_UNREGISTERED
        self.assertIs(result.status, expected)

    def test_registered_plus_hard_link_to_fmu(self) -> None:
        other = replace(self.asset, asset_id="other", relative_path="second.fmu")
        os.link(self.root / self.asset.relative_path, self.root / other.relative_path)
        result = self.inspect_with_project(replace(self.project, model_assets=(self.asset, other)))
        self.assertIs(result.status, ModelicaBuildStatus.CONFLICTED)
        self.assertIsNone(result.metadata)
        self.assertIs(result.source_hash_status, HistoricalHashStatus.NOT_CHECKED)

    def test_other_provenance_hard_link_to_source(self) -> None:
        other_id = "b" * 32
        prefix = f"modelica-builds/build-{other_id}"
        source = replace(self.provenance.source_snapshot, relative_path=prefix + "/source/model.mo")
        path = self.root / source.relative_path
        path.parent.mkdir(parents=True)
        os.link(self.package / "source/model.mo", path)
        asset = replace(self.asset, asset_id="other", relative_path=prefix + "/model/model.fmu")
        other = replace(self.provenance, build_id=other_id, source_snapshot=source, fmu_asset_id=asset.asset_id)
        project = replace(self.project, model_assets=(asset,), modelica_build_provenance=(other,))
        self.assertIs(self.inspect_with_project(project).status, ModelicaBuildStatus.CONFLICTED)

    def test_same_content_different_file_is_not_an_alias(self) -> None:
        other = replace(self.asset, asset_id="different", relative_path="second.fmu")
        shutil.copyfile(self.root / self.asset.relative_path, self.root / other.relative_path)
        result = self.inspect_with_project(replace(self.project, model_assets=(self.asset, other)))
        self.assertIs(result.status, ModelicaBuildStatus.REGISTERED)
        self.assertEqual(result.model_asset.asset_id, "custom-asset")

    def test_case_may_use_registered_asset_but_cannot_hide_unregistered_reference(self) -> None:
        node = ModelNode("n", self.asset.relative_path)
        case = SimulationCase("c", "Case", SimulationGraph((node,)), GraphSimulationConfig())
        registered = replace(self.project, simulation_cases=(case,))
        self.assertIs(self.inspect_with_project(registered).status, ModelicaBuildStatus.REGISTERED)
        dangling = SimulationProject("p", "P", simulation_cases=(case,))
        self.assertIs(self.inspect_with_project(dangling).status, ModelicaBuildStatus.CONFLICTED)

    def test_run_record_cannot_alias_source(self) -> None:
        record = ProjectRunRecord("r", "c", SimulationState.COMPLETED, 1.0, 10, "result.json")
        os.link(self.package / "source/model.mo", self.root / record.result_path)
        project = SimulationProject("p", "P", run_history=(record,))
        self.assertIs(self.inspect_with_project(project).status, ModelicaBuildStatus.CONFLICTED)

    def test_registered_staging_only_reports_missing_formal_package(self) -> None:
        staging = self.root / ".farcel-modelica-staging" / self.package.name
        staging.mkdir(parents=True)
        (staging / ".farcel-modelica-staging").write_text(BUILD_ID)
        with self.read_only():
            result = self.backend.inspect_project_modelica_build(self.root, BUILD_ID)
            self.assertIs(result.status, ModelicaBuildStatus.CONFLICTED)
        with TemporaryDirectory() as folder:
            root = Path(folder)
            self.backend.save_project(root, self.project)
            shutil.copytree(staging, root / staging.relative_to(self.root))
            before = (root / "project.json").read_bytes()
            result = self.backend.inspect_project_modelica_build(root, BUILD_ID)
            self.assertIs(result.status, ModelicaBuildStatus.CORRUPTED)
            self.assertIn("REGISTERED_PACKAGE_MISSING", [i.code for i in result.issues])
            self.assertEqual(before, (root / "project.json").read_bytes())

    def test_unsafe_reference_cannot_establish_unregistered_status(self) -> None:
        other = replace(self.asset, relative_path="../outside.fmu")
        result = self.inspect_with_project(SimulationProject("p", "P", (other,)))
        self.assertIs(result.status, ModelicaBuildStatus.UNKNOWN)
        self.assertIsNone(result.metadata)

    def test_reference_reparse_ancestor_stops_before_child_lookup(self) -> None:
        other = replace(self.asset, relative_path="other/model.fmu")
        (self.root / "other").mkdir()
        self.seed_document(SimulationProject("p", "P", (other,)))
        original = Path.lstat

        def lstat(path):
            if path == self.root / "other":
                return SimpleNamespace(st_mode=0o40755, st_file_attributes=0x400)
            self.assertNotEqual(path, self.root / other.relative_path)
            return original(path)

        with self.read_only(), patch.object(Path, "lstat", lstat):
            result = self.backend.inspect_project_modelica_build(self.root, BUILD_ID)
        self.assertIs(result.status, ModelicaBuildStatus.UNKNOWN)

    def test_changed_alias_during_import_invalidates_observation(self) -> None:
        other = replace(self.asset, relative_path="other/second.fmu")
        (self.root / "other").mkdir()
        self.seed_document(SimulationProject("p", "P", (other,)))
        original = self.backend._importer.load

        def load(path):
            metadata = original(path)
            os.link(path, self.root / other.relative_path)
            return metadata

        with patch.object(self.backend._importer, "load", load):
            result = self.backend.inspect_project_modelica_build(self.root, BUILD_ID)
        self.assertIs(result.status, ModelicaBuildStatus.CONFLICTED)
        self.assertIsNone(result.metadata)

    def add_manifest(self):
        path = self.package / "manifest.json"
        path.write_bytes(encode_manifest(build_manifest_candidate(self.provenance, self.asset)))
        return path

    def test_v1_registered_is_read_only(self):
        self.add_manifest()
        with self.read_only():
            result = self.backend.inspect_project_modelica_build(self.root, BUILD_ID)
        self.assertIs(result.status, ModelicaBuildStatus.REGISTERED)
        self.assertIs(result.source_hash_status, HistoricalHashStatus.MATCH)
        self.assertIs(result.fmu_hash_status, HistoricalHashStatus.MATCH)
        self.assertTrue(result.fmi2_cs)
        self.assertNotIn("MANIFEST_ABSENT_HISTORY_UNVERIFIED", {i.code for i in result.issues})

    def test_v1_project_disagreement_prevents_import(self):
        path = self.add_manifest()
        path.write_bytes(path.read_bytes().replace(b"OpenModelica", b"OtherCompiler"))
        with self.read_only(), patch.object(self.backend._importer, "load") as load:
            result = self.backend.inspect_project_modelica_build(self.root, BUILD_ID)
        self.assertIs(result.status, ModelicaBuildStatus.CORRUPTED)
        self.assertIn(("manifest.compiler.name", "MANIFEST_PROJECT_MISMATCH"),
                      {(i.field, i.code) for i in result.issues})
        load.assert_not_called()

    def test_v1_invalid_fmu_with_consistent_hash_is_not_accepted(self):
        fmu = self.root / self.asset.relative_path
        fmu.write_bytes(b"not an FMU")
        self.asset = replace(self.asset, sha256=digest(fmu))
        self.add_manifest()
        result = self.inspect_with_project(SimulationProject("p", "P", schema_version="1.1"))
        self.assertIs(result.status, ModelicaBuildStatus.CORRUPTED)
        self.assertIn("FMU_INSPECTION_FAILED", {i.code for i in result.issues})

    def test_v1_unregistered_does_not_authenticate_origin(self):
        self.add_manifest()
        result = self.inspect_with_project(SimulationProject("p", "P", schema_version="1.1"))
        self.assertIs(result.status, ModelicaBuildStatus.PUBLISHED_UNREGISTERED)
        self.assertIsNone(result.historical_source_sha256)
        self.assertIsNone(result.historical_fmu_sha256)
        self.assertIs(result.source_hash_status, HistoricalHashStatus.NOT_VERIFIABLE)
        self.assertIs(result.fmu_hash_status, HistoricalHashStatus.NOT_VERIFIABLE)
        self.assertIn("MANIFEST_ORIGIN_UNVERIFIED", {i.code for i in result.issues})
        self.assertTrue(result.fmi2_cs)

    def test_manifest_changes_during_import_discard_metadata(self):
        path = self.add_manifest()
        load = self.backend._importer.load
        for mode in ("identical", "whitespace", "remove", "link"):
            with self.subTest(mode=mode):
                self.add_manifest()
                def change(fmu):
                    metadata = load(fmu)
                    if mode == "identical":
                        other = self.root / "temporary"
                        other.write_bytes(path.read_bytes())
                        other.replace(path)
                    elif mode == "whitespace":
                        path.write_bytes(b" " + path.read_bytes())
                    elif mode == "remove":
                        path.unlink()
                    else:
                        os.link(path, self.root / "alias")
                    return metadata
                with patch.object(self.backend._importer, "load", change):
                    result = self.backend.inspect_project_modelica_build(self.root, BUILD_ID)
                self.assertIs(result.status, ModelicaBuildStatus.CONFLICTED)
                self.assertEqual(["INSPECTION_CHANGED"], [issue.code for issue in result.issues])
                self.assertIsNone(result.metadata)
                self.assertIsNone(result.provenance)
                self.assertIsNone(result.model_asset)
                self.assertIs(result.fmu_hash_status, HistoricalHashStatus.NOT_CHECKED)

    def test_corrupt_manifest_never_imported_or_rewritten(self):
        self.add_manifest().write_bytes(b"{")
        with self.read_only(), patch.object(self.backend._importer, "load") as load:
            result = self.backend.inspect_project_modelica_build(self.root, BUILD_ID)
        self.assertIs(result.status, ModelicaBuildStatus.CORRUPTED)
        load.assert_not_called()

    def test_registered_real_fmu_and_success_are_read_only(self) -> None:
        before = self.snapshot()
        models = dict(self.backend._models)
        with patch.object(self.backend._importer, "load", wraps=self.backend._importer.load) as importer, \
             patch.object(self.backend._project_repository, "save", side_effect=AssertionError("save")), \
             patch.object(self.backend._project_repository, "save_if_unchanged", side_effect=AssertionError("save")), \
             patch.object(self.backend._modelica_service, "compile_modelica", side_effect=AssertionError("compiler")), \
             patch.object(self.backend._session_factory, "create", side_effect=AssertionError("runtime")), \
             patch("farcel.infrastructure.project.modelica_asset_store.LocalModelicaAssetStore.discard_workspace", side_effect=AssertionError("delete")), \
             patch("farcel.infrastructure.project.modelica_asset_store.LocalModelicaAssetStore.discard_published_build", side_effect=AssertionError("delete")):
            result = self.backend.inspect_project_modelica_build(self.root, BUILD_ID)
        self.assertIs(result.status, ModelicaBuildStatus.REGISTERED)
        self.assertTrue(result.fmi2_cs)
        self.assertIs(result.source_hash_status, HistoricalHashStatus.MATCH)
        self.assertIs(result.fmu_hash_status, HistoricalHashStatus.MATCH)
        self.assertIn("MANIFEST_ABSENT_HISTORY_UNVERIFIED", {i.code for i in result.issues})
        self.assertEqual(1, importer.call_count)
        self.assertEqual(models, self.backend._models)
        self.assertEqual(before, self.snapshot())
        self.assertEqual((self.provenance,), self.backend.list_project_modelica_builds(self.project))

    def test_unregistered_hashes_are_not_verified(self) -> None:
        self.seed_document(SimulationProject("p", "Project"))
        before = self.snapshot()
        result = self.backend.inspect_project_modelica_build(self.root, BUILD_ID)
        self.assertIs(result.status, ModelicaBuildStatus.PUBLISHED_UNREGISTERED)
        self.assertIsNone(result.historical_source_sha256)
        self.assertIs(result.source_hash_status, HistoricalHashStatus.NOT_VERIFIABLE)
        self.assertIs(result.fmu_hash_status, HistoricalHashStatus.NOT_VERIFIABLE)
        self.assertIn("MANIFEST_ABSENT_HISTORY_UNVERIFIED", {i.code for i in result.issues})
        self.assertEqual(before, self.snapshot())

    def test_corruption_and_missing_are_read_only(self) -> None:
        (self.package / "source/model.mo").write_text("changed", encoding="utf-8")
        before = self.snapshot()
        result = self.backend.inspect_project_modelica_build(self.root, BUILD_ID)
        self.assertIs(result.status, ModelicaBuildStatus.CORRUPTED)
        self.assertIs(result.source_hash_status, HistoricalHashStatus.MISMATCH)
        self.assertEqual(before, self.snapshot())
        absent = self.backend.inspect_project_modelica_build(self.root, "b" * 32)
        self.assertIs(absent.status, ModelicaBuildStatus.NOT_FOUND)
        self.assertEqual(before, self.snapshot())

    def test_marker_and_invalid_id_fail_without_mutation(self) -> None:
        (self.package / ".farcel-modelica-staging").write_text("wrong", encoding="utf-8")
        before = self.snapshot()
        with patch.object(self.backend._importer, "load", side_effect=AssertionError("importer")), \
             patch.object(self.backend._project_repository, "save", side_effect=AssertionError("save")), \
             patch.object(self.backend._modelica_service, "compile_modelica", side_effect=AssertionError("compiler")), \
             patch.object(self.backend._session_factory, "create", side_effect=AssertionError("runtime")), \
             patch("farcel.infrastructure.project.modelica_asset_store.LocalModelicaAssetStore.discard_published_build", side_effect=AssertionError("delete")):
            self.assertIs(self.backend.inspect_project_modelica_build(self.root, BUILD_ID).status, ModelicaBuildStatus.UNKNOWN)
            with self.assertRaises(EngineError):
                self.backend.inspect_project_modelica_build(self.root, "../escape")
        self.assertEqual(before, self.snapshot())
