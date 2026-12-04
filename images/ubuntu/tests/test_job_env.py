"""按命令注入的环境变量（SandboxHub#117）：只对这条命令生效，不进会话环境、命令行与作业记录，转后台后仍有效。

终端走真实 tmux + bash（同 test_bash / test_job_background）。
"""

import asyncio
import json
import secrets
from pathlib import Path

import pytest
from fastapi import FastAPI
from fastapi.testclient import TestClient

from app.routers import terminal
from app.tools import bash as bash_mod
from app.tools.bash import BashTool, ToolError

# 运行时生成：不能出现在任何进程的命令行里（含启动本测试的 shell）
SECRET = "tok-" + secrets.token_hex(12)
ORIGIN = {"X-Sandbox-Job-Origin": json.dumps({"session_id": "s1", "turn_id": "t1"})}


def _records() -> list[Path]:
    """作业记录与注入目录里的全部文件。"""
    return [p for d in (bash_mod.JOB_DIR, bash_mod.JOB_ENV_DIR) if d.exists() for p in d.iterdir()]


def _assert_secret_nowhere(*, except_logs: bool = False) -> None:
    for path in _records():
        if except_logs and path.suffix == ".log":
            continue
        assert SECRET.encode() not in path.read_bytes(), path.name


async def _until_finished(job, seconds: float = 5.0) -> None:
    await asyncio.wait_for(job.done.wait(), seconds)


async def _tool() -> BashTool:
    """先跑一条空命令建好 tmux 会话：新会话建好后才设 remain-on-exit，首条瞬间结束的命令
    可能来不及被看到退出码（按 window_closed 结算）。"""
    tool = BashTool()
    await tool.submit("true", wait=5)
    return tool


# ── 工具层（BashTool）──────────────────────────────────────────────────────────

@pytest.mark.asyncio
async def test_env_is_visible_to_this_command_only():
    tool = await _tool()
    job = await tool.submit("printenv CR_SANDBOX_TOKEN", wait=5, env={"CR_SANDBOX_TOKEN": SECRET})
    assert job.exit_code == 0 and job.read(0)[0] == f"{SECRET}\n"
    nxt = await tool.submit("printenv CR_SANDBOX_TOKEN; echo rc=$?", wait=5)
    assert nxt.read(0)[0] == "rc=1\n"
    assert "CR_SANDBOX_TOKEN" not in tool.session.state().env


@pytest.mark.asyncio
async def test_env_never_lands_in_session_files_or_job_records():
    tool = await _tool()
    job = await tool.submit("export OTHER=kept; true", wait=5, env={"CR_SANDBOX_TOKEN": SECRET, "CR_API_BASE": "http://api"})
    assert job.exit_code == 0
    nxt = await tool.submit('echo "$OTHER"', wait=5)
    assert nxt.read(0)[0] == "kept\n"   # 命令自己 export 的照常进会话
    saved = job.state_base.with_suffix(".env").read_bytes()
    assert b"OTHER=kept" in saved and b"CR_SANDBOX_TOKEN" not in saved and b"CR_API_BASE" not in saved
    assert b"CR_SANDBOX_TOKEN" not in nxt.state_base.with_suffix(".envin").read_bytes()
    _assert_secret_nowhere()
    assert not any(bash_mod.JOB_ENV_DIR.iterdir())   # 一次性文件已删


@pytest.mark.asyncio
async def test_env_overrides_a_session_variable_and_drops_it_from_the_session():
    tool = await _tool()
    await tool.submit("export CR_SANDBOX_TOKEN=old-session-token", wait=5)
    job = await tool.submit("printenv CR_SANDBOX_TOKEN", wait=5, env={"CR_SANDBOX_TOKEN": SECRET})
    assert job.read(0)[0] == f"{SECRET}\n"
    nxt = await tool.submit('echo "[${CR_SANDBOX_TOKEN-unset}]"', wait=5)
    assert nxt.read(0)[0] == "[unset]\n"


@pytest.mark.asyncio
async def test_env_value_is_not_on_any_command_line_but_in_the_job_environment():
    tool = await _tool()
    job = await tool.submit("sleep 2", wait=0.5, env={"CR_SANDBOX_TOKEN": SECRET})
    assert job.status == "running"
    assert not any(bash_mod.JOB_ENV_DIR.iterdir())   # 命令开跑前包装脚本已删掉文件
    in_env = False
    for proc in Path("/proc").iterdir():
        if not proc.name.isdigit():
            continue
        try:
            cmdline = (proc / "cmdline").read_bytes()
            environ = (proc / "environ").read_bytes()
        except OSError:
            continue
        assert SECRET.encode() not in cmdline, cmdline
        if f"CR_SANDBOX_JOB_ID={job.id}".encode() in environ:
            in_env = in_env or f"CR_SANDBOX_TOKEN={SECRET}".encode() in environ
    assert in_env   # 正向对照：值确实在这条命令的进程环境里
    await tool.kill(job.id, "KILL")


@pytest.mark.asyncio
async def test_env_stays_valid_for_background_jobs_and_their_children(tmp_path):
    tool = await _tool()
    out = tmp_path / "child.txt"
    job = await tool.submit(
        f"nohup sh -c 'sleep 0.5; printenv CR_SANDBOX_TOKEN > {out}' >/dev/null 2>&1 & "
        "sleep 0.2; printenv CR_SANDBOX_TOKEN",
        wait=0, background=True, env={"CR_SANDBOX_TOKEN": SECRET},
    )
    assert job.detached
    await _until_finished(job)
    assert job.read(0)[0] == f"{SECRET}\n"
    for _ in range(100):   # 任务窗口已结束，留在后台的子进程仍带着变量
        if out.exists() and out.read_text():
            break
        await asyncio.sleep(0.05)
    assert out.read_text() == f"{SECRET}\n"
    assert b"CR_SANDBOX_TOKEN" not in job.state_base.with_suffix(".env").read_bytes()
    out.unlink()
    _assert_secret_nowhere(except_logs=True)


@pytest.mark.asyncio
async def test_env_stays_valid_after_detach():
    tool = await _tool()
    job = await tool.submit("sleep 0.4; printenv CR_SANDBOX_TOKEN", wait=0.1, env={"CR_SANDBOX_TOKEN": SECRET})
    assert job.status == "running"
    tool.detach(job.id)
    await _until_finished(job)
    assert job.exit_code == 0 and job.read(0)[0] == f"{SECRET}\n"
    nxt = await tool.submit('echo "[${CR_SANDBOX_TOKEN-unset}]"', wait=5)
    assert nxt.read(0)[0] == "[unset]\n"


@pytest.mark.asyncio
async def test_legacy_and_stream_paths_accept_env():
    tool = await _tool()
    _, result = await tool.execute_job("printenv CR_T", env={"CR_T": SECRET})
    assert result.output == f"{SECRET}\n"
    events = [e async for e in tool.execute_stream("printenv CR_T", env={"CR_T": SECRET})]
    assert {"type": "stdout", "chunk": f"{SECRET}\n"} in events


@pytest.mark.parametrize("env", [
    {"1BAD": "x"}, {"A-B": "x"}, {"": "x"},
    {"PWD": "/"}, {"SHLVL": "9"}, {"TMUX": "x"}, {"CR_SANDBOX_JOB_ID": "j_x"},
    {"SANDBOX_API_TOKEN": "x"}, {"__cr_state": "/tmp/x"},
    {"CR_T": "a\0b"},
])
@pytest.mark.asyncio
async def test_invalid_env_is_rejected_before_anything_runs(env):
    tool = await _tool()
    before = set(tool.session.jobs)
    with pytest.raises(ToolError) as exc:
        await tool.submit("touch should-not-exist", wait=1, env=env)
    for value in env.values():
        if len(value) > 1:
            assert value not in exc.value.message   # 报错不回显值
    assert set(tool.session.jobs) == before
    assert not bash_mod.JOB_ENV_DIR.exists() or not any(bash_mod.JOB_ENV_DIR.iterdir())


@pytest.mark.asyncio
async def test_env_file_is_removed_when_the_window_cannot_open(monkeypatch):
    tool = await _tool()

    async def broken(*args, **kwargs):
        raise ToolError("tmux new-window 失败: boom")

    monkeypatch.setattr(tool.session, "_open_window", broken)
    with pytest.raises(ToolError):
        await tool.submit("true", wait=1, env={"CR_SANDBOX_TOKEN": SECRET})
    assert not any(bash_mod.JOB_ENV_DIR.iterdir())


@pytest.mark.asyncio
async def test_command_does_not_run_when_its_env_never_arrives(monkeypatch, tmp_path):
    """注入文件在包装脚本读到之前没了：不在缺变量的情况下照常跑命令。"""
    tool = await _tool()
    session = tool.session
    original = session._open_window

    async def lose_env_file(name_session, name, cwd, command):
        for path in bash_mod.JOB_ENV_DIR.iterdir():
            path.unlink()
        return await original(name_session, name, cwd, command)

    monkeypatch.setattr(session, "_open_window", lose_env_file)
    marker = tmp_path / "ran"
    job = await tool.submit(f"touch {marker}", wait=5, env={"CR_SANDBOX_TOKEN": SECRET})
    assert job.exit_code == 125 and "没有送达" in job.read(0)[0]
    assert not marker.exists()


def test_env_file_is_private_to_the_app_user():
    job = bash_mod.Job(id="j_TEST", command="", session="default", log_path=Path("x"),
                       state_base=Path("x"), timeout=None)
    bash_mod.JobSession._write_job_env(job, {"A": "1", "B": "x=y\nz"})
    assert (bash_mod.JOB_ENV_DIR.stat().st_mode & 0o777) == 0o700
    assert (job.env_path.stat().st_mode & 0o777) == 0o600
    assert job.env_path.read_bytes() == b"A=1\0B=x=y\nz\0"


# ── 路由层（/api/terminal/execute 与 /execute/stream）──────────────────────────

@pytest.fixture
def client(monkeypatch):
    monkeypatch.setattr(terminal, "bash_tool", BashTool())
    app = FastAPI()
    app.include_router(terminal.router)
    with TestClient(app) as c:
        c.post("/api/terminal/execute", json={"command": "true", "wait": 5})   # 同 _tool：先建好会话
        yield c


def test_execute_route_takes_env_in_every_contract(client):
    body = {"command": "printenv CR_T", "env": {"CR_T": SECRET}}
    legacy = client.post("/api/terminal/execute", json=body, headers=ORIGIN).json()
    assert legacy["output"] == f"{SECRET}\n" and legacy["exit_code"] == 0
    job = client.post("/api/terminal/execute", json={**body, "wait": 5}, headers=ORIGIN).json()
    assert job["output"] == f"{SECRET}\n"
    bg = client.post("/api/terminal/execute", json={**body, "background": True}, headers=ORIGIN).json()
    assert bg["detached"] is True
    done = client.post("/api/terminal/wait", json={"job_id": bg["job_id"], "wait": 5}).json()
    assert done["output"] == f"{SECRET}\n"
    nxt = client.post("/api/terminal/execute", json={"command": "printenv CR_T", "wait": 5}).json()
    assert nxt["exit_code"] == 1 and nxt["output"] == ""
    # 省略与 null 都是不注入
    assert client.post("/api/terminal/execute", json={"command": "true", "wait": 5, "env": None}).status_code == 200


def test_stream_route_takes_env(client):
    with client.stream(
        "POST", "/api/terminal/execute/stream", json={"command": "printenv CR_T", "env": {"CR_T": SECRET}}
    ) as response:
        text = "".join(response.iter_text())
    assert response.status_code == 200 and SECRET in text and '"done"' in text


@pytest.mark.parametrize("path", ["/api/terminal/execute", "/api/terminal/execute/stream"])
def test_invalid_env_gets_400_naming_the_key_not_the_value(client, path):
    response = client.post(path, json={"command": "true", "wait": 1, "env": {"PWD": SECRET}})
    assert response.status_code == 400
    assert "PWD" in response.text and SECRET not in response.text
    response = client.post(path, json={"command": "true", "wait": 1, "env": {"CR_T": SECRET + "\u0000"}})
    assert response.status_code == 400
    assert "CR_T" in response.text and SECRET not in response.text
