"""操作服务的进程名（SandboxHub#91）：在沙盒里按名字停自己的 Python 程序，不会把服务连同容器一起停掉。"""

import os
import re
import runpy
import subprocess
import sys
from pathlib import Path

import uvicorn

ENTRYPOINT = Path(__file__).resolve().parents[2] / "code" / "entrypoint.sh"


def test_code_image_service_does_not_look_like_a_user_program(tmp_path):
    bin_dir = tmp_path / "bin"
    bin_dir.mkdir()
    (bin_dir / "cr-computerd").symlink_to(os.path.realpath(sys.executable))
    package = tmp_path / "computer_use_demo"
    package.mkdir()
    (package / "__init__.py").touch()
    (package / "__main__.py").write_text("import time\nprint('up', flush=True)\ntime.sleep(60)\n")
    service = subprocess.Popen(
        ["bash", str(ENTRYPOINT)], cwd=tmp_path, stdout=subprocess.PIPE, text=True,
        env={**os.environ, "PATH": f"{bin_dir}:{os.environ['PATH']}"},
    )
    try:
        assert service.stdout.readline() == "up\n"
        proc = Path(f"/proc/{service.pid}")
        name = (proc / "comm").read_text().strip()
        command = (proc / "cmdline").read_bytes().replace(b"\0", b" ").decode()
    finally:
        service.kill()
        service.wait()
        service.stdout.close()
    # pkill 匹配进程名，pkill -f 匹配整条命令行
    for text in (name, command):
        assert not re.search(r"python|uvicorn|8000", text), text


def test_module_entry_serves_the_app_on_port_8000(monkeypatch):
    calls = []
    monkeypatch.setattr(uvicorn, "run", lambda target, **options: calls.append((target, options)))
    runpy.run_module("app", run_name="__main__")
    assert calls == [("app.main:app", {"host": "0.0.0.0", "port": 8000, "log_level": "info"})]
