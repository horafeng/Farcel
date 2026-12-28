from dataclasses import FrozenInstanceError, replace
import hashlib
import json
from pathlib import Path
from tempfile import TemporaryDirectory
import unittest
from unittest.mock import patch

from farcel.application.modelica_adoption import _fingerprint
from farcel.contracts import EngineError, ErrorCode, ModelAsset, SimulationProject
from farcel.contracts.modelica_adoption import (
    ModelicaAdoptionEligibility, ModelicaAdoptionEvidence, ModelicaAdoptionOutcome, ModelicaAdoptionRequest,
)
from farcel.infrastructure.project.json_repository import LocalJsonProjectRepository


class AdoptionContractTests(unittest.TestCase):
    def setUp(self):
        self.evidence = ModelicaAdoptionEvidence("p", "a" * 32, *("b" * 64 for _ in range(6)))

    def test_ids_and_all_hashes_strict(self):
        for field in ("document_sha256", "manifest_sha256", "package_fingerprint", "references_fingerprint",
                      "review_fingerprint", "expected_project_sha256"):
            for value in ("", "F" * 64, "g" * 64, "a" * 63, "a" * 65, True, None):
                with self.subTest(field=field, value=value), self.assertRaises(EngineError):
                    replace(self.evidence, **{field: value})
        for value in ("", "A" * 32, "a" * 31, "z" * 32, "../", None, 1):
            with self.assertRaises(EngineError):
                replace(self.evidence, build_id=value)
        for value in (None, "", "  ", 1):
            with self.assertRaises(EngineError):
                replace(self.evidence, project_id=value)

    def test_confirmation_requires_exact_bool(self):
        for value in (1, 0, "True", [], None):
            with self.assertRaises(EngineError) as caught:
                ModelicaAdoptionRequest("project", self.evidence, value)
            self.assertEqual("NOT_WRITTEN", caught.exception.details["write_state"])
        for root in ("", "  ", None, "a\x00b"):
            with self.assertRaises(EngineError):
                ModelicaAdoptionRequest(root, self.evidence, True)
        with self.assertRaises(EngineError):
            ModelicaAdoptionRequest("project", {}, True)

    def test_immutable_and_explicit_outcomes(self):
        request = ModelicaAdoptionRequest(Path("project"), self.evidence, False)
        with self.assertRaises(FrozenInstanceError):
            request.confirmed = True
        with self.assertRaises(FrozenInstanceError):
            self.evidence.project_id = "q"
        self.assertEqual({"eligible", "already_registered", "ineligible"},
                         {x.value for x in ModelicaAdoptionEligibility})
        self.assertEqual({"adopted", "already_registered"}, {x.value for x in ModelicaAdoptionOutcome})

    def test_fingerprint_type_length_position_and_purpose(self):
        values = ((), (None,), ("",), (0,), (False,), ("0",), ("ab", "c"), ("a", "bc"),
                  (("a", "bc"),), ("bc", "a"), (1,), (True,), ("中文",))
        hashes = [_fingerprint("test", *items) for items in values]
        self.assertEqual(len(values), len(set(hashes)))
        self.assertEqual(hashes, [_fingerprint("test", *items) for items in values])
        self.assertNotEqual(_fingerprint("review", 1), _fingerprint("package", 1))
        with self.assertRaises(TypeError):
            _fingerprint("test", {"key": "value"})


class AdoptionRepositoryTests(unittest.TestCase):
    def setUp(self):
        temp = TemporaryDirectory()
        self.addCleanup(temp.cleanup)
        self.root = Path(temp.name)
        self.path = self.root / "project.json"
        self.repo = LocalJsonProjectRepository()
        self.project = SimulationProject("p", "中文项目", (ModelAsset("a", "资产", "a.fmu", "a" * 64),),
                                         schema_version="1.1")
        self.repo.save(self.root, self.project)

    def reject(self, raw):
        self.path.write_bytes(raw)
        with self.assertRaises(EngineError) as caught:
            self.repo.load_adoption_revision(self.root)
        self.assertEqual(ErrorCode.PROJECT_FORMAT_ERROR, caught.exception.code)
        self.assertEqual(raw, self.path.read_bytes())

    def test_raw_revision_uses_single_read_and_preserves_whitespace(self):
        raw = b" \n" + self.path.read_bytes() + b"\t"
        self.path.write_bytes(raw)
        with patch.object(Path, "read_bytes", autospec=True, side_effect=Path.read_bytes) as read:
            revision = self.repo.load_adoption_revision(self.root)
        read.assert_called_once_with(self.path)
        self.assertEqual(self.project, revision.project)
        self.assertEqual(hashlib.sha256(raw).hexdigest(), revision.document_sha256)
        self.assertNotEqual(revision.document_sha256, self.repo.encoded_document_sha256(self.project))

    def test_duplicate_top_level_rejected_by_regular_and_adoption_reads(self):
        self.assertEqual(self.project, self.repo.load_with_revision(self.root).project)
        raw = self.path.read_bytes().replace(b"{", b'{"model_assets":[],', 1)
        self.reject(raw)
        for load in (self.repo.load, self.repo.load_with_revision):
            with self.subTest(load=load), self.assertRaises(EngineError) as caught:
                load(self.root)
            self.assertEqual(ErrorCode.PROJECT_FORMAT_ERROR, caught.exception.code)
            self.assertEqual(raw, self.path.read_bytes())

    def test_nested_and_escaped_duplicates(self):
        raw = self.path.read_bytes()
        for key in (b'"asset_id"', br'"asset\u005fid"'):
            self.reject(raw.replace(b'"asset_id":', key + b':"other","asset_id":'))

    def test_bad_bytes_json_schema_and_depth(self):
        for raw in (b"\xff", b"{}", b"null", b"[", b"[]" + self.path.read_bytes(), b'{"x":NaN}',
                    self.path.read_bytes().replace(b'"p"', br'"\ud800"'),
                    b"[" * 5000 + b"]" * 5000, self.path.read_bytes().replace(b'"1.1"', b'"9.9"')):
            self.reject(raw)

    def test_exact_encoded_digest_is_pure_and_matches_conditional_save(self):
        old = self.repo.load_adoption_revision(self.root)
        updated = replace(self.project, name="移动后的中文项目")
        with patch.object(Path, "open", side_effect=AssertionError("unexpected file access")):
            expected = self.repo.encoded_document_sha256(updated)
        self.repo.save_if_unchanged(self.root, updated, old.document_sha256)
        raw = self.path.read_bytes()
        self.assertEqual(raw, (json.dumps(json.loads(raw), ensure_ascii=False, indent=2, allow_nan=False)
                               + "\n").encode())
        self.assertEqual(expected, hashlib.sha256(raw).hexdigest())
        self.assertEqual(expected, self.repo.load_adoption_revision(self.root).document_sha256)
