# SandboxHub

SandboxHub 在一个仓库里有两层：**容器 app** 是给 LLM/VLM Agent 用的「电脑代理」（任务式终端、stdio 长驻进程、分页 view、容错 replace、活性查询）；**编排层**把它跑在隔离的 Docker 容器里。容器 app 是要带得走的部分，目标是能跑在任意编排上。本仓的编排层是它的参考编排，目前仍带 createrole 的产品知识（见[定位](#定位)）。镜像设计参考 [Anthropic Claude Computer Use 演示](https://github.com/anthropics/claude-quickstarts/tree/main/computer-use-demo)。

> English documentation: [README.md](./README.md)

---

## 概述

| 层 | 路径 | 职责 |
|------|------|------|
| **容器 app**（电脑代理） | `images/ubuntu/app/` | 容器内的 HTTP 服务：任务式终端、长驻进程（`/api/procs`）、分页 view、多级容错 replace（`tools/matcher.py`）、活性查询（`/api/terminal/activity`）；desktop profile 另有屏幕、鼠标、键盘、浏览器 |
| **编排层** | `src/` | 生命周期、卷、网络、配额：acquire/release、HTTP 代理、对账、工作区 |

容器 app 随两个镜像发布：

| 镜像 | 路径 | 内容 |
|------|------|------|
| **Ubuntu 镜像** | `images/ubuntu/` | Ubuntu 22.04 沙盒 — 虚拟桌面、FastAPI 工具接口、MCP 服务 |
| **Code 镜像** | `images/code/` | 无 GUI 轻量沙盒 — Python + Node 工具链、开发/办公库、playwright headless chromium，仅终端/文件/系统/进程接口，秒级冷启动 |

```
LLM Agent
    │  POST /v1/sandboxes/acquire
    ▼
SandboxHub :8088  ─── 预热池 ──→  Ubuntu 容器
    │                                   ├─ FastAPI  :8000  (40+ REST 工具)
    │  代理 /v1/sandboxes/{id}/proxy/   ├─ FastMCP  :8001  (30+ MCP 工具)
    ▼                                   ├─ noVNC    :6080  (网页桌面)
  响应                                  └─ VNC      :5900
```

### 定位

- **容器 app 是差异化能力。** 它不认识谁在编排它，目标是能跑在任意编排上：本仓的 `src/`、OpenSandbox、Kubernetes、用户自己的设备。它对编排层的要求（环境变量、每实例 token、任务来源头、端口、卷）和对外接口清单见 [images/ubuntu/CONTRACT.md](images/ubuntu/CONTRACT.md)。
- **编排层只该管生命周期、卷、网络、配额**，不该认识产品的目录布局和业务身份。现状是它仍然认识，这是已知欠账，按下表逐项迁走：

| 仍留在本仓的产品知识 | 去向 |
| --- | --- |
| 编排层写死角色挂载位置 | [#124](https://github.com/llmaddcom/SandboxHub/issues/124)（进行中：acquire 挂载项带 `target`，capabilities 报 `mount_targets`） |
| 其余布局：`/mnt/drive`、`/opt/cr`、工作区只读文件名、`CR_*` env | [#126](https://github.com/llmaddcom/SandboxHub/issues/126)（规划） |
| 业务身份：`user_id` / `role_id` / `session_id` / `turn_id`、按角色与按用户的配额、任务来源头的字段 | [#127](https://github.com/llmaddcom/SandboxHub/issues/127)（规划） |
| 直连平台存储（编排层持有 `MINIO_*` 凭据） | [#128](https://github.com/llmaddcom/SandboxHub/issues/128)（规划，依赖 [#39](https://github.com/llmaddcom/SandboxHub/issues/39)） |
| 镜像里的产品件 | [#46](https://github.com/llmaddcom/SandboxHub/issues/46)（已关闭）、[#65](https://github.com/llmaddcom/SandboxHub/issues/65) |
| 迁移遗留：`/v1/sandboxes/*`、`/v2/admin/files-cutover`、`/v2/admin/drain` | [#129](https://github.com/llmaddcom/SandboxHub/issues/129)（规划） |

定稿记录在 [#118](https://github.com/llmaddcom/SandboxHub/issues/118)。后端侧对应 [llmaddcom/createrole_com_api#1322](https://github.com/llmaddcom/createrole_com_api/issues/1322) 与其 ADR 0055（电脑后端契约）。

### 与 Claude Computer Use 的关系

Ubuntu 沙盒镜像直接参考了 Anthropic 的 [computer-use-demo](https://github.com/anthropics/claude-quickstarts/tree/main/computer-use-demo)。延续的核心设计模式：

- **终端 = tmux job** — 每条命令是一个 tmux 窗口，经 `script(1)` 在真实 PTY 里跑：交互式程序可用，人也能 `tmux attach` 旁观（`images/ubuntu/app/tools/bash.py`）
- **`ToolResult` / `CLIResult` 抽象** — 结构化工具输出，便于 LLM 消费
- **虚拟桌面栈** — TigerVNC + openbox + noVNC，支持 VLM 截图点击工作流
- **lifespan 工具注入** — 启动时将 `BashTool`、`ComputerTool`、`EditTool` 单例注入各 FastAPI 路由

SandboxHub 在此基础上新增：
- **预热池（Warm Pool）** — 预先创建容器，消除冷启动，acquire 延迟 <100ms
- **注册表（Registry）** — 按 `(user_id, role_id)` 跟踪已分配容器，支持复用
- **HTTP 代理层** — 统一入口，将所有工具调用路由到对应容器
- **对账器（Reconciler）** — 自愈式生命周期管理：acquire 复用前体检（死沙盒驱逐并透明重建）、宿主/服务重启后的启动恢复（清理已停止容器、遗留 warm 容器复位后收养回池）、周期对账（销毁不在册的孤儿容器、闲置沙盒自动回收；列不出容器时整轮跳过，不动在册沙盒）
- **job 化终端** — `execute(wait)` / `wait(cursor)` / `kill`：命令作为 job 在持久会话里跑（cwd / 导出环境跨调用保留），调用方分段长轮询取结果，无默认超时、无上限（issue #30）；全量输出落 `/tmp/cr-jobs/<job_id>.log`
- **SSE 流式输出** — `POST /api/terminal/execute/stream` 实时推送 stdout（扩展原始轮询模型）
- **多架构 Dockerfile** — 同时支持 amd64（Google Chrome）和 arm64（Chromium）

v2 工作区分配时，不同角色目录并发准备，所有分配共用最多四个挂载操作；同一目录的并发请求共享挂载。分配挂载失败或被取消时，该次已取得的挂载引用会回滚。

工作区文件可以放在 `work/` 下的任意普通子目录中。实例不再预建输出目录，工作区清单按相对路径列举文件。文件列表、内容读取和校验接口的 `root` 默认是 `work`，也可传 `tmp`。导入仅写入 `work`。云盘仍通过独立的只读视图提供。

### v1 文件中心原件

`POST /v1/sandboxes/acquire` 可选携带 `inputs: [{path, bucket, key, sha256, size}]`。对象键必须属于 `file-center/{user_id}/`。Hub 验证内容后缓存到 `WORK_AREA_ROOT/inputs-cache`，为用户/角色建立硬链接视图，以 Docker 只读 bind 挂到 `/inputs`；工作盘 `/workspace` 继续可写。返回 `inputs_ready: true` 才表示原件可用。`/inputs/INDEX.json` 提供路径、大小和摘要，不含存储凭据；该名字为保留路径。

每次携带清单会同步该角色的可见文件，空数组撤销旧清单；省略字段兼容旧客户端。首次缓存大文件需要下载和校验时间，须为 `WORK_AREA_ROOT` 准备足够磁盘空间。含原件的容器为租户专属，不进入预热池。旧容器若需要新增挂载，存在运行中任务或无法确认空闲时返回 409 `inputs_mount_pending`，结束任务后重试。无需更新容器 app 镜像。

对账器每分钟清理不再被容器挂载的旧视图，再按缓存上限淘汰无硬链接引用的 blob；保留一分钟的目录准备宽限。容器清单读取失败时跳过清理，活跃挂载和刚准备的视图会保留。

---

## 快速开始

### 1. 构建沙盒镜像

推荐用构建脚本（同时打 `latest` 与版本标签，版本取自 `images/ubuntu/app/VERSION`）：

```bash
scripts/build-images.sh          # 构建 code + ubuntu
scripts/build-images.sh code     # 只构建 code
```

也可手动构建：

```bash
# 完整桌面镜像（GUI + 浏览器 + 技能）
docker build -t sandbox-ubuntu:latest images/ubuntu/

# 轻量无 GUI 的 code 镜像（Python + Node + 开发/办公库）
# 构建上下文为 images/（复用 ubuntu/app 代码），故必须 -f 指定 Dockerfile 并以 images 为上下文：
docker build -f images/code/Dockerfile -t sandbox-code:latest images
```

> **镜像版本对账（防部署漂移）：** 改动 `images/` 下的 app 代码时请同步更新 `images/ubuntu/app/VERSION` 并重建镜像。
> 容器经 `GET /api/system/health` 上报自身 `app_version`，SandboxHub 的 reconciler 周期比对该版本与仓库
> `images/ubuntu/app/VERSION`，不一致时输出 `镜像版本漂移` 告警——「代码已合、镜像未重建」不再静默（issue #6）。

> **国内网络说明：** 两个 Dockerfile 均已配置国内镜像 —— APT/pip 用 TUNA、Node/npm 用 npmmirror，APT/pip/npm 安装无需代理。
> **code** 镜像可在墙内全程无代理构建；**ubuntu** 镜像还需从境外拉取以下资源（建议代理）：
> - Google Chrome / Chromium（arm64）
> - noVNC、websockify（GitHub）
> - pyenv（GitHub）

> **Code 镜像工具链：** Python 3.11 + Node 20（yarn/pnpm）、`git`/`ripgrep`/`fd`/`jq`/`vim`、build-essential，以及日常 Python 库（pandas、openpyxl、python-docx/pptx、reportlab、pypdf、matplotlib、markitdown…）、带简体中文和英文语言包的 `tesseract-ocr`（`tesseract 图.png - -l chi_sim+eng`），以及 headless LibreOffice calc + writer + impress（`-nogui` 包）：`soffice --headless --convert-to xlsx` 重算 openpyxl 写的公式（镜像把打开表格时重算设为总是，缓存过期的结果也会重算），`--convert-to pdf` 可把 xlsx/xls/docx/doc/pptx/ppt 转成 PDF。Agent 可在运行时通过 `GET /api/system/env` 自检环境。

> **执行引擎运行时（code 镜像）：** 平台托管的执行引擎单独装在 `/opt/cr-engines`，与系统 Node 20 分开：一套 Node 24 LTS（`/opt/cr-engines/node`）+ 固定版本的 `@earendil-works/pi-coding-agent`（命令 `pi`）与 `@deepseek-ai/dsh`（命令 `dsh`）。`/opt/cr-engines/bin/pi`、`/opt/cr-engines/bin/dsh` 是包装脚本，不管 `PATH` 怎样都用这套 Node 执行；两者不在 `PATH` 里，由平台经 `/api/procs` 启动。构建参数：`ENGINE_NODE_VERSION`（默认 24.22.1）、`PI_VERSION`（1.4.0）、`DSH_VERSION`（0.2.1-rc.3，须写精确版本，npm `latest` 还是 rc.2）、`NPM_REGISTRY`（npmmirror）、`ENGINE_ALLOW_SCRIPTS`（npm 11 默认不跑依赖的安装脚本，node-pty / koffi 需要放行）。`pi --version` / `dsh --version` 与参数不一致、node-pty 不可用、DSH 的 ACP `initialize` 或 pi 的 RPC `get_state` 走不通一个来回，构建都会失败。镜像带标签 `sandboxhub.procs="1"` 与 `sandboxhub.engines='{"pi":"…","dsh":"…"}'`（ubuntu 镜像只带 `sandboxhub.procs`）；引擎运行时约占 1.3 GB。

#### 使用代理构建

若本机已运行 v2ray/clash 等代理（HTTP 代理监听 `127.0.0.1:8118`），使用 `--network host` 让构建容器直接访问宿主机代理：

```bash
# 代理配置（按实际调整）
PROXY_HOST="127.0.0.1"
HTTP_PORT="8118"
HTTP_PROXY_URL="http://${PROXY_HOST}:${HTTP_PORT}"

docker build --network host \
  --build-arg HTTP_PROXY=${HTTP_PROXY_URL} \
  --build-arg HTTPS_PROXY=${HTTP_PROXY_URL} \
  --build-arg http_proxy=${HTTP_PROXY_URL} \
  --build-arg https_proxy=${HTTP_PROXY_URL} \
  -t sandbox-ubuntu:latest images/ubuntu/
```

> `--network host` 使构建阶段的 `RUN` 命令与宿主机共享网络栈，从而能访问 `127.0.0.1` 上监听的本地代理。

### 2. 安装并配置 SandboxHub

```bash
pip install -e .

cp .env.example .env   # 只填连接 / 密钥 / 本机项
```

配置分两个家（issue #28，对齐 createrole#400）：

- `.env`（不进 git）：本机、网络、MinIO 连接、API Key——新部署只需填这一份。
- `config/system.yaml`（进 git，改动走 PR）：镜像名、预热池、对账回收、代理超时、rclone 挂载策略。
  取值 文件 > 代码默认；缺键 / 坏值仅该项回退并告警；**没有 env 覆盖口**，同名旧 ENV 启动期告警并忽略。

```env
SANDBOX_HUB_PORT=8088
MINIO_ENDPOINT=172.17.0.1:9000
MINIO_ACCESS_KEY=...
MINIO_SECRET_KEY=...
```

### 3. 启动 SandboxHub

```bash
python main.py
```

或直接用 uvicorn：

```bash
uvicorn src.main:app --host 0.0.0.0 --port 8088 --reload
```

### 4. 健康检查

```bash
curl http://localhost:8088/v1/health
# {"ok": true, "warm_pool": {"ubuntu": {"available": 3, "allocated": 0}}}
```

---

## 接口

### 申请沙盒

```bash
curl -X POST http://localhost:8088/v1/sandboxes/acquire \
  -H "Content-Type: application/json" \
  -d '{"user_id": "u1", "role_id": "r1", "sandbox_type": "ubuntu"}'
# → {"sandbox_id": "sb_abc123", "status": "ready"}
```

从预热池返回，耗时 <100ms。若相同 `(user_id, role_id)` 已有容器分配，则直接复用。

#### 携带网络策略（SandboxHub#42 / createrole#449）

```bash
curl -X POST http://localhost:8088/v1/sandboxes/acquire \
  -H "Content-Type: application/json" \
  -d '{"user_id": "u1", "role_id": "r1", "sandbox_type": "code",
       "policy": {"network": {"default": "deny"}}}'
# → {"sandbox_id": "sb_abc123", "status": "ready",
#    "effective_policy": {"schema_version": 1, "network": {"default": "deny", "allow": [], "deny": []},
#                         "protected_paths": [], "writable_roots": [], "reasons": []}}
```

`policy` 是调用方业务侧解析好的沙盒策略（形状对齐 OpenSandbox / E2B），本版只实现
`network.default`（`allow` | `deny`）：

- **每次 acquire 都落实**：复用 / 出池的容器不在策略对应网络上就**热切网**（运行中容器
  `docker network disconnect/connect`，亚秒，进程与 tmux 会话不重启，仅在途 TCP 断开）；
  冷启动直接落目标网络。调用方随每次工具调用带最新值即可，键一改下一次调用就生效。
- **`effective_policy` 是生效值**：调用方的感知层（离线钩子 / 结果尾注）只吃它，
  `reasons` 列出未执行项（如本版不执行 `protected_paths` / `writable_roots`，仅回显）。
- **不支持的项拒绝而非降级**：`network.allow` / `network.deny` 列表非空 → 400
  `network_policy_lists_unsupported`（留给 egress 代理版）；`deny` 但 `SANDBOX_NETWORK`
  是 Docker 内置网络 → 400 `network_policy_unsupported`。
- 缺省（无 `policy`）= `allow`，行为与旧版一致。

批量热应用（调用方业务键变更时调用，让在册运行中沙盒**立即**切网、不等下一次 acquire）：

```bash
curl -X POST http://localhost:8088/v1/sandboxes/policy/apply \
  -H "Content-Type: application/json" \
  -d '{"policy": {"network": {"default": "deny"}}}'          # 可加 "user_id" / "role_id" 过滤
# → {"effective_policy": {...}, "switched": [{"sandbox_id": "...", "container_ip": "..."}], "failed": []}
```

#### 携带环境变量注入（issue #15/#16）

```bash
curl -X POST http://localhost:8088/v1/sandboxes/acquire \
  -H "Content-Type: application/json" \
  -d '{"user_id": "u1", "role_id": "r1", "sandbox_type": "code",
       "env": {"CR_API_BASE": "http://host.docker.internal:8011", "CR_SANDBOX_TOKEN": "..."}}'
```

`env` 里的键值对在容器创建时注入为环境变量（供平台投影的 `/opt/cr/tools/cr_tools.py` 等
回连后端）。语义约束：

- **仅创建时生效**：复用同 `(user_id, role_id)` 已有沙盒时忽略该字段（调用方 token
  滑动续期，首次注入的值持续有效）；
- **绕过预热池**：池内容器创建时没有这些 env，Docker 无法向运行中容器补注入，
  故带 `env` 的首次分配走冷启动；
- **专属化**：值可能是租户凭据，该容器 release 即销毁、不归还共享池，日志只记
  key 不记 value；
- 缺省（无 `env` 字段）行为与现状完全一致。

### 执行终端命令（job 契约）

命令作为 **job** 在持久会话里执行：`cd` / `export` / `source venv` 会带到下一次调用。
`wait`（默认 30，服务端上限 120）只限制**本次请求**最多等多久；`timeout` 是命令的总时限——
**无默认、无上限**，不传就跑到命令自己结束。全量输出写到容器内的 `log_path`（可在沙盒里
`tail` / `grep`），响应里的 `output` 按 25 KB + 25 KB 的 head/tail 口径截断。

```bash
# 提交；最多等 60s，带着目前为止的状态返回
curl -X POST http://localhost:8088/v1/sandboxes/sb_abc123/proxy/api/terminal/execute \
  -H "Content-Type: application/json" \
  -d '{"command": "pip install openai-whisper", "wait": 60}'
# → {"job_id": "j_01K…", "status": "running", "pid": 4711, "exit_code": null, "output": "…到目前为止…",
#    "cursor": 4096, "log_path": "/tmp/cr-jobs/j_01K….log", "kill_reason": null, "success": true}

# 长轮询：从 cursor 起取增量输出；job 已结束立即返回
curl -X POST http://localhost:8088/v1/sandboxes/sb_abc123/proxy/api/terminal/wait \
  -H "Content-Type: application/json" \
  -d '{"job_id": "j_01K…", "cursor": 4096, "wait": 60}'
# → {"job_id": "j_01K…", "status": "exited", "exit_code": 0, "output": "…", "cursor": 9120, …}

# 终止（调用方在用户点「停止」时调用）
curl -X POST http://localhost:8088/v1/sandboxes/sb_abc123/proxy/api/terminal/kill \
  -H "Content-Type: application/json" \
  -d '{"job_id": "j_01K…", "signal": "INT"}'     # INT | TERM | KILL
# → {"status": "killed", "exit_code": 130, "kill_reason": "kill:INT", …}
```

`status` 取值 `running | exited | killed`；`kill_reason` 为 `timeout`、`kill:<SIG>` 或 `restart`。
多个 job 可并行。请求体 `session` 字段指定对话会话 → 容器内同名 tmux session（缺省 `default`），同会话的 job 共享 cwd / 导出环境并可用 `tmux send-keys / capture-pane / kill-window -t <job_id>` 互相交互，不同会话互不可见。活跃窗口上限为电脑策略的 `jobs.max_live`（v2 随 acquire 下发，`0` = 不限，见下文「电脑策略与协议上限」）；提交前先清理已完成窗口，容量满时 `execute` 回 `409 {"detail": {"code": "job_limit_reached", "limit", "running", "message"}}`，已有任务继续运行。`GET /api/terminal/activity` 返回 `running_jobs`、`live_panes` 与 `marked_processes`（运行中的长驻进程计入 `running_jobs`，并单列 `running_procs`，见下文）。job 向后代继承不含敏感信息的内部标记，扫描 `/proc` 时可识别 `nohup`、后台 `&`、`setsid` 后仍存活的用户进程，不依赖父 shell 或已剪枝的 job 记录；标记不进入跨 job 的环境状态，zombie 不计数。仅三个计数均明确为零才允许闲置回收；进程不可读、字段缺失、探测失败或旧镜像不支持时保守保留。同一响应还带任务来源台账（供 v2 `GET /v2/work-areas/{id}/jobs`）：`jobs`（`job_id`、`session_id`、`turn_id`、`started_at`、`ended_at`，epoch 秒；另带 `exit_code`、`kill_reason`、`killed_by`、`detached`，结果随日志落盘为 `<job_id>.result`）与 `unattributed_live`（存活却无来源记录的 job）；窗口结束且不再有带标记的后代进程时记结束时间（约每秒追踪一次）。

**后台任务（SandboxHub#90）**：调用方不再等的 job 称为 detached——`execute` 带 `"background": true`（立即返回；不带 `wait` 时按 `wait=0`，不走旧契约的阻塞），或对在跑的 job 调 `POST /api/terminal/detach {"job_id"}`（幂等，已结束的无操作）。detached 的 job 结束时**不回写**会话的 cwd / 导出环境（否则会盖掉之后前台命令留下的状态），前台跑完的照旧回写。`POST /api/terminal/input {"job_id", "text", "enter": true, "cursor"?}` 把 `text` 按字面输入到在跑 job 的终端（不解释按键名），`enter` 为真时再按回车，返回输入之后的增量输出；job 不存在回 404，已结束回 409。`kill` 可带 `by`（`model` | `user` | `platform`），记为 job 的 `killed_by`（先到先得）。job 响应都带 `exit_code`、`kill_reason`、`killed_by`、`ended_at`（epoch 秒，job 或其带标记的后代可能还在跑时为 `null`）与 `detached`。

**进程号（SandboxHub#141）**：在跑的 job 响应带 `pid`，即包装 shell 的进程号，也是这个 job 的会话号（SID）。在另一个 job 里用 `pkill -s <pid>` 停掉它的全部进程（结束状态是 `exited`、退出码 143），还不停用 `pkill -9 -s <pid>`，用 `tail --pid=<pid> -f /dev/null` 等它结束。只 `kill <pid>` 不够：shell 要等前台命令跑完才处理信号。shell 还没起步时 `pid` 为 `null`（`wait: 0` 提交时多半如此，下一次响应就有），job 结束后也为 `null`。

**按命令注入环境变量（SandboxHub#117）**：`execute` 与 `execute/stream` 收 `"env": {"名字": "值", …}`（字符串到字符串，省略或 `null` = 不注入；job 契约、旧形态、`background` 都认）。这些变量只在这条命令及其子进程里可见，命令转后台（`background` 或 `detach`）后照常有效，直到进程结束。它们不进会话：同会话的下一条命令看不到，保存的会话环境（`.env`）剔除这些名字（会话里已有的同名变量，如早先 `export` 的，本条命令以 `env` 为准，之后也从会话里去掉）。值不出现在命令行（`ps`）、`.sh` / `.envin` / `.origin` / `.result` 里，命令自己不打印就不进日志：容器 app 把它们写进 `/dev/shm/cr-job-env/` 下的一次性 `0600` 文件（内存，不是绑在工作区上的 `/tmp`）交给包装脚本，脚本读完即删、再跑命令。键须是合法变量名，且不是终端自管的变量（`PWD`、`OLDPWD`、`SHLVL`、`TMUX`、`TMUX_PANE`、`LINES`、`COLUMNS`、`_`、`CR_SANDBOX_JOB_ID`、`SANDBOX_API_TOKEN`、`__cr_*`），值不得含 NUL，否则回 `400`，报错只带键名、不带值。`GET /v2/capabilities` 以 `shell_env: 1` 标识这一代契约（与电脑端 hello 能力位同名同义）；旧镜像会静默忽略 `env`，只在 `shell_env >= 1` 时才发。Hub 转发时请求体原样透传。

v2 的 `GET /v2/work-areas/{id}/jobs` 每条任务同样带这四个结果字段；实例停止或删除时仍未结束、也没有退出码与原因的任务记 `kill_reason: "instance_gone"`。响应带 `cursor`；`?wait=<秒>&since=<cursor>` 为长轮询：`since` 之后有任务结束即返回，否则等满 `wait`（上限 `work_area.jobs_wait_max`，默认 60，`0` = 不限，经 `protocol.jobs_feed.wait_max_seconds` 上报），不带 `wait` 时立即返回。`GET /v2/capabilities` 以 `terminal_jobs: 3` 标识这一代契约（`2` = 没有 `pid`，其余相同）。任务存活上限、在跑数、清单与日志保留期由电脑策略的 `jobs` 块随 acquire 下发（默认全 0 = 不限）。

`POST /api/file/view` 支持 `max_chars`（默认 16000）与 `column`（默认 0）。返回 `path`、`next_offset`、`next_column`、`truncated` 与 `total_lines`；后者仅读到文件末尾时可知，否则为 null。按返回位置继续，超长单行可能仍在同一 `next_offset`，须同时传回 `next_column`。读取在后台线程中逐片进行，不将整文件载入内存；页正文不再叠加固定截断，调用方也应保留该分页结果。旧客户端仍可从正文末尾取得准确续读参数。二进制文件（前 8 KiB 含 NUL 字节，或是 zip/OLE2/PDF 文件头）直接返回 400，`detail` 为 `查看文件失败: binary_file: <路径> 是二进制文件，不能按文本查看（codec can't decode）`，不再返回带行号的乱码。

`POST /api/file/upload` 默认无业务大小上限；Hub 流式转发请求，容器从 multipart 暂存文件以 1MiB 片段复制，在同目录临时文件写完后原子替换。失败会清理临时副本，保留旧目标。multipart 解析暂存及目标写入阶段的磁盘/文件系统配额不足均返回 507 并指出路径；失败或取消上传也会关闭未完成的暂存文件，原 multipart 字段及 OpenAPI schema 不变。实际可用容量取决于 Docker 数据盘和 MinIO。multipart 暂存、原子写入及 rclone 待回写缓存仍需实际可用空间。
`write`、`create`、`replace`、`insert` 同样先写同目录临时文件再替换，磁盘写满时旧文件原样还在（#37）。
`POST /api/terminal/restart` 会 kill 当前 job 并复位 cwd / 环境变量。

**旧形态**（过渡期保留）：请求体**不带 `wait`** 即阻塞至命令结束，`timeout` 默认 30s（上限
300s），响应仍含 `success` / `output` / `error` / `system`（外加 job 字段）：

```bash
curl -X POST http://localhost:8088/v1/sandboxes/sb_abc123/proxy/api/terminal/execute \
  -H "Content-Type: application/json" \
  -d '{"command": "ls /workspace", "timeout": 30}'
# → {"success": true, "output": "...", "error": "", "status": "exited", "exit_code": 0, …}
```

### 流式终端输出（SSE）

```bash
curl -X POST http://localhost:8088/v1/sandboxes/sb_abc123/proxy/api/terminal/execute/stream \
  -H "Content-Type: application/json" \
  -d '{"command": "python train.py"}' \
  --no-buffer
# data: {"type": "stdout", "chunk": "Epoch 1/10\n"}
# data: {"type": "stdout", "chunk": "loss: 0.42\n"}
# data: {"type": "done"}
```

### 长驻进程（`/api/procs`）

经 stdio 驱动的程序——平台托管的执行引擎（pi `--mode rpc`、DeepSeek Harness `--profile acp`）——以
**proc** 运行（SandboxHub#52）。容器内应用直接持有它们的管道（不经 tmux / PTY，不清洗输出）：stdin
可写（有背压）、可关闭，stdout 与 stderr **分开、逐字节原样**写入追加日志，按绝对字节偏移读取。
proc 属于应用而不属于启动它的请求：调用方断线、长轮询被取消、后端重启都不影响它——按 `proc_id`
（或按 `name` 查到）重新接上，从自己的游标续读即可。**没有存活上限**（不套用 `jobs.max_lifetime_seconds`），
由调用方回收。经 v2 时下面每个调用都走 `/v2/sandboxes/{id}/proxy/...` 并带 `X-API-Key`。

```bash
P=http://localhost:8088/v2/sandboxes/sb_abc123/proxy
# 启动：先清空 reset_dirs，再写 files，然后起进程
curl -X POST $P/api/procs -H "X-API-Key: $KEY" -H "Content-Type: application/json" -d '{
  "name": "engine:conv-42", "argv": ["/opt/cr-engines/bin/dsh", "--profile", "acp"],
  "env": {"DSH_HOME": "/tmp/cr-engines/conv-42"}, "inherit_env": ["PATH", "HOME", "LANG", "TZ"],
  "cwd": "/workspace/work", "reset_dirs": ["/tmp/cr-engines/conv-42"],
  "files": [{"path": "/tmp/cr-engines/conv-42/profiles/acp/user.yml", "content_b64": "…", "mode": 384}],
  "log_retain_bytes": 8388608}'
# → 201 {"proc_id": "p_01K…", "name": "engine:conv-42", "pid": 312, "state": "running",
#        "exit_code": null, "started_at": "2026-10-25T08:00:00.000000Z", "ended_at": null,
#        "stdin_open": true, "stdout_size": 0, "stderr_size": 0}

# 写 stdin：全部字节进了管道才返回（子进程不读时一直等）
curl -X POST $P/api/procs/p_01K…/stdin -d '{"data_b64": "eyJqc29ucnBjIjoi…", "close": false}'
# → {"written": 512, "stdin_open": true}

# 按字节游标长轮询：任一路有游标之后的新字节、或进程已不在运行即返回，否则等满 wait 秒（上限 120）
curl -X POST $P/api/procs/p_01K…/read -d '{"stdout_cursor": 0, "stderr_cursor": 0, "wait": 60}'
# → {"stdout_b64": "…", "stdout_cursor": 4096, "stderr_b64": "", "stderr_cursor": 0,
#    "truncated": false, "proc": {…ProcessInfo…}}

curl -X POST $P/api/procs/p_01K…/signal -d '{"signal": "TERM"}'   # INT | TERM | HUP | KILL → {"ok": true}
curl -X DELETE $P/api/procs/p_01K…        # 仍在运行先 KILL 进程组，再删记录与日志 → {"ok": true}
curl "$P/api/procs?name=engine:conv-42"   # → {"procs": [ProcessInfo, …]}（不带 name 列全部）
```

错误体为 `{"detail": {"reason": …, "message": …}}`：`400 invalid_request`（请求体不对、可执行文件或
cwd 不存在也是它）、`404 proc_not_found`、`409 proc_exists`（带 `proc_id`）、`409 stdin_closed` /
`proc_exited`。

| 方面 | 行为 |
| --- | --- |
| `name` | 同名的**运行中** proc 只能有一个（否则 409 `proc_exists` 并给出它）；同名的已结束 proc 在新启动前回收（记录 + 日志）。 |
| 环境 | 只有 `env`，加上 `inherit_env` 点名、本应用环境里存在的变量（与 `env` 同名时 `env` 优先），再加 `CR_SANDBOX_PROC_ID=<proc_id>`。其余一概不继承——除非显式传入，绝不带 `SANDBOX_API_TOKEN`。`CR_SANDBOX_PROC_ID` / `CR_SANDBOX_JOB_ID` 为保留名。 |
| `reset_dirs` | 写 `files` 之前整个删除：`/tmp` 下的引擎主目录租户可写，先清空才能防止上一轮预埋配置（如 `$DSH_HOME/cordis.patch.yml`）。每项须是规范化绝对路径，不能是 `/` 或顶层目录（`/tmp`、`/workspace` 等），不能是挂载点、也不能包含挂载点（`/workspace/work`、角色目录），上级路径不能有符号链接；该位置本身若是符号链接只删链接、不跟随。全部校验先于任何删除。 |
| `files` | 绝对路径；缺失的上级目录按 0700 创建；先写临时文件再原子改名到位，权限取 `mode`（默认 0600）。 |
| 进程 | 新会话 / 进程组（信号发给整组）；`cwd` 须已存在（缺省为终端初始目录）。 |
| stdin | `close: true` 在写完后关闭——pi 与 DSH 都以 EOF 作为有序退出。重复关闭是幂等的。 |
| 日志 | `/tmp/cr-procs/<proc_id>/stdout`、`stderr`；每路偏移从 0 起算，`stdout_size` / `stderr_size` 计入写出过的全部字节。`log_retain_bytes > 0` 时每路保证最近这么多字节可读（分段 `stdout.<偏移>`，更早的段删除）；游标早于该窗口时从窗口起点返回并标 `truncated: true`。`0` = 不限。`max_bytes`（默认 1 MiB，上限 16 MiB）限制每路单次读取量。读写都经已打开的 fd，沙盒里删掉日志文件不会打断输出流。 |
| 结束 | 主进程退出后把剩余输出读尽（后代仍持有管道时最多等 2 秒），随后状态、退出码与两路大小定格。经 `/signal` 或 `DELETE` 发过信号后结束的记 `killed`，否则 `exited`；`exit_code` 为负表示被该号信号终止。`state != running` 且两路游标都追上大小即读完。 |
| 活性 | 运行中的 proc 计入 `running_jobs`（并单列 `running_procs`）；带 proc 标记的存活进程（含主进程结束后仍在跑的后代）计入 `marked_processes`。因此闲置回收不会收走跑着引擎的实例。proc 不是终端 job：Hub 不给它打任务来源，也不进任务台账——一个引擎进程跨多个产品回合。 |

### 截图

```bash
curl -X POST http://localhost:8088/v1/sandboxes/sb_abc123/proxy/api/screen/screenshot
# → {"image": "<base64-png>", "width": 1024, "height": 768}
```

### 释放沙盒

```bash
curl -X POST http://localhost:8088/v1/sandboxes/sb_abc123/release
# → {"ok": true}
```

### 查看所有沙盒

```bash
curl http://localhost:8088/v1/sandboxes
```

---

## 沙盒工具接口

Ubuntu 容器对外暴露 40+ REST 接口和 30+ MCP 工具，主要分类：

| 分类 | 接口 | 说明 |
|------|------|------|
| 终端 | `/api/terminal/execute`、`/wait`、`/kill`、`/restart`、`/execute/stream` | 持久会话里 job 化执行 bash、长轮询、终止、SSE 流式输出 |
| 长驻进程 | `/api/procs`、`/{id}/stdin`、`/{id}/read`、`/{id}/signal`、`DELETE /{id}` | 经 stdio 驱动的长驻进程（执行引擎）：显式环境、stdout/stderr 分开逐字节落日志、按游标长轮询 |
| 屏幕 | `/api/screen/screenshot`、`/screenshot/region` | 全屏或区域截图 |
| 鼠标 | `/api/mouse/click`、`/move`、`/drag`、`/scroll` | 像素级鼠标控制 |
| 键盘 | `/api/keyboard/key`、`/type` | 按键、文本输入 |
| 文件 | `/api/file/view`、`/create`、`/replace`、`/insert` | 文件读写编辑 |
| 浏览器 | `/api/browser/cdp/*` | Chrome DevTools 协议 — 导航、点击、执行 JS |
| 系统 | `/api/system/health`、`/clipboard`、`/info` | 健康检查、剪贴板、系统信息 |
| 进程 | `/api/process/list`、`/kill` | 进程管理 |

容器运行后，完整 API 文档见 `http://localhost:8000/docs`。

---

## 配置项

### `.env`：部署接入（本机 / 网络 / 对象存储连接 / 密钥）

| 变量 | 默认值 | 说明 |
|------|--------|------|
| `SANDBOX_HUB_HOST` | `127.0.0.1` | 监听地址；v2 要求只绑本机回环并配置 `SANDBOX_HUB_API_KEY`，否则 `/v2/capabilities` 判不安全 |
| `SANDBOX_HUB_PORT` | `8088` | SandboxHub 服务端口 |
| `CONTAINER_LABEL` | `sandboxhub.managed` | 受管容器标签（同机多实例隔离用） |
| `SANDBOX_NETWORK` | `cr-sb-net` | 联网态容器所在 Docker 网络。须是用户自定义 bridge 网络（Hub 启动时幂等创建）；配成内置 `bridge/host/none` 则网络策略不可用（acquire 请求 deny 被 400 拒绝，联网态行为同旧版） |
| `SANDBOX_NETWORK_ISOLATED` | `cr-sb-isolated` | 断网态网络（`--internal`，Hub 幂等创建）：策略 `deny` 的沙盒热切到这里，只能到达 `cr-host` |
| `SANDBOX_GATEWAY_NAME` | `cr-host` | 网关容器名 = 容器内访问 MinIO / createrole API 的固定主机名，两张网都能按名解析 |
| `SANDBOX_GATEWAY_FORWARDS` | （空）| 网关额外端口转发，逗号分隔 `listen=宿主可达地址:port`（`host.docker.internal` 即宿主）；MinIO 转发按 `MINIO_ENDPOINT` 自动加入。createrole 的 `SANDBOX_PLATFORM_API_BASE=http://cr-host:8012` 时这里须转发 `8012` |
| `SANDBOX_HTTP_PROXY` | （空）| 注入 ubuntu 容器的出网代理；宿主代理须写容器可达地址（`host.docker.internal`） |
| `SANDBOX_DNS` | （空）| 容器自定义 DNS（逗号分隔，经 `docker --dns` 注入）；非空时同时注入 `SANDBOX_KEEP_DNS=1`，使 ubuntu 镜像 entrypoint 不覆写 `resolv.conf` |
| `SANDBOX_KEEP_DNS` | `false` | `true`=始终注入 `SANDBOX_KEEP_DNS=1`，容器保留 Docker 注入的 `resolv.conf`（宿主 `daemon.json`/`--dns`）。需重建镜像后生效 |
| `MINIO_ENDPOINT` | （空）| MinIO `host:port`（不含 scheme），写**宿主可达**地址（`host.docker.internal:9000` 或宿主网卡 IP）：容器内实际经网关 `cr-host:<port>` 访问；仅 `SANDBOX_NETWORK` 为内置 bridge 时才直连此地址（须容器内可达，如 `172.17.0.1:9000`）；空=不具备挂载能力 |
| `MINIO_ACCESS_KEY` / `MINIO_SECRET_KEY` | （空）| MinIO 凭据（经环境变量内联传给容器内 rclone，不落盘）；须与 createrole 侧指向同一实例 |
| `MINIO_SECURE` | `false` | `true`=https 访问 MinIO |
| `SANDBOX_HUB_API_KEY` | （空）| 可选鉴权：非空时所有请求须带匹配的 `X-API-Key` 头，否则 401；`/v1/health` 豁免。空=不鉴权 |

这些项在 `src/config.py` 的 `DEPLOY_ITEMS` 声明一处；`python scripts/gen_deploy_schema.py` 导出部署项清单
`deploy/schema/hub-env.json`（与 createrole 的 `deploy/schema/api-env.json` 同一形状），部署工具按它渲染 `.env`。

### `config/system.yaml`：系统调优（进 git，改动走 PR）

| 键 | 默认值 | 说明 |
|----|--------|------|
| `image.ubuntu` / `image.code` | `sandbox-ubuntu:latest` / `sandbox-code:latest` | 两种 profile 的镜像名 |
| `warm_pool.ubuntu` / `warm_pool.code` | `3` / `0`（本仓线上 ubuntu=1） | 预热容器数，0=不预热 |
| `warm_pool.maintain_interval` | `30` | 预热池补齐检查间隔（秒） |
| `sandbox.idle_ttl` | `7200` | 无请求且确认无运行任务时的闲置回收阈值（秒），0=关闭 |
| `sandbox.file_upload_max_bytes` | `0` | 容器上传单文件业务上限（字节），0=不限；新建容器生效 |
| `reconcile.interval` | `60` | 周期对账间隔（秒） |
| `reconcile.orphan_grace_seconds` | `300` | 孤儿容器创建宽限（秒） |
| `proxy.read_timeout` / `proxy.connect_timeout` | `330` / `10` | 代理转发超时（秒）；读超时须大于容器单次请求最长时长（`protocol.terminal.timeout_max_seconds`，300）+ 10 秒，不满足 Hub 拒绝启动 |
| `workspace.mount_enabled` | `true` | 工作区挂载总开关 |
| `workspace.rclone_vfs_cache_mode` | `full` | rclone VFS 缓存模式；`full` 避免写回窗口内 rename-over 报 EIO（issue #9） |
| `workspace.rclone_vfs_cache_max_size` | `2G` | VFS 本地缓存清理目标，不是单文件/云盘上限；打开或待回写文件可超过 |
| `workspace.rclone_vfs_write_back` | `1s` | 文件关闭后回写 MinIO 的延迟 |
| `workspace.rclone_dir_cache_time` | `2s` | 目录列表缓存时长（MinIO→容器可见延迟） |
| `workspace.mount_ready_retries` / `mount_ready_interval` | `20` / `0.5` | 挂载就绪探测轮询次数与间隔（秒） |

系统键声明在 `src/config.py` 的 `SYSTEM_KNOBS`，`tests/unit/test_system_config.py` 对账 yaml 不缺不多。
机器差异（GPU 机 vs 开发机的镜像名 / 预热数）走分支或 PR，不走现场 env。

容量口径：v1 容器没有设置 `mem_limit`、CPU、PID 或 `storage_opt` 硬配额，`shm_size=2g` 仅指定 `/dev/shm`；v2 实例的内存、CPU、PID 与 `/dev/shm` 由平台随 acquire 下发（见下文），都不限制工作盘大小。`rclone_vfs_cache_max_size=2G` 保留为缓存清理目标，打开及待回写文件不可安全驱逐，实际占用可暂时超出该值，详见 [rclone VFS 文档](https://rclone.org/commands/rclone_mount/#vfs-file-caching)。角色云盘的业务配额由上游管理，物理容量由 Docker 数据盘、multipart 暂存盘与 MinIO 决定。看到 ENOSPC/EDQUOT 时应定位对应存储或扩容，而不是把缓存设成无限。

升级须同时更新 Hub 与容器镜像（app 版本 `2026.09.30-1`），新建容器才能获得分页、上传及活性接口；仅更新 Hub 时，旧镜像因活性未知会跳过闲置回收。既有后台任务不会通过本次代码修改迁移到新容器，升级时应让任务自然结束后再更换；本仓测试不执行生产容器回收。

### 电脑策略与协议上限（v2，SandboxHub#111）

产品限制归平台：后端每次 `POST /v2/work-areas/{id}/acquire` 带一份电脑策略，Hub 照做并在响应里回显 `effective_limits`。全部默认 0，不认识这些字段的旧后端不发，也是全 0：任务与配额不限，资源取下面的宿主天花板。

- 请求：`limits`（平铺：`memory_mb`、`cpus`、`pids`、`shm_mb`，shm 为 0 取 `host.default_shm_mb`）、`jobs`（`max_lifetime_seconds`、`max_live`、`ledger_retention_seconds`、`log_retention_seconds`）、`quota`（`max_per_role`、`max_per_user`，占名额时原子执行，超限 409 `role_limit` / `user_limit`）。
- 回显：`effective_limits = {schema_version, limits, jobs, quota, applied, reasons}`。值在建实例时定下：复用时值相同直接用（`applied=now`）；值不同且空闲就重建（`policy_changed`，工作区与 `/tmp` 保留）；正忙就保留旧实例、回显它实际在用的值，`applied=next_instance`。Hub 重启后从 HostConfig 与任务 env 读回实际值。
- 宿主天花板（`config/system.yaml` 的 `host.*`，0 = 不封顶）：`max_instances`（整台宿主的实例数，默认 0，满了 409 `host_limit`）、`ceiling_cpus`（默认 4 核）/ `ceiling_memory_mb`（8192）/ `ceiling_pids`（8192）/ `ceiling_shm_mb`（2048）、`default_shm_mb`（2048，须大于 0）。资源天花板默认就有，平台没下发或下发 0 时一台电脑也拖不垮整机；后端默认下发的 2 核、4 GiB、4096 个进程都在其下，不受影响。改天花板不动正在跑的实例：和其他策略变化一样在新建时生效，解析后数值不同的空闲实例在下次 acquire 时重建。宿主内存不大于 `ceiling_memory_mb` 时要调小它，否则一台实例仍可能用光内存。请求 0 取天花板，天花板 0 取请求，都不为 0 取较小值，截断写进 `reasons`。最后再按宿主实际能力（Docker 报的核数与内存、内核 `pid_max`，`/dev/shm` 计入内存）截断并写明（如「cpus 64 超过宿主核数 32，已按宿主核数截断」），不让 acquire 失败：一个配错的值不能让所有用户都申请不到电脑。
- 对外端口（`config/system.yaml` 的 `host.blocked_egress_ports`，默认 `[25]`，`[]` = 不封）：v2 实例连不上清单里的外部 TCP 端口，`NETGUARD_EGRESS_ALLOW_CIDRS` 放行的网段除外。由 netguard 在 Hub 启动和每次对账时下发。
- 工作区软上限与空闲回收归平台；`/usage` 只报用量。
- 容器时区：v2 acquire 的 `env` 在新建实例的容器时注入，复用实例时忽略。createrole 以 `{"TZ": "<IANA 名>"}` 下发用户时区；镜像里写死的 `TZ=Asia/Shanghai` 只在没下发 `TZ` 时生效。
- `GET /v2/capabilities` 上报 `computer_policy: 1` 与 `protocol`（终端等待 120 秒、超时 300 秒、输出首尾各 25600 字节，procs 读取等待与字节上限，`/jobs` 长轮询上限，view 页长 256..1000000，context 64 个文件 / 单个 1 MiB，workspace 文件 1 MiB，文件列表上限、指纹批量 128、self 排除 16，inputs 路径 1024 字符 / 单段 255 字节）。声明在 `src/protocol.py`，容器侧的值由 `tests/unit/test_protocol.py` 与 `images/ubuntu/app` 逐项对比。等待类超出会被截断，inputs 超出只跳过该条目，其余超出即拒绝。旧后端仍可读 `limits` 兼容块（不下发时的实际值，全 0）。
- 被跳过的 inputs（#133）：单个条目用不了只跳过它自己，其余照常投影、实例照建，不再让整台创建失败。acquire 回应和 `GET /v2/sandboxes/{id}` 的 `effective.inputs.skipped`、`PUT /v2/sandboxes/{id}/inputs` 回应的 `skipped` 逐条给出 `{path, reason, message}`，`path` 与请求里的原样一致；`reason` 为 `path_too_long`、`segment_too_long`、`control_chars`、`object_missing`（对象不存在）或 `content_mismatch`（大小或 sha256 与清单不符）。它描述当前视图：复用实例且不带 `inputs` 时照样报出，换新清单后重算，`[]` = 没有跳过。清单本身的错误（绝对路径、`.` / `..`、重复、文件兼作目录、哈希格式不对）仍回 400 `invalid_inputs`；对象存储读不到回 422 `inputs_unavailable`，可重试。
- 文件时间（#70）：inputs 每个条目可带 `modified_at`（UTC ISO 8601 字符串，如 `2026-12-24T03:15:00Z`），投影出的文件以它为修改时间，`ls -lt`、`find -newer` 的顺序才与平台一致。没带就不动文件现有的时间，认不出则忽略并记日志。同一用户内容相同的多个条目在宿主上是同一个文件，共用一个时间。
- 角色目录里的文件一律显示为 `0755`（rclone `--file-perms`）：对象存储不存权限位，`chmod` 在那里不生效，技能自带的脚本可以直接执行（#37）。
- `GET /v2/capabilities` 上报 `mount_targets: 1`：v2 acquire 的每个角色挂载项可带 `"target": "/绝对路径"`，即平台指定的容器内挂载位置（只在 `mount_targets >= 1` 时才发；不带则沿用默认的 `/self`、`/self/diary`）。须是规范化的绝对路径（每段只含 `[A-Za-z0-9._-]`，不含 `.`、`..`，没有多余或结尾的 `/`，不超过 255 字符）；不得落在 `/workspace`、`/mnt/drive`、`/opt/cr`、`/tmp` 之内或盖住它们，不得落在容器系统目录（`/proc`、`/sys`、`/dev`、`/etc`、`/usr`、`/bin`、`/sbin`、`/lib`、`/lib64`、`/boot`、`/run`、`/var`、`/root`）之内；挂载之间可以父子叠加，不能相同；布局 v1 不收。不合规回 400 `invalid_mount`。只要有挂载带了 `target`，`SANDBOX_READONLY_ROOTS`、`SANDBOX_HIDDEN_ROOTS`（`self` 位置下的各排除目录）与 `CR_SKILLS_DIR`（`<self 位置>/skills`）就按实际位置给出；`target` 变了按挂载变化处理，重建实例。

---

## 离线/私有化部署注意

产品部署到客户内网（断网）机器时的注意事项。沙盒镜像须在断网前于目标机构建好
（或 `docker save`/`docker load` 导入）——构建期需联网，运行期不需要。

**1. 容器内 DNS。** ubuntu 镜像 entrypoint 启动时会把 `/etc/resolv.conf` 覆写为
`8.8.8.8`/`1.1.1.1`，顶掉 `docker --dns` 注入的配置，离线机上容器内域名解析全部超时。
处理：把 `SANDBOX_DNS` 配成客户内网 DNS（或设 `SANDBOX_KEEP_DNS=true` 沿用宿主
Docker 的 DNS 配置），两者都会向容器注入 `SANDBOX_KEEP_DNS=1`，entrypoint 据此跳过
覆写。**须用当前 `entrypoint.sh` 重建镜像后才生效**——旧镜像不识别该变量。
code 镜像从不覆写 `resolv.conf`，只需 `--dns` 即可。

**2. 沙盒内 `pip install` / `npm install`。** 两个镜像都固化了公网国内源：pip 指向
清华 PyPI 镜像（构建期 `pip config set`，见 `images/ubuntu/Dockerfile` 与
`images/code/Dockerfile`），npm/yarn/pnpm 指向 `registry.npmmirror.com`
（`NPM_CONFIG_REGISTRY` 环境变量 + `npm config set`）。断网后沙盒内装包会失败。
SandboxHub **没有**运行时覆盖这些源的配置旋钮。客户内网有私有源时的选项：
- 单次命令（现成可用，agent 可自行执行）：`pip install -i http://<mirror>/simple <pkg>`、
  `npm install --registry=http://<mirror> <pkg>`。跨容器不持久。
- 永久生效：重建镜像，替换两个 Dockerfile 里的 pip `config set` / `NPM_CONFIG_REGISTRY`
  为私有源地址；或构建期把所需包全部预装。

**3. 收紧 API 面。** SandboxHub 等价于任意命令执行入口。共享内网上应配置
`SANDBOX_HUB_API_KEY`（createrole 客户端用同名 env 自动带 `X-API-Key` 头），
与 createrole 同机部署时可把 `SANDBOX_HUB_HOST` 收紧为 `127.0.0.1`。

**4. MinIO 地址。** `MINIO_ENDPOINT` 写「宿主可达」地址（`host.docker.internal:9000`
或宿主网卡 IP），容器内经网关 `cr-host:9000` 访问；只有把 `SANDBOX_NETWORK` 配回内置
`bridge` 时才需写容器内可达地址（`172.17.0.1:9000`）。必须与 createrole 侧指向同一 MinIO 实例。

**5. 绝对无网络的沙盒：网络策略（SandboxHub#42）。** 宿主断外网只切掉了 NAT 出口，
容器仍能访问整个局域网与宿主上绑 `0.0.0.0` 的服务（Postgres/Redis 等）。要让沙盒
「绝对无网」，用 createrole 的业务键 `sandbox.network_enabled`（管理员配置面热改，
不重启）：它随每次 acquire 以 `policy.network.default=deny` 下发，SandboxHub 把容器热切到
`--internal` 的隔离网 `cr-sb-isolated`——无默认路由、无 NAT，公网与局域网天然不可达，
Docker ≥ 28 连宿主自身也不可达（本仓在 Docker 29.2.1 实测：容器到宿主网关端口、局域网、
公网、DNS 全部失败；宿主到容器、容器到同网容器正常）。此时容器只能到达同样接在两张网上的
网关容器 `cr-host`（`images/gateway`，alpine + socat），它只转发两类平台通道到宿主：MinIO
（去 FUSE 后删除）与 createrole API（`/opt/cr/tools/cr_tools.py` 回连）。

部署要点：
- `SANDBOX_NETWORK` 须是用户自定义网络（默认 `cr-sb-net`，Hub 自动创建）；旧 `.env` 里的
  `SANDBOX_NETWORK=bridge` 要删掉或改掉，否则策略 deny 被 400 拒绝。
- `MINIO_ENDPOINT` 改写宿主可达地址（`host.docker.internal:9000`），容器内统一经 `cr-host:9000`。
- createrole 的 `SANDBOX_PLATFORM_API_BASE` 改 `http://cr-host:<API 端口>`，并在
  `SANDBOX_GATEWAY_FORWARDS` 转发该端口。
- 网关镜像随其它镜像一起构建 / `docker save` 导入：`scripts/build-images.sh gateway`。
- 兜底（可选，Docker < 28 或不信任 Docker 版本时）：宿主防火墙对隔离网段的新入站连接一律
  DROP（平台通道已全走 `cr-host`，不需要端口例外；Hub → 容器由宿主主动发起，conntrack 放行回包）：
  `nft add rule inet filter input ip saddr <cr-sb-isolated 网段> ct state new drop`
  （网段：`docker network inspect cr-sb-isolated --format '{{(index .IPAM.Config 0).Subnet}}'`）。

验收（策略 deny 的容器内）：`curl` 局域网任一地址、`curl http://1.1.1.1`、`nc <宿主 LAN IP> 5432`、
`getent hosts baidu.com` 全部失败；`curl http://cr-host:9000/minio/health/live` 成功；
`pip install x` 失败且 createrole 侧结果尾注出现「勿重试」。热切换：容器内起一个 `sleep 600`
的 tmux job，`policy/apply` 切 deny 再切回 allow，job 仍在、proxy 立即可达（实测单次切换约 0.3–0.4s）。

已知限制（与旧版相同，非本期）：同一网络内的沙盒容器互相可达；`ubuntu` 镜像注入的
`SANDBOX_HTTP_PROXY` 环境变量不能热删，隔离网上它本就不可达，无副作用。

**6. 告诉数字人「没有网」。** 容器里没有任何东西告诉模型能不能出网，断网后模型只看到裸的
DNS/超时报错，会换着写法反复重试 `pip install` / `curl`。同一把业务键
`sandbox.network_enabled=false` 让 createrole 在 system 提示多一行「沙盒无外网」，终端结果
带联网失败特征时附「必然失败、勿重试、用预装」指引，数字人可按需读预装清单。
`code` 镜像自带这份清单 `/etc/sandbox/MANIFEST.md`（构建期实测生成：`pip list`、
`npm ls -g`、哪些命令行工具有/没有、Python/Node 版本）——createrole 侧手写摘要
`me/SANDBOX.md` 指向它，两者不一致时以 MANIFEST 为准。切网时 SandboxHub 还会写
`/etc/sandbox/network-policy`（`allow` | `deny`）供镜像脚本感知。交付前另把各角色云盘里的
`web-composite-search` 技能删掉（它在沙盒内直连公网搜索引擎）。

---

## 项目结构

```
SandboxHub/
├── main.py                    # 启动入口 — python main.py
├── src/                       # 编排层
│   ├── config.py
│   ├── main.py                # FastAPI 应用
│   ├── manager/
│   │   ├── container_manager.py
│   │   ├── registry.py        # (user_id, role_id) → 容器映射
│   │   └── warm_pool.py       # 预热容器池
│   ├── proxy/
│   │   └── forwarder.py       # HTTP 代理转发
│   └── routers/
│       ├── sandboxes.py       # acquire / release / status
│       └── proxy.py           # /v1/sandboxes/{id}/proxy/*
├── images/
│   └── ubuntu/
│       ├── Dockerfile         # 多架构（amd64 + arm64）
│       ├── scripts/           # 容器启动脚本
│       │   ├── entrypoint.sh
│       │   └── start_all.sh
│       └── app/               # 容器内 FastAPI + MCP 应用
│           ├── main.py
│           ├── mcp_server.py
│           ├── routers/       # 9 个工具路由
│           └── tools/         # BashTool、ComputerTool、EditTool
├── tests/                     # 编排层测试
└── images/ubuntu/tests/       # 沙盒应用测试
```

---

## 扩展新沙盒类型

1. 添加新镜像目录：`images/<type>/Dockerfile`
2. 在 `src/config.py` 中注册：
   ```python
   def image_for_type(self, sandbox_type: str) -> str:
       mapping = {
           "ubuntu": self.DOCKER_IMAGE_UBUNTU,
           "debian": self.DOCKER_IMAGE_DEBIAN,   # 新增
       }
   ```
3. 在 `src/config.py` 声明 `DOCKER_IMAGE_<TYPE>` / `WARM_POOL_<TYPE>` 字段并加进 `SYSTEM_KNOBS`，在 `config/system.yaml` 的 `image` / `warm_pool` 段填值（对账测试会兜底）
4. Registry、Router、Proxy 无需改动

---

## 开发

```bash
# 测试依赖（含 pytest-xdist）
pip install -e ".[dev]"

# 全量（约 12 秒）：先跑编排层 tests/（unit + integration，串行约 4 秒，比 -n 快），再跑沙盒应用
# （真实 tmux 与子进程，大部分时间在等；-n auto 约 7 秒，串行约 48 秒）。临时 WORK_AREA_ROOT 让测试不碰 .env 里配置的工作区
WORK_AREA_ROOT=$(mktemp -d) python -m pytest -q && PYTHONPATH=images/ubuntu python -m pytest -q images/ubuntu/tests -n auto

# 构建特定架构镜像
docker build --platform linux/amd64 -t sandbox-ubuntu:latest images/ubuntu/

# 直接运行沙盒容器（不经过 SandboxHub）
docker run -d --name sandbox --shm-size=2g \
  -p 8000:8000 -p 8001:8001 -p 6080:6080 -p 5900:5900 \
  sandbox-ubuntu:latest
```

- 开发中只跑覆盖本次改动的测试，如 `python -m pytest -q tests/unit/test_warm_pool.py` 或 `PYTHONPATH=images/ubuntu python -m pytest -q images/ubuntu/tests/test_procs.py`；开 PR 前跑上面那行全量。
- 两个测试集分两次调用：两个目录都是名为 `tests` 的包，一次 pytest 收不到一起。
- `pyproject.toml` 的 `addopts` 设了 `--dist worksteal --maxprocesses 32`，只在加 `-n` 时生效；封顶 32 进程，免得多核机上带计时的用例被饿到超时。
- `tests/conftest.py` 让编排层单个用例超过 30 秒即判失败，不再挂住整轮；`tests/integration/test_work_area_live.py` 里的 live 验收（v1 与布局 v2）不设 `SANDBOXHUB_LIVE=1` 就跳过，也不受 30 秒上限约束（见英文 README 的 Work-area v2 一节，目录布局 v1/v2 对照在其中的 Directory layouts）。

---

## 架构说明

**预热池（Warm Pool）** 在后台预先创建容器，使 `acquire` 可在毫秒内返回。池维护任务每 30 秒运行一次，补充因分配消耗的容器。

**优雅退出** 会在进程退出前清理所有容器（预热池 + 已分配），确保不留孤儿容器。

**终端 job** 以 tmux 窗口运行（`script -q -f -e` 提供 PTY 并把输出记到 job 日志）；轮询 `pane_dead` 判定结束，退出码取包装脚本 EXIT trap 落盘值（`pane_dead_status` 只作兜底——tmux 3.2a 偶发永久为空）。流式变体 `execute_stream` 按行 tail job 日志。

**VLM vs LLM 接口选择**：沙盒同时支持两种模态。LLM 应优先使用终端和 CDP 接口（token 消耗极低）；VLM 可使用截图 + 鼠标/键盘进行像素级交互。
