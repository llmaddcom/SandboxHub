# 容器 app 对编排层的最小要求

容器 app（`images/ubuntu/app`，镜像内模块名 `computer_use_demo`）是「电脑代理」：一个跑在容器里的 HTTP 服务，把终端、文件、长驻进程等能力交给调用方。它不认识谁在编排它。本文列出任何编排（本仓 `src/`、OpenSandbox、K8s、用户设备）要让它正常工作必须提供的东西，以及它对外给出的接口。

本文只写当前代码的真实形态，每条附代码出处；尚未实现的内容标「规划」并链接 issue。定位与欠账表见 [README](../../README_CN.md#定位)。

## 1. 启动与进程

| 项 | 现状 | 出处 |
| --- | --- | --- |
| 启动命令 | code 镜像 `cr-computerd -m computer_use_demo`（`cr-computerd` 是 Python 解释器的软链接，换名字是为了不被沙盒里的 `pkill python`、`pkill -f uvicorn` 连带停掉，#91）；桌面镜像 `python -m uvicorn computer_use_demo.main:app --host 0.0.0.0 --port 8000`。两者都监听 `0.0.0.0:8000` | `images/code/entrypoint.sh`、`images/ubuntu/app/__main__.py`、`images/ubuntu/scripts/entrypoint.sh` |
| PID 1 | `dumb-init` 包住入口脚本，回收僵尸进程 | 两个 Dockerfile 的 `ENTRYPOINT` |
| 工作目录 | 入口依赖镜像的 `WORKDIR`（code 镜像 `/app`，桌面镜像 `/root`）找到 `computer_use_demo` 包，编排不能改容器工作目录；终端的初始目录另由 `SANDBOX_CWD` 决定 | `images/code/Dockerfile`、`images/ubuntu/Dockerfile`、`src/manager/container_manager.py`（`_run_wa_container_sync` 的注释） |
| 用户 | root。两个镜像都没有 `USER` 指令；桌面镜像的启动脚本还会调用 `sudo` | 两个 Dockerfile、`images/ubuntu/scripts/entrypoint.sh`、`xvnc_startup.sh` |
| 依赖的系统程序 | `tmux`、`script`（bsdutils）、`/bin/bash`。app 启动 tmux server 后自己设 `remain-on-exit`、`exit-empty` 等选项，不依赖镜像里的 `/etc/tmux.conf` | `images/ubuntu/app/tools/bash.py`、两个 Dockerfile |
| 进程可见性 | 读 `/proc/<pid>/environ` 按标记找任务与长驻进程的后代，读 `/proc/self/mountinfo` 判断挂载点；要求 app 与它启动的进程在同一 PID 命名空间，且有权读这些进程的环境 | `images/ubuntu/app/tools/bash.py`（`scan_marked`）、`images/ubuntu/app/tools/procs.py` |
| profile | `SANDBOX_PROFILE=code` 只注册终端、文件、系统、进程、长驻进程路由；`desktop` 追加屏幕、鼠标、键盘、浏览器。由镜像写死（code 镜像 `code`，桌面镜像 `desktop`），编排不需要注入 | `images/ubuntu/app/main.py`、两个 Dockerfile |

本仓编排层创建实例时的做法（不是 app 的要求，供对照）：非特权、`no-new-privileges`、去掉 `NET_RAW` 与 `MKNOD`，不给 FUSE 设备和存储凭据；桌面镜像另加 `seccomp=unconfined`。出处：`src/manager/container_manager.py`（`_run_wa_container_sync`、`_V2_CAP_DROP`）。

## 2. 端口

| 端口 | 服务 | 镜像 | 鉴权 | 出处 |
| --- | --- | --- | --- | --- |
| 8000 | 容器 app 的 HTTP 接口（本文的主体） | code、桌面 | 每实例 token（§4） | 入口脚本；编排侧常量 `SANDBOX_API_PORT`（`src/config.py`） |
| 8001 | FastMCP（SSE） | 桌面 | 无 | `images/ubuntu/app/mcp_server.py`、`images/ubuntu/scripts/entrypoint.sh` |
| 6080 / 5900 | noVNC / VNC | 桌面 | 无 | `images/ubuntu/scripts/` |
| 9222 | Chrome CDP（容器内） | 桌面 | 无 | `images/ubuntu/scripts/entrypoint.sh` |

编排只需要能从自己到达容器的 8000。8001、6080、5900、9222 不受每实例 token 保护，能否到达只取决于编排的网络隔离。

健康判定：本仓编排层请求 `GET /api/system/health`，返回 200 算活着，连上了但超时没回也算（`src/manager/container_manager.py` 的 `is_healthy`）；版本对账读 `GET /api/system/health` 的 `app_version`（`src/manager/reconciler.py`），该值来自 `images/ubuntu/app/VERSION`。

## 3. 环境变量

app 进程读取的全部环境变量如下（`grep -rnE "getenv|environ" images/ubuntu/app` 的全集，加入口脚本读的一项）。全部可以不设，列出的缺省行为即不设时的行为。

### 3.1 控制面

| 名字 | 含义 | 缺省行为 | 出处 |
| --- | --- | --- | --- |
| `SANDBOX_API_TOKEN` | 每实例 token，校验调用方（§4） | 不设或为空：不校验，任何能到达 8000 的调用方都可用 | `images/ubuntu/app/main.py` |
| `SANDBOX_PROFILE` | 注册哪些路由（§1） | `desktop` | `images/ubuntu/app/main.py`、`routers/system.py` |

### 3.2 目录与只读提示

| 名字 | 含义 | 缺省行为 | 出处 |
| --- | --- | --- | --- |
| `SANDBOX_CWD` | 终端会话的初始目录、长驻进程缺省 `cwd`；也用在「只读位置」报错里提示把文件复制到哪里再改 | 不设或目录不存在：退回 app 进程的当前目录；报错提示改为「复制到可写目录」 | `tools/bash.py`（`JobSession`）、`tools/procs.py`（`_default_cwd`）、`tools/base.py` |
| `SANDBOX_WORKSPACE` | `GET /api/system/env` 报告的工作区路径与其可写性 | `/workspace` | `routers/system.py` |
| `SANDBOX_READONLY_ROOTS` | 冒号分隔的绝对路径清单。写入遇到 `EROFS` 时，报错里列出这些只读位置。只影响报错文案，不做拦截；只读要靠编排的只读挂载实现 | 空：报错里不列位置 | `tools/base.py`（`filesystem_error_detail`） |
| `SANDBOX_HIDDEN_ROOTS` | 冒号分隔的绝对路径清单。文件写入类接口（write、create、replace、insert、upload）的目标落在其下时直接拒绝并说明原因；终端命令不受它约束 | 空：不拒绝 | `tools/base.py`（`hidden_root_error`）、`tools/edit.py`、`routers/file.py` |

两个清单里不以 `/` 开头的项被忽略（`tools/base.py` 的 `_env_roots`）。

### 3.3 任务上限

| 名字 | 含义 | 缺省行为 | 出处 |
| --- | --- | --- | --- |
| `SANDBOX_JOB_MAX_LIFETIME` | 单个终端任务最长存活秒数，到期按 `kill_reason=max_lifetime` 终止；0 = 不限 | 0（不限） | `tools/bash.py` |
| `SANDBOX_JOB_MAX_LIVE` | 整个 tmux server 的活跃窗口上限；0 = 不限 | 64 | `tools/bash.py` |
| `SANDBOX_JOB_LEDGER_RETENTION` | 已结束任务在来源台账（activity 回报）里保留的秒数；0 = 不清理 | 86400 | `tools/bash.py` |
| `SANDBOX_JOB_LOG_RETENTION` | 已结束任务的日志与状态文件保留秒数；0 = 不清理 | 0（不清理） | `tools/bash.py` |
| `SANDBOX_FILE_UPLOAD_MAX_BYTES` | `POST /api/file/upload` 单文件字节上限；0 = 不限 | 0（不限） | `routers/file.py` |

本仓编排层按平台下发的电脑策略注入前四项（`src/computer_policy.py` 的 `_JOB_ENV`），第五项取自 `config/system.yaml`（`src/manager/container_manager.py` 的 `_build_container_env`）。

### 3.4 运行时目录（测试与隔离用，生产不设）

| 名字 | 含义 | 缺省 | 出处 |
| --- | --- | --- | --- |
| `CR_JOB_DIR` | 终端任务的日志、状态、来源文件目录 | `/tmp/cr-jobs` | `tools/bash.py` |
| `CR_PROC_DIR` | 长驻进程的日志目录 | `/tmp/cr-procs` | `tools/procs.py` |
| `CR_TMUX_SOCKET` | tmux socket 路径 | 默认 socket（容器内 `tmux ls` 直接可见） | `tools/bash.py` |
| `TMPDIR` | 上传的临时落盘位置 | `/tmp` | `routers/file.py` |

### 3.5 桌面 profile 追加

| 名字 | 含义 | 缺省行为 | 出处 |
| --- | --- | --- | --- |
| `WIDTH`、`HEIGHT` | 屏幕尺寸 | 镜像写为 1024×768；读不到时 app 启动失败（断言） | `tools/computer.py`、`images/ubuntu/Dockerfile` |
| `DISPLAY_NUM` | X 显示编号 | 镜像写为 1；不设时不加 `DISPLAY=` 前缀 | `tools/computer.py`、`images/ubuntu/Dockerfile` |
| `SANDBOX_KEEP_DNS` | 入口脚本读：非空时不把 `/etc/resolv.conf` 覆写成 8.8.8.8 / 1.1.1.1 | 覆写 | `images/ubuntu/scripts/entrypoint.sh` |

### 3.6 app 不读、但本仓编排层会注入的

下面这些进了容器环境，app 自己不读，它们经终端会话传给租户进程：

- `SANDBOX_LAYOUT`、`CR_SKILLS_DIR`、`CR_TOOLS_DIR`：布局信息，`src/manager/layouts.py` 的 `Layout.env()`。属于 createrole 的产品知识，迁走见 [#126](https://github.com/llmaddcom/SandboxHub/issues/126)（已关闭，暂不做）。
- `TERM=dumb`、`NO_COLOR`、`PAGER=cat`、`GIT_PAGER`、`GH_PAGER`、`DEBIAN_FRONTEND`，桌面镜像另有代理变量：`src/manager/container_manager.py` 的 `_build_container_env`。
- acquire 请求里的 `env`：同上，最后合并。

### 3.7 环境如何传给租户进程

- 终端任务继承 app 的环境，去掉 `SANDBOX_API_TOKEN` 和 shell、tmux 自行维护的几项（`tools/bash.py` 的 `_CONTROL_ENV`、`_ENV_SKIP`）。每个任务另带标记 `CR_SANDBOX_JOB_ID=<job_id>`。
- 长驻进程不继承：只有请求里的 `env`，加上 `inherit_env` 点名继承的变量，再加标记 `CR_SANDBOX_PROC_ID=<proc_id>`（`tools/procs.py`）。
- 随单条命令注入的环境变量（`execute` 的 `env`）只经内存目录 `/dev/shm/cr-job-env` 交给包装脚本，不落盘（`tools/bash.py` 的 `JOB_ENV_DIR`）。

## 4. 鉴权：每实例 token

- 传入：编排在创建容器时把 token 放进环境变量 `SANDBOX_API_TOKEN`。
- 校验：除 `GET /api/system/health` 外，8000 上每个请求都要带头 `X-Sandbox-Token`，值与环境变量常量时间比较；不符返回 401（`images/ubuntu/app/main.py` 的 `_sandbox_token`）。
- 不设即不校验。
- token 不进租户进程（§3.7）。
- 本仓编排层的做法：每个实例一个 token，代理转发时删掉调用方带来的 `X-Sandbox-Token` 再注入真值（`src/proxy/forwarder.py` 的 `_SKIP_REQ_HEADERS`、`forward`）；活性探测同样带这个头（`src/manager/wa_instances.py` 的 `_probe_terminal`）。

## 5. 任务来源头

- 头名：`X-Sandbox-Job-Origin`。
- 值：JSON 对象 `{"session_id": "<字符串>", "turn_id": "<字符串>"}`。
- 生效的接口：`POST /api/terminal/execute` 与 `POST /api/terminal/execute/stream`（`images/ubuntu/app/routers/terminal.py`）。其他接口忽略它。
- 用途：app 把来源和开始时间写进 `<job_id>.origin`（`tools/bash.py` 的 `_write_origin`），`GET /api/terminal/activity` 回报任务清单时带出，编排据此知道后台任务是哪次会话、哪个回合启动的。
- 缺失、不是 JSON 对象、或两个字段不都是字符串：该任务来源记为未知，命令照常执行（`routers/terminal.py` 的 `_origin`）。
- app 把它当受信头，不校验来源。编排必须丢掉调用方自带的同名头再注入自己的值。本仓的做法：`src/proxy/forwarder.py` 的 `_SKIP_REQ_HEADERS` 过滤，`src/manager/wa_instances.py` 的 `origin_header` 生成，`src/routers/v2.py` 的 `proxy` 只在上述两个启动路径注入（`src/manager/wa_jobs.py` 的 `TERMINAL_START_PATHS`）。
- 字段名 `session_id`、`turn_id` 是 createrole 的业务身份。改成不透明归属键见 [#127](https://github.com/llmaddcom/SandboxHub/issues/127)（已关闭，暂不做）。

## 6. 卷与目录

app 自己必须有的只有下面三处；其余目录布局（`/workspace`、`/mnt/drive`、`/opt/cr`、`/self`）是编排的决定，app 只经 §3.2 的环境变量间接知道。

| 路径 | 要求 | 用途 | 出处 |
| --- | --- | --- | --- |
| `/tmp`（或 `CR_JOB_DIR`、`CR_PROC_DIR`、`TMPDIR` 指向的位置） | 可写 | 任务日志与状态（`/tmp/cr-jobs`）、长驻进程日志（`/tmp/cr-procs`）、上传临时文件、tmux socket | `tools/bash.py`、`tools/procs.py`、`routers/file.py` |
| `/dev/shm` | 可写的内存文件系统 | 随命令注入的环境变量（`/dev/shm/cr-job-env`，目录权限 0700） | `tools/bash.py` |
| `/proc` | 可读 | 活性判定、挂载点判定 | `tools/bash.py`、`tools/procs.py` |

`/tmp` 的持久性决定行为：`/tmp` 在容器临时层时，容器一销毁任务日志与来源台账就没了；编排把 `/tmp` 绑到持久目录时它们留得下来。本仓编排层在请求带 `tmp` 规则时这样绑，并在新实例启动前清掉上一个实例留下的运行时文件（任务日志、套接字、锁），见 `src/manager/wa_instances.py`（`tmp_binds`、`_clear_tmp`）。

工作目录：`SANDBOX_CWD` 指向的目录应当存在且可写，否则终端落在 app 的进程目录。

本仓编排层实际挂载的目录见 README 的「Directory layouts」一节与 `src/manager/layouts.py`。

## 7. 对外接口

全部在 8000 端口。请求与响应字段以运行中容器的 `/docs`（OpenAPI）为准；协议上限（等待、超时、输出截断、view 页长）由 `src/protocol.py` 声明并经 `GET /v2/capabilities` 的 `protocol` 上报，`tests/unit/test_protocol.py` 逐项对比 app 源码。

### 7.1 两个 profile 都有

根（`images/ubuntu/app/main.py`）：

- `GET /` — 服务信息、app 版本、当前 profile 的接口前缀

终端（`routers/terminal.py`）：

- `POST /api/terminal/execute` — 提交命令为任务；到 `wait` 仍未结束就返回当前状态，任务继续在后台跑
- `POST /api/terminal/wait` — 从游标续读输出，长轮询
- `POST /api/terminal/kill` — 终止任务
- `POST /api/terminal/detach` — 把任务标成后台任务
- `POST /api/terminal/input` — 向任务的终端写输入
- `POST /api/terminal/execute/stream` — SSE 流式执行
- `POST /api/terminal/restart` — 重启终端会话
- `GET /api/terminal/activity` — 活性计数与任务来源清单，编排做闲置回收前查询

长驻进程（`routers/procs.py`）：

- `POST /api/procs` — 启动
- `GET /api/procs` — 列出
- `GET /api/procs/{proc_id}` — 查询
- `POST /api/procs/{proc_id}/stdin` — 写入或关闭 stdin
- `POST /api/procs/{proc_id}/read` — 按字节游标读 stdout、stderr，长轮询
- `POST /api/procs/{proc_id}/signal` — 向进程组发信号
- `DELETE /api/procs/{proc_id}` — 回收

文件（`routers/file.py`，匹配逻辑在 `tools/matcher.py`）：

- `POST /api/file/view` — 分页查看文件或目录
- `POST /api/file/write` — 创建或覆盖
- `POST /api/file/create` — 创建新文件
- `POST /api/file/replace` — 字符串替换，多级容错匹配
- `POST /api/file/insert` — 在指定行插入
- `POST /api/file/upload` — 上传
- `GET /api/file/download` — 下载

系统（`routers/system.py`）：

- `GET /api/system/health` — 健康与 `app_version`；免 token
- `GET /api/system/env` — profile、语言与工具版本、工作区可写性
- `GET /api/system/info` — 系统信息
- `POST /api/system/wait` — 等待并截图（需要桌面）
- `GET /api/system/clipboard`、`POST /api/system/clipboard` — 剪贴板（需要桌面）

进程与窗口（`routers/process.py`）：

- `GET /api/process/list` — 列出进程
- `POST /api/process/kill` — 终止进程
- `GET /api/window/list`、`POST /api/window/focus`、`POST /api/window/close` — 窗口管理。路由在两个 profile 都注册，但依赖桌面工具，code profile 下不可用

### 7.2 仅 desktop profile

- 屏幕（`routers/screen.py`）：`GET /api/screen/screenshot`、`GET /api/screen/cursor_position`、`GET /api/screen/info`、`POST /api/screen/zoom`
- 鼠标（`routers/mouse.py`）：`POST /api/mouse/click`、`/move`、`/drag`、`/scroll`、`/down`、`/up`
- 键盘（`routers/keyboard.py`）：`POST /api/keyboard/key`、`/type`、`/hold_key`
- 浏览器（`routers/browser.py`）：`POST /api/browser/open_url`、`POST /api/browser/close`、`GET /api/browser/active_window`
- CDP（`routers/browser_cdp.py`）：`POST /api/browser/cdp/navigate`、`/get_text`、`/click_selector`、`/fill_input`、`/evaluate`、`/scroll`、`/hover`、`/wait_for_selector`，`GET /api/browser/cdp/url`、`/html`

## 8. 换一个编排要做什么

1. 用本仓的镜像（或自建镜像：装 `tmux`、`bsdutils`、`bash` 与 `images/ubuntu/app/requirements-*.txt`，），按 §1 的命令启动，不改容器工作目录。
2. 为每个实例生成一个随机 token，放进 `SANDBOX_API_TOKEN`；所有到 8000 的请求带 `X-Sandbox-Token`。token 只留在编排一侧，不交给租户。
3. 挂好工作目录并把路径放进 `SANDBOX_CWD`、`SANDBOX_WORKSPACE`；保证 `/tmp` 与 `/dev/shm` 可写。需要任务日志跨实例保留时把 `/tmp` 绑到持久目录，新实例启动前清掉上一个实例留下的套接字与锁。
4. 只读位置用只读挂载实现，再把路径列进 `SANDBOX_READONLY_ROOTS` 让报错说得清；不允许经文件接口写入的保留目录列进 `SANDBOX_HIDDEN_ROOTS`。
5. 按需设 §3.3 的任务上限。不设时任务不限寿命、活跃窗口上限 64、台账保留一天、日志不清理、上传不限大小。
6. 把调用方的请求转发到容器的 8000：删掉调用方自带的 `X-Sandbox-Token` 与 `X-Sandbox-Job-Origin`；需要任务来源时，在两个终端启动接口上注入自己的 `X-Sandbox-Job-Origin`。转发的读超时要大于容器最长的一次请求（见 `src/protocol.py` 的 `check_proxy_timeout`）。
7. 回收实例前查 `GET /api/terminal/activity`：`running_jobs`、`live_panes`、`marked_processes` 全为 0 才算闲置；接口返回 503 表示活性未知，不应当作闲置。
8. 用 `GET /api/system/health` 的 `app_version` 核对镜像版本。
9. 隔离由编排负责：app 以 root 运行、不做沙盒，8001、6080、5900、9222 没有鉴权。非特权、能力裁剪、网络策略、资源上限都在编排一侧做，本仓的取值见 §1 末尾。

不需要提供的：对象存储凭据、FUSE 设备、业务身份。app 不读它们。
