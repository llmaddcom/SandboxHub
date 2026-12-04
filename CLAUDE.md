# CLAUDE.md

代理在本仓必须遵守的规则；接口、配置、镜像构建等细节见 [README.md](README.md)（中文版 [README_CN.md](README_CN.md)）。

## 测试

CI 在本机跑：开 PR 前在 worktree 里跑 `scripts/ci.sh`（约 15 秒），全部通过才合。测试依赖：`pip install -e ".[dev]"`（脚本按依赖文件哈希自动补装）。

- `scripts/ci.sh` 把工作区同步进仓外快照，并行跑下面两套全量，不读 `.env`、不改仓库文件；失败的用例自动串行重跑，重跑通过记为不稳定、不算失败。用法见 `scripts/ci.sh --help`。
- 编排层 `tests/`（unit + integration）：串行跑，不加 `-n`，串行反而更快。临时 `WORK_AREA_ROOT` 让测试不碰 `.env` 里配置的工作区。
- 容器 app `images/ubuntu/tests`：加 `-n auto`，串行约 48 秒。
- 开发中只跑覆盖本次改动的测试文件，不要每轮修改都跑全量。
- live 验收（`SANDBOXHUB_LIVE=1`）只在需要真实环境时按需开启，见 README 的 Work-area v2 一节。

## 参数

- 每个数字先判归属：
  - 部署接入 → `.env`（在 `src/config.py` 的 `DEPLOY_ITEMS` 声明，`python scripts/gen_deploy_schema.py` 导出 `deploy/schema/hub-env.json` 给部署工具）；
  - Hub 工程调优与宿主天花板 → `config/system.yaml`（在 `src/config.py` 的 `SYSTEM_KNOBS` 声明）；
  - 平台策略（资源上限、job 寿命与保留、空闲回收、实例并发、工作区上限）→ 由后端随 acquire 下发（`src/computer_policy.py`），Hub 只留宿主级兜底；
  - 协议与安全边界 → 代码常量，行尾写 `# const(<类别>): 理由`。
- 后端要遵守的协议上限（长轮询等待、超时、输出截断、context 文件数与大小）必须在 `GET /v2/capabilities` 的 `protocol` 上报（`src/protocol.py`），不让后端抄。新增、改名或删除上报项时，同时到 `llmaddcom/createrole_com_api` 开 issue。
- 同一个值不在编排层 `src/` 和容器 app `images/ubuntu/app/` 各写一份：以创建容器时注入的 env 为准，容器侧只留读不到时的兜底；容器 app 自己执行的协议上限在 `src/protocol.py` 声明，由 `tests/unit/test_protocol.py` 逐项对比。

## 工作区

- 主检出运行共享 dev Hub（:8099，tmux `cr-sandbox`）：不在主检出里开发、切分支或 pull，也不重启这个 Hub。
- 开工解决一个 issue：一个 issue 一个分支一个 worktree。用 `git worktree add` 在 `.claude/worktrees/<分支名，/ 换成 ->` 下从 `origin/dev` 建分支（`<fix|feat|chore|docs>/<issue号>-<英文短slug>`），建好立即推送；需要起 Hub 联调时另起隔离实例，不要复用共享 Hub。

## 容器 app 改动

- 改了 `images/ubuntu/app/` 就要 bump `images/ubuntu/app/VERSION`，并把新版本同步到 `config/system.yaml`（`image_code` / `image_ubuntu`）和 `src/config.py`（`DOCKER_IMAGE_CODE_V2` / `DOCKER_IMAGE_UBUNTU_V2`）里的 pin。
- 镜像构建命令见 README 的 Quick Start 一节。

## Git

- 本仓没有配置本地 git 身份，提交时用 `git -c user.name=llmaddcom -c user.email=createrole.com@gmail.com commit ...`。
- 合并目标是 `dev`：完成后合一次 `origin/dev`，在 worktree 里跑 `scripts/ci.sh` 全部通过，PR 指向 `dev`，按通过的 SHA 合入，再删 worktree 与分支；不 force push。
- `main` 是发布线，不直接 push。`dev` → `main` 只走 PR，可以开 PR，但合并即发布，必须等用户明确同意。
- 后端、前端、本仓、电脑端各有自己的 CI（仓内 `scripts/ci.sh`，本机跑，不用 GitHub Actions）；跨仓改动各自过各自的 CI。
