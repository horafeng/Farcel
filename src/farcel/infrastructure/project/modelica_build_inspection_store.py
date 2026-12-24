"""Conservative, read-only inspection of a single build directory."""

from __future__ import annotations

from dataclasses import replace
import hashlib
import os
from pathlib import Path
import re

from farcel.contracts.errors import EngineError, ErrorCode
from farcel.contracts.modelica_inspection import ManifestStatus, ModelicaBuildFiles, ModelicaBuildStatus
from farcel.contracts.models import ValidationIssue
from farcel.contracts.project_paths import project_relative_path_issue
from farcel.infrastructure.project.modelica_manifest import (
    MAX_MANIFEST_BYTES, _read_manifest_bytes, decode_manifest,
)
from farcel.infrastructure.project.project_filesystem import (
    _check_directory_name, _check_parts, _check_root, _identity, _read, _safe_stat, _same_open_file,
)


_ID = re.compile(r"[0-9a-f]{32}")


def _check_id(build_id: str) -> None:
    if not isinstance(build_id, str) or _ID.fullmatch(build_id) is None:
        raise EngineError(ErrorCode.CONFIG_ERROR, "build_id 必须是 32 位小写十六进制。", {"field": "build_id"})


def _reference_identity(root: Path, relative: str) -> tuple[int, ...] | None:
    if project_relative_path_issue(relative) is not None:
        raise ValueError("无效的项目相对路径")
    parts = tuple(relative.split("/"))
    _check_parts(parts)
    path = root
    try:
        for part in parts[:-1]:
            path = path / part
            _safe_stat(path, True)
        info = _safe_stat(path / parts[-1], False)
    except FileNotFoundError:
        return None
    if not info.st_ino:
        raise ValueError("文件系统未提供文件标识")
    return (*_identity(info), info.st_nlink)


class LocalModelicaBuildInspectionStore:
    def project_root(self, path: Path, build_id: str) -> Path:
        _check_id(build_id)
        try:
            if not path.is_absolute():
                if path.anchor:
                    raise ValueError("不支持依赖当前盘符或盘符工作目录的路径")
                _check_parts(path.parts)
                path = Path.cwd() / path
            _check_root(path)
            return path
        except (OSError, ValueError) as exc:
            raise EngineError(ErrorCode.PROJECT_IO_ERROR, "无法安全访问 Project 目录。", {"diagnostic": str(exc)}) from None

    def document_identity(self, project_root: Path) -> tuple[int, ...]:
        try:
            root = _check_root(project_root)
            document = _safe_stat(project_root / "project.json", False)
            if document.st_nlink != 1 or not document.st_ino:
                raise ValueError("无法确认 project.json 的唯一文件身份")
            return (root.st_dev, root.st_ino, *_identity(document))
        except (OSError, ValueError) as exc:
            raise EngineError(ErrorCode.PROJECT_IO_ERROR, "无法安全访问 project.json。", {"diagnostic": str(exc)}) from None

    def reference_identities(
        self, project_root: Path, paths: tuple[str, ...]
    ) -> tuple[tuple[int, ...] | None, ...] | None:
        try:
            _check_root(project_root)
            return tuple(_reference_identity(project_root, path) for path in paths)
        except (OSError, ValueError):
            return None

    def inspect(self, project_root: Path, build_id: str) -> ModelicaBuildFiles:
        _check_id(build_id)
        root = project_root
        try:
            _check_root(root)
        except (OSError, ValueError) as exc:
            raise EngineError(ErrorCode.PROJECT_IO_ERROR, "无法安全访问 Project 目录。", {"diagnostic": str(exc)}) from None

        def locate(parent_name: str) -> Path | None:
            parent = root / parent_name
            try:
                _check_directory_name(parent)
            except FileNotFoundError:
                return None
            package = parent / ("build-" + build_id)
            try:
                _check_directory_name(package)
            except FileNotFoundError:
                return None
            return package

        try:
            published = locate("modelica-builds")
            staging = locate(".farcel-modelica-staging")
            if published is not None and staging is not None:
                return ModelicaBuildFiles(ModelicaBuildStatus.CONFLICTED, issues=(ValidationIssue("build_id", "DUPLICATE_PACKAGE", "暂存和正式目录同时存在。"),))
            if staging is not None:
                stage_identity = _identity(_safe_stat(staging, True))
                marker_identity = _identity(_safe_stat(staging / ".farcel-modelica-staging", False))
                if _read(staging / ".farcel-modelica-staging", marker=True) != build_id:
                    return ModelicaBuildFiles(ModelicaBuildStatus.UNKNOWN, issues=(ValidationIssue("marker", "MARKER_MISMATCH", "暂存目录归属标记不匹配。"),))
                if stage_identity != _identity(_safe_stat(staging, True)) or marker_identity != _identity(_safe_stat(staging / ".farcel-modelica-staging", False)):
                    raise ValueError("暂存目录在检查期间发生变化")
                return ModelicaBuildFiles(ModelicaBuildStatus.STAGING, issues=(ValidationIssue("build_id", "BUILD_IN_PROGRESS_OR_ABANDONED", "暂存目录可能仍在使用，未检查其完整性。"),), identity=(stage_identity, marker_identity))
            if published is None:
                return ModelicaBuildFiles(ModelicaBuildStatus.NOT_FOUND, False, False)
            return _observe_package(root, published, build_id)
        except FileNotFoundError:
            return ModelicaBuildFiles(ModelicaBuildStatus.CORRUPTED, issues=(
                ValidationIssue("package", "MISSING_ENTRY", "构建包缺少必要文件或目录。"),))
        except (OSError, ValueError, RuntimeError):
            return _unsafe()


def _unsafe() -> ModelicaBuildFiles:
    return ModelicaBuildFiles(
        ModelicaBuildStatus.UNKNOWN, manifest_status=ManifestStatus.UNSAFE,
        issues=(ValidationIssue("package", "UNSAFE_OR_UNREADABLE", "无法确认构建包布局、文件身份或读取安全性。"),),
    )


def _entries(package: Path) -> tuple[set[str], ...]:
    names = []
    for directory in (package, package / "source", package / "model"):
        _safe_stat(directory, True)
        names.append({entry.name for entry in directory.iterdir()})
    return tuple(names)


def _file_stats(paths: tuple[Path, ...], with_manifest: bool) -> tuple[os.stat_result, ...]:
    stats = tuple(_safe_stat(path, False) for path in paths)
    if with_manifest:
        if any(not info.st_ino or info.st_nlink != 1 for info in stats):
            raise ValueError("构建文件身份或链接数不安全")
        if len({(info.st_dev, info.st_ino) for info in stats}) != len(stats):
            raise ValueError("构建文件身份重复")
    return stats


def _observe_package(root: Path, package: Path, build_id: str) -> ModelicaBuildFiles:
    directories = (root, package.parent, package, package / "source", package / "model")
    before = tuple(_identity(_safe_stat(path, True)) for path in directories)
    entries = _entries(package)
    top, sources, models = entries
    required = {".farcel-modelica-staging", "source", "model"}
    if top - required - {"manifest.json"} or sources - {"model.mo"} or models - {"model.fmu"}:
        return _unsafe()
    marker = package / ".farcel-modelica-staging"
    source, fmu = package / "source/model.mo", package / "model/model.fmu"
    presence = "model.mo" in sources, "model.fmu" in models
    if not required <= top or not all(presence):
        return ModelicaBuildFiles(ModelicaBuildStatus.CORRUPTED, *presence, issues=(
            ValidationIssue("package", "MISSING_ENTRY", "构建包缺少标记、源文件或 FMU。"),))

    has_manifest = "manifest.json" in top
    manifest_path = package / "manifest.json"
    paths = (marker, source, fmu) + ((manifest_path,) if has_manifest else ())
    try:
        stats = _file_stats(paths, has_manifest)
        if has_manifest and not all(item[1] for item in before):
            return _unsafe()
        if _read(marker, marker=True) != build_id:
            return ModelicaBuildFiles(ModelicaBuildStatus.UNKNOWN, issues=(
                ValidationIssue("marker", "MARKER_MISMATCH", "归属标记不匹配。"),))
        raw = None
        if has_manifest and stats[-1].st_size <= MAX_MANIFEST_BYTES:
            raw = _read_manifest_bytes(manifest_path, stats[-1])
        _check_root(package)
        source_hash, fmu_hash = _read(source), _read(fmu)
        _check_root(root)
        _check_directory_name(package.parent)
        _check_directory_name(package)
        after = tuple(_identity(_safe_stat(path, True)) for path in directories)
        if before != after or entries != _entries(package):
            return _unsafe()
        identities = tuple(_identity(info) for info in stats)
        if identities != tuple(_identity(info) for info in _file_stats(paths, has_manifest)):
            return _unsafe()
    except FileNotFoundError:
        # An enumerated entry disappeared. Never retry as a legacy layout.
        return _unsafe()

    result = ModelicaBuildFiles(
        ModelicaBuildStatus.PUBLISHED_UNREGISTERED, True, True, source_hash, fmu_hash,
        identity=after + identities,
    )
    if not has_manifest:
        return replace(result, manifest_status=ManifestStatus.ABSENT)
    result = replace(result, manifest_identity=(*identities[-1], stats[-1].st_nlink))
    if raw is None:
        return _unsupported(result, "构建清单超过 64 KiB。")
    result = replace(result, manifest_sha256=hashlib.sha256(raw).hexdigest())
    try:
        manifest = decode_manifest(raw)
    except EngineError as exc:
        if exc.details.get("reason") in ("size_limit", "unsupported_version"):
            return _unsupported(result, exc.message)
        issue = ValidationIssue(exc.details.get("field", "manifest"), "MANIFEST_INVALID", exc.message)
        return replace(result, state=ModelicaBuildStatus.CORRUPTED,
                       manifest_status=ManifestStatus.INVALID, issues=(issue,))

    issues = []
    if manifest.build_id != build_id:
        issues.append(ValidationIssue("manifest.build_id", "MANIFEST_BUILD_ID_MISMATCH", "清单与构建目录 ID 不符。"))
    for field, actual, expected in (
        ("source", source_hash, manifest.source.sha256), ("fmu", fmu_hash, manifest.fmu.sha256),
    ):
        if actual != expected:
            issues.append(ValidationIssue(f"manifest.{field}.sha256", "MANIFEST_HASH_MISMATCH",
                                          "清单散列与当前文件不符。"))
    return replace(
        result, manifest=manifest, issues=tuple(issues),
        state=ModelicaBuildStatus.CORRUPTED if issues else result.state,
        manifest_status=ManifestStatus.INVALID if issues else ManifestStatus.CONSISTENT,
    )


def _unsupported(result: ModelicaBuildFiles, message: str) -> ModelicaBuildFiles:
    return replace(result, state=ModelicaBuildStatus.UNKNOWN, manifest_status=ManifestStatus.UNSUPPORTED,
                   issues=(ValidationIssue("manifest", "MANIFEST_UNSUPPORTED", message),))
