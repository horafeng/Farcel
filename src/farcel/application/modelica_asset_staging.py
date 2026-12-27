"""Application orchestration for unregistered Modelica build-package staging."""

from __future__ import annotations

from dataclasses import dataclass
from pathlib import Path
import uuid

from farcel.application.modelica_provenance_validation import (
    require_valid_modelica_build_provenance,
)
from farcel.application.modelica_validation import require_valid_modelica_compile_request
from farcel.application.project_assets import ProjectAssetValidator
from farcel.contracts.errors import EngineError, ErrorCode
from farcel.contracts.modelica import ModelicaCompileRequest, ModelicaCompileResult
from farcel.contracts.modelica_manifest import (
    MANIFEST_SCHEMA_VERSION,
    ModelicaBuildManifest,
    ModelicaManifestCompiler,
    ModelicaManifestFile,
    ModelicaManifestFmi,
)
from farcel.contracts.modelica_provenance import (
    ModelicaAssetStagingRequest,
    ModelicaBuildProvenance,
    ModelicaStagedBuild,
    ModelicaStagingWorkspace,
)
from farcel.contracts.ports import ModelicaAssetStore, ModelicaCompiler
from farcel.contracts.project import ModelAsset
from farcel.contracts.project_paths import is_lowercase_sha256


@dataclass(frozen=True, slots=True)
class _Publication:
    staged_build: ModelicaStagedBuild
    workspace: ModelicaStagingWorkspace
    candidate: ModelicaBuildManifest


class ModelicaAssetStagingService:
    """Stage a verified build package without changing a SimulationProject."""

    def __init__(
        self,
        compiler: ModelicaCompiler,
        asset_store: ModelicaAssetStore,
        asset_validator: ProjectAssetValidator | None = None,
    ) -> None:
        self._compiler = compiler
        self._asset_store = asset_store
        self._asset_validator = asset_validator or ProjectAssetValidator()

    def stage(self, request: ModelicaAssetStagingRequest) -> ModelicaStagedBuild:
        """Snapshot, compile, verify and publish one unregistered build package."""

        return self.stage_for_registration(request).staged_build

    def stage_for_registration(self, request: ModelicaAssetStagingRequest) -> _Publication:
        """Keep publication evidence local to this call, outside the public staged DTO."""
        try:
            project_root = Path(request.project_root)
        except (TypeError, ValueError):
            raise EngineError(
                ErrorCode.CONFIG_ERROR,
                "project_root 必须是可解析的目录路径。",
                {"field": "project_root"},
            ) from None
        _require_pre_staging_request(request, project_root)
        workspace: ModelicaStagingWorkspace | None = None
        try:
            build_id = uuid.uuid4().hex
            workspace = self._asset_store.prepare_source_snapshot(
                project_root,
                Path(request.source_path),
                build_id,
            )
            self._asset_store.verify_source_snapshot(workspace)
            compile_request = ModelicaCompileRequest(
                source_path=workspace.source_path,
                model_name=request.model_name,
                output_directory=workspace.compiler_output_directory,
                compiler_path=request.compiler_path,
                fmi_version=request.fmi_version,
                fmu_type=request.fmu_type,
                timeout_seconds=request.timeout_seconds,
            )
            require_valid_modelica_compile_request(compile_request)
            compiled = self._compiler.compile(compile_request)
            self._asset_store.verify_source_snapshot(workspace)
            _require_compiled_result_matches_request(compiled, request)
            model_asset = ModelAsset(
                asset_id=f"modelica-build-{build_id}",
                display_name=request.model_name,
                relative_path=workspace.fmu_relative_path,
                sha256=compiled.sha256,
            )
            provenance = ModelicaBuildProvenance(
                build_id=build_id,
                source_snapshot=workspace.source_snapshot,
                model_name=request.model_name,
                compiler_name=self._compiler.compiler_name,
                compiler_version=compiled.compiler_version,
                fmi_version=compiled.fmi_version,
                fmu_type=compiled.fmu_type,
                fmu_asset_id=model_asset.asset_id,
            )
            candidate = build_manifest_candidate(provenance, model_asset)
        except EngineError:
            if workspace is not None:
                self._discard_workspace_after_failure(workspace)
            raise

        # Publication failures can indicate a replaced workspace. Do not recursively
        # remove an uncertain directory or discard a package after rename.
        published_fmu = self._asset_store.publish_verified_build(
            workspace, Path(compiled.fmu_path), compiled.sha256, manifest=candidate,
        )
        publication = _Publication(ModelicaStagedBuild(model_asset, provenance), workspace, candidate)
        try:
            self.verify_publication(publication)
            check = self._asset_validator.check(workspace.project_root, model_asset)
            if not _matches_published_asset(check.resolved_path, published_fmu) or not check.report.is_valid:
                raise EngineError(
                    ErrorCode.MODELICA_STAGING_ERROR, "已发布的 Modelica FMU 资产验证失败。",
                    {
                        "stage": "asset_validation",
                        "issues": tuple(
                            {"field": issue.field, "code": issue.code, "message": issue.message}
                            for issue in check.report.issues
                        ),
                    },
                )
        except EngineError as exc:
            raise registration_failure(exc, provenance) from None
        return publication

    def verify_publication(self, publication: _Publication) -> None:
        self._asset_store.verify_published_build(publication.workspace, publication.candidate)

    def _discard_workspace_after_failure(self, workspace: ModelicaStagingWorkspace) -> None:
        try:
            self._asset_store.discard_workspace(workspace)
        except EngineError:
            pass


def build_manifest_candidate(
    provenance: ModelicaBuildProvenance, model_asset: ModelAsset,
) -> ModelicaBuildManifest:
    """Map one validated pair without reading files or invoking the compiler."""
    if not isinstance(provenance, ModelicaBuildProvenance) or not isinstance(model_asset, ModelAsset):
        raise EngineError(
            ErrorCode.CONFIG_ERROR, "构建清单需要关联的来源记录与模型资产。",
            {"stage": "manifest_validation", "field": "manifest"},
        )
    require_valid_modelica_build_provenance(provenance, model_assets=(model_asset,))
    return ModelicaBuildManifest(
        manifest_schema_version=MANIFEST_SCHEMA_VERSION,
        build_id=provenance.build_id,
        model_name=provenance.model_name,
        source=provenance.source_snapshot,
        fmu=ModelicaManifestFile(model_asset.relative_path, model_asset.sha256),
        compiler=ModelicaManifestCompiler(provenance.compiler_name, provenance.compiler_version),
        fmi=ModelicaManifestFmi(provenance.fmi_version, provenance.fmu_type),
    )


def _require_pre_staging_request(
    request: ModelicaAssetStagingRequest,
    project_root: Path,
) -> None:
    """Reuse compilation validation before filesystem staging begins."""

    require_valid_modelica_compile_request(
        ModelicaCompileRequest(
            source_path=request.source_path,
            model_name=request.model_name,
            output_directory=project_root,
            compiler_path=request.compiler_path,
            fmi_version=request.fmi_version,
            fmu_type=request.fmu_type,
            timeout_seconds=request.timeout_seconds,
        )
    )


def _require_compiled_result_matches_request(
    compiled: ModelicaCompileResult,
    request: ModelicaAssetStagingRequest,
) -> None:
    if (
        compiled.fmi_version != request.fmi_version
        or compiled.fmu_type != request.fmu_type
        or not isinstance(compiled.compiler_version, str)
        or not compiled.compiler_version.strip()
        or not is_lowercase_sha256(compiled.sha256)
    ):
        raise EngineError(
            ErrorCode.MODELICA_STAGING_ERROR,
            "Modelica 编译结果与暂存请求不一致或不完整。",
            {"stage": "compile_result"},
        )


def _matches_published_asset(resolved_path: Path | None, published_fmu: Path) -> bool:
    if resolved_path is None:
        return False
    try:
        return resolved_path.samefile(published_fmu)
    except OSError:
        return False


def registration_failure(
    failure: EngineError,
    provenance: ModelicaBuildProvenance,
) -> EngineError:
    details = dict(failure.details)
    details.update(
        {
            "unregistered_build": {
                "build_id": provenance.build_id,
                "fmu_relative_path": (
                    f"modelica-builds/build-{provenance.build_id}/model/model.fmu"
                ),
            },
        }
    )
    details.setdefault("stage", "project_persistence")
    return EngineError(
        failure.code,
        "Modelica 构建包已发布，但 project.json 登记未完成。",
        details,
    )
