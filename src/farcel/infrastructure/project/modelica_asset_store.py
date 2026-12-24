"""Filesystem implementation of unpublished Modelica build-package staging."""

from __future__ import annotations

from dataclasses import dataclass
import hashlib
import os
from pathlib import Path
import re
import shutil

from farcel.contracts.errors import EngineError, ErrorCode
from farcel.contracts.modelica_manifest import ModelicaBuildManifest
from farcel.contracts.modelica_provenance import (
    ModelicaSourceSnapshot,
    ModelicaStagingWorkspace,
)
from farcel.contracts.project_paths import is_lowercase_sha256
from farcel.infrastructure.project.modelica_build_inspection_store import (
    _check_parts, _check_root, _identity, _read, _safe_stat,
)
from farcel.infrastructure.project.modelica_manifest import (
    _manifest_stat, encode_manifest, verify_staged_manifest, write_verified_manifest,
)


_HASH_CHUNK_SIZE = 1024 * 1024
_BUILD_ID_PATTERN = re.compile(r"[0-9a-f]{32}")
_STAGING_DIRECTORY = ".farcel-modelica-staging"
_BUILD_DIRECTORY = "modelica-builds"
_MARKER_NAME = ".farcel-modelica-staging"
_SOURCE_RELATIVE_NAME = "source/model.mo"
_FMU_RELATIVE_NAME = "model/model.fmu"


@dataclass(frozen=True, slots=True)
class _LocalWorkspace(ModelicaStagingWorkspace):
    """Keep original spelling and creation identities local to the filesystem adapter."""

    original_root: Path
    identities: tuple[tuple[int, ...], ...]
    output_id: tuple[int, int]


class LocalModelicaAssetStore:
    """Create, verify and publish one self-contained local Modelica build.

    The final directory is renamed from a store-owned sibling workspace after
    both source and FMU hashes have been checked.  No Project DTO or JSON file
    is read or written here.
    """

    def prepare_source_snapshot(
        self,
        project_root: Path,
        source_path: Path,
        build_id: str,
    ) -> ModelicaStagingWorkspace:
        try:
            original = Path(project_root)
            if not original.anchor:
                original = Path.cwd() / original
        except (OSError, TypeError, ValueError):
            raise _staging_error("无法确定项目根目录。", "project_root") from None
        root = _resolve_project_root(original)
        _require_build_id(build_id)
        source = _validate_source_file(source_path)
        staging_root = _controlled_directory(root, _STAGING_DIRECTORY)
        workspace = staging_root / _build_directory_name(build_id)
        try:
            workspace.mkdir()
        except FileExistsError:
            raise _conflict("暂存目录已存在，拒绝覆盖。", build_id) from None
        except OSError:
            raise _staging_error("无法创建 Modelica 暂存目录。", "workspace_create") from None

        try:
            _write_marker(workspace, build_id)
            snapshot_path = workspace / _SOURCE_RELATIVE_NAME
            snapshot_path.parent.mkdir()
            source_hash = _copy_consistent_source(source, snapshot_path)
            compiler_output = workspace / "compiler-output"
            compiler_output.mkdir()
            source_snapshot = ModelicaSourceSnapshot(
                _project_relative(build_id, _SOURCE_RELATIVE_NAME),
                source_hash,
            )
            return _LocalWorkspace(
                build_id=build_id,
                project_root=root,
                workspace_path=workspace,
                source_path=snapshot_path,
                compiler_output_directory=compiler_output,
                source_snapshot=source_snapshot,
                fmu_relative_path=_project_relative(build_id, _FMU_RELATIVE_NAME),
                original_root=original,
                identities=_workspace_identities(root, workspace),
                output_id=_directory_id(compiler_output),
            )
        except (OSError, ValueError):
            # Identity uncertain: never recursively clean a replacement directory.
            raise EngineError(
                ErrorCode.MODELICA_STAGING_ERROR, "无法确认暂存工作区身份。",
                {"stage": "workspace_create", "build_id": build_id},
            ) from None
        except Exception:
            _discard_owned_directory(root, workspace, build_id)
            raise

    def verify_source_snapshot(self, workspace: ModelicaStagingWorkspace) -> None:
        _verify_workspace(workspace)
        try:
            actual = _sha256(workspace.source_path)
        except OSError:
            raise _staging_error("无法读取已暂存的 Modelica 源快照。", "snapshot_verify") from None
        if actual != workspace.source_snapshot.sha256:
            raise _staging_error("Modelica 源快照 SHA-256 校验失败。", "snapshot_verify")

    def publish_verified_build(
        self,
        workspace: ModelicaStagingWorkspace,
        fmu_path: Path,
        fmu_sha256: str,
        *,
        manifest: ModelicaBuildManifest | None = None,
    ) -> Path:
        if manifest is not None:
            return _publish_manifest_build(workspace, fmu_path, fmu_sha256, manifest)
        _verify_workspace(workspace)
        self.verify_source_snapshot(workspace)
        if not is_lowercase_sha256(fmu_sha256):
            raise _staging_error("FMU SHA-256 格式无效。", "fmu_verify")
        fmu = _validate_workspace_fmu(workspace, fmu_path)
        try:
            if _sha256(fmu) != fmu_sha256:
                raise _staging_error("FMU SHA-256 校验失败。", "fmu_verify")
            packaged_fmu = workspace.workspace_path / _FMU_RELATIVE_NAME
            packaged_fmu.parent.mkdir()
            _copy_file_exclusive(fmu, packaged_fmu)
            if _sha256(packaged_fmu) != fmu_sha256:
                raise _staging_error("已暂存 FMU SHA-256 校验失败。", "fmu_publish")
            self.verify_source_snapshot(workspace)
            _remove_compiler_output(workspace)
            _verify_publishable_build_layout(workspace)
            final_parent = _controlled_directory(workspace.project_root, _BUILD_DIRECTORY)
            final_directory = final_parent / _build_directory_name(workspace.build_id)
            if final_directory.exists() or final_directory.is_symlink():
                raise _conflict("正式构建目录已存在，拒绝覆盖。", workspace.build_id)
            try:
                os.rename(workspace.workspace_path, final_directory)
            except FileExistsError:
                raise _conflict("正式构建目录已存在，拒绝覆盖。", workspace.build_id) from None
            except OSError:
                raise _staging_error("无法发布已验证的 Modelica 构建目录。", "publish") from None
            return final_directory / _FMU_RELATIVE_NAME
        except EngineError:
            raise
        except OSError:
            raise _staging_error("无法暂存已验证的 FMU。", "fmu_publish") from None

    def discard_workspace(self, workspace: ModelicaStagingWorkspace) -> None:
        _discard_owned_directory(
            workspace.project_root,
            workspace.workspace_path,
            workspace.build_id,
        )

    def discard_published_build(self, project_root: Path, build_id: str) -> None:
        root = _resolve_project_root(project_root)
        _require_build_id(build_id)
        _discard_owned_directory(
            root,
            root / _BUILD_DIRECTORY / _build_directory_name(build_id),
            build_id,
        )


def _directory_id(path: Path) -> tuple[int, int]:
    info = _safe_stat(path, True)
    return info.st_dev, info.st_ino


def _workspace_identities(root: Path, directory: Path) -> tuple[tuple[int, ...], ...]:
    # Directory times change while the compiler and publisher add entries.
    return (
        _directory_id(root), _directory_id(directory.parent), _directory_id(directory),
        _directory_id(directory / "source"),
        _identity(_safe_stat(directory / _MARKER_NAME, False)),
        _identity(_safe_stat(directory / _SOURCE_RELATIVE_NAME, False)),
    )


def _check_manifest_workspace(workspace: _LocalWorkspace) -> None:
    root = workspace.project_root
    directory = root / _STAGING_DIRECTORY / _build_directory_name(workspace.build_id)
    _check_root(workspace.original_root)
    _check_root(root)
    if (workspace.original_root != root
            or str(workspace.workspace_path) != str(directory)
            or str(workspace.source_path) != str(directory / _SOURCE_RELATIVE_NAME)
            or str(workspace.compiler_output_directory) != str(directory / "compiler-output")
            or any(not identity[1] for identity in workspace.identities)
            or _workspace_identities(root, directory) != workspace.identities):
        raise ValueError("暂存工作区身份不匹配")
    marker = directory / _MARKER_NAME
    if (_safe_stat(marker, False).st_nlink != 1
            or _safe_stat(workspace.source_path, False).st_nlink != 1
            or _read(marker, marker=True) != workspace.build_id):
        raise ValueError("暂存工作区文件身份不匹配")


def _output_identity(workspace: _LocalWorkspace, fmu: Path) -> tuple[int, ...]:
    output = workspace.compiler_output_directory
    if not isinstance(fmu, Path) or str(fmu.parent) != str(output) or fmu.suffix.lower() != ".fmu":
        raise ValueError("需要当前编译输出目录内的 FMU")
    _check_parts((fmu.name,))
    if (not workspace.output_id[1]
            or _directory_id(output) != workspace.output_id
            or [entry.name for entry in output.iterdir()] != [fmu.name]):
        raise ValueError("无法确认编译输出目录的归属")
    info = _safe_stat(fmu, False)
    if not info.st_ino or info.st_nlink != 1:
        raise ValueError("无法确认编译输出文件的身份")
    return _identity(info)


def _packaged_identity(fmu: Path) -> tuple[tuple[int, ...], ...]:
    parent = _directory_id(fmu.parent)
    info = _safe_stat(fmu, False)
    if not parent[1] or not info.st_ino or info.st_nlink != 1:
        raise ValueError("无法确认打包文件的身份")
    return parent, _identity(info)


def _require_matching(value: object, expected: object, field: str) -> None:
    if value != expected:
        raise EngineError(
            ErrorCode.MODELICA_STAGING_ERROR, "构建清单与暂存内容不一致。",
            {"field": f"manifest.{field}"},
        )


def _publish_manifest_build(
    workspace: ModelicaStagingWorkspace, fmu: Path, digest: str, manifest: ModelicaBuildManifest,
) -> Path:
    """Explicit v1 publication. Never fall back or remove an uncertain workspace."""
    stage = "manifest_validation"
    try:
        _require_build_id(workspace.build_id)
        if not isinstance(workspace, _LocalWorkspace):
            raise ValueError("工作区没有创建时的身份信息")
        expected_bytes = encode_manifest(manifest)
        _require_matching(manifest.build_id, workspace.build_id, "build_id")
        _require_matching(manifest.source.relative_path, workspace.source_snapshot.relative_path, "source.relative_path")
        _require_matching(manifest.fmu.relative_path, workspace.fmu_relative_path, "fmu.relative_path")
        _require_matching(manifest.source.sha256, workspace.source_snapshot.sha256, "source.sha256")
        _require_matching(manifest.fmu.sha256, digest, "fmu.sha256")

        stage = "workspace_verify"
        _check_manifest_workspace(workspace)
        directory = workspace.workspace_path
        entries = {p.name for p in directory.iterdir()}
        if "manifest.json" in entries:
            raise EngineError(
                ErrorCode.MODELICA_STAGING_ERROR, "暂存工作区已有清单，拒绝覆盖。",
                {"stage": "manifest_create", "field": "manifest"},
            )
        if (entries != {_MARKER_NAME, "source", "compiler-output"}
                or {p.name for p in workspace.source_path.parent.iterdir()} != {"model.mo"}):
            raise ValueError("工作区已有其他内容")
        _require_matching(_read(workspace.source_path), manifest.source.sha256, "source.sha256")
        stage = "fmu_verify"
        original = _output_identity(workspace, fmu)
        _require_matching(_read(fmu), digest, "fmu.sha256")
        stage = "fmu_publish"
        packaged = directory / _FMU_RELATIVE_NAME
        _check_manifest_workspace(workspace)
        packaged.parent.mkdir()
        model_id = _directory_id(packaged.parent)
        _copy_file_exclusive(fmu, packaged)
        _check_manifest_workspace(workspace)
        packaged_id = _packaged_identity(packaged)
        if packaged_id[0] != model_id:
            raise ValueError("打包目录已变化")
        _require_matching(_read(packaged), digest, "fmu.sha256")
        _require_matching(_read(workspace.source_path), manifest.source.sha256, "source.sha256")

        stage = "compiler_output_cleanup"
        _check_manifest_workspace(workspace)
        if packaged_id != _packaged_identity(packaged) or original != _output_identity(workspace, fmu):
            raise ValueError("编译输出已变化")
        # Only the verified compiler output is disposable. Never recurse over unknown entries.
        fmu.unlink()
        workspace.compiler_output_directory.rmdir()

        stage = "manifest_create"
        _check_manifest_workspace(workspace)
        manifest_id = write_verified_manifest(directory, manifest)
        stage = "manifest_verify"
        _check_manifest_workspace(workspace)
        _require_matching(_read(workspace.source_path), manifest.source.sha256, "source.sha256")
        if _packaged_identity(packaged) != packaged_id:
            raise ValueError("已暂存 FMU 身份变化")
        _require_matching(_read(packaged), digest, "fmu.sha256")

        stage = "publish_layout"
        _verify_publishable_build_layout(workspace, with_manifest=True)
        parent = workspace.project_root / _BUILD_DIRECTORY
        parent.mkdir(exist_ok=True)
        parent_id = _directory_id(parent)
        if not parent_id[1]:
            raise ValueError("无法确认发布目录身份")
        target = parent / directory.name
        if target.exists() or target.is_symlink():
            raise _conflict("正式构建目录已存在，拒绝覆盖。", workspace.build_id)
        stage = "manifest_verify"
        _check_manifest_workspace(workspace)
        verify_staged_manifest(directory, manifest_id, expected_bytes)
        stage = "publish"
        _verify_publishable_build_layout(workspace, with_manifest=True)
        _check_manifest_workspace(workspace)
        if (_packaged_identity(packaged) != packaged_id
                or _identity(_manifest_stat(directory / "manifest.json")) != manifest_id
                or _directory_id(parent) != parent_id):
            raise ValueError("发布前文件身份变化")
        if target.exists() or target.is_symlink():
            raise _conflict("正式构建目录已存在，拒绝覆盖。", workspace.build_id)
        try:
            os.rename(directory, target)
        except FileExistsError:
            raise _conflict("正式构建目录已存在，拒绝覆盖。", workspace.build_id) from None
        return target / _FMU_RELATIVE_NAME
    except EngineError as exc:
        details = {"stage": stage, **exc.details, "build_id": workspace.build_id}
        raise EngineError(exc.code, exc.message, details) from None
    except (OSError, ValueError, RuntimeError):
        field = {
            "fmu_verify": "manifest.fmu", "fmu_publish": "manifest.fmu",
            "manifest_create": "manifest", "manifest_verify": "manifest",
            "workspace_verify": "workspace", "compiler_output_cleanup": "compiler_output",
        }.get(stage, "package")
        raise EngineError(
            ErrorCode.MODELICA_STAGING_ERROR, "无法安全发布带清单的 Modelica 构建包。",
            {"stage": stage, "build_id": workspace.build_id, "field": field},
        ) from None


def _resolve_project_root(project_root: Path) -> Path:
    try:
        root = Path(project_root)
        if not root.exists() or not root.is_dir():
            raise _staging_error("project_root 必须是已存在的目录。", "project_root")
        return root.resolve(strict=True)
    except EngineError:
        raise
    except (OSError, RuntimeError):
        raise _staging_error("无法安全解析 project_root。", "project_root") from None


def _validate_source_file(source_path: Path) -> Path:
    try:
        source = Path(source_path)
        if source.is_symlink():
            raise _staging_error("当前不支持符号链接形式的 Modelica 源文件。", "source_input")
        if not source.exists() or not source.is_file():
            raise _staging_error("Modelica 源文件不存在或不是普通文件。", "source_input")
        if source.suffix.lower() != ".mo":
            raise _staging_error("当前仅支持 .mo 源文件快照。", "source_input")
        return source.resolve(strict=True)
    except EngineError:
        raise
    except (OSError, RuntimeError):
        raise _staging_error("无法安全访问 Modelica 源文件。", "source_input") from None


def _controlled_directory(project_root: Path, name: str) -> Path:
    path = project_root / name
    try:
        if path.exists() or path.is_symlink():
            if path.is_symlink() or not path.is_dir():
                raise _staging_error("Modelica 构建目录不能是符号链接或普通文件。", "directory")
        else:
            path.mkdir()
        resolved = path.resolve(strict=True)
    except EngineError:
        raise
    except (OSError, RuntimeError):
        raise _staging_error("无法创建或解析 Modelica 构建目录。", "directory") from None
    if not _is_within(project_root, resolved):
        raise _staging_error("Modelica 构建目录解析后不能离开 project_root。", "directory")
    return resolved


def _copy_consistent_source(source: Path, destination: Path) -> str:
    try:
        before = _sha256(source)
        _copy_file_exclusive(source, destination)
        snapshot_hash = _sha256(destination)
        after = _sha256(source)
    except OSError:
        raise _staging_error("无法创建 Modelica 源快照。", "snapshot_copy") from None
    if before != after or snapshot_hash != before:
        raise _staging_error("Modelica 源文件在快照复制期间发生变化。", "snapshot_copy")
    return snapshot_hash


def _validate_workspace_fmu(workspace: ModelicaStagingWorkspace, fmu_path: Path) -> Path:
    try:
        fmu = Path(fmu_path)
        if fmu.is_symlink() or not fmu.exists() or not fmu.is_file():
            raise _staging_error("编译器未返回普通 FMU 文件。", "fmu_verify")
        resolved = fmu.resolve(strict=True)
    except EngineError:
        raise
    except (OSError, RuntimeError):
        raise _staging_error("无法安全访问编译后的 FMU。", "fmu_verify") from None
    output_root = workspace.compiler_output_directory.resolve()
    if not _is_within(output_root, resolved):
        raise _staging_error("编译后的 FMU 必须位于当前暂存工作目录。", "fmu_verify")
    return resolved


def _verify_workspace(workspace: ModelicaStagingWorkspace) -> None:
    _require_build_id(workspace.build_id)
    marker = workspace.workspace_path / _MARKER_NAME
    try:
        if (
            workspace.workspace_path.is_symlink()
            or marker.is_symlink()
            or marker.read_text(encoding="utf-8") != workspace.build_id
        ):
            raise _staging_error("Modelica 暂存工作目录不属于当前构建。", "workspace_verify")
        if not _is_within(workspace.project_root, workspace.workspace_path.resolve(strict=True)):
            raise _staging_error("Modelica 暂存工作目录解析后不能离开 project_root。", "workspace_verify")
    except EngineError:
        raise
    except (OSError, RuntimeError):
        raise _staging_error("无法验证 Modelica 暂存工作目录。", "workspace_verify") from None


def _remove_compiler_output(workspace: ModelicaStagingWorkspace) -> None:
    """Remove only this verified workspace's private compiler output."""

    _verify_workspace(workspace)
    expected = workspace.workspace_path / "compiler-output"
    output = workspace.compiler_output_directory
    try:
        if output != expected or output.is_symlink() or not output.is_dir():
            raise _staging_error("编译临时输出目录不属于当前构建。", "compiler_output_cleanup")
        workspace_root = workspace.workspace_path.resolve(strict=True)
        resolved = output.resolve(strict=True)
        if not _is_within(workspace_root, resolved) or resolved.relative_to(workspace_root) != Path("compiler-output"):
            raise _staging_error("编译临时输出目录解析后不能离开当前构建。", "compiler_output_cleanup")
        shutil.rmtree(resolved)
    except EngineError:
        raise
    except (OSError, RuntimeError):
        raise _staging_error("无法清理当前构建的编译临时输出。", "compiler_output_cleanup") from None


def _verify_publishable_build_layout(
    workspace: ModelicaStagingWorkspace, *, with_manifest: bool = False,
) -> None:
    """Require the frozen minimal layout before publishing a build package."""

    _verify_workspace(workspace)
    root = workspace.workspace_path
    source_directory = root / "source"
    model_directory = root / "model"
    source = root / _SOURCE_RELATIVE_NAME
    fmu = root / _FMU_RELATIVE_NAME
    try:
        if (root / "compiler-output").exists() or (root / "compiler-output").is_symlink():
            raise _staging_error("正式构建包不能包含编译临时输出。", "publish_layout")
        if source_directory.is_symlink() or model_directory.is_symlink():
            raise _staging_error("正式构建包目录不能是符号链接。", "publish_layout")
        if source.is_symlink() or fmu.is_symlink() or not source.is_file() or not fmu.is_file():
            raise _staging_error("正式构建包缺少已验证的源快照或 FMU。", "publish_layout")
        expected = {_MARKER_NAME, "source", "model"}
        if with_manifest:
            expected.add("manifest.json")
            _manifest_stat(root / "manifest.json")
        if {entry.name for entry in root.iterdir()} != expected:
            raise _staging_error("正式构建包包含不受支持的临时文件。", "publish_layout")
        if {entry.name for entry in source_directory.iterdir()} != {"model.mo"}:
            raise _staging_error("正式构建包的源快照目录不符合约定。", "publish_layout")
        if {entry.name for entry in model_directory.iterdir()} != {"model.fmu"}:
            raise _staging_error("正式构建包的 FMU 目录不符合约定。", "publish_layout")
    except EngineError:
        raise
    except (OSError, RuntimeError, ValueError):
        raise _staging_error("无法验证正式 Modelica 构建包结构。", "publish_layout") from None


def _discard_owned_directory(project_root: Path, directory: Path, build_id: str) -> None:
    marker = directory / _MARKER_NAME
    try:
        if not directory.exists() and not directory.is_symlink():
            return
        if directory.is_symlink():
            return
        resolved = directory.resolve(strict=True)
        if not _is_within(project_root, resolved):
            return
        if (resolved / _MARKER_NAME).read_text(encoding="utf-8") != build_id:
            return
        shutil.rmtree(resolved)
        parent = resolved.parent
        if parent.name == _STAGING_DIRECTORY:
            parent.rmdir()
    except OSError:
        raise _staging_error("无法清理当前 Modelica 暂存资源。", "cleanup") from None


def _copy_file_exclusive(source: Path, destination: Path) -> None:
    with source.open("rb") as input_file, destination.open("xb") as output_file:
        shutil.copyfileobj(input_file, output_file, _HASH_CHUNK_SIZE)


def _sha256(path: Path) -> str:
    digest = hashlib.sha256()
    with path.open("rb") as artifact:
        while chunk := artifact.read(_HASH_CHUNK_SIZE):
            digest.update(chunk)
    return digest.hexdigest()


def _build_directory_name(build_id: str) -> str:
    return f"build-{build_id}"


def _project_relative(build_id: str, child: str) -> str:
    return f"{_BUILD_DIRECTORY}/{_build_directory_name(build_id)}/{child}"


def _write_marker(workspace: Path, build_id: str) -> None:
    (workspace / _MARKER_NAME).write_text(build_id, encoding="utf-8")


def _require_build_id(build_id: str) -> None:
    if not isinstance(build_id, str) or _BUILD_ID_PATTERN.fullmatch(build_id) is None:
        raise _staging_error("build_id 必须是 32 位小写十六进制标识。", "build_id")


def _is_within(root: Path, candidate: Path) -> bool:
    try:
        candidate.relative_to(root)
    except ValueError:
        return False
    return True


def _conflict(message: str, build_id: str) -> EngineError:
    return EngineError(
        ErrorCode.MODELICA_OUTPUT_CONFLICT,
        message,
        {"stage": "publish", "build_id": build_id},
    )


def _staging_error(message: str, stage: str) -> EngineError:
    return EngineError(ErrorCode.MODELICA_STAGING_ERROR, message, {"stage": stage})
