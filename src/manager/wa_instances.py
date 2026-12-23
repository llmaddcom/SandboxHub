"""
v2 执行实例编排（ADR 0025）

一个工作区（work_area_id）最多一个实例。实例 = 无特权容器 + bind 列表，目录布局按请求的
``layout_version`` 选 v1 或 v2（见 ``layouts.py``），两版并存；实例不跨布局复用。

分配：自检不过 → 503；同工作区已有实例 → 体检后复用（形状不同且空闲则重建，忙则 409；电脑策略
不同且空闲则重建，忙则保留旧实例、回显 ``applied=next_instance``）；否则按请求的每数字人 / 每用户
配额与宿主天花板占名额（超限 409）后创建。释放即销毁容器，工作区保留。
Hub 重启后从容器标签与 env 恢复在册记录与挂载引用，从 HostConfig 与任务 env 读回实际上限。
"""

from __future__ import annotations

import asyncio
import contextlib
import json
import os
import secrets
import time
import uuid
from collections import defaultdict
from dataclasses import dataclass, field
from datetime import datetime, timezone
from pathlib import Path
from typing import Optional

import httpx
from loguru import logger

from src import protocol
from src.computer_policy import (
    ComputerLimits,
    HostCeiling,
    InstanceLimits,
    report as limits_report,
    resolve as resolve_limits,
)
from src.config import SANDBOX_API_PORT, settings
from src.manager.container_manager import Bind, ContainerManager
from src.manager.fs_sidecar import FsSidecar, RoleMounts
from src.manager import layouts
from src.manager.inputs_cache import InputsCache, InputsError, read_skipped, validate_inputs
from src.manager.netguard import NetGuard, SelfTest
from src.manager.paths import public_error, valid_id, valid_mount_name, valid_prefix
from src.manager.wa_jobs import JOB_ORIGIN_HEADER, JobLedger, iso_utc, parse_report
from src.manager.wa_registry import LimitExceeded, WorkAreaRegistry
from src.manager.work_areas import InstanceDirs, TmpPolicy, WorkAreas, validate_workspace_files
from src.models import (
    LAYOUT_VERSION_LABEL,
    TMP_BOUND_LABEL,
    MOUNT_LAYOUT_LABEL,
    ROLE_LABEL,
    SANDBOX_ID_LABEL,
    SESSION_LABEL,
    USER_LABEL,
    WORK_AREA_LABEL,
    ContainerInfo,
    InputFileSpec,
    ManagedContainer,
    NetworkMode,
    RoleMountSpec,
    SandboxType,
    WorkAreaInstance,
    normalize_mount_target,
    normalize_self_exclude,
)
from src.proxy.forwarder import SANDBOX_TOKEN_HEADER, close_client

# 未声明 layout_version 的请求按 v1 处理（引入 v2 之前的调用方）；能力里的 ``layout_version`` 也报 1，
# 新调用方看 ``layout_versions``（#71：报最高版会让只认 1 的已发布后端拒绝整个 Hub）。
LAYOUT_VERSION = layouts.V1.version
# 终端任务契约代次，经 /v2/capabilities 的 ``terminal_jobs`` 上报（SandboxHub#90）
TERMINAL_JOBS_VERSION = 2
# 按命令注入环境变量的契约代次，经 ``shell_env`` 上报（SandboxHub#117；与电脑端 hello 能力位同名同义）：
# 1 = 终端 execute / execute/stream 收 ``env``，只对这条命令生效，不进会话环境、命令行与作业记录
SHELL_ENV_VERSION = 1
# 挂载位置契约代次，经 ``mount_targets`` 上报（SandboxHub#124）：1 = acquire 的角色挂载项收 ``target``
MOUNT_TARGETS_VERSION = 1
# 电脑策略契约代次，经 ``computer_policy`` 上报（SandboxHub#111）：1 = 认识 acquire 的 limits.shm_mb、
# jobs、quota，并回显 effective_limits
COMPUTER_POLICY_VERSION = 1
# 电脑策略变了但实例正忙：保留旧实例时随回显给出的说明
_PENDING_REASON = "实例正在运行任务，仍按原值运行；新的电脑策略在下一台实例生效"
_LIMIT_SCOPES = {"role": "数字人", "user": "用户", "host": "宿主"}
# ``/jobs`` 长轮询等待期间多久观测一次容器（单次最多等多久见 work_area.jobs_wait_max）
JOBS_POLL_INTERVAL = 1.0
CWD = layouts.V1.cwd
# 这些原因下实例 API 已不可达，销毁前不再做最后一次任务观测（徒增超时）
_UNREACHABLE_REASONS = frozenset({"container_gone", "unhealthy", "create_failed"})


class WorkAreaError(Exception):
    """v2 业务错误：``status`` = HTTP 状态码，``reason`` = 机器可读原因。"""

    def __init__(self, status: int, reason: str, message: str, **extra) -> None:
        super().__init__(message)
        self.status = status
        self.reason = reason
        self.message = message
        self.extra = extra

    def detail(self) -> dict:
        return {"reason": self.reason, "message": self.message, **self.extra}


@dataclass
class AcquireSpec:
    work_area_id: str
    user_id: str
    role_id: str
    sandbox_type: SandboxType = "code"
    session_id: str = ""
    turn_id: str = ""
    mounts: list[RoleMountSpec] = field(default_factory=list)
    inputs: Optional[list[InputFileSpec]] = None
    context: Optional[dict[str, str]] = None
    env: Optional[dict[str, str]] = None
    network_mode: NetworkMode = "allow"
    # 电脑策略（资源、任务、配额）：不认识这项能力的调用方不发，即全 0 = 不限（加宿主天花板兜底）
    limits: ComputerLimits = field(default_factory=ComputerLimits)
    layout_version: int = LAYOUT_VERSION
    # 布局 v2：/workspace 根的只读平台文件（AGENTS.md）；None = 不变
    workspace_files: Optional[dict[str, str]] = None
    # 布局 v2：实例 /tmp 的清理规则。给出时 /tmp 落在工作区的宿主目录（实例回收后仍可读）；
    # None = 调用方不认识这项能力，/tmp 仍是容器临时层。
    tmp: Optional[TmpPolicy] = None


def validate_spec(spec: AcquireSpec) -> None:
    for value, what in (
        (spec.work_area_id, "work_area_id"),
        (spec.user_id, "user_id"),
        (spec.role_id, "role_id"),
    ):
        if not valid_id(value):
            raise WorkAreaError(400, "invalid_request", f"{what} 非法：{value!r}")
    try:
        layout = layouts.get(spec.layout_version)
    except ValueError as exc:
        raise WorkAreaError(400, "layout_version_unsupported", str(exc)) from exc
    allowed = layout.role_names
    names: set[str] = set()
    targets: set[str] = set()
    for mount in spec.mounts:
        if not valid_mount_name(mount.name) or mount.name in names:
            raise WorkAreaError(
                400, "invalid_mount", f"角色目录名非法或重复：{mount.name!r}"
            )
        if allowed is not None and mount.name not in allowed:
            raise WorkAreaError(
                400,
                "invalid_mount",
                f"布局 v{layout.version} 的角色目录只能是 {sorted(allowed)}：{mount.name!r}",
            )
        if mount.layout_version != layout.version:
            raise WorkAreaError(
                400, "invalid_mount", f"角色目录与请求的布局版本不一致：{mount.name!r}"
            )
        if not mount.bucket or not valid_prefix(mount.prefix):
            raise WorkAreaError(
                400, "invalid_mount", f"角色目录前缀非法：{mount.bucket}/{mount.prefix}"
            )
        stripped = mount.prefix.strip("/")
        root = f"roles/{spec.role_id}"
        if layout.version >= 2 and mount.name == "self":
            if stripped != root:
                raise WorkAreaError(
                    400, "invalid_mount", f"self 须是角色空间根 {root}：{mount.prefix}"
                )
        elif not stripped.startswith(root + "/"):
            raise WorkAreaError(
                400, "invalid_mount", f"角色目录须位于 {root}/ 之下：{mount.prefix}"
            )
        if layout.version >= 2 and mount.name == "diary" and mount.mode != "ro":
            raise WorkAreaError(400, "invalid_mount", "日记目录只能只读挂载（mode=ro）")
        if mount.extra_exclude and not mount.is_v2_self:
            raise WorkAreaError(
                400, "invalid_mount", f"exclude 只在布局 v2 的 self 挂载上可用：{mount.name!r}"
            )
        try:
            normalized = normalize_self_exclude(list(mount.extra_exclude))
        except ValueError as exc:
            raise WorkAreaError(400, "invalid_mount", str(exc)) from exc
        if normalized != tuple(mount.extra_exclude):
            raise WorkAreaError(400, "invalid_mount", "exclude 须是规整后的相对路径（内部错误）")
        if mount.explicit_target:
            if layout.version < 2:
                raise WorkAreaError(
                    400, "invalid_mount", f"target 只在布局 v2 可用：{mount.name!r}"
                )
            try:
                normalize_mount_target(mount.explicit_target)
            except ValueError as exc:
                raise WorkAreaError(400, "invalid_mount", str(exc)) from exc
            reserved = layout.reserved_root(mount.explicit_target)
            if reserved is not None:
                raise WorkAreaError(
                    400,
                    "invalid_mount",
                    f"target 与保留位置 {reserved} 冲突：{mount.explicit_target}",
                )
        if mount.target in targets:
            raise WorkAreaError(
                400, "invalid_mount", f"角色目录的挂载位置重复：{mount.target}"
            )
        targets.add(mount.target)
        names.add(mount.name)
    if spec.workspace_files is not None:
        if layout.version < 2:
            raise WorkAreaError(
                400, "workspace_files_unsupported", "workspace_files 只在布局 v2 可用"
            )
        try:
            validate_workspace_files(spec.workspace_files)
        except ValueError as exc:
            raise WorkAreaError(400, "invalid_workspace_files", str(exc)) from exc
    if spec.tmp is not None:
        if layout.version < 2:
            raise WorkAreaError(400, "tmp_unsupported", "tmp 规则只在布局 v2 可用")
        if spec.tmp.outputs_keep_seconds < 0:
            raise WorkAreaError(400, "invalid_request", "tmp.outputs_keep_seconds 不能为负")
    if spec.inputs is not None:
        try:
            validate_inputs(spec.inputs)
        except ValueError as exc:
            raise WorkAreaError(400, "invalid_inputs", str(exc)) from exc


class WorkAreaService:
    def __init__(
        self,
        manager: ContainerManager,
        sidecar: FsSidecar,
        registry: Optional[WorkAreaRegistry] = None,
        inputs: Optional[InputsCache] = None,
    ) -> None:
        self._manager = manager
        self._fs = sidecar
        self.registry = registry or WorkAreaRegistry()
        self.mounts = RoleMounts(sidecar)
        self.work_areas = WorkAreas(sidecar)
        self.dirs = InstanceDirs(sidecar)
        self.inputs = inputs or InputsCache(sidecar.root)
        self.netguard = NetGuard(sidecar, manager)
        self.selftest = SelfTest(sidecar, self.netguard, manager)
        self.jobs = JobLedger(sidecar.host_path("job-ledger"))
        # 正在销毁的实例（sandbox_id → work_area_id）：任务尚未结算，/jobs 期间按来源未知
        self._discarding: dict[str, str] = {}
        self._locks: defaultdict[str, asyncio.Lock] = defaultdict(asyncio.Lock)
        self._deleting: set[str] = set()
        self._last_selftest = 0.0
        self.started = False

    # ── 启动 / 收养 ─────────────────────────────────────────────────────────

    async def startup(self) -> None:
        """确保 v2 网络、网关、cr-fs、netguard；收养 Hub 重启前的 v2 实例。失败不阻断 v1。"""
        if not settings.WORK_AREA_ENABLED:
            logger.info("work_area.enabled=false：v2 不启用")
            return
        try:
            await self._manager.ensure_wa_networks()
            await self._manager.ensure_wa_gateway()
            mounts_lost = await self._fs.ensure()
            await self.netguard.apply()
        except Exception as exc:
            logger.error(
                f"v2 地基准备失败（v2 分配将返回 503，v1 不受影响）| err={exc}"
            )
            return
        managed = [c for c in await self._manager.list_managed() if c.is_v2]
        await self._adopt(managed, mounts_lost=mounts_lost)
        await self._sweep_instance_dirs()
        self.started = True

    @staticmethod
    def _instance_from_labels(c: ManagedContainer) -> Optional[WorkAreaInstance]:
        labels = c.labels
        try:
            version = int(labels.get(LAYOUT_VERSION_LABEL) or LAYOUT_VERSION)
            layouts.get(version)
            layout = json.loads(labels.get(MOUNT_LAYOUT_LABEL) or "[]")
            mounts = tuple(
                RoleMountSpec(
                    name=m["name"],
                    bucket=m["bucket"],
                    prefix=m["prefix"],
                    mode=m["mode"],
                    layout_version=version,
                    extra_exclude=normalize_self_exclude(m.get("exclude") or []),
                    explicit_target=normalize_mount_target(m.get("target")),
                )
                for m in layout
            )
        except (ValueError, KeyError, TypeError):
            return None
        sandbox_id = labels.get(SANDBOX_ID_LABEL, "")
        work_area_id = labels.get(WORK_AREA_LABEL, "")
        if not (
            valid_id(sandbox_id)
            and valid_id(work_area_id)
            and c.api_token
            and c.container_ip
        ):
            return None
        network_mode: NetworkMode = (
            "deny" if c.network == settings.wa_network_isolated else "allow"
        )
        return WorkAreaInstance(
            sandbox_id=sandbox_id,
            work_area_id=work_area_id,
            user_id=labels.get(USER_LABEL, ""),
            role_id=labels.get(ROLE_LABEL, ""),
            sandbox_type=c.sandbox_type,  # type: ignore[arg-type]
            api_token=c.api_token,
            status="ready",
            container_info=ContainerInfo(
                container_id=c.container_id,
                container_name=c.container_name,
                container_ip=c.container_ip,
                sandbox_type=c.sandbox_type,  # type: ignore[arg-type]
                env_injected=c.env_injected,
                network=c.network,
            ),
            mounts=mounts,
            session_id=labels.get(SESSION_LABEL, ""),
            network_mode=network_mode,
            layout_version=version,
            tmp_bound=labels.get(TMP_BOUND_LABEL) == "true",
            limits=c.limits,
        )

    async def _adopt(
        self, managed: list[ManagedContainer], *, mounts_lost: bool
    ) -> None:
        status = {} if mounts_lost else await self._fs.mount_status()
        adopted = 0
        for c in managed:
            instance = self._instance_from_labels(c) if c.status == "running" else None
            if instance is not None:
                await asyncio.to_thread(self._restore_origin, instance)
            reason = ""
            if instance is None:
                reason = f"status={c.status} 或标签不完整"
            elif mounts_lost or not all(status.get(m.key) for m in instance.mounts):
                reason = "角色目录挂载已丢失"
            elif not await self._manager.is_healthy(c.container_ip):
                reason = "API 不可达"
            elif not await self.registry.adopt(instance):
                reason = "同工作区已有在册实例"
            if reason:
                logger.info(
                    f"清理遗留 v2 实例 | name={c.container_name} | reason={reason}"
                )
                await self._manager.remove_container(c.container_id)
                sandbox_id = c.labels.get(SANDBOX_ID_LABEL, "")
                if valid_id(sandbox_id):
                    self.dirs.remove(sandbox_id)
                    work_area_id = c.labels.get(WORK_AREA_LABEL, "")
                    if valid_id(work_area_id):
                        self.jobs.settle_sandbox(work_area_id, sandbox_id, time.time())
                continue
            self.mounts.restore(instance.mounts)
            instance.mounts_held = True
            adopted += 1
        if adopted:
            logger.info(f"启动恢复：收养 {adopted} 个 v2 实例")

    async def _sweep_instance_dirs(self) -> None:
        tracked = {r.sandbox_id for r in self.registry.list_all()}
        for sandbox_id in self.dirs.list_ids():
            if sandbox_id not in tracked:
                self.dirs.remove(sandbox_id)

    # ── 能力 ────────────────────────────────────────────────────────────────

    def capabilities(self) -> dict:
        data = self.selftest.result.to_dict()
        data.update(
            {
                "layout_version": LAYOUT_VERSION,
                "layout_versions": list(layouts.SUPPORTED_LAYOUTS),
                # 实例 /tmp 可落在工作区的宿主目录（acquire 带 tmp 规则；文件接口的 tmp 根）
                "tmp_root": True,
                # 终端任务契约代次（SandboxHub#90）：2 = detach / input / kill.by、任务清单带退出码
                # 与结束原因、/jobs 支持 wait + since 长轮询、容量已满回 job_limit_reached
                "terminal_jobs": TERMINAL_JOBS_VERSION,
                # 按命令注入环境变量的契约代次（SandboxHub#117）：1 = 终端 execute 收 env
                "shell_env": SHELL_ENV_VERSION,
                # 挂载位置契约代次（SandboxHub#124）：1 = acquire 的角色挂载项收 target
                "mount_targets": MOUNT_TARGETS_VERSION,
                # 电脑策略契约代次（SandboxHub#111）：acquire 收 limits/jobs/quota，回显 effective_limits
                "computer_policy": COMPUTER_POLICY_VERSION,
                # 协议上限：后端读它，不抄（src/protocol.py）
                "protocol": protocol.report(
                    jobs_wait_max=settings.WORK_AREA_JOBS_WAIT_MAX,
                    list_max_files=settings.WORK_AREA_LIST_MAX_FILES,
                ),
                "cwd": CWD,
                "limits": self._unsent_limits(),
                "instances": len(self.registry.list_all()),
            }
        )
        return data

    @staticmethod
    def _unsent_limits() -> dict:
        """兼容块（给不认识 ``computer_policy`` 的后端）：调用方不下发电脑策略时实际执行的值。

        空闲回收与工作区软上限归平台，Hub 不执行，不再上报（旧后端缺键时用它自己的默认值）。
        """
        unsent = ComputerLimits()
        return {
            "max_per_role": unsent.quota.max_per_role,
            "max_per_user": unsent.quota.max_per_user,
            "job_max_lifetime": unsent.jobs.max_lifetime_seconds,
            "max_live_jobs": unsent.jobs.max_live,
            "jobs_wait_max": settings.WORK_AREA_JOBS_WAIT_MAX,
            "job_ledger_retention": unsent.jobs.ledger_retention_seconds,
            "job_log_retention": unsent.jobs.log_retention_seconds,
            "idle_backstop_ttl": settings.WORK_AREA_IDLE_BACKSTOP_TTL,
        }

    async def run_selftest(self) -> dict:
        self._last_selftest = time.monotonic()
        await self.selftest.run()
        return self.capabilities()

    def effective_report(self, instance: WorkAreaInstance) -> dict:
        """实际生效的布局与隔离：平台逐项校验，任一项不符即报错、不回退。"""
        info = instance.container_info
        manifest = self.dirs.path(instance.sandbox_id) / "inputs.json"
        try:
            input_files = len(json.loads(manifest.read_text()))
        except (FileNotFoundError, ValueError):
            input_files = 0
        context_dir = self.dirs.context_dir(instance.sandbox_id)
        context_files = (
            sorted(
                p.relative_to(context_dir).as_posix()
                for p in context_dir.rglob("*")
                if p.is_file()
            )
            if context_dir.is_dir()
            else []
        )
        layout = layouts.get(instance.layout_version)
        if layout.version >= 2:
            base_mounts = [
                {"target": "/workspace", "mode": "rw", "source": "work_area"},
                {"target": "/workspace/deliverables", "mode": "rw", "source": "work_area"},
                *[
                    {"target": f"/workspace/{name}", "mode": "ro", "source": "workspace_files"}
                    for name in layouts.WORKSPACE_FILES
                ],
                {"target": layout.inputs_target, "mode": "ro", "source": "inputs"},
                {"target": layout.context_target, "mode": "ro", "source": "context"},
                *(
                    [{"target": "/tmp", "mode": "rw", "source": "work_area_tmp"}]
                    if instance.tmp_bound
                    else []
                ),
            ]
        else:
            base_mounts = [
                {"target": "/workspace", "mode": "ro", "source": "platform"},
                {"target": "/workspace/work", "mode": "rw", "source": "work_area"},
                {"target": "/workspace/deliverables", "mode": "rw", "source": "work_area"},
                {"target": layout.inputs_target, "mode": "ro", "source": "inputs"},
                {"target": layout.context_target, "mode": "ro", "source": "context"},
            ]
        report = {
            "layout_version": layout.version,
            "cwd": layout.cwd,
            "mounts": [
                *base_mounts,
                *[
                    {
                        "target": m.target,
                        "mode": m.mode,
                        "source": f"role:{m.name}",
                        "bucket": m.bucket,
                        "prefix": m.prefix,
                        **({"exclude": list(m.exclude)} if m.exclude else {}),
                    }
                    for m in instance.mounts
                ],
            ],
            "inputs": {
                "files": input_files,
                "skipped": read_skipped(self.dirs.path(instance.sandbox_id)),
            },
            "context": {"files": context_files},
            "isolation": {
                "privileged": False,
                "fuse_device": False,
                "storage_credentials": False,
                "icc": False,
                "netguard": self.selftest.result.items.get("netguard_rules") is not None
                and self.selftest.result.items["netguard_rules"].ok,
                "api_token": True,
                "network": info.network if info else "",
                "network_mode": instance.network_mode,
                "checked_at": self.selftest.result.checked_at.isoformat()
                if self.selftest.result.checked_at
                else None,
            },
        }
        if layout.version >= 2:
            report["workspace_files"] = {
                "files": self.dirs.workspace_file_names(instance.sandbox_id)
            }
        return report

    def _require_safe(self, sandbox_type: str) -> None:
        failing = self.selftest.result.failing(sandbox_type)
        if failing:
            raise WorkAreaError(
                503,
                "isolation_unavailable",
                "v2 隔离前提不满足，拒绝分配（不回退到 v1）",
                failing=failing,
                capabilities=self.selftest.result.to_dict()["items"],
            )

    # ── 分配 ────────────────────────────────────────────────────────────────

    async def acquire(self, spec: AcquireSpec) -> tuple[WorkAreaInstance, bool]:
        """返回 (实例, 是否复用)。"""
        validate_spec(spec)
        self._require_safe(spec.sandbox_type)
        if spec.work_area_id in self._deleting:
            raise WorkAreaError(409, "work_area_deleting", "工作区正在删除")
        wanted, reasons = resolve_limits(
            spec.limits, HostCeiling.from_settings(settings), await self._manager.host_capacity()
        )
        async with self._locks[spec.work_area_id]:
            if spec.work_area_id in self._deleting:
                raise WorkAreaError(409, "work_area_deleting", "工作区正在删除")
            existing = self.registry.find_by_work_area(spec.work_area_id)
            if existing is not None:
                reused = await self._try_reuse(existing, spec, wanted)
                if reused is not None:
                    applied = "now" if reused.limits == wanted else "next_instance"
                    self._record_limits(reused, spec, applied, reasons)
                    return reused, True
            instance = WorkAreaInstance(
                sandbox_id=f"sb_{uuid.uuid4().hex[:16]}",
                work_area_id=spec.work_area_id,
                user_id=spec.user_id,
                role_id=spec.role_id,
                sandbox_type=spec.sandbox_type,
                api_token=secrets.token_urlsafe(32),
                mounts=tuple(spec.mounts),
                session_id=spec.session_id,
                turn_id=spec.turn_id,
                network_mode=spec.network_mode,
                layout_version=spec.layout_version,
                limits=wanted,
            )
            try:
                await self.registry.reserve(
                    instance,
                    max_per_role=spec.limits.quota.max_per_role,
                    max_per_user=spec.limits.quota.max_per_user,
                    max_instances=settings.HOST_MAX_INSTANCES,
                )
            except LimitExceeded as exc:
                raise WorkAreaError(
                    409,
                    f"{exc.scope}_limit",
                    f"{_LIMIT_SCOPES[exc.scope]}同时使用电脑的实例已达上限 {exc.limit}",
                    limit=exc.limit,
                    holders=[h.holder() for h in exc.holders],
                ) from exc
            try:
                await self._create(instance, spec)
            except WorkAreaError:
                await self._discard(instance, "create_failed")
                raise
            except Exception as exc:
                await self._discard(instance, "create_failed")
                logger.error(
                    f"v2 实例创建失败 | work_area={spec.work_area_id} | err={exc}"
                )
                raise WorkAreaError(
                    503,
                    "instance_start_failed",
                    f"实例创建失败：{public_error(exc, settings.WORK_AREA_ROOT, self._fs.root)}",
                ) from exc
            self._record_limits(instance, spec, "now", reasons)
            return instance, False

    def _record_limits(
        self, instance: WorkAreaInstance, spec: AcquireSpec, applied: str, reasons: tuple[str, ...]
    ) -> None:
        """记下本次 acquire 的策略回显；Hub 侧任务台账的保留期跟随实例实际在用的值。"""
        notes = reasons if applied == "now" else (*reasons, _PENDING_REASON)
        instance.effective_limits = limits_report(
            instance.limits, spec.limits.quota, applied=applied, reasons=notes
        )
        if instance.limits is not None:
            self.jobs.set_retention(
                instance.work_area_id, instance.limits.jobs.ledger_retention_seconds, time.time()
            )

    async def _try_reuse(
        self, existing: WorkAreaInstance, spec: AcquireSpec, wanted: InstanceLimits
    ) -> Optional[WorkAreaInstance]:
        """可复用则就地更新并返回；需重建则销毁旧实例返回 None；形状不同且忙则 409。

        电脑策略（``wanted``）不同：空闲则重建（``policy_changed``）；忙则照常复用，实例按原值继续跑，
        由调用方回显 ``applied=next_instance``。
        """
        if existing.user_id != spec.user_id or existing.role_id != spec.role_id:
            raise WorkAreaError(
                409,
                "work_area_owner_mismatch",
                "工作区属于其他用户或数字人",
                holders=[existing.holder()],
            )
        info = existing.container_info
        healthy = (
            existing.status == "ready"
            and info is not None
            and await self._manager.is_healthy(info.container_ip)
        )
        # /tmp 绑没绑不算形状差异：在跑的实例不为它重建（里面可能有任务），下次自然重建时再按请求绑定
        same_shape = (
            existing.layout_version == spec.layout_version
            and existing.sandbox_type == spec.sandbox_type
            and existing.mount_keys == tuple(sorted(m.key for m in spec.mounts))
            and {(m.name, m.target) for m in existing.mounts}
            == {(m.name, m.target) for m in spec.mounts}
        )
        if healthy and same_shape and existing.limits != wanted:
            activity = await self.activity(existing)
            if activity.get("idle"):
                logger.info(f"v2 实例重建 | id={existing.sandbox_id} | reason=policy_changed")
                await self._discard(existing, "policy_changed")
                return None
        if healthy and same_shape:
            try:
                await self._ensure_mounts_alive(existing)
            except Exception as exc:
                # 角色目录已坏，实例里的文件读写本就失败，重建是唯一出路
                logger.warning(
                    f"复用 v2 实例失败，重建 | id={existing.sandbox_id} | err={exc}"
                )
                await self._discard(existing, "mounts_dead")
                return None
            # 以下失败不销毁实例（里面可能有在跑的任务）：报错交给调用方重试
            try:
                await self._apply_network(existing, spec.network_mode)
            except Exception as exc:
                raise WorkAreaError(
                    503, "network_switch_failed", f"网络策略切换失败：{exc}"
                ) from exc
            await self._apply_views(
                existing, spec.inputs, spec.context, spec.workspace_files
            )
            if spec.tmp is not None:
                # 规则可能被热改：以最近一次请求为准
                await asyncio.to_thread(
                    self.work_areas.save_tmp_policy, existing.work_area_id, spec.tmp
                )
            await asyncio.to_thread(
                self._save_origin,
                existing,
                spec.session_id or existing.session_id,
                spec.turn_id,
            )
            existing.session_id = spec.session_id or existing.session_id
            existing.turn_id = spec.turn_id
            self.registry.touch(existing.sandbox_id)
            return existing
        if healthy:
            activity = await self.activity(existing)
            if not activity.get("idle"):
                raise WorkAreaError(
                    409,
                    "instance_busy",
                    "工作区实例正在运行任务，且本次请求的镜像、目录布局或角色目录与之不同",
                    holders=[dict(existing.holder(), activity=activity)],
                )
            reason = "shape_changed"
        else:
            reason = "unhealthy"
        logger.info(f"v2 实例重建 | id={existing.sandbox_id} | reason={reason}")
        await self._discard(existing, reason)
        return None

    async def _ensure_mounts_alive(self, instance: WorkAreaInstance) -> None:
        if not instance.mounts:
            return
        status = await self._fs.mount_status()
        dead = [m.name for m in instance.mounts if not status.get(m.key)]
        if dead:
            raise RuntimeError(f"角色目录挂载已失效：{dead}")

    async def _create(self, instance: WorkAreaInstance, spec: AcquireSpec) -> None:
        layout = layouts.get(instance.layout_version)
        await self.work_areas.ensure(instance.work_area_id)
        if layout.version >= 2:
            await self.work_areas.clear_v2_mountpoints(instance.work_area_id)
        self.dirs.create(instance.sandbox_id, layout.version)
        await asyncio.to_thread(
            self._save_origin, instance, spec.session_id, spec.turn_id
        )
        try:
            await self.mounts.acquire(instance.mounts)
        except asyncio.CancelledError:
            # 挂载层已回滚引用；实例尚未启动，但预留名额与实例目录也须一并释放。
            await self._discard(instance, "mount_cancelled")
            raise
        instance.mounts_held = True
        await self._apply_views(
            instance,
            spec.inputs or [],
            spec.context or {},
            spec.workspace_files if layout.version >= 2 else None,
        )
        sources = self.work_areas.bind_sources(instance.work_area_id)
        tmp_binds: list[Bind] = []
        if spec.tmp is not None and layout.version >= 2:
            await self.work_areas.ensure_tmp(instance.work_area_id)
            await asyncio.to_thread(
                self.work_areas.save_tmp_policy, instance.work_area_id, spec.tmp
            )
            # 上一个实例留下的运行时文件（任务日志、套接字、锁）总要清掉；回收时没清成的也在这里补
            await self._clear_tmp(instance.work_area_id, spec.tmp, starting=True)
            tmp_binds = [Bind(str(self.work_areas.tmp_dir(instance.work_area_id)), "/tmp", False)]
            instance.tmp_bound = True
        if layout.version >= 2:
            # 父目录先于子挂载（Docker 按目标路径深度排序，这里也按顺序列出）
            base_binds = [
                Bind(str(sources["work"]), "/workspace", False),
                Bind(str(sources["deliverables"]), "/workspace/deliverables", False),
                *[
                    Bind(
                        str(self.dirs.workspace_file(instance.sandbox_id, name)),
                        f"/workspace/{name}",
                        True,
                    )
                    for name in layouts.WORKSPACE_FILES
                ],
            ]
        else:
            base_binds = [
                Bind(str(self.dirs.root_dir(instance.sandbox_id)), "/workspace", True),
                Bind(str(sources["work"]), "/workspace/work", False),
                Bind(str(sources["deliverables"]), "/workspace/deliverables", False),
            ]
        binds = [
            *base_binds,
            *tmp_binds,
            Bind(
                str(self.dirs.inputs_dir(instance.sandbox_id)),
                layout.inputs_target,
                True,
            ),
            Bind(
                str(self.dirs.context_dir(instance.sandbox_id)),
                layout.context_target,
                True,
            ),
            *[
                Bind(
                    str(self.mounts.host_path(m.key)),
                    m.target,
                    m.mode == "ro",
                    "rslave",
                )
                # 父目录先于叠在其上的子挂载（默认位置下即 self 先于 diary）
                for m in sorted(instance.mounts, key=lambda m: m.target.count("/"))
            ],
        ]
        mount_layout = [
            {
                "name": m.name,
                "bucket": m.bucket,
                "prefix": m.prefix,
                "mode": m.mode,
                **({"exclude": list(m.extra_exclude)} if m.extra_exclude else {}),
                **({"target": m.explicit_target} if m.explicit_target else {}),
            }
            for m in instance.mounts
        ]
        hidden_roots = tuple(
            dict.fromkeys(d for m in instance.mounts for d in m.hidden_dirs)
        )
        mount_env = layout.mount_env(instance.mounts)
        info = await self._manager.run_wa_container(
            sandbox_id=instance.sandbox_id,
            work_area_id=instance.work_area_id,
            user_id=instance.user_id,
            role_id=instance.role_id,
            session_id=instance.session_id,
            sandbox_type=instance.sandbox_type,
            api_token=instance.api_token,
            binds=binds,
            mount_layout=mount_layout,
            # 只有带 target 的请求才传：没带的走布局默认环境，创建参数与以前逐项相同
            **({"mount_env": mount_env} if mount_env is not None else {}),
            tmp_bound=instance.tmp_bound,
            extra_env=spec.env or None,
            network=settings.wa_network_for_mode(spec.network_mode),
            limits=instance.limits,
            layout_version=layout.version,
            hidden_roots=hidden_roots,
        )
        instance.container_info = info
        instance.status = "ready"
        self.registry.touch(instance.sandbox_id)
        logger.info(
            f"v2 实例已分配 | id={instance.sandbox_id} | work_area={instance.work_area_id} "
            f"| user={instance.user_id} | role={instance.role_id} | layout=v{layout.version} "
            f"| mounts={[m.name for m in instance.mounts]}"
        )

    def _save_origin(
        self, instance: WorkAreaInstance, session_id: str, turn_id: str
    ) -> None:
        # Docker 标签不能在复用时改写；宿主记录保证重启后仍能恢复真实最近使用者。
        path = self.dirs.path(instance.sandbox_id) / "origin.json"
        temporary = path.with_suffix(".tmp")
        value = dict(
            schema_version=1,
            work_area_id=instance.work_area_id,
            user_id=instance.user_id,
            role_id=instance.role_id,
            session_id=session_id,
            turn_id=turn_id,
        )
        fd = os.open(temporary, os.O_WRONLY | os.O_CREAT | os.O_TRUNC, 0o600)
        with os.fdopen(fd, "w") as stream:
            json.dump(value, stream)
            stream.flush()
            os.fsync(stream.fileno())
        temporary.replace(path)

    def _restore_origin(self, instance: WorkAreaInstance) -> None:
        path = self.dirs.path(instance.sandbox_id) / "origin.json"
        instance.session_id = instance.turn_id = ""
        try:
            value = json.loads(path.read_text())
            if (
                value.get("schema_version") != 1
                or value.get("work_area_id") != instance.work_area_id
                or value.get("user_id") != instance.user_id
                or value.get("role_id") != instance.role_id
                or not isinstance(value.get("session_id"), str)
                or not isinstance(value.get("turn_id"), str)
            ):
                raise ValueError("执行来源与实例身份不一致")
        except FileNotFoundError:
            return
        except (OSError, ValueError, TypeError, AttributeError):
            logger.warning(
                "执行来源无法恢复，保留工作区但不猜测回合 sandbox={}",
                instance.sandbox_id,
            )
            return
        instance.session_id, instance.turn_id = value["session_id"], value["turn_id"]

    async def apply_network_all(
        self,
        mode: NetworkMode,
        *,
        user_id: Optional[str] = None,
        role_id: Optional[str] = None,
    ) -> tuple[list[dict], list[dict]]:
        """业务侧网络开关热改：把在册实例立即切到 ``mode``，返回 (已切换, 失败)。"""
        switched: list[dict] = []
        failed: list[dict] = []
        for instance in self.registry.list_all():
            if user_id and instance.user_id != user_id:
                continue
            if role_id and instance.role_id != role_id:
                continue
            async with self._locks[instance.work_area_id]:
                if self.registry.get(instance.sandbox_id) is not instance:
                    continue
                if instance.container_info is None or instance.network_mode == mode:
                    continue
                try:
                    await self._apply_network(instance, mode)
                except Exception as exc:
                    logger.warning(
                        f"v2 实例切网失败 | id={instance.sandbox_id} | err={exc}"
                    )
                    failed.append(
                        {
                            "sandbox_id": instance.sandbox_id,
                            "error": "network switch failed",
                        }
                    )
                    continue
            switched.append(
                {
                    "sandbox_id": instance.sandbox_id,
                    "work_area_id": instance.work_area_id,
                }
            )
        return switched, failed

    async def _apply_network(
        self, instance: WorkAreaInstance, mode: NetworkMode
    ) -> None:
        info = instance.container_info
        if info is None:
            return
        old_ip = info.container_ip
        await self._manager.switch_wa_network(info, mode)
        instance.network_mode = mode
        if info.container_ip != old_ip:
            try:
                await close_client(old_ip)
            except Exception:
                pass

    async def _apply_views(
        self,
        instance: WorkAreaInstance,
        inputs: Optional[list[InputFileSpec]],
        context: Optional[dict[str, str]],
        workspace_files: Optional[dict[str, str]] = None,
    ) -> None:
        """None = 不变；空列表 / 空字典 = 清空。"""
        if inputs is not None:
            await self._materialize(instance, inputs)
        if context is not None:
            await self._write_context(instance, context)
        if workspace_files is not None:
            await self._write_workspace_files(instance, workspace_files)

    async def _materialize(
        self, instance: WorkAreaInstance, files: list[InputFileSpec]
    ) -> dict:
        try:
            return await self.inputs.materialize(
                self.dirs.path(instance.sandbox_id), instance.user_id, files
            )
        except ValueError as exc:
            raise WorkAreaError(400, "invalid_inputs", str(exc)) from exc
        except InputsError as exc:
            raise WorkAreaError(422, "inputs_unavailable", str(exc)) from exc

    async def _write_context(
        self, instance: WorkAreaInstance, files: dict[str, str]
    ) -> list[str]:
        try:
            return await asyncio.to_thread(
                self.dirs.write_context, instance.sandbox_id, files
            )
        except ValueError as exc:
            raise WorkAreaError(400, "invalid_context", str(exc)) from exc

    async def _write_workspace_files(
        self, instance: WorkAreaInstance, files: dict[str, str]
    ) -> list[str]:
        if instance.layout_version < 2:
            raise WorkAreaError(
                400, "workspace_files_unsupported", "workspace_files 只在布局 v2 的实例上可用"
            )
        try:
            return await asyncio.to_thread(
                self.dirs.write_workspace_files, instance.sandbox_id, files
            )
        except ValueError as exc:
            raise WorkAreaError(400, "invalid_workspace_files", str(exc)) from exc

    # ── 释放 / 更新 ─────────────────────────────────────────────────────────

    def get(
        self, sandbox_id: str, *, include_quiesced: bool = False
    ) -> WorkAreaInstance:
        instance = self.registry.get(sandbox_id)
        if instance is None or instance.status not in (
            {"ready", "quiesced"} if include_quiesced else {"ready"}
        ):
            raise WorkAreaError(404, "sandbox_not_found", f"实例 {sandbox_id!r} 不存在")
        return instance

    async def release(
        self, sandbox_id: str, reason: str = "release"
    ) -> WorkAreaInstance:
        instance = self.get(sandbox_id, include_quiesced=True)
        async with self._locks[instance.work_area_id]:
            current = self.registry.get(sandbox_id)
            if current is None:
                raise WorkAreaError(
                    404, "sandbox_not_found", f"实例 {sandbox_id!r} 不存在"
                )
            await self._discard(current, reason)
            return current

    async def quiesce(self, sandbox_id: str) -> None:
        """停止租户全部进程，保留挂载和登记，让平台随后归档并释放。"""
        instance = self.get(sandbox_id, include_quiesced=True)
        async with self._locks[instance.work_area_id]:
            current = self.get(sandbox_id, include_quiesced=True)
            if current.container_info is not None:
                if current.status == "ready":
                    await self.activity(current)  # 停止前最后一次任务观测
                await self._manager.stop_wa_container(
                    current.container_info.container_id
                )
                # 进程已全部停止：仍未结束的任务最迟在此刻结束
                self.jobs.settle_sandbox(current.work_area_id, sandbox_id, time.time())
                # 归档失败后停止实例仍在登记；下一次申请必须重建，不能报告复用成功。
                current.status = "quiesced"

    async def set_files_cutover(self, enabled: bool) -> None:
        """排空窗口内持久化切换状态并重建网关；失败保留排空，交由发布流程回滚。"""
        marker = Path(settings.WORK_AREA_ROOT) / ".files-cutover.json"
        marker.parent.mkdir(parents=True, exist_ok=True)
        if enabled:
            temporary = marker.with_suffix(".tmp")
            temporary.write_text(
                json.dumps(
                    {
                        "schema_version": 1,
                        "since": datetime.now(timezone.utc).isoformat(),
                    }
                )
            )
            temporary.replace(marker)
        else:
            marker.unlink(missing_ok=True)
        await self._manager.ensure_gateway()
        await self._manager.ensure_wa_gateway()

    async def update_inputs(self, sandbox_id: str, files: list[InputFileSpec]) -> dict:
        instance = self.get(sandbox_id)
        async with self._locks[instance.work_area_id]:
            result = await self._materialize(self.get(sandbox_id), files)
        self.registry.touch(sandbox_id)
        return result

    async def update_context(
        self,
        sandbox_id: str,
        files: Optional[dict[str, str]],
        workspace_files: Optional[dict[str, str]] = None,
    ) -> tuple[list[str], list[str]]:
        """``files`` / ``workspace_files`` 各自 None = 不变；返回 (context 文件, workspace 文件)。"""
        instance = self.get(sandbox_id)
        async with self._locks[instance.work_area_id]:
            current = self.get(sandbox_id)
            if workspace_files is not None and current.layout_version < 2:
                raise WorkAreaError(
                    400, "workspace_files_unsupported", "workspace_files 只在布局 v2 的实例上可用"
                )
            if workspace_files is not None:
                try:
                    validate_workspace_files(workspace_files)
                except ValueError as exc:
                    raise WorkAreaError(400, "invalid_workspace_files", str(exc)) from exc
            written = (
                await self._write_context(current, files) if files is not None else []
            )
            extra = (
                await self._write_workspace_files(current, workspace_files)
                if workspace_files is not None
                else []
            )
        self.registry.touch(sandbox_id)
        return written, extra

    async def _probe_terminal(self, instance: WorkAreaInstance) -> dict:
        info = instance.container_info
        async with httpx.AsyncClient(timeout=5.0, trust_env=False) as client:
            response = await client.get(
                f"http://{info.container_ip}:{SANDBOX_API_PORT}/api/terminal/activity",
                headers={SANDBOX_TOKEN_HEADER: instance.api_token},
            )
            response.raise_for_status()
            return response.json()

    async def activity(self, instance: WorkAreaInstance) -> dict:
        """容器内终端活性；不刷新 last_active_at（否则兜底 TTL 永远不触发）。

        同时是一次任务观测：容器回报的任务清单并入工作区任务台账，``jobs_known`` 表示
        本次观测是否拿到了完整清单（旧镜像不回报清单时为 False）。
        """
        info = instance.container_info
        if info is None:
            return {"known": False, "idle": False, "jobs_known": False, "error": "instance starting"}
        token = self.jobs.observation_token(instance.sandbox_id)
        try:
            data = await self._probe_terminal(instance)
            counts = [
                data.get("running_jobs"),
                data.get("live_panes"),
                data.get("marked_processes"),
            ]
            if any(type(v) is not int or v < 0 for v in counts):
                raise ValueError("invalid activity counters")
        except Exception as exc:
            return {"known": False, "idle": False, "jobs_known": False, "error": str(exc)}
        try:
            report = parse_report(data)
        except ValueError as exc:
            logger.warning(f"实例任务清单无效 | id={instance.sandbox_id} | err={exc}")
            report = None
        if report is not None:
            self.jobs.merge(instance.work_area_id, instance.sandbox_id, report, time.time(), token)
        # 运行中的长驻进程（引擎）已计入 running_jobs；单列出来供平台区分。旧镜像没有该字段 → None
        procs = data.get("running_procs")
        return {
            "known": True,
            "idle": all(v == 0 for v in counts),
            "running_jobs": counts[0],
            "running_procs": procs if type(procs) is int and procs >= 0 else None,
            "live_panes": counts[1],
            "marked_processes": counts[2],
            "last_active_at": instance.last_active_at.isoformat(),
            "jobs_known": report is not None,
        }

    def origin_header(self, instance: WorkAreaInstance) -> dict[str, str]:
        """经 proxy 启动终端任务时交给容器的来源（请求时实例当前的会话与回合）。"""
        value = json.dumps(
            {"session_id": instance.session_id, "turn_id": instance.turn_id},
            ensure_ascii=True,
            separators=(",", ":"),
        )
        return {JOB_ORIGIN_HEADER: value}

    @contextlib.asynccontextmanager
    async def terminal_start(self, instance: WorkAreaInstance):
        """包住一次经 proxy 的终端任务启动请求：请求开始前落盘「有未观测启动」。"""
        self.jobs.start_begin(instance.work_area_id, instance.sandbox_id, time.time())
        try:
            yield
        finally:
            self.jobs.start_end(instance.sandbox_id)

    async def job_report(
        self, work_area_id: str, *, wait: float = 0.0, since: Optional[int] = None
    ) -> dict:
        """``GET /v2/work-areas/{id}/jobs``：工作区任务来源清单（契约见 createrole_com_api#38 C.2）。

        ``wait`` > 0 时长轮询（SandboxHub#90）：台账的结束序号超过 ``since``（不带则取本次调用
        开始时的序号）即返回，否则每 ``JOBS_POLL_INTERVAL`` 秒观测一次直到 ``wait`` 用完（上限
        ``work_area.jobs_wait_max``，0 = 不限）。响应的
        ``cursor`` 是返回时的结束序号，下次原样作 ``since``。``since`` 比当前序号还大（工作区
        删除重建后序号归零）按「有变化」立即返回。
        """
        cap = settings.WORK_AREA_JOBS_WAIT_MAX
        wait = max(wait, 0.0)
        deadline = time.monotonic() + (min(wait, cap) if cap > 0 else wait)
        while True:
            report = await self._job_report_once(work_area_id)
            seq = report.pop("_seq")
            report["cursor"] = str(seq)
            if since is None:
                since = seq
            if seq != since or time.monotonic() >= deadline:
                return report
            await asyncio.sleep(min(JOBS_POLL_INTERVAL, max(0.0, deadline - time.monotonic())))

    async def _job_report_once(self, work_area_id: str) -> dict:
        if not valid_id(work_area_id):
            raise WorkAreaError(400, "invalid_request", f"work_area_id 非法：{work_area_id!r}")
        instance = self.registry.find_by_work_area(work_area_id)
        if (
            instance is None
            and not self.work_areas.exists(work_area_id)
            and not self.jobs.exists(work_area_id)
        ):
            raise WorkAreaError(404, "work_area_not_found", f"工作区 {work_area_id!r} 不存在")
        live = {s for s, wa in self._discarding.items() if wa == work_area_id}
        observed = not live  # 正在销毁：任务尚未结算
        if instance is not None:
            live.add(instance.sandbox_id)
            if instance.status == "ready":
                report = await self.activity(instance)
                observed = observed and report.get("jobs_known") is True
        now = time.time()
        jobs, complete = self.jobs.snapshot(work_area_id, live, now)
        return {
            "known": observed and complete,
            "now": iso_utc(now),
            "jobs": jobs,
            "_seq": self.jobs.seq(work_area_id, now),
        }

    async def delete_work_area(self, work_area_id: str, *, force: bool = False) -> dict:
        if not valid_id(work_area_id):
            raise WorkAreaError(
                400, "invalid_request", f"work_area_id 非法：{work_area_id!r}"
            )
        if work_area_id in self._deleting:
            raise WorkAreaError(409, "work_area_deleting", "工作区正在删除")
        self._deleting.add(work_area_id)
        try:
            async with self._locks[work_area_id]:
                instance = self.registry.find_by_work_area(work_area_id)
                if instance is not None:
                    if not force:
                        raise WorkAreaError(
                            409,
                            "work_area_in_use",
                            "工作区仍有实例，先释放或带 force=true",
                            holders=[instance.holder()],
                        )
                    await self._discard(instance, "work_area_deleted")
                result = await self.work_areas.remove(work_area_id)
                self.jobs.remove(work_area_id)
                return result
        finally:
            self._deleting.discard(work_area_id)

    def is_deleting(self, work_area_id: str) -> bool:
        return work_area_id in self._deleting

    async def _discard(self, instance: WorkAreaInstance, reason: str) -> None:
        """摘册 + 销毁容器 + 释放挂载引用 + 删实例目录（工作区不动）。

        销毁前尽力做最后一次任务观测；销毁后仍未结束的任务按销毁时刻结束。
        """
        self._discarding[instance.sandbox_id] = instance.work_area_id
        try:
            await self.registry.remove(instance.sandbox_id)
            info = instance.container_info
            if info is not None:
                if instance.status == "ready" and reason not in _UNREACHABLE_REASONS:
                    await self.activity(instance)
                try:
                    await close_client(info.container_ip)
                except Exception:
                    pass
                await self._manager.remove_container(info.container_id)
            self.jobs.settle_sandbox(instance.work_area_id, instance.sandbox_id, time.time())
        finally:
            self._discarding.pop(instance.sandbox_id, None)
        if instance.mounts_held:
            instance.mounts_held = False
            await self.mounts.release(instance.mount_keys)
        self.dirs.remove(instance.sandbox_id)
        if instance.tmp_bound and instance.work_area_id not in self._deleting:
            policy = await asyncio.to_thread(
                self.work_areas.load_tmp_policy, instance.work_area_id
            )
            if policy is not None:
                await self._clear_tmp(instance.work_area_id, policy, starting=False)
        logger.info(
            f"v2 实例已销毁 | id={instance.sandbox_id} | work_area={instance.work_area_id} | reason={reason}"
        )

    async def _clear_tmp(self, work_area_id: str, policy: TmpPolicy, *, starting: bool) -> None:
        """按清理规则清实例 /tmp 的宿主目录；失败只记日志（下次启动实例前会再清一遍）。

        回收时：``clear_on_release`` 清空除 ``outputs/`` 外的全部内容，否则不动临时文件。
        启动前：同上，另外总会清掉上一个实例的运行时文件。两处都按保留时长清 ``outputs/``。
        """
        if policy.clear_on_release:
            mode = "all"
        else:
            mode = "runtime" if starting else "none"
        if mode == "none" and policy.outputs_keep_seconds <= 0:
            return
        try:
            result = await self.work_areas.clear_tmp(
                work_area_id, mode, policy.outputs_keep_seconds
            )
        except Exception as exc:
            logger.warning(f"清理实例 /tmp 失败 | work_area={work_area_id} | mode={mode} | err={exc}")
            return
        logger.info(
            f"实例 /tmp 已清理 | work_area={work_area_id} | when={'start' if starting else 'release'} "
            f"| mode={mode} | removed={result.get('removed')} | outputs_removed={result.get('outputs_removed')}"
        )

    # ── 对账 ────────────────────────────────────────────────────────────────

    async def reconcile_once(self) -> None:
        if not settings.WORK_AREA_ENABLED:
            return
        if not self.started:
            await self.startup()
            if not self.started:
                return
        if await self._fs.ensure():
            logger.warning("cr-fs 已重建或重启，角色目录挂载全部失效：销毁全部 v2 实例")
            for instance in self.registry.list_all():
                await self._discard(instance, "fs_sidecar_restarted")
            self.mounts.reset()
        try:
            await self._manager.ensure_wa_gateway()
            await self.netguard.apply()
        except Exception as exc:
            logger.warning(f"v2 网关 / netguard 保活失败 | err={exc}")

        managed = [c for c in await self._manager.list_managed() if c.is_v2]
        now = datetime.now(tz=timezone.utc)
        running = {c.container_id: c for c in managed if c.status == "running"}
        for c in managed:
            if c.status != "running":
                await self._manager.remove_container(c.container_id)
        for instance in self.registry.list_ready():
            info = instance.container_info
            actual = running.get(info.container_id) if info else None
            if actual is None:
                await self._discard(instance, "container_gone")
                continue
            if actual.container_ip and actual.container_ip != info.container_ip:
                old_ip = info.container_ip
                info.container_ip = actual.container_ip
                info.network = actual.network or info.network
                try:
                    await close_client(old_ip)
                except Exception:
                    pass
            ttl = settings.WORK_AREA_IDLE_BACKSTOP_TTL
            if ttl > 0 and (now - instance.last_active_at).total_seconds() > ttl:
                await self._discard(instance, "idle_backstop_ttl")
            elif self.jobs.needs_observation(
                instance.work_area_id, instance.sandbox_id, time.time()
            ):
                # 有未观测的启动或未结束的任务：周期观测，缩小实例意外消失时的来源空白
                await self.activity(instance)
        tracked = self.registry.tracked_container_ids()
        starting = {
            r.sandbox_id for r in self.registry.list_all() if r.status == "starting"
        }
        for c in running.values():
            if c.container_id in tracked or c.labels.get(SANDBOX_ID_LABEL) in starting:
                continue
            age = (now - c.created_at).total_seconds() if c.created_at else 0.0
            if age > settings.ORPHAN_GRACE_SECONDS:
                logger.warning(f"销毁不在册的 v2 孤儿实例 | name={c.container_name}")
                await self._manager.remove_container(c.container_id)
        try:
            await self.mounts.sweep(settings.ROLE_MOUNT_UNMOUNT_GRACE)
        except Exception as exc:
            logger.warning(f"角色目录挂载清理失败 | err={exc}")
        await self.inputs.evict()
        if (
            time.monotonic() - self._last_selftest
            >= settings.WORK_AREA_SELFTEST_INTERVAL
        ):
            await self.run_selftest()
