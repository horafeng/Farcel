"""Bounded UTF-8 codec and exclusive creation for staged Modelica manifests."""

from __future__ import annotations

from dataclasses import asdict, fields
import json
import os
from pathlib import Path

from farcel.contracts.errors import EngineError, ErrorCode
from farcel.contracts.modelica_manifest import (
    MANIFEST_SCHEMA_VERSION,
    ModelicaBuildManifest,
    ModelicaManifestCompiler,
    ModelicaManifestFile,
    ModelicaManifestFmi,
)
from farcel.contracts.modelica_provenance import ModelicaSourceSnapshot
from farcel.infrastructure.project.project_filesystem import (
    _check_root, _identity, _safe_stat, _same_open_file,
)


MAX_MANIFEST_BYTES = 64 * 1024


def _invalid(message: str, field: str = "manifest", *, reason: str = "invalid") -> EngineError:
    return EngineError(ErrorCode.CONFIG_ERROR, message, {
        "stage": "manifest_json", "field": field, "reason": reason,
    })


def _unique_object(pairs: list[tuple[str, object]]) -> dict[str, object]:
    result = {}
    for key, value in pairs:
        if key in result:
            raise _invalid("构建清单包含重复的 JSON 键。")
        result[key] = value
    return result


def _object(value: object, contract: type, field: str) -> dict:
    if not isinstance(value, dict):
        raise _invalid("构建清单需要 JSON 对象。", field)
    for item in fields(contract):
        if item.name not in value:
            raise _invalid("构建清单缺少必要字段。", f"{field}.{item.name}")
    if len(value) != len(fields(contract)):
        raise _invalid("构建清单包含未知字段。", field)
    return value


def encode_manifest(manifest: ModelicaBuildManifest) -> bytes:
    if type(manifest) is not ModelicaBuildManifest:
        raise _invalid("构建清单类型无效。")
    data = (json.dumps(asdict(manifest), indent=2, ensure_ascii=False) + "\n").encode("utf-8")
    if len(data) > MAX_MANIFEST_BYTES:
        raise _invalid("构建清单超过 64 KiB。", reason="size_limit")
    return data


def decode_manifest(data: bytes) -> ModelicaBuildManifest:
    if not isinstance(data, bytes):
        raise _invalid("构建清单必须是字节串。")
    if len(data) > MAX_MANIFEST_BYTES:
        raise _invalid("构建清单超过 64 KiB。", reason="size_limit")
    try:
        # Decode explicitly: json.loads(bytes) also accepts BOM and UTF-16/32.
        value = json.loads(data.decode("utf-8"), object_pairs_hook=_unique_object)
    except (ValueError, RecursionError):
        raise _invalid("构建清单的 UTF-8、JSON 格式或嵌套深度无效。") from None
    version = value.get("manifest_schema_version") if isinstance(value, dict) else None
    if not isinstance(version, str) or not version.strip():
        raise _invalid("构建清单版本缺失或格式错误。", "manifest.manifest_schema_version")
    if version != MANIFEST_SCHEMA_VERSION:
        raise _invalid("不支持该构建清单版本。", "manifest.manifest_schema_version", reason="unsupported_version")
    obj = _object(value, ModelicaBuildManifest, "manifest")
    for key, contract in (
        ("source", ModelicaSourceSnapshot), ("fmu", ModelicaManifestFile),
        ("compiler", ModelicaManifestCompiler), ("fmi", ModelicaManifestFmi),
    ):
        obj[key] = contract(**_object(obj[key], contract, f"manifest.{key}"))
    return ModelicaBuildManifest(**obj)


def _manifest_stat(path: Path) -> os.stat_result:
    info = _safe_stat(path, False)
    if not info.st_ino or info.st_nlink != 1 or info.st_size > MAX_MANIFEST_BYTES:
        raise ValueError("无法确认构建清单身份或大小")
    return info


def _read_manifest_bytes(path: Path, before: os.stat_result) -> bytes:
    _check_root(path.parent)
    if _identity(_manifest_stat(path)) != _identity(before):
        raise ValueError("清单文件已被替换")
    with path.open("rb") as stream:
        opened = os.fstat(stream.fileno())
        if opened.st_nlink != 1 or not _same_open_file(opened, before):
            raise ValueError("清单文件已被替换")
        actual = stream.read(MAX_MANIFEST_BYTES + 1)
        after = os.fstat(stream.fileno())
        if after.st_nlink != 1 or not _same_open_file(after, before) or len(actual) != before.st_size:
            raise ValueError("读取期间清单已变化")
    if _identity(_manifest_stat(path)) != _identity(before):
        raise ValueError("清单身份已变化")
    return actual


def verify_staged_manifest(directory: Path, identity: tuple[int, ...], expected: bytes) -> None:
    """Recheck the same bounded file and its exact bytes immediately before publication."""
    path = directory / "manifest.json"
    before = _manifest_stat(path)
    if _identity(before) != identity or _read_manifest_bytes(path, before) != expected:
        raise ValueError("发布前清单已变化")


def write_verified_manifest(directory: Path, manifest: ModelicaBuildManifest) -> tuple[int, ...]:
    """Caller verifies the staging directory. Never overwrite or unlink an entry."""
    data = encode_manifest(manifest)
    path = directory / "manifest.json"
    stage = "manifest_create"
    try:
        parent = _check_root(directory)
        with path.open("xb") as stream:
            stage = "manifest_write"
            if stream.write(data) != len(data):
                raise OSError("清单写入不完整")
            stage = "manifest_flush"
            stream.flush()
            stage = "manifest_fsync"
            os.fsync(stream.fileno())
            written = os.fstat(stream.fileno())

        stage = "manifest_readback"
        if not os.path.samestat(parent, _check_root(directory)):
            raise ValueError("清单目录已被替换")
        before = _manifest_stat(path)
        if not _same_open_file(written, before):
            raise ValueError("清单文件已被替换")
        actual = _read_manifest_bytes(path, before)
        if decode_manifest(actual) != manifest or actual != data:
            raise ValueError("清单复读内容不一致")
        return _identity(before)
    except (OSError, ValueError, EngineError) as exc:
        field = exc.details.get("field", "manifest") if isinstance(exc, EngineError) else "manifest"
        raise EngineError(
            ErrorCode.MODELICA_STAGING_ERROR, "构建清单排他写入或复读验证失败。",
            {"stage": stage, "build_id": manifest.build_id, "field": field},
        ) from None
