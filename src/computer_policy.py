"""
电脑策略（参数 P5a，SandboxHub#111）：后端每次 acquire 下发，Hub 照做并回显生效值。

- 资源（请求的 ``limits``）：内存、CPU、进程数、``/dev/shm``，建容器时设置；
- 任务（``jobs``）：后台任务最长存活、同时在跑数、任务清单与日志的保留期，建容器时以 env 注入容器 app；
- 配额（``quota``）：每个数字人、每个用户同时存活的实例数，占名额（reserve）时执行。

请求 0 = 平台不限，不认识这些字段的后端不发，就是全 0；此时资源取宿主天花板，任务与配额真的不限。
shm 例外：Docker 没有「不限」，0 = 取宿主默认 ``host.default_shm_mb``。宿主天花板（system.yaml 的
``host.*``，资源默认就封顶）兜底：请求 0 取天花板，天花板 0 取请求，都不为 0 取较小值，截断写进
``reasons``。最后再按宿主实际能力（核数、内存、pid_max）截断：配错的值（如 cpus 超过宿主核数，
Docker 会拒绝建容器）不能让所有申请失败，照常创建并写明原因。

实例建好后不热改（``docker update`` 改不了 shm 和任务 env，一半能改一半不能更难解释）：值不同且实例
空闲就重建，正忙就保留旧实例，回显它实际在用的值并标 ``applied=next_instance``。
"""
from __future__ import annotations

from dataclasses import asdict, dataclass, field
from typing import Literal, Optional

SCHEMA_VERSION = 1
MIB = 1024 * 1024
NANO = 10**9

Applied = Literal["now", "next_instance"]

# 容器 app 读取的任务上限 env（images/ubuntu/app/tools/bash.py），值取自请求的 jobs 块
_JOB_ENV = {
    "max_lifetime_seconds": "SANDBOX_JOB_MAX_LIFETIME",
    "max_live": "SANDBOX_JOB_MAX_LIVE",
    "ledger_retention_seconds": "SANDBOX_JOB_LEDGER_RETENTION",
    "log_retention_seconds": "SANDBOX_JOB_LOG_RETENTION",
}


def _cpus(value: float) -> float:
    """CPU 核数按 Docker 的 NanoCpus 精度规整，请求值与从容器读回的值可直接比较。"""
    return round(value * NANO) / NANO


@dataclass(frozen=True)
class Resources:
    memory_mb: int = 0
    cpus: float = 0.0
    pids: int = 0
    shm_mb: int = 0

    def to_dict(self) -> dict:
        return asdict(self)


@dataclass(frozen=True)
class JobLimits:
    max_lifetime_seconds: int = 0
    max_live: int = 0
    ledger_retention_seconds: int = 0
    log_retention_seconds: int = 0

    def to_dict(self) -> dict:
        return asdict(self)

    def env(self) -> dict[str, str]:
        return {name: str(getattr(self, key)) for key, name in _JOB_ENV.items()}

    @classmethod
    def from_env(cls, env: dict[str, str]) -> Optional["JobLimits"]:
        """从容器 env 读回；缺项或不是非负整数返回 None（未知）。"""
        values: dict[str, int] = {}
        for key, name in _JOB_ENV.items():
            raw = env.get(name)
            if raw is None or not raw.isdigit():
                return None
            values[key] = int(raw)
        return cls(**values)


@dataclass(frozen=True)
class Quota:
    max_per_role: int = 0
    max_per_user: int = 0

    def to_dict(self) -> dict:
        return asdict(self)


@dataclass(frozen=True)
class ComputerLimits:
    """一次 acquire 带来的电脑策略（请求值，未经宿主天花板）。"""

    resources: Resources = field(default_factory=Resources)
    jobs: JobLimits = field(default_factory=JobLimits)
    quota: Quota = field(default_factory=Quota)


@dataclass(frozen=True)
class HostCeiling:
    """宿主天花板（system.yaml 的 ``host.*``），0 = 不封顶；``default_shm_mb`` 是请求 shm_mb=0 时的取值。"""

    max_instances: int
    cpus: float
    memory_mb: int
    pids: int
    shm_mb: int
    default_shm_mb: int

    @classmethod
    def from_settings(cls, settings) -> "HostCeiling":
        return cls(
            max_instances=settings.HOST_MAX_INSTANCES,
            cpus=settings.HOST_CEILING_CPUS,
            memory_mb=settings.HOST_CEILING_MEMORY_MB,
            pids=settings.HOST_CEILING_PIDS,
            shm_mb=settings.HOST_CEILING_SHM_MB,
            default_shm_mb=settings.HOST_DEFAULT_SHM_MB,
        )


@dataclass(frozen=True)
class HostCapacity:
    """宿主实际能力：Docker 报的核数与内存、内核 pid_max。0 = 读不出，不按它截断。"""

    cpus: float
    memory_mb: int
    pids: int


@dataclass(frozen=True)
class InstanceLimits:
    """实例实际在用的资源与任务上限：建容器时定下，之后不变。"""

    resources: Resources
    jobs: JobLimits

    def docker_kwargs(self) -> dict:
        r = self.resources
        kwargs: dict = {"shm_size": f"{r.shm_mb}m"}
        if r.memory_mb:
            # 交换区上限不写时 Docker 再给一倍，实际能用到两倍内存；写成同值就不用交换区。
            kwargs["mem_limit"] = kwargs["memswap_limit"] = f"{r.memory_mb}m"
        if r.cpus:
            kwargs["nano_cpus"] = round(r.cpus * NANO)
        if r.pids:
            kwargs["pids_limit"] = r.pids
        return kwargs

    @classmethod
    def from_container(cls, host_config: dict, env: dict[str, str]) -> Optional["InstanceLimits"]:
        """从 Docker 的 HostConfig 与容器 env 读回实际值（Hub 重启收养用）；任务 env 读不出返回 None。"""
        jobs = JobLimits.from_env(env)
        if jobs is None:
            return None

        def positive(key: str) -> int:
            value = host_config.get(key)
            return value if type(value) is int and value > 0 else 0

        resources = Resources(
            memory_mb=positive("Memory") // MIB,
            cpus=_cpus(positive("NanoCpus") / NANO),
            pids=positive("PidsLimit"),
            shm_mb=positive("ShmSize") // MIB,
        )
        return cls(resources=resources, jobs=jobs)


def _num(value) -> str:
    """说明里的数字：整数原样（大数不写成科学计数），小数去掉多余的 0。"""
    return str(value) if isinstance(value, int) else f"{value:g}"


def _cap(name: str, requested, ceiling, reasons: list[str]):
    """请求 0 → 天花板；天花板 0 → 请求；都不为 0 → 较小值（截断写进 reasons）。"""
    if not ceiling:
        return requested
    if not requested:
        return ceiling
    if requested > ceiling:
        reasons.append(f"{name} 请求 {_num(requested)}，宿主上限 {_num(ceiling)}")
        return ceiling
    return requested


def _fit(name: str, value, capacity, what: str, reasons: list[str]):
    """超过宿主实际能力就截到能力值并写明（0 = 不限，不截；能力读不出为 0，也不截）。"""
    if capacity and value > capacity:
        reasons.append(f"{name} {_num(value)} 超过{what} {_num(capacity)}，已按{what}截断")
        return capacity
    return value


def resolve(
    requested: ComputerLimits, host: HostCeiling, capacity: HostCapacity
) -> tuple[InstanceLimits, tuple[str, ...]]:
    """请求值 + 宿主天花板 + 宿主实际能力 → 实例应使用的值与截断说明。任务上限原样采用。"""
    reasons: list[str] = []
    r = requested.resources
    memory_mb = _cap("memory_mb", r.memory_mb, host.memory_mb, reasons)
    cpus = _cap("cpus", r.cpus, host.cpus, reasons)
    pids = _cap("pids", r.pids, host.pids, reasons)
    if r.shm_mb:
        shm_mb = _cap("shm_mb", r.shm_mb, host.shm_mb, reasons)
    else:
        # 没请求就取宿主默认；默认值超过宿主自己的天花板不算截断请求，不写说明
        shm_mb = _cap("shm_mb", host.default_shm_mb, host.shm_mb, [])
    resources = Resources(
        memory_mb=_fit("memory_mb", memory_mb, capacity.memory_mb, "宿主内存", reasons),
        cpus=_cpus(_fit("cpus", cpus, capacity.cpus, "宿主核数", reasons)),
        pids=_fit("pids", pids, capacity.pids, "宿主进程数上限", reasons),
        # /dev/shm 是内存里的 tmpfs
        shm_mb=_fit("shm_mb", shm_mb, capacity.memory_mb, "宿主内存", reasons),
    )
    return InstanceLimits(resources=resources, jobs=requested.jobs), tuple(reasons)


def report(
    limits: Optional[InstanceLimits],
    quota: Quota,
    *,
    applied: Applied,
    reasons: tuple[str, ...] = (),
) -> dict:
    """acquire 响应的 ``effective_limits``。``limits`` / ``jobs`` 为 None：实例的实际值读不出（旧版 Hub 建的实例）。"""
    return {
        "schema_version": SCHEMA_VERSION,
        "limits": limits.resources.to_dict() if limits is not None else None,
        "jobs": limits.jobs.to_dict() if limits is not None else None,
        "quota": quota.to_dict(),
        "applied": applied,
        "reasons": list(reasons),
    }
