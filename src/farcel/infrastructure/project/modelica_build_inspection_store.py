"""Conservative, read-only inspection of a single build directory."""

from __future__ import annotations

import hashlib
import os
from pathlib import Path
import re
import stat

from farcel.contracts.errors import EngineError, ErrorCode
from farcel.contracts.modelica_inspection import ModelicaBuildFiles, ModelicaBuildStatus
from farcel.contracts.models import ValidationIssue


_ID = re.compile(r"[0-9a-f]{32}")
_REPARSE = 0x400


def _identity(info: os.stat_result) -> tuple[int, ...]:
    return (info.st_dev, info.st_ino, info.st_mode, info.st_size,
            info.st_mtime_ns, info.st_ctime_ns, getattr(info, "st_file_attributes", 0))


def _same_open_file(left: os.stat_result, right: os.stat_result) -> bool:
    # On Windows fstat() and lstat() can report different ctime semantics.
    return (left.st_dev, left.st_ino, left.st_mode, left.st_size, left.st_mtime_ns) == (
        right.st_dev, right.st_ino, right.st_mode, right.st_size, right.st_mtime_ns
    )


def _safe_stat(path: Path, directory: bool) -> os.stat_result:
    info = path.lstat()
    if stat.S_ISLNK(info.st_mode) or getattr(info, "st_file_attributes", 0) & _REPARSE:
        raise ValueError("路径包含链接或 Windows 重解析点")
    if not (stat.S_ISDIR(info.st_mode) if directory else stat.S_ISREG(info.st_mode)):
        raise ValueError("路径类型不符合要求")
    return info


def _read(path: Path, *, marker: bool = False) -> str:
    before = _safe_stat(path, False)
    digest = hashlib.sha256()
    with path.open("rb") as stream:
        opened = os.fstat(stream.fileno())
        if not _same_open_file(opened, before):
            raise ValueError("文件在检查期间发生变化")
        if marker:
            contents = stream.read(129)
        else:
            while True:
                chunk = stream.read(1024 * 1024)
                if not chunk:
                    break
                digest.update(chunk)
        if not _same_open_file(os.fstat(stream.fileno()), before):
            raise ValueError("文件在读取期间发生变化")
    if _identity(_safe_stat(path, False)) != _identity(before):
        raise ValueError("文件在检查期间发生变化")
    return contents.decode("utf-8") if marker else digest.hexdigest()


class LocalModelicaBuildInspectionStore:
    def inspect(self, project_root: Path, build_id: str) -> ModelicaBuildFiles:
        if not isinstance(build_id, str) or _ID.fullmatch(build_id) is None:
            raise EngineError(ErrorCode.CONFIG_ERROR, "build_id 必须是 32 位小写十六进制。", {"field": "build_id"})
        try:
            root = Path(os.path.abspath(project_root))
            # Check every existing root component without resolving links first.
            chain = list(root.parents)[::-1] + [root]
            for component in chain:
                _safe_stat(component, True)
        except (OSError, ValueError, TypeError) as exc:
            raise EngineError(ErrorCode.PROJECT_IO_ERROR, "无法安全访问 Project 目录。", {"diagnostic": str(exc)}) from None

        def locate(parent_name: str) -> Path | None:
            parent = root / parent_name
            try:
                _safe_stat(parent, True)
            except FileNotFoundError:
                return None
            package = parent / ("build-" + build_id)
            try:
                _safe_stat(package, True)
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
            paths = (root, root / "modelica-builds", published, published / "source", published / "model")
            before = tuple(_identity(_safe_stat(path, True)) for path in paths)
            marker = published / ".farcel-modelica-staging"
            source = published / "source" / "model.mo"
            fmu = published / "model" / "model.fmu"
            if _read(marker, marker=True) != build_id:
                return ModelicaBuildFiles(ModelicaBuildStatus.UNKNOWN, issues=(ValidationIssue("marker", "MARKER_MISMATCH", "归属标记不匹配。"),))
            presence = []
            for path in (source, fmu):
                try:
                    _safe_stat(path, False)
                    presence.append(True)
                except FileNotFoundError:
                    presence.append(False)
            if not all(presence):
                return ModelicaBuildFiles(ModelicaBuildStatus.CORRUPTED, *presence,
                    issues=(ValidationIssue("package", "MISSING_ENTRY", "构建包缺少源文件或 FMU。"),))
            file_before = tuple(_identity(_safe_stat(p, False)) for p in (marker, source, fmu))
            if ({p.name for p in published.iterdir()} != {".farcel-modelica-staging", "source", "model"}
                or {p.name for p in source.parent.iterdir()} != {"model.mo"}
                or {p.name for p in fmu.parent.iterdir()} != {"model.fmu"}):
                raise ValueError("构建包目录不符合固定布局")
            source_hash, fmu_hash = _read(source), _read(fmu)
            after = tuple(_identity(_safe_stat(path, True)) for path in paths)
            if before != after:
                raise ValueError("目录在检查期间发生变化")
            file_after = tuple(_identity(_safe_stat(p, False)) for p in (marker, source, fmu))
            if file_before != file_after:
                raise ValueError("文件在检查期间发生变化")
            identity = after + file_after
            return ModelicaBuildFiles(ModelicaBuildStatus.PUBLISHED_UNREGISTERED, True, True, source_hash, fmu_hash, identity=identity)
        except FileNotFoundError:
            return ModelicaBuildFiles(ModelicaBuildStatus.CORRUPTED, issues=(ValidationIssue("package", "MISSING_ENTRY", "构建包缺少必要文件或目录。"),))
        except (OSError, ValueError, UnicodeError) as exc:
            return ModelicaBuildFiles(ModelicaBuildStatus.UNKNOWN, issues=(ValidationIssue("package", "UNSAFE_OR_UNREADABLE", f"无法确认构建包安全性：{exc}"),))
