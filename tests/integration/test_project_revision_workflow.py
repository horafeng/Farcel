"""Revision, path and write-state regressions through the public facade."""
from copy import copy, deepcopy
from dataclasses import replace
import hashlib
import json
import os
from pathlib import Path
import shutil
import subprocess
import sys
from tempfile import TemporaryDirectory
import unittest
from unittest.mock import patch

from farcel import create_backend
from farcel.contracts import (
    EngineError, ErrorCode, InputUpdate, ModelicaAdoptionOutcome, ModelicaAdoptionRequest,
    ModelicaAssetStagingRequest,
    SimulationProject,
)
from .test_project_execution_public_api import _project_with_van_der_pol
from .test_modelica_frontend_public_workflow import _publish_synthetic_package


def digest(path):
    return hashlib.sha256(path.read_bytes()).hexdigest()


def timed(project, stop):
    case = project.simulation_cases[0]
    return replace(project, simulation_cases=(replace(case, config=replace(case.config, stop_time=stop)),))


class ProjectRevisionWorkflowTests(unittest.TestCase):
    def setUp(self):
        temp = TemporaryDirectory()
        self.addCleanup(temp.cleanup)
        self.root = Path(temp.name) / "A" / "Project"
        self.backend = create_backend()
        self.project = _project_with_van_der_pol(self.root)
        self.doc = self.root / "project.json"
        self.backend.save_project(self.root, self.project)

    def conflict(self, operation):
        before = self.doc.read_bytes() if self.doc.exists() else None
        with self.assertRaises(EngineError) as raised:
            operation()
        self.assertIs(raised.exception.code, ErrorCode.PROJECT_CONFLICT)
        self.assertEqual(self.doc.read_bytes() if self.doc.exists() else None, before)
        return raised.exception.details

    def test_derived_edit_without_token_cannot_reset_case_after_refresh(self):
        old = self.backend.open_project(self.root)
        # Another editor publishes a valid changed document.
        data = json.loads(self.doc.read_bytes())
        data["simulation_cases"][0]["config"]["stop_time"] = 0.1
        self.doc.write_text(json.dumps(data), encoding="utf-8")
        latest = self.backend.open_project(self.root)
        self.conflict(lambda: self.backend.save_project(self.root, replace(old, name="Old form")))
        self.assertEqual(self.backend.open_project(self.root), latest)

    def test_copies_compete_with_explicit_base_and_intentional_undo(self):
        self.doc.write_bytes(self.doc.read_bytes() + b" \n")
        a = self.backend.open_project_with_revision(self.root)
        self.assertEqual(a.document_sha256, digest(self.doc))
        peer = create_backend()
        b = peer.open_project_with_revision(self.root)
        latest = self.backend.save_project(
            self.root, timed(a.project, 0.1), expected_revision=a.document_sha256)
        self.assertEqual(latest.document_sha256, digest(self.doc))
        old = b.project
        reconstructed = SimulationProject(
            old.project_id, old.name, old.model_assets, old.simulation_cases, old.run_history)
        self.assertEqual(peer.open_project_with_revision(self.root), latest)
        for obj in (old, copy(old), deepcopy(old), reconstructed):
            edited = replace(obj, name="Old form")
            self.conflict(lambda: peer.save_project(self.root, edited, expected_revision=b.document_sha256))
            self.conflict(lambda: peer.save_project(self.root, edited))
        self.assertEqual(peer.open_project(self.root), timed(old, 0.1))
        restored = peer.save_project(self.root, timed(latest.project, 0.02),
                                     expected_revision=latest.document_sha256)
        self.assertEqual(restored.project, old)
        self.assertEqual(restored.document_sha256, digest(self.doc))

    def test_stale_run_and_batch_reject_before_progress_preserving_results(self):
        current, record, result = self.backend.run_project_case(self.root, self.project, "case-1")
        base = self.backend.open_project_with_revision(self.root)
        self.backend.save_project(self.root, timed(current, 0.1), expected_revision=base.document_sha256)
        old = replace(base.project, name="Old form")
        artifact = self.root / record.result_path
        original = artifact.read_bytes()
        progress = []
        for cmd, case in ((self.backend.run_project_case, "case-1"),
                          (self.backend.run_project_cases, ("case-1",))):
            for kwargs in ({}, {"expected_revision": base.document_sha256}):
                self.conflict(lambda: cmd(self.root, old, case, on_progress=progress.append, **kwargs))
        self.assertEqual(progress, [])
        latest = self.backend.open_project(self.root)
        self.assertEqual(latest, timed(current, 0.1))
        self.assertEqual(latest.run_history, (record,))
        self.assertEqual(list(artifact.parent.iterdir()), [artifact])
        self.assertEqual(artifact.read_bytes(), original)
        self.assertEqual(self.backend.load_project_run(self.root, latest, record.run_id).result, result)

    def test_deleted_document_with_base_is_not_created_again(self):
        token = digest(self.doc)
        self.doc.unlink()
        for cmd in (self.backend.save_project, create_backend().save_project):
            self.conflict(lambda: cmd(self.root, self.project, expected_revision=token))
        self.conflict(lambda: self.backend.run_project_case(
            self.root, self.project, "case-1", expected_revision=token))
        self.assertFalse((self.root / "results").exists())

    def test_graph_and_project_invalid_time_are_configuration_errors(self):
        original = self.doc.read_bytes()
        case = self.project.simulation_cases[0]
        node = case.graph.nodes[0]
        graph = replace(case.graph, nodes=(replace(node, model_path=str(self.root / node.model_path)),))
        for changes in ({"communication_step": s} for s in
                        (0, -1, True, float("nan"), float("inf"), 5e-324, 10**400)):
            config = replace(case.config, **changes)
            project = replace(self.project, simulation_cases=(replace(case, config=config),))
            for op in (lambda: self.backend.validate_graph(graph, config),
                       lambda: self.backend.validate_project(self.root, project),
                       lambda: self.backend.run_project_case(self.root, project, "case-1")):
                with self.subTest(step=config.communication_step, op=op):
                    with self.assertRaises(EngineError) as raised:
                        op()
                    self.assertIs(raised.exception.code, ErrorCode.CONFIG_ERROR)
                    self.assertIn("INVALID_STEP_SIZE", [i["code"] for i in raised.exception.details["issues"]])
                    self.assertEqual(self.doc.read_bytes(), original)
                    self.assertFalse((self.root / "results").exists())

    def test_invalid_schedule_time_remains_a_configuration_issue_before_snapshot(self):
        case = self.project.simulation_cases[0]
        node = case.graph.nodes[0]
        original = self.doc.read_bytes()
        for time in (float("nan"), "bad", True, 10**400):
            config = replace(node.config, input_schedule=(InputUpdate(time),))
            graph = replace(case.graph, nodes=(replace(node, config=config),))
            edited = replace(self.project, simulation_cases=(replace(case, graph=graph),))
            with self.subTest(time=time), self.assertRaises(EngineError) as raised:
                self.backend.run_project_case(
                    self.root, edited, "case-1", expected_revision=digest(self.doc))
            self.assertIs(raised.exception.code, ErrorCode.CONFIG_ERROR)
            self.assertIn("INVALID_INPUT_TIME", [i["code"] for i in raised.exception.details["issues"]])
            self.assertEqual(self.doc.read_bytes(), original)
            self.assertFalse((self.root / "results").exists())

    def test_adoption_and_replay_require_fresh_pair_for_ordinary_edit(self):
        self.backend.migrate_project_schema(self.root)
        build = "b" * 32
        _publish_synthetic_package(self.root, build)
        preview = self.backend.preview_project_modelica_adoption(self.root, build)
        request = ModelicaAdoptionRequest(self.root, preview.evidence, confirmed=True)
        adopted = self.backend.adopt_project_modelica_build(request)
        replay = self.backend.adopt_project_modelica_build(request)
        for outcome, response in ((ModelicaAdoptionOutcome.ADOPTED, adopted),
                                  (ModelicaAdoptionOutcome.ALREADY_REGISTERED, replay)):
            self.assertIs(response.outcome, outcome)
            base = self.backend.open_project_with_revision(self.root)
            self.assertEqual(base.project, response.project)
            self.assertEqual(base.document_sha256, response.document_sha256)
            updated = replace(response.project, name=outcome.value)
            self.backend.save_project(self.root, updated, expected_revision=response.document_sha256)
            self.conflict(lambda: self.backend.save_project(self.root, response.project))
            self.conflict(lambda: self.backend.save_project(
                self.root, replace(response.project, name="stale"), expected_revision=base.document_sha256))
            self.assertEqual(self.backend.open_project(self.root), updated)
            if outcome is ModelicaAdoptionOutcome.ADOPTED:
                # Restore the original name explicitly before testing the other response.
                latest = self.backend.open_project_with_revision(self.root)
                self.backend.save_project(self.root, replace(latest.project, name=base.project.name),
                                          expected_revision=latest.document_sha256)

    def test_typed_config_cannot_use_python_equality_as_write_authority(self):
        data = json.loads(self.doc.read_bytes())
        data["simulation_cases"][0]["graph"]["nodes"][0]["config"]["parameters"] = {"mu": 1}
        self.doc.write_text(json.dumps(data), encoding="utf-8")
        for value in (True, 1.0):
            candidate = self.backend.open_project(self.root)
            candidate.simulation_cases[0].graph.nodes[0].config.parameters["mu"] = value
            self.conflict(lambda: self.backend.save_project(self.root, candidate))
            self.assertIs(type(json.loads(self.doc.read_bytes())["simulation_cases"][0]
                               ["graph"]["nodes"][0]["config"]["parameters"]["mu"]), int)

    def test_compile_rejects_type_only_difference_before_staging(self):
        self.backend.migrate_project_schema(self.root)
        base = self.backend.open_project_with_revision(self.root)
        base.project.simulation_cases[0].graph.nodes[0].config.parameters["mu"] = 1
        self.backend.save_project(self.root, base.project, expected_revision=base.document_sha256)
        edited = self.backend.open_project(self.root)
        edited.simulation_cases[0].graph.nodes[0].config.parameters["mu"] = True
        request = ModelicaAssetStagingRequest(
            project_root=self.root, source_path=self.root / "missing.mo", model_name="Demo")
        self.conflict(lambda: self.backend.compile_project_modelica(edited, request))
        self.assertFalse((self.root / "modelica-builds").exists())

    def test_invalid_project_root_uses_public_error_model(self):
        for root in ("bad\x00name", None):
            with self.subTest(root=root), self.assertRaises(EngineError) as raised:
                self.backend.open_project_with_revision(root)
            self.assertIs(raised.exception.code, ErrorCode.CONFIG_ERROR)

    def test_corrupt_documents_are_rejected_by_read_and_save(self):
        raw = self.doc.read_bytes()
        for broken in (
            b'{"name":"discarded",' + raw[1:],
            raw.replace(b'"Project"', b'"\\ud800"'),
            raw.replace(b'0.02', b'NaN'),
            raw.replace(b'0.02', b'1e9999'), raw.replace(b'0.02', b'9' * 400),
            b'[' * 2000 + b']' * 2000, b'\xff', b'{',
        ):
            with self.subTest(sample=broken[:32]):
                self.doc.write_bytes(broken)
                for command in (lambda: create_backend().open_project(self.root),
                                lambda: create_backend().save_project(self.root, self.project)):
                    with self.assertRaises(EngineError) as raised:
                        command()
                    self.assertIs(raised.exception.code, ErrorCode.PROJECT_FORMAT_ERROR)
                    self.assertEqual(self.doc.read_bytes(), broken)

    def test_unknown_after_replace_reports_uncertainty_and_readable_result(self):
        publish = os.replace

        def lost_reply(src, dst):
            publish(src, dst)
            if Path(dst) == self.doc:
                raise OSError("lost acknowledgement")

        with patch.object(os, "replace", lost_reply), self.assertRaises(EngineError) as raised:
            self.backend.run_project_case(self.root, self.project, "case-1")
        self.assertIs(raised.exception.code, ErrorCode.PROJECT_IO_ERROR)
        details = raised.exception.details
        self.assertEqual(details["write_state"], "UNKNOWN")
        self.assertIsNone(details.get("history_committed"))
        self.assertNotIn("orphan_result_path", details)
        latest = self.backend.open_project(self.root)
        self.assertEqual(latest.run_history[0].run_id, details["run_id"])
        self.assertEqual(latest.run_history[0].result_path, details["result_path"])
        self.assertTrue(self.backend.load_project_run(self.root, latest, details["run_id"]).result.successful)
        self.assertFalse((self.root / ".farcel-project.lock").exists())

    def twin(self):
        other = self.root.parents[1] / "B" / "Project"
        shutil.copytree(self.root, other)
        self.addCleanup(os.chdir, Path.cwd())
        os.chdir(self.root.parent)
        return other

    def test_relative_run_pins_project_and_artifacts_before_progress(self):
        other = self.twin()
        before = self.doc.read_bytes()
        updated, record, _ = self.backend.run_project_case(
            "Project", self.project, "case-1", on_progress=lambda _: os.chdir(other.parent))
        self.assertEqual(self.backend.open_project(self.root), updated)
        self.assertTrue((self.root / record.result_path).is_file())
        self.assertEqual((other / "project.json").read_bytes(), before)
        self.assertFalse((other / "results").exists())

    def test_relative_save_pins_path_before_publication(self):
        other = self.twin()
        before = self.doc.read_bytes()
        fsync = os.fsync

        def move_cwd(fd):
            os.chdir(other.parent)
            fsync(fd)

        edited = replace(self.project, name="Saved at A")
        with patch.object(os, "fsync", move_cwd):
            self.backend.save_project("Project", edited, expected_revision=digest(self.doc))
        self.assertEqual(self.backend.open_project(self.root), edited)
        self.assertEqual((other / "project.json").read_bytes(), before)

    def test_batch_pins_root_and_carries_committed_digest(self):
        other = self.twin()
        original = self.doc.read_bytes()
        case = self.project.simulation_cases[0]
        edited = replace(self.project, simulation_cases=(case, replace(case, case_id="two")))
        batch = self.backend.run_project_cases(
            "Project", edited, ("case-1", "two"), expected_revision=digest(self.doc),
            on_progress=lambda _: os.chdir(other.parent))
        self.assertEqual(batch.completed_count, 2)
        self.assertEqual(self.backend.open_project(self.root), batch.updated_project)
        self.assertEqual(len(batch.updated_project.run_history), 2)
        for record in batch.updated_project.run_history:
            self.assertTrue((self.root / record.result_path).is_file())
        self.assertEqual((other / "project.json").read_bytes(), original)
        self.assertFalse((other / "results").exists())

    def test_batch_does_not_refresh_after_intervening_byte_only_edit(self):
        case = self.project.simulation_cases[0]
        edited = replace(self.project, simulation_cases=(case, replace(case, case_id="two")))
        publish = os.replace
        writes = []

        def change_after_commit(src, dst):
            publish(src, dst)
            if Path(dst) == self.doc:
                self.doc.write_bytes(self.doc.read_bytes() + b" \n")
                writes.append(self.doc.read_bytes())

        with patch.object(os, "replace", change_after_commit), self.assertRaises(EngineError) as raised:
            self.backend.run_project_cases(self.root, edited, ("case-1", "two"),
                                           expected_revision=digest(self.doc))
        self.assertIs(raised.exception.code, ErrorCode.PROJECT_CONFLICT)
        self.assertEqual(raised.exception.details["batch_failed_case_number"], 2)
        self.assertEqual(len(writes), 1)
        self.assertEqual(self.doc.read_bytes(), writes[0])
        saved = self.backend.open_project(self.root)
        self.assertEqual(tuple(r.run_id for r in saved.run_history),
                         raised.exception.details["batch_completed_run_ids"])
        self.assertTrue((self.root / saved.run_history[0].result_path).is_file())

    def test_independent_process_cannot_commit_inside_final_replace(self):
        publish = os.replace
        children = []
        # Parent waits at the actual publish boundary until a separate Python
        # interpreter has finished its run and attempted to acquire the guard.
        script = """
from pathlib import Path
import sys
from farcel import create_backend
from farcel.contracts import EngineError, ErrorCode
root = Path(sys.argv[1])
backend = create_backend()
try:
    backend.run_project_case(root, backend.open_project(root), "case-1")
except EngineError as error:
    assert error.code == ErrorCode.PROJECT_CONFLICT
    assert error.details["stage"] == "write_lock"
    assert error.details["history_committed"] is False
    print(error.details["orphan_result_path"])
else:
    raise AssertionError("second process overwrote history")
"""

        def interleave(src, dst):
            if Path(dst) == self.doc:
                child = subprocess.run([sys.executable, "-c", script, str(self.root)],
                                       capture_output=True, text=True, timeout=45)
                self.assertEqual(child.returncode, 0, child.stderr)
                children.append(self.root / child.stdout.strip())
            publish(src, dst)

        with patch.object(os, "replace", interleave):
            current, record, result = self.backend.run_project_case(self.root, self.project, "case-1")
        self.assertEqual(len(children), 1)
        self.assertTrue(children[0].is_file())
        self.assertNotEqual(children[0], self.root / record.result_path)
        self.assertEqual(self.backend.open_project(self.root).run_history, (record,))
        self.assertEqual(self.backend.load_project_run(self.root, current, record.run_id).result, result)
        self.assertFalse((self.root / ".farcel-project.lock").exists())
