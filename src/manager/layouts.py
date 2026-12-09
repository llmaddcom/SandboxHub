"""
v2 实例的目录布局（ADR 0025；布局 v2 见 #71 / createrole_com_api#433 契约 B）

按 acquire 请求里的 ``layout_version`` 选择，两版并存，同一工作区的实例不跨布局复用：

v1（``/workspace`` 只读骨架）::

    /workspace/work           rw  工作区（cwd）
    /workspace/deliverables   rw  交付目录
    /workspace/inputs         ro  授权文件（硬链接视图）
    /workspace/context        ro  平台说明文档
    /workspace/role/<name>    ro|rw  角色空间目录

v2（借 Linux 目录约定，用根目录区分归属）::

    /workspace                rw  工作区（cwd；宿主 work/ 目录，与 v1 的 /workspace/work 同一份数据）
    /workspace/deliverables   rw  交付目录（宿主 deliverables/，归档点读取，规则不变）
    /workspace/AGENTS.md      ro  平台写的盘说明书（workspace_files，单文件只读 bind）
    /self                     ro|rw  角色空间根（rclone 排除 .cr/）
    /self/diary               ro  日记（叠在 /self 之上的只读挂载）
                              角色目录的位置可由平台随挂载项的 target 下发（#124）；上面两行是没给时的默认值
    /mnt/drive                ro  授权文件（硬链接视图，机制同 v1 inputs）
    /opt/cr                   ro  平台生成文件（同 v1 context，可嵌套）
    /tmp                      rw  请求带 tmp 规则时是工作区的宿主目录 tmp/（实例回收后仍可列举、读取，
                                  按规则清理）；不带时是容器临时层，实例回收即清

v2 的工作区仍是宿主 ``work-areas/<id>/{work,deliverables}``：容器视图里工作区卷就是
``/workspace``，归档、导入、统计的 ``root`` 语义与 v1 相同，已有工作区不需要搬迁。
"""
from __future__ import annotations

from dataclasses import dataclass

from src.models import V2_ROLE_TARGETS

# 平台写入 /workspace 根的只读文件：白名单，名字之外的一律拒绝
WORKSPACE_FILES = ("AGENTS.md",)
# 不再下发的平台文件：早先单文件 bind 在宿主 work/ 里留下的空挂载点，取实例前清掉（#99）
RETIRED_WORKSPACE_FILES = ("CLAUDE.md",)
# 容器自身的系统目录：平台下发的挂载位置不得落在其中（/root 是容器 app 与 HOME 所在）
SYSTEM_ROOTS = (  # const(protocol): 挂载位置的保留集合，落入即 400 invalid_mount
    "/proc", "/sys", "/dev", "/etc", "/usr", "/bin", "/sbin", "/lib", "/lib64",
    "/boot", "/run", "/var", "/root",
)


def _within(path: str, root: str) -> bool:
    return path == root or path.startswith(root + "/")


@dataclass(frozen=True)
class Layout:
    version: int
    cwd: str
    inputs_target: str
    context_target: str
    skills_dir: str
    tools_dir: str
    # 只读位置（写入失败时容器 app 据此给出明确原因）与平台保留区（拒绝写入）
    readonly_roots: tuple[str, ...]
    hidden_roots: tuple[str, ...]

    @property
    def role_names(self) -> frozenset[str] | None:
        """允许的角色目录名；None = 不限（v1 按名字落在 /workspace/role/<name>）。"""
        return frozenset(V2_ROLE_TARGETS) if self.version >= 2 else None

    @property
    def managed_roots(self) -> tuple[str, ...]:
        """编排层自己管理的位置：工作区、授权文件、平台生成文件、/tmp。"""
        return (self.cwd, self.inputs_target, self.context_target, "/tmp")

    def reserved_root(self, target: str) -> str | None:
        """``target`` 撞上的保留位置；不冲突返回 None。

        不得落在编排层管理的位置或容器系统目录之内，也不得盖住编排层管理的位置（是其上级）。
        """
        for root in self.managed_roots:
            if _within(target, root) or _within(root, target):
                return root
        return next((root for root in SYSTEM_ROOTS if _within(target, root)), None)

    def mount_env(self, mounts) -> dict[str, str] | None:
        """有挂载带平台下发的位置时，只读位置、保留目录与技能目录按实际挂载位置推出（覆盖 ``env``
        里的默认值）；都没带返回 None，实例环境与引入 target 之前逐项相同。"""
        if not any(m.explicit_target for m in mounts):
            return None
        fixed = [r for r in self.readonly_roots if r not in V2_ROLE_TARGETS.values()]
        readonly = dict.fromkeys([*fixed, *(m.target for m in mounts if m.mode == "ro")])
        hidden = dict.fromkeys(d for m in mounts for d in m.hidden_dirs)
        out = {
            "SANDBOX_READONLY_ROOTS": ":".join(readonly),
            "SANDBOX_HIDDEN_ROOTS": ":".join(hidden),
        }
        self_mount = next((m for m in mounts if m.name == "self"), None)
        if self_mount is not None:
            out["CR_SKILLS_DIR"] = f"{self_mount.target}/skills"
        return out

    def env(self) -> dict[str, str]:
        """注入实例的布局环境变量。v1 保持引入 v2 之前的取值，一项不增。"""
        if self.version == 1:
            return {
                "SANDBOX_CWD": self.cwd,
                "SANDBOX_WORKSPACE": self.cwd,
                "SANDBOX_LAYOUT": "work-area/v1",
                "CR_SKILLS_DIR": self.skills_dir,
            }
        return {
            "SANDBOX_CWD": self.cwd,
            "SANDBOX_WORKSPACE": self.cwd,
            "SANDBOX_LAYOUT": f"work-area/v{self.version}",
            "CR_SKILLS_DIR": self.skills_dir,
            "CR_TOOLS_DIR": self.tools_dir,
            "SANDBOX_READONLY_ROOTS": ":".join(self.readonly_roots),
            "SANDBOX_HIDDEN_ROOTS": ":".join(self.hidden_roots),
        }


V1 = Layout(
    version=1,
    cwd="/workspace/work",
    inputs_target="/workspace/inputs",
    context_target="/workspace/context",
    skills_dir="/workspace/role/skills",
    tools_dir="/workspace/context/tools",
    readonly_roots=("/workspace/inputs", "/workspace/context", "/workspace/role/diary"),
    hidden_roots=(),
)
V2 = Layout(
    version=2,
    cwd="/workspace",
    inputs_target="/mnt/drive",
    context_target="/opt/cr",
    skills_dir="/self/skills",
    tools_dir="/opt/cr/tools",
    readonly_roots=(
        "/mnt/drive",
        "/opt/cr",
        V2_ROLE_TARGETS["diary"],
        *(f"/workspace/{name}" for name in WORKSPACE_FILES),
    ),
    hidden_roots=("/self/.cr",),
)
LAYOUTS: dict[int, Layout] = {1: V1, 2: V2}
SUPPORTED_LAYOUTS: tuple[int, ...] = tuple(sorted(LAYOUTS))


def get(version: int) -> Layout:
    try:
        return LAYOUTS[version]
    except KeyError:
        raise ValueError(f"不支持的目录布局版本：{version!r}") from None
