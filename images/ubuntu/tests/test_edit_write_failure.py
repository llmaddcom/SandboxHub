"""写文件写到一半失败（磁盘满等）时，原来的文件原样还在（SandboxHub#37）。"""

import errno
import os
from pathlib import Path

import pytest

from app.tools.base import ToolError
from app.tools.edit import EditTool


@pytest.fixture
def disk_full(monkeypatch):
    """写进几个字节后报磁盘已满，与真实磁盘写满时一致。"""
    original = Path.write_text

    def write_text(self, data, *args, **kwargs):
        original(self, data[:3], *args, **kwargs)
        raise OSError(errno.ENOSPC, "No space left on device")

    monkeypatch.setattr(Path, "write_text", write_text)


@pytest.mark.asyncio
async def test_failed_overwrite_keeps_old_content(tmp_path, disk_full):
    path = tmp_path / "合同.md"
    path.write_bytes("原来的内容\n".encode())
    with pytest.raises(ToolError) as error:
        await EditTool().write(str(path), "新的内容" * 100)
    assert "存储空间" in error.value.message and str(path) in error.value.message
    assert path.read_bytes() == "原来的内容\n".encode()
    assert os.listdir(tmp_path) == ["合同.md"]


@pytest.mark.asyncio
async def test_failed_replace_keeps_old_content(tmp_path, disk_full):
    path = tmp_path / "a.md"
    path.write_bytes(b"alpha beta\n")
    with pytest.raises(ToolError):
        await EditTool().str_replace(str(path), "alpha", "gamma")
    assert path.read_bytes() == b"alpha beta\n"


@pytest.mark.asyncio
async def test_failed_new_file_leaves_nothing(tmp_path, disk_full):
    with pytest.raises(ToolError):
        await EditTool().write(str(tmp_path / "new.md"), "x" * 100)
    assert os.listdir(tmp_path) == []


@pytest.mark.asyncio
async def test_write_keeps_mode_and_symlink(tmp_path):
    script = tmp_path / "run.sh"
    script.write_text("#!/bin/bash\n")
    script.chmod(0o755)
    link = tmp_path / "link.sh"
    link.symlink_to("run.sh")
    await EditTool().write(str(link), "#!/bin/bash\necho hi\n")
    assert link.is_symlink()
    assert script.read_text() == "#!/bin/bash\necho hi\n"
    assert script.stat().st_mode & 0o777 == 0o755
    assert sorted(os.listdir(tmp_path)) == ["link.sh", "run.sh"]


@pytest.mark.asyncio
async def test_write_to_pipe_is_not_replaced_by_a_file(tmp_path):
    pipe = tmp_path / "pipe"
    os.mkfifo(pipe)
    reader = os.open(pipe, os.O_RDONLY | os.O_NONBLOCK)
    try:
        await EditTool().write(str(pipe), "hello")
        assert os.read(reader, 100) == b"hello"
    finally:
        os.close(reader)
    assert pipe.is_fifo()


@pytest.mark.asyncio
async def test_separately_mounted_file_is_written_in_place(tmp_path, monkeypatch):
    """/etc/hosts 这类单独挂载的文件不能换掉（EBUSY），照旧直接写。"""
    def busy(*args):
        raise OSError(errno.EBUSY, "Device or resource busy")

    monkeypatch.setattr(os, "replace", busy)
    path = tmp_path / "hosts"
    path.write_text("127.0.0.1 localhost\n")
    await EditTool().write(str(path), "127.0.0.1 localhost demo\n")
    assert path.read_text() == "127.0.0.1 localhost demo\n"
    assert os.listdir(tmp_path) == ["hosts"]
