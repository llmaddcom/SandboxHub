"""生成部署项清单 ``deploy/schema/hub-env.json``（createrole_com_api#1300）。

从 ``src/config.py`` 的 ``DEPLOY_ITEMS`` 与 Settings 字段推导：键、归类、类型、是否必填、是否密钥、默认值、
说明，按声明顺序。形状与后端的 ``deploy/schema/api-env.json`` 相同（``service`` 为 ``sandboxhub``），
部署工具（crctl）按它渲染 Hub 的 ``.env``。``tests/unit/test_deploy_schema.py`` 守住它与声明一致。

用法：``python scripts/gen_deploy_schema.py``（仓库根目录）。
"""
from __future__ import annotations

import json
import sys
from pathlib import Path

REPO_ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(REPO_ROOT))

from src.config import DEPLOY_ITEMS, Settings  # noqa: E402

SCHEMA_OUT = REPO_ROOT / "deploy" / "schema" / "hub-env.json"
# 清单的格式版本：字段增删或含义变化时加 1，部署工具只认识自己支持的版本。与后端清单同一格式。
SCHEMA_VERSION = 1
_KINDS = {str: "str", int: "int", bool: "bool", float: "float"}


def _default(value: object) -> str | None:
    """默认值按 .env 的写法给字符串；空串（= 留空）给 null。"""
    if isinstance(value, bool):
        return "true" if value else "false"
    text = str(value)
    return text or None


def render() -> str:
    fields = Settings.model_fields
    keys = []
    for item in DEPLOY_ITEMS:
        field = fields[item.key]
        keys.append(
            {
                "key": item.key,
                "category": item.category,
                "kind": _KINDS[field.annotation],
                "required": False,
                "secret": item.secret,
                "default": _default(field.default),
                "description": item.description,
            }
        )
    doc = {
        "schema_version": SCHEMA_VERSION,
        "service": "sandboxhub",
        "generated_by": "scripts/gen_deploy_schema.py",
        "keys": keys,
    }
    return json.dumps(doc, ensure_ascii=False, indent=2) + "\n"


def main() -> None:
    SCHEMA_OUT.parent.mkdir(parents=True, exist_ok=True)
    SCHEMA_OUT.write_text(render(), encoding="utf-8")
    print(f"written: {SCHEMA_OUT} ({len(DEPLOY_ITEMS)} deploy entries)")


if __name__ == "__main__":
    main()
