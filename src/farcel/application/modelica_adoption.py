"""Explicit adoption of current package contents. No compiler, runtime or repair path."""

from __future__ import annotations

from dataclasses import dataclass, replace
import hashlib
from pathlib import Path

from farcel.application.modelica_build_inspection import ModelicaBuildInspectionService, _ModelicaBuildObservation
from farcel.application.project_validation import ProjectValidator
from farcel.contracts.errors import EngineError, ErrorCode
from farcel.contracts.modelica_adoption import (
    ModelicaAdoptionEligibility as Eligibility,
    ModelicaAdoptionEvidence,
    ModelicaAdoptionOutcome as Outcome,
    ModelicaAdoptionPreview,
    ModelicaAdoptionRequest,
    ModelicaAdoptionResult,
)
from farcel.contracts.modelica_inspection import ManifestStatus, ModelicaBuildStatus as Status
from farcel.contracts.modelica_provenance import ModelicaBuildProvenance, ModelicaSourceSnapshot
from farcel.contracts.models import ValidationIssue
from farcel.contracts.ports import ModelImporter, ModelicaBuildInspectionStore, ProjectAdoptionRepository
from farcel.contracts.project import ModelAsset, SimulationProject


def _encode(value: object) -> bytes:
    """Version 1 uses type, unsigned big-endian byte length, payload at each level."""
    if value is None:
        tag, data = b"N", b""
    elif type(value) is bool:
        tag, data = b"B", bytes([value])
    elif type(value) is int:
        tag, data = b"I", format(value, "d").encode("ascii")
    elif type(value) is str:
        tag, data = b"S", value.encode("utf-8")
    elif type(value) is tuple:
        tag, data = b"T", b"".join(_encode(item) for item in value)
    else:
        raise TypeError("不支持的采纳摘要字段类型")
    return tag + len(data).to_bytes(8, "big") + data


def _fingerprint(purpose: str, *fields: object) -> str:
    return hashlib.sha256(_encode(("farcel.modelica.adopt", 1, purpose, fields))).hexdigest()


def _pair_fields(asset: ModelAsset, provenance: ModelicaBuildProvenance) -> tuple:
    return (
        (asset.asset_id, asset.display_name, asset.relative_path, asset.sha256),
        (provenance.build_id, provenance.source_snapshot.relative_path, provenance.source_snapshot.sha256,
         provenance.model_name, provenance.compiler_name, provenance.compiler_version,
         provenance.fmi_version, provenance.fmu_type, provenance.fmu_asset_id),
    )


def _package_fingerprint(observation: _ModelicaBuildObservation, pair: tuple) -> str:
    files, inspection = observation.files, observation.inspection
    metadata = inspection.metadata
    # C2 verified that the marker consists of exactly the build ID in UTF-8.
    # Only the root's timestamps may change as a normal consequence of saving.
    return _fingerprint(
        "package", str(observation.root), observation.document_identity[:2],
        observation.revision.project.project_id, inspection.build_id,
        files.identity[1:], hashlib.sha256(inspection.build_id.encode("ascii")).hexdigest(),
        files.manifest_identity, files.manifest_sha256, files.source_sha256, files.fmu_sha256,
        metadata.fmi_version, tuple(sorted(item.value for item in metadata.interface_types)), pair,
    )


def _references_fingerprint(observation: _ModelicaBuildObservation, project: SimulationProject) -> str:
    # Keep every declaration, including repeated uses of a single asset in Cases.
    identities = dict(zip(observation.paths, observation.identities, strict=True))
    records = []

    def add(kind: str, position: tuple[int, ...], path: str) -> None:
        identity = identities[path]
        records.append((kind, position, path, identity is not None, identity))

    for index, asset in enumerate(project.model_assets):
        add("asset", (index,), asset.relative_path)
    for index, provenance in enumerate(project.modelica_build_provenance):
        add("source", (index,), provenance.source_snapshot.relative_path)
    for index, case in enumerate(project.simulation_cases):
        for node_index, node in enumerate(case.graph.nodes):
            add("node", (index, node_index), node.model_path)
    for index, record in enumerate(project.run_history):
        add("result", (index,), record.result_path)
    return _fingerprint("references", tuple(sorted(records)))


def _candidate(observation: _ModelicaBuildObservation) -> tuple[ModelAsset, ModelicaBuildProvenance]:
    files = observation.files
    manifest = files.manifest
    build_id = observation.inspection.build_id
    prefix = f"modelica-builds/build-{build_id}"
    asset = ModelAsset(f"modelica-build-{build_id}", manifest.model_name,
                       f"{prefix}/model/model.fmu", files.fmu_sha256)
    provenance = ModelicaBuildProvenance(
        build_id, ModelicaSourceSnapshot(f"{prefix}/source/model.mo", files.source_sha256),
        manifest.model_name, manifest.compiler.name, manifest.compiler.version,
        manifest.fmi.version, manifest.fmi.interface_type, asset.asset_id,
    )
    return asset, provenance


def _evidence(
    observation: _ModelicaBuildObservation, asset: ModelAsset, provenance: ModelicaBuildProvenance,
    expected: str,
) -> ModelicaAdoptionEvidence:
    revision = observation.revision
    pair = _pair_fields(asset, provenance)
    package = _package_fingerprint(observation, pair)
    references = _references_fingerprint(observation, revision.project)
    review = _fingerprint(
        "review", revision.project.project_id, provenance.build_id, revision.document_sha256,
        observation.document_identity, observation.files.manifest_sha256, package, references, expected, pair,
    )
    return ModelicaAdoptionEvidence(
        revision.project.project_id, provenance.build_id, revision.document_sha256,
        observation.files.manifest_sha256, package, references, review, expected,
    )


@dataclass(frozen=True, slots=True)
class _Review:
    observation: _ModelicaBuildObservation
    preview: ModelicaAdoptionPreview
    candidate: SimulationProject | None = None
    stage: str = "eligibility"


def _preview(
    observation: _ModelicaBuildObservation, issues: list[ValidationIssue],
    eligibility: Eligibility = Eligibility.INELIGIBLE,
    candidate: SimulationProject | None = None, evidence: ModelicaAdoptionEvidence | None = None,
    *, stage: str = "eligibility",
) -> _Review:
    project = observation.revision.project
    preview = ModelicaAdoptionPreview(
        observation.inspection, project.project_id, project.name,
        observation.files.manifest_status, eligibility,
        candidate.model_assets[-1] if candidate else None,
        candidate.modelica_build_provenance[-1] if candidate else None,
        evidence, tuple(issues),
    )
    return _Review(observation, preview, candidate, stage)


def _warnings(observation: _ModelicaBuildObservation) -> list[ValidationIssue]:
    metadata = observation.inspection.metadata
    manifest = observation.files.manifest
    issues = []
    if metadata.model_name != manifest.model_name:
        issues.append(ValidationIssue("model_name", "FMU_NAME_DIFFERENT", "FMU 导出名称与清单类名不同。"))
    if metadata.generation_tool != f"{manifest.compiler.name} {manifest.compiler.version}":
        issues.append(ValidationIssue("generation_tool", "FMU_TOOL_UNVERIFIED",
                                      "FMU 生成工具声明缺失或与清单不同，来源未经独立认证。"))
    if not observation.inspection.current_platform_cs_executable:
        issues.append(ValidationIssue("fmu", "CS_NOT_EXECUTABLE", "当前平台不能执行此 FMU 的 CS 接口。"))
    return issues


def _failure(
    build_id: str, stage: str, code: ErrorCode, message: str,
    issues: tuple[ValidationIssue, ...] = (), state: str = "NOT_WRITTEN",
) -> EngineError:
    if not issues:
        issues = (ValidationIssue("project", code.value, message),)
    return EngineError(code, message, {
        "stage": stage, "build_id": build_id, "write_state": state,
        "issues": tuple({"field": issue.field, "code": issue.code, "message": issue.message} for issue in issues),
    })


def _conflict(build_id: str, issues: tuple[ValidationIssue, ...] = ()) -> EngineError:
    message = "项目、构建包、引用或确认信息已变化，请重新预览。"
    return _failure(build_id, "recheck", ErrorCode.PROJECT_CONFLICT, message,
                    (*issues, ValidationIssue("evidence", "INSPECTION_CHANGED", message)))


def _ineligible(review: _Review) -> EngineError:
    preview = review.preview
    codes = {issue.code for issue in preview.issues}
    stage, code = review.stage, ErrorCode.CONFIG_ERROR
    if "INSPECTION_CHANGED" in codes:
        stage, code = "recheck", ErrorCode.PROJECT_CONFLICT
    elif codes & {"BUILD_ASSOCIATION_CONFLICT", "MANIFEST_PROJECT_MISMATCH", "DUPLICATE_PACKAGE"}:
        stage, code = "association", ErrorCode.PROJECT_CONFLICT
    elif codes & {"UNSAFE_BUILD_REFERENCE", "UNSAFE_OR_UNREADABLE", "MARKER_MISMATCH", "MISSING_ENTRY"}:
        stage, code = "package", ErrorCode.PROJECT_IO_ERROR
    elif codes & {"FMU_INSPECTION_FAILED", "UNEXPECTED_INTERFACE"}:
        stage, code = "package", ErrorCode.MODELICA_FMU_INVALID
    elif "MANIFEST_HASH_MISMATCH" in codes:
        stage = "package"
    elif preview.manifest_status in (ManifestStatus.ABSENT, ManifestStatus.INVALID, ManifestStatus.UNSUPPORTED):
        stage = "manifest"
    return _failure(preview.inspection.build_id, stage, code, "当前构建包不能采纳，请检查后重新预览。",
                    preview.issues)


class ModelicaAdoptionService:
    """Read-only preview, one confirmed conditional append, and verified readback."""

    def __init__(
        self, store: ModelicaBuildInspectionStore, repository: ProjectAdoptionRepository,
        importer: ModelImporter, validator: ProjectValidator | None = None,
    ) -> None:
        self._repository = repository
        self._inspection = ModelicaBuildInspectionService(store, repository, importer)
        self._validator = validator or ProjectValidator(importer)

    def preview_project_modelica_adoption(
        self, project_root: str | Path, build_id: str,
    ) -> ModelicaAdoptionPreview:
        return self._review(project_root, build_id).preview

    def _review(self, root: str | Path, build_id: str) -> _Review:
        try:
            if isinstance(root, str) and not root.strip():
                raise EngineError(ErrorCode.CONFIG_ERROR, "项目目录不能为空。")
            observed = self._inspection.observe_for_adoption(root, build_id, self._repository)
        except EngineError as exc:
            raise _failure(build_id, "project_read", exc.code, exc.message) from None
        except OSError:
            raise _failure(build_id, "project_read", ErrorCode.PROJECT_IO_ERROR, "无法读取项目。") from None

        try:
            review = self._assess(observed)
            if observed.inspection.status not in (Status.PUBLISHED_UNREGISTERED, Status.REGISTERED):
                return review
            final = self._inspection.recheck(observed, self._repository.load_adoption_revision)
            if final is not observed:
                return _preview(final, list(final.inspection.issues))
            return review
        except EngineError as exc:
            raise _failure(build_id, "recheck", exc.code, exc.message) from None
        except OSError:
            raise _failure(build_id, "recheck", ErrorCode.PROJECT_IO_ERROR, "无法复核采纳证据。") from None

    def _assess(self, observed: _ModelicaBuildObservation) -> _Review:
        project = observed.revision.project
        inspection, files = observed.inspection, observed.files
        issues = list(inspection.issues)
        if project.schema_version != "1.1":
            issues.append(ValidationIssue("schema_version", "PROJECT_SCHEMA_REQUIRED", "采纳要求项目版本 1.1。"))
            return _preview(observed, issues)
        if files.manifest_status is ManifestStatus.ABSENT:
            issues.append(ValidationIssue("manifest", "MANIFEST_MISSING", "历史构建包缺少清单，不能采纳。"))
        elif files.manifest_status is ManifestStatus.UNSUPPORTED:
            issues.append(ValidationIssue("manifest", "MANIFEST_VERSION_UNSUPPORTED", "清单版本或大小不受支持。"))
        if (inspection.status not in (Status.PUBLISHED_UNREGISTERED, Status.REGISTERED)
                or files.manifest_status is not ManifestStatus.CONSISTENT
                or inspection.fmi2_cs is not True or not inspection.metadata):
            if not issues:
                issues.append(ValidationIssue("package", "PACKAGE_NOT_READY", "缺少可采纳的正式构建包。"))
            return _preview(observed, issues)
        if (observed.identities is None or None in observed.identities
                or not observed.document_identity[1] or not files.manifest_identity):
            issues.append(ValidationIssue("project", "UNSAFE_BUILD_REFERENCE", "项目引用缺失或无法确认文件身份。"))
            return _preview(observed, issues)

        issues.extend(_warnings(observed))
        current = self._validator.validate(observed.root, project)
        if not current.is_valid:
            return _preview(observed, issues + list(current.issues))
        if inspection.status is Status.REGISTERED:
            return _preview(observed, issues, Eligibility.ALREADY_REGISTERED)

        asset, provenance = _candidate(observed)
        candidate = replace(
            project, model_assets=(*project.model_assets, asset),
            modelica_build_provenance=(*project.modelica_build_provenance, provenance),
        )
        proposed = self._validator.validate(observed.root, candidate)
        if not proposed.is_valid:
            return _preview(observed, issues + list(proposed.issues), stage="pre_persist")
        expected = self._repository.encoded_document_sha256(candidate)
        evidence = _evidence(observed, asset, provenance, expected)
        return _preview(observed, issues, Eligibility.ELIGIBLE, candidate, evidence)

    def adopt_project_modelica_build(self, request: ModelicaAdoptionRequest) -> ModelicaAdoptionResult:
        if type(request) is not ModelicaAdoptionRequest or request.confirmed is not True:
            build_id = request.evidence.build_id if type(request) is ModelicaAdoptionRequest else ""
            message = "必须明确确认采纳当前构建包。"
            raise _failure(build_id, "request", ErrorCode.CONFIG_ERROR, message,
                           (ValidationIssue("confirmed", "ADOPTION_CONFIRMATION_REQUIRED", message),))

        evidence = request.evidence
        build_id = evidence.build_id
        review = self._review(request.project_root, build_id)
        root = review.observation.root
        if review.preview.eligibility is Eligibility.ALREADY_REGISTERED:
            return self._registered_result(review, evidence, Outcome.ALREADY_REGISTERED)
        if review.preview.eligibility is Eligibility.INELIGIBLE:
            raise _ineligible(review)
        if review.preview.evidence != evidence:
            raise _conflict(build_id, review.preview.issues)

        # A fresh observation brackets project validation, importer work and encoding.
        final = self._review(root, build_id)
        if (final.preview.evidence != evidence or final.candidate is None
                or final.candidate != review.candidate):
            raise _conflict(build_id, final.preview.issues)
        candidate = final.candidate
        try:
            self._repository.save_if_unchanged(root, candidate, final.observation.revision.document_sha256)
        except Exception as exc:
            code = exc.code if isinstance(exc, EngineError) else ErrorCode.PROJECT_IO_ERROR
            state = exc.details.get("write_state") if isinstance(exc, EngineError) else None
            known = state == "NOT_WRITTEN" or (
                state is None and code in (ErrorCode.PROJECT_CONFLICT, ErrorCode.PROJECT_FORMAT_ERROR)
            )
            message = ("未写入项目，请重新预览。" if known else
                       "保存结果未知，请重新打开项目并检查，禁止自动重试。")
            raise _failure(build_id, "conditional_save", code, message,
                           state="NOT_WRITTEN" if known else "UNKNOWN") from None

        try:
            saved = self._review(root, build_id)
            if saved.observation.revision.project != candidate:
                raise _conflict(build_id)
            return self._registered_result(saved, evidence, Outcome.ADOPTED)
        except Exception as exc:
            code = exc.code if isinstance(exc, EngineError) else ErrorCode.PROJECT_IO_ERROR
            message = "已执行保存，当前登记状态未确认，请重新打开项目并检查，禁止自动重试。"
            issue = ValidationIssue("project", "POST_SAVE_UNVERIFIED", message)
            error = _failure(build_id, "post_verify", code, message, (issue,), "WRITTEN_UNVERIFIED")
            if isinstance(exc, EngineError):
                error.details = {
                    **error.details, "cause_stage": exc.details.get("stage"),
                    "issues": (*error.details["issues"], *exc.details.get("issues", ())),
                }
            raise error from None

    def _registered_result(
        self, review: _Review, evidence: ModelicaAdoptionEvidence, outcome: Outcome,
    ) -> ModelicaAdoptionResult:
        observed = review.observation
        revision = observed.revision
        project = revision.project
        if (review.preview.eligibility is not Eligibility.ALREADY_REGISTERED
                or project.project_id != evidence.project_id
                or revision.document_sha256 != evidence.expected_project_sha256
                or observed.files.manifest_sha256 != evidence.manifest_sha256):
            raise _conflict(evidence.build_id, review.preview.issues)
        asset, provenance = _candidate(observed)
        # Only the exact two expected tail records can be excluded from the old references.
        if (project.model_assets[-1:] != (asset,) or project.modelica_build_provenance[-1:] != (provenance,)
                or observed.inspection.model_asset != asset or observed.inspection.provenance != provenance
                or _package_fingerprint(observed, _pair_fields(asset, provenance)) != evidence.package_fingerprint):
            raise _conflict(evidence.build_id)
        original = replace(project, model_assets=project.model_assets[:-1],
                           modelica_build_provenance=project.modelica_build_provenance[:-1])
        if _references_fingerprint(observed, original) != evidence.references_fingerprint:
            raise _conflict(evidence.build_id)
        return ModelicaAdoptionResult(outcome, project, revision.document_sha256,
                                      observed.inspection, review.preview.issues)
