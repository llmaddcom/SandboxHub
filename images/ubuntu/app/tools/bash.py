"""
终端工具模块 - tmux 会话内的 job 化命令执行（issue #30 → tmux 化，承接 createrole#367）。

模型：
- 容器内跑一个 tmux server；**每个对话会话一个 tmux session**（调用方经 ``session``
  字段指定，缺省 ``default``），互不可见。
- 每条命令是一个 job = 该 session 里的一个 tmux window（窗口名 = job_id）。命令经
  ``script -q -f -e`` 在 PTY 里运行：stdout/stderr 与终端所见一致、逐字节写
  ``/tmp/cr-jobs/<job_id>.log``（模型可 tail/grep），交互式程序（REPL、要输入的安装向导）
  可用 ``tmux send-keys -t <job_id>`` 喂输入、``tmux capture-pane -p -t <job_id>`` 看屏幕。
- 「持久会话」= 跨 job 传递的 cwd + 导出环境（按 tmux session 各自维护）：job 结束时
  （EXIT trap）把 ``pwd`` 与 ``env -0`` 落盘，同 session 的下一个 job 以此为起点。
  ``cd``/``export``/``source venv`` 因而跨调用保留；shell 函数/别名/未导出变量不跨越。
- 多 job 并行：同一容器同时可跑多个 job。活跃窗口到 ``MAX_LIVE_WINDOWS`` 时
  拒绝新提交（``JobLimitError``，机器码 ``job_limit_reached``），已有任务继续运行；提交前先回收
  已完成窗口。
- detached（SandboxHub#90）：调用方不再等它的 job（提交时 ``background``，或之后 ``detach``）。
  它结束时**不回写**会话的 cwd / 导出环境——否则会覆盖其后前台命令留下的状态；前台跑完的照旧回写。
- 结果落盘：结算时把退出码、终止原因、谁停的、是否 detached 写进 ``<job_id>.result``，任务台账
  （activity）据此回报，不依赖内存里的 job 记录。
- 完成判定：``remain-on-exit`` 下轮询 ``pane_dead`` / ``pane_dead_status``（= 命令退出码，
  信号致死为 128+N）；结束后窗口即销毁，日志保留。
- ``timeout``：无默认、无上限。到期先 SIGINT，宽限后 SIGKILL，都发给任务的全部进程。
- ``wait``：调用方单次最多等待秒数（默认 30，上限 120），到点先返回 running。
- 按命令注入的环境变量（``env``，SandboxHub#117）：只对这条命令及其子进程生效。值经内存 tmpfs
  里的一次性文件交给包装脚本（脚本读完即删，命令行里只有路径），保存会话环境时剔除这些键，
  所以同会话的下一条命令看不到，``.envin`` / ``.env`` 与作业记录里也没有；转后台后随进程有效。
- 兼容旧形态：``BashTool.execute(command, timeout)`` 阻塞至结束（默认 30s、最大 300s），
  返回 ToolResult；``execute_stream`` 按行 SSE。
"""

import asyncio
import json
import os
import re
import secrets
import shlex
import signal
import subprocess
import time
from dataclasses import dataclass, field
from pathlib import Path

from .base import CLIResult, ToolError, ToolResult

# ---- job 契约参数 ----
DEFAULT_WAIT = 30.0
MAX_WAIT = 120.0
KILL_GRACE = 5.0          # timeout 到期：SIGINT → 等这么久 → SIGKILL
# 单个 job 最长存活（秒，0 = 不限）：SandboxHub v2 注入，到期按 kill_reason=max_lifetime 终止，
# 与调用方 timeout 互不替代（timeout 是单条命令的预期，max_lifetime 是平台兜底）。
MAX_JOB_LIFETIME = float(os.getenv("SANDBOX_JOB_MAX_LIFETIME") or 0)
JOB_DIR = Path(os.getenv("CR_JOB_DIR", "/tmp/cr-jobs"))
MAX_JOB_RECORDS = 200     # 内存保留的 job 记录数（日志文件不删）
# 任务来源台账（SandboxHub#47）：每个 job 落 ``<job_id>.origin``（来源 + 开始时间）与
# ``<job_id>.end``（窗口结束且不再有带该 job 标记的存活进程的时刻）。activity 回报保留期内的条目。
END_POLL_INTERVAL = 1.0   # 窗口已结束、后代进程仍在时，轮询其消失的间隔（结束时间精度）
# 已结束任务在台账（activity 回报）里保留多久（秒，0 = 不清理）；Hub 注入 work_area.job_ledger_retention
LEDGER_RETENTION = float(os.getenv("SANDBOX_JOB_LEDGER_RETENTION") or 86400.0)
# 已结束任务的日志与状态文件保留多久（秒，0 = 不清理）；Hub 注入 work_area.job_log_retention
LOG_RETENTION = float(os.getenv("SANDBOX_JOB_LOG_RETENTION") or 0)
JOB_ID_RE = re.compile(r"^j_[0-9A-HJKMNP-TV-Z]{26}$")

# ---- tmux ----
TMUX_SOCKET = os.getenv("CR_TMUX_SOCKET") or None   # None = 默认 socket（容器内 tmux ls 直接可见）
DEFAULT_SESSION = "default"
# 整个 tmux server 的活跃窗口上限（0 = 不限；默认对标 codex MAX_UNIFIED_EXEC_PROCESSES）。
# Hub 注入 work_area.max_live_jobs。
MAX_LIVE_WINDOWS = int(os.getenv("SANDBOX_JOB_MAX_LIVE") or 64)
POLL_INTERVAL = 0.1       # 轮询 pane 状态的间隔
DEAD_STATUS_TICKS = 10    # pane 已死但退出码未到时最多再等的轮询次数
PANE_COLUMNS, PANE_LINES = 200, 50

# ---- 旧契约参数（BashTool.execute / execute_stream）----
DEFAULT_TIMEOUT = 30.0
MAX_TIMEOUT = 300.0

# ---- 输出截断（响应体口径；日志文件全量）----
HEAD_BYTES = 25 * 1024   # 25 KB
TAIL_BYTES = 25 * 1024   # 25 KB

STATUS_RUNNING = "running"
STATUS_EXITED = "exited"
STATUS_KILLED = "killed"

_SIGNALS = {"INT": signal.SIGINT, "KILL": signal.SIGKILL, "TERM": signal.SIGTERM}

# 不跨 job 传递的环境变量：shell 自行维护的、tmux/script 按窗口注入的
JOB_ACTIVITY_ENV = "CR_SANDBOX_JOB_ID"
PROC_ROOT = Path("/proc")
_JOB_ACTIVITY_RE = re.compile(rb"(?:^|\x00)CR_SANDBOX_JOB_ID=(j_[0-9A-HJKMNP-TV-Z]{26})(?:\x00|$)")
# 控制面凭据：只供本应用校验调用方，不进租户 shell（与 procs 一致，#96）。
# 租户调平台工具用的 CR_SANDBOX_TOKEN / CR_API_BASE 由后端随命令经 ``env`` 注入（#117），不在此列。
_CONTROL_ENV = frozenset({"SANDBOX_API_TOKEN"})
_ENV_SKIP = {"_", "PWD", "OLDPWD", "SHLVL", "TMUX", "TMUX_PANE", "LINES", "COLUMNS", JOB_ACTIVITY_ENV,
             *_CONTROL_ENV}
_ENV_NAME_RE = re.compile(r"^[A-Za-z_][A-Za-z0-9_]*$")
# 按命令注入的环境变量交给包装脚本的地方：内存 tmpfs，不放 JOB_DIR（v2 实例的 /tmp 绑在宿主工作区目录上）。
JOB_ENV_DIR = Path("/dev/shm/cr-job-env")  # const(security): 注入的值只过内存，不落宿主盘


def session_processes(sid: int) -> set[int]:
    """会话 ``sid`` 里还活着的进程（僵尸不算）。"""
    found: set[int] = set()
    for stat in Path("/proc").glob("[0-9]*/stat"):
        try:
            # 进程名可能含空格和 ')'；最后一个 ')' 之后依次是 state、ppid、pgrp、session
            state, _, _, session = stat.read_text().rsplit(")", 1)[1].split()[:4]
        except OSError:
            continue  # 刚退出
        if int(session) == sid and state not in ("Z", "X", "x"):
            found.add(int(stat.parent.name))
    return found


def count_marked_processes() -> int:
    """Count live job descendants, including nohup/setsid children after their job exits.

    The inherited marker is a non-secret job ID, independent of in-memory job
    retention and process groups. Read only; never log process environments.
    An unreadable process makes an otherwise empty result unknown, not idle.
    """
    return len(scan_marked_processes())


def scan_marked_processes() -> list[str]:
    """One job ID per live marked process (see ``count_marked_processes``)."""
    return scan_marked(_JOB_ACTIVITY_RE)


def scan_marked(marker: re.Pattern) -> list[str]:
    """One marker value per live process whose environment matches ``marker``.

    Shared by terminal jobs (``CR_SANDBOX_JOB_ID``) and long-lived procs
    (``CR_SANDBOX_PROC_ID``, app/tools/procs.py); each caller scans its own marker.
    """
    found: list[str] = []
    uncertain = False
    try:
        processes = list(PROC_ROOT.iterdir())
    except OSError as exc:
        raise ToolError("无法读取进程活性，保留现有任务。") from exc
    for process in processes:
        if not process.name.isdigit():
            continue
        marked = None
        try:
            # comm can contain spaces and ')'; fields after the final ')' start
            # at state (field 3), and starttime is field 22. Recheck identity so
            # PID reuse cannot turn an unknown/new process into a false idle.
            before = (process / "stat").read_text().rsplit(")", 1)[1].split()
            if before[0] in ("Z", "X", "x"):
                continue
            marked = marker.search((process / "environ").read_bytes())
            after = (process / "stat").read_text().rsplit(")", 1)[1].split()
            if before[19] != after[19]:
                uncertain = True
            elif marked and after[0] not in ("Z", "X", "x"):
                found.append(marked.group(1).decode())
        except OSError:
            if marked:
                # A marked parent may have just forked and exited after /proc
                # was enumerated. Preserve this lease until a later probe.
                found.append(marked.group(1).decode())
            else:
                # Even an exited PID may have spawned a child after this scan
                # began. A later complete scan can safely establish idleness.
                uncertain = True
        except (IndexError, ValueError):
            uncertain = True
    if uncertain and not found:
        raise ToolError("部分进程活性无法确认，保留现有任务。")
    return found

# job 包装脚本（经 script 在 PTY 里由 bash 执行）：$1 = 状态文件基名，$2 = 按命令注入的环境变量文件
# （可无）。先落 pid（kill 用），载入上一 job 的导出环境，EXIT trap 保证 exit / 报错 / SIGINT 后
# 仍能保存 cwd / env 与退出码（.rc）。退出码以 .rc 为准：tmux 3.2a 的 pane_dead_status
# 会偶发永久为空，只作兜底（SIGKILL 致死无 trap 时）。INT/TERM 显式 exit 130/143：
# 否则 bash 被信号打断后 EXIT trap 里的 $? 是 0，退出码会失真。
# 注入的变量（#117）：导出后立即删文件再跑命令；存 env 时 ``-u`` 剔除这些键，值不进 .env。
# 文件不在（被删了）就不跑命令，以免命令在缺变量的情况下照常执行。
_WRAPPER = """\
__cr_state="$1"; __cr_envfile="$2"; set --
echo $$ > "$__cr_state.pid"
if [ -s "$__cr_state.envin" ]; then
  while IFS= read -r -d '' __cr_kv; do export -- "$__cr_kv" 2>/dev/null; done < "$__cr_state.envin"
fi
__cr_drop=()
__cr_save() {
  __cr_rc=$?
  pwd -P > "$__cr_state.cwd" 2>/dev/null; env -0 "${__cr_drop[@]}" > "$__cr_state.env" 2>/dev/null
  echo "$__cr_rc" > "$__cr_state.rc"
}
trap __cr_save EXIT
trap 'exit 130' INT
trap 'exit 143' TERM
if [ -n "$__cr_envfile" ]; then
  if [ ! -r "$__cr_envfile" ]; then echo "本条命令的环境变量没有送达，命令未执行。" >&2; exit 125; fi
  while IFS= read -r -d '' __cr_kv; do
    __cr_drop+=(-u "${__cr_kv%%=*}"); export -- "$__cr_kv"
  done < "$__cr_envfile"
  rm -f -- "$__cr_envfile"
fi
unset __cr_kv __cr_envfile
. "$__cr_state.sh"
"""


def check_job_env(env: dict[str, str] | None) -> dict[str, str]:
    """校验按命令注入的环境变量（#117）；不合法抛 ToolError，报错只带键名、不带值。"""
    env = dict(env or {})
    for key, value in env.items():
        if not isinstance(key, str) or not _ENV_NAME_RE.match(key):
            raise ToolError(f"env 的键不是合法的环境变量名：{key!r}")
        if key in _ENV_SKIP or key.startswith("__cr_"):   # __cr_ 前缀是包装脚本的内部变量
            raise ToolError(f"env 的键由终端自己维护，不能按命令注入：{key}")
        if not isinstance(value, str) or "\0" in value:
            raise ToolError(f"env 的值须是不含 NUL 的字符串：{key}")
    return env


# script(1) 在日志首尾写的标记行（util-linux 2.37/2.38 均如此，-q 只静默终端）；读日志时剥离
_SCRIPT_HEADER = b"Script started on "
_SCRIPT_FOOTER_RE = re.compile(rb"\n?Script done on [^\n]*\n?$")
# 终端转义序列（CSI / OSC / 其余 ESC 序列）：TERM=dumb 下程序基本不发，兜底清理
_ANSI_RE = re.compile(r"\x1b\[[0-?]*[ -/]*[@-~]|\x1b\][^\x07\x1b]*(?:\x07|\x1b\\)|\x1b[@-Z\\-_]")
# 行尾的一个或多个 \r 都只是换行（pty ONLCR 会叠加），不是进度条覆盖
_CRLF_RE = re.compile(r"\r+\n")


def _clean_tty(text: str) -> str:
    """PTY 输出 → 模型可读文本：去转义序列、``\\r+\\n``→LF、``\\r`` 覆盖只留最后一段（进度条）。

    行尾的 ``\\r`` 不是覆盖：``cat`` 一份 script(1) 日志（行尾本就是 ``\\r\\n``）时 pty 再补一个 ``\\r``，
    得到 ``内容\\r\\r\\n``；先归一行尾，否则整行会被当成进度条覆盖掉（#94）。
    """
    text = _CRLF_RE.sub("\n", _ANSI_RE.sub("", text))
    if "\r" in text:
        text = "\n".join(seg.rsplit("\r", 1)[-1] for seg in text.split("\n"))
    return text


def _head_tail_truncate(text: str) -> str:
    """Keep first HEAD_BYTES + last TAIL_BYTES; replace middle with notice."""
    b = text.encode()
    if len(b) <= HEAD_BYTES + TAIL_BYTES:
        return text
    omitted = len(b) - HEAD_BYTES - TAIL_BYTES
    return (
        b[:HEAD_BYTES].decode(errors="replace")
        + f"\n[...{omitted} bytes 已省略...]\n"
        + b[-TAIL_BYTES:].decode(errors="replace")
    )


def _read_span(path: Path, start: int, end: int) -> str:
    """读取日志 [start, end) 并按 head/tail 口径截断；大文件只读首尾，不整读。"""
    length = max(0, end - start)
    if length == 0:
        return ""
    try:
        with open(path, "rb") as f:
            if length <= HEAD_BYTES + TAIL_BYTES:
                f.seek(start)
                return f.read(length).decode(errors="replace")
            f.seek(start)
            head = f.read(HEAD_BYTES)
            f.seek(end - TAIL_BYTES)
            tail = f.read(TAIL_BYTES)
    except OSError:
        return ""
    omitted = length - HEAD_BYTES - TAIL_BYTES
    return (
        head.decode(errors="replace")
        + f"\n[...{omitted} bytes 已省略...]\n"
        + tail.decode(errors="replace")
    )


def new_ulid(prefix: str) -> str:
    """时间有序的 id：前缀 + 48bit 毫秒时间戳 + 80bit 随机（Crockford base32，26 位）。"""
    alphabet = "0123456789ABCDEFGHJKMNPQRSTVWXYZ"
    value = (int(time.time() * 1000) << 80) | secrets.randbits(80)
    out = []
    for _ in range(26):
        out.append(alphabet[value & 31])
        value >>= 5
    return prefix + "".join(reversed(out))


def _new_job_id() -> str:
    return new_ulid("j_")


def session_name(raw: str | None) -> str:
    """调用方的会话标识 → tmux session 名（tmux 不允许 ``.`` ``:``，其余非字母数字统一成 ``_``）。"""
    if not raw:
        return DEFAULT_SESSION
    name = re.sub(r"[^A-Za-z0-9_-]", "_", raw.strip())[:48]
    return name or DEFAULT_SESSION


class JobLimitError(ToolError):
    """活跃终端已满：新命令未执行。``limit`` / ``running`` 供调用方原样告诉使用者。"""

    code = "job_limit_reached"

    def __init__(self, limit: int, running: int):
        super().__init__(
            f"活跃终端已达容量 {limit}（当前 {running} 个在运行），新命令未执行，已有任务继续运行。"
            "请等待任务结束，或先终止不再需要的任务后再提交。"
        )
        self.limit = limit
        self.running = running
        self.args = (self.message,)


KILLERS = ("model", "user", "platform")


@dataclass
class Job:
    id: str
    command: str
    session: str
    log_path: Path
    state_base: Path
    timeout: float | None
    pane_id: str = ""
    status: str = STATUS_RUNNING
    exit_code: int | None = None
    kill_reason: str | None = None      # "timeout" | "max_lifetime" | "kill:INT" | "restart" | "evicted" | "window_closed"
    started_at: float = field(default_factory=time.time)
    finished_at: float | None = None
    # 来源（Hub 经受信头交来的 session_id / turn_id）；None = 未带来源
    origin: dict | None = None
    # 窗口结束且不再有带本 job 标记的存活进程的时刻（上界）；None = 仍可能在跑
    ended_at: float | None = None
    # 调用方不再等它（后台任务）：结束时不回写会话 cwd / 导出环境
    detached: bool = False
    # 谁要求终止的："model" | "user" | "platform"；未说明或自然结束为 None
    killed_by: str | None = None
    # 按命令注入的环境变量的键（只记名字，不留值）：回写会话环境时剔除
    env_keys: tuple[str, ...] = ()
    dead_ticks: int = 0
    sigkilled: bool = False             # 我方已对它发过 SIGKILL（退出码兜底 137）
    done: asyncio.Event = field(default_factory=asyncio.Event)
    _kill_lock: asyncio.Lock = field(default_factory=asyncio.Lock)

    @property
    def finished(self) -> bool:
        return self.done.is_set()

    @property
    def pid(self) -> int | None:
        """包装 shell 的 pid，也是 job 的会话号 SID（job 起步后由包装脚本落盘；极早期可能还没有）。"""
        return self._read_int(".pid")

    @property
    def trap_rc(self) -> int | None:
        """包装脚本 EXIT trap 落盘的退出码；被 SIGKILL 直接打死时没有。"""
        return self._read_int(".rc")

    def _read_int(self, suffix: str) -> int | None:
        try:
            text = self.state_base.with_suffix(suffix).read_text().strip()
        except OSError:
            return None
        try:
            return int(text)
        except ValueError:
            return None

    @property
    def env_path(self) -> Path:
        """按命令注入的环境变量交给包装脚本的文件（脚本读完即删）。"""
        return JOB_ENV_DIR / self.id

    def log_size(self) -> int:
        try:
            return self.log_path.stat().st_size
        except OSError:
            return 0

    def _raw_span(self, start: int, end: int) -> bytes:
        try:
            with open(self.log_path, "rb") as f:
                f.seek(start)
                return f.read(max(0, end - start))
        except OSError:
            return b""

    def read(self, start: int, end: int | None = None) -> tuple[str, int]:
        """读 [start, end or size)，返回 (清洗+截断后的文本, 新 cursor)。

        cursor 是日志文件的原始字节偏移；script 的首尾标记行只在读到文件头/已结束的文件尾
        时剥离，不影响偏移语义。
        """
        size = self.log_size()
        end = size if end is None else min(end, size)
        start = min(max(start, 0), end)
        if start == 0 and end > 0:
            # 头标记行带完整命令行（状态文件与注入变量文件的路径），目录深时超过几百字节
            head = self._raw_span(0, min(end, 4096))
            if head.startswith(_SCRIPT_HEADER):
                nl = head.find(b"\n")
                if nl >= 0:
                    start = min(nl + 1, end)
        text_end = end
        if end == size and end - start > 0:
            tail = self._raw_span(max(start, end - 256), end)
            m = _SCRIPT_FOOTER_RE.search(tail)
            if m:
                text_end = end - (len(tail) - m.start())
                if not self.finished:
                    # 尾标记刚写下、pane 尚未判死：先扣住不回传，cursor 停在标记前，
                    # 结束后的下一次读再整体剥离（避免增量读把标记行漏给调用方）
                    end = text_end
        return _clean_tty(_read_span(self.log_path, start, text_end)), end


@dataclass
class _SessionState:
    """一个 tmux session 的跨 job 状态：cwd / 导出环境 / 待带回的提示。"""

    name: str
    initial_cwd: str
    initial_env: dict[str, str]
    cwd: str = ""
    env: dict[str, str] = field(default_factory=dict)
    notes: list[str] = field(default_factory=list)

    def __post_init__(self) -> None:
        self.cwd = self.cwd or self.initial_cwd
        self.env = self.env or dict(self.initial_env)

    def reset(self) -> None:
        self.cwd = self.initial_cwd
        self.env = dict(self.initial_env)


class Tmux:
    """tmux 命令行薄封装（异步 + 关闭时的同步版）。"""

    def __init__(self, socket: str | None = None):
        self.socket = socket if socket is not None else TMUX_SOCKET

    @staticmethod
    def _env() -> dict[str, str]:
        """tmux 客户端的环境：去掉控制面凭据。server 由第一次调用启动并继承它，窗口再继承 server。"""
        return {k: v for k, v in os.environ.items() if k not in _CONTROL_ENV}

    def _argv(self, *args: str) -> list[str]:
        base = ["tmux"] + (["-S", self.socket] if self.socket else [])
        return base + list(args)

    async def run(self, *args: str) -> str:
        # 走线程里的同步 subprocess 而非 asyncio 子进程：tmux 命令都是毫秒级短调用，且
        # asyncio 子进程在调用协程被取消（事件循环收尾）时会把 loop 关闭卡死。
        proc = await asyncio.to_thread(
            subprocess.run, self._argv(*args),
            stdin=subprocess.DEVNULL, capture_output=True, timeout=15, check=False,
            env=self._env(),
        )
        if proc.returncode != 0:
            raise ToolError(f"tmux {args[0]} 失败: {proc.stderr.decode(errors='replace').strip()}")
        return proc.stdout.decode(errors="replace")

    async def ok(self, *args: str) -> bool:
        try:
            await self.run(*args)
            return True
        except ToolError:
            return False

    def run_sync(self, *args: str) -> None:
        subprocess.run(self._argv(*args), stdin=subprocess.DEVNULL,
                       stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL, check=False,
                       env=self._env())

    async def list_panes(self, *, strict: bool = False) -> list[dict]:
        """server 上全部 pane：pane_id / dead / dead_status / activity / session / window。"""
        try:
            out = await self.run(
                "list-panes", "-a", "-F",
                "#{pane_id}\t#{pane_dead}\t#{pane_dead_status}\t#{window_activity}\t"
                "#{session_name}\t#{window_name}",
            )
        except ToolError as exc:
            detail = exc.message.lower()
            absent = "no server running" in detail or detail.endswith("no current target") or (
                "error connecting to" in detail and "no such file or directory" in detail
            )
            if strict and not absent:
                raise
            return []
        panes = []
        for line in out.splitlines():
            parts = line.split("\t")
            if len(parts) < 6:
                if strict:
                    raise ToolError("tmux 活跃任务查询返回无效数据，保留现有任务。")
                continue
            pane_id, dead, dead_status, activity, sess, win = parts[:6]
            panes.append({
                "pane_id": pane_id,
                "dead": dead == "1",
                "dead_status": int(dead_status) if dead_status.lstrip("-").isdigit() else None,
                "activity": int(activity) if activity.isdigit() else 0,
                "session": sess,
                "window": win,
            })
        return panes


class JobSession:
    """tmux 化的 job 会话：多 job 并行，按 tmux session 各自传递 cwd / 导出环境。"""

    def __init__(self, cwd: str | None = None, env: dict[str, str] | None = None,
                 tmux: Tmux | None = None):
        # SANDBOX_CWD：v2 实例的工作目录（/workspace/work）；不存在时退回进程 cwd。
        preset = os.getenv("SANDBOX_CWD", "")
        self._initial_cwd = cwd or (preset if preset and os.path.isdir(preset) else os.getcwd())
        self._initial_env = {
            k: v for k, v in (env if env is not None else os.environ).items()
            if k not in _ENV_SKIP and _ENV_NAME_RE.match(k)
        }
        self.tmux = tmux or Tmux()
        self.states: dict[str, _SessionState] = {}
        self.jobs: dict[str, Job] = {}
        self._supervisor: asyncio.Task | None = None
        self._end_tracker: asyncio.Task | None = None
        self._starting: set[str] = set()   # 已落来源、窗口尚未建好的 job
        self._submit_lock = asyncio.Lock()
        JOB_DIR.mkdir(parents=True, exist_ok=True)

    # ------------------------------------------------------------------ 会话状态
    def state(self, session: str | None = None) -> _SessionState:
        name = session_name(session)
        st = self.states.get(name)
        if st is None:
            st = self.states[name] = _SessionState(
                name=name, initial_cwd=self._initial_cwd, initial_env=self._initial_env
            )
        return st

    @property
    def running(self) -> list[Job]:
        return [j for j in self.jobs.values() if not j.finished]

    # ------------------------------------------------------------------ 提交
    async def start_job(self, command: str, timeout: float | None = None,
                        session: str | None = None, origin: dict | None = None,
                        background: bool = False, env: dict[str, str] | None = None) -> Job:
        # 容量检查与创建窗口原子化，避免并发提交越过窗口上限。
        async with self._submit_lock:
            return await self._start_job(command, timeout, session, origin, background, env)

    async def _start_job(self, command: str, timeout: float | None,
                         session: str | None, origin: dict | None = None,
                         background: bool = False, env: dict[str, str] | None = None) -> Job:
        """在该 session 的 tmux 会话里开一个窗口跑命令；返回 running 的 job。

        ``env`` 只对这条命令生效（#117），不进会话环境与作业记录。
        """
        if not command:
            raise ToolError("未提供命令。")
        if timeout is not None and timeout <= 0:
            raise ToolError("timeout 必须大于 0。")
        env = check_job_env(env)
        st = self.state(session)
        await self._reap_windows()

        job_id = _new_job_id()
        base = JOB_DIR / job_id
        job = Job(
            id=job_id,
            command=command,
            session=st.name,
            log_path=base.with_suffix(".log"),
            state_base=base,
            timeout=timeout,
            origin=origin,
            detached=background,
            env_keys=tuple(env),
        )
        base.with_suffix(".sh").write_text(command + "\n")
        base.with_suffix(".run.sh").write_text(_WRAPPER)
        base.with_suffix(".envin").write_bytes(
            b"".join(f"{k}={v}".encode(errors="replace") + b"\0" for k, v in st.env.items())
        )

        cwd = st.cwd
        if not os.path.isdir(cwd):
            st.notes.append(f"⚠️ 上次工作目录 {cwd} 已不存在，已回退到 {self._initial_cwd}")
            cwd = st.cwd = self._initial_cwd

        # exec：不留外层 sh（dash 会另起子进程），包装 shell 的 pid 因此就是会话号
        inner = (
            f"exec env {JOB_ACTIVITY_ENV}={job_id} "
            f"/bin/bash --noprofile --norc {shlex.quote(str(base.with_suffix('.run.sh')))} "
            f"{shlex.quote(str(base))}"
        )
        if env:
            self._write_job_env(job, env)
            inner += f" {shlex.quote(str(job.env_path))}"
        window_cmd = f"exec script -q -f -e -c {shlex.quote(inner)} {shlex.quote(str(job.log_path))}"
        # 来源先于进程落盘：台账不会漏掉已经在跑的 job
        self._write_origin(job)
        if job.detached:
            self._mark_detached(job)
        self._starting.add(job_id)
        try:
            job.pane_id = await self._open_window(st.name, job_id, cwd, window_cmd)
        except BaseException:
            base.with_suffix(".origin").unlink(missing_ok=True)
            base.with_suffix(".detached").unlink(missing_ok=True)
            job.env_path.unlink(missing_ok=True)
            raise
        finally:
            self._starting.discard(job_id)

        self.jobs[job_id] = job
        self._prune()
        self._ensure_supervisor()
        return job

    @staticmethod
    def _write_job_env(job: Job, env: dict[str, str]) -> None:
        """把注入的变量写进只有本进程用户可读的一次性文件（包装脚本读完即删）。"""
        data = b"".join(f"{k}={v}".encode(errors="replace") + b"\0" for k, v in env.items())
        try:
            JOB_ENV_DIR.mkdir(mode=0o700, parents=True, exist_ok=True)
            fd = os.open(job.env_path, os.O_WRONLY | os.O_CREAT | os.O_EXCL, 0o600)
            try:
                os.write(fd, data)
            finally:
                os.close(fd)
        except OSError as exc:
            job.env_path.unlink(missing_ok=True)
            raise ToolError(f"无法交付本条命令的环境变量，命令未执行：{exc.strerror or exc}") from exc

    async def _open_window(self, session: str, name: str, cwd: str, command: str) -> str:
        """在 session 里开窗口，session 不在就新建；返回 pane_id。

        不先查 session 在不在：监督循环清掉最后一个窗口时 session 随之消失，查完再开会扑空（#150）。
        """
        new_window = ("new-window", "-d", "-P", "-F", "#{pane_id}", "-t", f"={session}:",
                      "-n", name, "-c", cwd, command)
        try:
            return (await self.tmux.run(*new_window)).strip()
        except ToolError:
            pass
        try:
            # 选项与建会话在同一次调用里、排在前面：第一条命令再短，结束时 remain-on-exit 也已生效
            return (await self.tmux.run(
                "start-server", ";", "set-option", "-g", "remain-on-exit", "on",
                ";", "set-option", "-g", "history-limit", "50000",
                ";", "set-option", "-g", "exit-empty", "off", ";", "set-option", "-g", "status", "off",
                ";", "new-session", "-d", "-P", "-F", "#{pane_id}", "-s", session,
                "-x", str(PANE_COLUMNS), "-y", str(PANE_LINES), "-n", name, "-c", cwd, command,
            )).strip()
        except ToolError as exc:
            if "duplicate session" not in exc.message:
                raise
        # session 在：要么刚被别人建好，要么第一次失败另有原因，再开一次由它如实报错
        return (await self.tmux.run(*new_window)).strip()

    async def _reap_windows(self) -> None:
        """先清已结算的退出窗口，再查容量；容量满时拒绝新任务，不强杀旧任务。"""
        panes = await self.tmux.list_panes(strict=True)
        # 仅清已结算的退出窗口；日志与 job 记录保留供 wait/read 查询。
        for pane in panes:
            job = self._job_by_pane(pane["pane_id"])
            if pane["dead"] and job is not None and job.finished:
                await self.tmux.ok("kill-pane", "-t", pane["pane_id"])
        live = [pane for pane in panes if not pane["dead"]]
        if 0 < MAX_LIVE_WINDOWS <= len(live):
            raise JobLimitError(MAX_LIVE_WINDOWS, len(live))

    def _job_by_pane(self, pane_id: str) -> Job | None:
        for job in self.jobs.values():
            if job.pane_id == pane_id:
                return job
        return None

    # ------------------------------------------------------------------ 监督
    def _ensure_supervisor(self) -> None:
        if self._supervisor is None or self._supervisor.done():
            self._supervisor = asyncio.get_running_loop().create_task(self._supervise())

    async def _supervise(self) -> None:
        """单循环轮询全部 running job：pane 死亡即结算；timeout 到期即终止。"""
        while self.running:
            await asyncio.sleep(POLL_INTERVAL)
            running = self.running   # 先取任务再查窗口：查询途中才开的窗口不在结果里，不能当成已消失（#150）
            try:
                panes = {p["pane_id"]: p for p in await self.tmux.list_panes(strict=True)}
            except ToolError:
                # 临时查询失败不是“窗口消失”；保留 job 状态，避免提前报告任务失败。
                await asyncio.sleep(1.0)
                continue
            now = time.time()
            for job in running:
                pane = panes.get(job.pane_id)
                if pane is None:
                    # 窗口没了（模型 tmux kill-window / 被淘汰 / server 退出）
                    self._settle(job, None, job.kill_reason or "window_closed")
                elif pane["dead"]:
                    rc = job.trap_rc
                    if rc is None:
                        # 无 trap 退出码（SIGKILL 致死）：等几拍 pane_dead_status；仍无则按
                        # 是否由我方 SIGKILL 兜底为 137，否则如实为 None
                        job.dead_ticks += 1
                        rc = pane["dead_status"]
                        if rc is None and job.dead_ticks < DEAD_STATUS_TICKS:
                            continue
                        if rc is None and job.sigkilled:
                            rc = 137
                    # 先销毁窗口再结算：调用方拿到终态时窗口已不在（日志保留）
                    await self.tmux.ok("kill-pane", "-t", job.pane_id)
                    self._settle(job, rc, job.kill_reason)
                elif job.timeout is not None and now - job.started_at >= job.timeout:
                    asyncio.get_running_loop().create_task(self._terminate(job, "timeout"))
                elif (
                    MAX_JOB_LIFETIME > 0
                    and job.kill_reason is None
                    and now - job.started_at >= MAX_JOB_LIFETIME
                ):
                    asyncio.get_running_loop().create_task(self._terminate(job, "max_lifetime"))

    def _settle(self, job: Job, exit_code: int | None, kill_reason: str | None) -> None:
        job.exit_code = exit_code
        job.kill_reason = kill_reason
        job.status = STATUS_KILLED if kill_reason else STATUS_EXITED
        job.finished_at = time.time()
        if job.env_keys:
            # 兜底：包装脚本没来得及读（起步即被杀）时，注入的变量也不留在内存盘上
            job.env_path.unlink(missing_ok=True)
        if not job.detached:
            # detached 的任务不回写：它启动时的 cwd / 环境快照早已过时，回写会盖掉之后前台命令的状态
            self._load_state(job)
        self._write_result(job)
        job.done.set()
        self._ensure_end_tracker()
        if kill_reason:
            # 被终止的 job：包装 bash 退出不代表进程都没了（非交互 shell 的后台子进程
            # 默认忽略 SIGINT），宽限后 SIGKILL 扫尾
            asyncio.get_running_loop().create_task(self._sweep(job))

    async def _sweep(self, job: Job) -> None:
        if job.pid is None or not session_processes(job.pid):
            return
        await asyncio.sleep(KILL_GRACE)
        self._signal_processes(job, signal.SIGKILL, force=True)

    async def _terminate(self, job: Job, reason: str) -> None:
        """先 SIGINT，宽限后 SIGKILL。"""
        if job.finished:
            return
        job.kill_reason = job.kill_reason or reason
        await self._signal(job, signal.SIGINT)
        try:
            await asyncio.wait_for(asyncio.shield(job.done.wait()), KILL_GRACE)
        except asyncio.TimeoutError:
            await self._signal(job, signal.SIGKILL)

    async def _signal(self, job: Job, sig: signal.Signals) -> None:
        """向 job 的全部进程发信号；pid 尚未落盘（刚起步）时退化为 tmux 侧动作。"""
        if job.finished:
            return
        if self._signal_processes(job, sig):
            return
        if sig is signal.SIGINT:
            await self.tmux.ok("send-keys", "-t", job.pane_id, "C-c")
        else:
            job.sigkilled = True
            await self.tmux.ok("kill-pane", "-t", job.pane_id)

    @staticmethod
    def _signal_processes(job: Job, sig: signal.Signals, force: bool = False) -> bool:
        """向 job 会话里的每个进程发信号。返回 False 表示 pid 还没落盘、没发出去。

        不按进程组发：``timeout`` 等命令会自建进程组，按组发会漏掉它们。
        """
        if job.finished and not force:
            return True
        pid = job.pid
        if pid is None:
            return False
        if sig is signal.SIGKILL:
            job.sigkilled = True
        sent: set[int] = set()
        while fresh := session_processes(pid) - sent:
            for process in fresh:
                try:
                    os.kill(process, sig)
                except (ProcessLookupError, PermissionError):
                    pass
            sent |= fresh
            if sig is not signal.SIGKILL:
                break  # 收到 INT / TERM 后起的收尾命令要能跑完；KILL 则追到没有新进程为止
        return True

    def _load_state(self, job: Job) -> None:
        """job 结束后读取其落盘的 cwd / env 作为同 session 下一个 job 的起点。"""
        st = self.state(job.session)
        try:
            cwd = job.state_base.with_suffix(".cwd").read_text().strip()
            if cwd:
                st.cwd = cwd
        except OSError:
            pass
        try:
            raw = job.state_base.with_suffix(".env").read_bytes()
        except OSError:
            return
        if not raw:
            return
        env: dict[str, str] = {}
        for item in raw.split(b"\0"):
            if not item or b"=" not in item:
                continue
            k, v = item.decode(errors="replace").split("=", 1)
            if k in _ENV_SKIP or not _ENV_NAME_RE.match(k):
                continue
            env[k] = v
        for k in job.env_keys:
            # 按命令注入的键不进会话（包装脚本存 env 时已剔除，这里再兜一次）；会话里原有的同名变量一并去掉
            env.pop(k, None)
        if env:
            st.env = env

    # ------------------------------------------------------------------ 来源台账
    @staticmethod
    def _write_origin(job: Job) -> None:
        origin = job.origin or {}
        value = {
            "session_id": origin.get("session_id"),
            "turn_id": origin.get("turn_id"),
            "started_at": job.started_at,
        }
        job.state_base.with_suffix(".origin").write_text(json.dumps(value))

    @staticmethod
    def _mark_detached(job: Job) -> None:
        try:
            job.state_base.with_suffix(".detached").write_text("1")
        except OSError:
            pass

    @staticmethod
    def _write_result(job: Job) -> None:
        """结算结果落盘：台账在内存记录被淘汰或服务重启后仍能回报退出码与结束原因。"""
        value = {
            "exit_code": job.exit_code,
            "kill_reason": job.kill_reason,
            "killed_by": job.killed_by,
            "detached": job.detached,
        }
        try:
            job.state_base.with_suffix(".result").write_text(json.dumps(value))
        except OSError:
            pass

    def _result(self, job_id: str) -> dict:
        """一个 job 的结果字段：内存记录优先，其次落盘的 ``.result`` / ``.detached``。"""
        job = self.jobs.get(job_id)
        base = JOB_DIR / job_id
        if job is not None:
            return {
                "exit_code": job.exit_code,
                "kill_reason": job.kill_reason if job.finished else None,
                "killed_by": job.killed_by if job.finished else None,
                "detached": job.detached,
            }
        out = {"exit_code": None, "kill_reason": None, "killed_by": None,
               "detached": base.with_suffix(".detached").exists()}
        try:
            saved = json.loads(base.with_suffix(".result").read_text())
        except (OSError, ValueError):
            return out
        if not isinstance(saved, dict):
            return out
        code, reason, by = saved.get("exit_code"), saved.get("kill_reason"), saved.get("killed_by")
        out["exit_code"] = code if type(code) is int else None
        out["kill_reason"] = reason if isinstance(reason, str) else None
        out["killed_by"] = by if by in KILLERS else None
        out["detached"] = out["detached"] or saved.get("detached") is True
        return out

    @staticmethod
    def _write_end(job_id: str, at: float) -> None:
        try:
            (JOB_DIR / job_id).with_suffix(".end").write_text(repr(at))
        except OSError:
            pass

    def _ensure_end_tracker(self) -> None:
        if self._end_tracker is None or self._end_tracker.done():
            self._end_tracker = asyncio.get_running_loop().create_task(self._track_ends())

    async def _track_ends(self) -> None:
        """窗口已结束的 job：等带其标记的进程（nohup / setsid 后代）全部消失后记结束时间。"""
        while True:
            pending = [j for j in self.jobs.values() if j.finished and j.ended_at is None]
            if not pending:
                return
            try:
                live = set(await asyncio.to_thread(scan_marked_processes))
            except ToolError:
                live = None   # 活性不明：本轮不结算
            if live is not None:
                now = time.time()
                for job in pending:
                    if job.id not in live:
                        job.ended_at = now
                        self._write_end(job.id, now)
            await asyncio.sleep(END_POLL_INTERVAL)

    def ledger(self, marked: set[str], now: float | None = None) -> dict:
        """保留期内的 job 来源与起止时间 + 存活却无来源记录的 job（``marked`` 来自同一次进程扫描）。

        时间为容器内 ``time.time()``（与宿主共用内核实时钟）。结束时间是上界：没被
        后台追踪到的（服务重启前的 job 等）按本次查询时刻结束。
        """
        now = time.time() if now is None else now
        live = set(marked) | {j.id for j in self.running} | set(self._starting)
        entries: list[dict] = []
        recorded: set[str] = set()
        cutoff = now - LEDGER_RETENTION if LEDGER_RETENTION != 0 else float("-inf")
        self._sweep_logs(live, now)
        try:
            paths = list(JOB_DIR.glob("j_*.origin"))
        except OSError:
            paths = []
        for path in paths:
            job_id = path.name[: -len(".origin")]
            if not JOB_ID_RE.match(job_id):
                continue
            try:
                meta = json.loads(path.read_text())
                started = float(meta["started_at"])
            except (OSError, ValueError, KeyError, TypeError):
                continue
            job = self.jobs.get(job_id)
            ended = job.ended_at if job is not None else None
            if ended is None:
                try:
                    ended = float(path.with_suffix(".end").read_text())
                except (OSError, ValueError):
                    ended = None
            if ended is None and job_id not in live:
                ended = now
                if job is not None:
                    job.ended_at = now
                self._write_end(job_id, now)
            recorded.add(job_id)
            if ended is not None and ended < cutoff:
                # 超过保留期：Hub 早已观测并自行持久化，删掉以免台账随容器寿命无限增长
                path.unlink(missing_ok=True)
                for suffix in (".end", ".result", ".detached"):
                    path.with_suffix(suffix).unlink(missing_ok=True)
                continue
            session, turn = meta.get("session_id"), meta.get("turn_id")
            entries.append({
                "job_id": job_id,
                "session_id": session if isinstance(session, str) else None,
                "turn_id": turn if isinstance(turn, str) else None,
                "started_at": started,
                "ended_at": ended,
                **self._result(job_id),
            })
        entries.sort(key=lambda e: (e["started_at"], e["job_id"]))
        return {"jobs": entries, "unattributed_live": sorted(live - recorded)}

    def _sweep_logs(self, live: set[str], now: float) -> None:
        """删掉结束超过 ``LOG_RETENTION`` 的任务的日志与状态文件（0 = 不清理）；台账文件另按其保留期。"""
        if LOG_RETENTION <= 0:
            return
        cutoff = now - LOG_RETENTION
        try:
            logs = list(JOB_DIR.glob("j_*.log"))
        except OSError:
            return
        for path in logs:
            job_id = path.name[: -len(".log")]
            job = self.jobs.get(job_id)
            if job_id in live or (job is not None and not job.finished):
                continue
            try:
                if path.stat().st_mtime >= cutoff:
                    continue
            except OSError:
                continue
            for suffix in (".log", ".sh", ".run.sh", ".envin", ".env", ".cwd", ".pid", ".rc"):
                (JOB_DIR / f"{job_id}{suffix}").unlink(missing_ok=True)

    def _prune(self) -> None:
        if len(self.jobs) <= MAX_JOB_RECORDS:
            return
        for jid in list(self.jobs):
            if len(self.jobs) <= MAX_JOB_RECORDS:
                break
            if self.jobs[jid].finished:
                del self.jobs[jid]

    # ------------------------------------------------------------------ 查询/控制
    def get(self, job_id: str) -> Job:
        job = self.jobs.get(job_id)
        if job is None:
            raise ToolError(f"未知 job：{job_id}")
        return job

    @staticmethod
    async def wait(job: Job, wait: float) -> None:
        """最多等 wait 秒直到 job 结束。"""
        if job.finished or wait <= 0:
            return
        try:
            await asyncio.wait_for(job.done.wait(), wait)
        except asyncio.TimeoutError:
            pass

    async def kill(self, job: Job, sig: str = "INT", reason: str | None = None,
                   by: str | None = None) -> None:
        """向 job 的全部进程发信号；已结束的 job 无操作。``by`` 记录是谁要求终止的（先到先得）。"""
        if job.finished:
            return
        try:
            signum = _SIGNALS[sig.upper()]
        except KeyError:
            raise ToolError(f"不支持的信号：{sig}（可选 INT / TERM / KILL）")
        if by is not None and by not in KILLERS:
            raise ToolError(f"不支持的 by：{by}（可选 {' / '.join(KILLERS)}）")
        async with job._kill_lock:
            job.kill_reason = job.kill_reason or reason or f"kill:{sig.upper()}"
            job.killed_by = job.killed_by or by
            await self._signal(job, signum)

    def detach(self, job: Job) -> None:
        """标成 detached（幂等）：调用方不再等它，结束时不回写会话 cwd / 导出环境。已结束的无操作。"""
        if job.finished or job.detached:
            return
        job.detached = True
        self._mark_detached(job)

    async def send_input(self, job: Job, text: str, enter: bool = True) -> None:
        """向 job 的终端输入文本（按字面，不解释按键名），``enter`` 时再按一次回车。"""
        if job.finished:
            raise ToolError(f"job 已结束，无法输入：{job.id}")
        if text:
            await self.tmux.run("send-keys", "-t", job.pane_id, "-l", "--", text)
        if enter:
            await self.tmux.run("send-keys", "-t", job.pane_id, "Enter")

    async def reset(self, session: str | None = None) -> None:
        """kill 该 session 仍在跑的 job（SIGKILL）并销毁其 tmux 会话，cwd / env 复位。"""
        st = self.state(session)
        mine = [j for j in self.running if j.session == st.name]
        for job in mine:
            job.kill_reason = job.kill_reason or "restart"
            self._signal_processes(job, signal.SIGKILL)
        await self.tmux.ok("kill-session", "-t", f"={st.name}")
        for job in mine:
            await self.wait(job, KILL_GRACE)
        st.reset()

    def pop_notes(self, session: str | None = None) -> str | None:
        st = self.state(session)
        if not st.notes:
            return None
        notes, st.notes = st.notes, []
        return "\n".join(notes)

    def close(self) -> None:
        """服务关闭：SIGKILL 仍在跑的 job 并关掉 tmux server。"""
        for job in self.running:
            job.kill_reason = job.kill_reason or "shutdown"
            self._signal_processes(job, signal.SIGKILL)
        self.tmux.run_sync("kill-server")


class BashTool:
    """终端工具：job 契约（submit / wait / kill）+ 旧契约（execute / execute_stream）。"""

    def __init__(self):
        self._session: JobSession | None = None

    @property
    def session(self) -> JobSession:
        if self._session is None:
            self._session = JobSession()
        return self._session

    # ------------------------------------------------------------------ job 契约
    async def submit(self, command: str, wait: float = DEFAULT_WAIT, timeout: float | None = None,
                     session: str | None = None, origin: dict | None = None,
                     background: bool = False, env: dict[str, str] | None = None) -> Job:
        """提交命令并最多等 wait 秒（上限 MAX_WAIT）；``background`` 的任务一启动即 detached；
        ``env`` 只对这条命令生效。"""
        job = await self.session.start_job(
            command, timeout=timeout, session=session, origin=origin, background=background, env=env
        )
        await self.session.wait(job, min(max(wait, 0.0), MAX_WAIT))
        return job

    def get_job(self, job_id: str) -> Job:
        return self.session.get(job_id)

    async def wait(self, job_id: str, wait: float = DEFAULT_WAIT) -> Job:
        job = self.session.get(job_id)
        await self.session.wait(job, min(max(wait, 0.0), MAX_WAIT))
        return job

    async def kill(self, job_id: str, sig: str = "INT", by: str | None = None) -> Job:
        job = self.session.get(job_id)
        await self.session.kill(job, sig, by=by)
        # 给进程一点时间退出，让 kill 响应里尽量直接带 killed 终态
        await self.session.wait(job, 1.0)
        return job

    def detach(self, job_id: str) -> Job:
        job = self.session.get(job_id)
        self.session.detach(job)
        return job

    async def send_input(self, job_id: str, text: str, enter: bool = True,
                         settle: float = 0.3) -> Job:
        job = self.session.get(job_id)
        await self.session.send_input(job, text, enter)
        # 留一点时间让程序回显 / 处理输入，响应里的增量输出才有内容
        await self.session.wait(job, settle)
        return job

    def pop_notes(self, session: str | None = None) -> str | None:
        return self.session.pop_notes(session)

    # ------------------------------------------------------------------ 旧契约
    async def _start_legacy(self, command: str, timeout: float | None,
                            session: str | None = None, origin: dict | None = None,
                            env: dict[str, str] | None = None) -> tuple[Job, float]:
        effective = DEFAULT_TIMEOUT if timeout is None else min(timeout, MAX_TIMEOUT)
        job = await self.session.start_job(
            command, timeout=effective, session=session, origin=origin, env=env
        )
        return job, effective

    async def execute_job(self, command: str, timeout: float | None = None,
                          session: str | None = None, origin: dict | None = None,
                          env: dict[str, str] | None = None) -> tuple[Job, ToolResult]:
        """旧契约：阻塞至命令结束（默认 30s、最大 300s 超时），返回 (Job, ToolResult)。"""
        job, effective = await self._start_legacy(command, timeout, session, origin, env)
        await job.done.wait()
        output, _ = job.read(0)
        if job.kill_reason == "timeout":
            notice = f"[命令已超时 ({effective:g}s)，进程已终止，session 继续可用]"
            output = f"{notice}\n{output}".strip()
        return job, CLIResult(output=output, error="", system=self.pop_notes(session))

    async def execute(self, command: str, timeout: float | None = None) -> ToolResult:
        """旧契约：阻塞至命令结束（默认 30s、最大 300s 超时），返回 ToolResult。"""
        _, result = await self.execute_job(command, timeout)
        return result

    def close(self) -> None:
        """服务关闭：SIGKILL 仍在跑的 job 并关掉 tmux server。"""
        if self._session is not None:
            self._session.close()

    async def execute_stream(self, command: str, timeout: float | None = None,
                             session: str | None = None, origin: dict | None = None,
                             env: dict[str, str] | None = None):
        """旧契约 SSE：按行推送日志增量；事件 {"type": "stdout"|"stderr"|"done"}。"""
        job, effective = await self._start_legacy(command, timeout, session, origin, env)
        note = self.pop_notes(session)
        if note:
            yield {"type": "stderr", "chunk": note}
        cursor = 0
        pending = ""
        while True:
            finished = job.finished
            text, cursor = job.read(cursor)
            if text:
                pending += text
                *lines, pending = pending.split("\n")
                for line in lines:
                    yield {"type": "stdout", "chunk": line + "\n"}
            if finished:
                break
            await self.session.wait(job, 0.2)
        if pending:
            yield {"type": "stdout", "chunk": pending}
        if job.kill_reason == "timeout":
            yield {"type": "stderr", "chunk": f"[命令超时 ({effective:g}s)]"}
        yield {"type": "done"}

    async def restart(self, session: str | None = None) -> ToolResult:
        """重启终端会话：kill 该会话在跑的 job，cwd / env 恢复初始值。"""
        await self.session.reset(session)
        return ToolResult(system="终端会话已重启。")
