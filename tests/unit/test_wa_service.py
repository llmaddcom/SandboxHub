"""WorkAreaService 编排：分配 / 复用 / 重建 / 忙碌 / 上限 / 失败回滚 / 释放 / 重启收养 / 对账。

ContainerManager 与 cr-fs 用假实现（不碰 Docker）；工作区与实例目录、inputs 缓存用真实实现落在 tmp。
"""
from __future__ import annotations

import asyncio
import hashlib
import json
from datetime import datetime, timedelta, timezone
from pathlib import Path
from unittest.mock import AsyncMock, MagicMock

import pytest

from src import protocol
from src.computer_policy import ComputerLimits, HostCapacity, InstanceLimits, JobLimits, Quota, Resources
from src.config import settings
from src.manager.container_manager import ContainerManager
from src.manager.fs_sidecar import FsOpError
from src.manager.inputs_cache import InputsCache
from src.manager.netguard import Capabilities, Capability, ImageFeatures
from src.manager.wa_instances import AcquireSpec, WorkAreaError, WorkAreaService
from src.models import (
    LAYOUT_VERSION_LABEL,
    MOUNT_LAYOUT_LABEL,
    ROLE_LABEL,
    SANDBOX_ID_LABEL,
    USER_LABEL,
    V2_LABEL,
    WORK_AREA_LABEL,
    ContainerInfo,
    InputFileSpec,
    ManagedContainer,
    RoleMountSpec,
)

SKILLS = RoleMountSpec("skills", "bkt", "roles/r1/skills/", "ro")
NOTES = RoleMountSpec("notes", "bkt", "roles/r1/notes/", "rw")


class FakeSidecar:
    def __init__(self, root: Path) -> None:
        self.root = root
        self.name = "cr-test-fs"
        self.mounted: dict[str, bool] = {}
        self.mount_calls: list[str] = []
        self.unmount_calls: list[str] = []
        self.ensure = AsyncMock(return_value=False)
        self.running = AsyncMock(return_value=True)
        self.fsops = AsyncMock(return_value={"removed": True})
        self.exec = AsyncMock(return_value=(0, b"", b""))

    def host_path(self, *parts: str) -> Path:
        return self.root.joinpath(*parts)

    @staticmethod
    def container_path(*parts: str) -> str:
        return "/".join(("/srv", *parts))

    async def mount_status(self) -> dict[str, bool]:
        return dict(self.mounted)

    async def mount(self, spec: RoleMountSpec) -> None:
        self.mount_calls.append(spec.key)
        self.mounted[spec.key] = True

    async def unmount(self, key: str) -> None:
        self.unmount_calls.append(key)
        self.mounted.pop(key, None)


class FakeMinio:
    def __init__(self) -> None:
        self.objects: dict[tuple[str, str], bytes] = {}

    def get_object(self, bucket, key):
        data = self.objects[(bucket, key)]

        class R:
            def stream(self, n):
                yield data

            def close(self):
                pass

            def release_conn(self):
                pass

        return R()


def _ok_caps() -> Capabilities:
    items = {name: Capability(True, "ok") for name in Capabilities.REQUIRED}
    items.update(image_code=Capability(True), image_ubuntu=Capability(True))
    return Capabilities(items=items, checked_at=datetime.now(tz=timezone.utc))


@pytest.fixture
def env(tmp_path, monkeypatch):
    monkeypatch.setattr(settings, "WORK_AREA_ENABLED", True)
    monkeypatch.setattr(settings, "ORPHAN_GRACE_SECONDS", 60)
    # 宿主天花板全不封顶，只看请求值；默认天花板的行为由专门的用例设置
    for name in ("HOST_MAX_INSTANCES", "HOST_CEILING_CPUS", "HOST_CEILING_MEMORY_MB", "HOST_CEILING_PIDS", "HOST_CEILING_SHM_MB"):
        monkeypatch.setattr(settings, name, 0)
    monkeypatch.setattr(settings, "HOST_DEFAULT_SHM_MB", 2048)
    manager = MagicMock()
    manager.ensure_wa_networks = AsyncMock()
    manager.ensure_wa_gateway = AsyncMock(return_value=False)
    manager.list_managed = AsyncMock(return_value=[])
    manager.is_healthy = AsyncMock(return_value=True)
    manager.remove_container = AsyncMock()
    manager.stop_wa_container = AsyncMock()
    manager.switch_wa_network = AsyncMock()
    # 宿主能力读不出：不按它截断
    manager.host_capacity = AsyncMock(return_value=HostCapacity(cpus=0.0, memory_mb=0, pids=0))
    counter = {"n": 0}

    async def run_wa_container(**kwargs):
        counter["n"] += 1
        return ContainerInfo(
            container_id=f"cid{counter['n']}",
            container_name=f"cr-wa-code-{counter['n']}",
            container_ip=f"172.30.0.{10 + counter['n']}",
            sandbox_type=kwargs["sandbox_type"],
            network=kwargs["network"],
        )

    manager.run_wa_container = AsyncMock(side_effect=run_wa_container)
    sidecar = FakeSidecar(tmp_path)
    minio = FakeMinio()
    service = WorkAreaService(manager, sidecar, inputs=InputsCache(tmp_path, client_factory=lambda: minio))
    service.selftest.result = _ok_caps()
    service.netguard.apply = AsyncMock()
    service.activity = AsyncMock(return_value={"known": True, "idle": True})
    return service, manager, sidecar, minio


def _spec(wa="wa1", user="u1", role="r1", **kw) -> AcquireSpec:
    return AcquireSpec(work_area_id=wa, user_id=user, role_id=role, **kw)


def _input(minio: FakeMinio, path: str, data: bytes) -> InputFileSpec:
    spec = InputFileSpec(path, "bkt", f"userspace/u1/{path}", hashlib.sha256(data).hexdigest(), len(data))
    minio.objects[("bkt", spec.key)] = data
    return spec


# ── 分配 ────────────────────────────────────────────────────────────────────


async def test_acquire_creates_instance_with_adr_layout(env):
    service, manager, sidecar, minio = env
    spec = _spec(mounts=[SKILLS, NOTES], inputs=[_input(minio, "a.txt", b"A")], context={"README.md": "hi"})
    instance, reused = await service.acquire(spec)
    assert reused is False and instance.status == "ready" and instance.mounts_held
    kwargs = manager.run_wa_container.await_args.kwargs
    binds = {b.target: b for b in kwargs["binds"]}
    assert set(binds) == {
        "/workspace",
        "/workspace/work", "/workspace/inputs", "/workspace/context",
        "/workspace/role/skills", "/workspace/role/notes",
    }
    assert binds["/workspace"].read_only
    assert list(binds)[0] == "/workspace"
    assert not binds["/workspace/work"].read_only
    assert binds["/workspace/inputs"].read_only and binds["/workspace/context"].read_only
    assert binds["/workspace/role/skills"].read_only and binds["/workspace/role/skills"].propagation == "rslave"
    assert not binds["/workspace/role/notes"].read_only
    assert binds["/workspace/work"].source == str(sidecar.root / "work-areas" / "wa1" / "work")
    assert kwargs["network"] == settings.wa_network and kwargs["api_token"] == instance.api_token
    assert json.loads(json.dumps(kwargs["mount_layout"]))[0]["name"] == "skills"
    assert sorted(sidecar.mount_calls) == sorted([SKILLS.key, NOTES.key])
    inst_dir = sidecar.root / "instances" / instance.sandbox_id
    assert not (inst_dir / "root" / "deliverables").exists()
    assert (inst_dir / "inputs" / "a.txt").read_bytes() == b"A"
    assert (inst_dir / "context" / "README.md").read_text() == "hi"
    report = service.effective_report(instance)
    assert report["cwd"] == "/workspace/work" and report["inputs"] == {"files": 1, "skipped": []}
    assert "/workspace/deliverables" not in {mount["target"] for mount in report["mounts"]}
    assert report["isolation"]["privileged"] is False and report["isolation"]["storage_credentials"] is False


async def test_acquire_deny_mode_uses_isolated_network(env):
    service, manager, _, _ = env
    await service.acquire(_spec(network_mode="deny"))
    assert manager.run_wa_container.await_args.kwargs["network"] == settings.wa_network_isolated


async def test_cancel_during_mount_discards_work_area_reservation(env):
    service, manager, sidecar, _ = env
    started, finish = asyncio.Event(), asyncio.Event()
    original_mount = sidecar.mount

    async def delayed_mount(spec):
        started.set()
        await finish.wait()
        await original_mount(spec)

    sidecar.mount = delayed_mount
    task = asyncio.create_task(service.acquire(_spec(mounts=[SKILLS])))
    try:
        await asyncio.wait_for(started.wait(), 1)
        (instance,) = service.registry.list_all()
        task.cancel()
        finish.set()
        with pytest.raises(asyncio.CancelledError):
            await task
        assert service.registry.list_all() == []
        assert service.mounts.refs() == {}
        assert not (sidecar.root / "instances" / instance.sandbox_id).exists()
        manager.run_wa_container.assert_not_awaited()
    finally:
        finish.set()
        task.cancel()
        await asyncio.gather(task, return_exceptions=True)


async def test_reuse_same_shape_updates_views_in_place(env):
    service, manager, sidecar, minio = env
    first, _ = await service.acquire(_spec(mounts=[SKILLS], inputs=[_input(minio, "a.txt", b"A")]))
    second, reused = await service.acquire(
        _spec(mounts=[SKILLS], inputs=[_input(minio, "b.txt", b"B")], session_id="s2", turn_id="t2")
    )
    assert reused and second is first and manager.run_wa_container.await_count == 1
    view = sidecar.root / "instances" / first.sandbox_id / "inputs"
    assert sorted(p.name for p in view.iterdir()) == ["b.txt"]
    assert first.session_id == "s2" and first.turn_id == "t2"
    assert service.mounts.refs() == {SKILLS.key: 1}  # 复用不重复取引用


async def test_reuse_keeps_views_when_inputs_omitted(env):
    service, _, sidecar, minio = env
    first, _ = await service.acquire(_spec(inputs=[_input(minio, "a.txt", b"A")]))
    await service.acquire(_spec(inputs=None))
    assert (sidecar.root / "instances" / first.sandbox_id / "inputs" / "a.txt").exists()


async def test_shape_change_rebuilds_when_idle(env):
    service, manager, sidecar, _ = env
    first, _ = await service.acquire(_spec(mounts=[SKILLS]))
    second, reused = await service.acquire(_spec(mounts=[SKILLS, NOTES]))
    assert not reused and second.sandbox_id != first.sandbox_id
    manager.remove_container.assert_any_await(first.container_info.container_id)
    assert service.mounts.refs() == {SKILLS.key: 1, NOTES.key: 1}
    assert not (sidecar.root / "instances" / first.sandbox_id).exists()
    assert (sidecar.root / "work-areas" / "wa1" / "work").is_dir()  # 工作区保留


async def test_shape_change_busy_returns_409_and_keeps_instance(env):
    service, manager, _, _ = env
    first, _ = await service.acquire(_spec(sandbox_type="code"))
    service.activity.return_value = {"known": True, "idle": False, "running_jobs": 1}
    with pytest.raises(WorkAreaError) as ei:
        await service.acquire(_spec(sandbox_type="ubuntu"))
    assert ei.value.status == 409 and ei.value.reason == "instance_busy"
    assert ei.value.extra["holders"][0]["sandbox_id"] == first.sandbox_id
    assert ei.value.extra["holders"][0]["activity"]["running_jobs"] == 1
    assert service.registry.get(first.sandbox_id) is first
    manager.remove_container.assert_not_awaited()


async def test_unhealthy_instance_is_rebuilt(env):
    service, manager, _, _ = env
    first, _ = await service.acquire(_spec())
    manager.is_healthy.return_value = False
    second, reused = await service.acquire(_spec())
    assert not reused and second.sandbox_id != first.sandbox_id


async def test_dead_mount_on_reuse_rebuilds(env):
    service, manager, sidecar, _ = env
    first, _ = await service.acquire(_spec(mounts=[SKILLS]))
    sidecar.mounted[SKILLS.key] = False  # rclone 退出
    second, reused = await service.acquire(_spec(mounts=[SKILLS]))
    assert not reused and second.sandbox_id != first.sandbox_id
    assert sidecar.unmount_calls == [SKILLS.key] and sidecar.mount_calls.count(SKILLS.key) == 2


async def test_unacceptable_inputs_do_not_fail_the_instance(env):
    """#133：一个超长文件名、一条超长路径都不让实例创建失败；被跳过的条目出现在生效报告里。"""
    service, _, sidecar, minio = env
    long_name = "uploads/" + "长" * 80 + ".txt"  # 文件名 244 字节，合法
    deep = "/".join(f"{i:02d}" + "深" * 82 for i in range(17)) + "/deep.txt"
    instance, reused = await service.acquire(
        _spec(inputs=[_input(minio, "a.txt", b"A"), _input(minio, long_name, b"L"), _input(minio, deep, b"D")])
    )
    assert not reused
    view = sidecar.root / "instances" / instance.sandbox_id / "inputs"
    assert (view / "a.txt").read_bytes() == b"A" and (view / long_name).read_bytes() == b"L"
    report = service.effective_report(instance)["inputs"]
    assert report["files"] == 2
    assert [(item["path"], item["reason"]) for item in report["skipped"]] == [(deep, "path_too_long")]

    # 后端清单不变时不再发 inputs：复用的回应照样报出被跳过的条目
    again, reused = await service.acquire(_spec())
    assert reused and service.effective_report(again)["inputs"] == report

    result = await service.update_inputs(instance.sandbox_id, [_input(minio, "a.txt", b"A")])
    assert result["skipped"] == [] and service.effective_report(instance)["inputs"] == {"files": 1, "skipped": []}


async def test_create_failure_message_has_no_host_path(env):
    """#133：实例创建失败的错误信息不带宿主绝对路径。"""
    service, manager, sidecar, _ = env
    host_file = sidecar.root / "instances" / "sb_x" / "inputs" / "f"
    manager.run_wa_container = AsyncMock(
        side_effect=OSError(28, "No space left on device", str(sidecar.root / "inputs-cache" / "u1" / "x"), None, str(host_file))
    )
    with pytest.raises(WorkAreaError) as ei:
        await service.acquire(_spec())
    assert ei.value.reason == "instance_start_failed"
    assert str(sidecar.root) not in ei.value.message and "No space left on device" in ei.value.message

    manager.run_wa_container = AsyncMock(side_effect=RuntimeError(f"bind source {host_file} missing"))
    with pytest.raises(WorkAreaError) as ei:
        await service.acquire(_spec())
    assert str(sidecar.root) not in ei.value.message and "missing" in ei.value.message


async def test_inputs_failure_on_reuse_keeps_instance(env):
    service, manager, _, minio = env
    first, _ = await service.acquire(_spec())
    bad = InputFileSpec("x.txt", "bkt", "missing", "b" * 64, 3)
    with pytest.raises(WorkAreaError) as ei:
        await service.acquire(_spec(inputs=[bad]))
    assert ei.value.status == 422 and ei.value.reason == "inputs_unavailable"
    assert service.registry.get(first.sandbox_id) is first
    manager.remove_container.assert_not_awaited()


async def test_owner_mismatch_is_rejected(env):
    service, _, _, _ = env
    await service.acquire(_spec(user="u1"))
    with pytest.raises(WorkAreaError) as ei:
        await service.acquire(_spec(user="u2"))
    assert ei.value.status == 409 and ei.value.reason == "work_area_owner_mismatch"


async def test_limits_return_holders(env):
    """配额随请求下发（#111）：每数字人 / 每用户超限 409 附占用者。"""
    service, _, _, _ = env
    quota = ComputerLimits(quota=Quota(max_per_role=2, max_per_user=4))
    await service.acquire(_spec(wa="wa1", limits=quota))
    await service.acquire(_spec(wa="wa2", limits=quota))
    with pytest.raises(WorkAreaError) as ei:
        await service.acquire(_spec(wa="wa3", limits=quota))
    assert ei.value.status == 409 and ei.value.reason == "role_limit"
    assert {h["work_area_id"] for h in ei.value.extra["holders"]} == {"wa1", "wa2"}
    await service.acquire(_spec(wa="wa4", role="r2", limits=quota))
    await service.acquire(_spec(wa="wa5", role="r3", limits=quota))
    with pytest.raises(WorkAreaError) as ei:
        await service.acquire(_spec(wa="wa6", role="r4", limits=quota))
    assert ei.value.reason == "user_limit" and ei.value.extra["limit"] == 4
    # 不带配额（旧后端）= 不限
    await service.acquire(_spec(wa="wa7", role="r4"))


async def test_selftest_failure_refuses_without_fallback(env):
    service, manager, _, _ = env
    service.selftest.result.items["isolation_storage"] = Capability(False, "minio reachable")
    with pytest.raises(WorkAreaError) as ei:
        await service.acquire(_spec())
    assert ei.value.status == 503 and ei.value.reason == "isolation_unavailable"
    assert "isolation_storage" in ei.value.extra["failing"]
    manager.run_wa_container.assert_not_awaited()


async def test_selftest_pending_refuses(env):
    service, _, _, _ = env
    service.selftest.result = Capabilities()
    with pytest.raises(WorkAreaError) as ei:
        await service.acquire(_spec())
    assert ei.value.extra["failing"] == ["selftest_pending"]


def test_capabilities_add_procs_and_engines_without_changing_existing_fields(env):
    service, _, _, _ = env
    caps = service.selftest.result
    before = service.capabilities()
    caps.images = {"code": ImageFeatures(procs=True, engines={"pi": "1.4.0", "dsh": "0.2.1-rc.3", "codex": "2.5.0", "claude-code": "0.101.0"})}
    data = service.capabilities()
    assert data["procs"] == {"ubuntu": False, "code": True}
    assert data["engines"] == {"ubuntu": {}, "code": {"pi": "1.4.0", "dsh": "0.2.1-rc.3", "codex": "2.5.0", "claude-code": "0.101.0"}}
    unchanged = {k: v for k, v in data.items() if k not in ("procs", "engines")}
    assert unchanged == {k: v for k, v in before.items() if k not in ("procs", "engines")}
    for key in ("ok", "checked_at", "failing", "items", "sandbox_types", "layout_version", "cwd", "limits", "instances"):
        assert key in data


async def test_create_failure_rolls_back(env):
    service, manager, sidecar, _ = env
    manager.run_wa_container.side_effect = RuntimeError("boom")
    with pytest.raises(WorkAreaError) as ei:
        await service.acquire(_spec(mounts=[SKILLS]))
    assert ei.value.status == 503 and ei.value.reason == "instance_start_failed"
    assert service.registry.list_all() == []
    assert service.mounts.refs() == {}
    assert list((sidecar.root / "instances").iterdir()) == []


# ── 释放 / 删除 ─────────────────────────────────────────────────────────────


async def test_release_destroys_container_and_keeps_work_area(env):
    service, manager, sidecar, _ = env
    instance, _ = await service.acquire(_spec(mounts=[SKILLS]))
    (sidecar.root / "work-areas" / "wa1" / "work" / "keep.txt").write_text("x")
    await service.release(instance.sandbox_id)
    manager.remove_container.assert_awaited_with(instance.container_info.container_id)
    assert service.registry.list_all() == [] and service.mounts.refs() == {}
    assert (sidecar.root / "work-areas" / "wa1" / "work" / "keep.txt").exists()
    with pytest.raises(WorkAreaError) as ei:
        await service.release(instance.sandbox_id)
    assert ei.value.status == 404


async def test_shared_mount_refcount_and_grace_sweep(env):
    service, _, sidecar, _ = env
    a, _ = await service.acquire(_spec(wa="wa1", mounts=[SKILLS]))
    b, _ = await service.acquire(_spec(wa="wa2", mounts=[SKILLS]))
    assert sidecar.mount_calls == [SKILLS.key] and service.mounts.refs() == {SKILLS.key: 2}
    await service.release(a.sandbox_id)
    assert await service.mounts.sweep(0) == []  # 仍被 b 引用
    await service.release(b.sandbox_id)
    assert await service.mounts.sweep(3600) == []  # 宽限期内不卸
    assert await service.mounts.sweep(0) == [SKILLS.key]


async def test_delete_work_area(env):
    service, manager, sidecar, _ = env
    instance, _ = await service.acquire(_spec())
    with pytest.raises(WorkAreaError) as ei:
        await service.delete_work_area("wa1")
    assert ei.value.reason == "work_area_in_use"
    assert await service.delete_work_area("wa1", force=True) == {"removed": True}
    sidecar.fsops.assert_awaited_with("rmwa", "wa1")
    assert service.registry.list_all() == []


async def test_update_inputs_and_context(env):
    service, _, sidecar, minio = env
    instance, _ = await service.acquire(_spec())
    result = await service.update_inputs(instance.sandbox_id, [_input(minio, "n.txt", b"N")])
    assert result["files"] == 1
    assert await service.update_context(instance.sandbox_id, {"a.md": "x"}) == (["a.md"], [])
    with pytest.raises(WorkAreaError) as ei:
        await service.update_context(instance.sandbox_id, {"../x": "y"})
    assert ei.value.reason == "invalid_context"


async def test_apply_network_all_switches_matching_instances(env):
    service, manager, _, _ = env
    mine, _ = await service.acquire(_spec("wa1"))
    other, _ = await service.acquire(_spec("wa2", role="r2"))
    already, _ = await service.acquire(_spec("wa3", network_mode="deny"))
    manager.switch_wa_network.reset_mock()

    switched, failed = await service.apply_network_all("deny", role_id="r1")

    assert [s["sandbox_id"] for s in switched] == [mine.sandbox_id]
    assert failed == [] and mine.network_mode == "deny" and other.network_mode == "allow"
    assert manager.switch_wa_network.await_count == 1
    assert already.network_mode == "deny"

    manager.switch_wa_network.side_effect = RuntimeError("boom")
    switched, failed = await service.apply_network_all("allow")
    assert switched == []
    assert {f["sandbox_id"] for f in failed} == {mine.sandbox_id, already.sandbox_id}
    assert service.registry.get(mine.sandbox_id) is mine  # 切网失败不销毁实例


async def test_usage_reports_bytes_only(env):
    """软上限归平台（#111）：Hub 只报用量，不再带 soft_cap_bytes / over_soft_cap（旧后端缺键按 0 = 不限）。"""
    service, _, sidecar, _ = env
    sidecar.fsops.return_value = {"exists": True, "bytes": 12, "files": 1}
    usage = await service.work_areas.usage("wa1", fresh=True)
    assert usage == {"exists": True, "bytes": 12, "files": 1, "cached": False}
    usage = await service.work_areas.usage("wa1")
    assert usage["cached"] is True and "soft_cap_bytes" not in usage and "over_soft_cap" not in usage


# ── 重启收养 / 对账 ─────────────────────────────────────────────────────────


# 不下发电脑策略时实例实际在用的值（shm 取宿主默认 2048）
UNSENT = InstanceLimits(Resources(shm_mb=2048), JobLimits())


def _managed(
    sid: str, wa: str, *, mounts=(SKILLS,), status="running", token="tok", age=3600, limits=UNSENT
) -> ManagedContainer:
    layout = [
        {
            "name": m.name, "bucket": m.bucket, "prefix": m.prefix, "mode": m.mode,
            **({"exclude": list(m.extra_exclude)} if m.extra_exclude else {}),
            **({"target": m.explicit_target} if m.explicit_target else {}),
        }
        for m in mounts
    ]
    return ManagedContainer(
        container_id=f"c-{sid}",
        container_name=f"cr-wa-code-{sid}",
        status=status,
        sandbox_type="code",
        mounted=False,
        created_at=datetime.now(tz=timezone.utc) - timedelta(seconds=age),
        container_ip="172.30.0.50" if status == "running" else "",
        network=settings.wa_network,
        labels={
            V2_LABEL: "true", SANDBOX_ID_LABEL: sid, WORK_AREA_LABEL: wa, USER_LABEL: "u1", ROLE_LABEL: "r1",
            MOUNT_LAYOUT_LABEL: json.dumps(layout),
        },
        api_token=token,
        limits=limits,
    )


async def test_startup_adopts_live_instances_and_restores_refs(env):
    service, manager, sidecar, _ = env
    sidecar.mounted[SKILLS.key] = True
    (sidecar.root / "instances" / "sb_stale").mkdir(parents=True)
    manager.list_managed.return_value = [
        _managed("sb_a", "wa1"),
        _managed("sb_b", "wa2", token=""),  # 缺 token：不能代理，清理
        _managed("sb_c", "wa3", status="exited"),
    ]
    await service.startup()
    assert service.started
    assert [r.sandbox_id for r in service.registry.list_all()] == ["sb_a"]
    adopted = service.registry.get("sb_a")
    assert adopted.mounts_held and adopted.api_token == "tok" and adopted.mounts == (SKILLS,)
    assert service.mounts.refs() == {SKILLS.key: 1}
    removed = {c.args[0] for c in manager.remove_container.await_args_list}
    assert removed == {"c-sb_b", "c-sb_c"}
    assert not (sidecar.root / "instances" / "sb_stale").exists()


async def test_startup_drops_instances_when_mounts_lost(env):
    service, manager, sidecar, _ = env
    sidecar.ensure.return_value = True  # cr-fs 刚重建
    manager.list_managed.return_value = [_managed("sb_a", "wa1")]
    await service.startup()
    assert service.registry.list_all() == []
    manager.remove_container.assert_awaited_with("c-sb_a")


async def test_startup_failure_keeps_v2_disabled(env):
    service, manager, _, _ = env
    manager.ensure_wa_networks.side_effect = RuntimeError("icc enabled")
    await service.startup()
    assert service.started is False


async def test_reconcile_discards_gone_ttl_and_orphans(env, monkeypatch):
    service, manager, sidecar, _ = env
    service.run_selftest = AsyncMock()
    await service.startup()
    gone, _ = await service.acquire(_spec(wa="wa1"))
    stale, _ = await service.acquire(_spec(wa="wa2"))
    stale.last_active_at = datetime.now(tz=timezone.utc) - timedelta(days=2)
    monkeypatch.setattr(settings, "WORK_AREA_IDLE_BACKSTOP_TTL", 86400)
    live = [
        _managed(stale.sandbox_id, "wa2", mounts=()),
        _managed("sb_orphan", "wa9", mounts=()),
        _managed("sb_young", "wa8", mounts=(), age=5),
        _managed("sb_dead", "wa7", mounts=(), status="exited"),
    ]
    live[0].container_id = stale.container_info.container_id
    manager.list_managed.return_value = live
    manager.remove_container.reset_mock()
    await service.reconcile_once()
    assert service.registry.list_all() == []  # gone：容器不在；stale：超过兜底 TTL
    removed = {c.args[0] for c in manager.remove_container.await_args_list}
    assert {"c-sb_orphan", "c-sb_dead", stale.container_info.container_id} <= removed
    assert "c-sb_young" not in removed  # 孤儿宽限期内不动


async def test_startup_list_failure_keeps_dirs_and_recovers_next_round(env):
    """启动时列不出容器：实例目录不删、不算启动成功；下一轮对账列得出来就接回。"""
    service, manager, sidecar, _ = env
    service.run_selftest = AsyncMock()
    sidecar.mounted[SKILLS.key] = True
    live_dir = sidecar.root / "instances" / "sb_a"
    live_dir.mkdir(parents=True)
    manager.list_managed.side_effect = RuntimeError("Docker unavailable")
    await service.startup()
    assert service.started is False and live_dir.exists()
    await service.reconcile_once()  # 还是列不出来：继续等，不动任何东西
    assert service.started is False and live_dir.exists()
    manager.remove_container.assert_not_awaited()

    manager.list_managed.side_effect = None
    manager.list_managed.return_value = [_managed("sb_a", "wa1")]
    await service.reconcile_once()
    assert service.started and live_dir.exists()
    assert [r.sandbox_id for r in service.registry.list_all()] == ["sb_a"]
    manager.remove_container.assert_not_awaited()


async def test_startup_list_failure_does_not_lose_mounts_lost_signal(env):
    """cr-fs 刚重建的信号只报一次：先列容器再确保 cr-fs，重试时才知道旧挂载已经失效。"""
    service, manager, sidecar, _ = env
    service.run_selftest = AsyncMock()
    sidecar.ensure.side_effect = [True, False]
    manager.list_managed.side_effect = RuntimeError("Docker unavailable")
    await service.startup()
    manager.list_managed.side_effect = None
    manager.list_managed.return_value = [_managed("sb_a", "wa1", mounts=())]
    await service.reconcile_once()
    assert service.started and service.registry.list_all() == []
    manager.remove_container.assert_awaited_with("c-sb_a")


async def test_reconcile_list_failure_keeps_every_instance(env):
    service, manager, sidecar, _ = env
    service.run_selftest = AsyncMock()
    await service.startup()
    kept, _ = await service.acquire(_spec(wa="wa1"))
    gone, _ = await service.acquire(_spec(wa="wa2"))
    # 接上真实的列举：Docker 报错要原样传上来，不能变成空清单
    real = ContainerManager.__new__(ContainerManager)
    real._docker = MagicMock()
    real._docker.containers.list.side_effect = RuntimeError("Docker unavailable")
    listing, manager.list_managed = manager.list_managed, real.list_managed
    with pytest.raises(RuntimeError, match="Docker unavailable"):
        await service.reconcile_once()
    assert service.registry.list_ready() == [kept, gone]
    manager.remove_container.assert_not_awaited()

    live = _managed(kept.sandbox_id, "wa1", mounts=())
    live.container_id = kept.container_info.container_id
    manager.list_managed = listing
    manager.list_managed.return_value = [live]  # wa2 的容器这时真的没了
    await service.reconcile_once()
    assert service.registry.list_all() == [kept]


async def test_reconcile_ignores_instances_that_change_while_listing(env):
    """列容器期间才就绪的实例不当成消失；期间已释放的不再清一遍，免得清到同工作区的新实例。"""
    service, manager, _, _ = env
    service.run_selftest = AsyncMock()
    await service.startup()
    released, _ = await service.acquire(_spec(wa="wa1"))
    created = []

    async def list_managed():
        await service.release(released.sandbox_id)
        created.append((await service.acquire(_spec(wa="wa1")))[0])
        return []

    manager.list_managed = AsyncMock(side_effect=list_managed)
    service._discard = AsyncMock(wraps=service._discard)
    await service.reconcile_once()
    assert service.registry.list_ready() == created
    assert [c.args[1] for c in service._discard.await_args_list] == ["release"]


async def test_reconcile_fs_restart_discards_everything(env):
    service, manager, sidecar, _ = env
    service.run_selftest = AsyncMock()
    await service.startup()
    instance, _ = await service.acquire(_spec(mounts=[SKILLS]))
    sidecar.ensure.return_value = True
    manager.list_managed.return_value = []
    await service.reconcile_once()
    assert service.registry.list_all() == [] and service.mounts.refs() == {}


async def test_fs_errors_surface_from_reads(env):
    service, _, sidecar, _ = env
    sidecar.fsops.side_effect = FsOpError(3, "missing")
    with pytest.raises(FsOpError) as ei:
        await service.work_areas.usage("wa1", fresh=True)
    assert ei.value.not_found


async def test_quiesce_is_idempotent_preserves_work_area_and_allows_release(env):
    service, manager, sidecar, _ = env
    instance, _ = await service.acquire(_spec())
    await service.quiesce(instance.sandbox_id)
    await service.quiesce(instance.sandbox_id)
    assert instance.status == "quiesced"
    with pytest.raises(WorkAreaError): service.get(instance.sandbox_id)
    await service.release(instance.sandbox_id)
    assert service.registry.list_all() == []
    manager.remove_container.assert_awaited_once()
    assert service.work_areas.host_dir(instance.work_area_id).exists()


async def test_acquire_rebuilds_quiesced_instance(env):
    service, manager, _, _ = env
    one, _ = await service.acquire(_spec())
    await service.quiesce(one.sandbox_id)
    two, reused = await service.acquire(_spec())
    assert not reused and two.sandbox_id != one.sandbox_id


async def test_reused_instance_restores_latest_execution_origin(env):
    service, _, _, _ = env
    instance, _ = await service.acquire(_spec(session_id='s-old', turn_id='t-old'))
    await service.acquire(_spec(session_id='s-later', turn_id='t-later'))
    instance.session_id, instance.turn_id = 's-old', 't-old'
    service._restore_origin(instance)
    assert (instance.session_id, instance.turn_id) == ('s-later', 't-later')
    assert (service.dirs.path(instance.sandbox_id)/'origin.json').stat().st_mode & 0o777 == 0o600


@pytest.mark.parametrize('failure', ['missing', 'corrupt', 'foreign-owner'])
async def test_unknown_execution_origin_does_not_guess_from_old_labels(env, failure):
    service, _, _, _ = env
    instance, _ = await service.acquire(_spec(session_id='s-old', turn_id='t-old'))
    path = service.dirs.path(instance.sandbox_id)/'origin.json'
    if failure == 'missing':
        path.unlink()
    elif failure == 'corrupt':
        path.write_text('{')
    else:
        value = json.loads(path.read_text())
        value['user_id'] = 'other'
        path.write_text(json.dumps(value))
    service._restore_origin(instance)
    assert instance.session_id == instance.turn_id == ''


# ── 布局 v2（#71）────────────────────────────────────────────────────────────

SELF = RoleMountSpec("self", "bkt", "roles/r1", "rw", layout_version=2)
DIARY = RoleMountSpec("diary", "bkt", "roles/r1/diary", "ro", layout_version=2)
AGENTS = {"AGENTS.md": "# 盘说明\n"}


def _v2spec(wa="wa1", **kw) -> AcquireSpec:
    kw.setdefault("mounts", [SELF, DIARY])
    return _spec(wa, layout_version=2, **kw)


async def test_acquire_v2_binds_five_roots(env):
    service, manager, sidecar, minio = env
    spec = _v2spec(
        inputs=[_input(minio, "deliverables/r.md", b"R")],
        context={"env/INDEX.md": "env", "tools/INDEX.md": "tools"},
        workspace_files=AGENTS,
    )
    instance, reused = await service.acquire(spec)
    assert reused is False and instance.layout_version == 2
    kwargs = manager.run_wa_container.await_args.kwargs
    assert kwargs["layout_version"] == 2
    binds = {b.target: b for b in kwargs["binds"]}
    assert list(binds) == [
        "/workspace", "/workspace/AGENTS.md",
        "/mnt/drive", "/opt/cr", "/self", "/self/diary",
    ]
    work = sidecar.root / "work-areas" / "wa1"
    assert binds["/workspace"].source == str(work / "work") and not binds["/workspace"].read_only
    assert not (work / "deliverables").exists()
    assert not (work / "work" / "deliverables").exists()
    assert binds["/workspace/AGENTS.md"].read_only
    assert binds["/mnt/drive"].read_only and binds["/opt/cr"].read_only
    assert not binds["/self"].read_only and binds["/self"].propagation == "rslave"
    assert binds["/self/diary"].read_only and binds["/self/diary"].propagation == "rslave"
    inst_dir = sidecar.root / "instances" / instance.sandbox_id
    assert not (inst_dir / "root").exists()  # v2 没有只读骨架
    assert (inst_dir / "workspace-files" / "AGENTS.md").read_text() == "# 盘说明\n"
    assert (inst_dir / "inputs" / "deliverables" / "r.md").read_bytes() == b"R"
    assert (inst_dir / "context" / "env" / "INDEX.md").read_text() == "env"
    report = service.effective_report(instance)
    assert report["layout_version"] == 2 and report["cwd"] == "/workspace"
    targets = {m["target"]: m for m in report["mounts"]}
    assert targets["/self"]["exclude"] == ["/.cr/**"] and targets["/self/diary"]["mode"] == "ro"
    assert targets["/workspace"]["mode"] == "rw" and targets["/opt/cr"]["source"] == "context"
    assert "/workspace/deliverables" not in targets
    assert report["workspace_files"] == {"files": ["AGENTS.md"]}
    assert report["context"] == {"files": ["env/INDEX.md", "tools/INDEX.md"]}


async def test_acquire_v2_without_workspace_files_binds_empty_files(env):
    service, manager, sidecar, _ = env
    instance, _ = await service.acquire(_v2spec(mounts=[]))
    files = sidecar.root / "instances" / instance.sandbox_id / "workspace-files"
    assert (files / "AGENTS.md").read_bytes() == b"" and not (files / "CLAUDE.md").exists()
    assert service.effective_report(instance)["workspace_files"] == {"files": []}


async def test_workspace_files_update_in_place_keeps_inode(env):
    service, _, sidecar, _ = env
    instance, _ = await service.acquire(_v2spec(workspace_files=AGENTS))
    agents = sidecar.root / "instances" / instance.sandbox_id / "workspace-files" / "AGENTS.md"
    inode = agents.stat().st_ino
    files, extra = await service.update_context(instance.sandbox_id, None, {"AGENTS.md": "v2"})
    assert files == [] and extra == ["AGENTS.md"]
    assert agents.read_text() == "v2" and agents.stat().st_ino == inode
    # 整组替换：没给的白名单文件清空
    files, extra = await service.update_context(instance.sandbox_id, None, {})
    assert extra == [] and agents.read_bytes() == b"" and agents.stat().st_ino == inode
    # CLAUDE.md 已不在白名单（#99）
    with pytest.raises(WorkAreaError) as ei:
        await service.update_context(instance.sandbox_id, None, {"CLAUDE.md": "@AGENTS.md"})
    assert ei.value.reason == "invalid_workspace_files"
    # 复用时同样就地更新
    again, reused = await service.acquire(_v2spec(workspace_files={"AGENTS.md": "v3"}))
    assert reused and again is instance and agents.read_text() == "v3" and agents.stat().st_ino == inode
    with pytest.raises(WorkAreaError) as ei:
        await service.update_context(instance.sandbox_id, None, {"README.md": "x"})
    assert ei.value.reason == "invalid_workspace_files"
    assert agents.read_text() == "v3"


async def test_v1_instance_rejects_workspace_files(env):
    service, _, _, _ = env
    instance, _ = await service.acquire(_spec())
    with pytest.raises(WorkAreaError) as ei:
        await service.update_context(instance.sandbox_id, {"a.md": "x"}, {"AGENTS.md": "x"})
    assert ei.value.reason == "workspace_files_unsupported"


async def test_layouts_never_share_an_instance(env):
    service, manager, _, _ = env
    v1, _ = await service.acquire(_spec(mounts=[]))
    v2, reused = await service.acquire(_v2spec(mounts=[]))
    assert reused is False and v2.sandbox_id != v1.sandbox_id and v2.layout_version == 2
    manager.remove_container.assert_awaited_with(v1.container_info.container_id)
    back, reused = await service.acquire(_spec(mounts=[]))
    assert reused is False and back.layout_version == 1


async def test_layout_change_busy_returns_409(env):
    service, _, _, _ = env
    await service.acquire(_spec(mounts=[]))
    service.activity.return_value = {"known": True, "idle": False}
    with pytest.raises(WorkAreaError) as ei:
        await service.acquire(_v2spec(mounts=[]))
    assert ei.value.status == 409 and ei.value.reason == "instance_busy"


async def test_v2_moves_aside_tenant_entries_that_block_mountpoints(env):
    service, manager, sidecar, _ = env
    work = sidecar.root / "work-areas" / "wa1" / "work"
    work.mkdir(parents=True)
    (work / "AGENTS.md").mkdir()  # 目录挡住单文件挂载
    (work / "deliverables").write_text("not a dir")
    (work / "keep.md").write_text("keep")
    await service.acquire(_v2spec(mounts=[]))
    names = sorted(p.name for p in work.iterdir())
    assert "AGENTS.md" not in names
    assert (work / "deliverables").read_text() == "not a dir"
    assert {n.split(".moved-")[0] for n in names if ".moved-" in n} == {"AGENTS.md"}
    assert (work / "keep.md").read_text() == "keep"


async def test_v2_keeps_user_subdirectory_and_leaves_old_host_data_alone(env):
    service, _, sidecar, _ = env
    area = sidecar.root / "work-areas" / "wa1"
    for location, contents in (("work/deliverables", b"mine"), ("deliverables", b"old")):
        directory = area / location
        directory.mkdir(parents=True)
        (directory / "report.md").write_bytes(contents)
    await service.acquire(_v2spec(mounts=[]))
    assert (area / "work/deliverables/report.md").read_bytes() == b"mine"
    assert (area / "deliverables/report.md").read_bytes() == b"old"
    with pytest.raises(ValueError):
        await service.work_areas.list_files("wa1", "deliverables")


async def test_v2_keeps_regular_tenant_agents_file(env):
    service, _, sidecar, _ = env
    work = sidecar.root / "work-areas" / "wa1" / "work"
    work.mkdir(parents=True)
    (work / "AGENTS.md").write_text("mine")
    await service.acquire(_v2spec(mounts=[]))
    assert (work / "AGENTS.md").read_text() == "mine"  # 只读覆盖期间被遮住，内容不动


async def test_v2_removes_leftover_empty_claude_md_mountpoint(env):
    """不再下发 CLAUDE.md（#99）：早先单文件 bind 留下的空挂载点删掉，租户写过内容的保留。"""
    service, manager, sidecar, _ = env
    work = sidecar.root / "work-areas" / "wa1" / "work"
    work.mkdir(parents=True)
    (work / "CLAUDE.md").write_bytes(b"")
    await service.acquire(_v2spec(mounts=[]))
    assert not (work / "CLAUDE.md").exists()
    targets = [b.target for b in manager.run_wa_container.await_args.kwargs["binds"]]
    assert "/workspace/CLAUDE.md" not in targets


async def test_v2_keeps_tenant_written_claude_md(env):
    service, _, sidecar, _ = env
    work = sidecar.root / "work-areas" / "wa2" / "work"
    work.mkdir(parents=True)
    (work / "CLAUDE.md").write_text("tenant notes")
    await service.acquire(_v2spec("wa2", mounts=[]))
    assert (work / "CLAUDE.md").read_text() == "tenant notes"


async def test_startup_adopts_v2_instance_from_layout_label(env):
    service, manager, sidecar, _ = env
    sidecar.mounted[SELF.key] = True
    sidecar.mounted[DIARY.key] = True
    v2 = _managed("sb_v2", "wa1", mounts=(SELF, DIARY))
    v2.labels[LAYOUT_VERSION_LABEL] = "2"
    legacy = _managed("sb_v1", "wa2")  # 没有布局标签：v1
    sidecar.mounted[SKILLS.key] = True
    bad = _managed("sb_bad", "wa3")
    bad.labels[LAYOUT_VERSION_LABEL] = "9"
    manager.list_managed.return_value = [v2, legacy, bad]
    await service.startup()
    adopted = service.registry.get("sb_v2")
    assert adopted.layout_version == 2 and adopted.mounts == (SELF, DIARY)
    assert [m.target for m in adopted.mounts] == ["/self", "/self/diary"]
    assert service.registry.get("sb_v1").layout_version == 1
    assert service.registry.get("sb_bad") is None
    assert service.mounts.refs() == {SELF.key: 1, DIARY.key: 1, SKILLS.key: 1}


def test_capabilities_list_layout_versions_without_bumping_legacy_field(env):
    service, _, _, _ = env
    caps = service.capabilities()
    assert caps["layout_versions"] == [1, 2]
    assert caps["layout_version"] == 1 and caps["cwd"] == "/workspace/work"


# ── 布局 v2：后端附带的 /self 排除规则（#73）────────────────────────────────────

SELF_EX = RoleMountSpec(
    "self", "bkt", "roles/r1", "rw", layout_version=2, extra_exclude=("avatar/**", ".staging/**")
)


async def test_acquire_v2_self_exclude_reaches_env_label_and_report(env):
    service, manager, _, _ = env
    instance, _ = await service.acquire(_v2spec(mounts=[SELF_EX, DIARY], workspace_files=AGENTS))
    kwargs = manager.run_wa_container.await_args.kwargs
    assert kwargs["hidden_roots"] == ("/self/.cr", "/self/avatar", "/self/.staging")
    label = {m["name"]: m for m in kwargs["mount_layout"]}
    assert label["self"]["exclude"] == ["avatar/**", ".staging/**"] and "exclude" not in label["diary"]
    targets = {m["target"]: m for m in service.effective_report(instance)["mounts"]}
    assert targets["/self"]["exclude"] == ["/.cr/**", "/avatar/**", "/.staging/**"]


async def test_acquire_v2_rejects_exclude_outside_self(env):
    service, _, _, _ = env
    diary = RoleMountSpec(
        "diary", "bkt", "roles/r1/diary", "ro", layout_version=2, extra_exclude=("x/**",)
    )
    with pytest.raises(WorkAreaError) as err:
        await service.acquire(_v2spec(mounts=[SELF, diary]))
    assert err.value.reason == "invalid_mount"


async def test_startup_adopts_v2_instance_with_self_exclude(env):
    service, manager, sidecar, _ = env
    sidecar.mounted[SELF_EX.key] = True
    sidecar.mounted[DIARY.key] = True
    v2 = _managed("sb_ex", "wa1", mounts=(SELF_EX, DIARY))
    v2.labels[LAYOUT_VERSION_LABEL] = "2"
    manager.list_managed.return_value = [v2]
    await service.startup()
    adopted = service.registry.get("sb_ex")
    assert adopted is not None and adopted.mounts == (SELF_EX, DIARY)
    assert service.mounts.refs() == {SELF_EX.key: 1, DIARY.key: 1}


# ── 实例 /tmp 落在工作区的宿主目录（请求带 tmp 规则）────────────────────────────

from src.manager.work_areas import TmpPolicy  # noqa: E402
from src.models import TMP_BOUND_LABEL  # noqa: E402


def _cleartmp_calls(sidecar) -> list[tuple]:
    return [c.args for c in sidecar.fsops.await_args_list if c.args and c.args[0] == "cleartmp"]


async def test_v2_without_tmp_policy_keeps_container_tmp(env):
    service, manager, sidecar, _ = env
    instance, _ = await service.acquire(_v2spec(mounts=[SELF, DIARY]))
    binds = {b.target for b in manager.run_wa_container.await_args.kwargs["binds"]}
    assert "/tmp" not in binds and instance.tmp_bound is False
    assert manager.run_wa_container.await_args.kwargs["tmp_bound"] is False
    assert all(m["target"] != "/tmp" for m in service.effective_report(instance)["mounts"])
    await service.release(instance.sandbox_id)
    assert _cleartmp_calls(sidecar) == []
    assert not (sidecar.root / "work-areas" / "wa1" / "tmp").exists()


async def test_v2_tmp_policy_binds_host_tmp_and_clears_on_release(env):
    service, manager, sidecar, _ = env
    instance, _ = await service.acquire(_v2spec(mounts=[SELF, DIARY], tmp=TmpPolicy()))
    kwargs = manager.run_wa_container.await_args.kwargs
    binds = {b.target: b for b in kwargs["binds"]}
    host_tmp = sidecar.root / "work-areas" / "wa1" / "tmp"
    assert binds["/tmp"].source == str(host_tmp) and not binds["/tmp"].read_only
    assert host_tmp.is_dir() and (host_tmp.stat().st_mode & 0o7777) == 0o1777
    # 固定目录 outputs/ 随绑定建好：没有落盘结果时模型 ls /tmp/outputs 也不会报不存在。
    outputs = host_tmp / "outputs"
    assert outputs.is_dir() and (outputs.stat().st_mode & 0o7777) == 0o1777
    assert kwargs["tmp_bound"] is True and instance.tmp_bound
    assert {"target": "/tmp", "mode": "rw", "source": "work_area_tmp"} in service.effective_report(instance)["mounts"]
    # 启动前清一遍（默认规则：清空除 outputs/ 外的全部），回收时再清一遍
    assert _cleartmp_calls(sidecar) == [("cleartmp", "wa1", "all", "0")]
    await service.release(instance.sandbox_id)
    assert _cleartmp_calls(sidecar) == [("cleartmp", "wa1", "all", "0")] * 2
    assert host_tmp.is_dir()  # 路径固定：实例没了目录还在
    assert outputs.is_dir()


async def test_v2_tmp_keep_files_only_sweeps_runtime_at_start(env):
    service, manager, sidecar, _ = env
    policy = TmpPolicy(clear_on_release=False, outputs_keep_seconds=3600)
    instance, _ = await service.acquire(_v2spec(mounts=[SELF, DIARY], tmp=policy))
    assert _cleartmp_calls(sidecar) == [("cleartmp", "wa1", "runtime", "3600")]
    await service.release(instance.sandbox_id)
    assert _cleartmp_calls(sidecar)[-1] == ("cleartmp", "wa1", "none", "3600")
    # 不清临时文件、也不按时间清全文：回收时什么都不做
    sidecar.fsops.reset_mock()
    instance, _ = await service.acquire(
        _v2spec("wa2", mounts=[SELF, DIARY], tmp=TmpPolicy(clear_on_release=False))
    )
    await service.release(instance.sandbox_id)
    assert _cleartmp_calls(sidecar) == [("cleartmp", "wa2", "runtime", "0")]


async def test_v2_tmp_policy_follows_latest_request_and_survives_restart(env):
    service, manager, sidecar, _ = env
    first, _ = await service.acquire(_v2spec(mounts=[SELF, DIARY], tmp=TmpPolicy()))
    again, reused = await service.acquire(
        _v2spec(mounts=[SELF, DIARY], tmp=TmpPolicy(clear_on_release=False))
    )
    assert reused and again.sandbox_id == first.sandbox_id
    assert service.work_areas.load_tmp_policy("wa1") == TmpPolicy(clear_on_release=False)
    sidecar.fsops.reset_mock()
    await service.release(first.sandbox_id)
    assert _cleartmp_calls(sidecar) == []


async def test_v2_tmp_rule_does_not_rebuild_running_instance(env):
    """在跑的实例创建时没带规则：不为绑定 /tmp 重建它，等它自然回收后下次再绑。"""
    service, manager, sidecar, _ = env
    first, _ = await service.acquire(_v2spec(mounts=[SELF, DIARY]))
    second, reused = await service.acquire(_v2spec(mounts=[SELF, DIARY], tmp=TmpPolicy()))
    assert reused and second.sandbox_id == first.sandbox_id and not second.tmp_bound
    assert all(m["target"] != "/tmp" for m in service.effective_report(second)["mounts"])
    await service.release(first.sandbox_id)
    assert _cleartmp_calls(sidecar) == []
    third, _ = await service.acquire(_v2spec(mounts=[SELF, DIARY], tmp=TmpPolicy()))
    assert third.tmp_bound


async def test_tmp_policy_rejected_on_layout_v1(env):
    service, _, _, _ = env
    with pytest.raises(WorkAreaError) as ei:
        await service.acquire(_spec(tmp=TmpPolicy()))
    assert ei.value.reason == "tmp_unsupported"


async def test_adopted_instance_remembers_tmp_binding(env):
    service, manager, sidecar, _ = env
    sidecar.mounted[SELF.key] = True
    sidecar.mounted[DIARY.key] = True
    managed = _managed("sb_tmp", "wa1", mounts=(SELF, DIARY))
    managed.labels[LAYOUT_VERSION_LABEL] = "2"
    managed.labels[TMP_BOUND_LABEL] = "true"
    manager.list_managed.return_value = [managed]
    (sidecar.root / "work-areas" / "wa1").mkdir(parents=True)
    service.work_areas.save_tmp_policy("wa1", TmpPolicy(outputs_keep_seconds=60))
    await service.startup()
    assert service.registry.get("sb_tmp").tmp_bound
    await service.release("sb_tmp")
    assert _cleartmp_calls(sidecar) == [("cleartmp", "wa1", "all", "60")]


def test_capabilities_report_tmp_root(env):
    service, _, _, _ = env
    assert service.capabilities()["tmp_root"] is True


async def test_v2_tmp_outputs_left_alone_when_tenant_put_something_there(env):
    """/tmp 归租户可写：outputs 已经是别的东西（如软链接）时不跟随、不改权限。"""
    service, _manager, sidecar, _ = env
    host_tmp = sidecar.root / "work-areas" / "wa1" / "tmp"
    host_tmp.mkdir(parents=True)
    target = sidecar.root / "elsewhere"
    target.mkdir(mode=0o700)
    (host_tmp / "outputs").symlink_to(target)
    await service.acquire(_v2spec(mounts=[SELF, DIARY], tmp=TmpPolicy()))
    assert (host_tmp / "outputs").is_symlink()
    assert (target.stat().st_mode & 0o7777) == 0o700


# ── 电脑策略：下发 → 生效 → 回显（#111）──────────────────────────────────────

POLICY = ComputerLimits(
    resources=Resources(memory_mb=512, cpus=1.5, pids=256, shm_mb=64),
    jobs=JobLimits(max_lifetime_seconds=5, max_live=3, ledger_retention_seconds=60, log_retention_seconds=30),
    quota=Quota(max_per_role=2, max_per_user=3),
)
BUSY = {"known": True, "idle": False, "running_jobs": 1}


async def test_policy_reaches_container_and_is_echoed(env):
    service, manager, sidecar, _ = env
    instance, _ = await service.acquire(_spec(limits=POLICY))
    assert manager.run_wa_container.await_args.kwargs["limits"] == InstanceLimits(POLICY.resources, POLICY.jobs)
    assert instance.effective_limits == {
        "schema_version": 1,
        "limits": {"memory_mb": 512, "cpus": 1.5, "pids": 256, "shm_mb": 64},
        "jobs": {
            "max_lifetime_seconds": 5, "max_live": 3,
            "ledger_retention_seconds": 60, "log_retention_seconds": 30,
        },
        "quota": {"max_per_role": 2, "max_per_user": 3},
        "applied": "now",
        "reasons": [],
    }
    # Hub 侧任务台账的保留期跟随同一个值
    ledger = json.loads((sidecar.root / "job-ledger" / "wa1.json").read_text())
    assert ledger["retention_seconds"] == 60


async def test_unsent_policy_means_unlimited_plus_host_fallback(env, monkeypatch):
    """旧后端不发电脑策略：资源、任务、配额全 0 = 不限，shm 取宿主默认，实例总数由宿主天花板兜底。"""
    service, manager, _, _ = env
    instance, _ = await service.acquire(_spec())
    assert manager.run_wa_container.await_args.kwargs["limits"] == UNSENT
    effective = instance.effective_limits
    assert effective["limits"] == {"memory_mb": 0, "cpus": 0.0, "pids": 0, "shm_mb": 2048}
    assert set(effective["jobs"].values()) == {0} and set(effective["quota"].values()) == {0}
    assert effective["applied"] == "now" and effective["reasons"] == []
    for i in range(2, 6):  # 同一数字人、同一用户：不限
        await service.acquire(_spec(wa=f"wa{i}"))
    monkeypatch.setattr(settings, "HOST_MAX_INSTANCES", 5)
    with pytest.raises(WorkAreaError) as ei:
        await service.acquire(_spec(wa="wa9", user="u9", role="r9"))
    assert ei.value.status == 409 and ei.value.reason == "host_limit"
    assert ei.value.extra["limit"] == 5 and ei.value.extra["holders"] == []  # 别人的实例不外列
    reused, was_reused = await service.acquire(_spec(wa="wa1"))  # 复用不占新名额
    assert was_reused and reused is instance


async def test_host_ceiling_truncates_and_explains(env, monkeypatch):
    service, manager, _, _ = env
    monkeypatch.setattr(settings, "HOST_CEILING_MEMORY_MB", 256)
    monkeypatch.setattr(settings, "HOST_CEILING_CPUS", 1.0)
    monkeypatch.setattr(settings, "HOST_CEILING_PIDS", 1000)
    monkeypatch.setattr(settings, "HOST_CEILING_SHM_MB", 32)
    instance, _ = await service.acquire(_spec(limits=POLICY))
    effective = instance.effective_limits
    assert effective["limits"] == {"memory_mb": 256, "cpus": 1.0, "pids": 256, "shm_mb": 32}
    assert effective["reasons"] == [
        "memory_mb 请求 512，宿主上限 256",
        "cpus 请求 1.5，宿主上限 1",
        "shm_mb 请求 64，宿主上限 32",
    ]
    # 不下发 = 0：直接取天花板，不算截断
    other, _ = await service.acquire(_spec(wa="wa2"))
    assert other.effective_limits["limits"] == {"memory_mb": 256, "cpus": 1.0, "pids": 1000, "shm_mb": 32}
    assert other.effective_limits["reasons"] == []


async def test_new_ceilings_leave_existing_instances_alone(env, monkeypatch):
    """Hub 升级后有了默认天花板：以前不封顶的实例照常收养，忙时原样保留，空闲后再申请才重建成封顶的。"""
    service, manager, sidecar, _ = env
    manager.list_managed.return_value = [_managed("sb_a", "wa1", mounts=())]
    (sidecar.root / "instances" / "sb_a").mkdir(parents=True)
    for name, value in (("CPUS", 4.0), ("MEMORY_MB", 8192), ("PIDS", 8192), ("SHM_MB", 2048)):
        monkeypatch.setattr(settings, f"HOST_CEILING_{name}", value)
    await service.startup()
    assert service.registry.get("sb_a").limits == UNSENT
    manager.remove_container.assert_not_awaited()

    service.activity.return_value = BUSY
    kept, reused = await service.acquire(_spec())
    assert reused and kept.sandbox_id == "sb_a" and kept.effective_limits["applied"] == "next_instance"
    assert kept.effective_limits["limits"] == {"memory_mb": 0, "cpus": 0.0, "pids": 0, "shm_mb": 2048}
    manager.remove_container.assert_not_awaited()

    service.activity.return_value = {"known": True, "idle": True}
    fresh, reused = await service.acquire(_spec())
    assert not reused and fresh.effective_limits["applied"] == "now" and fresh.effective_limits["reasons"] == []
    assert fresh.effective_limits["limits"] == {"memory_mb": 8192, "cpus": 4.0, "pids": 8192, "shm_mb": 2048}


async def test_policy_beyond_host_capacity_still_creates(env):
    """超管把 cpus 配得比宿主核数还大：不能让所有申请失败，按宿主能力截断后照常创建并写明。"""
    service, manager, _, _ = env
    manager.host_capacity.return_value = HostCapacity(cpus=32.0, memory_mb=65536, pids=4194304)
    huge = ComputerLimits(resources=Resources(memory_mb=10**6, cpus=64, pids=256))
    instance, reused = await service.acquire(_spec(limits=huge))
    assert not reused and instance.status == "ready"
    created = manager.run_wa_container.await_args.kwargs["limits"].resources
    assert (created.cpus, created.memory_mb, created.pids) == (32.0, 65536, 256)
    reasons = instance.effective_limits["reasons"]
    assert any("cpus" in r and "已按宿主核数截断" in r for r in reasons)
    assert any("memory_mb" in r and "已按宿主内存截断" in r for r in reasons)
    # 同样的请求再来：截断后的值相同，直接复用
    again, reused = await service.acquire(_spec(limits=huge))
    assert reused and again is instance and again.effective_limits["applied"] == "now"


async def test_same_policy_reuses_instance(env):
    service, manager, _, _ = env
    first, _ = await service.acquire(_spec(limits=POLICY))
    second, reused = await service.acquire(_spec(limits=POLICY))
    assert reused and second is first and manager.run_wa_container.await_count == 1
    assert second.effective_limits["applied"] == "now"


async def test_policy_change_rebuilds_idle_instance(env):
    service, manager, sidecar, _ = env
    first, _ = await service.acquire(_spec(limits=POLICY))
    changed = ComputerLimits(resources=Resources(memory_mb=1024), jobs=POLICY.jobs, quota=POLICY.quota)
    second, reused = await service.acquire(_spec(limits=changed))
    assert not reused and second.sandbox_id != first.sandbox_id
    manager.remove_container.assert_any_await(first.container_info.container_id)
    assert manager.run_wa_container.await_args.kwargs["limits"].resources.memory_mb == 1024
    assert second.effective_limits["applied"] == "now"
    assert (sidecar.root / "work-areas" / "wa1" / "work").is_dir()  # 工作区保留


async def test_policy_change_on_busy_instance_applies_next_time(env):
    """实例正忙：保留旧实例、回显它实际在用的旧值，applied=next_instance；空闲后再申请即按新值重建。"""
    service, manager, _, _ = env
    first, _ = await service.acquire(_spec(limits=POLICY))
    service.activity.return_value = BUSY
    second, reused = await service.acquire(_spec(session_id="s2", turn_id="t2"))
    assert reused and second is first and manager.run_wa_container.await_count == 1
    manager.remove_container.assert_not_awaited()
    assert second.turn_id == "t2"  # 其余照常复用
    effective = second.effective_limits
    assert effective["applied"] == "next_instance"
    assert effective["limits"] == {"memory_mb": 512, "cpus": 1.5, "pids": 256, "shm_mb": 64}
    assert effective["jobs"]["max_live"] == 3
    assert effective["quota"] == {"max_per_role": 0, "max_per_user": 0}
    assert any("下一台实例" in r for r in effective["reasons"])
    service.activity.return_value = {"known": True, "idle": True}
    third, reused = await service.acquire(_spec())
    assert not reused and third.limits == UNSENT and third.effective_limits["applied"] == "now"


async def test_adopted_instance_reports_actual_limits(env):
    """Hub 重启收养：实际值从容器读回；与新请求不同、实例忙 → 回显读回的旧值。"""
    service, manager, sidecar, _ = env
    sidecar.mounted[SKILLS.key] = True
    legacy = InstanceLimits(
        Resources(shm_mb=2048),
        JobLimits(max_lifetime_seconds=21600, max_live=64, ledger_retention_seconds=86400),
    )
    manager.list_managed.return_value = [_managed("sb_a", "wa1", limits=legacy)]
    (sidecar.root / "instances" / "sb_a").mkdir(parents=True)  # 实例目录随实例留在宿主上
    await service.startup()
    assert service.registry.get("sb_a").limits == legacy
    service.activity.return_value = BUSY
    instance, reused = await service.acquire(_spec(mounts=[SKILLS]))
    assert reused and instance.sandbox_id == "sb_a"
    assert instance.effective_limits["applied"] == "next_instance"
    assert instance.effective_limits["jobs"]["max_live"] == 64
    service.activity.return_value = {"known": True, "idle": True}
    rebuilt, reused = await service.acquire(_spec(mounts=[SKILLS]))
    assert not reused and rebuilt.limits == UNSENT


async def test_adopted_instance_with_unknown_limits(env):
    """读不出实际值（旧版 Hub 建的实例）：按「不同」处理，忙时回显 limits / jobs 为 null。"""
    service, manager, sidecar, _ = env
    sidecar.mounted[SKILLS.key] = True
    manager.list_managed.return_value = [_managed("sb_a", "wa1", limits=None)]
    (sidecar.root / "instances" / "sb_a").mkdir(parents=True)
    await service.startup()
    service.activity.return_value = BUSY
    instance, reused = await service.acquire(_spec(mounts=[SKILLS]))
    assert reused and instance.sandbox_id == "sb_a"
    effective = instance.effective_limits
    assert effective["limits"] is None and effective["jobs"] is None
    assert effective["applied"] == "next_instance"


def test_capabilities_report_computer_policy_and_protocol(env, monkeypatch):
    service, _, _, _ = env
    monkeypatch.setattr(settings, "WORK_AREA_JOBS_WAIT_MAX", 45)
    monkeypatch.setattr(settings, "WORK_AREA_LIST_MAX_FILES", 1234)
    caps = service.capabilities()
    assert caps["computer_policy"] == 1
    assert caps["protocol"] == protocol.report(jobs_wait_max=45, list_max_files=1234)
    # 兼容块不再上报平台的事（旧后端缺键时用它自己的默认值）
    assert "idle_release_seconds" not in caps["limits"] and "soft_cap_bytes" not in caps["limits"]
    assert caps["limits"]["max_per_role"] == 0 and caps["limits"]["max_per_user"] == 0


# ── 布局 v2：平台下发的挂载位置（#124）──────────────────────────────────────────

SELF_AT = RoleMountSpec(
    "self", "bkt", "roles/r1", "rw", layout_version=2, extra_exclude=("avatar/**",), explicit_target="/home/agent"
)
DIARY_AT = RoleMountSpec(
    "diary", "bkt", "roles/r1/diary", "ro", layout_version=2, explicit_target="/home/agent/diary"
)


async def test_acquire_v2_without_target_keeps_default_creation_args(env):
    service, manager, _, _ = env
    await service.acquire(_v2spec(workspace_files=AGENTS))
    kwargs = manager.run_wa_container.await_args.kwargs
    assert "mount_env" not in kwargs and kwargs["hidden_roots"] == ("/self/.cr",)
    assert all("target" not in m for m in kwargs["mount_layout"])


async def test_acquire_v2_mount_targets_reach_binds_env_label_and_report(env):
    service, manager, _, _ = env
    # 请求里子挂载在前：bind 仍按父先子后排
    instance, _ = await service.acquire(_v2spec(mounts=[DIARY_AT, SELF_AT], workspace_files=AGENTS))
    kwargs = manager.run_wa_container.await_args.kwargs
    binds = {b.target: b for b in kwargs["binds"]}
    assert list(binds)[-2:] == ["/home/agent", "/home/agent/diary"]
    assert "/self" not in binds and "/self/diary" not in binds
    assert not binds["/home/agent"].read_only and binds["/home/agent/diary"].read_only
    assert kwargs["hidden_roots"] == ("/home/agent/.cr", "/home/agent/avatar")
    assert kwargs["mount_env"] == {
        "SANDBOX_READONLY_ROOTS": "/mnt/drive:/opt/cr:/workspace/AGENTS.md:/home/agent/diary",
        "SANDBOX_HIDDEN_ROOTS": "/home/agent/.cr:/home/agent/avatar",
        "CR_SKILLS_DIR": "/home/agent/skills",
    }
    label = {m["name"]: m for m in kwargs["mount_layout"]}
    assert label["self"]["target"] == "/home/agent" and label["diary"]["target"] == "/home/agent/diary"
    targets = {m["target"]: m for m in service.effective_report(instance)["mounts"]}
    assert targets["/home/agent"]["source"] == "role:self"
    assert targets["/home/agent/diary"]["source"] == "role:diary"


async def test_acquire_v2_rejects_reserved_mount_target(env):
    service, manager, _, _ = env
    bad = RoleMountSpec("self", "bkt", "roles/r1", "rw", layout_version=2, explicit_target="/workspace/self")
    with pytest.raises(WorkAreaError) as err:
        await service.acquire(_v2spec(mounts=[bad, DIARY]))
    assert err.value.reason == "invalid_mount"
    manager.run_wa_container.assert_not_awaited()


async def test_mount_target_change_follows_shape_change_rule(env):
    service, manager, _, _ = env
    first, _ = await service.acquire(_v2spec(workspace_files=AGENTS))
    # 同一组挂载（rclone key 不变）只换位置：忙则 409，空闲则重建
    moved = [RoleMountSpec("self", "bkt", "roles/r1", "rw", layout_version=2, explicit_target="/home/agent"), DIARY]
    assert tuple(sorted(m.key for m in moved)) == first.mount_keys
    service.activity.return_value = {"known": True, "idle": False, "running_jobs": 1}
    with pytest.raises(WorkAreaError) as err:
        await service.acquire(_v2spec(mounts=moved, workspace_files=AGENTS))
    assert err.value.status == 409 and err.value.reason == "instance_busy"
    service.activity.return_value = {"known": True, "idle": True}
    second, reused = await service.acquire(_v2spec(mounts=moved, workspace_files=AGENTS))
    assert reused is False and second.sandbox_id != first.sandbox_id
    assert [m.target for m in second.mounts] == ["/home/agent", "/self/diary"]
    # 位置没变：复用
    third, reused = await service.acquire(_v2spec(mounts=moved, workspace_files=AGENTS))
    assert reused is True and third.sandbox_id == second.sandbox_id


async def test_startup_adopts_v2_instance_with_mount_targets(env):
    service, manager, sidecar, _ = env
    sidecar.mounted[SELF_AT.key] = True
    sidecar.mounted[DIARY_AT.key] = True
    v2 = _managed("sb_at", "wa1", mounts=(SELF_AT, DIARY_AT))
    v2.labels[LAYOUT_VERSION_LABEL] = "2"
    manager.list_managed.return_value = [v2]
    await service.startup()
    adopted = service.registry.get("sb_at")
    assert adopted is not None and adopted.mounts == (SELF_AT, DIARY_AT)
    assert [m.target for m in adopted.mounts] == ["/home/agent", "/home/agent/diary"]
