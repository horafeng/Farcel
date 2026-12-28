import hashlib
from dataclasses import replace
from pathlib import Path
import shutil
from tempfile import TemporaryDirectory
import unittest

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
)


ROOT = Path(__file__).resolve().parents[2]
VAN_DER_POL = ROOT / "examples" / "fmus" / "VanDerPol.fmu"


@unittest.skipUnless(VAN_DER_POL.is_file(), "VanDerPol FMU is unavailable")
class ProjectPublicApiIntegrationTests(unittest.TestCase):
    def test_public_lifecycle_save_open_validate_and_relocation(self) -> None:
        with TemporaryDirectory() as directory:
            first_root = Path(directory) / "LocationA" / "Project"
            project = _project_with_van_der_pol(first_root)
            backend = create_backend()

            backend.save_project(first_root, project)
            opened = backend.open_project(first_root)
            report = backend.validate_project(first_root, opened)

            relocated_root = Path(directory) / "LocationB" / "Project"
            shutil.copytree(first_root, relocated_root)
            relocated = backend.open_project(relocated_root)
            relocated_report = backend.validate_project(relocated_root, relocated)

            self.assertEqual(opened, project)
            self.assertTrue(report.is_valid)
            self.assertTrue(relocated_report.is_valid)
            self.assertEqual(relocated.model_assets[0].relative_path, "models/VanDerPol.fmu")
            self.assertFalse((first_root / "results").exists())

    def test_open_and_save_are_structural_while_validate_checks_asset_integrity(self) -> None:
        with TemporaryDirectory() as directory:
            project_root = Path(directory) / "Project"
            model_path = project_root / "models" / VAN_DER_POL.name
            model_path.parent.mkdir(parents=True)
            shutil.copyfile(VAN_DER_POL, model_path)
            project = SimulationProject(
                "project",
                "Project",
                (ModelAsset("vdp", "Van der Pol", "models/VanDerPol.fmu", "0" * 64),),
            )
            backend = create_backend()

            backend.save_project(project_root, project)
            opened = backend.open_project(project_root)

            with self.assertRaises(EngineError) as raised:
                backend.validate_project(project_root, opened)

            self.assertEqual(raised.exception.code, ErrorCode.CONFIG_ERROR)
            self.assertIn(
                "ASSET_CHECKSUM_MISMATCH",
                tuple(issue["code"] for issue in raised.exception.details["issues"]),
            )
            self.assertFalse((project_root / "results").exists())


class ProjectPublicApiErrorIntegrationTests(unittest.TestCase):
    def test_live_snapshot_stays_stale_after_multiple_saves_and_reopen(self) -> None:
        with TemporaryDirectory() as directory:
            root = Path(directory)
            backend = create_backend()
            original = SimulationProject("p", "A")
            backend.save_project(root, original)
            base = backend.open_project_with_revision(root)
            opened = base.project
            intermediate = replace(opened, name="B")
            saved = backend.save_project(root, intermediate, expected_revision=base.document_sha256)
            latest = replace(intermediate, name="C")
            backend.save_project(root, latest, expected_revision=saved.document_sha256)
            self.assertEqual(backend.open_project(root), latest)
            for stale in (original, opened, intermediate):
                with self.assertRaises(EngineError) as raised:
                    backend.save_project(root, stale)
                self.assertIs(raised.exception.code, ErrorCode.PROJECT_CONFLICT)
                self.assertEqual(backend.open_project(root), latest)

    def test_intentional_rename_back_from_current_project_is_allowed(self) -> None:
        with TemporaryDirectory() as directory:
            root = Path(directory)
            backend = create_backend()
            original = SimulationProject("p", "A")
            base = backend.save_project(root, original)
            changed = replace(base.project, name="B")
            saved = backend.save_project(root, changed, expected_revision=base.document_sha256)
            restored = replace(changed, name="A")
            backend.save_project(root, restored, expected_revision=saved.document_sha256)
            self.assertEqual(backend.open_project(root), original)

    def test_save_never_removes_an_existing_writer_guard(self) -> None:
        with TemporaryDirectory() as directory:
            root = Path(directory)
            backend = create_backend()
            original = SimulationProject("p", "Original")
            base = backend.save_project(root, original)
            guard = root / ".farcel-project.lock"
            guard.mkdir()
            with self.assertRaises(EngineError) as raised:
                backend.save_project(root, replace(original, name="Blocked"), expected_revision=base.document_sha256)
            self.assertIs(raised.exception.code, ErrorCode.PROJECT_CONFLICT)
            self.assertEqual(raised.exception.details["stage"], "write_lock")
            self.assertEqual(backend.open_project(root), original)
            self.assertTrue(guard.is_dir())
            self.assertFalse(list(root.glob(".project-*.tmp")))

    def test_deleted_project_cannot_be_recreated_by_a_stale_save(self) -> None:
        with TemporaryDirectory() as directory:
            root = Path(directory)
            backend = create_backend()
            original = SimulationProject("p", "Original")
            base = backend.save_project(root, original)
            doc = root / "project.json"
            doc.unlink()
            with self.assertRaises(EngineError) as raised:
                backend.save_project(root, original, expected_revision=base.document_sha256)
            self.assertIs(raised.exception.code, ErrorCode.PROJECT_CONFLICT)
            self.assertFalse(doc.exists())

    def test_second_open_copy_cannot_restore_superseded_document(self) -> None:
        with TemporaryDirectory() as directory:
            root = Path(directory)
            backend = create_backend()
            backend.save_project(root, SimulationProject("p", "Original"))
            base = backend.open_project_with_revision(root)
            first = base.project
            second = backend.open_project(root)
            latest = replace(first, name="Current")
            backend.save_project(root, latest, expected_revision=base.document_sha256)
            with self.assertRaises(EngineError) as raised:
                backend.save_project(root, second)
            self.assertIs(raised.exception.code, ErrorCode.PROJECT_CONFLICT)
            self.assertEqual(backend.open_project(root), latest)

    def test_stale_edit_cannot_downgrade_migrated_project(self) -> None:
        with TemporaryDirectory() as directory:
            root = Path(directory)
            backend = create_backend()
            legacy = SimulationProject("p", "Legacy")
            backend.save_project(root, legacy)
            current = backend.migrate_project_schema(root).project
            token = backend.open_project_with_revision(root).document_sha256
            with self.assertRaises(EngineError) as raised:
                backend.save_project(root, replace(legacy, name="Old form"), expected_revision=token)
            self.assertIs(raised.exception.code, ErrorCode.PROJECT_CONFLICT)
            self.assertEqual(backend.open_project(root), current)
            backend.save_project(root, replace(current, name="New form"), expected_revision=token)

    def test_first_save_preserves_unreadable_and_future_documents(self) -> None:
        with TemporaryDirectory() as directory:
            root = Path(directory)
            doc = root / "project.json"
            project = SimulationProject("p", "Original", schema_version="1.1")
            create_backend().save_project(root, project)
            future = doc.read_bytes().replace(b'"1.1"', b'"2.0"')
            for raw in (b'{"project_id":', b'{"schema_version":"1.0"}', b'\xff', future):
                with self.subTest(raw=raw):
                    doc.write_bytes(raw)
                    with self.assertRaises(EngineError) as raised:
                        create_backend().save_project(root, project)
                    self.assertIs(raised.exception.code, ErrorCode.PROJECT_FORMAT_ERROR)
                    self.assertEqual(doc.read_bytes(), raw)

    def test_malformed_history_still_returns_format_error_on_update(self) -> None:
        with TemporaryDirectory() as directory:
            root = Path(directory)
            backend = create_backend()
            project = SimulationProject("p", "Original")
            backend.save_project(root, project)
            with self.assertRaises(EngineError) as raised:
                backend.save_project(root, replace(project, run_history=(None,)))
            self.assertIs(raised.exception.code, ErrorCode.PROJECT_FORMAT_ERROR)
            self.assertEqual(backend.open_project(root), project)

    def test_detached_save_cannot_undo_a_rename_without_run_history(self) -> None:
        with TemporaryDirectory() as directory:
            root = Path(directory)
            writer = create_backend()
            original = SimulationProject("p", "Original")
            base = writer.save_project(root, original)
            renamed = replace(original, name="Renamed")
            writer.save_project(root, renamed, expected_revision=base.document_sha256)
            document = (root / "project.json").read_bytes()

            with self.assertRaises(EngineError) as raised:
                create_backend().save_project(root, original)

            self.assertIs(raised.exception.code, ErrorCode.PROJECT_CONFLICT)
            self.assertEqual((root / "project.json").read_bytes(), document)

    def test_initial_save_establishes_a_revision_without_reopening(self) -> None:
        with TemporaryDirectory() as directory:
            root = Path(directory)
            creator, editor = create_backend(), create_backend()
            original = SimulationProject("p", "Original")
            creator.save_project(root, original)
            base = editor.open_project_with_revision(root)
            renamed = replace(base.project, name="Renamed")
            editor.save_project(root, renamed, expected_revision=base.document_sha256)

            with self.assertRaises(EngineError) as raised:
                creator.save_project(root, original)

            self.assertIs(raised.exception.code, ErrorCode.PROJECT_CONFLICT)
            self.assertEqual(creator.open_project(root), renamed)

    def test_save_rejects_external_edits_until_project_is_reopened(self) -> None:
        with TemporaryDirectory() as directory:
            root = Path(directory)
            first, second = create_backend(), create_backend()
            first.save_project(root, SimulationProject("p", "Original"))
            original = first.open_project_with_revision(root)
            stale = original.project
            base = second.open_project_with_revision(root)
            changed = replace(base.project, name="External edit")
            second.save_project(root, changed, expected_revision=base.document_sha256)

            with self.assertRaises(EngineError) as raised:
                first.save_project(root, replace(stale, name="Stale edit"), expected_revision=original.document_sha256)

            self.assertIs(raised.exception.code, ErrorCode.PROJECT_CONFLICT)
            base = first.open_project_with_revision(root)
            current = base.project
            self.assertEqual(current, changed)
            edited = replace(current, name="New edit")
            next_base = first.save_project(root, edited, expected_revision=base.document_sha256)
            first.save_project(root, replace(edited, name="Final edit"), expected_revision=next_base.document_sha256)
            self.assertEqual(second.open_project(root).name, "Final edit")

    def test_missing_and_malformed_project_json_keep_repository_error_codes(self) -> None:
        backend = create_backend()
        with TemporaryDirectory() as directory:
            missing_root = Path(directory) / "Missing"
            with self.assertRaises(EngineError) as missing:
                backend.open_project(missing_root)

            malformed_root = Path(directory) / "Malformed"
            malformed_root.mkdir()
            (malformed_root / "project.json").write_text("{", encoding="utf-8")
            with self.assertRaises(EngineError) as malformed:
                backend.open_project(malformed_root)

        self.assertEqual(missing.exception.code, ErrorCode.PROJECT_IO_ERROR)
        self.assertEqual(malformed.exception.code, ErrorCode.PROJECT_FORMAT_ERROR)


def _project_with_van_der_pol(project_root: Path) -> SimulationProject:
    model_path = project_root / "models" / VAN_DER_POL.name
    model_path.parent.mkdir(parents=True)
    shutil.copyfile(VAN_DER_POL, model_path)
    relative_path = "models/VanDerPol.fmu"
    asset = ModelAsset("vdp", "Van der Pol", relative_path, _sha256(model_path))
    graph = SimulationGraph(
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
    )
    case = SimulationCase(
        "case-1",
        "Nominal",
        graph,
        GraphSimulationConfig(stop_time=0.02, communication_step=0.01),
    )
    return SimulationProject("project", "Project", (asset,), (case,))


def _sha256(path: Path) -> str:
    return hashlib.sha256(path.read_bytes()).hexdigest()
