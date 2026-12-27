"""Opt-in end-to-end coverage for the installed Modelica Project CLI."""

from __future__ import annotations

from dataclasses import asdict
import hashlib
import json
import locale
import math
import os
from pathlib import Path
import shutil
import subprocess
import tempfile
import unittest
from unittest.mock import patch

from farcel import create_backend
from farcel.contracts import (
    EngineError,
    ErrorCode,
    ModelicaAdoptionEvidence,
    ModelicaAssetStagingRequest,
    ModelicaBuildStatus,
    SimulationConfig,
    SimulationProject,
    SimulationState,
)


REPOSITORY_ROOT = Path(__file__).resolve().parents[2]
MODEL = REPOSITORY_ROOT / "examples" / "modelica" / "FarcelFirstOrder.mo"
DEFAULT_OMC = Path(r"D:\OpenModelica\bin\omc.exe")


@unittest.skipUnless(
    os.environ.get("FARCEL_RUN_OPENMODELICA_INTEGRATION") == "1",
    "需要显式设置 FARCEL_RUN_OPENMODELICA_INTEGRATION=1 并安装 OpenModelica",
)
class ModelicaProjectCliRealIntegrationTests(unittest.TestCase):
    def test_installed_cli_migrates_compiles_lists_and_relocates(self) -> None:
        cli = shutil.which("farcel")
        self.assertIsNotNone(cli, "未找到已安装的 farcel CLI 入口")
        compiler_path = Path(os.environ.get("FARCEL_OPENMODELICA_OMC", DEFAULT_OMC))
        self.assertTrue(compiler_path.is_file(), f"未找到 OMC: {compiler_path}")

        with tempfile.TemporaryDirectory(dir=REPOSITORY_ROOT / "artifacts") as directory:
            root = Path(directory) / "Project with 空格"
            root.mkdir()
            backend = create_backend()
            legacy = SimulationProject("project-001", "真实 Project CLI 项目")
            backend.save_project(root, legacy)

            rejected = _run(
                cli, "modelica", "project", "compile", "--project-root", str(root),
                "--source", str(MODEL), "--model", "FarcelFirstOrder", "--json",
            )
            self.assertEqual(1, rejected.returncode)
            self.assertEqual("CONFIG_ERROR", json.loads(rejected.stderr)["error"]["code"])
            self.assertEqual("1.0", backend.open_project(root).schema_version)

            migrated = _run(
                cli, "modelica", "project", "migrate", "--project-root", str(root), "--json"
            )
            self.assertEqual(0, migrated.returncode, migrated.stderr)
            migration_payload = json.loads(migrated.stdout)
            self.assertTrue(migration_payload["success"])
            self.assertEqual("1.1", migration_payload["schema_version"])
            self.assertTrue((root / migration_payload["backup_relative_path"]).is_file())
            project = backend.open_project(root)
            self.assertEqual("1.1", project.schema_version)
            self.assertEqual((), project.simulation_cases)
            self.assertEqual((), project.run_history)

            repeated_migration = _run(
                cli, "modelica", "project", "migrate", "--project-root", str(root), "--json"
            )
            self.assertEqual(1, repeated_migration.returncode)
            self.assertEqual(
                "PROJECT_FORMAT_ERROR",
                json.loads(repeated_migration.stderr)["error"]["code"],
            )

            compiled = _run(
                cli, "modelica", "project", "compile", "--project-root", str(root),
                "--source", str(MODEL), "--model", "FarcelFirstOrder",
                "--omc", str(compiler_path), "--json",
            )
            self.assertEqual(0, compiled.returncode, compiled.stderr)
            compilation_payload = json.loads(compiled.stdout)
            self.assertTrue(compilation_payload["success"])
            self.assertEqual("1.1", compilation_payload["schema_version"])
            self.assertEqual("FarcelFirstOrder", compilation_payload["model_name"])

            reopened = backend.open_project(root)
            self.assertEqual(1, len(reopened.model_assets))
            self.assertEqual(1, len(reopened.modelica_build_provenance))
            self.assertEqual((), reopened.simulation_cases)
            self.assertEqual((), reopened.run_history)
            provenance = reopened.modelica_build_provenance[0]
            asset = reopened.model_assets[0]
            self.assertEqual(compilation_payload["build_id"], provenance.build_id)
            self.assertEqual(compilation_payload["asset_id"], asset.asset_id)
            self.assertEqual(_sha256(root / provenance.source_snapshot.relative_path), provenance.source_snapshot.sha256)
            fmu = root / asset.relative_path
            self.assertEqual(_sha256(fmu), asset.sha256)
            self.assertTrue(backend.validate_project(root, reopened).is_valid)

            result = backend.run_fmu(
                fmu,
                SimulationConfig(
                    start_time=0.0,
                    stop_time=2.0,
                    communication_step=0.01,
                    parameters={"T": 0.5},
                    initial_inputs={"u": 1.0},
                    selected_outputs=("y",),
                ),
            )
            self.assertIs(SimulationState.COMPLETED, result.completion_state)
            self.assertLessEqual(
                max(
                    abs(float(value) - (1.0 - math.exp(-time / 0.5)))
                    for time, value in zip(result.timestamps, result.outputs["y"])
                ),
                0.03,
            )

            listed = _run(cli, "modelica", "project", "list", "--project-root", str(root), "--json")
            self.assertEqual(0, listed.returncode, listed.stderr)
            list_payload = json.loads(listed.stdout)
            self.assertEqual(1, list_payload["count"])
            self.assertEqual(asset.relative_path, list_payload["builds"][0]["fmu_relative_path"])
            self.assertEqual(asset.sha256, list_payload["builds"][0]["fmu_sha256"])

            relocated = Path(directory) / "Relocated Project"
            shutil.copytree(root, relocated)
            relocated_list = _run(
                cli, "modelica", "project", "list", "--project-root", str(relocated), "--json"
            )
            self.assertEqual(0, relocated_list.returncode, relocated_list.stderr)
            self.assertEqual(1, json.loads(relocated_list.stdout)["count"])
            self.assertTrue(backend.validate_project(relocated, backend.open_project(relocated)).is_valid)

            missing = _run(cli, "modelica", "project", "list", "--project-root", str(root / "missing"), "--json")
            self.assertEqual(1, missing.returncode)
            self.assertEqual("PROJECT_IO_ERROR", json.loads(missing.stderr)["error"]["code"])

    def test_installed_cli_recovers_real_omc_unregistered_build(self) -> None:
        cli = shutil.which("farcel")
        self.assertIsNotNone(cli, "未找到已安装的 farcel CLI 入口")
        compiler = Path(os.environ.get("FARCEL_OPENMODELICA_OMC", DEFAULT_OMC))
        backend = create_backend()
        environment = backend.get_modelica_environment(compiler)
        self.assertTrue(environment.is_available, environment.diagnostic_message)
        self.assertEqual("1.26.3", environment.compiler_version)

        with tempfile.TemporaryDirectory(dir=REPOSITORY_ROOT / "artifacts") as directory:
            root = Path(directory) / "Adoption 项目"
            root.mkdir()
            project = SimulationProject("real-adoption", "真实构建采纳", schema_version="1.1")
            backend.save_project(root, project)
            document = root / "project.json"
            original = document.read_bytes()
            request = ModelicaAssetStagingRequest(
                project_root=root, source_path=MODEL, model_name="FarcelFirstOrder",
                compiler_path=compiler, fmi_version="2.0", fmu_type="cs",
            )
            # Only the conditional write fails. Keep the compiler and publication path real.
            conflict = EngineError(ErrorCode.PROJECT_CONFLICT, "模拟登记冲突", {"stage": "conditional_save"})
            with patch.object(backend._project_repository, "save_if_unchanged", side_effect=conflict) as save:
                with self.assertRaises(EngineError) as raised:
                    backend.compile_project_modelica(project, request)
                save.assert_called_once()
                target, candidate, revision = save.call_args.args
            self.assertEqual(root, target)
            self.assertEqual(hashlib.sha256(original).hexdigest(), revision)
            self.assertIs(ErrorCode.PROJECT_CONFLICT, raised.exception.code, raised.exception)
            self.assertEqual("conditional_save", raised.exception.details["stage"])
            unregistered = raised.exception.details["unregistered_build"]
            build_id = unregistered["build_id"]
            self.assertRegex(build_id, r"^[0-9a-f]{32}$")
            self.assertEqual(original, document.read_bytes())
            self.assertEqual(project, backend.open_project(root))
            self.assertIs(backend.inspect_project_modelica_build(root, build_id).status,
                          ModelicaBuildStatus.PUBLISHED_UNREGISTERED)

            prefix = f"modelica-builds/build-{build_id}"
            package = root / prefix
            marker = package / ".farcel-modelica-staging"
            manifest = package / "manifest.json"
            source, fmu = package / "source/model.mo", package / "model/model.fmu"
            self.assertEqual({marker, manifest, source.parent, fmu.parent}, set(package.iterdir()))
            self.assertEqual(build_id.encode("ascii"), marker.read_bytes())
            self.assertEqual(MODEL.read_bytes(), source.read_bytes())
            self.assertEqual(f"{prefix}/model/model.fmu", unregistered["fmu_relative_path"])
            manifest_hash, source_hash, fmu_hash = map(_sha256, (manifest, source, fmu))
            data = json.loads(manifest.read_bytes())
            self.assertEqual("1.0", data["manifest_schema_version"])
            self.assertEqual(build_id, data["build_id"])
            self.assertEqual(request.model_name, data["model_name"])
            self.assertEqual({"name": "OpenModelica", "version": "1.26.3"}, data["compiler"])
            self.assertEqual({"version": "2.0", "interface_type": "cs"}, data["fmi"])
            self.assertEqual({"relative_path": f"{prefix}/source/model.mo", "sha256": source_hash}, data["source"])
            self.assertEqual({"relative_path": f"{prefix}/model/model.fmu", "sha256": fmu_hash}, data["fmu"])

            def package_snapshot():
                return {
                    p.relative_to(package): (p.stat().st_ino, p.stat().st_mtime_ns, _sha256(p))
                    for p in package.rglob("*") if p.is_file()
                }

            published = package_snapshot()
            preview_args = ("preview-adoption", "--build-id", build_id)
            adopt_args = ("adopt", "--confirm-adopt")
            preview_stdout = self._adoption_cli(cli, root, *preview_args)
            preview = json.loads(preview_stdout)
            self.assertEqual("ELIGIBLE", preview["eligibility"])
            self.assertEqual("CONSISTENT", preview["manifest_status"])
            self.assertEqual("PUBLISHED_UNREGISTERED", preview["inspection"]["status"])
            self.assertTrue(preview["inspection"]["fmi2_cs"])
            self.assertIn("MANIFEST_ORIGIN_UNVERIFIED", {issue["code"] for issue in preview["issues"]})
            self.assertIsInstance(preview["evidence"], dict)
            self.assertEqual(8, len(preview["evidence"]))
            evidence = ModelicaAdoptionEvidence(**preview["evidence"])
            self.assertEqual(project.project_id, evidence.project_id)
            self.assertEqual(build_id, evidence.build_id)
            self.assertEqual(revision, evidence.document_sha256)
            self.assertEqual(manifest_hash, evidence.manifest_sha256)
            self.assertEqual(original, document.read_bytes())
            self.assertEqual(published, package_snapshot())

            adopted = json.loads(self._adoption_cli(cli, root, *adopt_args, stdin=preview_stdout))
            self.assertEqual("ADOPTED", adopted["outcome"])
            self.assertEqual("REGISTERED", adopted["inspection"]["status"])
            self.assertEqual(project.project_id, adopted["project_id"])
            self.assertEqual(build_id, adopted["build_id"])
            self.assertEqual(evidence.expected_project_sha256, adopted["document_sha256"])
            self.assertEqual(adopted["document_sha256"], _sha256(document))
            registered = document.read_bytes()
            document_id = document.stat().st_ino
            reopened = backend.open_project(root)
            self.assertEqual(candidate, reopened)
            self.assertEqual(1, len(reopened.model_assets))
            self.assertEqual(1, len(reopened.modelica_build_provenance))
            asset = reopened.model_assets[0]
            provenance = reopened.modelica_build_provenance[0]
            self.assertEqual(asdict(asset), adopted["model_asset"])
            self.assertEqual(asdict(provenance), adopted["provenance"])
            self.assertEqual(build_id, provenance.build_id)
            self.assertEqual(asset.asset_id, provenance.fmu_asset_id)
            self.assertEqual(data["source"], asdict(provenance.source_snapshot))
            self.assertEqual(data["fmu"]["relative_path"], asset.relative_path)
            self.assertEqual(fmu_hash, asset.sha256)
            self.assertEqual(data["model_name"], provenance.model_name)
            self.assertEqual(data["compiler"]["name"], provenance.compiler_name)
            self.assertEqual(data["compiler"]["version"], provenance.compiler_version)
            self.assertEqual(data["fmi"]["version"], provenance.fmi_version)
            self.assertEqual(data["fmi"]["interface_type"], provenance.fmu_type)
            self.assertTrue(backend.validate_project(root, reopened).is_valid)
            self.assertIs(backend.inspect_project_modelica_build(root, build_id).status, ModelicaBuildStatus.REGISTERED)

            result = backend.run_fmu(
                root / asset.relative_path,
                SimulationConfig(
                    start_time=0.0, stop_time=2.0, communication_step=0.01,
                    parameters={"T": 0.5}, initial_inputs={"u": 1.0}, selected_outputs=("y",),
                ),
            )
            self.assertIs(SimulationState.COMPLETED, result.completion_state)
            self.assertEqual(201, result.sample_count)
            errors = []
            for index, (time, value) in enumerate(zip(result.timestamps, result.outputs["y"], strict=True)):
                self.assertAlmostEqual(index * 0.01, time, delta=1e-12)
                self.assertTrue(math.isfinite(value))
                errors.append(abs(value - (1.0 - math.exp(-time / 0.5))))
            maximum_error = max(errors)
            self.assertLessEqual(maximum_error, 0.03)

            replay = json.loads(self._adoption_cli(cli, root, *adopt_args, stdin=preview_stdout))
            self.assertEqual("ALREADY_REGISTERED", replay["outcome"])
            self.assertEqual(adopted["document_sha256"], replay["document_sha256"])
            self.assertEqual(registered, document.read_bytes())
            self.assertEqual(document_id, document.stat().st_ino)
            self.assertEqual(reopened, backend.open_project(root))
            final = json.loads(self._adoption_cli(cli, root, *preview_args))
            self.assertEqual("ALREADY_REGISTERED", final["eligibility"])
            self.assertIsNone(final["evidence"])
            self.assertEqual(registered, document.read_bytes())
            self.assertEqual(published, package_snapshot())
            # Emit evidence after unittest's per-test status line for the CI log gate.
            unittest.addModuleCleanup(print, "C5 " + json.dumps({
                "omc": environment.compiler_version, "build_id": build_id,
                "manifest_sha256": manifest_hash, "fmu_sha256": fmu_hash, "source_sha256": source_hash,
                "preview": preview["eligibility"], "adopt": adopted["outcome"], "replay": replay["outcome"],
                "samples": result.sample_count, "max_abs_error": maximum_error,
            }))

    def _adoption_cli(self, cli: str, root: Path, *args: str, stdin: bytes | None = None) -> bytes:
        # Keep stdout as bytes so both independent adopt processes receive the original evidence.
        process = subprocess.run(
            [cli, "modelica", "project", *args, "--project-root", str(root), "--json"],
            cwd=REPOSITORY_ROOT, input=stdin, capture_output=True, timeout=60,
        )
        self.assertEqual(0, process.returncode, process.stderr)
        self.assertIs(json.loads(process.stdout)["success"], True)
        return process.stdout


def _run(cli: str, *arguments: str) -> subprocess.CompletedProcess[str]:
    return subprocess.run(
        [cli, *arguments],
        cwd=REPOSITORY_ROOT,
        capture_output=True,
        text=True,
        encoding=locale.getpreferredencoding(False),
        check=False,
    )


def _sha256(path: Path) -> str:
    digest = hashlib.sha256()
    with path.open("rb") as artifact:
        for chunk in iter(lambda: artifact.read(1024 * 1024), b""):
            digest.update(chunk)
    return digest.hexdigest()
