"""Exercise adoption through the public backend with a local FMI 2 CS sample."""

from contextlib import ExitStack
import hashlib
from inspect import signature
import json
from pathlib import Path
import shutil
from tempfile import TemporaryDirectory
from typing import get_type_hints
import unittest
from unittest.mock import patch

from farcel import FarcelEngine, contracts, create_backend
from farcel.contracts import (
    EngineError,
    ErrorCode,
    ManifestStatus,
    ModelicaAdoptionEligibility,
    ModelicaAdoptionEvidence,
    ModelicaAdoptionOutcome,
    ModelicaAdoptionPreview,
    ModelicaAdoptionRequest,
    ModelicaAdoptionResult,
    ModelicaBuildStatus,
    SimulationEngine,
    SimulationProject,
)


BUILD_ID = "a" * 32
FMU = Path(__file__).resolve().parents[2] / "examples/fmus/VanDerPol.fmu"


def digest(path: Path) -> str:
    return hashlib.sha256(path.read_bytes()).hexdigest()


class AdoptionPublicContractTests(unittest.TestCase):
    def test_public_types_and_manifest_status_are_exported(self):
        for public_type in (
            ModelicaAdoptionEligibility, ModelicaAdoptionEvidence, ModelicaAdoptionOutcome,
            ModelicaAdoptionPreview, ModelicaAdoptionRequest, ModelicaAdoptionResult, ManifestStatus,
        ):
            self.assertIn(public_type.__name__, contracts.__all__)
        self.assertIs(get_type_hints(ModelicaAdoptionPreview)["manifest_status"], ManifestStatus)
        for internal in ("_ModelicaBuildObservation", "_fingerprint", "ModelicaBuildFiles",
                         "ProjectAdoptionRepository", "LocalJsonProjectRepository"):
            self.assertFalse(hasattr(contracts, internal))

    def test_protocol_and_engine_signatures_agree(self):
        for name, hints in (
            ("preview_project_modelica_adoption",
             {"project_root": str | Path, "build_id": str, "return": ModelicaAdoptionPreview}),
            ("adopt_project_modelica_build",
             {"request": ModelicaAdoptionRequest, "return": ModelicaAdoptionResult}),
        ):
            protocol = getattr(SimulationEngine, name)
            implementation = getattr(FarcelEngine, name)
            self.assertEqual(signature(protocol), signature(implementation))
            self.assertEqual(get_type_hints(protocol), hints)
            self.assertEqual(get_type_hints(implementation), hints)

    def test_default_backend_shares_project_dependencies(self):
        backend = create_backend()
        inspection = backend._modelica_build_inspection_service
        adoption = backend._modelica_adoption_service
        self.assertIs(adoption._inspection._store, inspection._store)
        self.assertIs(adoption._repository, backend._project_repository)
        self.assertIs(adoption._repository, inspection._repository)
        self.assertIs(adoption._inspection._importer, backend._importer)
        self.assertIs(adoption._validator, backend._project_modelica_service._validator)
        self.assertIs(adoption._validator, backend._project_schema_migration_service._validator)


class AdoptionPublicWorkflowTests(unittest.TestCase):
    def setUp(self):
        temp = TemporaryDirectory()
        self.addCleanup(temp.cleanup)
        self.root = Path(temp.name)
        self.backend = create_backend()
        self.project = SimulationProject("p", "采纳测试", schema_version="1.1")
        self.backend.save_project(self.root, self.project)
        self.document = self.root / "project.json"

        # A synthetic publication with a real FMU. The compiler declaration is unverified.
        prefix = f"modelica-builds/build-{BUILD_ID}"
        package = self.root / prefix
        (package / "source").mkdir(parents=True)
        (package / "model").mkdir()
        (package / ".farcel-modelica-staging").write_bytes(BUILD_ID.encode())
        source, fmu = package / "source/model.mo", package / "model/model.fmu"
        source.write_bytes(b"model Example end Example;")
        shutil.copyfile(FMU, fmu)
        manifest = {
            "manifest_schema_version": "1.0", "build_id": BUILD_ID, "model_name": "Example",
            "source": {"relative_path": f"{prefix}/source/model.mo", "sha256": digest(source)},
            "fmu": {"relative_path": f"{prefix}/model/model.fmu", "sha256": digest(fmu)},
            "compiler": {"name": "OpenModelica", "version": "1.26.3"},
            "fmi": {"version": "2.0", "interface_type": "cs"},
        }
        (package / "manifest.json").write_bytes(json.dumps(manifest).encode())

    def snapshot(self):
        return {p.relative_to(self.root): p.read_bytes() if p.is_file() else None
                for p in self.root.rglob("*")}

    def request(self, *, confirmed=True):
        preview = self.backend.preview_project_modelica_adoption(self.root, BUILD_ID)
        return ModelicaAdoptionRequest(self.root, preview.evidence, confirmed)

    def test_preview_is_read_only_and_reports_candidate_and_risk(self):
        before = self.snapshot()
        backend = self.backend
        models = dict(backend._models)
        with ExitStack() as stack:
            guards = [
                stack.enter_context(patch.object(obj, method, side_effect=AssertionError(method)))
                for obj, method in (
                    (backend._project_repository, "save"), (backend._project_repository, "save_if_unchanged"),
                    (backend._modelica_service._compiler, "compile"), (backend, "load_fmu"),
                    (backend, "run_fmu"), (backend._session_factory, "create"),
                )
            ]
            preview = backend.preview_project_modelica_adoption(str(self.root), BUILD_ID)
            for guard in guards:
                guard.assert_not_called()
        self.assertIsInstance(preview, ModelicaAdoptionPreview)
        self.assertIs(preview.eligibility, ModelicaAdoptionEligibility.ELIGIBLE)
        self.assertIs(preview.manifest_status, ManifestStatus.CONSISTENT)
        self.assertIs(preview.inspection.status, ModelicaBuildStatus.PUBLISHED_UNREGISTERED)
        self.assertTrue(preview.inspection.fmi2_cs)
        self.assertEqual(preview.project_id, self.project.project_id)
        self.assertIsInstance(preview.evidence, ModelicaAdoptionEvidence)
        self.assertEqual(preview.evidence.project_id, self.project.project_id)
        self.assertEqual(preview.evidence.build_id, BUILD_ID)
        self.assertEqual(preview.evidence.document_sha256, digest(self.document))
        self.assertEqual(preview.candidate_asset.asset_id, preview.candidate_provenance.fmu_asset_id)
        self.assertEqual(preview.candidate_provenance.build_id, BUILD_ID)
        self.assertIn("MANIFEST_ORIGIN_UNVERIFIED", {issue.code for issue in preview.issues})
        self.assertEqual(self.snapshot(), before)
        self.assertEqual(backend._models, models)

    def test_confirmed_adoption_can_be_reopened_and_inspected(self):
        before = self.snapshot()
        preview = self.backend.preview_project_modelica_adoption(self.root, BUILD_ID)
        request = ModelicaAdoptionRequest(project_root=self.root, evidence=preview.evidence, confirmed=True)
        result = self.backend.adopt_project_modelica_build(request)
        self.assertIsInstance(result, ModelicaAdoptionResult)
        self.assertIs(result.outcome, ModelicaAdoptionOutcome.ADOPTED)
        self.assertEqual(result.project.model_assets, (preview.candidate_asset,))
        self.assertEqual(result.project.modelica_build_provenance, (preview.candidate_provenance,))
        self.assertIs(result.inspection.status, ModelicaBuildStatus.REGISTERED)
        self.assertEqual(result.document_sha256, digest(self.document))
        self.assertEqual(result.document_sha256, request.evidence.expected_project_sha256)
        reopened = create_backend()
        self.assertEqual(reopened.open_project(self.root), result.project)
        self.assertEqual(reopened.list_project_modelica_builds(result.project), (preview.candidate_provenance,))
        self.assertIs(reopened.inspect_project_modelica_build(self.root, BUILD_ID).status,
                      ModelicaBuildStatus.REGISTERED)
        before[Path("project.json")] = self.document.read_bytes()
        self.assertEqual(self.snapshot(), before)

    def test_replay_does_not_save_twice(self):
        request = self.request()
        repo = self.backend._project_repository
        with patch.object(repo, "save_if_unchanged", wraps=repo.save_if_unchanged) as save, \
             patch.object(repo, "save", side_effect=AssertionError("unexpected save")):
            first = self.backend.adopt_project_modelica_build(request)
            before = self.snapshot()
            replay = self.backend.adopt_project_modelica_build(request)
            save.assert_called_once_with(self.root, first.project, request.evidence.document_sha256)
        self.assertIs(replay.outcome, ModelicaAdoptionOutcome.ALREADY_REGISTERED)
        self.assertEqual(replay.project, first.project)
        self.assertEqual(len(replay.project.model_assets), 1)
        self.assertEqual(len(replay.project.modelica_build_provenance), 1)
        self.assertEqual(self.snapshot(), before)

    def test_unconfirmed_request_preserves_service_diagnostic(self):
        request = self.request(confirmed=False)
        before = self.snapshot()
        with self.assertRaises(EngineError) as caught:
            self.backend.adopt_project_modelica_build(request)
        self.assertIs(caught.exception.code, ErrorCode.CONFIG_ERROR)
        self.assertEqual(caught.exception.details["write_state"], "NOT_WRITTEN")
        self.assertEqual(caught.exception.details["issues"][0]["code"], "ADOPTION_CONFIRMATION_REQUIRED")
        self.assertEqual(self.snapshot(), before)

    def test_stale_evidence_is_not_silently_refreshed(self):
        request = self.request()
        self.document.write_bytes(self.document.read_bytes() + b" ")
        before = self.snapshot()
        with self.assertRaises(EngineError) as caught:
            self.backend.adopt_project_modelica_build(request)
        self.assertIs(caught.exception.code, ErrorCode.PROJECT_CONFLICT)
        self.assertEqual(caught.exception.details["write_state"], "NOT_WRITTEN")
        self.assertEqual(self.snapshot(), before)

    def test_legacy_positional_constructor_keeps_inspection_without_adoption(self):
        backend = self.backend
        legacy = FarcelEngine(
            backend._importer, None, None, None, None, backend._project_repository,
            None, None, None, None, None, None, backend._modelica_build_inspection_service,
        )
        request = self.request()
        before = self.snapshot()
        self.assertEqual(legacy.open_project(self.root), self.project)
        self.assertIs(legacy.inspect_project_modelica_build(self.root, BUILD_ID).status,
                      ModelicaBuildStatus.PUBLISHED_UNREGISTERED)
        for method, args in (
            (legacy.preview_project_modelica_adoption, (self.root, BUILD_ID)),
            (legacy.adopt_project_modelica_build, (request,)),
        ):
            with self.subTest(method=method.__name__), self.assertRaises(EngineError) as caught:
                method(*args)
            self.assertIs(caught.exception.code, ErrorCode.NOT_IMPLEMENTED)
        self.assertEqual(self.snapshot(), before)
