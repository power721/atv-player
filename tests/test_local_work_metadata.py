from __future__ import annotations

from pathlib import Path

from atv_player.local_work_metadata import LocalWorkMetadata
from atv_player.metadata.cache import MetadataCache
from atv_player.metadata.models import MetadataMatch, MetadataRecord
from atv_player.models import VodItem


class _FakeProvider:
    """只认名字的最小 provider:缓存键/详情键都按默认规则走。"""

    def __init__(self, name: str) -> None:
        self.name = name
        self.detail_calls = 0
        self.search_calls = 0

    def can_enrich(self, context) -> bool:
        return True

    def search(self, query):
        self.search_calls += 1
        return []

    def get_detail(self, match):
        self.detail_calls += 1
        return None


class _RecordingBindings:
    def __init__(self) -> None:
        self.saved: dict[tuple[str, str], tuple[str, str]] = {}
        self.redirects: dict[tuple[str, str], tuple[str, str]] = {}

    def load(self, title, year):
        value = self.saved.get((title, year))
        if value is None:
            return None

        class _Binding:
            provider, provider_id = value
            matched_title = ""
            matched_year = ""
            normalized_title = title
            normalized_year = year

        return _Binding()

    def load_query_redirect(self, title, year):
        return self.redirects.get((title, year))

    def delete(self, title, year) -> None:
        self.saved.pop((title, year), None)


def _tmdb_record(provider_id: str, title: str, year: str, poster: str, tmdb_id: str) -> MetadataRecord:
    return MetadataRecord(
        provider="tmdb", provider_id=provider_id, title=title, year=year, poster=poster,
        overview=f"{title} 简介", rating="8.1", tmdb_id=tmdb_id, genres=["剧情"],
    )


def _work(name: str, year: str = "", *, anchored: bool = True) -> VodItem:
    """模拟控制器产出的作品条目:默认带查询锚(原始目录名解析出的标题/年份)。"""
    return VodItem(
        vod_id=f"/lib/{name}", vod_name=name, vod_year=year, vod_tag="work", path=f"/lib/{name}",
        local_query_title=name if anchored else "",
        local_query_year=year if anchored else "",
    )


def _seed_search(cache: MetadataCache, provider: str, title: str, year: str, matches: list[MetadataMatch]) -> None:
    cache.save_search(provider, title, year, matches)


# ── enrich_cached:只读缓存,绝不起网 ─────────────────────────────────────


def test_enrich_fills_card_from_search_and_detail_cache(tmp_path: Path) -> None:
    cache = MetadataCache(tmp_path / "meta")
    tmdb = _FakeProvider("tmdb")
    _seed_search(cache, "tmdb", "Breaking Bad", "2008", [
        MetadataMatch(provider="tmdb", provider_id="tv:1396", title="Breaking Bad", year="2008", score=0.99)
    ])
    cache.save_detail("tmdb", "tv:1396", _tmdb_record("tv:1396", "绝命毒师", "2008", "http://img/p.jpg", "1396"))
    metadata = LocalWorkMetadata(cache, lambda: [tmdb])

    work = _work("Breaking Bad", "2008")
    metadata.enrich_cached(work)

    assert work.vod_pic == "http://img/p.jpg"
    assert work.vod_name == "绝命毒师"
    assert work.vod_remarks == "8.1"
    assert work.vod_content == "绝命毒师 简介"
    # 纯缓存路径:provider 的网络方法一次都不该被碰
    assert tmdb.search_calls == 0 and tmdb.detail_calls == 0


def test_enrich_ignores_low_confidence_matches(tmp_path: Path) -> None:
    cache = MetadataCache(tmp_path / "meta")
    tmdb = _FakeProvider("tmdb")
    # 同名不同作品(年份差很远):分数低于置信门,不该把海报张冠李戴
    _seed_search(cache, "tmdb", "1917", "", [
        MetadataMatch(provider="tmdb", provider_id="movie:1", title="1917", year="1970", score=0.2)
    ])
    cache.save_detail("tmdb", "movie:1", _tmdb_record("movie:1", "1917", "1970", "http://img/wrong.jpg", "1"))
    work = _work("1917", "2019")
    LocalWorkMetadata(cache, lambda: [tmdb]).enrich_cached(work)
    assert work.vod_pic == "" and work.vod_name == "1917"


def test_enrich_without_cache_leaves_work_untouched(tmp_path: Path) -> None:
    cache = MetadataCache(tmp_path / "meta")
    work = _work("Unknown Thing")
    LocalWorkMetadata(cache, lambda: [_FakeProvider("tmdb")]).enrich_cached(work)
    assert work.vod_pic == "" and work.vod_name == "Unknown Thing"


def test_enrich_respects_disabled_switch(tmp_path: Path) -> None:
    cache = MetadataCache(tmp_path / "meta")
    _seed_search(cache, "tmdb", "X", "", [MetadataMatch(provider="tmdb", provider_id="movie:1", title="X", score=1.0)])
    cache.save_detail("tmdb", "movie:1", _tmdb_record("movie:1", "X", "", "http://img/x.jpg", "1"))
    work = _work("X")
    LocalWorkMetadata(cache, lambda: [_FakeProvider("tmdb")], enabled_loader=lambda: False).enrich_cached(work)
    assert work.vod_pic == ""
    assert LocalWorkMetadata(cache, lambda: [], enabled_loader=lambda: False).detail_identity(work) is None


# ── 绑定:播放窗口手动纠正过的,海报墙跟着走 ──────────────────────────────


def test_enrich_prefers_manual_binding_over_search_cache(tmp_path: Path) -> None:
    cache = MetadataCache(tmp_path / "meta")
    tmdb = _FakeProvider("tmdb")
    bindings = _RecordingBindings()
    # 搜索缓存指向错误作品,但用户在播放窗口手动绑到了正确的
    _seed_search(cache, "tmdb", "完美的世界", "", [
        MetadataMatch(provider="tmdb", provider_id="tv:9", title="完美的世界", score=0.9)
    ])
    cache.save_detail("tmdb", "tv:9", _tmdb_record("tv:9", "完美的世界(错)", "", "http://img/wrong.jpg", "9"))
    cache.save_detail("tmdb", "tv:7", _tmdb_record("tv:7", "完美世界", "2021", "http://img/right.jpg", "7"))
    bindings.saved[("完美的世界", "")] = ("tmdb", "tv:7")

    work = _work("完美的世界")
    LocalWorkMetadata(cache, lambda: [tmdb], bindings).enrich_cached(work)

    assert work.vod_name == "完美世界" and work.vod_pic == "http://img/right.jpg"


def test_enrich_follows_query_redirect(tmp_path: Path) -> None:
    cache = MetadataCache(tmp_path / "meta")
    bindings = _RecordingBindings()
    # 原始目录名搜不到,用户纠正过标题;纠正后的标题在缓存里有
    _seed_search(cache, "tmdb", "Se7en", "1995", [
        MetadataMatch(provider="tmdb", provider_id="movie:807", title="Se7en", year="1995", score=0.99)
    ])
    cache.save_detail("tmdb", "movie:807", _tmdb_record("movie:807", "七宗罪", "1995", "http://img/7.jpg", "807"))
    bindings.redirects[("七宗罪1995", "")] = ("Se7en", "1995")

    work = _work("七宗罪1995")
    LocalWorkMetadata(cache, lambda: [_FakeProvider("tmdb")], bindings).enrich_cached(work)
    assert work.vod_pic == "http://img/7.jpg"


# ── detail_identity:只认 TMDB 记录 ───────────────────────────────────────


def test_detail_identity_extracts_tmdb_type_and_id(tmp_path: Path) -> None:
    cache = MetadataCache(tmp_path / "meta")
    _seed_search(cache, "tmdb", "Dune", "2021", [
        MetadataMatch(provider="tmdb", provider_id="movie:438695", title="Dune", year="2021", score=1.0)
    ])
    cache.save_detail("tmdb", "movie:438695", _tmdb_record("movie:438695", "沙丘", "2021", "http://img/d.jpg", "438695"))
    metadata = LocalWorkMetadata(cache, lambda: [_FakeProvider("tmdb")])
    assert metadata.detail_identity(_work("Dune", "2021")) == ("movie", "438695")


def test_detail_identity_rejects_non_tmdb_records(tmp_path: Path) -> None:
    cache = MetadataCache(tmp_path / "meta")
    # 别家记录就算带 tmdb_id 也不给详情入口:详情页按 tmdb:{type}:{id} 取数,类型拿不准
    _seed_search(cache, "douban", "Show", "", [
        MetadataMatch(provider="douban", provider_id="123", title="Show", score=1.0)
    ])
    cache.save_detail("douban", "123", MetadataRecord(
        provider="douban", provider_id="123", title="Show", tmdb_id="555", poster="http://img/s.jpg",
    ))
    metadata = LocalWorkMetadata(cache, lambda: [_FakeProvider("douban")])
    assert metadata.detail_identity(_work("Show")) is None
    # 但卡片照样能 enriched(海报来自豆瓣)
    work = _work("Show")
    metadata.enrich_cached(work)
    assert work.vod_pic == "http://img/s.jpg"


# ── hydrate:后台刮削走真实 MetadataHydrator ─────────────────────────────


def test_hydrate_uses_real_hydrator_and_populates_cache(tmp_path: Path) -> None:
    cache = MetadataCache(tmp_path / "meta")

    class _SearchingProvider(_FakeProvider):
        def search(self, query):
            self.search_calls += 1
            return [MetadataMatch(provider="tmdb", provider_id="movie:42", title=query.title, year=query.year, score=1.0)]

        def get_detail(self, match):
            self.detail_calls += 1
            return _tmdb_record("movie:42", "答案", "", "http://img/42.jpg", "42")

    tmdb = _SearchingProvider("tmdb")
    metadata = LocalWorkMetadata(cache, lambda: [tmdb])
    work = _work("Answer")

    hydrated = metadata.hydrate(work)

    assert tmdb.search_calls == 1 and tmdb.detail_calls == 1
    assert hydrated.vod_pic == "http://img/42.jpg"
    assert hydrated is not work  # 水合器返回副本,原条目不被原地改
    assert work.vod_pic == ""
    # 缓存落盘后,离线路径 enrich_cached 立刻可用(海报墙刷新卡片靠它)
    again = _work("Answer")
    metadata.enrich_cached(again)
    assert again.vod_pic == "http://img/42.jpg"
    assert metadata.detail_identity(again) == ("movie", "42")


def test_enrich_keeps_identity_after_title_rewrite_via_query_anchor(tmp_path: Path) -> None:
    """刮削会把 vod_name 换成中文标题;身份必须钉在原始目录名上,否则刷新一次卡片就丢详情。"""
    cache = MetadataCache(tmp_path / "meta")
    _seed_search(cache, "tmdb", "Dune", "2021", [
        MetadataMatch(provider="tmdb", provider_id="movie:438695", title="Dune", year="2021", score=1.0)
    ])
    cache.save_detail("tmdb", "movie:438695", _tmdb_record("movie:438695", "沙丘", "2021", "http://img/d.jpg", "438695"))
    metadata = LocalWorkMetadata(cache, lambda: [_FakeProvider("tmdb")])

    work = _work("Dune", "2021")
    metadata.enrich_cached(work)
    assert work.vod_name == "沙丘"  # 标题已被改写
    # 再 enrich / 取身份,仍按原始目录名 Dune 命中缓存
    metadata.enrich_cached(work)
    assert work.vod_pic == "http://img/d.jpg"
    assert metadata.detail_identity(work) == ("movie", "438695")


def test_enrich_without_anchor_falls_back_to_current_title(tmp_path: Path) -> None:
    cache = MetadataCache(tmp_path / "meta")
    _seed_search(cache, "tmdb", "X", "", [MetadataMatch(provider="tmdb", provider_id="movie:1", title="X", score=1.0)])
    cache.save_detail("tmdb", "movie:1", _tmdb_record("movie:1", "X", "", "http://img/x.jpg", "1"))
    work = _work("X", anchored=False)
    LocalWorkMetadata(cache, lambda: [_FakeProvider("tmdb")]).enrich_cached(work)
    assert work.vod_pic == "http://img/x.jpg"


def test_hydrate_disabled_returns_work_unchanged(tmp_path: Path) -> None:
    calls: list[int] = []
    metadata = LocalWorkMetadata(
        MetadataCache(tmp_path / "meta"),
        lambda: calls.append(1) or [],
        enabled_loader=lambda: False,
    )
    work = _work("X")
    assert metadata.hydrate(work) is work
    assert calls == []
