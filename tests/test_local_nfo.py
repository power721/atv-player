from __future__ import annotations

from pathlib import Path
from xml.etree import ElementTree

import pytest

from atv_player.local_nfo import (
    apply_nfo,
    build_nfo_xml,
    existing_nfo_path,
    nfo_path_for,
    poster_path_for,
    read_nfo,
    write_back,
    write_nfo,
    write_poster,
)
from atv_player.models import PlaybackDetailField, VodItem


def _write(path: Path, content: str = "x") -> Path:
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(content, encoding="utf-8")
    return path


def _show(directory: Path) -> VodItem:
    return VodItem(vod_id=str(directory), vod_name="Show", path=str(directory), vod_tag="work")


# ── 路径约定 ────────────────────────────────────────────────────────────


def test_multi_episode_directory_uses_tvshow_nfo_and_poster_jpg(tmp_path: Path) -> None:
    show = tmp_path / "Show"
    _write(show / "e01.mkv")
    _write(show / "e02.mkv")
    work = _show(show)
    assert nfo_path_for(work) == show / "tvshow.nfo"
    assert poster_path_for(work) == show / "poster.jpg"


def test_single_file_directory_uses_movie_nfo(tmp_path: Path) -> None:
    movie = tmp_path / "Movie 2019"
    _write(movie / "Movie 2019.mkv")
    assert nfo_path_for(_show(movie)) == movie / "movie.nfo"


def test_loose_file_uses_same_name_nfo_and_suffixed_poster(tmp_path: Path) -> None:
    movie = _write(tmp_path / "Movie.2019.mkv")
    work = VodItem(vod_id=str(movie), vod_name="Movie", path=str(movie), vod_tag="file")
    assert nfo_path_for(work) == tmp_path / "Movie.2019.nfo"
    assert poster_path_for(work) == tmp_path / "Movie.2019-poster.jpg"


def test_non_local_work_has_no_paths(tmp_path: Path) -> None:
    work = VodItem(vod_id="tmdb:tv:1", vod_name="Remote")
    assert nfo_path_for(work) is None and poster_path_for(work) is None


# ── 写 nfo ──────────────────────────────────────────────────────────────


def test_build_nfo_xml_is_valid_kodi_style(tmp_path: Path) -> None:
    show = tmp_path / "Show"
    _write(show / "e01.mkv"); _write(show / "e02.mkv")
    work = VodItem(
        vod_id=str(show), vod_name="绝命毒师 & 朋友", vod_year="2008", vod_tag="work", path=str(show),
        vod_content="一位化学老师<的故事>", vod_remarks="9.2", type_name="剧情 / 犯罪",
        vod_area="美国", vod_lang="英语", vod_director="文斯·吉里根", vod_actor="布莱恩·科兰斯顿,亚伦·保尔",
        dbid=329965,
        detail_fields=[PlaybackDetailField("TMDB ID", "1396"), PlaybackDetailField("IMDb ID", "tt0903747")],
    )
    xml = build_nfo_xml(work)
    root = ElementTree.fromstring(xml)
    assert root.tag == "tvshow"
    assert root.findtext("title") == "绝命毒师 & 朋友"  # & 被转义又能解析回来
    assert root.findtext("year") == "2008"
    assert root.findtext("plot") == "一位化学老师<的故事>"
    assert root.findtext("rating") == "9.2"
    assert [g.text for g in root.findall("genre")] == ["剧情", "犯罪"]
    assert [a.findtext("name") for a in root.findall("actor")] == ["布莱恩·科兰斯顿", "亚伦·保尔"]
    ids = {u.get("type"): u.text for u in root.findall("uniqueid")}
    assert ids == {"tmdb": "1396", "imdb": "tt0903747", "douban": "329965"}


def test_build_nfo_xml_movie_root_and_episode_count_not_rating(tmp_path: Path) -> None:
    movie = _write(tmp_path / "Movie.2019.mkv")
    work = VodItem(vod_id=str(movie), vod_name="Movie", path=str(movie), vod_tag="file", vod_remarks="12 集")
    root = ElementTree.fromstring(build_nfo_xml(work))
    assert root.tag == "movie"
    assert root.find("rating") is None  # "12 集"不是评分


def test_write_nfo_then_read_back_round_trips(tmp_path: Path) -> None:
    show = tmp_path / "Show"
    _write(show / "e01.mkv"); _write(show / "e02.mkv")
    work = VodItem(
        vod_id=str(show), vod_name="Breaking Bad", vod_year="2008", vod_tag="work", path=str(show),
        vod_content="Say my name", vod_remarks="9.5", type_name="Crime", vod_actor="Bryan Cranston, Aaron Paul",
        detail_fields=[PlaybackDetailField("TMDB ID", "1396")],
    )
    written = write_nfo(work)
    assert written == show / "tvshow.nfo"
    assert existing_nfo_path(_show(show)) == show / "tvshow.nfo"

    data = read_nfo(show / "tvshow.nfo")
    assert data["title"] == "Breaking Bad" and data["year"] == "2008"
    assert data["plot"] == "Say my name" and data["rating"] == "9.5"
    assert data["id_tmdb"] == "1396"
    assert data["actor"] == "Bryan Cranston, Aaron Paul"

    # 读出的字段填到一张光着的卡上
    bare = _show(show)
    assert apply_nfo(bare, data) is True
    assert bare.vod_name == "Breaking Bad" and bare.vod_year == "2008" and bare.vod_actor.startswith("Bryan")


def test_read_nfo_accepts_kodi_style_actor_tags_and_bad_xml(tmp_path: Path) -> None:
    kodi = tmp_path / "kodi.nfo"
    kodi.write_text(
        '<movie><title>Old Boy</title><premiered>2003-11-21</premiered>'
        '<ratings><rating><value>8.4</value></rating></ratings>'
        '<actor><name>Choi Min-sik</name><role>Oh Dae-su</role></actor>'
        '<uniqueid type="imdb" default="true">tt0364569</uniqueid></movie>',
        encoding="utf-8",
    )
    data = read_nfo(kodi)
    assert data["title"] == "Old Boy" and data["year"] == "2003"
    assert data["id_imdb"] == "tt0364569" and data["actor"] == "Choi Min-sik"
    assert read_nfo(tmp_path / "nope.nfo") == {}
    (tmp_path / "broken.nfo").write_text("<movie><title>broken", encoding="utf-8")
    assert read_nfo(tmp_path / "broken.nfo") == {}


def test_existing_nfo_path_recognizes_directory_same_name_nfo(tmp_path: Path) -> None:
    show = tmp_path / "Oldboy (2003)"
    _write(show / "e01.mkv")
    _write(show / "Oldboy (2003).nfo", "<movie><title>Oldboy</title></movie>")
    assert existing_nfo_path(_show(show)) == show / "Oldboy (2003).nfo"


# ── 写海报 ──────────────────────────────────────────────────────────────


def test_write_poster_and_never_overwrite_user_file(tmp_path: Path) -> None:
    show = tmp_path / "Show"
    _write(show / "e01.mkv"); _write(show / "e02.mkv")
    work = _show(show)
    assert write_poster(work, b"\xff\xd8jpg") == show / "poster.jpg"
    assert (show / "poster.jpg").read_bytes() == b"\xff\xd8jpg"
    # 已有海报(用户自己放的)不覆盖
    assert write_poster(work, b"other") == show / "poster.jpg"
    assert (show / "poster.jpg").read_bytes() == b"\xff\xd8jpg"
    assert write_poster(work, b"") is None


def test_write_back_downloads_poster_once(tmp_path: Path) -> None:
    show = tmp_path / "Show"
    _write(show / "e01.mkv"); _write(show / "e02.mkv")
    calls: list[str] = []
    work = VodItem(vod_id=str(show), vod_name="Show", path=str(show), vod_tag="work", vod_pic="http://img/p.jpg")
    nfo, poster = write_back(work, poster_loader=lambda url: calls.append(url) or b"poster-bytes")
    assert nfo == show / "tvshow.nfo" and poster == show / "poster.jpg"
    assert calls == ["http://img/p.jpg"]
    # 海报已存在就不再下载
    write_back(work, poster_loader=lambda url: calls.append("again") or b"x")
    assert calls == ["http://img/p.jpg"]


def test_write_back_without_loader_still_writes_nfo(tmp_path: Path) -> None:
    show = tmp_path / "Show"
    _write(show / "e01.mkv")
    work = VodItem(vod_id=str(show), vod_name="Show", path=str(show), vod_pic="http://img/p.jpg")
    nfo, poster = write_back(work, poster_loader=None)  # 没有下载器:只写 nfo
    assert nfo == show / "movie.nfo" and poster is None


@pytest.mark.parametrize("loose_file", [False, True])
def test_write_back_can_replace_existing_poster(tmp_path: Path, loose_file: bool) -> None:
    media = _write(tmp_path / "Show" / "movie.mkv")
    path = media if loose_file else media.parent
    work = VodItem(
        vod_id=str(path), vod_name="Show", path=str(path), vod_pic="http://img/new.jpg"
    )
    target = poster_path_for(work)
    assert target is not None
    target.write_bytes(b"old-poster")
    original_mode = target.stat().st_mode
    downloads: list[str] = []

    _, poster = write_back(
        work,
        poster_loader=lambda url: downloads.append(url) or b"new-poster",
        overwrite_poster=True,
    )

    assert poster == target
    assert target.read_bytes() == b"new-poster"
    assert target.stat().st_mode == original_mode
    assert downloads == ["http://img/new.jpg"]
    assert not list(target.parent.glob(f".{target.name}.*"))


@pytest.mark.parametrize("result", [None, b"", OSError("download failed")])
def test_write_back_keeps_existing_poster_when_download_fails(
    tmp_path: Path, result: bytes | OSError | None
) -> None:
    show = _write(tmp_path / "Show" / "movie.mkv").parent
    work = VodItem(
        vod_id=str(show), vod_name="Show", path=str(show), vod_pic="http://img/new.jpg"
    )
    target = show / "poster.jpg"
    target.write_bytes(b"old-poster")

    def load_poster(url: str) -> bytes | None:
        if isinstance(result, OSError):
            raise result
        return result

    nfo, poster = write_back(work, poster_loader=load_poster, overwrite_poster=True)

    assert nfo == show / "movie.nfo"
    assert poster is None
    assert target.read_bytes() == b"old-poster"


def test_write_poster_keeps_existing_file_when_replace_fails(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    show = _write(tmp_path / "Show" / "movie.mkv").parent
    target = show / "poster.jpg"
    target.write_bytes(b"old-poster")

    def fail_replace(self: Path, target: Path) -> None:
        raise OSError("replace failed")

    monkeypatch.setattr(Path, "replace", fail_replace)

    assert write_poster(_show(show), b"new-poster", overwrite=True) is None
    assert target.read_bytes() == b"old-poster"
    assert not list(show.glob(".poster.jpg.*"))


def test_write_back_without_poster_url_does_not_download(tmp_path: Path) -> None:
    show = tmp_path / "Show"
    _write(show / "e01.mkv")
    calls: list[str] = []
    work = VodItem(vod_id=str(show), vod_name="Show", path=str(show))  # 没有 vod_pic
    nfo, poster = write_back(work, poster_loader=lambda url: calls.append(url) or b"x")
    assert nfo == show / "movie.nfo" and poster is None
    assert calls == []


def test_write_back_skips_non_local_work(tmp_path: Path) -> None:
    work = VodItem(vod_id="tmdb:tv:1", vod_name="Remote", vod_pic="http://img/x.jpg")
    assert write_back(work, poster_loader=lambda u: b"x") == (None, None)


def test_write_nfo_is_idempotent_and_rewrites_on_change(tmp_path: Path) -> None:
    show = tmp_path / "Show"
    _write(show / "e01.mkv"); _write(show / "e02.mkv")
    work = _show(show)
    target = write_nfo(work)
    assert target is not None
    first_mtime = target.stat().st_mtime_ns
    content = target.read_text(encoding="utf-8")

    # 内容没变不重写(每次播放的自动水合都会调到这里,别反复截断文件)
    write_nfo(work)
    assert target.stat().st_mtime_ns == first_mtime

    # 刮削结果变了(比如"自动刮削"换了匹配)就重写
    work.vod_name = "New Title"
    write_nfo(work)
    assert target.read_text(encoding="utf-8") != content
    assert "<title>New Title</title>" in target.read_text(encoding="utf-8")
