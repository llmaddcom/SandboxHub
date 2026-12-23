"""电脑策略（#111）：请求 + 宿主天花板 → 实例实际使用的值；Docker 参数与任务 env；从容器读回。"""
from __future__ import annotations

import pytest

from src.computer_policy import (
    ComputerLimits,
    HostCapacity,
    HostCeiling,
    InstanceLimits,
    JobLimits,
    Quota,
    Resources,
    report,
    resolve,
)

MIB = 1024 * 1024
# 宿主能力读不出：不按它截断
NO_CAPACITY = HostCapacity(cpus=0.0, memory_mb=0, pids=0)
# 默认天花板（system.yaml 与代码默认）
DEFAULT_CEILING = HostCeiling(
    max_instances=0, cpus=4.0, memory_mb=8192, pids=8192, shm_mb=2048, default_shm_mb=2048
)


def _host(**kw) -> HostCeiling:
    values = dict(max_instances=0, cpus=0.0, memory_mb=0, pids=0, shm_mb=0, default_shm_mb=2048)
    values.update(kw)
    return HostCeiling(**values)


def test_unsent_policy_is_unlimited_with_host_default_shm():
    """旧后端不发电脑策略：资源、任务全 0 = 不限，shm 取宿主默认（Docker 没有「不限」）。"""
    limits, reasons = resolve(ComputerLimits(), _host(), NO_CAPACITY)
    assert limits == InstanceLimits(Resources(shm_mb=2048), JobLimits())
    assert reasons == ()


@pytest.mark.parametrize(
    ("requested", "ceiling", "expected", "truncated"),
    [
        (0, 0, 0, False),        # 都不限
        (0, 8192, 8192, False),  # 请求 0 取天花板
        (4096, 0, 4096, False),  # 天花板 0 取请求
        (4096, 8192, 4096, False),
        (16384, 8192, 8192, True),  # 都不为 0 取较小值，截断写明
    ],
)
def test_ceiling_rule(requested, ceiling, expected, truncated):
    limits, reasons = resolve(
        ComputerLimits(resources=Resources(memory_mb=requested)), _host(memory_mb=ceiling), NO_CAPACITY
    )
    assert limits.resources.memory_mb == expected
    assert bool(reasons) is truncated
    if truncated:
        assert reasons == ("memory_mb 请求 16384，宿主上限 8192",)


@pytest.mark.parametrize(
    ("requested", "expected", "truncated"),
    [
        # 平台没下发或下发 0：取天花板，不算截断
        (Resources(), Resources(memory_mb=8192, cpus=4.0, pids=8192, shm_mb=2048), []),
        # 平台默认下发的 2 核 / 4 GiB / 4096：原样采用
        (
            Resources(memory_mb=4096, cpus=2, pids=4096),
            Resources(memory_mb=4096, cpus=2.0, pids=4096, shm_mb=2048),
            [],
        ),
        (
            Resources(memory_mb=65536, cpus=16, pids=100000, shm_mb=8192),
            Resources(memory_mb=8192, cpus=4.0, pids=8192, shm_mb=2048),
            [
                "memory_mb 请求 65536，宿主上限 8192",
                "cpus 请求 16，宿主上限 4",
                "pids 请求 100000，宿主上限 8192",
                "shm_mb 请求 8192，宿主上限 2048",
            ],
        ),
    ],
)
def test_default_ceilings(requested, expected, truncated):
    capacity = HostCapacity(cpus=20.0, memory_mb=124608, pids=4194304)
    limits, reasons = resolve(ComputerLimits(resources=requested), DEFAULT_CEILING, capacity)
    assert limits.resources == expected and list(reasons) == truncated


def test_default_ceilings_on_a_host_smaller_than_them():
    """宿主比默认天花板还小：截到宿主实际值并写明，Docker 不会因核数超限拒绝建容器。"""
    capacity = HostCapacity(cpus=2.0, memory_mb=1024, pids=4096)
    limits, reasons = resolve(ComputerLimits(), DEFAULT_CEILING, capacity)
    assert limits.resources == Resources(memory_mb=1024, cpus=2.0, pids=4096, shm_mb=1024)
    assert [r.split()[0] for r in reasons] == ["memory_mb", "cpus", "pids", "shm_mb"]


def test_all_resources_capped_and_jobs_passed_through():
    jobs = JobLimits(max_lifetime_seconds=5, max_live=3, ledger_retention_seconds=60, log_retention_seconds=30)
    requested = ComputerLimits(resources=Resources(memory_mb=512, cpus=4, pids=4096, shm_mb=4096), jobs=jobs)
    limits, reasons = resolve(requested, _host(cpus=1.5, pids=1024, shm_mb=1024), NO_CAPACITY)
    assert limits.resources == Resources(memory_mb=512, cpus=1.5, pids=1024, shm_mb=1024)
    assert limits.jobs == jobs  # 任务上限没有宿主天花板
    assert [r.split()[0] for r in reasons] == ["cpus", "pids", "shm_mb"]


def test_default_shm_is_capped_silently():
    """宿主默认 shm 超过宿主自己的天花板：取天花板，不算截断请求。"""
    limits, reasons = resolve(ComputerLimits(), _host(shm_mb=512), NO_CAPACITY)
    assert limits.resources.shm_mb == 512 and reasons == ()


def test_docker_kwargs_only_set_given_limits():
    full = InstanceLimits(Resources(memory_mb=512, cpus=1.5, pids=256, shm_mb=64), JobLimits())
    assert full.docker_kwargs() == {
        "shm_size": "64m", "mem_limit": "512m", "memswap_limit": "512m", "nano_cpus": 1_500_000_000, "pids_limit": 256,
    }
    unlimited = InstanceLimits(Resources(shm_mb=2048), JobLimits())
    assert unlimited.docker_kwargs() == {"shm_size": "2048m"}


def test_job_env_round_trip():
    jobs = JobLimits(max_lifetime_seconds=5, max_live=3, ledger_retention_seconds=60, log_retention_seconds=0)
    env = jobs.env()
    assert env == {
        "SANDBOX_JOB_MAX_LIFETIME": "5",
        "SANDBOX_JOB_MAX_LIVE": "3",
        "SANDBOX_JOB_LEDGER_RETENTION": "60",
        "SANDBOX_JOB_LOG_RETENTION": "0",
    }
    assert JobLimits.from_env(env) == jobs
    assert JobLimits.from_env({k: v for k, v in env.items() if k != "SANDBOX_JOB_MAX_LIVE"}) is None
    assert JobLimits.from_env(dict(env, SANDBOX_JOB_MAX_LIVE="-1")) is None


@pytest.mark.parametrize("cpus", [0.3, 1.5, 2.0, 0.01])
def test_read_back_from_container_equals_resolved(cpus):
    """Hub 重启后从 HostConfig + env 读回的值与当初请求解析出的值逐项相等（复用判定靠它）。"""
    requested = ComputerLimits(
        resources=Resources(memory_mb=512, cpus=cpus, pids=256, shm_mb=64),
        jobs=JobLimits(max_lifetime_seconds=5, max_live=3),
    )
    wanted, _ = resolve(requested, _host(), NO_CAPACITY)
    kwargs = wanted.docker_kwargs()
    host_config = {
        "Memory": 512 * MIB,
        "NanoCpus": kwargs["nano_cpus"],
        "PidsLimit": kwargs["pids_limit"],
        "ShmSize": 64 * MIB,
    }
    assert InstanceLimits.from_container(host_config, wanted.jobs.env()) == wanted


def test_read_back_unlimited_and_unknown():
    jobs_env = JobLimits().env()
    # Docker 对「不限」的几种写法：0、None、-1
    host_config = {"Memory": 0, "NanoCpus": None, "PidsLimit": -1, "ShmSize": 2048 * MIB}
    assert InstanceLimits.from_container(host_config, jobs_env) == InstanceLimits(
        Resources(shm_mb=2048), JobLimits()
    )
    assert InstanceLimits.from_container({}, {}) is None  # 任务 env 读不出 = 未知


def test_report_shape():
    limits = InstanceLimits(Resources(memory_mb=8192, shm_mb=2048), JobLimits(max_live=3))
    assert report(limits, Quota(max_per_user=4), applied="now", reasons=("x",)) == {
        "schema_version": 1,
        "limits": {"memory_mb": 8192, "cpus": 0.0, "pids": 0, "shm_mb": 2048},
        "jobs": {
            "max_lifetime_seconds": 0, "max_live": 3,
            "ledger_retention_seconds": 0, "log_retention_seconds": 0,
        },
        "quota": {"max_per_role": 0, "max_per_user": 4},
        "applied": "now",
        "reasons": ["x"],
    }
    unknown = report(None, Quota(), applied="next_instance")
    assert unknown["limits"] is None and unknown["jobs"] is None and unknown["applied"] == "next_instance"


def test_over_host_capacity_is_truncated_not_failed():
    """超管配错（cpus 超过宿主核数，Docker 会拒绝建容器）：按宿主能力截断照常创建，并写明原因。"""
    capacity = HostCapacity(cpus=32.0, memory_mb=65536, pids=4194304)
    requested = ComputerLimits(resources=Resources(memory_mb=131072, cpus=64, pids=10**7, shm_mb=100000))
    limits, reasons = resolve(requested, _host(), capacity)
    assert limits.resources == Resources(memory_mb=65536, cpus=32.0, pids=4194304, shm_mb=65536)
    assert reasons == (
        "memory_mb 131072 超过宿主内存 65536，已按宿主内存截断",
        "cpus 64 超过宿主核数 32，已按宿主核数截断",
        "pids 10000000 超过宿主进程数上限 4194304，已按宿主进程数上限截断",
        "shm_mb 100000 超过宿主内存 65536，已按宿主内存截断",
    )


def test_capacity_also_caps_misconfigured_ceiling_and_keeps_unlimited():
    capacity = HostCapacity(cpus=8.0, memory_mb=4096, pids=0)
    limits, reasons = resolve(ComputerLimits(), _host(cpus=16, default_shm_mb=8192), capacity)
    # 天花板配得比宿主还大：同样截断说明；0 = 不限保持不限；pid_max 读不出不截
    assert limits.resources == Resources(memory_mb=0, cpus=8.0, pids=0, shm_mb=4096)
    assert [r.split()[0] for r in reasons] == ["cpus", "shm_mb"]
    within, reasons = resolve(
        ComputerLimits(resources=Resources(memory_mb=1024, cpus=2, pids=100)), _host(), capacity
    )
    assert within.resources == Resources(memory_mb=1024, cpus=2.0, pids=100, shm_mb=2048) and reasons == ()
