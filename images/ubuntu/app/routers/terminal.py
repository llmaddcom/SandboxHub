"""
终端操作路由模块 - 提供终端命令执行的 API 接口（job 契约，issue #30；tmux 化）。

接口列表：
- POST /api/terminal/execute:        在会话的 tmux session 里开窗口跑命令，最多等 wait 秒后返回 job 状态
- POST /api/terminal/wait:           从 cursor 起取 job 增量输出，最多等 wait 秒
- POST /api/terminal/kill:           向 job 的全部进程发 INT / TERM / KILL（可带 by：谁要求终止的）
- POST /api/terminal/detach:         把在跑的 job 标成 detached（调用方不再等它；幂等）
- POST /api/terminal/input:          向 job 的终端输入文本（交互式程序）
- POST /api/terminal/execute/stream: SSE 流式执行（旧契约，保留）
- POST /api/terminal/restart:        重启终端会话（kill 该会话在跑的 job，cwd / env 复位）
- GET  /api/terminal/activity:       任务活性计数 + 任务来源台账（SandboxHub#47）

活性：运行中的长驻进程（/api/procs，SandboxHub#52）计入 ``running_jobs``（另报 ``running_procs``），
带 proc 标记的存活进程计入 ``marked_processes``——闲置回收不会收走跑着引擎的实例。它们不进
任务来源台账：一个引擎进程跨多个产品回合，不能按某个回合归属。

任务来源：SandboxHub v2 经 proxy 启动任务时带受信头 ``X-Sandbox-Job-Origin``
（``{"session_id": ..., "turn_id": ...}``，调用方自带的同名头由 Hub 丢弃）；job 随来源落盘，
activity 回报保留期内每个 job 的来源与起止时间，Hub 据此回答「哪个回合的任务在什么时候跑过」。

会话隔离：请求体 ``session`` 字段指定对话会话，对应容器内一个同名 tmux session（缺省
``default``）；同一 session 的 job 之间 cwd / 导出环境跨调用保留，模型可用 ``tmux
send-keys / capture-pane / kill-window -t <job_id>`` 与仍在跑的 job 交互。多 job 可并行。

后台任务（SandboxHub#90）：``execute`` 带 ``background=true``，或对在跑的 job 调 ``/detach``，
该 job 即 detached——结束时不回写会话的 cwd / 导出环境（前台跑完的照旧回写）。活跃终端已满
时 ``execute`` 回 409，``detail`` 为 ``{"code": "job_limit_reached", "limit", "running", "message"}``。

按命令注入的环境变量（SandboxHub#117）：``execute`` 与 ``execute/stream`` 的 ``env`` 只对这条命令
及其子进程生效，转后台后随进程有效；不进会话环境（同会话下一条命令看不到）、命令行与作业记录。
键名不合法或由终端自管时回 400，报错只带键名。Hub 经 ``/v2/capabilities`` 的 ``shell_env`` 声明支持。

兼容：请求体不带 ``wait`` 字段 = 旧契约（阻塞至结束，timeout 默认 30s / 上限 300s，
响应含 success/output/error/system）。带 ``wait`` = job 契约（timeout 无默认、无上限）。
在跑的 job 响应带 ``pid``（SandboxHub#141）：包装 shell 的进程号，也是会话号（SID）。
两种形态的响应字段是同一超集，调用方按需取用。
"""

import asyncio
import json
from fastapi import APIRouter, Header, HTTPException
from fastapi.responses import StreamingResponse
from pydantic import BaseModel, Field

from ..tools import BashTool, ToolError
from typing import Literal

from ..tools.bash import (
    DEFAULT_WAIT, MAX_WAIT, Job, JobLimitError, check_job_env, scan_marked_processes,
)
from . import procs as procs_router

# 创建终端操作路由，设置前缀和标签
router = APIRouter(prefix="/api/terminal", tags=["终端操作"])

# 全局终端工具实例（在应用启动时初始化）
bash_tool: BashTool | None = None


def get_bash_tool() -> BashTool:
    """获取终端工具实例。

    返回:
        BashTool: 终端工具实例
    """
    global bash_tool
    if bash_tool is None:
        bash_tool = BashTool()
    return bash_tool


# ==================== 请求/响应模型 ====================

class ExecuteRequest(BaseModel):
    """执行命令请求模型。"""
    command: str = Field(..., description="要执行的 bash 命令", examples=["ls -la", "echo hello"])
    wait: float | None = Field(
        default=None,
        ge=0.0,
        description=(
            f"本次请求最多等待秒数（job 契约，默认 {DEFAULT_WAIT:g}，服务端上限 {MAX_WAIT:g}）；"
            "命令没结束先返回 status=running，随后用 /wait 取结果。"
            "不带本字段 = 旧契约：阻塞至结束，timeout 默认 30s / 上限 300s。"
        ),
    )
    timeout: float | None = Field(
        default=None,
        gt=0.0,
        description=(
            "命令总时限（秒）。job 契约下无默认、无上限，到期 SIGINT→SIGKILL 它的全部进程，"
            "不传 = 跑到命令自己结束；旧契约下默认 30s、上限 300s。"
        ),
    )
    session: str | None = Field(
        default=None,
        description=(
            "对话会话标识 → 容器内同名 tmux session（缺省 default）。同 session 的 job 共享 "
            "cwd / 导出环境，并可用 tmux 互相看见；不同 session 互不可见。"
        ),
    )
    background: bool = Field(
        default=False,
        description=(
            "后台任务：一启动即 detached，结束时不回写会话的 cwd / 导出环境。"
            "不带 wait 时按 wait=0 立即返回（不走旧契约的阻塞）。"
        ),
    )
    env: dict[str, str] | None = Field(
        default=None,
        description=(
            "只对这条命令生效的环境变量（如平台凭据）：命令及其子进程可见，转后台后随进程有效；"
            "不进会话环境（同会话下一条命令看不到，会话里的同名变量也一并去掉）、命令行与作业记录。"
            "键须是合法变量名且不是终端自管的变量（PWD、SHLVL、TMUX 等），值不得含 NUL，否则 400。"
            "省略或 null = 不注入。"
        ),
    )


class JobResponse(BaseModel):
    """job 状态响应（execute / wait / kill 共用）。"""
    job_id: str = Field(description="job 标识；也是其 tmux 窗口名（tmux ... -t <job_id>）")
    tmux_session: str = Field(default="", description="job 所在的 tmux session 名")
    status: str = Field(description="running | exited | killed")
    pid: int | None = Field(
        default=None,
        description="在跑的 job 的包装 shell 进程号，也是会话号（pkill -s <pid> 停掉它的全部进程）；还没起步或已结束为 null",
    )
    exit_code: int | None = Field(default=None, description="命令退出码；未结束为 null")
    output: str = Field(default="", description="本次返回的输出片段（head/tail 截断）")
    cursor: int = Field(description="下次 /wait 的起始字节偏移（日志文件当前大小）")
    log_path: str = Field(description="全量输出日志路径，可在容器内 tail / grep")
    kill_reason: str | None = Field(
        default=None,
        description=(
            "被终止原因：timeout | max_lifetime（超过平台最长存活时间）| kill:INT | kill:KILL "
            "| restart | evicted | window_closed"
        ),
    )
    killed_by: str | None = Field(
        default=None, description="谁要求终止的：model | user | platform；未说明或自然结束为 null"
    )
    ended_at: float | None = Field(
        default=None,
        description="窗口结束且不再有带该 job 标记的存活进程的时刻（epoch 秒，上界）；仍可能在跑为 null",
    )
    detached: bool = Field(default=False, description="是否 detached（调用方不再等它的后台任务）")


class ExecuteResponse(JobResponse):
    """执行命令响应模型：job 字段 + 旧契约字段（success/output/error/system）。"""
    success: bool = Field(default=True, description="请求是否受理（命令结果看 exit_code）")
    error: str | None = Field(default=None, description="旧契约字段；stderr 已合并进 output")
    system: str | None = Field(default=None, description="系统级别提示信息")


class WaitRequest(BaseModel):
    """等待 job 请求模型。"""
    job_id: str = Field(..., description="execute 返回的 job_id")
    cursor: int = Field(default=0, ge=0, description="从该字节偏移起返回增量输出")
    wait: float = Field(
        default=DEFAULT_WAIT, ge=0.0,
        description=f"最多等待秒数（服务端上限 {MAX_WAIT:g}）；job 已结束立即返回",
    )


class KillRequest(BaseModel):
    """终止 job 请求模型。"""
    job_id: str = Field(..., description="execute 返回的 job_id")
    signal: str = Field(default="INT", description="INT | TERM | KILL")
    by: Literal["model", "user", "platform"] | None = Field(
        default=None, description="谁要求终止的；记入 job 的 killed_by（先到先得）"
    )


class DetachRequest(BaseModel):
    """把 job 标成 detached 的请求模型。"""
    job_id: str = Field(..., description="execute 返回的 job_id")


class InputRequest(BaseModel):
    """向 job 终端输入的请求模型。"""
    job_id: str = Field(..., description="execute 返回的 job_id")
    text: str = Field(default="", description="要输入的文本（按字面送入，不解释按键名）")
    enter: bool = Field(default=True, description="输入后是否再按一次回车")
    cursor: int | None = Field(
        default=None, ge=0,
        description="响应里从该字节偏移起返回增量输出；不带 = 只返回本次输入之后的新输出",
    )


class RestartRequest(BaseModel):
    """重启终端会话请求模型（请求体可省略 = default 会话）。"""
    session: str | None = Field(default=None, description="要重启的对话会话标识（缺省 default）")


class RestartResponse(BaseModel):
    """重启终端响应模型。"""
    success: bool = Field(description="是否重启成功")
    message: str = Field(description="重启结果信息")


def _origin(raw: str | None) -> dict | None:
    """受信头 ``X-Sandbox-Job-Origin`` → {"session_id", "turn_id"}；缺失或形状不对 = 来源未知。"""
    if not raw:
        return None
    try:
        value = json.loads(raw)
    except ValueError:
        return None
    if not isinstance(value, dict):
        return None
    session, turn = value.get("session_id"), value.get("turn_id")
    if not isinstance(session, str) or not isinstance(turn, str):
        return None
    return {"session_id": session, "turn_id": turn}


def _job_payload(job: Job, start: int = 0) -> dict:
    output, cursor = job.read(start)
    return {
        "job_id": job.id,
        "tmux_session": job.session,
        "status": job.status,
        # 结束后进程号可能已被系统分给别的进程，不再回报
        "pid": None if job.finished else job.pid,
        "exit_code": job.exit_code,
        "output": output,
        "cursor": cursor,
        "log_path": str(job.log_path),
        "kill_reason": job.kill_reason,
        "killed_by": job.killed_by,
        "ended_at": job.ended_at,
        "detached": job.detached,
    }


def _unknown_job(exc: ToolError) -> bool:
    return "未知 job" in exc.message


@router.get("/activity", summary="查询终端任务活性（闲置回收前使用）")
async def terminal_activity():
    """计数供闲置判定（全为 0 才算闲置）；``jobs`` / ``unattributed_live`` 为任务来源台账
    （时间为 epoch 秒，只含终端 job）。"""
    session = get_bash_tool().session
    procs = procs_router.get_manager()
    try:
        panes = await session.tmux.list_panes(strict=True)
        marked = await asyncio.to_thread(scan_marked_processes)
        proc_marked = await asyncio.to_thread(procs.marked_processes)
    except ToolError as exc:
        raise HTTPException(status_code=503, detail=f"任务活性未知: {exc.message}") from exc
    running_procs = procs.running_count()
    return {
        "running_jobs": len(session.running) + running_procs,
        "running_procs": running_procs,
        "live_panes": sum(not pane["dead"] for pane in panes),
        "marked_processes": len(marked) + proc_marked,
        **session.ledger(set(marked)),
    }


# ==================== API 接口 ====================

@router.post("/execute", response_model=ExecuteResponse, summary="执行 bash 命令")
async def execute_command(
    request: ExecuteRequest,
    job_origin: str | None = Header(default=None, alias="X-Sandbox-Job-Origin"),
):
    """在 ``session`` 对应的 tmux session 里开一个窗口跑命令。

    - job 契约（带 ``wait``）：最多等 ``wait`` 秒；没结束返回 ``status=running`` 与目前
      输出，随后用 ``/wait`` 分段长轮询。``timeout`` 无默认无上限。多个 job 可并行。
    - 旧契约（不带 ``wait``）：阻塞至结束，``timeout`` 默认 30s / 上限 300s。
    - 同 session 的 cwd / 导出环境跨调用保留（``cd`` / ``export`` / ``source venv``）。
    - ``env`` 只对这条命令生效，不进会话环境与作业记录。
    """
    tool = get_bash_tool()
    origin = _origin(job_origin)
    try:
        if request.wait is None and not request.background:
            # 旧契约：阻塞至结束
            job, result = await tool.execute_job(
                request.command, timeout=request.timeout, session=request.session, origin=origin,
                env=request.env,
            )
            payload = _job_payload(job)
            payload["output"] = result.output or ""
            return ExecuteResponse(**payload, success=True, error=result.error, system=result.system)

        job = await tool.submit(
            request.command, wait=request.wait or 0.0, timeout=request.timeout,
            session=request.session, origin=origin, background=request.background, env=request.env,
        )
        return ExecuteResponse(**_job_payload(job), success=True, system=tool.pop_notes(request.session))
    except JobLimitError as e:
        raise HTTPException(
            status_code=409,
            detail={"code": e.code, "message": e.message, "limit": e.limit, "running": e.running},
        )
    except ToolError as e:
        raise HTTPException(status_code=400, detail=f"终端错误: {e.message}")
    except Exception as e:
        raise HTTPException(status_code=500, detail=f"执行命令失败: {str(e)}")


@router.post("/wait", response_model=JobResponse, summary="等待 job 并取增量输出")
async def wait_job(request: WaitRequest):
    """从 ``cursor`` 起返回增量输出；job 已结束立即返回 exited/killed + exit_code，
    否则最多等 ``wait`` 秒。同一 job 可反复 wait 直到结束。"""
    tool = get_bash_tool()
    try:
        job = await tool.wait(request.job_id, wait=request.wait)
    except ToolError as e:
        raise HTTPException(status_code=404, detail=f"终端错误: {e.message}")
    return JobResponse(**_job_payload(job, request.cursor))


@router.post("/kill", response_model=JobResponse, summary="终止 job")
async def kill_job(request: KillRequest):
    """向 job 的全部进程发信号（INT 温和、KILL 强制）。已结束的 job 无操作。
    调用方在用户「停止」时调用，保证没有 timeout 的命令不会在用户离开后继续跑。"""
    tool = get_bash_tool()
    try:
        job = await tool.kill(request.job_id, sig=request.signal, by=request.by)
    except ToolError as e:
        status = 404 if _unknown_job(e) else 400
        raise HTTPException(status_code=status, detail=f"终端错误: {e.message}")
    return JobResponse(**_job_payload(job))


@router.post("/detach", response_model=JobResponse, summary="把 job 标成 detached（后台任务）")
async def detach_job(request: DetachRequest):
    """调用方不再等这个 job（转入后台）：它结束时不回写会话的 cwd / 导出环境。幂等；
    已结束的 job 无操作（它结束时若还没 detached，状态已按前台回写）。"""
    tool = get_bash_tool()
    try:
        job = tool.detach(request.job_id)
    except ToolError as e:
        raise HTTPException(status_code=404, detail=f"终端错误: {e.message}")
    return JobResponse(**_job_payload(job, job.log_size()))


@router.post("/input", response_model=JobResponse, summary="向 job 的终端输入")
async def input_job(request: InputRequest):
    """向仍在跑的 job 的终端输入文本（REPL、安装向导等交互式程序）。``text`` 按字面送入，
    ``enter`` 为真时再按回车。返回输入之后的增量输出（或从 ``cursor`` 起）。job 不存在回 404，
    已结束回 409。"""
    tool = get_bash_tool()
    try:
        start = request.cursor if request.cursor is not None else tool.get_job(request.job_id).log_size()
        job = await tool.send_input(request.job_id, request.text, enter=request.enter)
    except ToolError as e:
        status = 404 if _unknown_job(e) else 409
        raise HTTPException(status_code=status, detail=f"终端错误: {e.message}")
    return JobResponse(**_job_payload(job, start))


@router.post("/execute/stream", summary="流式执行 bash 命令 (SSE)")
async def execute_command_stream(
    request: ExecuteRequest,
    job_origin: str | None = Header(default=None, alias="X-Sandbox-Job-Origin"),
):
    """流式执行 bash 命令，通过 SSE 实时推送输出（旧契约：timeout 默认 30s / 上限 300s）。

    事件格式：
      data: {"type": "stdout", "chunk": "..."}
      data: {"type": "stderr", "chunk": "..."}
      data: {"type": "done"}

    ``env`` 不合法在开始推流前回 400（与 ``execute`` 一致）。
    """
    try:
        check_job_env(request.env)
    except ToolError as e:
        raise HTTPException(status_code=400, detail=f"终端错误: {e.message}")

    async def event_gen():
        try:
            async for event in get_bash_tool().execute_stream(
                request.command, request.timeout, session=request.session,
                origin=_origin(job_origin), env=request.env,
            ):
                yield f"data: {json.dumps(event, ensure_ascii=False)}\n\n"
        except Exception as e:
            err_event = {"type": "error", "chunk": str(e)}
            yield f"data: {json.dumps(err_event, ensure_ascii=False)}\n\n"

    return StreamingResponse(event_gen(), media_type="text/event-stream")


@router.post("/restart", response_model=RestartResponse, summary="重启终端会话")
async def restart_terminal(request: RestartRequest | None = None):
    """重启终端会话：kill 该会话正在跑的 job（SIGKILL）并销毁其 tmux session，
    cwd / 环境变量恢复初始值。

    返回:
        RestartResponse: 包含重启结果信息
    """
    try:
        tool = get_bash_tool()
        result = await tool.restart(request.session if request else None)
        return RestartResponse(
            success=True,
            message=result.system or "终端已重启",
        )
    except ToolError as e:
        raise HTTPException(status_code=400, detail=f"终端错误: {e.message}")
    except Exception as e:
        raise HTTPException(status_code=500, detail=f"重启终端失败: {str(e)}")
