import hashlib
from dataclasses import replace
import os
from pathlib import Path
import shutil
from tempfile import TemporaryDirectory
import unittest
from unittest.mock import patch

from farcel import create_backend
from farcel.contracts import (
    EngineError,
    ErrorCode,
    GraphSimulationConfig,
    InterfaceType,
    ModelAsset,
    ModelNode,
    ModelNodeConfig,
    SimulationCase,
    SimulationGraph,
    SimulationProject,
    SimulationState,
)


ROOT = Path(__file__).resolve().parents[2]
VAN_DER_POL = ROOT / "examples" / "fmus" / "VanDerPol.fmu"


@unittest.skipUnless(VAN_DER_POL.is_file(), "VanDerPol FMU is unavailable")
class ProjectExecutionPublicApiIntegrationTests(unittest.TestCase):
    def test_first_run_cannot_replace_a_project_created_during_execution(self) -> None:
        with TemporaryDirectory() as directory:
            root = Path(directory)
            runner, creator = create_backend(), create_backend()
            original = _project_with_van_der_pol(root)
            other = SimulationProject("new", "Created during execution")

            def create_once(progress):
                if not (root / "project.json").exists():
                    creator.save_project(root, other)

            with self.assertRaises(EngineError) as raised:
                runner.run_project_case(root, original, "case-1", on_progress=create_once)
            self.assertIs(raised.exception.code, ErrorCode.PROJECT_CONFLICT)
            self.assertFalse(raised.exception.details["history_committed"])
            self.assertTrue((root / raised.exception.details["orphan_result_path"]).is_file())
            self.assertEqual(creator.open_project(root), other)

    def test_first_run_and_current_unsaved_edit_remain_supported(self) -> None:
        with TemporaryDirectory() as directory:
            root = Path(directory)
            backend = create_backend()
            original = _project_with_van_der_pol(root)
            current, first, _ = backend.run_project_case(root, original, "case-1")
            base = backend.open_project_with_revision(root)
            edited = replace(base.project, name="Current unsaved edit")
            updated, second, _ = backend.run_project_case(root, edited, "case-1", expected_revision=base.document_sha256)
            self.assertEqual(updated, replace(edited, run_history=(first, second)))
            self.assertEqual(backend.open_project(root), updated)

    def test_existing_history_and_project_identity_are_preserved(self) -> None:
        with TemporaryDirectory() as directory:
            root = Path(directory)
            backend = create_backend()
            original = _project_with_van_der_pol(root)
            backend.save_project(root, original)
            current, record, result = backend.run_project_case(root, original, "case-1")
            token = backend.open_project_with_revision(root).document_sha256
            for edit in (
                replace(original, project_id="other"),
                replace(current, run_history=(replace(record, result_path="results/bogus.json"),)),
            ):
                with self.subTest(edit=edit.project_id):
                    with self.assertRaises(EngineError) as raised:
                        backend.save_project(root, edit, expected_revision=token)
                    self.assertIs(raised.exception.code, ErrorCode.PROJECT_CONFLICT)
                    self.assertEqual(backend.open_project(root), current)
                    self.assertEqual(backend.load_project_run(root, current, record.run_id).result, result)

    @unittest.skipUnless((ROOT / "examples/fmus/StateSpace-fmi3.fmu").is_file(), "StateSpace missing")
    def test_just_saved_fmi3_array_list_runs_without_reopen(self) -> None:
        with TemporaryDirectory() as directory:
            root = Path(directory)
            model = root / "StateSpace.fmu"
            shutil.copyfile(ROOT / "examples/fmus/StateSpace-fmi3.fmu", model)
            asset = ModelAsset("ss", "StateSpace", model.name, _sha256(model))
            config = ModelNodeConfig(initial_inputs={"u": [4.0, 5.0, 6.0]}, selected_outputs=("y",))
            graph = SimulationGraph((ModelNode("ss", model.name, config),))
            case = SimulationCase("c", "Case", graph, GraphSimulationConfig(stop_time=2, communication_step=1))
            project = SimulationProject("p", "Project", (asset,), (case,))
            backend = create_backend()
            backend.save_project(root, project)
            self.assertTrue(backend.validate_project(root, project).is_valid)
            _, _, result = backend.run_project_case(root, project, "c")
            self.assertEqual(result.node_outputs["ss"]["y"][0], (4.0, 5.0, 6.0))

    def test_progress_callback_cannot_change_run_provenance(self) -> None:
        with TemporaryDirectory() as directory:
            root = Path(directory)
            backend = create_backend()
            project = _project_with_van_der_pol(root)
            case = project.simulation_cases[0]
            case = replace(case, config=replace(case.config, stop_time=0.06))
            project = replace(project, simulation_cases=(case,))
            backend.save_project(root, project)
            parameters = case.graph.nodes[0].config.parameters

            def edit(progress):
                parameters["mu"] = 2.0

            updated, record, result = backend.run_project_case(root, project, "case-1", on_progress=edit)
            self.assertEqual(parameters, {"mu": 2.0})
            artifact = backend.load_project_run(root, updated, record.run_id)
            self.assertEqual(artifact.case_snapshot.graph.nodes[0].config.parameters, {})
            self.assertEqual(backend.open_project(root).simulation_cases, (artifact.case_snapshot,))
            self.assertEqual(backend.run_project_case(root, updated, "case-1")[2], result)

    def test_second_writer_cannot_commit_between_final_check_and_replace(self) -> None:
        with TemporaryDirectory() as directory:
            root = Path(directory)
            first, second = create_backend(), create_backend()
            project = _project_with_van_der_pol(root)
            first.save_project(root, project)
            other = second.open_project(root)
            publish = os.replace
            attempts = []

            def interleave(src, dst):
                if Path(dst) == root / "project.json" and not attempts:
                    attempts.append(True)
                    with self.assertRaises(EngineError) as raised:
                        second.run_project_case(root, other, "case-1")
                    self.assertIs(raised.exception.code, ErrorCode.PROJECT_CONFLICT)
                    self.assertFalse(raised.exception.details["history_committed"])
                    self.assertTrue((root / raised.exception.details["orphan_result_path"]).is_file())
                return publish(src, dst)

            with patch.object(os, "replace", interleave):
                current, record, _ = first.run_project_case(root, project, "case-1")
            self.assertEqual(attempts, [True])
            self.assertEqual(second.open_project(root), current)
            updated, next_record, _ = second.run_project_case(root, current, "case-1")
            self.assertEqual(updated.run_history, (record, next_record))

    def test_saving_an_old_copy_cannot_drop_history_even_from_a_new_backend(self) -> None:
        with TemporaryDirectory() as directory:
            root = Path(directory) / "Project"
            backend = create_backend()
            original = _project_with_van_der_pol(root)
            backend.save_project(root, original)
            current, record, result = backend.run_project_case(root, original, "case-1")

            for writer in (backend, create_backend()):
                with self.assertRaises(EngineError) as raised:
                    writer.save_project(root, original)
                self.assertIs(raised.exception.code, ErrorCode.PROJECT_CONFLICT)

            base = backend.open_project_with_revision(root)
            renamed = replace(base.project, name="Renamed")
            backend.save_project(root, renamed, expected_revision=base.document_sha256)
            reopened = backend.open_project(root)
            self.assertEqual(reopened, renamed)
            self.assertEqual(backend.load_project_run(root, reopened, record.run_id).result, result)

    def test_stale_snapshot_cannot_run_or_erase_another_backends_history(self) -> None:
        with TemporaryDirectory() as directory:
            root = Path(directory) / "Project"
            first, second = create_backend(), create_backend()
            first.save_project(root, _project_with_van_der_pol(root))
            stale = first.open_project(root)
            base = second.open_project_with_revision(root)
            edited = replace(base.project, name="Renamed")
            second.save_project(root, edited, expected_revision=base.document_sha256)
            current, record, result = second.run_project_case(root, edited, "case-1")
            document = (root / "project.json").read_bytes()
            progress = []

            with self.assertRaises(EngineError) as raised:
                first.run_project_case(root, stale, "case-1", on_progress=progress.append)

            self.assertIs(raised.exception.code, ErrorCode.PROJECT_CONFLICT)
            self.assertEqual(progress, [])
            self.assertEqual((root / "project.json").read_bytes(), document)
            self.assertEqual(list((root / "results").iterdir()), [root / record.result_path])
            reopened = first.open_project(root)
            self.assertEqual(reopened, current)
            self.assertEqual(first.load_project_run(root, reopened, record.run_id).result, result)

    def test_edit_during_run_preserves_new_document_and_reports_orphan(self) -> None:
        with TemporaryDirectory() as directory:
            root = Path(directory) / "Project"
            runner, editor = create_backend(), create_backend()
            project = _project_with_van_der_pol(root)
            runner.save_project(root, project)
            base = editor.open_project_with_revision(root)
            edited = replace(base.project, name="Changed during run")
            documents = []

            def edit_once(progress):
                if not documents:
                    editor.save_project(root, edited, expected_revision=base.document_sha256)
                    documents.append((root / "project.json").read_bytes())

            with self.assertRaises(EngineError) as raised:
                runner.run_project_case(root, project, "case-1", on_progress=edit_once)

            self.assertIs(raised.exception.code, ErrorCode.PROJECT_CONFLICT)
            details = raised.exception.details
            self.assertIs(details["history_committed"], False)
            self.assertEqual(details["orphan_result_path"], f"results/{details['run_id']}.json")
            self.assertTrue((root / details["orphan_result_path"]).is_file())
            self.assertEqual((root / "project.json").read_bytes(), documents[0])
            self.assertEqual(runner.open_project(root), edited)

    def test_stale_batch_is_rejected_before_any_case_runs(self) -> None:
        with TemporaryDirectory() as directory:
            root = Path(directory) / "Project"
            backend, editor = create_backend(), create_backend()
            project = _project_with_van_der_pol(root)
            backend.save_project(root, project)
            base = editor.open_project_with_revision(root)
            edited = replace(base.project, name="New name")
            editor.save_project(root, edited, expected_revision=base.document_sha256)

            with self.assertRaises(EngineError) as raised:
                backend.run_project_cases(root, project, ("case-1",))

            self.assertIs(raised.exception.code, ErrorCode.PROJECT_CONFLICT)
            self.assertEqual(raised.exception.details["batch_completed_run_ids"], ())
            self.assertFalse((root / "results").exists())
            self.assertEqual(backend.open_project(root), edited)

    def test_two_public_runs_commit_history_and_make_artifacts_immediately_readable(self) -> None:
        with TemporaryDirectory() as directory:
            root = Path(directory) / "Project"
            original_project = _project_with_van_der_pol(root)
            backend = create_backend()
            backend.save_project(root, original_project)

            project_1, record_1, result_1 = backend.run_project_case(root, original_project, "case-1")
            reopened_1 = backend.open_project(root)
            artifact_1 = backend.load_project_run(root, reopened_1, record_1.run_id)
            project_2, record_2, result_2 = backend.run_project_case(root, project_1, "case-1")
            reopened_2 = backend.open_project(root)
            artifact_2 = backend.load_project_run(root, reopened_2, record_2.run_id)

        self.assertEqual(original_project.run_history, ())
        self.assertEqual(project_1.run_history, (record_1,))
        self.assertEqual(project_2.run_history, (record_1, record_2))
        self.assertEqual(reopened_1, project_1)
        self.assertEqual(reopened_2, project_2)
        self.assertNotEqual(record_1.run_id, record_2.run_id)
        for record, result, artifact in (
            (record_1, result_1, artifact_1),
            (record_2, result_2, artifact_2),
        ):
            self.assertIs(result.completion_state, SimulationState.COMPLETED)
            self.assertEqual((result.completed_steps, result.final_time, result.sample_count), (2, 0.02, 3))
            self.assertIn("x0", result.node_outputs["plant"])
            self.assertEqual(record.case_id, "case-1")
            self.assertEqual(record.completion_state, result.completion_state)
            self.assertEqual(record.final_time, result.final_time)
            self.assertEqual(record.completed_steps, result.completed_steps)
            self.assertTrue(record.run_id)
            self.assertEqual(record.result_path, f"results/{record.run_id}.json")
            self.assertEqual(artifact.run_id, record.run_id)
            self.assertEqual(artifact.project_id, reopened_2.project_id)
            self.assertEqual(artifact.case_snapshot.case_id, record.case_id)
            self.assertEqual(artifact.case_snapshot.graph.nodes[0].model_path, "models/VanDerPol.fmu")
            self.assertEqual(artifact.result, result)

    def test_invalid_project_and_unknown_case_do_not_create_history_or_artifacts(self) -> None:
        with TemporaryDirectory() as directory:
            invalid_root = Path(directory) / "Invalid"
            invalid_project = _project_with_van_der_pol(invalid_root, checksum="0" * 64)
            backend = create_backend()
            backend.save_project(invalid_root, invalid_project)

            with self.assertRaises(EngineError) as invalid:
                backend.run_project_case(invalid_root, invalid_project, "case-1")

            valid_root = Path(directory) / "Valid"
            valid_project = _project_with_van_der_pol(valid_root)
            backend.save_project(valid_root, valid_project)
            with self.assertRaises(EngineError) as unknown:
                backend.run_project_case(valid_root, valid_project, "missing-case")

            self.assertFalse((invalid_root / "results").exists())
            self.assertFalse((valid_root / "results").exists())
            self.assertEqual(backend.open_project(invalid_root).run_history, ())
            self.assertEqual(backend.open_project(valid_root).run_history, ())

        self.assertEqual(invalid.exception.code, ErrorCode.CONFIG_ERROR)
        self.assertIn(
            "ASSET_CHECKSUM_MISMATCH",
            tuple(issue["code"] for issue in invalid.exception.details["issues"]),
        )
        self.assertEqual(unknown.exception.code, ErrorCode.CONFIG_ERROR)
        self.assertEqual(unknown.exception.details["issues"][0]["code"], "UNKNOWN_CASE_ID")


def _project_with_van_der_pol(root: Path, checksum: str | None = None) -> SimulationProject:
    model_path = root / "models" / VAN_DER_POL.name
    model_path.parent.mkdir(parents=True)
    shutil.copyfile(VAN_DER_POL, model_path)
    relative_path = "models/VanDerPol.fmu"
    asset = ModelAsset(
        "vdp",
        "Van der Pol",
        relative_path,
        _sha256(model_path) if checksum is None else checksum,
    )
    case = SimulationCase(
        "case-1",
        "Nominal",
        SimulationGraph(
            nodes=(
                ModelNode(
                    "plant",
                    relative_path,
                    ModelNodeConfig(
                        selected_outputs=("x0",),
                        execution_interface=InterfaceType.CO_SIMULATION,
                    ),
                ),
            )
        ),
        GraphSimulationConfig(stop_time=0.02, communication_step=0.01),
    )
    return SimulationProject("project", "Project", (asset,), (case,))


def _sha256(path: Path) -> str:
    return hashlib.sha256(path.read_bytes()).hexdigest()
