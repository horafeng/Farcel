"""Internal contracts for explicitly recording a verified local package."""

from __future__ import annotations

from dataclasses import dataclass
from enum import Enum
from pathlib import Path
import re

from farcel.contracts.errors import EngineError, ErrorCode
from farcel.contracts.modelica_inspection import ManifestStatus, ModelicaBuildInspection, ModelicaBuildStatus
from farcel.contracts.modelica_provenance import ModelicaBuildProvenance
from farcel.contracts.models import ValidationIssue
from farcel.contracts.project import ModelAsset, SimulationProject
from farcel.contracts.project_paths import is_lowercase_sha256


class ModelicaAdoptionEligibility(str, Enum):
    ELIGIBLE = "eligible"
    ALREADY_REGISTERED = "already_registered"
    INELIGIBLE = "ineligible"


class ModelicaAdoptionOutcome(str, Enum):
    ADOPTED = "adopted"
    ALREADY_REGISTERED = "already_registered"


def _require(valid: bool, field: str, build_id: str = "") -> None:
    if not valid:
        message = "采纳请求或证据字段无效。"
        code = "ADOPTION_CONFIRMATION_REQUIRED" if field == "confirmed" else "INVALID_ADOPTION_FIELD"
        raise EngineError(ErrorCode.CONFIG_ERROR, message, {
            "stage": "request", "field": field, "build_id": build_id, "write_state": "NOT_WRITTEN",
            "issues": ({"field": field, "code": code, "message": message},),
        })


def _check_issues(issues: tuple[ValidationIssue, ...]) -> None:
    _require(isinstance(issues, tuple) and all(isinstance(i, ValidationIssue) for i in issues), "issues")


@dataclass(frozen=True, slots=True)
class ModelicaAdoptionEvidence:
    project_id: str
    build_id: str
    document_sha256: str
    manifest_sha256: str
    package_fingerprint: str
    references_fingerprint: str
    review_fingerprint: str
    expected_project_sha256: str

    def __post_init__(self) -> None:
        _require(type(self.build_id) is str and re.fullmatch(r"[0-9a-f]{32}", self.build_id) is not None, "build_id")
        _require(type(self.project_id) is str and bool(self.project_id.strip()), "project_id", self.build_id)
        for field in ("document_sha256", "manifest_sha256", "package_fingerprint",
                      "references_fingerprint", "review_fingerprint", "expected_project_sha256"):
            value = getattr(self, field)
            _require(type(value) is str and is_lowercase_sha256(value), field, self.build_id)


@dataclass(frozen=True, slots=True)
class ModelicaAdoptionPreview:
    inspection: ModelicaBuildInspection
    project_id: str
    project_name: str
    manifest_status: ManifestStatus
    eligibility: ModelicaAdoptionEligibility
    candidate_asset: ModelAsset | None = None
    candidate_provenance: ModelicaBuildProvenance | None = None
    evidence: ModelicaAdoptionEvidence | None = None
    issues: tuple[ValidationIssue, ...] = ()

    def __post_init__(self) -> None:
        _require(isinstance(self.inspection, ModelicaBuildInspection), "inspection")
        _require(isinstance(self.project_id, str) and isinstance(self.project_name, str), "project")
        _require(isinstance(self.manifest_status, ManifestStatus), "manifest_status")
        _require(isinstance(self.eligibility, ModelicaAdoptionEligibility), "eligibility")
        _check_issues(self.issues)
        if self.eligibility is ModelicaAdoptionEligibility.ELIGIBLE:
            _require(self.manifest_status is ManifestStatus.CONSISTENT
                     and self.inspection.status is ModelicaBuildStatus.PUBLISHED_UNREGISTERED, "eligibility")
            _require(isinstance(self.candidate_asset, ModelAsset)
                     and isinstance(self.candidate_provenance, ModelicaBuildProvenance)
                     and self.candidate_asset.asset_id == self.candidate_provenance.fmu_asset_id, "candidate")
            _require(isinstance(self.evidence, ModelicaAdoptionEvidence)
                     and self.evidence.project_id == self.project_id
                     and self.evidence.build_id == self.inspection.build_id == self.candidate_provenance.build_id,
                     "evidence")
        else:
            _require(self.candidate_asset is self.candidate_provenance is self.evidence is None, "candidate")
            if self.eligibility is ModelicaAdoptionEligibility.ALREADY_REGISTERED:
                _require(self.inspection.status is ModelicaBuildStatus.REGISTERED
                         and self.manifest_status is ManifestStatus.CONSISTENT, "eligibility")


@dataclass(frozen=True, slots=True)
class ModelicaAdoptionRequest:
    project_root: str | Path
    evidence: ModelicaAdoptionEvidence
    confirmed: bool

    def __post_init__(self) -> None:
        _require(type(self.evidence) is ModelicaAdoptionEvidence, "evidence")
        _require(type(self.confirmed) is bool, "confirmed", self.evidence.build_id)
        _require(isinstance(self.project_root, (str, Path)) and bool(str(self.project_root).strip())
                 and "\x00" not in str(self.project_root), "project_root", self.evidence.build_id)


@dataclass(frozen=True, slots=True)
class ModelicaAdoptionResult:
    outcome: ModelicaAdoptionOutcome
    project: SimulationProject
    document_sha256: str
    inspection: ModelicaBuildInspection
    issues: tuple[ValidationIssue, ...] = ()

    def __post_init__(self) -> None:
        _require(isinstance(self.outcome, ModelicaAdoptionOutcome), "outcome")
        _require(isinstance(self.project, SimulationProject), "project")
        _require(is_lowercase_sha256(self.document_sha256), "document_sha256")
        _require(isinstance(self.inspection, ModelicaBuildInspection)
                 and self.inspection.status is ModelicaBuildStatus.REGISTERED, "inspection")
        _check_issues(self.issues)
