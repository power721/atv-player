from pathlib import Path

import pytest

from atv_player import paths


@pytest.fixture(autouse=True)
def _reset_active_profile():
    # 当前 profile 是进程级状态:别的测试文件设过也不能漏到这里。
    paths.set_active_profile()
    yield
    paths.set_active_profile()


def test_app_data_dir_scopes_generic_data_location_to_app_name(monkeypatch, tmp_path: Path) -> None:
    monkeypatch.setattr(
        paths.QStandardPaths,
        "writableLocation",
        lambda location: str(tmp_path / "share"),
    )

    resolved = paths.app_data_dir()

    assert resolved == tmp_path / "share" / paths.APP_NAME
    assert resolved.is_dir()


def test_app_data_dir_keeps_existing_app_name_suffix(monkeypatch, tmp_path: Path) -> None:
    monkeypatch.setattr(
        paths.QStandardPaths,
        "writableLocation",
        lambda location: str(tmp_path / "share" / paths.APP_NAME),
    )

    resolved = paths.app_data_dir()

    assert resolved == tmp_path / "share" / paths.APP_NAME
    assert resolved.is_dir()


def test_app_cache_dir_scopes_generic_cache_location_to_app_name(monkeypatch, tmp_path: Path) -> None:
    monkeypatch.setattr(
        paths.QStandardPaths,
        "writableLocation",
        lambda location: str(tmp_path / "cache"),
    )

    resolved = paths.app_cache_dir()

    assert resolved == tmp_path / "cache" / paths.APP_NAME
    assert resolved.is_dir()


def test_default_profile_keeps_legacy_layout(monkeypatch, tmp_path: Path) -> None:
    monkeypatch.setattr(
        paths.QStandardPaths,
        "writableLocation",
        lambda location: str(tmp_path / "share"),
    )

    # 默认 profile 原地不动:数据目录就是数据根。
    assert paths.app_data_dir() == paths.app_root_data_dir()


def test_active_profile_redirects_only_the_data_dir(
    monkeypatch, tmp_path: Path
) -> None:
    data_location = paths.QStandardPaths.StandardLocation.GenericDataLocation

    def writable_location(location):
        return str(tmp_path / ("share" if location == data_location else "cache"))

    monkeypatch.setattr(paths.QStandardPaths, "writableLocation", writable_location)
    data_dir = tmp_path / "share" / "atv-player" / "profiles" / "abcd1234"

    paths.set_active_profile(data_dir=data_dir)

    assert paths.app_data_dir() == data_dir
    assert data_dir.is_dir()
    # 缓存不随 profile 走:海报、元数据、媒体块等缓存共用。
    assert paths.app_cache_dir() == tmp_path / "cache" / "atv-player"
    assert paths.app_root_data_dir() == tmp_path / "share" / "atv-player"

    paths.set_active_profile()

    assert paths.app_data_dir() == paths.app_root_data_dir()


def test_shared_cache_root_only_hosts_profile_agnostic_caches() -> None:
    """app_cache_dir() 各 profile 共用。

    只能放按 URL/内容摘要命名、与 profile 无关的缓存,新增缓存目录必须在这里归类。
    插件缓存按插件行 id 命名,各 profile 的行 id 会重叠,
    只能经 plugin_cache_dir_under() 取,不能直接拼 app_cache_dir() / "plugins"。
    """
    import re

    import atv_player

    shared = {
        "media",
        "posters",
        "metadata",
        "danmaku",
        "playlists",
        "subtitles",
        "manga",
    }
    # 任意函数调用(可带一层括号)后面接 / "名字":只认从缓存根取目录的那一种。
    pattern = re.compile(
        r"app_cache_dir\((?:[^()]|\([^()]*\))*\)\s*/\s*[\"']([^\"']+)[\"']"
    )
    source_root = Path(atv_player.__file__).parent
    seen_shared: set[str] = set()
    for path in source_root.rglob("*.py"):
        seen_shared.update(pattern.findall(path.read_text(encoding="utf-8")))

    assert seen_shared <= shared
