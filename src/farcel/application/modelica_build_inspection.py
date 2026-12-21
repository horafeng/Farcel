"""Orchestrate one read-only inspection without touching engine model caches."""

from __future__ import annotations

from pathlib import Path

from farcel.application.modelica_provenance_validation import validate_modelica_build_provenance
from farcel.contracts.errors import EngineError, ErrorCode
from farcel.contracts.modelica_inspection import HistoricalHashStatus as HashStatus
from farcel.contracts.modelica_inspection import ModelicaBuildInspection, ModelicaBuildStatus as Status
from farcel.contracts.models import InterfaceType, ValidationIssue
from farcel.contracts.ports import ModelImporter, ModelicaBuildInspectionStore, ProjectRevisionRepository
from farcel.contracts.project_paths import is_lowercase_sha256


class ModelicaBuildInspectionService:
    def __init__(self, store: ModelicaBuildInspectionStore, repository: ProjectRevisionRepository, importer: ModelImporter) -> None:
        self._store, self._repository, self._importer = store, repository, importer

    def inspect(self, root: str | Path, build_id: str) -> ModelicaBuildInspection:
        try:
            root = Path(root)
        except (TypeError, ValueError):
            raise EngineError(ErrorCode.CONFIG_ERROR, "project_root 无效。", {"field": "project_root"}) from None
        files = self._store.inspect(root, build_id)
        revision = self._repository.load_with_revision(root)
        project = revision.project
        prefix = f"modelica-builds/build-{build_id}"
        source_path, fmu_path = f"{prefix}/source/model.mo", f"{prefix}/model/model.fmu"
        builds = [item for item in project.modelica_build_provenance if item.build_id == build_id]
        assets = [asset for asset in project.model_assets if asset.relative_path == fmu_path]
        provenance = builds[0] if len(builds) == 1 else None
        linked = [asset for asset in project.model_assets if provenance is not None and asset.asset_id == provenance.fmu_asset_id]
        asset = linked[0] if len(linked) == 1 else None
        conflict = len(builds) > 1
        if provenance is not None:
            conflict |= (len(linked) != 1 or len(assets) != 1 or asset != assets[0]
                         or provenance.source_snapshot.relative_path != source_path
                         or sum(p.fmu_asset_id == provenance.fmu_asset_id for p in project.modelica_build_provenance) != 1
                         or sum(p.source_snapshot.relative_path == source_path for p in project.modelica_build_provenance) != 1)
        else:
            conflict |= (bool(assets)
                         or any(a.asset_id == f"modelica-build-{build_id}" for a in project.model_assets)
                         or any(p.source_snapshot.relative_path == source_path for p in project.modelica_build_provenance))
        issues = list(files.issues)
        status = files.state
        source_expected = provenance.source_snapshot.sha256 if provenance else None
        fmu_expected = asset.sha256 if asset else None
        source_check = _compare(files.source_sha256, source_expected)
        fmu_check = _compare(files.fmu_sha256, fmu_expected)
        metadata = None
        fmi2_cs = cs_executable = None
        if conflict:
            status = Status.CONFLICTED
            issues.append(ValidationIssue("project", "BUILD_ASSOCIATION_CONFLICT", "Project 中的构建关联存在冲突或歧义。"))
        elif files.state is Status.PUBLISHED_UNREGISTERED:
            if provenance and not validate_modelica_build_provenance(provenance, model_assets=project.model_assets).is_valid:
                status = Status.CORRUPTED
                issues.append(ValidationIssue("provenance", "INVALID_PROVENANCE", "构建来源记录不符合当前合同。"))
            elif provenance and (not is_lowercase_sha256(source_expected) or not is_lowercase_sha256(fmu_expected)):
                status = Status.CORRUPTED
                issues.append(ValidationIssue("project", "INVALID_HISTORICAL_HASH", "历史散列缺失或格式无效。"))
            elif HashStatus.MISMATCH in (source_check, fmu_check):
                status = Status.CORRUPTED
                issues.append(ValidationIssue("package", "HASH_MISMATCH", "构建文件与历史散列不一致。"))
            else:
                try:
                    metadata = self._importer.load(root / fmu_path)
                    fmi2_cs = metadata.fmi_version == "2.0" and InterfaceType.CO_SIMULATION in metadata.interface_types
                    cs_executable = any(c.interface_type is InterfaceType.CO_SIMULATION and c.can_execute for c in metadata.interface_capabilities)
                    if not fmi2_cs:
                        status = Status.CORRUPTED
                        issues.append(ValidationIssue("fmu", "UNEXPECTED_INTERFACE", "FMU 不是 FMI 2.0 Co-Simulation。"))
                    elif provenance:
                        status = Status.REGISTERED
                    else:
                        issues.append(ValidationIssue("package", "HISTORICAL_HASH_UNAVAILABLE", "未登记包没有历史散列；不能证明可恢复。"))
                except EngineError as exc:
                    status = Status.UNKNOWN if exc.code is ErrorCode.UNSUPPORTED_FMI else Status.CORRUPTED
                    issues.append(ValidationIssue("fmu", "FMU_INSPECTION_FAILED", f"无法检查 FMU 元数据：{exc.code.value}。"))
                except Exception:
                    status = Status.UNKNOWN
                    issues.append(ValidationIssue("fmu", "FMU_INSPECTION_FAILED", "无法检查 FMU 元数据。"))
        if provenance and files.state is Status.NOT_FOUND:
            status = Status.CORRUPTED
            issues.append(ValidationIssue("package", "REGISTERED_PACKAGE_MISSING", "已登记构建包不存在。"))
        after_files = self._store.inspect(root, build_id)
        after_revision = self._repository.load_with_revision(root)
        if files != after_files or revision.document_sha256 != after_revision.document_sha256:
            status = Status.CONFLICTED
            issues.append(ValidationIssue("project", "INSPECTION_CHANGED", "检查期间 Project 或构建包发生变化。"))
            metadata = None
            fmi2_cs = cs_executable = None
            source_check = fmu_check = HashStatus.NOT_CHECKED
        return ModelicaBuildInspection(build_id, status, project.schema_version, prefix,
            files.source_exists, files.fmu_exists, files.source_sha256, files.fmu_sha256,
            source_expected, fmu_expected, source_check, fmu_check, asset, provenance,
            metadata, fmi2_cs, cs_executable, tuple(issues))


def _compare(current: str | None, expected: str | None) -> HashStatus:
    if current is None:
        return HashStatus.NOT_CHECKED
    if not is_lowercase_sha256(expected):
        return HashStatus.NOT_VERIFIABLE
    return HashStatus.MATCH if current == expected else HashStatus.MISMATCH
