"""Read-only Modelica package inspection contracts."""

from dataclasses import dataclass
from enum import Enum

from farcel.contracts.modelica_manifest import ModelicaBuildManifest
from farcel.contracts.modelica_provenance import ModelicaBuildProvenance
from farcel.contracts.models import ModelMetadata, ValidationIssue
from farcel.contracts.project import ModelAsset


class ModelicaBuildStatus(str, Enum):
    NOT_FOUND = "not_found"
    STAGING = "staging"
    PUBLISHED_UNREGISTERED = "published_unregistered"
    REGISTERED = "registered"
    CORRUPTED = "corrupted"
    CONFLICTED = "conflicted"
    UNKNOWN = "unknown"


class HistoricalHashStatus(str, Enum):
    MATCH = "match"
    MISMATCH = "mismatch"
    NOT_VERIFIABLE = "not_verifiable"
    NOT_CHECKED = "not_checked"


class ManifestStatus(str, Enum):
    """Internal file observation. Consistency does not authenticate the origin."""

    NOT_CHECKED = "not_checked"
    ABSENT = "absent"
    INVALID = "invalid"
    UNSUPPORTED = "unsupported"
    UNSAFE = "unsafe"
    CONSISTENT = "consistent"


@dataclass(frozen=True, slots=True)
class ModelicaBuildFiles:
    """Filesystem observation, never an authorization to modify the package."""

    state: ModelicaBuildStatus
    source_exists: bool | None = None
    fmu_exists: bool | None = None
    source_sha256: str | None = None
    fmu_sha256: str | None = None
    issues: tuple[ValidationIssue, ...] = ()
    identity: tuple[tuple[int, ...], ...] = ()
    manifest_status: ManifestStatus = ManifestStatus.NOT_CHECKED
    manifest: ModelicaBuildManifest | None = None
    manifest_sha256: str | None = None
    manifest_identity: tuple[int, ...] = ()


@dataclass(frozen=True, slots=True)
class ModelicaBuildInspection:
    build_id: str
    status: ModelicaBuildStatus
    project_schema_version: str
    package_relative_path: str
    source_exists: bool | None
    fmu_exists: bool | None
    source_sha256: str | None
    fmu_sha256: str | None
    historical_source_sha256: str | None
    historical_fmu_sha256: str | None
    source_hash_status: HistoricalHashStatus
    fmu_hash_status: HistoricalHashStatus
    model_asset: ModelAsset | None
    provenance: ModelicaBuildProvenance | None
    metadata: ModelMetadata | None
    fmi2_cs: bool | None
    current_platform_cs_executable: bool | None
    issues: tuple[ValidationIssue, ...] = ()
