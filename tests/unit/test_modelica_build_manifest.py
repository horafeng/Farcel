from dataclasses import FrozenInstanceError, asdict, replace
import json
import unittest

from farcel.contracts.errors import EngineError, ErrorCode
from farcel.contracts.modelica_manifest import (
    ModelicaBuildManifest,
    ModelicaManifestCompiler,
    ModelicaManifestFile,
    ModelicaManifestFmi,
)
from farcel.contracts.modelica_provenance import ModelicaSourceSnapshot
from farcel.infrastructure.project.modelica_manifest import decode_manifest, encode_manifest


ID = "a" * 32
PREFIX = f"modelica-builds/build-{ID}"


class ModelicaBuildManifestTests(unittest.TestCase):
    def setUp(self) -> None:
        self.manifest = ModelicaBuildManifest(
            "1.0", ID, "Example.FirstOrder",
            ModelicaSourceSnapshot(PREFIX + "/source/model.mo", "b" * 64),
            ModelicaManifestFile(PREFIX + "/model/model.fmu", "c" * 64),
            ModelicaManifestCompiler("OpenModelica", "1.26.3"),
            ModelicaManifestFmi("2.0", "cs"),
        )
        self.data = encode_manifest(self.manifest)

    def reject(self, data: bytes, field: str | None = None) -> None:
        with self.assertRaises(EngineError) as raised:
            decode_manifest(data)
        self.assertIs(raised.exception.code, ErrorCode.CONFIG_ERROR)
        self.assertIn("stage", raised.exception.details)
        if field:
            self.assertEqual(raised.exception.details["field"], field)

    def test_nested_values_are_immutable(self) -> None:
        for obj, field in (
            (self.manifest, "model_name"), (self.manifest.source, "relative_path"),
            (self.manifest.fmu, "sha256"), (self.manifest.compiler, "version"),
            (self.manifest.fmi, "interface_type"),
        ):
            with self.subTest(field=field), self.assertRaises(FrozenInstanceError):
                setattr(obj, field, "changed")

    def test_canonical_bytes_and_round_trip(self) -> None:
        expected = {
            "manifest_schema_version": "1.0", "build_id": ID, "model_name": "Example.FirstOrder",
            "source": {"relative_path": PREFIX + "/source/model.mo", "sha256": "b" * 64},
            "fmu": {"relative_path": PREFIX + "/model/model.fmu", "sha256": "c" * 64},
            "compiler": {"name": "OpenModelica", "version": "1.26.3"},
            "fmi": {"version": "2.0", "interface_type": "cs"},
        }
        self.assertEqual(self.data, (json.dumps(expected, indent=2) + "\n").encode("utf-8"))
        self.assertEqual(self.manifest, decode_manifest(self.data))
        self.assertEqual(self.data, encode_manifest(decode_manifest(self.data)))

    def test_invalid_ids_and_model_names(self) -> None:
        for field, values in (
            ("build_id", (ID.upper(), ID + "\n", ID[:-1], "g" * 32, 1, None)),
            ("model_name", ("", "a..b", "A;B", "Example/Plant", ["A"])),
            ("manifest_schema_version", ("2.0", 1, None)),
        ):
            for value in values:
                with self.subTest(field=field, value=value), self.assertRaises(EngineError) as raised:
                    replace(self.manifest, **{field: value})
                self.assertEqual(raised.exception.details["field"], "manifest." + field)

    def test_paths_are_exact_for_this_build_and_role(self) -> None:
        for field in ("source", "fmu"):
            for path in ("../x", "C:/x", "/x", r"folder\x", PREFIX + "/extra",
                         PREFIX.upper() + "/model/model.fmu", PREFIX.replace(ID, "d" * 32) + "/source/model.mo",
                         self.manifest.fmu.relative_path if field == "source" else self.manifest.source.relative_path):
                obj = asdict(self.manifest)
                obj[field]["relative_path"] = path
                self.reject(json.dumps(obj).encode(), f"manifest.{field}.relative_path")

    def test_digest_format_for_both_files(self) -> None:
        for field in ("source", "fmu"):
            for bad in ("0" * 63, "0" * 65, "A" * 64, "g" * 64, 0, None):
                obj = asdict(self.manifest)
                obj[field]["sha256"] = bad
                self.reject(json.dumps(obj).encode(), f"manifest.{field}.sha256")

    def test_compiler_ascii_and_length_limits(self) -> None:
        for field in ("name", "version"):
            for good in ("0", "A" * 128, "1.2+test_build-1"):
                replace(self.manifest.compiler, **{field: good})
            for bad in ("", "A" * 129, "版本", "-test", "a b", "a/b", "a\n", 1):
                with self.subTest(field=field, bad=bad), self.assertRaises(EngineError):
                    replace(self.manifest.compiler, **{field: bad})

    def test_fmi_shape_is_frozen(self) -> None:
        for version, kind in (("3.0", "cs"), ("2.0", "me"), (2.0, "cs"), ("2.0", "co_simulation")):
            with self.assertRaises(EngineError):
                ModelicaManifestFmi(version, kind)

    def test_duplicate_keys_even_when_last_value_is_valid(self) -> None:
        for key in (b'"build_id"', br'"build\u005fid"'):
            self.reject(self.data.replace(b'{', b'{' + key + b': "bad",', 1))
        self.reject(self.data.replace(b'"name":', br'"na\u006de": "bad", "name":'))
        self.reject(br'{"build_id":"aaa","build\u005fid":"bbb"}')

    def test_missing_and_unknown_fields_at_every_level(self) -> None:
        for section in (None, "compiler", "fmi", "source", "fmu"):
            obj = asdict(self.manifest)
            target = obj[section] if section else obj
            target["extra"] = True
            self.reject(json.dumps(obj).encode())
            del target["extra"]
            del target[next(iter(target))]
            self.reject(json.dumps(obj).encode())

    def test_invalid_json_shapes_and_leaf_types(self) -> None:
        for data in (b"[]", b"null", b'{"x":}', self.data + b"{}",
                     self.data.replace(b'"1.0"', b'"9.0"'),
                     self.data.replace(b'"1.26.3"', b'{"value":1}'),
                     self.data.replace(b'"cs"', b'["cs"]'),
                     self.data.replace(b'"cs"', b'NaN'),
                     self.data.replace(b'"2.0"', b'2.0'),
                     self.data.replace(b'"source": {', b'"source": null, "unknown": {')):
            self.reject(data)
        for section in ("source", "fmu", "compiler", "fmi"):
            obj = asdict(self.manifest)
            obj[section] = []
            self.reject(json.dumps(obj).encode(), f"manifest.{section}")

    def test_encoding_and_bom_rejected(self) -> None:
        for data in (b"\xff", b"\xef\xbb\xbf" + self.data, self.data.decode().encode("utf-16")):
            self.reject(data)

    def test_deep_json_does_not_leak_parser_error(self) -> None:
        self.reject(b"[" * 8000 + b"]" * 8000)
        self.reject(b'{"key":' * 5000 + b"0" + b"}" * 5000)

    def test_version_and_size_reasons_keep_config_error(self) -> None:
        for data, reason in ((b'{"manifest_schema_version":"2.0"}', "unsupported_version"),
                             (b"x" * 65537, "size_limit"), (b"{}", "invalid")):
            with self.assertRaises(EngineError) as raised:
                decode_manifest(data)
            self.assertIs(raised.exception.code, ErrorCode.CONFIG_ERROR)
            self.assertEqual(reason, raised.exception.details["reason"])

    def test_exact_byte_limit_including_lf(self) -> None:
        data = self.data.rjust(65536)
        self.assertEqual(self.manifest, decode_manifest(data))
        self.reject(data + b" ")
        size = 65536 - len(self.data) + len(self.manifest.model_name)
        exact = replace(self.manifest, model_name="A" * size)
        self.assertEqual(65536, len(encode_manifest(exact)))
        with self.assertRaises(EngineError):
            encode_manifest(replace(exact, model_name=exact.model_name + "A"))
