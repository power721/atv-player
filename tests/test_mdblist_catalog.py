import httpx
import pytest

from atv_player.api import ApiError, UnauthorizedError
from atv_player.controllers.global_catalog_controller import GlobalCatalogController, GlobalCatalogService
from atv_player.controllers.mdblist_catalog import (
    CATEGORY_ID,
    OFFICIAL_TRENDING_VALUE,
    PAGE_SIZE,
    MDBListCatalogSource,
    parse_mdblist_list_ref,
)
from atv_player.metadata.mdblist_client import MDBListClient, MDBListError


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

    def handler(request: httpx.Request) -> httpx.Response:
        assert request.url.path == "/lists/official/trending/items"
        cursor = request.url.params.get("cursor", "")
        seen_cursors.append(cursor)
        page = {"": 1, "c2": 2, "c3": 3}[cursor]
        return httpx.Response(
            200,
            json=[_movie(page * 10 + index, f"片{page}-{index}", poster=f"https://image.tmdb.org/t/p/w200/p{page}.jpg", description=f"简介{page}") for index in range(PAGE_SIZE)],
            headers={"X-Total-Items": "100", "X-Has-More": "true" if page < 3 else "false", **({"X-Next-Cursor": f"c{page + 1}"} if page < 3 else {})},
        )

    source = _source(handler, image_base_url=lambda: "https://mirror.example/t/p/w500")

    page1, total = source.load_items(1)
    page2, total2 = source.load_items(2)
    assert total == total2 == 3  # ceil(100 / 40)
    assert [item.vod_id for item in page1][:2] == ["tmdb:movie:10", "tmdb:movie:11"]
    assert page1[0].vod_pic == "https://mirror.example/t/p/w500/p1.jpg"
    assert page1[0].poster_candidates == ["https://mirror.example/t/p/w500/p1.jpg"]
    assert page1[0].vod_remarks == "TOP 1"
    assert page2[0].vod_remarks == "TOP 41"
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
    assert page3[0].vod_remarks == "TOP 81"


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

    assert total == 7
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
