# -*- coding: utf-8 -*-
"""配置迁移与启动审阅（G2 / U-X-05）。

为什么需要它：AstrBot 4.30.2 在插件加载时用 `_conf_schema.json` 派生默认配置，
`AstrBotConfig.check_config_integrity()` 会补缺失键、把 null 回默认、删除 schema 外键，
但日志只写一句 "Config key removed"、**不带键名**（`astrbot_config.py:263-268`）。
排查“配置改了没反应 / 旧键还在不在”时看不到具体差异，所以插件初始化时补一行可读日志。

职责边界：
- 只读审阅 + 纯函数迁移，不写配置文件（框架已在加载时写过一次）；
- 迁移函数必须幂等、只补不改用户显式值；当前版本没有改名项，迁移表为空；
- 任何异常只告警，不影响插件加载；
- 日志只列键名，不打印值（避免管理员 note / token 之类进日志）。

未来改 schema 键名的正确顺序（两步走）：
1. 旧键**先留在** `_conf_schema.json` 里（可标“已废弃”），本模块加迁移函数把旧值搬到新键；
2. 下一个版本再从 schema 删除旧键 —— 此时框架会在加载时清理，旧值已迁移完成。
直接删旧键 + 加新键会让框架先删旧值再补新默认，用户配置静默丢失。
"""

from __future__ import annotations

import json
from pathlib import Path
from typing import Callable

SCHEMA_VERSION = 1

# 迁移函数表：接收配置 dict，原地修改并返回“改动说明”列表。
# 当前 schema 版本没有改名项，保留空表；示例见模块 docstring。
MIGRATIONS: list[Callable[[dict], list[str]]] = []

# 历史上已从 schema 删除、由框架在加载旧配置时自动清理的死键（只用于日志提示）。
REMOVED_SCHEMA_KEYS: tuple[str, ...] = ()

_SCHEMA_PATH = Path(__file__).resolve().parent.parent / "_conf_schema.json"


def _schema_defaults(node: dict) -> dict:
    """按框架 `_config_schema_to_default_config` 的规则展开 schema 默认值。"""
    out: dict = {}
    for key, child in node.items():
        if not isinstance(child, dict):
            continue
        typ = child.get("type")
        if typ == "object":
            out[key] = _schema_defaults(child.get("items") or {})
        elif typ == "template_list":
            out[key] = child.get("default", [])
        elif "default" in child:
            out[key] = child["default"]
        else:
            out[key] = {
                "string": "",
                "text": "",
                "int": 0,
                "float": 0.0,
                "bool": False,
                "list": [],
                "dict": {},
            }.get(typ, "")
    return out


def load_schema_defaults(schema_path: Path = _SCHEMA_PATH) -> dict:
    with open(schema_path, encoding="utf-8-sig") as f:
        return _schema_defaults(json.load(f))


def _flat(node: dict, path: str = ""):
    for key, value in node.items():
        p = f"{path}.{key}" if path else key
        if isinstance(value, dict):
            yield from _flat(value, p)
        else:
            yield p, value


class _Missing:
    pass


_MISS = _Missing()


def _get(cfg: dict, dotted: str):
    cur = cfg
    for part in dotted.split("."):
        if not isinstance(cur, dict) or part not in cur:
            return _MISS
        cur = cur[part]
    return cur


def drift_keys(config: dict, defaults: dict) -> list[str]:
    """与默认值不同的叶子键（只列键名，对象节点不单独报）。"""
    out: list[str] = []
    for dotted, default in _flat(defaults):
        value = _get(config, dotted)
        if value is _MISS:
            continue
        if value != default:
            out.append(dotted)
    return out


def stale_keys(config: dict, defaults: dict) -> list[str]:
    """配置里有、schema 默认里没有的叶子键（框架加载时会删除）。"""
    default_paths = {p for p, _ in _flat(defaults)}
    return [dotted for dotted, _value in _flat(config) if dotted not in default_paths]


def run_migrations(config: dict) -> list[str]:
    changes: list[str] = []
    for fn in MIGRATIONS:
        try:
            changes.extend(fn(config) or [])
        except Exception as exc:  # 单个迁移失败不影响其余迁移与插件加载
            changes.append(f"{getattr(fn, '__name__', fn)}: {exc}")
    return changes


def audit(config: dict, schema_path: Path = _SCHEMA_PATH) -> dict:
    defaults = load_schema_defaults(schema_path)
    return {
        "schema_version": SCHEMA_VERSION,
        "drift": drift_keys(config, defaults),
        "stale": stale_keys(config, defaults),
    }


def log_config_audit(config: dict, logger, schema_path: Path = _SCHEMA_PATH) -> dict:
    """迁移 + 审阅 + 一条可读日志。调用方负责捕获异常，保证不影响加载。"""
    changes = run_migrations(config)
    report = audit(config, schema_path)
    if changes:
        logger.warning("[config] 迁移已应用: %s", "；".join(changes))
    drift = report["drift"]
    if drift:
        shown = "、".join(drift[:12]) + ("…" if len(drift) > 12 else "")
        logger.info(
            "[config] schema v%s 审阅：与默认值不同 %d 项（%s）",
            report["schema_version"],
            len(drift),
            shown,
        )
    else:
        logger.info("[config] schema v%s 审阅：全部为默认值", report["schema_version"])
    if report["stale"]:
        # 正常不会出现；出现说明配置被外部改过或框架行为变了
        logger.warning(
            "[config] 存在 schema 外键 %d 项（重启后会被框架清理）: %s",
            len(report["stale"]),
            "、".join(report["stale"][:12]),
        )
    if REMOVED_SCHEMA_KEYS:
        logger.info(
            "[config] schema 已移除的历史键（旧配置由框架自动清理）: %s",
            "、".join(REMOVED_SCHEMA_KEYS),
        )
    return report
