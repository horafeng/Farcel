from dataclasses import replace
from pathlib import Path
import unittest
from unittest.mock import Mock

from farcel.application.modelica_build_inspection import ModelicaBuildInspectionService
from farcel.contracts import (
    EngineError, ErrorCode, HistoricalHashStatus, InterfaceCapability, InterfaceType,
    ModelAsset, ModelicaBuildProvenance, ModelicaBuildStatus, ModelicaSourceSnapshot,
    ModelMetadata, ProjectRevision, SimulationProject,
)
from farcel.contracts.modelica_inspection import ManifestStatus, ModelicaBuildFiles
from farcel.application.modelica_asset_staging import build_manifest_candidate


ID = "a" * 32
PREFIX = f"modelica-builds/build-{ID}"


class ModelicaBuildInspectionTests(unittest.TestCase):
    def setUp(self) -> None:
        self.asset = ModelAsset("legacy-name", "Model", PREFIX + "/model/model.fmu", "b" * 64)
        self.provenance = ModelicaBuildProvenance(ID, ModelicaSourceSnapshot(PREFIX + "/source/model.mo", "c" * 64), "Model", "OMC", "1", "2.0", "cs", self.asset.asset_id)
        self.project = SimulationProject("p", "P", (self.asset,), schema_version="1.1", modelica_build_provenance=(self.provenance,))
        self.files = ModelicaBuildFiles(ModelicaBuildStatus.PUBLISHED_UNREGISTERED, True, True, "c" * 64, "b" * 64)
        self.store, self.repo, self.importer = Mock(), Mock(), Mock()
        self.store.project_root.return_value = Path("project")
        self.store.document_identity.return_value = (1, 2)
        self.store.reference_identities.return_value = ((1, 3), (1, 4))
        self.store.inspect.return_value = self.files
        self.repo.load_with_revision.return_value = ProjectRevision(self.project, "d" * 64)
        self.importer.load.return_value = ModelMetadata("m", "fmu", "2.0", "Model", (InterfaceType.CO_SIMULATION,), interface_capabilities=(InterfaceCapability(InterfaceType.CO_SIMULATION, can_execute=False), InterfaceCapability(InterfaceType.MODEL_EXCHANGE, can_execute=True)))
        self.service = ModelicaBuildInspectionService(self.store, self.repo, self.importer)

    def inspect(self):
        return self.service.inspect(Path("project"), ID)

    def test_registered_and_cs_capability_is_interface_specific(self) -> None:
        result = self.inspect()
        self.assertIs(result.status, ModelicaBuildStatus.REGISTERED)
        self.assertTrue(result.fmi2_cs)
        self.assertFalse(result.current_platform_cs_executable)
        self.assertIs(result.fmu_hash_status, HistoricalHashStatus.MATCH)
        self.repo.save_if_unchanged.assert_not_called()

    def test_hash_mismatch_and_unknown_history(self) -> None:
        self.store.inspect.return_value = replace(self.files, fmu_sha256="f" * 64)
        self.assertIs(self.inspect().status, ModelicaBuildStatus.CORRUPTED)
        self.repo.load_with_revision.return_value = ProjectRevision(SimulationProject("p", "P"), "d" * 64)
        result = self.inspect()
        self.assertIs(result.status, ModelicaBuildStatus.PUBLISHED_UNREGISTERED)
        self.assertIs(result.fmu_hash_status, HistoricalHashStatus.NOT_VERIFIABLE)

    def test_ambiguous_associations_and_revision_changes_conflict(self) -> None:
        bad = replace(self.project, model_assets=(self.asset, self.asset))
        self.repo.load_with_revision.return_value = ProjectRevision(bad, "d" * 64)
        self.assertIs(self.inspect().status, ModelicaBuildStatus.CONFLICTED)
        self.repo.load_with_revision.side_effect = (ProjectRevision(self.project, "d" * 64), ProjectRevision(self.project, "e" * 64))
        self.assertIs(self.inspect().status, ModelicaBuildStatus.CONFLICTED)

    def test_parse_failure_and_wrong_interface(self) -> None:
        self.importer.load.side_effect = EngineError(ErrorCode.IMPORT_ERROR, "bad")
        self.assertIs(self.inspect().status, ModelicaBuildStatus.CORRUPTED)
        self.importer.load.side_effect = None
        self.importer.load.return_value = replace(self.importer.load.return_value, fmi_version="3.0")
        self.assertIs(self.inspect().status, ModelicaBuildStatus.CORRUPTED)

    def test_repository_error_is_not_converted_to_unregistered(self) -> None:
        self.repo.load_with_revision.side_effect = EngineError(ErrorCode.PROJECT_IO_ERROR, "missing")
        with self.assertRaises(EngineError) as raised:
            self.inspect()
        self.assertIs(raised.exception.code, ErrorCode.PROJECT_IO_ERROR)

    def test_duplicate_build_id_and_asset_path_conflict(self) -> None:
        for project in (
            replace(self.project, modelica_build_provenance=(self.provenance, self.provenance)),
            replace(self.project, model_assets=(self.asset, replace(self.asset, asset_id="other"))),
        ):
            with self.subTest(project=project):
                self.repo.load_with_revision.return_value = ProjectRevision(project, "d" * 64)
                self.assertIs(self.inspect().status, ModelicaBuildStatus.CONFLICTED)

    def test_missing_link_and_reserved_asset_collision_are_conflicts(self) -> None:
        cases = (
            replace(self.project, model_assets=()),
            SimulationProject("p", "P", (ModelAsset(f"modelica-build-{ID}", "other", "models/other.fmu", "e" * 64),)),
        )
        for project in cases:
            with self.subTest(project=project):
                self.repo.load_with_revision.return_value = ProjectRevision(project, "d" * 64)
                self.assertIs(self.inspect().status, ModelicaBuildStatus.CONFLICTED)

    def test_source_mismatch_invalid_hash_and_missing_cs(self) -> None:
        self.store.inspect.return_value = replace(self.files, source_sha256="e" * 64)
        self.assertIs(self.inspect().source_hash_status, HistoricalHashStatus.MISMATCH)
        self.store.inspect.return_value = self.files
        bad = replace(self.provenance, source_snapshot=replace(self.provenance.source_snapshot, sha256="bad"))
        self.repo.load_with_revision.return_value = ProjectRevision(replace(self.project, modelica_build_provenance=(bad,)), "d" * 64)
        self.assertIs(self.inspect().status, ModelicaBuildStatus.CORRUPTED)
        self.repo.load_with_revision.return_value = ProjectRevision(self.project, "d" * 64)
        self.importer.load.return_value = replace(self.importer.load.return_value, interface_types=(InterfaceType.MODEL_EXCHANGE,))
        self.assertIs(self.inspect().status, ModelicaBuildStatus.CORRUPTED)

    def test_file_changes_during_import_are_conflicted(self) -> None:
        self.store.inspect.side_effect = (self.files, replace(self.files, fmu_sha256="f" * 64))
        result = self.inspect()
        self.assertIs(result.status, ModelicaBuildStatus.CONFLICTED)
        self.assertIsNone(result.metadata)
        self.assertIs(result.fmu_hash_status, HistoricalHashStatus.NOT_CHECKED)

    def test_registered_without_published_package_even_when_staging(self) -> None:
        for state in (ModelicaBuildStatus.STAGING, ModelicaBuildStatus.NOT_FOUND):
            with self.subTest(state=state):
                self.store.inspect.return_value = ModelicaBuildFiles(state)
                result = self.inspect()
                self.assertIs(result.status, ModelicaBuildStatus.CORRUPTED)
                self.assertIn("REGISTERED_PACKAGE_MISSING", [i.code for i in result.issues])
                self.assertIsNone(result.metadata)
        self.importer.load.assert_not_called()

    def test_staging_and_duplicate_without_registration(self) -> None:
        self.repo.load_with_revision.return_value = ProjectRevision(SimulationProject("p", "P"), "d" * 64)
        for state in (ModelicaBuildStatus.STAGING, ModelicaBuildStatus.CONFLICTED):
            self.store.inspect.return_value = ModelicaBuildFiles(state)
            self.assertIs(self.inspect().status, state)
        self.importer.load.assert_not_called()

    def test_other_provenance_sharing_asset_invalidates_hash_matches(self) -> None:
        other = replace(self.provenance, build_id="f" * 32)
        project = replace(self.project, modelica_build_provenance=(self.provenance, other))
        self.repo.load_with_revision.return_value = ProjectRevision(project, "d" * 64)
        result = self.inspect()
        self.assertIs(result.status, ModelicaBuildStatus.CONFLICTED)
        self.assertIsNone(result.metadata)
        self.assertIs(result.fmu_hash_status, HistoricalHashStatus.NOT_CHECKED)
        self.assertIs(result.source_hash_status, HistoricalHashStatus.NOT_CHECKED)
        self.importer.load.assert_not_called()

    def test_generated_id_collision_with_existing_legacy_registration(self) -> None:
        other = replace(self.asset, asset_id=f"modelica-build-{ID}", relative_path="models/other.fmu")
        project = replace(self.project, model_assets=(self.asset, other))
        self.repo.load_with_revision.return_value = ProjectRevision(project, "d" * 64)
        self.assertIs(self.inspect().status, ModelicaBuildStatus.CONFLICTED)

    def with_manifest(self):
        candidate = build_manifest_candidate(self.provenance, self.asset)
        self.files = replace(self.files, manifest=candidate, manifest_status=ManifestStatus.CONSISTENT,
                             manifest_identity=(1, 2, 1), manifest_sha256="a" * 64)
        self.store.inspect.return_value = self.files

    def test_all_project_fields_must_match_manifest(self):
        self.with_manifest()
        p, a = self.provenance, self.asset
        for field, provenance, asset in (
            ("build_id", replace(p, build_id="e" * 32), a),
            ("model_name", replace(p, model_name="Other"), a),
            ("source.relative_path", replace(p, source_snapshot=replace(p.source_snapshot, relative_path="other.mo")), a),
            ("source.sha256", replace(p, source_snapshot=replace(p.source_snapshot, sha256="d" * 64)), a),
            ("fmu.relative_path", p, replace(a, relative_path="other.fmu")),
            ("fmu.sha256", p, replace(a, sha256="a" * 64)),
            ("compiler.name", replace(p, compiler_name="Other"), a),
            ("compiler.version", replace(p, compiler_version="2"), a),
            ("fmi.version", replace(p, fmi_version="3.0"), a),
            ("fmi.interface_type", replace(p, fmu_type="me"), a),
        ):
            with self.subTest(field=field):
                project = replace(self.project, model_assets=(asset,), modelica_build_provenance=(provenance,))
                self.repo.load_with_revision.return_value = ProjectRevision(project, "d" * 64)
                result = self.inspect()
                self.assertIs(result.status, ModelicaBuildStatus.CORRUPTED)
                self.assertIn(("manifest." + field, "MANIFEST_PROJECT_MISMATCH"),
                              [(i.field, i.code) for i in result.issues])
        self.importer.load.assert_not_called()
        self.repo.save_if_unchanged.assert_not_called()

    def test_manifest_observation_changes_clear_all_evidence(self):
        self.with_manifest()
        for change in (
            {"manifest_identity": (1, 3, 1)}, {"manifest_identity": (1, 2, 2)},
            {"manifest_sha256": "e" * 64}, {"manifest": replace(self.files.manifest, model_name="Other")},
            {"manifest_status": ManifestStatus.ABSENT, "manifest": None},
        ):
            self.store.inspect.side_effect = (self.files, replace(self.files, **change))
            result = self.inspect()
            self.assertIs(result.status, ModelicaBuildStatus.CONFLICTED)
            self.assertEqual(["INSPECTION_CHANGED"], [i.code for i in result.issues])
            for value in (result.model_asset, result.provenance, result.metadata, result.fmi2_cs,
                          result.current_platform_cs_executable, result.source_sha256, result.fmu_sha256,
                          result.historical_source_sha256, result.historical_fmu_sha256):
                self.assertIsNone(value)
            self.assertIs(result.source_hash_status, HistoricalHashStatus.NOT_CHECKED)
            self.assertIs(result.fmu_hash_status, HistoricalHashStatus.NOT_CHECKED)

    def test_v1_dual_interface_and_non_executable_cs(self):
        self.with_manifest()
        self.importer.load.return_value = replace(
            self.importer.load.return_value,
            interface_types=(InterfaceType.CO_SIMULATION, InterfaceType.MODEL_EXCHANGE),
        )
        result = self.inspect()
        self.assertIs(result.status, ModelicaBuildStatus.REGISTERED)
        self.assertTrue(result.fmi2_cs)
        self.assertFalse(result.current_platform_cs_executable)

    def test_v1_me_only_wrong_version_unsupported_and_broken_fmus(self):
        self.with_manifest()
        metadata = self.importer.load.return_value
        for model in (replace(metadata, fmi_version="3.0"),
                      replace(metadata, interface_types=(InterfaceType.MODEL_EXCHANGE,))):
            self.importer.load.return_value = model
            self.assertIs(self.inspect().status, ModelicaBuildStatus.CORRUPTED)
        for code, expected in ((ErrorCode.UNSUPPORTED_FMI, ModelicaBuildStatus.UNKNOWN),
                               (ErrorCode.IMPORT_ERROR, ModelicaBuildStatus.CORRUPTED)):
            self.importer.load.side_effect = EngineError(code, "failed")
            self.assertIs(self.inspect().status, expected)
