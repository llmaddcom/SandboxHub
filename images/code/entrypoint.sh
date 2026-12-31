#!/bin/bash
# 轻量 code 镜像入口：仅启动 FastAPI 操作接口（端口 8000）
set -e

# cr-computerd 就是 Python 解释器，换了个名字（见 Dockerfile 第 7 步）。命令行里不出现 python / uvicorn / 端口：
# 在沙盒里用 `pkill python`、`pkill -f uvicorn` 停自己的程序时不会碰到操作服务——它一退出容器就停，
# 在跑的后台任务全丢（#91）。
exec cr-computerd -m computer_use_demo
