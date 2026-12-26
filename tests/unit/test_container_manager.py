import asyncio

import pytest
from unittest.mock import AsyncMock, MagicMock, patch
from src.manager.container_manager import ContainerManager
from src.config import settings


def make_mock_container(ip: str = "172.17.0.5", status: str = "running"):
    c = MagicMock()
    c.id = "container_abc"
    c.name = "cr-sb-warm-1"
    c.status = status
    c.attrs = {
        "NetworkSettings": {
            "Networks": {
                "bridge": {"IPAddress": ip}
            }
        }
    }
    c.reload = MagicMock()
    return c


@pytest.fixture
def mock_docker():
    with patch("src.manager.container_manager.docker") as mock:
        client = MagicMock()
        mock.from_env.return_value = client
        yield client


def test_get_container_ip_bridge(mock_docker):
    manager = ContainerManager()
    container = make_mock_container(ip="172.17.0.5")
    ip = manager._get_container_ip(container)
    assert ip == "172.17.0.5"


def test_get_container_ip_raises_when_no_ip(mock_docker):
    manager = ContainerManager()
    container = MagicMock()
    container.name = "test"
    container.attrs = {"NetworkSettings": {"Networks": {}}}
    with pytest.raises(RuntimeError, match="无法获取容器 IP"):
        manager._get_container_ip(container)


def _mock_http_client(status_code: int = 200, side_effect: Exception | None = None):
    client = MagicMock()
    resp = MagicMock(status_code=status_code)
    client.get = AsyncMock(return_value=resp) if side_effect is None else AsyncMock(side_effect=side_effect)
    client.__aenter__ = AsyncMock(return_value=client)
    client.__aexit__ = AsyncMock(return_value=False)
    return client


@pytest.mark.asyncio
async def test_is_healthy_returns_true_on_http_200(mock_docker):
    manager = ContainerManager()
    client = _mock_http_client(200)
    with patch("src.manager.container_manager.httpx.AsyncClient", return_value=client) as cls:
        result = await manager.is_healthy("172.17.0.5")
    assert result is True
    client.get.assert_awaited_once_with("http://172.17.0.5:8000/api/system/health")
    assert cls.call_args.kwargs["timeout"] == 2.0
    assert cls.call_args.kwargs["trust_env"] is False


@pytest.mark.asyncio
async def test_is_healthy_returns_false_on_non_200(mock_docker):
    manager = ContainerManager()
    client = _mock_http_client(503)
    with patch("src.manager.container_manager.httpx.AsyncClient", return_value=client):
        result = await manager.is_healthy("172.17.0.5")
    assert result is False


@pytest.mark.asyncio
async def test_is_healthy_keeps_a_busy_container_alive(mock_docker):
    """连上了但没来得及回：不能判死，否则正在跑的任务会随容器一起被销毁。"""
    async def never_answers(reader, writer):
        await asyncio.sleep(5)

    server = await asyncio.start_server(never_answers, "127.0.0.1", 0)
    with patch("src.manager.container_manager.SANDBOX_API_PORT", server.sockets[0].getsockname()[1]):
        assert await ContainerManager().is_healthy("127.0.0.1", timeout=0.2) is True
    server.close()


@pytest.mark.asyncio
async def test_is_healthy_rejects_a_port_that_accepts_then_hangs_up(mock_docker):
    """端口转发先接下连接、容器里服务还没起来（#137）：TCP 能连上，也不算就绪。"""
    async def hang_up(reader, writer):
        writer.close()

    server = await asyncio.start_server(hang_up, "127.0.0.1", 0)
    with patch("src.manager.container_manager.SANDBOX_API_PORT", server.sockets[0].getsockname()[1]):
        assert await ContainerManager().is_healthy("127.0.0.1") is False
    server.close()


@pytest.mark.asyncio
async def test_is_healthy_returns_false_on_error(mock_docker):
    manager = ContainerManager()
    client = _mock_http_client(side_effect=ConnectionRefusedError)
    with patch("src.manager.container_manager.httpx.AsyncClient", return_value=client):
        result = await manager.is_healthy("172.17.0.5")
    assert result is False


def test_build_container_name(mock_docker):
    manager = ContainerManager()
    name = manager._build_warm_name("ubuntu", 3)
    assert name.startswith("cr-sb-warm-")
    assert "ubuntu" in name


def test_file_center_inputs_bind_is_readonly_and_tenant_dedicated(mock_docker):
    mock_docker.containers.run.return_value = make_mock_container()
    manager = ContainerManager()
    manager._run_container_sync("code", "cr-file-center-test", inputs_path="/host/user-role/inputs")
    options = mock_docker.containers.run.call_args.kwargs
    assert options["volumes"] == {"/host/user-role/inputs": {"bind": "/inputs", "mode": "ro"}}
    assert options["labels"]["sandboxhub.env-injected"] == "true"


@pytest.mark.asyncio
async def test_failed_docker_inventory_never_deletes_input_views(mock_docker, tmp_path, monkeypatch):
    view = tmp_path / "v1-inputs" / "existing" / "inputs"
    view.mkdir(parents=True)
    (view / "report.txt").write_text("private source")
    monkeypatch.setattr(settings, "WORK_AREA_ROOT", str(tmp_path))
    mock_docker.containers.list.side_effect = RuntimeError("Docker unavailable")
    with pytest.raises(RuntimeError, match="Docker unavailable"):
        await ContainerManager().prune_input_views()
    assert (view / "report.txt").read_text() == "private source"


# ── 列容器：查不到的那台跳过，其余失败一律抛错 ───────────────────────────────


def _inspect_payload(cid: str, status: str = "running", source: str = "") -> dict:
    return {
        "Id": cid,
        "Name": f"/cr-{cid}",
        "Created": "",
        "State": {"Status": status},
        "Config": {"Labels": {settings.CONTAINER_LABEL: "true"}, "Env": []},
        "HostConfig": {},
        "NetworkSettings": {"Networks": {"net": {"IPAddress": "172.30.0.5"}}},
        "Mounts": [{"Destination": "/inputs", "Source": source}] if source else [],
    }


def _use_docker_collection(client, payloads: list[dict], removed: set[str]) -> None:
    """用 docker 库真实的 list() 逐台查询；``removed`` 里的容器列得到、再查时已经被删。"""
    from docker.errors import NotFound
    from docker.models.containers import ContainerCollection

    by_id = {p["Id"]: p for p in payloads}

    def inspect(cid):
        if cid in removed:
            raise NotFound(f"No such container: {cid}")
        return by_id[cid]

    client.api.containers.return_value = [{"Id": cid} for cid in by_id]
    client.api.inspect_container.side_effect = inspect
    client.containers = ContainerCollection(client=client)


async def test_list_managed_skips_only_the_container_removed_meanwhile(mock_docker):
    _use_docker_collection(mock_docker, [_inspect_payload(c) for c in ("a", "b", "c")], {"b"})
    assert [c.container_id for c in await ContainerManager().list_managed()] == ["a", "c"]


async def test_list_managed_raises_when_docker_fails(mock_docker):
    mock_docker.containers.list.side_effect = RuntimeError("Docker unavailable")
    with pytest.raises(RuntimeError, match="Docker unavailable"):
        await ContainerManager().list_managed()


async def test_list_managed_raises_when_one_container_is_unreadable(mock_docker):
    """读不出信息的容器不能悄悄漏掉：漏掉的会被当成已经消失。"""
    broken = _inspect_payload("broken")
    broken["Config"]["Labels"] = "not a mapping"
    _use_docker_collection(mock_docker, [_inspect_payload("a"), broken], set())
    with pytest.raises(RuntimeError, match="broken"):
        await ContainerManager().list_managed()


async def test_prune_input_views_continues_when_a_container_was_removed_meanwhile(
    mock_docker, tmp_path, monkeypatch
):
    monkeypatch.setattr(settings, "WORK_AREA_ROOT", str(tmp_path))
    (tmp_path / "v1-inputs").mkdir()
    prune = AsyncMock()
    monkeypatch.setattr("src.manager.inputs_cache.InputsCache.prune_v1_views", prune)
    _use_docker_collection(
        mock_docker, [_inspect_payload("a", source="/host/a"), _inspect_payload("b")], {"b"}
    )
    await ContainerManager().prune_input_views()
    prune.assert_awaited_once_with({"/host/a"})


def test_probe_cleanup_continues_when_a_probe_was_removed_meanwhile(mock_docker):
    from src.manager.netguard import SelfTest

    _use_docker_collection(mock_docker, [_inspect_payload(c) for c in ("p1", "p2")], {"p1"})
    SelfTest(MagicMock(), MagicMock(), ContainerManager())._cleanup_probes_sync()
    assert [c.args[0] for c in mock_docker.api.remove_container.call_args_list] == ["p2"]


# ── SANDBOX_KEEP_DNS 注入（entrypoint 据此跳过 resolv.conf 覆写）─────────────────


def test_env_no_keep_dns_by_default(mock_docker, monkeypatch):
    """默认（无 SANDBOX_DNS、开关关闭）不注入，行为与现状一致。"""
    monkeypatch.setattr(settings, "SANDBOX_DNS", "")
    monkeypatch.setattr(settings, "SANDBOX_KEEP_DNS", False)
    env = ContainerManager()._build_container_env("ubuntu")
    assert "SANDBOX_KEEP_DNS" not in env


def test_env_keep_dns_when_sandbox_dns_configured(mock_docker, monkeypatch):
    """配置了自定义 DNS（docker --dns）时自动注入，使 --dns 真正生效。"""
    monkeypatch.setattr(settings, "SANDBOX_DNS", "10.0.0.2,10.0.0.3")
    monkeypatch.setattr(settings, "SANDBOX_KEEP_DNS", False)
    for sandbox_type in ("ubuntu", "code"):
        env = ContainerManager()._build_container_env(sandbox_type)
        assert env["SANDBOX_KEEP_DNS"] == "1"


def test_env_keep_dns_when_forced_by_flag(mock_docker, monkeypatch):
    """SANDBOX_KEEP_DNS=true 时即使未配 SANDBOX_DNS 也强制注入。"""
    monkeypatch.setattr(settings, "SANDBOX_DNS", "")
    monkeypatch.setattr(settings, "SANDBOX_KEEP_DNS", True)
    env = ContainerManager()._build_container_env("ubuntu")
    assert env["SANDBOX_KEEP_DNS"] == "1"


# ── v1 归还复位：上一任租户的长驻进程（SandboxHub#52）一并回收 ───────────────────


def _reset_calls(monkeypatch, procs_status: int, procs: list[dict]) -> list[tuple[str, str]]:
    import httpx

    calls: list[tuple[str, str]] = []

    def handler(request: httpx.Request) -> httpx.Response:
        calls.append((request.method, request.url.path))
        if request.method == "GET" and request.url.path == "/api/procs":
            return httpx.Response(procs_status, json={"procs": procs} if procs_status == 200 else {"detail": "Not Found"})
        return httpx.Response(200, json={"ok": True})

    real = httpx.AsyncClient
    monkeypatch.setattr(
        "src.manager.container_manager.httpx.AsyncClient",
        lambda **kwargs: real(transport=httpx.MockTransport(handler), **kwargs),
    )
    return calls


@pytest.mark.asyncio
async def test_clean_and_reset_removes_leftover_procs_first(mock_docker, monkeypatch):
    calls = _reset_calls(monkeypatch, 200, [{"proc_id": "p_1"}, {"proc_id": "p_2"}])
    await ContainerManager().clean_and_reset("172.17.0.5")
    assert calls[:3] == [("GET", "/api/procs"), ("DELETE", "/api/procs/p_1"), ("DELETE", "/api/procs/p_2")]
    assert ("POST", "/api/terminal/restart") in calls


@pytest.mark.asyncio
async def test_clean_and_reset_tolerates_images_without_procs(mock_docker, monkeypatch):
    calls = _reset_calls(monkeypatch, 404, [])
    await ContainerManager().clean_and_reset("172.17.0.5")
    assert not any(method == "DELETE" for method, _ in calls)


@pytest.mark.asyncio
async def test_clean_and_reset_fails_when_procs_cannot_be_listed(mock_docker, monkeypatch):
    _reset_calls(monkeypatch, 500, [])
    with pytest.raises(RuntimeError, match="clean_and_reset"):
        await ContainerManager().clean_and_reset("172.17.0.5")   # 调用方据此销毁容器，不回池


# ── 电脑策略（#111）：建 v2 实例时设资源与任务 env；对账时读回 ─────────────────


def _wa_run(manager, limits, extra_env=None):
    return manager._run_wa_container_sync(
        sandbox_id="sb_1", work_area_id="wa1", user_id="u1", role_id="r1", session_id="",
        sandbox_type="code", api_token="tok", binds=[], mount_layout=[], extra_env=extra_env,
        network="net-wa", limits=limits,
    )


def test_wa_container_gets_policy_resources_and_job_env(mock_docker):
    from src.computer_policy import InstanceLimits, JobLimits, Resources

    container = make_mock_container()
    container.attrs = {"NetworkSettings": {"Networks": {"net-wa": {"IPAddress": "172.30.0.5"}}}}
    mock_docker.containers.run.return_value = container
    manager = ContainerManager()
    limits = InstanceLimits(
        Resources(memory_mb=512, cpus=1.5, pids=256, shm_mb=64),
        JobLimits(max_lifetime_seconds=5, max_live=3, ledger_retention_seconds=60, log_retention_seconds=30),
    )
    # 调用方 env 改不了任务上限
    _wa_run(manager, limits, extra_env={"SANDBOX_JOB_MAX_LIVE": "999"})
    kwargs = mock_docker.containers.run.call_args.kwargs
    assert (kwargs["mem_limit"], kwargs["nano_cpus"], kwargs["pids_limit"], kwargs["shm_size"]) == (
        "512m", 1_500_000_000, 256, "64m",
    )
    env = kwargs["environment"]
    assert (
        env["SANDBOX_JOB_MAX_LIFETIME"], env["SANDBOX_JOB_MAX_LIVE"],
        env["SANDBOX_JOB_LEDGER_RETENTION"], env["SANDBOX_JOB_LOG_RETENTION"],
    ) == ("5", "3", "60", "30")


def test_wa_container_unlimited_sets_only_shm(mock_docker):
    from src.computer_policy import InstanceLimits, JobLimits, Resources

    container = make_mock_container()
    container.attrs = {"NetworkSettings": {"Networks": {"net-wa": {"IPAddress": "172.30.0.5"}}}}
    mock_docker.containers.run.return_value = container
    _wa_run(ContainerManager(), InstanceLimits(Resources(shm_mb=2048), JobLimits()))
    kwargs = mock_docker.containers.run.call_args.kwargs
    assert kwargs["shm_size"] == "2048m"
    assert not {"mem_limit", "nano_cpus", "pids_limit"} & set(kwargs)
    assert kwargs["environment"]["SANDBOX_JOB_MAX_LIVE"] == "0"  # 0 = 不限，容器 app 照此执行


def test_list_managed_reads_back_v2_limits(mock_docker):
    from src.computer_policy import InstanceLimits, JobLimits, Resources
    from src.models import V2_LABEL

    def managed(name, labels, env, host_config):
        c = make_mock_container()
        c.name = name
        c.labels = {settings.CONTAINER_LABEL: "true", **labels}
        c.attrs = {
            "NetworkSettings": {"Networks": {"net": {"IPAddress": "172.30.0.5"}}},
            "Config": {"Env": env},
            "HostConfig": host_config,
            "Created": "",
        }
        return c

    jobs = JobLimits(max_lifetime_seconds=5, max_live=3)
    env = ["SANDBOX_API_TOKEN=tok=with=equals", *(f"{k}={v}" for k, v in jobs.env().items())]
    mock_docker.containers.list.return_value = [
        managed("v2", {V2_LABEL: "true"}, env, {"Memory": 512 * 1024 * 1024, "NanoCpus": 1_500_000_000,
                                                 "PidsLimit": 256, "ShmSize": 64 * 1024 * 1024}),
        managed("v2-old", {V2_LABEL: "true"}, ["SANDBOX_API_TOKEN=t2"], {"ShmSize": 2 << 30}),
        managed("v1", {}, env, {}),
    ]
    by_name = {c.container_name: c for c in ContainerManager()._list_managed_sync()}
    assert by_name["v2"].api_token == "tok=with=equals"
    assert by_name["v2"].limits == InstanceLimits(Resources(memory_mb=512, cpus=1.5, pids=256, shm_mb=64), jobs)
    assert by_name["v2-old"].api_token == "t2" and by_name["v2-old"].limits is None  # 任务 env 读不出 = 未知
    assert by_name["v1"].limits is None and by_name["v1"].api_token == ""


async def test_host_capacity_reads_docker_and_pid_max_and_caches(mock_docker, tmp_path, monkeypatch):
    from src.computer_policy import HostCapacity
    from src.manager import container_manager as cm

    pid_max = tmp_path / "pid_max"
    pid_max.write_text("4194304\n")
    monkeypatch.setattr(cm, "PID_MAX_PATH", pid_max)
    mock_docker.info.side_effect = [RuntimeError("daemon down"), {"NCPU": 32, "MemTotal": 64 * 1024**3}]
    manager = ContainerManager()
    # 读不出：全 0（不截断），也不缓存
    assert await manager.host_capacity() == HostCapacity(cpus=0.0, memory_mb=0, pids=0)
    expected = HostCapacity(cpus=32.0, memory_mb=65536, pids=4194304)
    assert await manager.host_capacity() == expected
    assert await manager.host_capacity() == expected  # 缓存，不再问 Docker
    assert mock_docker.info.call_count == 2
