from __future__ import annotations

from pathlib import Path

from PySide6.QtCore import QStandardPaths

APP_NAME = "atv-player"
PROFILE_DIR_NAME = "profiles"

# 当前激活 profile 的数据目录。None 表示默认 profile:直接使用应用根目录,
# 旧版数据原地不动。启动时在创建任何仓储之前一次性设置,进程内不再变化。
# 缓存不随 profile 走。
_active_profile_data_dir: Path | None = None


def _writable_location(
    location: QStandardPaths.StandardLocation,
    fallback: Path,
) -> Path:
    resolved = QStandardPaths.writableLocation(location)
    if resolved:
        return Path(resolved)
    return fallback


def _app_scoped_location(
    location: QStandardPaths.StandardLocation,
    fallback_base: Path,
) -> Path:
    path = _writable_location(location, fallback_base)
    if path.name != APP_NAME:
        path = path / APP_NAME
    path.mkdir(parents=True, exist_ok=True)
    return path


def app_root_data_dir() -> Path:
    """应用数据根目录:注册表所在,也是默认 profile 的数据目录。"""
    return _app_scoped_location(
        QStandardPaths.StandardLocation.GenericDataLocation,
        Path.home() / ".local" / "share",
    )


def app_root_cache_dir() -> Path:
    """缓存根目录:各 profile 共用,海报、元数据、媒体块、插件缓存都在这里。"""
    return _app_scoped_location(
        QStandardPaths.StandardLocation.GenericCacheLocation,
        Path.home() / ".cache",
    )


def set_active_profile(*, data_dir: Path | None = None) -> None:
    """设置当前 profile 的数据目录;传 None 回到默认 profile。"""
    global _active_profile_data_dir
    _active_profile_data_dir = Path(data_dir) if data_dir is not None else None


def app_data_dir() -> Path:
    if _active_profile_data_dir is not None:
        _active_profile_data_dir.mkdir(parents=True, exist_ok=True)
        return _active_profile_data_dir
    return app_root_data_dir()


def app_cache_dir() -> Path:
    """缓存根目录,各 profile 共用。只放按 URL/内容摘要命名的缓存。"""
    return app_root_cache_dir()
