"""TTS 缓存治理（AUD-011 / AUD-005-IT）。

两件事，全部只用标准库、不依赖框架：

1. 清单 `cache_manifest.json`：声明缓存格式版本与归属（不列逐文件 entries，
   WAV 文件本身才是数据，统计/清理时实时扫描目录）。
   - 缺失（旧缓存/首次）→ 视为 v0，补 v1 并保留旧 `tts_*.wav`；
   - `< 当前` → 走纯函数 `migrate_manifest` 链并写回；
   - 损坏 → 先把原文件改名为 `cache_manifest.json.bad-<ts>` 隔离，再写新 v1；
   - `> 当前` / 迁移失败 / 读失败 → fail-closed（返回 newer/failed，调用方停用缓存），
     不写不删，保留原文件供人工处理。
2. 保留策略：只统计/清理 `tts_*.wav`；`cache_manifest.json`、`.bad-*`、临时文件与
   其他文件一律不碰。按年龄 / 个数 / 字节上限从最旧开始删；最近 10 分钟内的文件
   与本次显式保护的文件不删（避免删掉排队待发送的音频）。模块级锁串行化同进程清理。
"""
from __future__ import annotations

import copy
import json
import os
import threading
import time
from collections.abc import Callable, Iterable
from pathlib import Path

CACHE_SCHEMA_VERSION = 1
CACHE_OWNER = "astrbot_plugin_index_tts"
CACHE_KIND = "tts_wav_cache"
MANIFEST_NAME = "cache_manifest.json"

CACHE_MIN_AGE_SECONDS = 600.0
CACHE_CLEANUP_INTERVAL_SECONDS = 3600.0

_CACHE_LOCK = threading.Lock()
_TMP_NAME = f".{MANIFEST_NAME}.tmp-"


class ManifestMigrationError(Exception):
    """清单迁移失败：缺步骤、步骤抛错或返回了非 dict。"""


# 纯函数迁移链：key 是起始版本 v，函数负责 v -> v+1（不读写文件、不改入参）。
# 当前只有 v0（无清单/旧缓存）→ v1 的"建档"步骤；未来结构变化时递增
# CACHE_SCHEMA_VERSION 并在这里注册下一步，旧清单会自动逐级迁移并写回。
MIGRATIONS: dict[int, Callable[[dict], dict]] = {0: lambda _data: {}}


def migrate_manifest(data: dict, from_version: int) -> dict:
    """把旧版本清单数据迁移到当前版本（纯函数，不读写文件、不改入参）。"""
    if not isinstance(data, dict):
        raise ManifestMigrationError("清单数据不是对象")
    if isinstance(from_version, bool) or not isinstance(from_version, int) or from_version < 0:
        raise ManifestMigrationError(f"非法起始版本：{from_version!r}")
    if from_version > CACHE_SCHEMA_VERSION:
        raise ManifestMigrationError(
            f"清单版本 v{from_version} 高于当前 v{CACHE_SCHEMA_VERSION}"
        )
    current = copy.deepcopy(data)
    version = from_version
    while version < CACHE_SCHEMA_VERSION:
        step = MIGRATIONS.get(version)
        if step is None:
            raise ManifestMigrationError(f"缺少 v{version}→v{version + 1} 迁移步骤")
        try:
            migrated = step(copy.deepcopy(current))
        except Exception as exc:  # noqa: BLE001 - 迁移失败统一转成 ManifestMigrationError
            raise ManifestMigrationError(
                f"v{version}→v{version + 1} 迁移失败：{exc}"
            ) from exc
        if not isinstance(migrated, dict):
            raise ManifestMigrationError(f"v{version}→v{version + 1} 迁移结果不是对象")
        current = migrated
        version += 1
    current["schema_version"] = CACHE_SCHEMA_VERSION
    current["owner"] = CACHE_OWNER
    current["kind"] = CACHE_KIND
    return current


def _valid_version(value) -> bool:
    return isinstance(value, int) and not isinstance(value, bool) and value >= 1


def _quarantine(path: Path) -> None:
    """把损坏的清单改名隔离为 `cache_manifest.json.bad-<ts>`（重名加序号）。"""
    stamp = time.strftime("%Y%m%d-%H%M%S")
    target = path.with_name(f"{path.name}.bad-{stamp}")
    index = 1
    while target.exists():
        target = path.with_name(f"{path.name}.bad-{stamp}-{index}")
        index += 1
    os.replace(path, target)


def read_manifest(directory) -> tuple[str, dict | None]:
    """读取并校验清单，不抛异常。返回 `(status, data)`。

    status:
      missing       文件不存在（旧缓存/首次运行）
      ok            JSON dict、版本等于当前、owner/kind 合法
      newer         版本高于当前（不加载、不改名、不写）
      migrated      合法旧版本迁移成功（data 为当前版本数据）
      migrate_failed 合法旧版本但迁移失败（不改名、不写）
      corrupt       JSON 解析失败/结构非法/owner 或 kind 不符；
                    已隔离为 .bad-<ts>（data=None）；隔离失败返回 unreadable
      unreadable    读失败/编码错/隔离失败（不改名、不写）
    """
    path = Path(directory) / MANIFEST_NAME
    try:
        text = path.read_text(encoding="utf-8")
    except FileNotFoundError:
        return "missing", None
    except (OSError, UnicodeDecodeError):
        return "unreadable", None
    corrupt = False
    data = None
    try:
        data = json.loads(text)
    except (ValueError, TypeError):
        corrupt = True
    if not corrupt:
        if (
            not isinstance(data, dict)
            or not _valid_version(data.get("schema_version"))
            or data.get("owner") != CACHE_OWNER
            or data.get("kind") != CACHE_KIND
        ):
            corrupt = True
    if corrupt:
        try:
            _quarantine(path)
        except OSError:
            return "unreadable", None
        return "corrupt", None
    version = data["schema_version"]
    if version > CACHE_SCHEMA_VERSION:
        return "newer", data
    if version == CACHE_SCHEMA_VERSION:
        return "ok", data
    try:
        migrated = migrate_manifest(data, version)
    except ManifestMigrationError:
        return "migrate_failed", None
    return "migrated", migrated


def write_manifest_atomic(directory, payload: dict) -> None:
    """原子写清单：同目录临时文件 → `os.replace`；失败清理临时文件并抛 OSError。"""
    directory = Path(directory)
    directory.mkdir(parents=True, exist_ok=True)
    target = directory / MANIFEST_NAME
    tmp = directory / (
        f"{_TMP_NAME}{os.getpid()}-{threading.get_ident()}"
    )
    text = json.dumps(payload, ensure_ascii=False, indent=2) + "\n"
    try:
        tmp.write_text(text, encoding="utf-8")
        os.replace(tmp, target)
    except BaseException:
        try:
            tmp.unlink(missing_ok=True)
        except OSError:
            pass
        raise


def _cleanup_stale_temps(directory: Path, now: float) -> None:
    """顺手清掉超过 1 小时的清单临时文件（异常退出残留）；失败忽略。"""
    try:
        for path in directory.glob(f"{_TMP_NAME}*"):
            try:
                if path.is_file() and now - path.stat().st_mtime > 3600:
                    path.unlink(missing_ok=True)
            except OSError:
                continue
    except OSError:
        pass


def _manifest_recovery_hint(path: Path) -> str:
    return f"移走 {path} 后重载插件恢复"


def ensure_manifest(directory) -> tuple[str, str]:
    """启动时调用（同步，放线程里跑）：校验/补齐/迁移清单。返回 `(status, detail)`。

    status ∈ {"ok", "created", "migrated", "quarantined", "newer", "failed"}。
    `newer` / `failed` 时 detail 以 `cache_schema_newer:` / `cache_manifest_error:`
    开头，调用方据此 fail-closed（停用缓存读写与清理，保留原文件）。
    """
    directory = Path(directory)
    path = directory / MANIFEST_NAME
    status, data = read_manifest(directory)
    if status == "ok":
        return "ok", "清单正常"
    if status == "missing":
        try:
            write_manifest_atomic(directory, migrate_manifest({}, 0))
        except OSError as exc:
            return "failed", (
                f"cache_manifest_error: 写缓存清单失败（{exc}）；"
                + _manifest_recovery_hint(path)
            )
        return "created", "旧缓存/首次运行：已补建 v1 清单，旧 WAV 保留"
    if status == "migrated":
        try:
            write_manifest_atomic(directory, data)
        except OSError as exc:
            return "failed", (
                f"cache_manifest_error: 写回迁移后的缓存清单失败（{exc}）；"
                + _manifest_recovery_hint(path)
            )
        return "migrated", f"已迁移到 v{CACHE_SCHEMA_VERSION} 并写回"
    if status == "corrupt":
        try:
            write_manifest_atomic(directory, migrate_manifest({}, 0))
        except OSError as exc:
            return "failed", (
                f"cache_manifest_error: 坏清单已隔离但重建失败（{exc}）；"
                + _manifest_recovery_hint(path)
            )
        return "quarantined", "坏清单已隔离为 .bad-*，已重建 v1 清单，旧 WAV 保留"
    if status == "newer":
        version = (data or {}).get("schema_version")
        return "newer", (
            f"cache_schema_newer: 缓存清单 schema_version={version} 高于当前 "
            f"{CACHE_SCHEMA_VERSION}，已停用缓存读写并保留原文件；"
            + _manifest_recovery_hint(path)
        )
    if status == "migrate_failed":
        return "failed", (
            "cache_manifest_error: 缓存清单从旧版本迁移失败，已停用缓存读写并保留原文件；"
            + _manifest_recovery_hint(path)
        )
    return "failed", (
        "cache_manifest_error: 读取或隔离缓存清单失败，已停用缓存读写并保留原文件；"
        + _manifest_recovery_hint(path)
    )


# ── 保留策略：统计与清理（只碰 tts_*.wav）─────────────────────────────────


def _scan(directory) -> list[tuple[Path, int, float]]:
    """扫描 `tts_*.wav`，返回 `(path, size, mtime)`；目录不存在/stat 失败跳过。"""
    directory = Path(directory)
    try:
        if not directory.is_dir():
            return []
        entries: list[tuple[Path, int, float]] = []
        for path in directory.glob("tts_*.wav"):
            try:
                if not path.is_file():
                    continue
                stat = path.stat()
            except OSError:
                continue
            entries.append((path, int(stat.st_size), float(stat.st_mtime)))
        return entries
    except OSError:
        return []


def _path_key(path) -> str:
    return os.path.normcase(str(Path(path).resolve(strict=False)))


def cache_stats(directory, *, max_files=0, max_mb=0, max_age_days=0) -> dict:
    """只读统计 `tts_*.wav` 的文件数/字节数与当前阈值（不触碰其他文件）。"""
    entries = _scan(directory)
    return {
        "files": len(entries),
        "bytes": sum(size for _path, size, _mtime in entries),
        "max_files": max_files,
        "max_mb": max_mb,
        "max_age_days": max_age_days,
    }


def prune_cache(directory, *, max_files=0, max_mb=0, max_age_days=0,
                now=None, min_age_seconds=CACHE_MIN_AGE_SECONDS,
                protect: Iterable[Path] = ()) -> dict:
    """按年龄/个数/字节上限清理 `tts_*.wav`（同步、幂等、不抛异常）。

    - 三个上限同时生效，任一命中即从最旧开始删；0 = 关闭该项限制。
    - 最近 `min_age_seconds`（默认 10 分钟）内修改的文件、`protect` 指定的文件、
      非 `tts_*.wav` 文件一律不删（受保护文件跳过并计入 `skipped_protected`）。
    - unlink 失败计入 `failed`（下轮重试），不中断其他删除。
    返回 `{"files", "bytes", "deleted", "freed_bytes", "failed", "skipped_protected"}`，
    files/bytes 为清理后的实际值。
    """
    with _CACHE_LOCK:
        current = time.time() if now is None else float(now)
        directory = Path(directory)
        entries = sorted(_scan(directory), key=lambda item: (item[2], item[0].name))
        protected = {_path_key(path) for path in (protect or ())}
        fresh_after = current - float(min_age_seconds or 0.0)
        alive = list(entries)
        failed: set[str] = set()
        skipped: set[str] = set()
        deleted = 0
        freed = 0

        def is_protected(entry: tuple[Path, int, float]) -> bool:
            path, _size, mtime = entry
            if min_age_seconds and min_age_seconds > 0 and mtime > fresh_after:
                return True
            return _path_key(path) in protected

        def consider(entry: tuple[Path, int, float]) -> bool:
            nonlocal deleted, freed
            path, size, _mtime = entry
            key = _path_key(path)
            if key in failed:
                return False
            if is_protected(entry):
                skipped.add(key)
                return False
            try:
                path.unlink(missing_ok=True)
            except OSError:
                failed.add(key)
                return False
            alive.remove(entry)
            deleted += 1
            freed += size
            return True

        # 1) 年龄：超过 max_age_days 的直接删。
        if max_age_days and max_age_days > 0:
            cutoff = current - float(max_age_days) * 86400.0
            for entry in list(entries):
                if entry[2] < cutoff and entry in alive:
                    consider(entry)

        # 2) 个数：存活数超过 max_files 时从最旧删到不超。
        if max_files and max_files > 0:
            while len(alive) > int(max_files):
                for entry in list(alive):
                    if consider(entry):
                        break
                else:
                    break

        # 3) 字节：存活总字节超过 max_mb 时从最旧删到不超。
        if max_mb and max_mb > 0:
            limit_bytes = float(max_mb) * 1048576.0
            while sum(entry[1] for entry in alive) > limit_bytes:
                for entry in list(alive):
                    if consider(entry):
                        break
                else:
                    break

        final = _scan(directory)
        return {
            "files": len(final),
            "bytes": sum(size for _path, size, _mtime in final),
            "deleted": deleted,
            "freed_bytes": freed,
            "failed": len(failed),
            "skipped_protected": len(skipped),
        }
