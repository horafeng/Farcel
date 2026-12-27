"""Shared local file and path checks for Project adapters."""

from __future__ import annotations

import hashlib
import os
from pathlib import Path
import stat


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


def _check_directory_name(path: Path) -> None:
    """Reject aliases on case-insensitive volumes without scanning sibling builds."""
    _safe_stat(path, True)
    if os.name == "nt" and path.resolve(strict=True).name != path.name:
        raise ValueError("构建目录名称不符合固定布局")


def _read(path: Path, *, marker: bool = False) -> str:
    _check_root(path.parent)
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


def _check_parts(parts: tuple[str, ...]) -> None:
    if ".." in parts:
        raise ValueError("路径不能包含上级目录")
    if os.name == "nt":
        is_reserved = getattr(os.path, "isreserved", None)
        for part in parts:
            reserved = is_reserved(part) if is_reserved else Path(part).is_reserved()
            if ":" in part or part.endswith((" ", ".")) or reserved:
                raise ValueError("路径含有不安全的 Windows 文件名")


def _check_root(root: Path) -> os.stat_result:
    if not root.is_absolute() or root.drive.startswith("\\\\"):
        raise ValueError("需要本地绝对路径")
    _check_parts(root.parts[1:])
    for parent in reversed(root.parents):
        _safe_stat(parent, True)
    return _safe_stat(root, True)
