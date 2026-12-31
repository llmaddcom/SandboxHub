"""inputs 硬链接视图与 context 目录（宿主侧，Hub 进程直接操作）。MinIO 客户端用假实现。"""
from __future__ import annotations

import hashlib
import json
import os
import threading
import time
from dataclasses import replace
from datetime import datetime
from pathlib import Path
from unittest.mock import MagicMock

import pytest
from minio.error import S3Error

from src.manager.inputs_cache import InputEntryError, InputsCache, InputsError
from src.manager.paths import public_error
from src.manager.work_areas import InstanceDirs
from src.models import InputFileSpec
from src.config import settings


class _Response:
    def __init__(self, data: bytes) -> None:
        self._data = data

    def stream(self, chunk: int):
        for i in range(0, len(self._data), chunk):
            yield self._data[i : i + chunk]

    def close(self) -> None:
        pass

    def release_conn(self) -> None:
        pass


class FakeMinio:
    def __init__(self, objects: dict[tuple[str, str], bytes]) -> None:
        self.objects = objects
        self.calls: list[tuple[str, str]] = []

    def get_object(self, bucket: str, key: str):
        self.calls.append((bucket, key))
        if (bucket, key) not in self.objects:
            raise S3Error(
                response=MagicMock(), code="NoSuchKey", message="Object does not exist",
                resource=key, request_id="req", host_id="host",
            )
        return _Response(self.objects[(bucket, key)])


def _spec(path: str, data: bytes, key: str | None = None) -> InputFileSpec:
    return InputFileSpec(
        path=path, bucket="b", key=key or f"userspace/u1/{path}", sha256=hashlib.sha256(data).hexdigest(), size=len(data)
    )


@pytest.fixture
def cache_and_client(tmp_path):
    client = FakeMinio({})
    cache = InputsCache(tmp_path, client_factory=lambda: client)
    return cache, client, tmp_path


async def test_v1_cache_releases_unmounted_views_and_preserves_live_or_new_views(cache_and_client, monkeypatch):
    cache, client, root = cache_and_client
    views = root / "v1-inputs"
    specs = {}
    for name, data in (("live", b"live-data"), ("old", b"old-data"), ("preparing", b"new-data")):
        spec = _spec("report.txt", data, key=name)
        specs[name] = spec
        client.objects[(spec.bucket, spec.key)] = data
        await cache.materialize(views / name, "u1", [spec])
        if name != "preparing":
            os.utime(views / name, (time.time() - 120, time.time() - 120))
    monkeypatch.setattr(settings, "INPUTS_CACHE_MAX_BYTES", 1)
    assert await cache.prune_v1_views({str((views / "live" / "inputs").resolve())}) == 1
    assert not (views / "old").exists()
    assert not cache.blob_path("u1", specs["old"].sha256).exists()
    assert (views / "live/inputs/report.txt").read_bytes() == b"live-data"
    assert (views / "preparing/inputs/report.txt").read_bytes() == b"new-data"


async def test_materialize_links_blobs_and_writes_manifest(cache_and_client):
    cache, client, root = cache_and_client
    a, b = b"alpha", b"beta-data"
    specs = [_spec("a.txt", a), _spec("docs/b.md", b)]
    for s, data in zip(specs, (a, b)):
        client.objects[(s.bucket, s.key)] = data
    inst = root / "instances" / "sb_1"
    result = await cache.materialize(inst, "u1", specs)
    assert result == {"files": 2, "bytes": len(a) + len(b), "skipped": []}
    view = inst / "inputs"
    assert (view / "a.txt").read_bytes() == a and (view / "docs" / "b.md").read_bytes() == b
    blob = cache.blob_path("u1", specs[0].sha256)
    assert os.path.samestat((view / "a.txt").stat(), blob.stat())  # 硬链接，不复制
    assert oct(blob.stat().st_mode & 0o777) == "0o444"
    assert json.loads((inst / "inputs.json").read_text()) == {s.path: s.sha256 for s in specs}

    # 第二次：blob 已缓存，不再下载；视图收缩时删除多余链接与空目录
    client.calls.clear()
    await cache.materialize(inst, "u1", specs[:1])
    assert client.calls == []
    assert not (view / "docs").exists() and (view / "a.txt").exists()


async def test_name_close_to_name_max_is_linked(cache_and_client):
    """#133：241–255 字节的合法文件名照常投影（临时名定长，不拼原名）。"""
    cache, client, root = cache_and_client
    names = ["长" * 80 + ".txt", "x" * 255]  # 244 字节、255 字节
    specs = [_spec(f"uploads/{name}", name.encode()[:8], key=f"k{i}") for i, name in enumerate(names)]
    for s, name in zip(specs, names):
        client.objects[(s.bucket, s.key)] = name.encode()[:8]
    inst = root / "instances" / "sb_1"
    result = await cache.materialize(inst, "u1", specs)
    assert result["files"] == 2 and result["skipped"] == []
    assert sorted(p.name for p in (inst / "inputs" / "uploads").iterdir()) == sorted(names)  # 没有残留临时名


async def test_unacceptable_entries_are_skipped_and_reported(cache_and_client):
    """#133：路径过长、段过长、含控制字符只跳过该条目，其余照常投影。"""
    cache, client, root = cache_and_client
    deep = "/".join(f"{i:02d}" + "深" * 82 for i in range(17)) + "/deep.txt"  # 17 层、每层 84 个字符
    wide = "docs/" + "宽" * 86 + ".txt"  # 单段 262 字节（88 个字符）
    bad = {deep: "path_too_long", wide: "segment_too_long", "tab\tname.txt": "control_chars"}
    specs = [_spec("ok/a.txt", b"A", key="ka")] + [_spec(p, b"B", key=f"k{i}") for i, p in enumerate(bad)]
    for s in specs:
        client.objects[(s.bucket, s.key)] = b"A" if s.key == "ka" else b"B"
    inst = root / "instances" / "sb_1"
    result = await cache.materialize(inst, "u1", specs)
    assert result["files"] == 1 and result["bytes"] == 1
    assert {item["path"]: item["reason"] for item in result["skipped"]} == bad
    assert all(item["message"] and str(root) not in item["message"] for item in result["skipped"])
    view = inst / "inputs"
    assert [p.relative_to(view).as_posix() for p in view.rglob("*") if p.is_file()] == ["ok/a.txt"]
    assert sorted(p.name for p in view.iterdir()) == ["ok"]  # 被跳过的条目不留空目录
    assert json.loads((inst / "inputs.json").read_text()) == {"ok/a.txt": specs[0].sha256}
    assert client.calls.count(("b", "ka")) == 1 and len(client.calls) == 1  # 被跳过的条目不下载

    # 条目恢复正常后，回报清空
    result = await cache.materialize(inst, "u1", specs[:1])
    assert result["skipped"] == []


async def test_host_path_limit_skips_only_that_entry(cache_and_client):
    """#133：字符数、段长都在上限内，加上宿主前缀后超出文件系统路径上限（PATH_MAX）的条目同样只跳过自己。"""
    cache, client, root = cache_and_client
    long_path = "/".join(["😀" * 63] * 16)  # 1023 个字符、4047 字节，每段 252 字节
    specs = [_spec("a.txt", b"A", key="ka"), _spec(long_path, b"B", key="kb")]
    client.objects[("b", "ka")], client.objects[("b", "kb")] = b"A", b"B"
    inst = root / "instances" / "sb_1"
    assert len(os.fsencode(inst / "inputs" / long_path)) > 4096
    result = await cache.materialize(inst, "u1", specs)
    assert result["files"] == 1
    assert [(item["path"], item["reason"]) for item in result["skipped"]] == [(long_path, "path_too_long")]
    assert str(root) not in json.dumps(result["skipped"], ensure_ascii=False)
    assert sorted(p.name for p in (inst / "inputs").iterdir()) == ["a.txt"]


async def test_entry_without_usable_content_is_skipped(cache_and_client):
    """#133：对象不存在、内容与清单不符重试也一样，只跳过该条目；内容不符的数据不进缓存。"""
    cache, client, root = cache_and_client
    good, tampered, missing = _spec("ok.txt", b"ok"), _spec("x.txt", b"expected"), _spec("y.txt", b"y")
    client.objects[(good.bucket, good.key)] = b"ok"
    client.objects[(tampered.bucket, tampered.key)] = b"tampered"
    inst = root / "instances" / "sb_1"
    result = await cache.materialize(inst, "u1", [tampered, missing, good])
    assert result["files"] == 1
    assert {item["path"]: item["reason"] for item in result["skipped"]} == {
        "x.txt": "content_mismatch", "y.txt": "object_missing",
    }
    assert [p.name for p in (inst / "inputs").iterdir()] == ["ok.txt"]
    assert not cache.blob_path("u1", tampered.sha256).exists()
    assert not list(cache.blob_path("u1", tampered.sha256).parent.glob("*.part"))


async def test_storage_failure_fails_the_manifest_without_host_path(cache_and_client, monkeypatch):
    """对象存储不可达、缓存盘写不进去不是某个条目的问题：整份失败、可重试，错误不带宿主路径。"""
    cache, client, root = cache_and_client
    spec = _spec("x.txt", b"x")
    for failure, text in (
        (ConnectionError("connection refused"), "connection refused"),
        (OSError(28, "No space left on device", str(cache.blob_path("u1", spec.sha256))), "No space left on device"),
    ):
        monkeypatch.setattr(client, "get_object", MagicMock(side_effect=failure))
        with pytest.raises(InputsError, match="下载失败") as ei:
            await cache.materialize(root / "instances" / "sb_1", "u1", [spec])
        assert not isinstance(ei.value, InputEntryError)
        assert text in str(ei.value) and str(root) not in str(ei.value)


@pytest.mark.parametrize(
    ("text", "expected"),
    [
        ("bind source /data/hub/instances/sb_1/inputs missing", "bind source <path> missing"),
        ("invalid mount '/srv/a b':'/x'", "invalid mount '<path> b':'<path>'"),
        ("mkdir /var/lib/docker/overlay2/ab: no space left", "mkdir <path> no space left"),
        ("key=roles/r1 err：/data/x，请重试", "key=roles/r1 err：<path>，请重试"),
        ("http+docker://localhost/v1.54/containers/create", "http+docker://localhost/v1.54/containers/create"),
        ("minio:bucket/roles/r1 不存在", "minio:bucket/roles/r1 不存在"),
    ],
)
def test_public_error_masks_absolute_paths_only(text, expected):
    assert public_error(RuntimeError(text)) == expected


def test_manifest_level_errors_still_raise():
    from src.manager.inputs_cache import validate_inputs

    for specs in (
        [_spec("a.txt", b"A"), _spec("a.txt", b"B")],
        [_spec("a", b"A"), _spec("a/b.txt", b"B")],
        [InputFileSpec("a.txt", "b", "k", "z" * 64, 1)],
        [_spec("a/../b.txt", b"A")],
        [_spec("/abs.txt", b"A")],
        [_spec("x" * 2000 + "/../b.txt", b"A")],
    ):
        with pytest.raises(ValueError):
            validate_inputs(specs)


async def test_materialize_downloads_missing_blobs_concurrently(cache_and_client):
    """第一次取电脑要下整个云盘，逐个下太慢（#82）：几个文件同时在下，跳过的条目仍按清单顺序报。"""
    cache, client, root = cache_and_client
    together = threading.Barrier(4, timeout=5)  # 凑不齐 4 个同时在下就超时报错
    original = client.get_object

    def get_object(bucket, key):
        together.wait()
        return original(bucket, key)

    client.get_object = get_object
    specs = [_spec(f"{i}.txt", f"data-{i}".encode()) for i in range(8)]
    for i, s in enumerate(specs):
        if i not in (1, 6):
            client.objects[(s.bucket, s.key)] = f"data-{i}".encode()
    result = await cache.materialize(root / "instances" / "sb_1", "u1", specs)
    assert result["files"] == 6
    assert [item["path"] for item in result["skipped"]] == ["1.txt", "6.txt"]


async def test_materialize_stops_downloading_after_storage_failure(cache_and_client):
    """对象存储不可达时整份清单报错，剩下的不再逐个去试。"""
    cache, client, root = cache_and_client
    client.get_object = MagicMock(side_effect=ConnectionError("down"))
    specs = [_spec(f"{i}.txt", f"data-{i}".encode()) for i in range(200)]
    with pytest.raises(InputsError):
        await cache.materialize(root / "instances" / "sb_1", "u1", specs)
    assert client.get_object.call_count < 20


async def test_materialize_replaces_changed_version(cache_and_client):
    cache, client, root = cache_and_client
    v1, v2 = b"version-1", b"version-2!"
    s1, s2 = _spec("f.txt", v1, key="k1"), _spec("f.txt", v2, key="k2")
    client.objects[("b", "k1")] = v1
    client.objects[("b", "k2")] = v2
    inst = root / "instances" / "sb_1"
    await cache.materialize(inst, "u1", [s1])
    view_dir = inst / "inputs"
    inode_before = os.stat(view_dir).st_ino
    await cache.materialize(inst, "u1", [s2])
    assert (view_dir / "f.txt").read_bytes() == v2
    assert os.stat(view_dir).st_ino == inode_before  # 目录不换 inode（实例 bind 指向它）


async def test_blobs_are_per_user(cache_and_client):
    cache, client, root = cache_and_client
    data = b"same bytes"
    spec = _spec("x", data)
    client.objects[(spec.bucket, spec.key)] = data
    await cache.materialize(root / "instances" / "sb_1", "u1", [spec])
    await cache.materialize(root / "instances" / "sb_2", "u2", [spec])
    assert cache.blob_path("u1", spec.sha256) != cache.blob_path("u2", spec.sha256)
    with pytest.raises(ValueError):
        cache.blob_path("../u1", spec.sha256)


async def test_evict_keeps_linked_blobs(cache_and_client):
    cache, client, root = cache_and_client
    linked, loose = b"linked" * 100, b"loose" * 100
    s_linked, s_loose = _spec("l", linked, key="kl"), _spec("o", loose, key="ko")
    client.objects[("b", "kl")] = linked
    client.objects[("b", "ko")] = loose
    await cache.materialize(root / "instances" / "sb_1", "u1", [s_linked])
    await cache.ensure_blob("u1", s_loose)
    removed = await cache.evict(max_bytes=1)
    assert removed == 1
    assert cache.blob_path("u1", s_linked.sha256).exists()
    assert not cache.blob_path("u1", s_loose.sha256).exists()


@pytest.mark.parametrize("max_bytes", [0, 10**9])
async def test_unused_blobs_expire_even_below_the_size_cap(cache_and_client, max_bytes):
    """没有实例引用、太久没用的 blob 到时就删；被引用的和刚用过的留着，再用到会重新下载。"""
    cache, client, root = cache_and_client
    linked, stale, fresh = (_spec(n, n.encode() * 50, key=n) for n in ("linked", "stale", "fresh"))
    for spec in (linked, stale, fresh):
        client.objects[("b", spec.key)] = spec.key.encode() * 50
    await cache.materialize(root / "instances" / "sb_1", "u1", [linked])
    for spec in (stale, fresh):
        await cache.ensure_blob("u1", spec)
    day_ago = time.time() - 90_000
    for spec in (linked, stale):
        os.utime(cache.blob_path("u1", spec.sha256), (day_ago, day_ago))
    assert await cache.evict(max_bytes=max_bytes, idle_seconds=0) == 0
    assert await cache.evict(max_bytes=max_bytes, idle_seconds=86_400) == 1
    assert not cache.blob_path("u1", stale.sha256).exists()
    assert cache.blob_path("u1", linked.sha256).exists() and cache.blob_path("u1", fresh.sha256).exists()
    assert (await cache.ensure_blob("u1", stale)).read_bytes() == b"stale" * 50


async def test_repeated_sync_keeps_modified_time(cache_and_client):
    """#70：同步和缓存命中只记访问时间，用户看到的修改时间不变（文件是 blob 的硬链接）。"""
    cache, client, root = cache_and_client
    spec = _spec("a.txt", b"alpha")
    client.objects[(spec.bucket, spec.key)] = b"alpha"
    await cache.materialize(root / "instances" / "sb_1", "u1", [spec])
    seen = root / "instances" / "sb_1" / "inputs" / "a.txt"
    os.utime(seen, (1_000, 1_700_000_000))
    for name in ("sb_1", "sb_1", "sb_2"):
        await cache.materialize(root / "instances" / name, "u1", [spec])
    assert seen.stat().st_mtime == 1_700_000_000
    assert time.time() - seen.stat().st_atime < 60


async def test_modified_at_becomes_file_time(cache_and_client):
    """#70：带 modified_at 就设成文件的修改时间，``ls -t`` 与平台顺序一致；反复同步不变，平台改了时间就跟着改。"""
    cache, client, root = cache_and_client
    old, new = _spec("old.txt", b"old"), _spec("new.txt", b"new!")
    client.objects[("b", old.key)], client.objects[("b", new.key)] = b"old", b"new!"
    specs = [  # 新文件先建链接：顺序只能来自 modified_at
        replace(new, modified_at="2026-12-24T03:15:00.250000Z"),
        replace(old, modified_at="2026-12-01T00:00:00"),  # 没写时区按 UTC
    ]
    inst = root / "instances" / "sb_1"
    for _ in range(3):
        await cache.materialize(inst, "u1", specs)
        times = {p.name: p.stat().st_mtime for p in (inst / "inputs").iterdir()}
        assert times == {
            "new.txt": datetime.fromisoformat("2026-12-24T03:15:00.250000+00:00").timestamp(),
            "old.txt": datetime.fromisoformat("2026-12-01T00:00:00+00:00").timestamp(),
        }
    await cache.materialize(inst, "u1", [replace(old, modified_at="2026-12-25T00:00:00+00:00")])
    assert (inst / "inputs/old.txt").stat().st_mtime == datetime.fromisoformat("2026-12-25T00:00:00+00:00").timestamp()


@pytest.mark.parametrize(
    ("modified_at", "mtime_ns"),
    [
        ("2026-12-23T14:49:32.500000Z", 1_798_037_372_500_000_000),
        ("2026-12-23T14:49:32Z", 1_798_037_372_000_000_000),
    ],
)
async def test_modified_at_with_and_without_microseconds(cache_and_client, modified_at, mtime_ns):
    """#70：平台传来的时间以 Z 结尾，可能带微秒，两种都精确落到文件上。"""
    cache, client, root = cache_and_client
    spec = replace(_spec("a.txt", b"alpha"), modified_at=modified_at)
    client.objects[(spec.bucket, spec.key)] = b"alpha"
    await cache.materialize(root / "instances" / "sb_1", "u1", [spec])
    assert (root / "instances/sb_1/inputs/a.txt").stat().st_mtime_ns == mtime_ns


async def test_unreadable_modified_at_is_ignored(cache_and_client):
    """#70：时间格式不对只忽略时间，文件照常投影、修改时间不动，整份清单不失败。"""
    cache, client, root = cache_and_client
    spec = _spec("a.txt", b"alpha")
    client.objects[(spec.bucket, spec.key)] = b"alpha"
    inst = root / "instances" / "sb_1"
    await cache.materialize(inst, "u1", [replace(spec, modified_at="2026-12-01T00:00:00Z")])
    before = (inst / "inputs/a.txt").stat().st_mtime
    for bad in ("昨天", "", 1766546100, {"at": "x"}):
        result = await cache.materialize(inst, "u1", [replace(spec, modified_at=bad)])
        assert result == {"files": 1, "bytes": 5, "skipped": []}
        assert (inst / "inputs/a.txt").stat().st_mtime == before


async def test_evict_orders_by_last_use_not_modified_time(cache_and_client):
    """#70：淘汰看最近使用（atime）；修改时间再旧，刚用过的也后淘汰。"""
    cache, client, root = cache_and_client
    used, idle = _spec("used", b"u" * 100), _spec("idle", b"i" * 100)
    client.objects[("b", used.key)], client.objects[("b", idle.key)] = b"u" * 100, b"i" * 100
    for spec in (used, idle):
        await cache.ensure_blob("u1", spec)
    os.utime(cache.blob_path("u1", used.sha256), (1_000, 1_000))
    os.utime(cache.blob_path("u1", idle.sha256), (2_000, 2_000))
    await cache.ensure_blob("u1", used)  # 命中缓存
    assert await cache.evict(max_bytes=100, idle_seconds=0) == 1
    assert cache.blob_path("u1", used.sha256).exists() and not cache.blob_path("u1", idle.sha256).exists()


# ── context ─────────────────────────────────────────────────────────────────


class _FakeSidecar:
    def __init__(self, root: Path) -> None:
        self.root = root

    def host_path(self, *parts: str) -> Path:
        return self.root.joinpath(*parts)


def test_write_context_replaces_in_place(tmp_path):
    dirs = InstanceDirs(_FakeSidecar(tmp_path))
    dirs.create("sb_1")
    ctx = dirs.context_dir("sb_1")
    inode = os.stat(ctx).st_ino
    assert dirs.write_context("sb_1", {"README.md": "a", "role/notes.md": "b"}) == ["README.md", "role/notes.md"]
    assert (ctx / "role" / "notes.md").read_text() == "b"
    dirs.write_context("sb_1", {"README.md": "updated"})
    assert (ctx / "README.md").read_text() == "updated"
    assert not (ctx / "role").exists()
    assert os.stat(ctx).st_ino == inode
    assert not [p for p in ctx.iterdir() if p.name.startswith(".ctx-")]


@pytest.mark.parametrize(
    "files",
    [
        {"../escape": "x"},
        {"/abs": "x"},
        {"a": "x", "a/b": "y"},
        {f"f{i}": "x" for i in range(65)},
        {"big": "x" * (1024 * 1024 + 1)},
    ],
)
def test_write_context_rejects(tmp_path, files):
    dirs = InstanceDirs(_FakeSidecar(tmp_path))
    dirs.create("sb_1")
    with pytest.raises(ValueError):
        dirs.write_context("sb_1", files)
    assert not (tmp_path / "escape").exists()


def test_instance_dirs_require_valid_ids(tmp_path):
    dirs = InstanceDirs(_FakeSidecar(tmp_path))
    with pytest.raises(ValueError):
        dirs.path("../x")
    dirs.create("sb_1")
    dirs.create("sb_2")
    assert sorted(dirs.list_ids()) == ["sb_1", "sb_2"]
    dirs.remove("sb_1")
    assert dirs.list_ids() == ["sb_2"]
