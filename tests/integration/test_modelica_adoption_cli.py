"""CLI adoption using a temporary Project and a real FMI 2 CS sample, without OMC."""

from contextlib import redirect_stderr, redirect_stdout
from dataclasses import asdict, replace
import hashlib
from io import StringIO
import json
from pathlib import Path
import shutil
import subprocess
import sys
from tempfile import TemporaryDirectory
import unittest
from unittest.mock import Mock, call, patch

from farcel import create_backend
from farcel.cli import build_parser, main
from farcel.contracts import (
    EngineError, ErrorCode, ModelicaAdoptionEvidence, ModelicaAdoptionRequest, SimulationProject,
)


BUILD = "a" * 32
FMU = Path(__file__).resolve().parents[2] / "examples/fmus/VanDerPol.fmu"
PROJECT = ("modelica", "project")


def digest(path):
    return hashlib.sha256(path.read_bytes()).hexdigest()


def invoke(arguments, stdin=""):
    stdout, stderr = StringIO(), StringIO()
    with patch("sys.stdin", StringIO(stdin)), redirect_stdout(stdout), redirect_stderr(stderr):
        code = main((*PROJECT, *arguments))
    return code, stdout.getvalue(), stderr.getvalue()


class ModelicaAdoptionCliTests(unittest.TestCase):
    def setUp(self):
        temp = TemporaryDirectory()
        self.addCleanup(temp.cleanup)
        self.root = Path(temp.name) / "项目 空格"
        self.root.mkdir()
        self.document = self.root / "project.json"
        self.backend = create_backend()
        self.project = SimulationProject("项目-1", "命令行测试", schema_version="1.1")
        self.backend.save_project(self.root, self.project)
        prefix = f"modelica-builds/build-{BUILD}"
        package = self.root / prefix
        (package / "source").mkdir(parents=True)
        (package / "model").mkdir()
        (package / ".farcel-modelica-staging").write_bytes(BUILD.encode())
        source, fmu = package / "source/model.mo", package / "model/model.fmu"
        source.write_bytes(b"model Example end Example;")
        shutil.copyfile(FMU, fmu)
        self.manifest = package / "manifest.json"
        self.manifest.write_bytes(json.dumps({
            "manifest_schema_version": "1.0", "build_id": BUILD, "model_name": "Example",
            "source": {"relative_path": f"{prefix}/source/model.mo", "sha256": digest(source)},
            "fmu": {"relative_path": f"{prefix}/model/model.fmu", "sha256": digest(fmu)},
            "compiler": {"name": "OpenModelica", "version": "1.26.3"},
            "fmi": {"version": "2.0", "interface_type": "cs"},
        }).encode())
        root = ("--project-root", str(self.root))
        self.preview = ("preview-adoption", *root, "--build-id", BUILD)
        self.adopt = ("adopt", *root, "--confirm-adopt")

    def snapshot(self):
        return {p.relative_to(self.root): p.read_bytes() if p.is_file() else None
                for p in self.root.rglob("*")}

    def run_ok(self, args, stdin=""):
        code, output, error = invoke(args, stdin)
        self.assertEqual(0, code, error)
        self.assertEqual("", error)
        return output

    def rejection(self, stdin, expected):
        before = self.snapshot()
        code, output, error = invoke((*self.adopt, "--json"), stdin)
        self.assertEqual(1, code)
        self.assertEqual("", output)
        data = json.loads(error)
        self.assertIs(data["success"], False)
        self.assertEqual(expected.value, data["error"]["code"])
        self.assertEqual("NOT_WRITTEN", data["error"]["details"]["write_state"])
        self.assertEqual(before, self.snapshot())
        return data["error"]["details"]

    def test_parser_recognizes_both_commands(self):
        parser = build_parser()
        preview = parser.parse_args((*PROJECT, *self.preview, "--json"))
        self.assertEqual("preview-adoption", preview.modelica_project_command)
        self.assertEqual(BUILD, preview.build_id)
        self.assertEqual(str(self.root), preview.project_root)
        self.assertTrue(preview.json)
        adopt = parser.parse_args((*PROJECT, *self.adopt))
        self.assertEqual("adopt", adopt.modelica_project_command)
        self.assertIs(adopt.confirm_adopt, True)
        self.assertFalse(adopt.json)

    def test_required_arguments_and_exact_confirmation_before_io(self):
        before = self.snapshot()
        with patch("farcel.cli.create_backend") as factory, patch("sys.stdin") as stdin:
            for args in (self.preview[:-2], ("preview-adoption", "--build-id", BUILD),
                         ("adopt", "--confirm-adopt"), self.adopt[:-1],
                         (*self.adopt[:-1], "--confirm"), (*self.adopt, "--build-id", BUILD)):
                with self.subTest(args=args), redirect_stderr(StringIO()), self.assertRaises(SystemExit) as exc:
                    main((*PROJECT, *args))
                self.assertEqual(2, exc.exception.code)
            stdin.read.assert_not_called()
            factory.assert_not_called()
        self.assertEqual(before, self.snapshot())

    def test_preview_emits_complete_evidence_and_only_calls_preview(self):
        before = self.snapshot()
        backend = Mock(wraps=self.backend)
        with patch("farcel.cli.create_backend", return_value=backend):
            data = json.loads(self.run_ok((*self.preview, "--json")))
        self.assertEqual([call.preview_project_modelica_adoption(str(self.root), BUILD)], backend.mock_calls)
        self.assertTrue(data["success"])
        self.assertEqual(self.project.project_id, data["project_id"])
        self.assertEqual(self.project.name, data["project_name"])
        self.assertEqual(BUILD, data["build_id"])
        self.assertEqual("ELIGIBLE", data["eligibility"])
        self.assertEqual("CONSISTENT", data["manifest_status"])
        self.assertEqual("PUBLISHED_UNREGISTERED", data["inspection"]["status"])
        self.assertIn("co_simulation", data["inspection"]["metadata"]["interface_types"])
        expected = self.backend.preview_project_modelica_adoption(self.root, BUILD)
        self.assertEqual(asdict(expected.evidence), data["evidence"])
        self.assertEqual(asdict(expected.candidate_asset), data["candidate_asset"])
        self.assertEqual(asdict(expected.candidate_provenance), data["candidate_provenance"])
        self.assertIn("MANIFEST_ORIGIN_UNVERIFIED", {i["code"] for i in data["issues"]})
        self.assertEqual(before, self.snapshot())

    def test_unbounded_metadata_is_valid_json_for_the_pipe(self):
        preview = self.backend.preview_project_modelica_adoption(self.root, BUILD)
        metadata = preview.inspection.metadata
        variable = replace(metadata.variables[0], minimum=float("-inf"), maximum=float("inf"))
        inspection = replace(preview.inspection, metadata=replace(metadata, variables=(variable,)))
        with patch("farcel.cli.create_backend") as factory:
            factory.return_value.preview_project_modelica_adoption.return_value = replace(
                preview, inspection=inspection,
            )
            raw = self.run_ok((*self.preview, "--json"))
        item = json.loads(raw)["inspection"]["metadata"]["variables"][0]
        self.assertEqual(("-inf", "inf"), (item["minimum"], item["maximum"]))
        self.assertEqual("ADOPTED", json.loads(self.run_ok((*self.adopt, "--json"), raw))["outcome"])

    def test_text_identifies_unverified_origin_and_registration(self):
        text = self.run_ok(self.preview)
        for value in (self.project.name, self.project.project_id, BUILD, "ELIGIBLE", "CONSISTENT",
                      "Example", "Van der Pol oscillator", "model/model.fmu", "2.0", "co_simulation",
                      f"modelica-build-{BUILD}", "风险提示", "MANIFEST_ORIGIN_UNVERIFIED", "来源未经独立认证"):
            self.assertIn(value, text)
        raw = self.run_ok((*self.preview, "--json"))
        result = self.run_ok(self.adopt, raw)
        for value in ("ADOPTED", self.project.project_id, BUILD, digest(self.document), "REGISTERED",
                      "model/model.fmu", "source/model.mo", "OpenModelica 1.26.3"):
            self.assertIn(value, result)
        self.assertIn("ALREADY_REGISTERED", self.run_ok(self.adopt, raw))

    def test_ineligible_preview_is_diagnostic_and_cannot_be_adopted(self):
        self.manifest.unlink()
        before = self.snapshot()
        raw = self.run_ok((*self.preview, "--json"))
        data = json.loads(raw)
        self.assertTrue(data["success"])
        self.assertEqual("INELIGIBLE", data["eligibility"])
        self.assertEqual("ABSENT", data["manifest_status"])
        self.assertIsNone(data["evidence"])
        self.assertIsNone(data["candidate_asset"])
        self.assertIn("MANIFEST_MISSING", self.run_ok(self.preview))
        self.rejection(raw, ErrorCode.CONFIG_ERROR)
        self.assertEqual(before, self.snapshot())

    def test_preview_backend_error_uses_stderr(self):
        code, output, error = invoke((*self.preview[:-1], "invalid", "--json"))
        self.assertEqual(1, code)
        self.assertEqual("", output)
        self.assertEqual("CONFIG_ERROR", json.loads(error)["error"]["code"])

    def test_pipeline_only_calls_adopt_and_replay_is_read_only(self):
        before = self.snapshot()
        raw = self.run_ok((*self.preview, "--json"))
        preview = json.loads(raw)
        evidence = ModelicaAdoptionEvidence(**preview["evidence"])
        request = ModelicaAdoptionRequest(str(self.root), evidence, True)
        backend = Mock(wraps=self.backend)
        repo = self.backend._project_repository
        with patch("farcel.cli.create_backend", return_value=backend), \
             patch.object(repo, "save_if_unchanged", wraps=repo.save_if_unchanged) as save, \
             patch.object(repo, "save", side_effect=AssertionError("unexpected save")):
            data = json.loads(self.run_ok((*self.adopt, "--json"), raw))
            self.assertEqual([call.adopt_project_modelica_build(request)], backend.mock_calls)
            self.assertTrue(data["success"])
            self.assertEqual("ADOPTED", data["outcome"])
            self.assertEqual("REGISTERED", data["inspection"]["status"])
            self.assertEqual(self.project.project_id, data["project_id"])
            self.assertEqual(BUILD, data["build_id"])
            self.assertEqual(digest(self.document), data["document_sha256"])
            self.assertEqual(preview["candidate_asset"], data["model_asset"])
            self.assertEqual(preview["candidate_provenance"], data["provenance"])
            before[Path("project.json")] = self.document.read_bytes()
            self.assertEqual(before, self.snapshot())
            replay = json.loads(self.run_ok((*self.adopt, "--json"), raw))
            self.assertEqual("ALREADY_REGISTERED", replay["outcome"])
            self.assertEqual([call.adopt_project_modelica_build(request)] * 2, backend.mock_calls)
            self.assertEqual(1, save.call_count)
        self.assertEqual(before, self.snapshot())
        project = self.backend.open_project(self.root)
        self.assertEqual([data["model_asset"]], list(map(asdict, project.model_assets)))
        self.assertEqual([data["provenance"]], list(map(asdict, project.modelica_build_provenance)))
        current = json.loads(self.run_ok((*self.preview, "--json")))
        self.assertEqual("ALREADY_REGISTERED", current["eligibility"])
        self.assertIsNone(current["evidence"])

    def test_two_cli_processes_exchange_preview_bytes(self):
        command = (sys.executable, "-m", "farcel.cli", *PROJECT)
        preview = subprocess.run((*command, *self.preview, "--json"), capture_output=True, timeout=30)
        self.assertEqual(0, preview.returncode, preview.stderr)
        result = subprocess.run((*command, *self.adopt, "--json"), input=preview.stdout,
                                capture_output=True, timeout=30)
        self.assertEqual(0, result.returncode, result.stderr)
        self.assertEqual("ADOPTED", json.loads(result.stdout)["outcome"])
        self.assertEqual(self.project.project_id, json.loads(result.stdout)["project_id"])
        self.assertEqual(BUILD, self.backend.open_project(self.root).modelica_build_provenance[0].build_id)

    def test_malformed_input_rejected_before_backend(self):
        raw = self.run_ok((*self.preview, "--json"))
        evidence = json.loads(raw)["evidence"]
        inputs = ["", " ", "{", "[]", "null", "{}", BUILD, json.dumps(evidence), raw + raw,
                  '{"evidence": null}', '{"evidence": []}', '{"evidence": {}}',
                  '{"evidence": null,' + raw[1:], '{"invalid":NaN,' + raw[1:],
                  raw.replace('"evidence": {', '"evidence": {"project_id": "other",', 1),
                  json.dumps({"evidence": dict(evidence, extra="unexpected")}),
                  json.dumps({"evidence": dict(evidence, review_fingerprint=1)}),
                  json.dumps({"evidence": evidence, "success": False}),
                  json.dumps({"evidence": evidence, "build_id": "b" * 32})]
        for field in evidence:
            inputs.append(json.dumps({"evidence": {k: v for k, v in evidence.items() if k != field}}))
        with patch("farcel.cli.create_backend") as factory:
            for index, data in enumerate(inputs):
                with self.subTest(index=index):
                    self.rejection(data, ErrorCode.CONFIG_ERROR)
            factory.assert_not_called()

    def test_forged_digest_and_stale_document_never_refresh_evidence(self):
        raw = self.run_ok((*self.preview, "--json"))
        changed = json.loads(raw)
        changed["evidence"]["review_fingerprint"] = "0" * 64
        backend = Mock(wraps=self.backend)
        with patch("farcel.cli.create_backend", return_value=backend):
            self.rejection(json.dumps(changed), ErrorCode.PROJECT_CONFLICT)
            self.document.write_bytes(self.document.read_bytes() + b" ")
            details = self.rejection(raw, ErrorCode.PROJECT_CONFLICT)
        self.assertEqual("recheck", details["stage"])
        self.assertIn("INSPECTION_CHANGED", {i["code"] for i in details["issues"]})
        backend.preview_project_modelica_adoption.assert_not_called()
        self.assertEqual(2, backend.adopt_project_modelica_build.call_count)

    def test_uncertain_writes_keep_diagnostics_and_never_retry(self):
        raw = self.run_ok((*self.preview, "--json"))
        for state, stage in (("UNKNOWN", "conditional_save"), ("WRITTEN_UNVERIFIED", "post_verify")):
            details = {"stage": stage, "write_state": state, "build_id": BUILD,
                       "issues": [{"field": "project", "code": "CHECK", "message": "请重新打开项目"}]}
            error = EngineError(ErrorCode.PROJECT_IO_ERROR, "登记状态待核实", details)
            with self.subTest(state=state), patch("farcel.cli.create_backend") as factory:
                adopt = factory.return_value.adopt_project_modelica_build
                adopt.side_effect = error
                code, output, stderr = invoke((*self.adopt, "--json"), raw)
                self.assertEqual((1, ""), (code, output))
                self.assertEqual({"code": error.code.value, "message": error.message, "details": details},
                                 json.loads(stderr)["error"])
                adopt.assert_called_once()
                code, output, stderr = invoke(self.adopt, raw)
                self.assertEqual((1, ""), (code, output))
                self.assertEqual(2, adopt.call_count)
                for value in (state, stage, error.message, "CHECK"):
                    self.assertIn(value, stderr)
                self.assertNotIn("NOT_WRITTEN", stderr)
