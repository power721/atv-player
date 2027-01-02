import httpx
import pytest

import atv_player.controllers.mdblist_catalog as mdblist_catalog
from atv_player.api import ApiError, UnauthorizedError
from atv_player.controllers.global_catalog_controller import GlobalCatalogController, GlobalCatalogService
from atv_player.controllers.mdblist_catalog import (
    CATEGORY_ID,
    OFFICIAL_TRENDING_VALUE,
    PAGE_SIZE,
    MDBListCatalogSource,
    parse_mdblist_list_ref,
    parse_mdblist_ratings,
)
from atv_player.metadata.mdblist_client import MDBListClient, MDBListError
from atv_player.models import VodItem


def _movie(tmdb_id, title, **extra) -> dict:
    return {"mediatype": "movie", "id": tmdb_id, "title": title, "release_year": 1994, **extra}


def _show(tmdb_id, title, **extra) -> dict:
    return {"mediatype": "show", "id": tmdb_id, "title": title, "release_year": 2026, **extra}


# ---------- 地址解析 ----------


@pytest.mark.parametrize(
    ("value", "expected"),
    [
        ("https://mdblist.com/lists/snoak/imdb-top-250-movies", ("snoak", "imdb-top-250-movies")),
        ("https://www.mdblist.com/lists/garycrawfordgc/latest-tv-shows/?x=1#y", ("garycrawfordgc", "latest-tv-shows")),
        ("http://mdblist.com/lists/a/b/", ("a", "b")),
        ("mdblist.com/lists/a_b/c.d~e", ("a_b", "c.d~e")),
        ("snoak/imdb-top-250-movies", ("snoak", "imdb-top-250-movies")),
        ("/lists/a/b", ("a", "b")),
        ("https://api.mdblist.com/lists/a/b/items", None),
        ("https://mdblist.com/lists/a/b/c", None),
        ("https://mdblist.com/lists/a/../../x", None),
        ("https://mdblist.com/lists/a/b c", None),
        ("https://mdblist.com/lists/-a/b", None),
        ("a//b", None),
        ("", None),
        (None, None),
    ],
)
def test_parse_mdblist_list_ref(value, expected) -> None:
    assert parse_mdblist_list_ref(value) == expected


# ---------- 客户端 ----------


def test_mdblist_client_sends_apikey_and_unified_without_media_type() -> None:
    seen: list[httpx.Request] = []

    def handler(request: httpx.Request) -> httpx.Response:
        seen.append(request)
        return httpx.Response(200, json=[])

    client = MDBListClient("secret-key", transport=httpx.MockTransport(handler))
    client.list_items("/lists/official/trending/items", limit=6)

    request = seen[0]
    assert str(request.url).startswith("https://api.mdblist.com/lists/official/trending/items?")
    assert request.url.params["apikey"] == "secret-key"
    assert request.url.params["unified"] == "true"
    assert request.url.params["limit"] == "6"
    assert request.url.params["lang"] == "zh-CN"
    assert request.url.params["sort"] == "rank"
    assert request.url.params["append_to_response"] == "poster,description"
    assert "cursor" not in request.url.params
    assert "mediatype" not in request.url.params


def test_mdblist_client_sends_mediatype_and_cursor_for_filtered_page() -> None:
    seen: list[httpx.Request] = []

    def handler(request: httpx.Request) -> httpx.Response:
        seen.append(request)
        return httpx.Response(200, json=[])

    client = MDBListClient("secret-key", transport=httpx.MockTransport(handler))
    client.list_items("/lists/a/b/items", cursor="cur-2", mediatype="show")

    assert seen[0].url.params["mediatype"] == "show"
    assert "unified" not in seen[0].url.params
    assert seen[0].url.params["cursor"] == "cur-2"


def test_mdblist_client_reads_unified_pagination_from_headers() -> None:
    def handler(request: httpx.Request) -> httpx.Response:
        cursor = request.url.params.get("cursor", "")
        if not cursor:
            return httpx.Response(
                200,
                json=[_movie(1, "甲"), _show(2, "乙"), "not-a-dict"],
                headers={"X-Total-Items": "200", "X-Has-More": "true", "X-Next-Cursor": "c2"},
            )
        assert cursor == "c2"
        return httpx.Response(
            200,
            json=[_movie(3, "丙")],
            headers={"X-Total-Items": "200", "X-Has-More": "false"},
        )

    client = MDBListClient("secret-key", transport=httpx.MockTransport(handler))
    first = client.list_items("/lists/official/trending/items")
    second = client.list_items("/lists/official/trending/items", cursor=first.next_cursor)

    assert [item["title"] for item in first.items] == ["甲", "乙"]
    assert first.next_cursor == "c2"
    assert first.has_more is True
    assert first.total_items == 200
    assert second.next_cursor == ""
    assert second.has_more is False
    assert second.total_items == 200


def test_mdblist_client_reads_grouped_pagination_from_body() -> None:
    def handler(request: httpx.Request) -> httpx.Response:
        if request.url.params.get("cursor") == "p2":
            return httpx.Response(
                200,
                json={"movies": [{"id": 3, "title": "丙", "rank": 2}], "pagination": {"total": 3, "has_more": False}},
            )
        return httpx.Response(
            200,
            json={
                "movies": [{"id": 1, "title": "甲", "rank": 0, "mediatype": "movie"}],
                "shows": [{"id": 2, "title": "乙", "rank": 0}],
                "seasons": [{"id": 9}],
                "pagination": {"total": 3, "has_more": True, "next_cursor": "p2"},
            },
        )

    client = MDBListClient("secret-key", transport=httpx.MockTransport(handler))
    first = client.list_items("/lists/a/b/items", mediatype="movie")
    second = client.list_items("/lists/a/b/items", mediatype="movie", cursor=first.next_cursor)

    assert [(item["mediatype"], item["title"]) for item in first.items] == [("movie", "甲"), ("show", "乙")]
    assert (first.next_cursor, first.has_more, first.total_items) == ("p2", True, 3)
    assert [item["title"] for item in second.items] == ["丙"]
    assert (second.next_cursor, second.has_more) == ("", False)


@pytest.mark.parametrize(
    ("status", "headers", "fragment"),
    [
        (401, {}, "密钥无效"),
        (403, {}, "拒绝访问"),
        (404, {}, "片单不存在"),
        (429, {"Retry-After": "37"}, "37 秒后重试"),
        (429, {}, "过于频繁"),
        (503, {}, "暂时不可用"),
    ],
)
def test_mdblist_client_errors_are_user_messages_without_url(status, headers, fragment) -> None:
    def handler(request: httpx.Request) -> httpx.Response:
        return httpx.Response(status, json={"error": "denied"}, headers=headers)

    client = MDBListClient("secret-key", transport=httpx.MockTransport(handler))

    with pytest.raises(MDBListError) as info:
        client.list_items("/lists/official/trending/items")

    assert fragment in info.value.message
    assert info.value.status_code == status
    assert "secret-key" not in str(info.value)
    assert "apikey" not in str(info.value)
    assert info.value.__cause__ is None and info.value.__context__ is None


def test_mdblist_client_maps_timeout_and_network_errors_without_leaking_url() -> None:
    def timeout_handler(request: httpx.Request) -> httpx.Response:
        raise httpx.ReadTimeout(f"timeout reading {request.url}", request=request)

    def connect_handler(request: httpx.Request) -> httpx.Response:
        raise httpx.ConnectError(f"cannot reach {request.url}", request=request)

    for handler, fragment in ((timeout_handler, "超时"), (connect_handler, "无法连接")):
        client = MDBListClient("secret-key", transport=httpx.MockTransport(handler))
        with pytest.raises(MDBListError) as info:
            client.list_items("/lists/official/trending/items")
        assert fragment in info.value.message
        assert "secret-key" not in str(info.value)
        assert info.value.__cause__ is None


def test_mdblist_client_rejects_unrecognized_payload() -> None:
    client = MDBListClient("secret-key", transport=httpx.MockTransport(lambda request: httpx.Response(200, json="odd")))

    with pytest.raises(MDBListError, match="无法识别"):
        client.list_items("/lists/official/trending/items")


def test_mdblist_client_get_user_reports_account_and_remaining_quota() -> None:
    def handler(request: httpx.Request) -> httpx.Response:
        assert request.url.path == "/user"
        assert request.url.params["apikey"] == "secret-key"
        return httpx.Response(
            200,
            json={"username": "snoak", "plan": "free", "api_requests": 1000, "api_requests_count": 12},
            headers={"X-RateLimit-Remaining": "988"},
        )

    account = MDBListClient("secret-key", transport=httpx.MockTransport(handler)).get_user()

    assert (account.username, account.plan, account.rate_limit_remaining) == ("snoak", "free", 988)


def test_mdblist_client_get_user_403_is_an_error_not_an_exception_text() -> None:
    client = MDBListClient(
        "secret-key",
        transport=httpx.MockTransport(lambda request: httpx.Response(403, json={"error": "Authentication required"})),
    )

    with pytest.raises(MDBListError, match="拒绝访问"):
        client.get_user()


def test_mdblist_client_get_media_detail_routes_tv_as_show_and_sends_lang() -> None:
    seen: list[httpx.Request] = []

    def handler(request: httpx.Request) -> httpx.Response:
        seen.append(request)
        return httpx.Response(200, json={"id": 1398, "title": "黑道家族", "score": 91, "ratings": []})

    client = MDBListClient("secret-key", transport=httpx.MockTransport(handler))

    detail = client.get_media_detail("tv", "1398")

    assert detail["score"] == 91
    assert seen[0].url.path == "/tmdb/show/1398/"
    assert seen[0].url.params["apikey"] == "secret-key"
    assert seen[0].url.params["lang"] == "zh-CN"
    client.get_media_detail("movie", "278")
    assert seen[1].url.path == "/tmdb/movie/278/"


@pytest.mark.parametrize(
    ("payload", "fragment"),
    [
        ({"error": "not found"}, "没有这部作品"),
        ("odd", "无法识别"),
    ],
)
def test_mdblist_client_get_media_detail_maps_404_and_odd_payload(payload, fragment) -> None:
    def handler(request: httpx.Request) -> httpx.Response:
        return httpx.Response(404, json=payload) if isinstance(payload, dict) else httpx.Response(200, json=payload)

    client = MDBListClient("secret-key", transport=httpx.MockTransport(handler))

    with pytest.raises(MDBListError, match=fragment) as info:
        client.get_media_detail("movie", "278")
    assert "secret-key" not in str(info.value)


@pytest.mark.parametrize("tmdb_id", ["", "abc", "0", "-5", "278/../user", None])
def test_mdblist_client_get_media_detail_rejects_invalid_id_without_request(tmdb_id) -> None:
    def handler(request: httpx.Request) -> httpx.Response:
        raise AssertionError(f"unexpected request {request.url.path}")

    client = MDBListClient("secret-key", transport=httpx.MockTransport(handler))

    with pytest.raises(MDBListError, match="缺少 TMDB ID"):
        client.get_media_detail("movie", tmdb_id)


# ---------- 多平台评分 ----------


# 2027-01-02 实测 GET /tmdb/movie/278/?lang=zh-CN 的 ratings 与顶层 score(数值随时间变化)
_SHAWSHANK_DETAIL = {
    "id": 278,
    "title": "肖申克的救赎",
    "score": 89,
    "ratings": [
        {"source": "imdb", "value": 9.3, "score": 93, "votes": 3280554, "url": 78},
        {"source": "metacritic", "value": 82, "score": 82, "votes": 22, "url": "/the-shawshank-redemption"},
        {"source": "metacriticuser", "value": None, "score": None, "votes": None, "url": None},
        {"source": "trakt", "value": 91, "score": 91, "votes": 50919, "url": None},
        {"source": "tomatoes", "value": 89, "score": 89, "votes": 147, "url": "/m/shawshank_redemption", "fresh": 1},
        {"source": "popcorn", "value": 98, "score": 98, "votes": 250000, "url": "/m/shawshank_redemption"},
        {"source": "tmdb", "value": 87, "score": 87, "votes": 32263, "url": None},
        {"source": "letterboxd", "value": 4.6, "score": 92, "votes": 3355019, "url": "/film/the-shawshank-redemption/"},
        {"source": "rogerebert", "value": 3.5, "score": None, "votes": None, "url": "the-shawshank-redemption-1994"},
        {"source": "myanimelist", "value": None, "score": None, "votes": None, "url": None},
    ],
}


def test_parse_mdblist_ratings_keeps_each_native_scale_in_fixed_order() -> None:
    entries = parse_mdblist_ratings(_SHAWSHANK_DETAIL)

    # 空值来源跳过;MDBList 自己的分数从顶层 score 读;TMDB 的百分制换回十分制;字典顺序即显示顺序
    assert [(entry.provider, entry.label, entry.value) for entry in entries] == [
        ("imdb", "IMDb", "9.3"),
        ("tomatoes", "烂番茄影评人", "89%"),
        ("popcorn", "烂番茄观众", "98%"),
        ("metacritic", "Metacritic", "82"),
        ("letterboxd", "Letterboxd", "4.6/5"),
        ("trakt", "Trakt", "91%"),
        ("rogerebert", "Roger Ebert", "3.5/4"),
        ("tmdb", "TMDB", "8.7"),
        ("mdblist", "MDBList", "89"),
    ]


def test_parse_mdblist_ratings_reads_metacritic_user_and_mal_on_ten_scale() -> None:
    entries = parse_mdblist_ratings(
        {
            "score": 90,
            "ratings": [
                {"source": "metacriticuser", "value": 9.3, "score": 93.0, "votes": 2462},
                {"source": "myanimelist", "value": 8.6, "score": 86, "votes": 12070515},
                {"source": "metacritic", "value": None, "score": None},
                {"source": "letterboxd", "value": None, "score": None},
            ],
        }
    )

    assert [(entry.label, entry.value) for entry in entries] == [
        ("Metacritic 用户", "9.3"),
        ("MAL", "8.6"),
        ("MDBList", "90"),
    ]


def test_parse_mdblist_ratings_keeps_zero_and_ignores_junk() -> None:
    entries = parse_mdblist_ratings(
        {
            "ratings": [
                "not-a-dict",
                {"source": "unknown-source", "value": 7},
                {"source": "Trakt", "value": 0, "score": 0},  # 有效的 0 分要保留
                {"source": "tomatoes", "value": True},  # bool 不当数字
                {"source": "popcorn", "value": None, "score": None},
                {"source": "popcorn", "value": "45", "score": 45},  # 重复来源取第一个有值的
                {"source": "letterboxd", "value": None, "score": 92},  # score 是百分制,不能顶 5 分制
                {"source": "imdb", "value": "abc", "score": 93},
                {"source": "imdb", "value": 8},
            ],
            "score": None,
        }
    )

    assert [(entry.provider, entry.value) for entry in entries] == [
        ("imdb", "8"),
        ("popcorn", "45%"),
        ("trakt", "0%"),
    ]


def test_parse_mdblist_ratings_prefers_explicit_mdblist_entry_over_top_level_score() -> None:
    # 片单条目(append_to_response=ratings_all)把 MDBList 分数放在 ratings 里且 value 为空
    entries = parse_mdblist_ratings({"score": 50, "ratings": [{"source": "mdblist", "value": None, "score": 89}]})

    assert [(entry.label, entry.value) for entry in entries] == [("MDBList", "89")]


def test_mdblist_source_ratings_for_caches_per_title_and_clears_with_config(monkeypatch) -> None:
    seen: list[str] = []

    def handler(request: httpx.Request) -> httpx.Response:
        seen.append(request.url.path)
        return httpx.Response(200, json=_SHAWSHANK_DETAIL)

    source = _source(handler)

    first = source.ratings_for("tv", "1398")
    second = source.ratings_for("tv", "1398")
    source.ratings_for("movie", "278")

    assert [entry.value for entry in first] == [entry.value for entry in second]
    assert "IMDb" in [entry.label for entry in first]
    assert seen == ["/tmdb/show/1398/", "/tmdb/movie/278/"]  # 同一作品只请求一次

    source.update_config(api_key="other-key")
    source.ratings_for("tv", "1398")
    assert seen == ["/tmdb/show/1398/", "/tmdb/movie/278/", "/tmdb/show/1398/"]  # 换账户后缓存作废

    monkeypatch.setattr(mdblist_catalog, "RATINGS_CACHE_TTL_SECONDS", 0)
    source.ratings_for("tv", "1398")
    assert seen[-1] == "/tmdb/show/1398/" and len(seen) == 4  # 过期后重取


def test_mdblist_source_ratings_for_requires_api_key_and_propagates_errors() -> None:
    with pytest.raises(MDBListError, match="未配置"):
        _source(lambda request: httpx.Response(200, json={}), api_key="").ratings_for("movie", "278")

    failing = _source(lambda request: httpx.Response(429, json={"error": "x"}, headers={"Retry-After": "12"}))
    with pytest.raises(MDBListError, match="12 秒后重试") as info:
        failing.ratings_for("movie", "278")
    assert "secret-key" not in str(info.value)


# ---------- 片单源 ----------


def _source(handler, lists=(), image_base_url=None, api_key="secret-key"):
    return MDBListCatalogSource(
        MDBListClient(api_key, transport=httpx.MockTransport(handler)),
        lists,
        image_base_url=image_base_url,
    )


def test_mdblist_source_category_lists_official_trending_then_user_lists() -> None:
    source = _source(lambda request: httpx.Response(200, json=[]), ["https://mdblist.com/lists/snoak/imdb-top-250-movies", "bad", "garycrawfordgc/latest-tv-shows", "snoak/imdb-top-250-movies"])

    category = source.build_category()

    assert (category.type_id, category.type_name) == (CATEGORY_ID, "MDBList 片单")
    list_filter, type_filter = category.filters
    assert list_filter.key == "mdblist_list"
    assert [(option.name, option.value) for option in list_filter.options] == [
        ("官方趋势榜", OFFICIAL_TRENDING_VALUE),
        ("imdb top 250 movies (snoak)", "user:snoak/imdb-top-250-movies"),
        ("latest tv shows (garycrawfordgc)", "user:garycrawfordgc/latest-tv-shows"),
    ]
    assert [(option.name, option.value) for option in type_filter.options] == [("全部", "all"), ("电影", "movie"), ("剧集", "show")]


def test_mdblist_source_category_omits_list_filter_without_user_lists() -> None:
    category = _source(lambda request: httpx.Response(200, json=[])).build_category()

    assert [group.key for group in category.filters] == ["mdblist_type"]


def test_mdblist_source_walks_cursor_chain_and_caches_earlier_pages() -> None:
    seen_cursors: list[str] = []
    total_items = 3 * PAGE_SIZE  # 恰好三页,与页大小无关

    def handler(request: httpx.Request) -> httpx.Response:
        assert request.url.path == "/lists/official/trending/items"
        cursor = request.url.params.get("cursor", "")
        seen_cursors.append(cursor)
        page = {"": 1, "c2": 2, "c3": 3}[cursor]
        return httpx.Response(
            200,
            json=[_movie(page * 10 + index, f"片{page}-{index}", poster=f"https://image.tmdb.org/t/p/w200/p{page}.jpg", description=f"简介{page}") for index in range(PAGE_SIZE)],
            headers={"X-Total-Items": str(total_items), "X-Has-More": "true" if page < 3 else "false", **({"X-Next-Cursor": f"c{page + 1}"} if page < 3 else {})},
        )

    source = _source(handler, image_base_url=lambda: "https://mirror.example/t/p/w500")

    page1, total = source.load_items(1)
    page2, total2 = source.load_items(2)
    assert total == total2 == 3  # ceil(total_items / PAGE_SIZE)
    assert [item.vod_id for item in page1][:2] == ["tmdb:movie:10", "tmdb:movie:11"]
    assert page1[0].vod_pic == "https://mirror.example/t/p/w500/p1.jpg"
    assert page1[0].poster_candidates == ["https://mirror.example/t/p/w500/p1.jpg"]
    assert page1[0].vod_remarks == "TOP 1"
    assert page2[0].vod_remarks == f"TOP {PAGE_SIZE + 1}"
    assert page2[0].vod_year == "1994"
    assert page2[0].vod_content == "简介2"
    assert seen_cursors == ["", "c2"]

    # 回翻读缓存,不发请求
    again1, _ = source.load_items(1)
    assert [item.vod_id for item in again1] == [item.vod_id for item in page1]
    assert seen_cursors == ["", "c2"]

    # 再要最新页 = 刷新,沿该页自己的游标重取
    source.load_items(2)
    assert seen_cursors == ["", "c2", "c2"]

    # 再往后一页用最新页的 next_cursor
    page3, total3 = source.load_items(3)
    assert seen_cursors == ["", "c2", "c2", "c3"]
    assert total3 == 3
    assert page3[0].vod_remarks == f"TOP {2 * PAGE_SIZE + 1}"


def test_mdblist_source_unknown_total_grows_page_count_with_has_more() -> None:
    def handler(request: httpx.Request) -> httpx.Response:
        cursor = request.url.params.get("cursor", "")
        if not cursor:
            return httpx.Response(200, json=[_movie(1, "甲")], headers={"X-Has-More": "true", "X-Next-Cursor": "c2"})
        return httpx.Response(200, json=[_movie(2, "乙")], headers={"X-Has-More": "false"})

    source = _source(handler)

    assert source.load_items(1)[1] == 2
    assert source.load_items(2)[1] == 2
    assert source.load_items(2)[0][0].vod_name == "乙"


def test_mdblist_source_last_page_stops_without_refetching_first_page() -> None:
    seen_cursors: list[str] = []

    def handler(request: httpx.Request) -> httpx.Response:
        cursor = request.url.params.get("cursor", "")
        seen_cursors.append(cursor)
        if not cursor:
            return httpx.Response(200, json=[_movie(1, "甲")], headers={"X-Total-Items": "2", "X-Has-More": "true", "X-Next-Cursor": "c2"})
        return httpx.Response(200, json=[_movie(2, "乙")], headers={"X-Total-Items": "2", "X-Has-More": "false"})

    source = _source(handler)
    source.load_items(1)
    items, total = source.load_items(2)

    assert total == 1  # total 2 条 / 40 = 1 页
    assert [item.vod_name for item in items] == ["乙"]
    beyond, total_beyond = source.load_items(3)
    assert beyond == [] and total_beyond == 1
    assert seen_cursors == ["", "c2"]  # 游标耗尽后不再拉回第一页


def test_mdblist_source_filters_by_list_and_media_type() -> None:
    seen: list[str] = []

    def handler(request: httpx.Request) -> httpx.Response:
        seen.append(f"{request.url.path} mediatype={request.url.params.get('mediatype', '')} unified={request.url.params.get('unified', '')}")
        return httpx.Response(200, json=[])

    source = _source(handler, ["snoak/imdb-top-250-movies"])
    source.load_items(1, {"mdblist_list": "user:snoak/imdb-top-250-movies", "mdblist_type": "movie"})
    source.load_items(1, {"mdblist_type": "show"})

    assert seen == [
        "/lists/snoak/imdb-top-250-movies/items mediatype=movie unified=",
        "/lists/official/trending/items mediatype=show unified=",
    ]


def test_mdblist_source_rejects_injected_list_value() -> None:
    source = _source(lambda request: httpx.Response(200, json=[]))

    with pytest.raises(MDBListError, match="地址无效"):
        source.load_items(1, {"mdblist_list": "user:../admin?apikey=x"})


def test_mdblist_source_maps_ids_and_skips_unreliable_items() -> None:
    payload = [
        _movie(917496, "阴间大法师2", ids={"mdblist": "m917496", "imdb": "tt2049403", "tmdb": 917496}, poster="https://image.tmdb.org/t/p/w200/a.jpg", description=""),
        _show(224377, "最新剧集", imdb_id="tt1", poster="https://cdn.example/x.jpg"),
        {**_show(5, "无 ID 片名"), "id": None},
        {"mediatype": "season", "id": 7, "title": "季"},
        {"mediatype": "episode", "id": 8, "title": "集"},
        _movie(0, "零 ID"),
        _movie(12, ""),
        {"mediatype": "movie", "id": 13, "title_en": "Only English"},
        {"mediatype": "movie", "id": 14, "title": "外部图", "poster": "https://image.tmdb.org/t/p/original/b.jpg"},
    ]
    source = _source(lambda request: httpx.Response(200, json=payload))

    items, _ = source.load_items(1)

    assert [(item.vod_id, item.vod_name, item.vod_tag, item.type_name) for item in items] == [
        ("tmdb:movie:917496", "阴间大法师2", "movie", "电影"),
        ("tmdb:tv:224377", "最新剧集", "tv", "剧集"),
        ("tmdb:movie:13", "Only English", "movie", "电影"),
        ("tmdb:movie:14", "外部图", "movie", "电影"),
    ]
    assert items[0].vod_pic == "https://image.tmdb.org/t/p/w500/a.jpg"
    assert items[0].vod_content == "暂无简介"
    assert items[1].vod_pic == "https://cdn.example/x.jpg"
    # 名次按原始下标算,被跳过的条目也占位,和榜单顺序对齐
    assert [item.vod_remarks for item in items] == ["TOP 1", "TOP 2", "TOP 8", "TOP 9"]
    assert items[3].vod_pic == "https://image.tmdb.org/t/p/w500/b.jpg"


def test_mdblist_source_requires_api_key_and_rejects_when_cleared() -> None:
    source = _source(lambda request: httpx.Response(200, json=[]), api_key="")

    assert source.is_configured() is False
    with pytest.raises(MDBListError, match="未配置"):
        source.load_items(1)


def test_mdblist_source_update_config_clears_cached_pages() -> None:
    seen: list[str] = []

    def handler(request: httpx.Request) -> httpx.Response:
        seen.append(request.url.params.get("cursor", ""))
        return httpx.Response(200, json=[_movie(len(seen), "x")], headers={"X-Has-More": "true", "X-Next-Cursor": "c2"})

    source = _source(handler)
    source.load_items(2)
    assert seen == ["", "c2"]

    source.update_config(api_key="other-key", lists=["a/b"])

    assert source.is_configured() is True
    assert [(option.value) for option in source.build_category().filters[0].options][1] == "user:a/b"
    source.load_items(1)
    assert seen == ["", "c2", ""]


def test_mdblist_source_chains_are_isolated_per_filter_and_account() -> None:
    seen: list[tuple[str, str]] = []

    def handler(request: httpx.Request) -> httpx.Response:
        cursor = request.url.params.get("cursor", "")
        seen.append((request.url.params.get("mediatype", ""), cursor))
        return httpx.Response(200, json=[_movie(1, "x")], headers={"X-Has-More": "true", "X-Next-Cursor": "c2"})

    source = _source(handler)
    source.load_items(2)
    source.load_items(2, {"mdblist_type": "movie"})
    source.update_config(api_key="other-key")
    source.load_items(2)

    assert seen == [("", ""), ("", "c2"), ("movie", ""), ("movie", "c2"), ("", ""), ("", "c2")]


# ---------- 全球片单服务接入 ----------


def test_global_catalog_hides_mdblist_category_without_key() -> None:
    service = GlobalCatalogService(tmdb_api_key="k")
    service.configure_mdblist(api_key="", lists=["a/b"])

    assert service.mdblist_category() is None
    assert [category.type_id for category in GlobalCatalogController(service).load_categories()][-1] == "anime"


def test_global_catalog_appends_mdblist_category_when_configured() -> None:
    controller = GlobalCatalogController.from_config_tmdb_key("tmdb-key", mdblist_api_key="secret-key", mdblist_lists=["snoak/imdb-top-250-movies"])

    categories = controller.load_categories()

    assert [category.type_id for category in categories] == [
        "genre_rank", "movies", "variety", "trends", "platform", "top10", "anime", "mdblist",
    ]


def test_global_catalog_loads_mdblist_items_through_service() -> None:
    def handler(request: httpx.Request) -> httpx.Response:
        assert request.url.params["apikey"] == "secret-key"
        return httpx.Response(200, json=[_movie(278, "肖申克的救赎")], headers={"X-Total-Items": "250", "X-Has-More": "true", "X-Next-Cursor": "c2"})

    service = GlobalCatalogService(
        tmdb_api_key="tmdb-key",
        mdblist_source=_source(handler),
    )

    items, total = service.load_items(CATEGORY_ID, 1)

    assert total == -(-250 // PAGE_SIZE)  # IMDb Top 250 按页大小向上取整
    assert [(item.vod_id, item.vod_name, item.vod_remarks) for item in items] == [("tmdb:movie:278", "肖申克的救赎", "TOP 1")]


def test_global_catalog_mdblist_errors_become_plain_api_error_never_unauthorized() -> None:
    for status in (401, 403, 404, 429):
        service = GlobalCatalogService(
            tmdb_api_key="tmdb-key",
            mdblist_source=_source(lambda request, status=status: httpx.Response(status, json={"error": "x"})),
        )

        with pytest.raises(ApiError) as info:
            service.load_items(CATEGORY_ID, 1)

        assert not isinstance(info.value, UnauthorizedError)
        assert "secret-key" not in str(info.value)
        assert "api.mdblist.com" not in str(info.value)


def test_global_catalog_mdblist_unexpected_failure_is_reported_not_swallowed() -> None:
    class Broken:
        def is_configured(self) -> bool:
            return True

        def load_items(self, page, filters):
            raise RuntimeError("boom https://api.mdblist.com/x?apikey=secret-key")

    service = GlobalCatalogService(tmdb_api_key="tmdb-key", mdblist_source=Broken())

    with pytest.raises(ApiError, match="MDBList 片单加载失败") as info:
        service.load_items(CATEGORY_ID, 1)

    assert "secret-key" not in str(info.value)


def test_global_catalog_controller_update_mdblist_config_applies_live() -> None:
    controller = GlobalCatalogController.from_config_tmdb_key("tmdb-key")

    assert "mdblist" not in [category.type_id for category in controller.load_categories()]

    controller.update_mdblist_config(api_key="secret-key", lists=["a/b"])

    assert controller.load_categories()[-1].type_id == "mdblist"
    assert "mdblist" in [category.type_id for category in controller.load_categories()]
    controller.update_mdblist_config(api_key="", lists=[])
    assert "mdblist" not in [category.type_id for category in controller.load_categories()]


def test_global_catalog_controller_fake_service_without_mdblist_still_works() -> None:
    class FakeService:
        def load_items(self, category_id, page, filters=None):
            return [], 0

    controller = GlobalCatalogController(FakeService())

    assert [category.type_id for category in controller.load_categories()][-1] == "anime"
    controller.update_mdblist_config(api_key="secret-key", lists=[])  # 替身没有该方法也不报错
    assert controller.mdblist_source() is None


def test_global_catalog_controller_exposes_live_mdblist_source_for_detail_ratings() -> None:
    controller = GlobalCatalogController.from_config_tmdb_key("tmdb-key")

    # 详情控制器拿到的是取值方法而不是固定引用:启动时没配 key,之后在设置里配上也取得到同一个片单源
    assert controller.mdblist_source() is None
    controller.update_mdblist_config(api_key="secret-key", lists=["a/b"])
    source = controller.mdblist_source()

    assert isinstance(source, MDBListCatalogSource)
    assert source.is_configured() is True
    controller.update_mdblist_config(api_key="", lists=[])
    assert controller.mdblist_source() is source  # 同一个实例,key 清空后它自己报未配置
    assert source.is_configured() is False


def test_mdblist_card_detail_carries_multi_platform_ratings_end_to_end() -> None:
    """片单卡片 → 详情控制器:与 app.py 相同的接线方式(详情控制器拿 global catalog 的取值方法)。"""
    from atv_player.controllers.media_detail_controller import MediaDetailController
    from tests.test_media_detail_controller import FakeTMDBClient

    catalog = GlobalCatalogController.from_config_tmdb_key("tmdb-key")
    detail = MediaDetailController(client=FakeTMDBClient(), mdblist_ratings=catalog.mdblist_source)

    # 启动时没配 key:详情照常打开,只是没有多平台评分
    plain = detail.load_from_vod(VodItem(vod_id="tmdb:movie:550", vod_name="搏击俱乐部"), mdblist_ratings=True)
    assert [(entry.label, entry.value) for entry in plain.metadata_bundle.merged_snapshot.ratings] == [("TMDB", "8.4")]

    service = GlobalCatalogService(tmdb_api_key="tmdb-key", mdblist_source=_source(lambda request: httpx.Response(200, json=_SHAWSHANK_DETAIL)))
    catalog._service = service
    catalog.update_mdblist_config(api_key="secret-key", lists=[])

    rated = detail.load_from_vod(VodItem(vod_id="tmdb:movie:550", vod_name="搏击俱乐部"), mdblist_ratings=True)

    strip = [f"{entry.label} {entry.value}" for entry in rated.metadata_bundle.merged_snapshot.ratings]
    assert strip == ["TMDB 8.4", "IMDb 9.3", "烂番茄影评人 89%", "烂番茄观众 98%", "Metacritic 82", "Letterboxd 4.6/5", "Trakt 91%", "Roger Ebert 3.5/4", "MDBList 89"]
