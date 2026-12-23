"""协议上限（#111）：capabilities.protocol 的形状、与容器 app 常量逐项一致、代理超时链不变量。"""
from __future__ import annotations

import importlib

import annotated_types
import pytest

from src import protocol
from src.config import REPO_ROOT, load_settings, settings
from src.main import app, lifespan


@pytest.fixture
def container_app(monkeypatch):
    """导入容器 app（images/ubuntu/app）：Hub 版本经 pin 绑定镜像版本，两边声明必须一致。"""
    monkeypatch.syspath_prepend(str(REPO_ROOT / "images" / "ubuntu"))
    bash = importlib.import_module("app.tools.bash")
    procs = importlib.import_module("app.tools.procs")
    file_router = importlib.import_module("app.routers.file")
    return bash, procs, file_router


def test_container_constants_match_declaration(container_app):
    bash, procs, file_router = container_app
    assert protocol.TERMINAL_WAIT_MAX_SECONDS == bash.MAX_WAIT
    assert protocol.TERMINAL_TIMEOUT_MAX_SECONDS == bash.MAX_TIMEOUT
    assert protocol.TERMINAL_KILL_GRACE_SECONDS == bash.KILL_GRACE
    assert protocol.TERMINAL_OUTPUT_HEAD_BYTES == bash.HEAD_BYTES
    assert protocol.TERMINAL_OUTPUT_TAIL_BYTES == bash.TAIL_BYTES
    assert protocol.PROCS_READ_WAIT_MAX_SECONDS == procs.MAX_WAIT
    assert protocol.PROCS_READ_MAX_BYTES == procs.MAX_READ_BYTES
    field = file_router.ViewRequest.model_fields["max_chars"]
    bounds = {type(m): m for m in field.metadata}
    assert protocol.VIEW_DEFAULT_CHARS == field.default
    assert protocol.VIEW_MIN_CHARS == bounds[annotated_types.Ge].ge
    assert protocol.VIEW_MAX_CHARS == bounds[annotated_types.Le].le


def test_report_shape_is_the_contract():
    data = protocol.report(jobs_wait_max=60, list_max_files=5000)
    assert data == {
        "schema_version": 1,
        "terminal": {
            "wait_max_seconds": 120, "timeout_max_seconds": 300, "kill_grace_seconds": 5,
            "output_head_bytes": 25600, "output_tail_bytes": 25600,
        },
        "procs": {"read_wait_max_seconds": 120, "read_max_bytes": 16777216},
        "jobs_feed": {"wait_max_seconds": 60},
        "view": {"default_chars": 16000, "min_chars": 256, "max_chars": 1000000},
        "context": {"max_files": 64, "max_file_bytes": 1048576},
        "workspace_files": {"max_file_bytes": 1048576},
        "files": {"list_max": 5000, "checksums_max_paths": 128, "self_exclude_max": 16},
        "inputs": {"path_max_chars": 1024, "segment_max_bytes": 255},
    }


def test_proxy_timeout_invariant():
    protocol.check_proxy_timeout(310.5)
    for bad in (310, 300, 120):
        with pytest.raises(ValueError, match="proxy.read_timeout"):
            protocol.check_proxy_timeout(bad)
    # 仓内 system.yaml 的值满足不变量
    protocol.check_proxy_timeout(load_settings(env_file=None).PROXY_READ_TIMEOUT)


async def test_hub_refuses_to_start_when_proxy_timeout_too_short(monkeypatch):
    monkeypatch.setattr(settings, "PROXY_READ_TIMEOUT", 60.0)
    with pytest.raises(ValueError, match="proxy.read_timeout"):
        async with lifespan(app):
            pass
