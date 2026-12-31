"""
inputs 视图：用户 blob 本地缓存 + 每实例硬链接目录（ADR 0025）

平台按授权清单给出实例可见的用户文件（MinIO 对象 + sha256）。Hub 把 blob 下载到
``inputs-cache/<user_id>/<sha256>``（校验哈希与大小、0444），再在
``instances/<sandbox_id>/inputs/<path>`` 建硬链接组成只读视图。授权变化时就地增删链接，
不替换目录（实例里的 bind 指向目录 inode）。

硬链接要求 Hub 进程拥有 blob（``fs.protected_hardlinks``），所以下载由 Hub 自己完成，
不经 cr-fs。未被任何视图引用（``st_nlink == 1``）的 blob，太久没用就删，缓存超过上限时再按最近使用时间淘汰。

视图里的文件就是 blob 本身，所以最近使用时间只记在 atime，mtime 留给用户看：清单带
``modified_at`` 就设成它，没带则不动（#70）。内容相同的多个路径是同一个 blob，共用一个时间。
"""
from __future__ import annotations

import asyncio
import errno
import hashlib
import json
import os
import shutil
import time
import uuid
from collections import defaultdict
from datetime import datetime, timezone
from pathlib import Path
from typing import Callable, Iterable, Optional

from loguru import logger

from src import protocol
from src.config import settings
from src.manager.paths import public_error, require_id
from src.models import InputFileSpec

_CHUNK = 1024 * 1024
_DOWNLOAD_CONCURRENCY = 4  # const(internal): 一次物化同时下载的 blob 数，本机 MinIO 实测小文件开到 8 个也不更快
_SHA_HEX = frozenset("0123456789abcdef")
MANIFEST = "inputs.json"
SKIPPED = "inputs-skipped.json"

_SKIP_MESSAGES = {
    "path_too_long": f"路径超过 {protocol.INPUTS_PATH_MAX_CHARS} 个字符或宿主文件系统的路径长度上限",
    "segment_too_long": f"路径中有一段超过 {protocol.INPUTS_SEGMENT_MAX_BYTES} 字节",
    "control_chars": "路径含控制字符",
    "object_missing": "对象存储里没有这个文件的内容",
    "content_mismatch": "对象存储里的内容与清单的大小或 sha256 不符",
}


def _skip(path: str, reason: str) -> dict:
    return {"path": path, "reason": reason, "message": _SKIP_MESSAGES[reason]}


def _path_problem(path: str) -> Optional[str]:
    """用户数据带来的单条目级路径问题（跳过该条目，不让整份清单失败）；None = 可用。
    结构性错误（绝对路径、空段、``.``/``..``、NUL）是调用方的错，抛 ValueError。"""
    if not isinstance(path, str) or not path or path.startswith("/") or "\x00" in path:
        raise ValueError("inputs 路径非法：须为非空相对路径")
    parts = path.split("/")
    if any(part in ("", ".", "..") for part in parts):
        raise ValueError("inputs 路径非法：含空段或 . / ..")
    if len(path) > protocol.INPUTS_PATH_MAX_CHARS:
        return "path_too_long"
    if any(len(part.encode("utf-8", "surrogatepass")) > protocol.INPUTS_SEGMENT_MAX_BYTES for part in parts):
        return "segment_too_long"
    if any(ord(ch) < 0x20 for ch in path):
        return "control_chars"
    return None


class InputsError(RuntimeError):
    """整份清单这次投影不了（对象存储不可达等），可重试。"""


class InputEntryError(InputsError):
    """只有这一个条目取不到内容，重试也一样：``materialize`` 跳过它，不让整台实例创建失败。"""

    def __init__(self, reason: str, message: str) -> None:
        super().__init__(message)
        self.reason = reason


def _mtime_ns(modified_at: str) -> int:
    """UTC ISO 8601 → 纳秒时间戳；没写时区按 UTC。认不出抛 ValueError / TypeError / OverflowError。"""
    moment = datetime.fromisoformat(modified_at)
    if moment.tzinfo is None:
        moment = moment.replace(tzinfo=timezone.utc)
    return round(moment.timestamp() * 1_000_000) * 1000


def _minio_client():
    from minio import Minio

    return Minio(
        settings.MINIO_ENDPOINT,
        access_key=settings.MINIO_ACCESS_KEY,
        secret_key=settings.MINIO_SECRET_KEY,
        secure=settings.MINIO_SECURE,
    )


def partition_inputs(files: Iterable[InputFileSpec]) -> tuple[list[InputFileSpec], list[dict]]:
    """拆成（可投影的条目，被跳过的条目）。路径过长、段过长、含控制字符只跳过该条目；
    清单本身的错误（路径结构非法、重复、冲突、哈希或对象信息不完整）仍抛 ValueError。"""
    seen: set[str] = set()
    out: list[InputFileSpec] = []
    skipped: list[dict] = []
    for spec in files:
        if spec.path in seen:
            raise ValueError(f"inputs 路径重复：{spec.path}")
        seen.add(spec.path)
        if len(spec.sha256) != 64 or not set(spec.sha256) <= _SHA_HEX:
            raise ValueError(f"inputs sha256 非法：{spec.path}")
        if spec.size < 0 or not spec.bucket or not spec.key:
            raise ValueError(f"inputs 条目不完整：{spec.path}")
        problem = _path_problem(spec.path)
        if problem:
            skipped.append(_skip(spec.path, problem))
            continue
        out.append(spec)
    # 一个路径不能既是文件又是另一个文件的父目录
    accepted = {spec.path for spec in out}
    for path in accepted:
        parts = path.split("/")
        for i in range(1, len(parts)):
            if "/".join(parts[:i]) in accepted:
                raise ValueError(f"inputs 路径冲突：{path}")
    return out, skipped


def validate_inputs(files: Iterable[InputFileSpec]) -> list[InputFileSpec]:
    """清单级校验；返回可投影的条目（单条目级的路径问题见 ``partition_inputs``）。"""
    return partition_inputs(files)[0]


def read_skipped(instance_dir: Path) -> list[dict]:
    try:
        data = json.loads((instance_dir / SKIPPED).read_text())
    except (FileNotFoundError, ValueError):
        return []
    return data if isinstance(data, list) else []


class InputsCache:
    def __init__(self, root: Path, client_factory: Optional[Callable] = None) -> None:
        self._root = root / "inputs-cache"
        self._client_factory = client_factory or _minio_client
        self._client = None
        self._locks: defaultdict[str, asyncio.Lock] = defaultdict(asyncio.Lock)

    def _get_client(self):
        if self._client is None:
            self._client = self._client_factory()
        return self._client

    def blob_path(self, user_id: str, sha256: str) -> Path:
        require_id(user_id, "用户 ID")
        return self._root / user_id / sha256

    # ── blob ────────────────────────────────────────────────────────────────

    def _download_sync(self, spec: InputFileSpec, dest: Path) -> None:
        dest.parent.mkdir(parents=True, exist_ok=True)
        tmp = dest.with_name(f".{spec.sha256}.{uuid.uuid4().hex}.part")
        hasher = hashlib.sha256()
        size = 0
        response = self._get_client().get_object(spec.bucket, spec.key)
        try:
            with open(tmp, "wb") as fh:
                for chunk in response.stream(_CHUNK):
                    fh.write(chunk)
                    hasher.update(chunk)
                    size += len(chunk)
        except BaseException:
            tmp.unlink(missing_ok=True)
            raise
        finally:
            response.close()
            response.release_conn()
        if hasher.hexdigest() != spec.sha256 or size != spec.size:
            tmp.unlink(missing_ok=True)
            raise InputEntryError(
                "content_mismatch",
                f"blob 校验失败 | key={spec.key} | 期望 {spec.sha256}/{spec.size} 实得 {hasher.hexdigest()}/{size}",
            )
        os.chmod(tmp, 0o444)
        os.replace(tmp, dest)

    async def ensure_blob(self, user_id: str, spec: InputFileSpec) -> Path:
        path = self.blob_path(user_id, spec.sha256)
        if self._usable(path, spec.size):
            self._touch(path)
            return path
        async with self._locks[f"{user_id}/{spec.sha256}"]:
            if not self._usable(path, spec.size):
                try:
                    await asyncio.to_thread(self._download_sync, spec, path)
                except InputsError:
                    raise
                except Exception as exc:
                    if getattr(exc, "code", None) == "NoSuchKey":
                        raise InputEntryError("object_missing", f"blob 不存在 | key={spec.key}") from exc
                    logger.error(f"inputs blob 下载失败 | key={spec.key} | err={exc}")
                    raise InputsError(f"blob 下载失败 | key={spec.key} | err={public_error(exc)}") from exc
                logger.info(f"inputs blob 已缓存 | user={user_id} | sha256={spec.sha256[:12]} | size={spec.size}")
        return path

    @staticmethod
    def _touch(path: Path, mtime_ns: Optional[int] = None) -> None:
        """刷新最近使用时间（atime），避免刚确认可用的 blob 在建链接前被淘汰；``mtime_ns`` 不给就保留原修改时间。"""
        try:
            os.utime(path, ns=(time.time_ns(), path.stat().st_mtime_ns if mtime_ns is None else mtime_ns))
        except OSError:
            pass

    @staticmethod
    def _usable(path: Path, size: int) -> bool:
        try:
            return path.stat().st_size == size
        except FileNotFoundError:
            return False

    # ── 视图 ────────────────────────────────────────────────────────────────

    async def materialize(
        self, instance_dir: Path, user_id: str, files: Iterable[InputFileSpec]
    ) -> dict:
        """把实例的 inputs 视图同步为 ``files``；先备齐 blob，再就地增删硬链接。

        返回 ``{"files", "bytes", "skipped"}``；``skipped`` 是没进视图的条目（``path`` / ``reason`` / ``message``）。
        """
        specs, skipped = partition_inputs(files)
        blobs, unavailable = await self._ensure_blobs(user_id, specs)
        skipped += [_skip(spec.path, unavailable[spec.path]) for spec in specs if spec.path in unavailable]
        available = [spec for spec in specs if spec.path in blobs]
        return await asyncio.to_thread(self._sync_view, instance_dir, available, blobs, skipped)

    async def _ensure_blobs(
        self, user_id: str, specs: list[InputFileSpec]
    ) -> tuple[dict[str, Path], dict[str, str]]:
        """备齐清单里的 blob，几个同时下（#82）；返回（路径 → blob，取不到内容的路径 → 原因）。"""
        blobs: dict[str, Path] = {}
        unavailable: dict[str, str] = {}
        pending = iter(specs)

        async def worker() -> None:
            for spec in pending:
                try:
                    blobs[spec.path] = await self.ensure_blob(user_id, spec)
                except InputEntryError as exc:
                    unavailable[spec.path] = exc.reason

        tasks = [asyncio.create_task(worker()) for _ in range(min(len(specs), _DOWNLOAD_CONCURRENCY))]
        try:
            await asyncio.gather(*tasks)
        except BaseException:
            for task in tasks:
                task.cancel()
            await asyncio.gather(*tasks, return_exceptions=True)
            raise
        return blobs, unavailable

    def _sync_view(
        self, instance_dir: Path, specs: list[InputFileSpec], blobs: dict[str, Path], skipped: list[dict]
    ) -> dict:
        skipped = list(skipped)
        view = instance_dir / "inputs"
        view.mkdir(parents=True, exist_ok=True, mode=0o755)
        manifest_path = instance_dir / MANIFEST
        wanted = {spec.path: spec for spec in specs}

        # 以目录实况为准（清单可能因崩溃缺失）：不在清单里、或指向的 blob 变了的链接都删掉。
        for entry in [p for p in view.rglob("*") if not p.is_dir() or p.is_symlink()]:
            rel = entry.relative_to(view).as_posix()
            blob = blobs.get(rel)
            try:
                keep = blob is not None and os.path.samestat(entry.lstat(), blob.stat())
            except FileNotFoundError:
                keep = False
            if not keep:
                entry.unlink(missing_ok=True)
        self._prune_empty_dirs(view)

        linked: list[InputFileSpec] = []
        bad_times: list = []
        for spec in specs:
            target = view / spec.path
            blob = blobs[spec.path]
            # 临时名定长，不拼原名：原名贴近 NAME_MAX 时也不超长
            tmp = target.with_name(f".{uuid.uuid4().hex}.link")
            try:
                if not target.exists():
                    target.parent.mkdir(parents=True, exist_ok=True, mode=0o755)
                    try:
                        os.link(blob, tmp)
                    except FileNotFoundError as exc:
                        raise InputsError(f"blob 已被淘汰，请重试 | path={spec.path}") from exc
                    os.replace(tmp, target)
            except OSError as exc:
                if exc.errno != errno.ENAMETOOLONG:
                    raise
                # 字符数在上限内、但加上宿主前缀后超出文件系统路径上限：只跳过这一条
                try:
                    tmp.unlink(missing_ok=True)
                except OSError:
                    pass
                skipped.append(_skip(spec.path, "path_too_long"))
                continue
            linked.append(spec)
            mtime_ns = None
            if spec.modified_at is not None:
                try:
                    mtime_ns = _mtime_ns(spec.modified_at)
                except (ValueError, TypeError, OverflowError):
                    bad_times.append(spec.modified_at)
            self._touch(blob, mtime_ns)
        if bad_times:
            logger.warning(
                f"inputs modified_at 认不出，已忽略 | instance={instance_dir.name} | count={len(bad_times)} "
                f"| 例={str(bad_times[0])[:40]!r}"
            )
        if len(linked) != len(specs):
            self._prune_empty_dirs(view)

        tmp_manifest = manifest_path.with_suffix(".json.tmp")
        tmp_manifest.write_text(json.dumps({s.path: s.sha256 for s in linked}, ensure_ascii=False))
        os.replace(tmp_manifest, manifest_path)
        # 落盘：Hub 重启、inputs 不变的复用时，生效报告仍要报出被跳过的条目
        skipped_path = instance_dir / SKIPPED
        tmp_skipped = skipped_path.with_suffix(".json.tmp")
        tmp_skipped.write_text(json.dumps(skipped, ensure_ascii=False))
        os.replace(tmp_skipped, skipped_path)
        if skipped:
            reasons = sorted({item["reason"] for item in skipped})
            logger.warning(f"inputs 条目被跳过 | instance={instance_dir.name} | count={len(skipped)} | reasons={reasons}")
        return {"files": len(linked), "bytes": sum(s.size for s in linked), "skipped": skipped}

    @staticmethod
    def _prune_empty_dirs(view: Path) -> None:
        for path in sorted((p for p in view.rglob("*") if p.is_dir()), reverse=True):
            try:
                path.rmdir()
            except OSError:
                pass

    # ── 淘汰 ────────────────────────────────────────────────────────────────

    def _evict_sync(self, max_bytes: int, idle_seconds: int) -> int:
        if (max_bytes <= 0 and idle_seconds <= 0) or not self._root.is_dir():
            return 0
        blobs: list[tuple[float, int, Path, int]] = []
        total = 0
        for user_dir in self._root.iterdir():
            if not user_dir.is_dir():
                continue
            for blob in user_dir.iterdir():
                try:
                    st = blob.stat()
                except FileNotFoundError:
                    continue
                total += st.st_size
                blobs.append((st.st_atime, st.st_size, blob, st.st_nlink))
        removed = 0
        idle_before = time.time() - idle_seconds if idle_seconds > 0 else float("-inf")
        for used_at, size, blob, nlink in sorted(blobs):
            if used_at >= idle_before and (max_bytes <= 0 or total <= max_bytes):
                break
            if nlink > 1 or blob.name.endswith(".part"):
                continue
            blob.unlink(missing_ok=True)
            total -= size
            removed += 1
        return removed

    async def evict(self, max_bytes: Optional[int] = None, idle_seconds: Optional[int] = None) -> int:
        limit = settings.INPUTS_CACHE_MAX_BYTES if max_bytes is None else max_bytes
        idle = settings.INPUTS_CACHE_IDLE_SECONDS if idle_seconds is None else idle_seconds
        removed = await asyncio.to_thread(self._evict_sync, limit, idle)
        if removed:
            logger.info(f"inputs blob 缓存淘汰 | removed={removed}")
        return removed

    async def prune_v1_views(self, mounted: set[str], grace_seconds: float = 60) -> int:
        """Release hard links of views no longer mounted by any live container."""
        def run():
            views = self._root.parent / "v1-inputs"
            if not views.is_dir():
                return 0
            protected = {str(Path(path).resolve()) for path in mounted}
            removed = 0
            for view in views.iterdir():
                if not view.is_dir() or view.is_symlink():
                    continue
                if str((view / "inputs").resolve()) in protected or time.time() - view.stat().st_mtime < grace_seconds:
                    continue
                shutil.rmtree(view)
                removed += 1
            return removed
        removed = await asyncio.to_thread(run)
        await self.evict()
        return removed
