"""Orchestrate one read-only inspection without touching engine model caches."""

from __future__ import annotations

from collections.abc import Callable
from dataclasses import dataclass, replace
from pathlib import Path

from farcel.application.modelica_provenance_validation import validate_modelica_build_provenance
from farcel.contracts.errors import EngineError, ErrorCode
from farcel.contracts.modelica_inspection import HistoricalHashStatus as HashStatus
from farcel.contracts.modelica_inspection import (
    ManifestStatus, ModelicaBuildFiles, ModelicaBuildInspection, ModelicaBuildStatus as Status,
)
from farcel.contracts.modelica_provenance import ModelicaBuildProvenance
from farcel.contracts.models import InterfaceType, ValidationIssue
from farcel.contracts.ports import (
    ModelImporter, ModelicaBuildInspectionStore, ProjectAdoptionRepository, ProjectRevisionRepository,
)
from farcel.contracts.project import ModelAsset, ProjectRevision, SimulationProject
from farcel.contracts.project_paths import is_lowercase_sha256


@dataclass(frozen=True, slots=True)
class _ModelicaBuildObservation:
    root: Path
    revision: ProjectRevision
    document_identity: tuple[int, ...]
    files: ModelicaBuildFiles
    inspection: ModelicaBuildInspection
    paths: tuple[str, ...]
    identities: tuple[tuple[int, ...] | None, ...] | None

    def invalidated(self) -> _ModelicaBuildObservation:
        inspection = _changed(self.inspection.build_id, self.revision.project,
                              self.inspection.package_relative_path)
        return replace(self, inspection=inspection, files=ModelicaBuildFiles(Status.CONFLICTED),
                       document_identity=(), paths=(), identities=None)


class ModelicaBuildInspectionService:
    def __init__(self, store: ModelicaBuildInspectionStore, repository: ProjectRevisionRepository, importer: ModelImporter) -> None:
        self._store, self._repository, self._importer = store, repository, importer

    def inspect(self, root: str | Path, build_id: str) -> ModelicaBuildInspection:
        return self._observe(root, build_id, self._repository.load_with_revision).inspection

    def observe_for_adoption(
        self, root: str | Path, build_id: str, repository: ProjectAdoptionRepository,
    ) -> _ModelicaBuildObservation:
        return self._observe(root, build_id, repository.load_adoption_revision, adoption=True)

    def _observe(
        self, root: str | Path, build_id: str, read: Callable[[Path], ProjectRevision],
        *, adoption: bool = False,
    ) -> _ModelicaBuildObservation:
        try:
            path = Path(root)
        except (TypeError, ValueError):
            raise EngineError(ErrorCode.CONFIG_ERROR, "project_root 无效。", {"field": "project_root"}) from None

        root = self._store.project_root(path, build_id)
        document = self._store.document_identity(root)
        revision = read(root)
        project = revision.project
        prefix = f"modelica-builds/build-{build_id}"
        source_path, fmu_path = f"{prefix}/source/model.mo", f"{prefix}/model/model.fmu"

        def changed() -> _ModelicaBuildObservation:
            return _ModelicaBuildObservation(root, revision, (), ModelicaBuildFiles(Status.CONFLICTED),
                                             _changed(build_id, project, prefix), (), None)

        if self._store.document_identity(root) != document:
            return changed()

        files = self._store.inspect(root, build_id)
        provenance, asset, conflict = _registration(
            project, build_id, source_path, fmu_path, files.manifest is not None,
        )
        other_paths = _other_paths(project, provenance, asset)
        conflict |= source_path in other_paths or fmu_path in other_paths
        paths = (source_path, fmu_path, *other_paths)
        references = None
        if files.state is Status.PUBLISHED_UNREGISTERED and not conflict:
            references = self._store.reference_identities(root, paths)
            if references is not None:
                if len(references) != len(paths) or None in references[:2]:
                    return changed()
                # Compare aliases by physical ID, retain all attributes for drift detection.
                source, fmu, *others = (item[:2] for item in references if item is not None)
                conflict = source == fmu or source in others or fmu in others
                if adoption and files.manifest_status is ManifestStatus.CONSISTENT:
                    # C2 file order ends in marker, snapshot, FMU and manifest.
                    if (len(files.identity) != 9 or any(len(item) < 2 or not item[1] for item in files.identity)
                            or files.identity[0][:2] != document[:2] or len(document) < 4
                            or files.manifest_identity != (*files.identity[-1], 1)
                            or files.manifest is None or not is_lowercase_sha256(files.manifest_sha256)
                            or files.manifest.build_id != build_id
                            or files.manifest.source.sha256 != files.source_sha256
                            or files.manifest.fmu.sha256 != files.fmu_sha256
                            or any(item is not None and (len(item) < 2 or not item[1]) for item in references)):
                        return changed()
                    marker_id, source_id, fmu_id, manifest_id = (item[:2] for item in files.identity[-4:])
                    if (source, fmu) != (source_id, fmu_id):
                        return changed()
                    conflict |= any(item in others for item in (marker_id, manifest_id, document[2:4]))

        result = _classify(build_id, prefix, project, files, provenance, asset, conflict, references is None)
        if result.status is Status.PUBLISHED_UNREGISTERED:
            result = self._inspect_fmu(root / fmu_path, result)

        observation = _ModelicaBuildObservation(root, revision, document, files, result, paths, references)
        return self.recheck(observation, read)

    def recheck(
        self, observation: _ModelicaBuildObservation, read: Callable[[Path], ProjectRevision],
    ) -> _ModelicaBuildObservation:
        """Close the observation again after consumer-side validation and encoding."""
        root, document = observation.root, observation.document_identity
        if not document or self._store.document_identity(root) != document:
            return observation.invalidated()
        after = read(root)
        if (self._store.document_identity(root) != document or observation.revision != after
                or observation.files != self._store.inspect(root, observation.inspection.build_id)
                or (observation.identities is not None
                    and observation.identities != self._store.reference_identities(root, observation.paths))
                or self._store.document_identity(root) != document):
            return observation.invalidated()
        return observation

    def _inspect_fmu(self, path: Path, result: ModelicaBuildInspection) -> ModelicaBuildInspection:
        try:
            metadata = self._importer.load(path)
        except EngineError as exc:
            status = Status.UNKNOWN if exc.code is ErrorCode.UNSUPPORTED_FMI else Status.CORRUPTED
            issue = ValidationIssue("fmu", "FMU_INSPECTION_FAILED", f"无法检查 FMU 元数据：{exc.code.value}。")
            return replace(result, status=status, issues=(*result.issues, issue))
        except Exception:
            issue = ValidationIssue("fmu", "FMU_INSPECTION_FAILED", "无法检查 FMU 元数据。")
            return replace(result, status=Status.UNKNOWN, issues=(*result.issues, issue))

        fmi2_cs = metadata.fmi_version == "2.0" and InterfaceType.CO_SIMULATION in metadata.interface_types
        executable = any(c.interface_type is InterfaceType.CO_SIMULATION and c.can_execute
                         for c in metadata.interface_capabilities)
        issues = list(result.issues)
        if not fmi2_cs:
            status = Status.CORRUPTED
            issues.append(ValidationIssue("fmu", "UNEXPECTED_INTERFACE", "FMU 不是 FMI 2.0 Co-Simulation。"))
        elif result.provenance:
            status = Status.REGISTERED
        else:
            status = Status.PUBLISHED_UNREGISTERED
            issues.append(ValidationIssue("package", "HISTORICAL_HASH_UNAVAILABLE", "未登记包没有历史散列，不能证明可恢复。"))
        return replace(result, status=status, metadata=metadata, fmi2_cs=fmi2_cs,
                       current_platform_cs_executable=executable, issues=tuple(issues))


def _registration(
    project: SimulationProject, build_id: str, source_path: str, fmu_path: str,
    has_manifest: bool,
) -> tuple[ModelicaBuildProvenance | None, ModelAsset | None, bool]:
    builds = [p for p in project.modelica_build_provenance if p.build_id == build_id]
    # A unique pair pointing at both fixed paths can expose a damaged Project ID.
    # Never infer a registration from an asset alone.
    if has_manifest and not builds:
        builds = [p for p in project.modelica_build_provenance
                  if p.source_snapshot.relative_path == source_path
                  and any(a.asset_id == p.fmu_asset_id and a.relative_path == fmu_path
                          for a in project.model_assets)]
    provenance = builds[0] if len(builds) == 1 else None
    linked = [a for a in project.model_assets if provenance and a.asset_id == provenance.fmu_asset_id]
    asset = linked[0] if len(linked) == 1 else None
    reserved = f"modelica-build-{build_id}"
    conflict = (
        len(builds) > 1
        or (provenance is not None and (
            asset is None or (not has_manifest and (
                asset.relative_path != fmu_path or provenance.source_snapshot.relative_path != source_path
            ))
        ))
        or any(a.asset_id == reserved and a is not asset for a in project.model_assets)
        or any(p is not provenance and p.fmu_asset_id in (reserved, asset.asset_id if asset else None)
               for p in project.modelica_build_provenance)
    )
    return provenance, asset, conflict


def _other_paths(project: SimulationProject, provenance: ModelicaBuildProvenance | None,
                 asset: ModelAsset | None) -> tuple[str, ...]:
    # Normal case nodes intentionally reuse the registered asset's exact path.
    paths = [a.relative_path for a in project.model_assets if a is not asset]
    paths.extend(p.source_snapshot.relative_path for p in project.modelica_build_provenance if p is not provenance)
    paths.extend(node.model_path for case in project.simulation_cases for node in case.graph.nodes
                 if asset is None or node.model_path != asset.relative_path)
    paths.extend(record.result_path for record in project.run_history)
    return tuple(dict.fromkeys(paths))


def _manifest_differences(files: ModelicaBuildFiles, provenance: ModelicaBuildProvenance,
                          asset: ModelAsset) -> list[ValidationIssue]:
    manifest = files.manifest
    if manifest is None:
        return []
    pairs = (
        ("build_id", manifest.build_id, provenance.build_id),
        ("model_name", manifest.model_name, provenance.model_name),
        ("source.relative_path", manifest.source.relative_path, provenance.source_snapshot.relative_path),
        ("source.sha256", manifest.source.sha256, provenance.source_snapshot.sha256),
        ("fmu.relative_path", manifest.fmu.relative_path, asset.relative_path),
        ("fmu.sha256", manifest.fmu.sha256, asset.sha256),
        ("compiler.name", manifest.compiler.name, provenance.compiler_name),
        ("compiler.version", manifest.compiler.version, provenance.compiler_version),
        ("fmi.version", manifest.fmi.version, provenance.fmi_version),
        ("fmi.interface_type", manifest.fmi.interface_type, provenance.fmu_type),
    )
    return [ValidationIssue(f"manifest.{field}", "MANIFEST_PROJECT_MISMATCH", "清单字段与 Project 登记不一致。")
            for field, current, saved in pairs if current != saved]


def _classify(
    build_id: str, prefix: str, project: SimulationProject, files: ModelicaBuildFiles,
    provenance: ModelicaBuildProvenance | None, asset: ModelAsset | None,
    conflict: bool, uncertain: bool,
) -> ModelicaBuildInspection:
    issues = list(files.issues)
    status = files.state
    if files.manifest_status is ManifestStatus.ABSENT:
        issues.append(ValidationIssue("manifest", "MANIFEST_ABSENT_HISTORY_UNVERIFIED",
                                      "当前构建包没有清单，无法判断其历史清单状态。"))
    differences = _manifest_differences(files, provenance, asset) if provenance and asset else []
    issues.extend(differences)
    source_expected = provenance.source_snapshot.sha256 if provenance else None
    fmu_expected = asset.sha256 if asset else None
    source_check = _compare(files.source_sha256, source_expected)
    fmu_check = _compare(files.fmu_sha256, fmu_expected)
    if provenance and status in (Status.NOT_FOUND, Status.STAGING):
        status = Status.CORRUPTED
        issues.append(ValidationIssue("package", "REGISTERED_PACKAGE_MISSING", "已登记构建缺少正式构建包。"))
    if conflict:
        status = Status.CONFLICTED
        issues.append(ValidationIssue("project", "BUILD_ASSOCIATION_CONFLICT", "Project 中的构建关联存在冲突或歧义。"))
    elif status is Status.PUBLISHED_UNREGISTERED:
        if uncertain:
            status = Status.UNKNOWN
            issues.append(ValidationIssue("project", "UNSAFE_BUILD_REFERENCE", "无法安全确认构建引用的文件身份。"))
        elif differences:
            status = Status.CORRUPTED
        elif provenance and not validate_modelica_build_provenance(provenance, model_assets=project.model_assets).is_valid:
            status = Status.CORRUPTED
            issues.append(ValidationIssue("provenance", "INVALID_PROVENANCE", "构建来源记录不符合当前合同。"))
        elif provenance and (not is_lowercase_sha256(source_expected) or not is_lowercase_sha256(fmu_expected)):
            status = Status.CORRUPTED
            issues.append(ValidationIssue("project", "INVALID_HISTORICAL_HASH", "历史散列缺失或格式无效。"))
        elif HashStatus.MISMATCH in (source_check, fmu_check):
            status = Status.CORRUPTED
            issues.append(ValidationIssue("package", "HASH_MISMATCH", "构建文件与历史散列不一致。"))
        elif not provenance and files.manifest_status is ManifestStatus.CONSISTENT:
            issues.append(ValidationIssue("manifest", "MANIFEST_ORIGIN_UNVERIFIED",
                                          "清单与当前文件一致，来源未经独立认证。"))
    if status in (Status.CONFLICTED, Status.UNKNOWN):
        source_check = fmu_check = HashStatus.NOT_CHECKED
    return ModelicaBuildInspection(
        build_id, status, project.schema_version, prefix,
        files.source_exists, files.fmu_exists, files.source_sha256, files.fmu_sha256,
        source_expected, fmu_expected, source_check, fmu_check, asset, provenance,
        None, None, None, tuple(issues),
    )


def _changed(build_id: str, project: SimulationProject, prefix: str) -> ModelicaBuildInspection:
    issue = ValidationIssue("project", "INSPECTION_CHANGED", "检查期间 Project、构建包或引用文件发生变化。")
    return ModelicaBuildInspection(
        build_id, Status.CONFLICTED, project.schema_version, prefix,
        None, None, None, None, None, None, HashStatus.NOT_CHECKED, HashStatus.NOT_CHECKED,
        None, None, None, None, None, (issue,),
    )


def _compare(current: str | None, expected: str | None) -> HashStatus:
    if current is None:
        return HashStatus.NOT_CHECKED
    if not is_lowercase_sha256(expected):
        return HashStatus.NOT_VERIFIABLE
    return HashStatus.MATCH if current == expected else HashStatus.MISMATCH
