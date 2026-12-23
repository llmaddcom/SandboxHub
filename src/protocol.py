"""
协议上限（参数 P5a，SandboxHub#111）：经 ``GET /v2/capabilities`` 的 ``protocol`` 上报，后端读它，不抄。

两类来源：

- 容器 app（``images/ubuntu/app``）执行的上限：值随镜像发布，Hub 版本经 pin 绑定镜像版本，所以这里的
  声明对 Hub pin 的镜像成立。``tests/unit/test_protocol.py`` 逐项对比容器源码，漂移即失败。
- Hub 自己执行的上限：本模块是唯一出处，校验处从这里取值。

等待类（终端 wait、procs read、``/jobs`` 长轮询）超出会被截断，调用方直接发期望值即可；超出就拒绝的
（view 页长、context、workspace 文件、指纹批量、self 排除）调用方必须读上报值。inputs 的路径与段长超出时
只跳过该条目（回报在 ``skipped``），调用方可据上报值提前校验。
"""
from __future__ import annotations

SCHEMA_VERSION = 1

# ── 容器 app 执行（images/ubuntu/app，测试对比）──────────────────────────────
TERMINAL_WAIT_MAX_SECONDS = 120  # const(protocol): tools/bash.py MAX_WAIT，job 契约单次等待上限，超出截断
TERMINAL_TIMEOUT_MAX_SECONDS = 300  # const(protocol): tools/bash.py MAX_TIMEOUT，旧契约单条命令时长上限，超出截断
TERMINAL_KILL_GRACE_SECONDS = 5  # const(protocol): tools/bash.py KILL_GRACE，SIGINT 后等多久再 SIGKILL
TERMINAL_OUTPUT_HEAD_BYTES = 25 * 1024  # const(protocol): tools/bash.py HEAD_BYTES，响应体保留的输出头部
TERMINAL_OUTPUT_TAIL_BYTES = 25 * 1024  # const(protocol): tools/bash.py TAIL_BYTES，响应体保留的输出尾部
PROCS_READ_WAIT_MAX_SECONDS = 120  # const(protocol): tools/procs.py 复用 bash MAX_WAIT，超出截断
PROCS_READ_MAX_BYTES = 16 << 20  # const(protocol): tools/procs.py MAX_READ_BYTES，单次每路读取上限，超出截取
VIEW_DEFAULT_CHARS = 16000  # const(protocol): routers/file.py ViewRequest.max_chars 默认页长
VIEW_MIN_CHARS = 256  # const(protocol): routers/file.py ViewRequest.max_chars 下限，超出 422
VIEW_MAX_CHARS = 1_000_000  # const(protocol): routers/file.py ViewRequest.max_chars 上限，超出 422

# ── Hub 执行（唯一出处）──────────────────────────────────────────────────────
CONTEXT_MAX_FILES = 64  # const(protocol): 实例 context 视图文件数，超出 400 invalid_context
CONTEXT_MAX_FILE_BYTES = 1024 * 1024  # const(protocol): context 单文件字节数，超出 400 invalid_context
WORKSPACE_FILE_MAX_BYTES = 1024 * 1024  # const(protocol): /workspace 根平台文件单个字节数，超出 400
CHECKSUMS_MAX_PATHS = 128  # const(protocol): 指纹批量核对一次最多路径数，超出 422
SELF_EXCLUDE_MAX = 16  # const(protocol): self 挂载附带排除规则条数，超出 400 invalid_mount
INPUTS_PATH_MAX_CHARS = 1024  # const(protocol): inputs 条目相对路径字符数，超出则跳过该条目并在 skipped 上报
INPUTS_SEGMENT_MAX_BYTES = 255  # const(protocol): inputs 路径单段 UTF-8 字节数（文件系统 NAME_MAX），超出同上

# 代理读超时须盖住容器最长的一次请求再留回传余量，否则长命令被代理层掐成 502
PROXY_TIMEOUT_MARGIN_SECONDS = 10  # const(protocol): 响应回传余量


def longest_proxied_request_seconds() -> int:
    """经 Hub 代理的单次请求在容器里最长能挂多久（秒）。"""
    return max(TERMINAL_TIMEOUT_MAX_SECONDS, TERMINAL_WAIT_MAX_SECONDS, PROCS_READ_WAIT_MAX_SECONDS)


def check_proxy_timeout(read_timeout: float) -> None:
    """超时链不变量：``proxy.read_timeout`` 必须大于容器最长请求 + 余量；不满足抛 ValueError（拒绝启动）。"""
    floor = longest_proxied_request_seconds() + PROXY_TIMEOUT_MARGIN_SECONDS
    if read_timeout <= floor:
        raise ValueError(
            f"proxy.read_timeout={read_timeout:g} 必须大于 {floor}（容器最长请求 "
            f"{longest_proxied_request_seconds()} 秒 + 回传余量 {PROXY_TIMEOUT_MARGIN_SECONDS} 秒）"
        )


def report(*, jobs_wait_max: int, list_max_files: int) -> dict:
    """``capabilities.protocol``。``jobs_wait_max`` / ``list_max_files`` 是宿主自我保护（system.yaml 的
    ``work_area.jobs_wait_max``（0 = 不限）与 ``work_area.list_max_files``）。"""
    return {
        "schema_version": SCHEMA_VERSION,
        "terminal": {
            "wait_max_seconds": TERMINAL_WAIT_MAX_SECONDS,
            "timeout_max_seconds": TERMINAL_TIMEOUT_MAX_SECONDS,
            "kill_grace_seconds": TERMINAL_KILL_GRACE_SECONDS,
            "output_head_bytes": TERMINAL_OUTPUT_HEAD_BYTES,
            "output_tail_bytes": TERMINAL_OUTPUT_TAIL_BYTES,
        },
        "procs": {
            "read_wait_max_seconds": PROCS_READ_WAIT_MAX_SECONDS,
            "read_max_bytes": PROCS_READ_MAX_BYTES,
        },
        "jobs_feed": {"wait_max_seconds": jobs_wait_max},
        "view": {
            "default_chars": VIEW_DEFAULT_CHARS,
            "min_chars": VIEW_MIN_CHARS,
            "max_chars": VIEW_MAX_CHARS,
        },
        "context": {"max_files": CONTEXT_MAX_FILES, "max_file_bytes": CONTEXT_MAX_FILE_BYTES},
        "workspace_files": {"max_file_bytes": WORKSPACE_FILE_MAX_BYTES},
        "files": {
            "list_max": list_max_files,
            "checksums_max_paths": CHECKSUMS_MAX_PATHS,
            "self_exclude_max": SELF_EXCLUDE_MAX,
        },
        "inputs": {
            "path_max_chars": INPUTS_PATH_MAX_CHARS,
            "segment_max_bytes": INPUTS_SEGMENT_MAX_BYTES,
        },
    }
