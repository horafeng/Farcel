from contextlib import ExitStack
from dataclasses import FrozenInstanceError, replace
import hashlib
import json
import multiprocessing
import os
from pathlib import Path
import shutil
from tempfile import TemporaryDirectory
import unittest
from unittest.mock import patch
from zipfile import ZipFile

from farcel import create_backend
from farcel.application.modelica_adoption import ModelicaAdoptionService
from farcel.contracts import (
    EngineError, ErrorCode, GraphSimulationConfig, InterfaceType, ModelAsset, ModelicaBuildStatus,
    ModelNode, ProjectRunRecord, SimulationCase, SimulationGraph, SimulationProject, SimulationState,
    ValidationIssue, ValidationReport,
)
from farcel.contracts.modelica_adoption import (
    ModelicaAdoptionEligibility as Eligibility, ModelicaAdoptionOutcome as Outcome, ModelicaAdoptionRequest,
)
from farcel.contracts.modelica_inspection import ManifestStatus
from farcel.infrastructure.project import json_repository
from farcel.infrastructure.project.modelica_build_inspection_store import LocalModelicaBuildInspectionStore


FMUS = Path(__file__).resolve().parents[2] / "examples/fmus"
ID = "a" * 32
OTHER = "b" * 32


def digest(path):
    return hashlib.sha256(path.read_bytes()).hexdigest()


def swap(path):
    replacement = path.with_name("replacement")
    replacement.write_bytes(path.read_bytes())
    replacement.replace(path)


def adopt_in_other_process(request):
    backend = create_backend()
    service = ModelicaAdoptionService(
        LocalModelicaBuildInspectionStore(), backend._project_repository, backend._importer,
    )
    if service.adopt_project_modelica_build(request).outcome is not Outcome.ADOPTED:
        raise AssertionError("另一个进程未完成首次采纳")


class ModelicaAdoptionTests(unittest.TestCase):
    def setUp(self):
        temp = TemporaryDirectory()
        self.addCleanup(temp.cleanup)
        self.root = Path(temp.name) / "项目"
        self.root.mkdir()
        self.document = self.root / "project.json"
        self.backend = create_backend()
        self.repo = self.backend._project_repository
        self.importer = self.backend._importer
        self.store = LocalModelicaBuildInspectionStore()
        self.service = ModelicaAdoptionService(self.store, self.repo, self.importer)
        self.project = SimulationProject("project", "测试项目", schema_version="1.1")
        self.repo.save(self.root, self.project)
        self.package = self.make_package(ID)
        self.manifest = self.package / "manifest.json"
        self.source = self.package / "source/model.mo"
        self.fmu = self.package / "model/model.fmu"
        self.marker = self.package / ".farcel-modelica-staging"

    def make_package(self, build_id):
        prefix = f"modelica-builds/build-{build_id}"
        package = self.root / prefix
        (package / "source").mkdir(parents=True)
        (package / "model").mkdir()
        (package / ".farcel-modelica-staging").write_bytes(build_id.encode())
        source, fmu = package / "source/model.mo", package / "model/model.fmu"
        source.write_bytes(b"model Example end Example;")
        shutil.copyfile(FMUS / "VanDerPol.fmu", fmu)
        data = {
            "manifest_schema_version": "1.0", "build_id": build_id, "model_name": "Example",
            "source": {"relative_path": prefix + "/source/model.mo", "sha256": digest(source)},
            "fmu": {"relative_path": prefix + "/model/model.fmu", "sha256": digest(fmu)},
            "compiler": {"name": "OpenModelica", "version": "1.26.3"},
            "fmi": {"version": "2.0", "interface_type": "cs"},
        }
        (package / "manifest.json").write_bytes(json.dumps(data).encode())
        return package

    def snapshot(self):
        return {p.relative_to(self.root): p.read_bytes() if p.is_file() else None for p in self.root.rglob("*")}

    def preview(self, build_id=ID):
        return self.service.preview_project_modelica_adoption(self.root, build_id)

    def request(self, build_id=ID):
        preview = self.preview(build_id)
        self.assertIs(preview.eligibility, Eligibility.ELIGIBLE, preview.issues)
        return ModelicaAdoptionRequest(self.root, preview.evidence, True)

    def adopt(self, request):
        return self.service.adopt_project_modelica_build(request)

    def ineligible(self):
        before = self.snapshot()
        result = self.preview()
        self.assertIs(result.eligibility, Eligibility.INELIGIBLE)
        self.assertIsNone(result.candidate_asset)
        self.assertIsNone(result.candidate_provenance)
        self.assertIsNone(result.evidence)
        self.assertTrue(result.issues)
        self.assertEqual(before, self.snapshot())
        return result

    def failure(self, request, state="NOT_WRITTEN"):
        with self.assertRaises(EngineError) as raised:
            self.adopt(request)
        error = raised.exception
        self.assertEqual(request.evidence.build_id, error.details["build_id"])
        self.assertEqual(state, error.details["write_state"])
        self.assertTrue(error.details["issues"])
        self.assertTrue(error.details["stage"])
        self.assertTrue(self.package.exists())
        return error

    def rejected(self, request):
        before = self.snapshot()
        with patch.object(self.repo, "save_if_unchanged") as save:
            error = self.failure(request)
        save.assert_not_called()
        self.assertEqual(before, self.snapshot())
        return error

    def existing_records(self):
        path = self.root / "old.fmu"
        shutil.copyfile(self.fmu, path)
        asset = ModelAsset("old", "旧资产", "old.fmu", digest(path))
        case = SimulationCase("case", "旧案例", SimulationGraph((ModelNode("n", "old.fmu"),)), GraphSimulationConfig())
        record = ProjectRunRecord("run", "case", SimulationState.COMPLETED, 1.0, 100, "result.json")
        (self.root / record.result_path).write_bytes(b"{}")
        self.project = replace(self.project, model_assets=(asset,), simulation_cases=(case,), run_history=(record,))
        self.repo.save(self.root, self.project)
        return path

    def test_preview_evidence_and_result_are_immutable(self):
        before = self.snapshot()
        preview = self.preview()
        self.assertIs(preview.eligibility, Eligibility.ELIGIBLE)
        self.assertEqual(preview.evidence, self.preview().evidence)
        self.assertEqual(before, self.snapshot())
        self.assertIs(preview.manifest_status, ManifestStatus.CONSISTENT)
        self.assertEqual(preview.evidence.manifest_sha256, digest(self.manifest))
        self.assertEqual(preview.evidence.document_sha256, digest(self.document))
        self.assertEqual(preview.candidate_asset.asset_id, "modelica-build-" + ID)
        self.assertEqual(preview.candidate_asset.display_name, "Example")
        self.assertEqual(preview.candidate_asset.sha256, digest(self.fmu))
        self.assertEqual(preview.candidate_provenance.source_snapshot.sha256, digest(self.source))
        self.assertIn("MANIFEST_ORIGIN_UNVERIFIED", {i.code for i in preview.issues})
        with self.assertRaises(FrozenInstanceError):
            preview.evidence = None
        with self.assertRaises(EngineError):
            replace(preview, eligibility=Eligibility.INELIGIBLE)
        result = self.adopt(ModelicaAdoptionRequest(self.root, preview.evidence, True))
        with self.assertRaises(FrozenInstanceError):
            result.outcome = Outcome.ALREADY_REGISTERED
        with self.assertRaises(EngineError):
            replace(result, document_sha256="invalid")

    def test_only_conditional_save_and_no_runtime_compiler_or_cache(self):
        before = self.snapshot()
        cache = dict(self.backend._models)
        with ExitStack() as stack:
            spies = [stack.enter_context(patch.object(obj, method, side_effect=AssertionError(method)))
                     for obj, method in (
                         (self.backend, "load_fmu"), (self.backend, "run_fmu"),
                         (self.backend._modelica_service._compiler, "compile"),
                         (self.backend._session_factory, "create"), (self.repo, "save"),
                         (self.repo, "load_with_revision"),
                     )]
            for target in ("farcel.infrastructure.fmpy.session.FMU2Slave.instantiate",
                           "farcel.infrastructure.project.modelica_asset_store.LocalModelicaAssetStore.discard_published_build"):
                spies.append(stack.enter_context(patch(target, side_effect=AssertionError(target))))
            save = stack.enter_context(patch.object(self.repo, "save_if_unchanged", wraps=self.repo.save_if_unchanged))
            request = self.request()
            self.assertEqual(before, self.snapshot())
            save.assert_not_called()
            result = self.adopt(request)
            self.assertIs(result.outcome, Outcome.ADOPTED)
            save.assert_called_once_with(self.root, result.project, request.evidence.document_sha256)
            for spy in spies:
                spy.assert_not_called()
        self.assertEqual(self.backend._models, cache)
        self.assertEqual(request.evidence.expected_project_sha256, result.document_sha256)
        self.assertEqual(result.document_sha256, digest(self.document))
        before[Path("project.json")] = self.document.read_bytes()
        self.assertEqual(before, self.snapshot())

    def test_preserves_all_existing_records_and_replays_after_restart(self):
        self.existing_records()
        self.make_package(OTHER)
        old = self.adopt(self.request(OTHER)).project
        preview = self.preview()
        request = ModelicaAdoptionRequest(self.root, preview.evidence, True)
        result = self.adopt(request)
        self.assertEqual(replace(old, model_assets=(*old.model_assets, preview.candidate_asset),
                                 modelica_build_provenance=(*old.modelica_build_provenance, preview.candidate_provenance)),
                         result.project)
        self.assertEqual(result.project, self.repo.load(self.root))
        self.assertIs(result.inspection.status, ModelicaBuildStatus.REGISTERED)
        self.service = ModelicaAdoptionService(self.store, self.repo, self.importer)
        before = self.snapshot()
        with patch.object(self.repo, "save_if_unchanged") as save:
            repeated = self.adopt(request)
            self.assertIs(repeated.outcome, Outcome.ALREADY_REGISTERED)
            self.assertEqual(repeated.project, result.project)
            again = self.preview()
            self.assertIs(again.eligibility, Eligibility.ALREADY_REGISTERED)
            self.assertIsNone(again.evidence)
            self.assertIsNone(again.candidate_asset)
            save.assert_not_called()
        self.assertEqual(before, self.snapshot())

    def test_custom_registration_is_read_only(self):
        preview = self.preview()
        asset = replace(preview.candidate_asset, asset_id="custom", display_name="自定义")
        provenance = replace(preview.candidate_provenance, fmu_asset_id=asset.asset_id)
        self.repo.save(self.root, replace(self.project, model_assets=(asset,), modelica_build_provenance=(provenance,)))
        current = self.preview()
        self.assertIs(current.eligibility, Eligibility.ALREADY_REGISTERED)
        self.assertEqual(asset, current.inspection.model_asset)
        self.assertIsNone(current.evidence)
        self.rejected(ModelicaAdoptionRequest(self.root, preview.evidence, True))

    def test_explicit_confirmation_before_io(self):
        request = replace(self.request(), confirmed=False)
        with patch.object(self.repo, "load_adoption_revision") as read:
            error = self.rejected(request)
            read.assert_not_called()
        self.assertEqual(error.code, ErrorCode.CONFIG_ERROR)
        self.assertEqual(error.details["issues"][0]["code"], "ADOPTION_CONFIRMATION_REQUIRED")

    def test_history_registered_and_unregistered_never_get_evidence(self):
        raw = self.manifest.read_bytes()
        request = self.request()
        self.manifest.unlink()
        self.assertIs(self.ineligible().manifest_status, ManifestStatus.ABSENT)
        error = self.rejected(request)
        self.assertEqual((error.details["stage"], error.code), ("manifest", ErrorCode.CONFIG_ERROR))
        self.manifest.write_bytes(raw)
        self.adopt(self.request())
        self.manifest.unlink()
        self.assertIs(self.ineligible().inspection.status, ModelicaBuildStatus.REGISTERED)

    def test_broken_unknown_or_excess_manifest(self):
        for data in (b"{", b'{"manifest_schema_version":"3.0"}', b"x" * 65537):
            self.manifest.write_bytes(data)
            self.ineligible()

    def test_hash_mismatches(self):
        for path in (self.source, self.fmu):
            data = path.read_bytes()
            path.write_bytes(b"changed")
            result = self.ineligible()
            self.assertIn("MANIFEST_HASH_MISMATCH", {i.code for i in result.issues})
            path.write_bytes(data)

    def test_consistent_replacement_requires_fresh_review_and_does_not_authenticate_origin(self):
        request = self.request()
        self.source.write_bytes(b"model Changed end Changed;")
        # Appending a ZIP comment changes the bytes without changing FMI metadata.
        with ZipFile(self.fmu, "a") as archive:
            archive.comment = b"changed"
        manifest = json.loads(self.manifest.read_bytes())
        manifest["source"]["sha256"] = digest(self.source)
        manifest["fmu"]["sha256"] = digest(self.fmu)
        manifest["model_name"] = "Changed"
        self.manifest.write_bytes(json.dumps(manifest).encode())
        self.rejected(request)
        preview = self.preview()
        self.assertIs(preview.eligibility, Eligibility.ELIGIBLE)
        self.assertIn("MANIFEST_ORIGIN_UNVERIFIED", {issue.code for issue in preview.issues})
        self.assertNotEqual(preview.evidence.package_fingerprint, request.evidence.package_fingerprint)

    def test_wrong_fmi_and_broken_fmu_even_with_matching_hash(self):
        request = self.request()
        for data in ((FMUS / "VanDerPol-fmi3.fmu").read_bytes(), b"broken"):
            self.fmu.write_bytes(data)
            manifest = json.loads(self.manifest.read_bytes())
            manifest["fmu"]["sha256"] = digest(self.fmu)
            self.manifest.write_bytes(json.dumps(manifest).encode())
            self.ineligible()
            self.assertIs(self.rejected(request).code, ErrorCode.MODELICA_FMU_INVALID)

    def test_me_only_is_rejected_and_cs_without_host_binary_is_allowed(self):
        model = self.importer.load(self.fmu)
        with patch.object(self.importer, "load", return_value=replace(model, interface_types=(InterfaceType.MODEL_EXCHANGE,))):
            self.ineligible()
        with patch.object(self.importer, "load", return_value=replace(model, interface_capabilities=())):
            self.assertIs(self.preview().eligibility, Eligibility.ELIGIBLE)

    def test_invalid_or_legacy_project(self):
        for project in (replace(self.project, schema_version="1.0"), replace(self.project, project_id=" "),
                        replace(self.project, simulation_cases=(SimulationCase(
                            "case", "bad", SimulationGraph((ModelNode("n", "missing.fmu"),)), GraphSimulationConfig()),))):
            self.repo.save(self.root, project)
            self.ineligible()

    def test_duplicate_json_rejected_before_import(self):
        raw = self.document.read_bytes().replace(b"{", b'{"name":"old",', 1)
        self.document.write_bytes(raw)
        with patch.object(self.importer, "load") as load, self.assertRaises(EngineError) as caught:
            self.preview()
        self.assertIs(caught.exception.code, ErrorCode.PROJECT_FORMAT_ERROR)
        load.assert_not_called()
        self.assertEqual(raw, self.document.read_bytes())

    def test_identity_and_whitespace_binding(self):
        for path in (self.source, self.fmu, self.marker, self.manifest, self.document):
            with self.subTest(path=path):
                request = self.request()
                swap(path)
                fresh = self.request().evidence
                if path == self.document:
                    self.assertEqual(fresh.document_sha256, request.evidence.document_sha256)
                    self.assertEqual(fresh.package_fingerprint, request.evidence.package_fingerprint)
                else:
                    self.assertNotEqual(fresh.package_fingerprint, request.evidence.package_fingerprint)
                self.assertNotEqual(fresh.review_fingerprint, request.evidence.review_fingerprint)
                self.rejected(request)
        for path in (self.manifest, self.document):
            request = self.request()
            path.write_bytes(b" " + path.read_bytes())
            fresh = self.request().evidence
            self.assertNotEqual(fresh.review_fingerprint, request.evidence.review_fingerprint)
            if path == self.manifest:
                self.assertNotEqual(fresh.manifest_sha256, request.evidence.manifest_sha256)
                self.assertNotEqual(fresh.package_fingerprint, request.evidence.package_fingerprint)
            self.rejected(request)

    def test_root_timestamp_only_does_not_change_evidence(self):
        request = self.request()
        (self.root / "unknown.txt").write_bytes(b"ignore")
        self.assertEqual(request.evidence, self.request().evidence)
        self.assertIs(self.adopt(request).outcome, Outcome.ADOPTED)

    def test_different_root_with_identical_project_and_build_is_rejected(self):
        request = self.request()
        destination = self.root.parent / "copy"
        shutil.copytree(self.root, destination)
        self.rejected(replace(request, project_root=destination))
        self.assertEqual(self.document.read_bytes(), (destination / "project.json").read_bytes())

    def test_every_evidence_field_recomputed_including_other_build(self):
        self.make_package(OTHER)
        request = self.request()
        for field in ("document_sha256", "manifest_sha256", "package_fingerprint", "references_fingerprint",
                      "review_fingerprint", "expected_project_sha256", "project_id", "build_id"):
            value = OTHER if field == "build_id" else "d" * 64
            with self.subTest(field=field):
                self.rejected(replace(request, evidence=replace(request.evidence, **{field: value})))

    def test_project_edits_and_new_asset_invalidate_request(self):
        request = self.request()
        self.repo.save(self.root, replace(self.project, name="edited"))
        self.rejected(request)
        request = self.request()
        self.existing_records()
        self.rejected(request)

    def commit_elsewhere(self, request):
        process = multiprocessing.get_context("spawn").Process(target=adopt_in_other_process, args=(request,))
        process.start()
        try:
            process.join(30)
            self.assertEqual(0, process.exitcode)
        finally:
            if process.is_alive():
                process.terminate()
                process.join()
            process.close()

    def test_another_build_committed_first_requires_new_preview(self):
        self.make_package(OTHER)
        request = self.request()
        self.commit_elsewhere(self.request(OTHER))
        self.rejected(request)
        result = self.adopt(self.request())
        self.assertIs(result.outcome, Outcome.ADOPTED)
        self.assertEqual([OTHER, ID], [p.build_id for p in result.project.modelica_build_provenance])

    def test_concurrent_identical_registration_is_read_only(self):
        first, other = self.request(), self.request()
        self.commit_elsewhere(other)
        with patch.object(self.repo, "save_if_unchanged") as save:
            result = self.adopt(first)
            self.assertIs(result.outcome, Outcome.ALREADY_REGISTERED)
            self.assertEqual(1, len(result.project.model_assets))
            self.assertEqual(1, len(result.project.modelica_build_provenance))
            save.assert_not_called()

    def test_old_evidence_does_not_match_later_project_edits(self):
        request = self.request()
        result = self.adopt(request)
        self.repo.save(self.root, replace(result.project, name="编辑后"))
        self.assertIs(self.preview().eligibility, Eligibility.ALREADY_REGISTERED)
        self.rejected(request)

    def test_new_manifest_or_fmu_after_registration_blocks_replay(self):
        request = self.request()
        self.adopt(request)
        raw = self.manifest.read_bytes()
        self.manifest.write_bytes(raw.replace(b"Example", b"Another"))
        self.rejected(request)
        self.manifest.write_bytes(raw)
        self.fmu.write_bytes(b"changed")
        self.rejected(request)

    def test_all_previous_references_bound_before_and_after_save(self):
        asset = self.existing_records()
        self.make_package(OTHER)
        previous = self.adopt(self.request(OTHER)).project
        source = self.root / previous.modelica_build_provenance[0].source_snapshot.relative_path
        for path in (asset, source, self.root / "result.json"):
            request = self.request()
            swap(path)
            self.assertNotEqual(self.request().evidence.references_fingerprint,
                                request.evidence.references_fingerprint)
            self.rejected(request)
        request = self.request()
        self.adopt(request)
        swap(asset)
        self.rejected(request)

    def test_in_place_result_change_invalidates_confirmation(self):
        self.existing_records()
        request = self.request()
        result = self.root / "result.json"
        identity = result.stat().st_ino
        result.write_bytes(b'{"updated":true}')
        self.assertEqual(identity, result.stat().st_ino)
        self.assertNotEqual(request.evidence.references_fingerprint,
                            self.request().evidence.references_fingerprint)
        self.rejected(request)

    def test_missing_identity_never_yields_evidence(self):
        files = self.store.inspect(self.root, ID)
        for field in ("manifest_identity", "identity"):
            with patch.object(self.store, "inspect", return_value=replace(files, **{field: ()})):
                self.assertIs(self.ineligible().manifest_status, ManifestStatus.NOT_CHECKED)

    def test_dangling_or_unsafe_result_reference_is_ineligible(self):
        self.existing_records()
        (self.root / "result.json").unlink()
        self.ineligible()
        for path in ("../unsafe", "project.json", self.marker.relative_to(self.root).as_posix(),
                     self.manifest.relative_to(self.root).as_posix(), self.source.relative_to(self.root).as_posix()):
            record = replace(self.project.run_history[0], result_path=path)
            self.repo.save(self.root, replace(self.project, run_history=(record,)))
            self.ineligible()

    def test_occupied_generated_id_or_orphan_asset_and_duplicate_id(self):
        asset = self.preview().candidate_asset
        self.existing_records()
        old = self.project.model_assets[0]
        for assets in ((asset,), (replace(old, asset_id=asset.asset_id),),
                       (replace(asset, asset_id="alias"),), (old, old)):
            self.repo.save(self.root, replace(self.project, model_assets=assets))
            self.ineligible()

    def test_duplicate_build_id_or_orphan_provenance(self):
        self.adopt(self.request())
        doc = json.loads(self.document.read_bytes())
        provenance = doc["modelica_build_provenance"][0]
        for assets, records in (([], [provenance]), (doc["model_assets"], [provenance, provenance])):
            changed = dict(doc, model_assets=assets, modelica_build_provenance=records)
            self.document.write_bytes(json.dumps(changed).encode())
            self.ineligible()

    def test_other_provenance_cannot_claim_candidate_source(self):
        self.make_package(OTHER)
        self.adopt(self.request(OTHER))
        doc = json.loads(self.document.read_bytes())
        doc["modelica_build_provenance"][0]["source_snapshot"]["relative_path"] = self.source.relative_to(self.root).as_posix()
        self.document.write_bytes(json.dumps(doc).encode())
        self.assertIs(self.ineligible().inspection.status, ModelicaBuildStatus.CONFLICTED)

    def test_dangling_case_cannot_be_satisfied_by_adoption(self):
        node = ModelNode("node", self.fmu.relative_to(self.root).as_posix())
        case = SimulationCase("id", "case", SimulationGraph((node,)), GraphSimulationConfig())
        self.repo.save(self.root, replace(self.project, simulation_cases=(case,)))
        self.assertIs(self.ineligible().inspection.status, ModelicaBuildStatus.CONFLICTED)

    def test_hard_links_and_unsafe_document_do_not_authorize(self):
        for path in (self.source, self.fmu, self.manifest, self.marker):
            alias = self.root / "alias"
            os.link(path, alias)
            self.ineligible()
            alias.unlink()
        os.link(self.document, self.root / "alias")
        with patch.object(self.repo, "load_adoption_revision") as load, self.assertRaises(EngineError) as caught:
            self.preview()
        self.assertIs(caught.exception.code, ErrorCode.PROJECT_IO_ERROR)
        load.assert_not_called()

    def test_unsafe_declared_path_rejected_before_validator(self):
        asset = ModelAsset("a", "asset", "../outside.fmu", "e" * 64)
        self.repo.save(self.root, replace(self.project, model_assets=(asset,)))
        with patch.object(self.service._validator, "validate") as validate, patch.object(self.importer, "load") as load:
            self.ineligible()
            validate.assert_not_called()
            load.assert_not_called()

    def test_importer_change_clears_observation(self):
        original = self.importer.load
        def load(path):
            metadata = original(path)
            swap(self.manifest)
            return metadata
        with patch.object(self.importer, "load", load):
            result = self.ineligible()
        self.assertIs(result.manifest_status, ManifestStatus.NOT_CHECKED)
        self.assertIs(result.inspection.status, ModelicaBuildStatus.CONFLICTED)
        self.assertIsNone(result.inspection.metadata)
        self.assertIsNone(result.inspection.source_sha256)

    def test_revision_conflict_no_retry(self):
        request = self.request()
        original = self.repo.save_if_unchanged
        edited = self.document.read_bytes() + b" "
        def race(*args):
            self.document.write_bytes(edited)
            original(*args)
        with patch.object(self.repo, "save_if_unchanged", side_effect=race) as save:
            self.assertIs(self.failure(request).code, ErrorCode.PROJECT_CONFLICT)
        self.assertEqual(1, save.call_count)
        self.assertEqual(edited, self.document.read_bytes())

    def test_temporary_creation_and_fsync_fail_before_replace(self):
        request = self.request()
        before = self.snapshot()
        for target in ("tempfile.NamedTemporaryFile", "os.fsync"):
            with self.subTest(target=target), patch(target, side_effect=PermissionError("denied")), \
                 patch.object(os, "replace") as publish:
                error = self.failure(request)
                publish.assert_not_called()
                self.assertEqual(error.details["stage"], "conditional_save")
                self.assertIs(error.code, ErrorCode.PROJECT_IO_ERROR)
                self.assertEqual(before, self.snapshot())

    def test_temporary_write_failure(self):
        before = self.snapshot()
        request = self.request()
        temporary = json_repository.tempfile.NamedTemporaryFile
        def fail_write(**kwargs):
            stream = temporary(**kwargs)
            def write(text):
                raise OSError("write failed")
            stream.write = write
            return stream
        with patch.object(json_repository.tempfile, "NamedTemporaryFile", fail_write):
            self.failure(request)
        self.assertEqual(before, self.snapshot())

    def test_replace_failure_is_conservatively_unknown(self):
        request = self.request()
        before = self.snapshot()
        with patch.object(os, "replace", side_effect=OSError("replace")) as publish:
            self.failure(request, "UNKNOWN")
        self.assertEqual(1, publish.call_count)
        self.assertEqual(before, self.snapshot())

    def test_replace_then_exception_is_unknown_and_replay_is_read_only(self):
        request = self.request()
        original = os.replace
        def lost(*args):
            original(*args)
            raise OSError("lost")
        with patch.object(os, "replace", side_effect=lost) as publish:
            self.failure(request, "UNKNOWN")
            self.assertEqual(1, publish.call_count)
        self.assertEqual(digest(self.document), request.evidence.expected_project_sha256)
        with patch.object(self.repo, "save_if_unchanged") as save:
            self.assertIs(self.adopt(request).outcome, Outcome.ALREADY_REGISTERED)
            save.assert_not_called()

    def post_failure(self, change):
        request = self.request()
        original = self.repo.save_if_unchanged
        def write(*args):
            original(*args)
            change()
        with patch.object(self.repo, "save_if_unchanged", side_effect=write) as save, \
             patch.object(self.repo, "save") as rollback:
            error = self.failure(request, "WRITTEN_UNVERIFIED")
        self.assertEqual(1, save.call_count)
        rollback.assert_not_called()
        self.assertEqual(error.details["stage"], "post_verify")
        self.assertIn("POST_SAVE_UNVERIFIED", {i["code"] for i in error.details["issues"]})
        self.assertTrue(self.manifest.is_file())
        self.assertTrue(self.source.is_file())
        self.assertTrue(self.fmu.is_file())
        return error

    def test_post_save_read_error_preserves_registration(self):
        with patch.object(self.repo, "load_adoption_revision", wraps=self.repo.load_adoption_revision) as read:
            def fail():
                read.side_effect = EngineError(ErrorCode.PROJECT_IO_ERROR, "读取失败")
            self.assertIs(self.post_failure(fail).code, ErrorCode.PROJECT_IO_ERROR)
        self.assertEqual(len(self.repo.load(self.root).model_assets), 1)

    def test_post_save_different_project_no_rollback(self):
        def change():
            data = json.loads(self.document.read_bytes())
            data["name"] = "并发更新"
            self.document.write_bytes(json.dumps(data).encode())
        self.assertIs(self.post_failure(change).code, ErrorCode.PROJECT_CONFLICT)
        self.assertEqual(self.repo.load(self.root).name, "并发更新")

    def test_post_save_noncanonical_bytes_fail_even_when_object_matches(self):
        self.post_failure(lambda: self.document.write_bytes(self.document.read_bytes() + b" "))
        self.assertEqual(len(self.repo.load(self.root).model_assets), 1)

    def test_post_save_identical_manifest_replaced(self):
        self.post_failure(lambda: swap(self.manifest))
        self.assertEqual(len(self.repo.load(self.root).modelica_build_provenance), 1)

    def test_post_save_reference_replaced(self):
        self.existing_records()
        self.post_failure(lambda: swap(self.root / "result.json"))
        self.assertEqual(len(self.repo.load(self.root).model_assets), 2)

    def test_invalid_candidate_does_not_get_evidence(self):
        request = self.request()
        invalid = ValidationReport((ValidationIssue("asset", "INVALID", "无效"),))
        with patch.object(self.service._validator, "validate", side_effect=(ValidationReport(), invalid) * 2):
            self.assertIn("INVALID", {i.code for i in self.ineligible().issues})
            self.assertEqual(self.rejected(request).details["stage"], "pre_persist")

    def test_final_validation_rechecks_original_document_identity(self):
        request = self.request()
        validator = self.service._validator
        original = validator.validate
        validations = []
        def validate(root, project):
            validations.append(project)
            report = original(root, project)
            if len(validations) == 4:
                swap(self.document)
            return report
        with patch.object(validator, "validate", validate):
            self.assertIs(self.rejected(request).code, ErrorCode.PROJECT_CONFLICT)
        self.assertEqual(4, len(validations))

    def test_reference_change_while_candidate_validated_invalidates_observation(self):
        path = self.existing_records()
        validator = self.service._validator
        original = validator.validate
        def validate(root, project):
            report = original(root, project)
            if len(project.model_assets) == 2:
                swap(path)
            return report
        with patch.object(validator, "validate", validate):
            result = self.ineligible()
        self.assertIs(result.inspection.status, ModelicaBuildStatus.CONFLICTED)
        self.assertIsNone(result.inspection.metadata)
