from __future__ import annotations

from pathlib import Path

from atv_player.local_media import (
    VIDEO_EXTENSIONS,
    expand_dropped_paths,
    find_sidecar_subtitles,
    folder_poster_path,
    format_size,
    is_media_file,
    is_playlist_file,
    is_video_file,
    list_directory_entries,
    natural_key,
    sort_paths_naturally,
)


def _write(path: Path, content: str = "x") -> Path:
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(content, encoding="utf-8")
    return path


def test_media_extension_tables_are_lowercase_and_dotted() -> None:
    assert ".mkv" in VIDEO_EXTENSIONS
    assert ".iso" not in VIDEO_EXTENSIONS  # 本地 ISO 刻意不收:远程 ISO 靠后端代理魔法
    for extension in (*VIDEO_EXTENSIONS,):
        assert extension.startswith(".")
        assert extension == extension.lower()
    # 视频一定是媒体
    assert is_media_file(Path("a/b/movie.MKV"))


def test_is_video_is_audio_is_playlist() -> None:
    assert is_video_file(Path("/tmp/movie.mp4"))
    assert is_video_file(Path("/tmp/movie.MKV"))
    assert not is_video_file(Path("/tmp/movie.iso"))
    assert not is_video_file(Path("/tmp/poster.jpg"))
    assert is_playlist_file(Path("/tmp/list.m3u8"))
    assert not is_media_file(Path("/tmp/list.m3u8"))


def test_natural_sort_orders_numbers_numerically() -> None:
    names = ["第10集.mkv", "第2集.mkv", "第1集.mkv", "SP.mkv"]
    ordered = [p.name for p in sort_paths_naturally([Path(n) for n in names])]
    # 数字段按数值比较;非数字条目按码点("SP" 的 's' 在汉字前)。
    assert ordered == ["SP.mkv", "第1集.mkv", "第2集.mkv", "第10集.mkv"]
    assert natural_key("a2") < natural_key("a10")


def test_list_directory_entries_splits_folders_and_media(tmp_path: Path) -> None:
    _write(tmp_path / "movie.mp4")
    _write(tmp_path / "notes.txt")
    (tmp_path / "season1").mkdir()
    folders, files = list_directory_entries(tmp_path)
    assert [f.name for f in folders] == ["season1"]
    assert [f.name for f in files] == ["movie.mp4"]


def test_list_directory_entries_natural_order(tmp_path: Path) -> None:
    for name in ("e10.mp4", "e2.mp4", "e1.mp4"):
        _write(tmp_path / name)
    _folders, files = list_directory_entries(tmp_path)
    assert [f.name for f in files] == ["e1.mp4", "e2.mp4", "e10.mp4"]


def test_list_directory_entries_missing_directory_raises() -> None:
    import pytest

    with pytest.raises(OSError):
        list_directory_entries(Path("/nonexistent-directory-for-atv-tests"))


def test_expand_dropped_paths_files_keep_order_directories_collect(tmp_path: Path) -> None:
    single = _write(tmp_path / "single.mp4")
    folder = tmp_path / "folder"
    _write(folder / "第2集.mkv")
    _write(folder / "第10集.mkv")
    _write(folder / "ignore.txt")
    expanded, rejected = expand_dropped_paths([single, folder])
    assert [p.name for p in expanded] == ["single.mp4", "第2集.mkv", "第10集.mkv"]
    assert rejected == []


def test_expand_dropped_paths_playlist_file_rejected(tmp_path: Path) -> None:
    playlist = _write(tmp_path / "list.m3u")
    movie = _write(tmp_path / "movie.mp4")
    expanded, rejected = expand_dropped_paths([playlist, movie])
    assert expanded == [movie]
    assert rejected == [playlist]


def test_expand_dropped_paths_recurses_when_direct_layer_empty(tmp_path: Path) -> None:
    nested = tmp_path / "collection" / "season 1"
    _write(nested / "e01.mkv")
    expanded, rejected = expand_dropped_paths([tmp_path / "collection"])
    assert [p.name for p in expanded] == ["e01.mkv"]
    assert rejected == []


def test_expand_dropped_paths_empty_directory_rejected(tmp_path: Path) -> None:
    (tmp_path / "empty").mkdir()
    expanded, rejected = expand_dropped_paths([tmp_path / "empty"])
    assert expanded == []
    assert rejected == [tmp_path / "empty"]


def test_find_sidecar_subtitles_matches_stem_and_language_tags(tmp_path: Path) -> None:
    video = _write(tmp_path / "Movie.2020.mkv")
    exact = _write(tmp_path / "Movie.2020.srt")
    tagged = _write(tmp_path / "Movie.2020.zh.srt")
    _write(tmp_path / "Another.srt")
    _write(tmp_path / "Movie.2020.jpg")
    found = find_sidecar_subtitles(video)
    assert [name for name, _path in found] == ["Movie.2020.srt", "Movie.2020.zh.srt"]
    assert dict(found) == {"Movie.2020.srt": exact, "Movie.2020.zh.srt": tagged}


def test_folder_poster_path_prefers_known_names(tmp_path: Path) -> None:
    assert folder_poster_path(tmp_path) == ""
    _write(tmp_path / "cover.png")
    assert folder_poster_path(tmp_path) == str(tmp_path / "cover.png")
    _write(tmp_path / "poster.jpg")
    assert folder_poster_path(tmp_path) == str(tmp_path / "poster.jpg")


def test_format_size() -> None:
    assert format_size(500) == "500 B"
    assert format_size(2048) == "2.0 KB"
    assert format_size(5 * 1024 * 1024) == "5.0 MB"
