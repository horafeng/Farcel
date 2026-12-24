"""Immutable, project-relative Modelica build manifest v1 values."""

from __future__ import annotations

from dataclasses import dataclass
import re

from farcel.contracts.errors import EngineError, ErrorCode
from farcel.contracts.modelica_provenance import ModelicaSourceSnapshot
from farcel.contracts.modelica_validation import is_supported_modelica_model_name
from farcel.contracts.project_paths import is_lowercase_sha256, project_relative_path_issue


MANIFEST_SCHEMA_VERSION = "1.0"
_COMPILER_FIELD = re.compile(r"[A-Za-z0-9][A-Za-z0-9._+-]{0,127}")


def _invalid(field: str) -> EngineError:
    return EngineError(
        ErrorCode.CONFIG_ERROR, "Modelica 构建清单字段无效。",
        {"stage": "manifest_validation", "field": f"manifest.{field}"},
    )


@dataclass(frozen=True, slots=True)
class ModelicaManifestFile:
    relative_path: str
    sha256: str

    def __post_init__(self) -> None:
        if (project_relative_path_issue(self.relative_path)
                or not re.fullmatch(r"modelica-builds/build-[0-9a-f]{32}/model/model\.fmu", self.relative_path)):
            raise _invalid("fmu.relative_path")
        if not is_lowercase_sha256(self.sha256):
            raise _invalid("fmu.sha256")


@dataclass(frozen=True, slots=True)
class ModelicaManifestCompiler:
    name: str
    version: str

    def __post_init__(self) -> None:
        for field, value in (("name", self.name), ("version", self.version)):
            if not isinstance(value, str) or not _COMPILER_FIELD.fullmatch(value):
                raise _invalid(f"compiler.{field}")


@dataclass(frozen=True, slots=True)
class ModelicaManifestFmi:
    version: str
    interface_type: str

    def __post_init__(self) -> None:
        if self.version != "2.0":
            raise _invalid("fmi.version")
        if self.interface_type != "cs":
            raise _invalid("fmi.interface_type")


@dataclass(frozen=True, slots=True)
class ModelicaBuildManifest:
    manifest_schema_version: str
    build_id: str
    model_name: str
    source: ModelicaSourceSnapshot
    fmu: ModelicaManifestFile
    compiler: ModelicaManifestCompiler
    fmi: ModelicaManifestFmi

    def __post_init__(self) -> None:
        if self.manifest_schema_version != MANIFEST_SCHEMA_VERSION:
            raise _invalid("manifest_schema_version")
        if not isinstance(self.build_id, str) or not re.fullmatch(r"[0-9a-f]{32}", self.build_id):
            raise _invalid("build_id")
        if not is_supported_modelica_model_name(self.model_name):
            raise _invalid("model_name")
        for field, expected in (
            ("source", ModelicaSourceSnapshot), ("fmu", ModelicaManifestFile),
            ("compiler", ModelicaManifestCompiler), ("fmi", ModelicaManifestFmi),
        ):
            if type(getattr(self, field)) is not expected:
                raise _invalid(field)

        prefix = f"modelica-builds/build-{self.build_id}"
        if (project_relative_path_issue(self.source.relative_path)
                or self.source.relative_path != f"{prefix}/source/model.mo"):
            raise _invalid("source.relative_path")
        if not is_lowercase_sha256(self.source.sha256):
            raise _invalid("source.sha256")
        if self.fmu.relative_path != f"{prefix}/model/model.fmu":
            raise _invalid("fmu.relative_path")
