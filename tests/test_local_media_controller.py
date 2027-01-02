from __future__ import annotations

from pathlib import Path

import pytest

from atv_player.controllers.local_media_controller import LocalMediaController


class _FakeConfig:
    def __init__(self, roots: list[str]) -> None:
        self.local_library_roots = roots


def _write(path: Path, content: str = "x") -> Path:
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(content, encoding="utf-8")
    return path


def _controller(tmp_path: Path, roots: list[Path] | None = None) -> LocalMediaController:
    return LocalMediaController(config_loader=lambda: _FakeConfig(
        [str(root) for root in (roots if roots is not None else [tmp_path])]
    ))


def test_library_roots_dedupes_and_drops_missing(tmp_path: Path) -> None:
    missing = tmp_path / "missing"
    controller = _controller(tmp_path, roots=[tmp_path, tmp_path, missing])
    assert controller.library_roots() == [tmp_path]


def test_load_categories_uses_root_names(tmp_path: Path) -> None:
    controller = _controller(tmp_path)
    categories = controller.load_categories()
    assert [c.type_id for c in categories] == [str(tmp_path)]
    assert categories[0].type_name == tmp_path.name


def test_load_items_maps_folders_and_files(tmp_path: Path) -> None:
    (tmp_path / "season 1").mkdir()
    _write(tmp_path / "Movie.S01E01.1080p.mkv")
    _write(tmp_path / "notes.txt")
    controller = _controller(tmp_path)
    items, page_count = controller.load_items(str(tmp_path), 1)
    assert page_count == 1
    assert [item.vod_tag for item in items] == ["folder", "file"]
    assert items[0].vod_tag == "folder" and items[0].vod_id == str(tmp_path / "season 1")
    file_item = items[1]
    assert file_item.vod_name == "Movie.S01E01.1080p.mkv"
    assert file_item.vod_remarks  # 大小 · 时间


def test_load_items_paginates(tmp_path: Path) -> None:
    for index in range(1, 4):
        _write(tmp_path / f"e{index:02d}.mp4")
    controller = _controller(tmp_path)
    items, page_count = controller.load_items(str(tmp_path), 1)
    assert len(items) == 3 and page_count == 1
    big = LocalMediaController(config_loader=lambda: _FakeConfig([str(tmp_path)]))
    big._PAGE_SIZE = 2
    page1, page_count = big.load_items(str(tmp_path), 1)
    page2, _ = big.load_items(str(tmp_path), 2)
    assert len(page1) == 2 and page_count == 2 and len(page2) == 1
    assert page1[0].vod_name != page2[0].vod_name


def test_load_folder_items_same_as_load_items(tmp_path: Path) -> None:
    _write(tmp_path / "sub" / "e01.mkv")
    controller = _controller(tmp_path)
    items, page_count = controller.load_folder_items(str(tmp_path / "sub"), 1)
    assert [i.vod_name for i in items] == ["e01.mkv"]
    assert page_count == 1


def test_load_items_unreadable_directory_raises_value_error(tmp_path: Path) -> None:
    controller = _controller(tmp_path)
    with pytest.raises(ValueError):
        controller.load_items(str(tmp_path / "missing"), 1)


def test_search_items_scopes_to_root_and_matches_names(tmp_path: Path) -> None:
    _write(tmp_path / "Nirvana.mkv")
    _write(tmp_path / "Other.mp4")
    (tmp_path / "dir nirvana").mkdir()
    controller = _controller(tmp_path)
    items, page_count = controller.search_items("nirvana", 1)
    names = {item.vod_name for item in items}
    assert names == {"Nirvana.mkv", "dir nirvana"}
    assert page_count == 1
    assert controller.search_items("不存在的关键词xyz", 1) == ([], 0)
    assert controller.search_items("", 1) == ([], 0)


def test_build_request_from_file_builds_sibling_playlist_with_resume_fields(tmp_path: Path) -> None:
    _write(tmp_path / "第01集.mkv")
    _write(tmp_path / "第02集.mkv")
    _write(tmp_path / "第01集.srt")
    clicked = tmp_path / "第02集.mkv"
    saved: dict[str, object] = {}
    loaded: list[str] = []
    controller = LocalMediaController(
        config_loader=lambda: _FakeConfig([]),
        playback_history_loader=lambda vod_id: loaded.append(vod_id) or None,
        playback_history_saver=lambda vod_id, payload: saved.update(payload, _id=vod_id),
    )
    request = controller.build_request_from_path(clicked)
    assert request.source_kind == "local"
    assert request.source_mode == "folder"
    assert request.source_path == str(tmp_path)
    assert request.source_vod_id == str(clicked)
    assert request.use_local_history is False
    assert request.playback_loader is None
    assert [item.title for item in request.playlist] == ["第01集", "第02集"]
    assert request.clicked_index == 1
    # 同名 sidecar 字幕带 spider 语义(自动挂载)与本地绝对路径
    first = request.playlist[0]
    assert [sub.url for sub in first.external_subtitles] == [str(tmp_path / "第01集.srt")]
    assert first.external_subtitles[0].source == "spider"
    # url 是完整路径,标题去扩展名
    assert first.url == str(tmp_path / "第01集.mkv")
    # 历史钩子绑定 vod_id 且 saver 强制 noSync
    assert request.playback_history_loader is not None
    request.playback_history_saver({"position": 1200})
    assert saved["noSync"] is True and saved["position"] == 1200


def test_build_request_from_directory_builds_playlist_and_uses_poster(tmp_path: Path) -> None:
    _write(tmp_path / "show" / "poster.jpg")
    _write(tmp_path / "show" / "第01集.mkv")
    _write(tmp_path / "show" / "第02集.mkv")
    controller = _controller(tmp_path)
    request = controller.build_request_from_path(tmp_path / "show")
    assert request.source_vod_id == str(tmp_path / "show")
    assert request.vod.vod_pic == str(tmp_path / "show" / "poster.jpg")
    assert request.clicked_index == 0
    assert len(request.playlist) == 2


def test_build_request_missing_file_raises(tmp_path: Path) -> None:
    controller = _controller(tmp_path)
    with pytest.raises(ValueError):
        controller.build_request_from_path(tmp_path / "gone.mkv")


def test_build_request_unsupported_type_raises(tmp_path: Path) -> None:
    notes = _write(tmp_path / "notes.txt")
    controller = _controller(tmp_path)
    with pytest.raises(ValueError):
        controller.build_request_from_path(notes)


def test_build_request_from_paths_single_file_degrades_to_directory_playlist(tmp_path: Path) -> None:
    _write(tmp_path / "a.mkv")
    _write(tmp_path / "b.mkv")
    controller = _controller(tmp_path)
    request = controller.build_request_from_paths([str(tmp_path / "a.mkv")])
    assert [item.title for item in request.playlist] == ["a", "b"]
    assert request.clicked_index == 0


def test_build_request_from_paths_multiple_inputs_keep_order_without_siblings(tmp_path: Path) -> None:
    folder_a = tmp_path / "a"
    folder_b = tmp_path / "b"
    _write(folder_a / "a1.mkv")
    _write(folder_a / "a2.mkv")
    _write(folder_b / "b1.mkv")
    _write(tmp_path / "loose.mp4")
    controller = _controller(tmp_path)
    request = controller.build_request_from_paths([str(folder_a / "a2.mkv"), str(folder_b), str(tmp_path / "loose.mp4")])
    # 多入口:多路径按给定展开,单文件不再掺入兄弟文件
    assert [item.title for item in request.playlist] == ["a2", "b1", "loose"]
    assert request.clicked_index == 0


def test_build_request_from_paths_all_rejected_raises(tmp_path: Path) -> None:
    playlist_file = _write(tmp_path / "list.m3u")
    controller = _controller(tmp_path)
    with pytest.raises(ValueError):
        controller.build_request_from_paths([str(playlist_file)])


def test_build_request_from_path_falls_back_to_single_item_when_directory_unreadable(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    # 文件本身可播但目录列不出来(如权限):collect_media_files 吞掉 OSError 返回空,
    # 请求退化为只播这一个,而不是拒绝播放。
    video = _write(tmp_path / "solo.mp4")
    monkeypatch.setattr(
        "atv_player.controllers.local_media_controller.collect_media_files",
        lambda directory: [],
    )
    controller = _controller(tmp_path)
    request = controller.build_request_from_path(video)
    assert [item.url for item in request.playlist] == [str(video)]
    assert request.clicked_index == 0


def test_history_callbacks_survive_absent_repository(tmp_path: Path) -> None:
    controller = LocalMediaController(config_loader=lambda: _FakeConfig([]))
    request = controller.build_request_from_path(_write(tmp_path / "movie.mp4"))
    assert request.playback_history_loader is None
    assert request.playback_history_saver is None


def test_search_items_scoped_to_category_directory(tmp_path: Path) -> None:
    root = tmp_path / "library"
    _write(root / "alpha" / "Alpha.mkv")
    _write(root / "beta" / "Alpha.mkv")
    controller = _controller(root)
    items, _page_count = controller.search_items("alpha", 1, category_id=str(root / "alpha"))
    assert [item.vod_name for item in items] == ["Alpha.mkv"]
