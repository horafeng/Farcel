from __future__ import annotations

import hashlib
from pathlib import Path
import shutil
from tempfile import TemporaryDirectory
import unittest
from unittest.mock import patch

from farcel import create_backend
from farcel.contracts import (
    EngineError, HistoricalHashStatus, ModelAsset, ModelicaBuildProvenance,
    ModelicaBuildStatus, ModelicaSourceSnapshot, SimulationProject,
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
        self.assertEqual(1, importer.call_count)
        self.assertEqual(models, self.backend._models)
        self.assertEqual(before, self.snapshot())
        self.assertEqual((self.provenance,), self.backend.list_project_modelica_builds(self.project))

    def test_unregistered_hashes_are_not_verified(self) -> None:
        self.backend.save_project(self.root, SimulationProject("p", "Project"))
        before = self.snapshot()
        result = self.backend.inspect_project_modelica_build(self.root, BUILD_ID)
        self.assertIs(result.status, ModelicaBuildStatus.PUBLISHED_UNREGISTERED)
        self.assertIsNone(result.historical_source_sha256)
        self.assertIs(result.source_hash_status, HistoricalHashStatus.NOT_VERIFIABLE)
        self.assertIs(result.fmu_hash_status, HistoricalHashStatus.NOT_VERIFIABLE)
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
