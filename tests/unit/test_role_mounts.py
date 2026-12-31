"""角色目录挂载并发、共享引用与失败收尾。"""

import asyncio
import subprocess
import time
from collections import Counter
from pathlib import Path

import pytest

from src.manager.fs_sidecar import _START_MOUNT, RoleMounts
from src.models import RoleMountSpec


def _spec(name: str) -> RoleMountSpec:
    return RoleMountSpec(name, "bucket", f"roles/r1/{name}", "rw")


class FakeSidecar:
    def __init__(self) -> None:
        self.mounted: dict[str, bool] = {}
        self.calls: list[str] = []
        self.started = asyncio.Event()
        self.release = asyncio.Event()
        self.expected_started = 1

    async def mount_status(self) -> dict[str, bool]:
        return dict(self.mounted)

    async def mount(self, spec: RoleMountSpec) -> None:
        self.calls.append(spec.key)
        if len(self.calls) >= self.expected_started:
            self.started.set()
        await self.release.wait()
        self.mounted[spec.key] = True

    async def unmount(self, key: str) -> None:
        self.mounted.pop(key, None)


async def test_independent_mounts_start_in_parallel() -> None:
    sidecar = FakeSidecar()
    sidecar.expected_started = 4
    mounts = RoleMounts(sidecar)
    specs = [_spec(name) for name in ("notes", "skills", "knowledge", "diary")]
    task = asyncio.create_task(mounts.acquire(specs))
    try:
        # 都开始后才放行，保证验证的是并发，而非耗时阈值。
        await asyncio.wait_for(sidecar.started.wait(), timeout=1)
        sidecar.release.set()
        await task
        assert mounts.refs() == {spec.key: 1 for spec in specs}
    finally:
        task.cancel()
        await asyncio.gather(task, return_exceptions=True)


async def test_overlapping_acquires_share_one_mount() -> None:
    sidecar = FakeSidecar()
    mounts = RoleMounts(sidecar)
    spec = _spec("notes")
    first = asyncio.create_task(mounts.acquire([spec]))
    await sidecar.started.wait()
    second = asyncio.create_task(mounts.acquire([spec]))
    await asyncio.sleep(0)
    sidecar.release.set()
    await asyncio.gather(first, second)
    assert Counter(sidecar.calls) == {spec.key: 1}
    assert mounts.refs() == {spec.key: 2}


async def test_mount_concurrency_is_shared_across_acquires() -> None:
    sidecar = FakeSidecar()
    sidecar.expected_started = 4
    mounts = RoleMounts(sidecar)
    specs = [_spec(f"dir{index}") for index in range(8)]
    first = asyncio.create_task(mounts.acquire(specs[:4]))
    second = asyncio.create_task(mounts.acquire(specs[4:]))
    try:
        await asyncio.wait_for(sidecar.started.wait(), timeout=1)
        await asyncio.sleep(0)
        assert len(sidecar.calls) == 4
        sidecar.release.set()
        await asyncio.gather(first, second)
        assert len(sidecar.calls) == 8
    finally:
        first.cancel()
        second.cancel()
        await asyncio.gather(first, second, return_exceptions=True)


async def test_cancellation_releases_already_acquired_references() -> None:
    done = _spec("notes")
    blocked = _spec("skills")
    waiting = asyncio.Event()
    finish_mount = asyncio.Event()

    class CancelSidecar(FakeSidecar):
        async def mount(self, spec: RoleMountSpec) -> None:
            if spec == blocked:
                waiting.set()
                await finish_mount.wait()
            self.mounted[spec.key] = True

    mounts = RoleMounts(CancelSidecar())
    task = asyncio.create_task(mounts.acquire([done, blocked]))
    await asyncio.wait_for(waiting.wait(), timeout=1)
    assert mounts.refs() == {done.key: 1}
    task.cancel()
    finish_mount.set()
    with pytest.raises(asyncio.CancelledError):
        await task
    assert mounts.refs() == {}


async def test_cancelled_inflight_mount_keeps_key_locked_until_mount_finishes() -> None:
    spec = _spec("skills")
    sidecar = FakeSidecar()
    mounts = RoleMounts(sidecar)
    first = asyncio.create_task(mounts.acquire([spec]))
    await asyncio.wait_for(sidecar.started.wait(), timeout=1)
    first.cancel()
    second = asyncio.create_task(mounts.acquire([spec]))
    try:
        await asyncio.sleep(0.05)
        assert sidecar.calls == [spec.key]  # 等在途挂载结束，不能再次创建同一挂载
        sidecar.release.set()
        with pytest.raises(asyncio.CancelledError):
            await first
        await second
        assert sidecar.calls == [spec.key]
        assert mounts.refs() == {spec.key: 1}
    finally:
        sidecar.release.set()
        first.cancel()
        second.cancel()
        await asyncio.gather(first, second, return_exceptions=True)


async def test_failure_releases_other_acquired_references() -> None:
    done = _spec("notes")
    failing = _spec("skills")
    completed = asyncio.Event()

    class FailingSidecar(FakeSidecar):
        async def mount(self, spec: RoleMountSpec) -> None:
            if spec == failing:
                await completed.wait()
                raise RuntimeError("mount failed")
            self.mounted[spec.key] = True
            completed.set()

    mounts = RoleMounts(FailingSidecar())
    with pytest.raises(RuntimeError, match="mount failed"):
        await mounts.acquire([done, failing])
    assert mounts.refs() == {}


def _rclone(calls: list[list[str]]) -> list[str]:
    """执行过的命令里 rclone 自己的那段参数。"""
    call = next(c for c in calls if "rclone" in c)
    return call[call.index("rclone"):]


async def test_sidecar_mount_passes_exclusions_only_for_v2_self(monkeypatch) -> None:
    from unittest.mock import AsyncMock

    from src.manager.fs_sidecar import FsSidecar

    sidecar = FsSidecar.__new__(FsSidecar)
    calls: list[list[str]] = []

    async def exec_(cmd, env=None):
        calls.append(cmd)
        return 0, b"", b""

    sidecar.exec = exec_
    sidecar.mount_status = AsyncMock(side_effect=lambda: {spec.key: True})
    for spec, expect in (
        (RoleMountSpec("self", "b", "roles/r1", "rw", layout_version=2), ["--exclude", "/.cr/**"]),
        (
            RoleMountSpec(
                "self", "b", "roles/r1", "rw", layout_version=2, extra_exclude=("avatar/**",)
            ),
            ["--exclude", "/.cr/**", "--exclude", "/avatar/**"],
        ),
        (RoleMountSpec("diary", "b", "roles/r1/diary", "ro", layout_version=2), []),
        (RoleMountSpec("notes", "b", "roles/r1/notes", "rw"), []),
    ):
        calls.clear()
        await sidecar.mount(spec)
        rclone = _rclone(calls)
        assert rclone[1] == "mount2"
        assert rclone[2] == f"minio:b/{spec.prefix}"
        tail = [a for i, a in enumerate(rclone) if a == "--exclude" or (i and rclone[i - 1] == "--exclude")]
        assert tail == expect
        assert ("--read-only" in rclone) == (spec.mode == "ro")
        # 对象存储不存权限位，chmod +x 不生效：不带执行位的话技能目录里的脚本一律跑不起来（#37）
        assert rclone[rclone.index("--file-perms") + 1] == "0755"


async def test_sidecar_mount_command_is_configurable(monkeypatch) -> None:
    """#75：默认 mount2（扩展属性读取返回不支持，而不是 EIO）；mount 可作回退；其他值拒绝。"""
    from unittest.mock import AsyncMock

    from src.config import settings
    from src.manager.fs_sidecar import FsSidecar

    sidecar = FsSidecar.__new__(FsSidecar)
    calls: list[list[str]] = []

    async def exec_(cmd, env=None):
        calls.append(cmd)
        return 0, b"", b""

    spec = RoleMountSpec("self", "b", "roles/r1", "rw", layout_version=2)
    sidecar.exec = exec_
    sidecar.mount_status = AsyncMock(return_value={spec.key: True})
    assert settings.RCLONE_MOUNT_COMMAND == "mount2"
    for command in ("mount2", "mount"):
        monkeypatch.setattr(settings, "RCLONE_MOUNT_COMMAND", command)
        calls.clear()
        await sidecar.mount(spec)
        assert _rclone(calls)[:2] == ["rclone", command]
    monkeypatch.setattr(settings, "RCLONE_MOUNT_COMMAND", "cmount")
    with pytest.raises(RuntimeError, match="rclone_mount_command"):
        await sidecar.mount(spec)


def _start(log: Path, point: str, *command: str, limit: str = "5") -> subprocess.CompletedProcess[str]:
    return subprocess.run(
        ["timeout", limit, "sh", "-c", _START_MOUNT, "mount", str(log), point, *command],
        capture_output=True, text=True,
    )


def test_start_mount_returns_once_mounted_and_keeps_later_output(tmp_path: Path) -> None:
    log = tmp_path / "rclone.log"
    done = _start(log, "/proc", "sh", "-c", "echo 起步; sleep 0.3; echo 运行中")
    assert (done.returncode, done.stderr) == (0, "")
    time.sleep(0.8)
    assert log.read_text() == "起步\n运行中\n"


def test_start_mount_reports_why_the_process_quit(tmp_path: Path) -> None:
    done = _start(tmp_path / "rclone.log", "/no/such/mount", "sh", "-c", "echo 连不上存储 >&2; exit 3")
    assert done.returncode == 1
    assert "连不上存储" in done.stderr


def test_start_mount_that_never_mounts_is_stopped(tmp_path: Path) -> None:
    alive = tmp_path / "alive"
    done = _start(
        tmp_path / "rclone.log", "/no/such/mount",
        "sh", "-c", f"while :; do touch {alive}; sleep 0.1; done", limit="1",
    )
    assert done.returncode == 124
    time.sleep(0.3)
    alive.unlink()
    time.sleep(0.4)
    assert not alive.exists()
