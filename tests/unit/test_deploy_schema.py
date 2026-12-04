"""部署项清单（createrole_com_api#1300）：声明表与 Settings 一一对应，导出文件没有漂移。"""
from __future__ import annotations

import importlib.util
import json

from src.config import DEPLOY_ITEMS, REPO_ROOT, SYSTEM_FIELDS, Settings

_CATEGORIES = {"host", "network", "storage", "keys"}


def _generator():
    spec = importlib.util.spec_from_file_location(
        "gen_deploy_schema", REPO_ROOT / "scripts" / "gen_deploy_schema.py"
    )
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


def test_deploy_items_cover_exactly_the_non_system_fields():
    """系统键以外的 Settings 字段都是部署项，声明表不缺不多、不重复，归类与说明齐全。"""
    keys = [item.key for item in DEPLOY_ITEMS]
    assert len(keys) == len(set(keys))
    assert set(keys) == set(Settings.model_fields) - SYSTEM_FIELDS
    for item in DEPLOY_ITEMS:
        assert item.category in _CATEGORIES and item.description, item


def test_checked_in_schema_matches_declaration():
    """deploy/schema/hub-env.json 是生成物：改了声明或默认值要重跑 scripts/gen_deploy_schema.py。"""
    generator = _generator()
    assert generator.SCHEMA_OUT.read_text(encoding="utf-8") == generator.render()
    doc = json.loads(generator.render())
    assert doc["service"] == "sandboxhub" and doc["schema_version"] == 1
    secrets = {k["key"] for k in doc["keys"] if k["secret"]}
    assert secrets == {"MINIO_ACCESS_KEY", "MINIO_SECRET_KEY", "SANDBOX_HUB_API_KEY"}
