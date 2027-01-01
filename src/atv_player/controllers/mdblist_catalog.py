"""「全球片单」的 MDBList 分类:官方趋势榜 + 用户配置的片单,首版只读。

MDBList 条目自带 TMDB ID,这里直接产出 ``tmdb:{movie|tv}:{id}``,点击沿用 TMDB 详情,
再由用户选「搜索播放」或「加入追更」。条目按游标翻页,而海报网格只认页码与总页数,
所以每个(账户、片单、类型)各存一条游标链:已取过的页直接回放缓存,只有最新一页
重取(刷新),再往后用上一页的 ``next_cursor``;总数未知时总页数按「最新页 + 有无下一游标」
给,保证「下一页」按钮可用性正确。
"""

from __future__ import annotations

import hashlib
import re
import threading
from collections.abc import Callable, Iterable
from dataclasses import dataclass, field
from urllib.parse import urlparse

from atv_player.metadata.mdblist_client import (
    OFFICIAL_TRENDING_PATH,
    MDBListClient,
    MDBListError,
)
from atv_player.models import CategoryFilter, CategoryFilterOption, DoubanCategory, VodItem

CATEGORY_ID = "mdblist"
CATEGORY_NAME = "MDBList 片单"
OFFICIAL_TRENDING_VALUE = "official:trending"
USER_LIST_VALUE_PREFIX = "user:"
LIST_FILTER_KEY = "mdblist_list"
MEDIA_TYPE_FILTER_KEY = "mdblist_type"
#: 列表条数上限 1000;40 条一页与海报网格每行 6 张配比合适,且一页只花 1 次配额。
PAGE_SIZE = 40
REQUEST_LANGUAGE = "zh-CN"
OFFICIAL_IMAGE_BASE_URL = "https://image.tmdb.org/t/p/w500"

_SEGMENT_PATTERN = re.compile(r"^[A-Za-z0-9][A-Za-z0-9._~-]*$")
_LIST_URL_PATTERN = re.compile(r"^/lists/([A-Za-z0-9][A-Za-z0-9._~-]*)/([A-Za-z0-9][A-Za-z0-9._~-]*)/?$")
_TMDB_IMAGE_HOSTS = {"image.tmdb.org", "media.themoviedb.org"}
_MEDIA_TYPE_VALUES = {"movie": "movie", "show": "show"}


def parse_mdblist_list_ref(value: object) -> tuple[str, str] | None:
    """片单地址 → (用户名, 短名)。接受链接 ``https://mdblist.com/lists/{user}/{slug}``
    (查询串丢弃,只取路径两段)或裸的 ``{user}/{slug}``;两段只允许 URL 安全字符,
    防止拼进请求路径。"""
    text = str(value or "").strip()
    if not text:
        return None
    # 裸写法 user/slug 只有一个斜杠;两个及以上(或带协议/根斜杠)一律当链接解析
    if "://" in text or text.startswith(("/", "www.")) or text.count("/") >= 2:
        match = _LIST_URL_PATTERN.match(urlparse(text if "://" in text else f"https://{text}").path)
        if match is None:
            return None
        username, slug = match.group(1), match.group(2)
    else:
        parts = text.strip("/").split("/")
        if len(parts) != 2:
            return None
        username, slug = parts
    if not (_SEGMENT_PATTERN.match(username) and _SEGMENT_PATTERN.match(slug)):
        return None
    return username, slug


def mdblist_list_label(username: str, slug: str) -> str:
    return f"{slug.replace('-', ' ').replace('_', ' ')} ({username})"


@dataclass(slots=True)
class _CursorChain:
    pages: dict[int, list[VodItem]] = field(default_factory=dict)
    cursors: dict[int, str] = field(default_factory=dict)
    next_cursor: str = ""
    has_more: bool = False
    total_items: int | None = None


class MDBListCatalogSource:
    def __init__(
        self,
        client: MDBListClient,
        lists: Iterable[str] = (),
        *,
        image_base_url: Callable[[], str] | None = None,
    ) -> None:
        self._client = client
        self._lists = [str(item or "").strip() for item in lists if str(item or "").strip()]
        self._image_base_url = image_base_url or (lambda: OFFICIAL_IMAGE_BASE_URL)
        self._chains: dict[tuple[str, str, str, str, int], _CursorChain] = {}
        self._lock = threading.Lock()

    def is_configured(self) -> bool:
        return bool(self._client.api_key)

    def update_config(self, *, api_key: str | None = None, lists: Iterable[str] | None = None) -> None:
        """账户或片单变了:换 key、换片单并清空游标链(旧游标对新账户/新片单没有意义)。"""
        with self._lock:
            if api_key is not None:
                self._client.set_api_key(api_key)
            if lists is not None:
                self._lists = [str(item or "").strip() for item in lists if str(item or "").strip()]
            self._chains.clear()

    def user_lists(self) -> list[tuple[str, str]]:
        parsed: list[tuple[str, str]] = []
        for raw in self._lists:
            ref = parse_mdblist_list_ref(raw)
            if ref is not None and ref not in parsed:
                parsed.append(ref)
        return parsed

    def build_category(self) -> DoubanCategory:
        user_lists = self.user_lists()
        filters: list[CategoryFilter] = []
        if user_lists:
            filters.append(
                CategoryFilter(
                    key=LIST_FILTER_KEY,
                    name="选择片单",
                    options=[
                        CategoryFilterOption(name="官方趋势榜", value=OFFICIAL_TRENDING_VALUE),
                        *[
                            CategoryFilterOption(
                                name=mdblist_list_label(username, slug),
                                value=f"{USER_LIST_VALUE_PREFIX}{username}/{slug}",
                            )
                            for username, slug in user_lists
                        ],
                    ],
                )
            )
        filters.append(
            CategoryFilter(
                key=MEDIA_TYPE_FILTER_KEY,
                name="影视类型",
                options=[
                    CategoryFilterOption(name="全部", value="all"),
                    CategoryFilterOption(name="电影", value="movie"),
                    CategoryFilterOption(name="剧集", value="show"),
                ],
            )
        )
        return DoubanCategory(type_id=CATEGORY_ID, type_name=CATEGORY_NAME, filters=filters)

    def load_items(self, page: int, filters: dict[str, str] | None = None) -> tuple[list[VodItem], int]:
        """返回 (当前页条目, 总页数);失败抛 ``MDBListError``。"""
        if not self.is_configured():
            raise MDBListError("未配置 MDBList API Key")
        filters = dict(filters or {})
        page = max(int(page or 1), 1)
        list_ref = str(filters.get(LIST_FILTER_KEY) or "").strip() or OFFICIAL_TRENDING_VALUE
        path = self._resolve_path(list_ref)
        mediatype = _MEDIA_TYPE_VALUES.get(str(filters.get(MEDIA_TYPE_FILTER_KEY) or "").strip(), "")
        with self._lock:
            chain = self._chain_for(list_ref, mediatype)
            latest = max(chain.pages, default=0)
            if page < latest:
                return list(chain.pages[page]), self._total_pages(chain)
            if page == latest:
                # 最新页再要一次就是刷新:沿这一页自己的游标重取
                self._fetch(chain, page, chain.cursors.get(page, ""), path, mediatype)
            else:
                current = latest
                while current < page:
                    cursor = "" if current == 0 else chain.next_cursor
                    if current > 0 and not cursor:
                        break
                    current += 1
                    self._fetch(chain, current, cursor, path, mediatype)
            return list(chain.pages.get(page, [])), self._total_pages(chain)

    def close(self) -> None:
        self._client.close()

    def _chain_for(self, list_ref: str, mediatype: str) -> _CursorChain:
        key = (
            hashlib.sha256(self._client.api_key.encode()).hexdigest()[:12],
            list_ref,
            mediatype,
            REQUEST_LANGUAGE,
            PAGE_SIZE,
        )
        chain = self._chains.get(key)
        if chain is None:
            chain = _CursorChain()
            self._chains[key] = chain
        return chain

    def _fetch(self, chain: _CursorChain, page: int, cursor: str, path: str, mediatype: str) -> None:
        result = self._client.list_items(path, cursor=cursor, limit=PAGE_SIZE, mediatype=mediatype)
        offset = (page - 1) * PAGE_SIZE
        items: list[VodItem] = []
        for index, raw in enumerate(result.items):
            item = self._map_item(raw, position=offset + index + 1)
            if item is not None:
                items.append(item)
        chain.pages[page] = items
        chain.cursors[page] = cursor
        chain.next_cursor = result.next_cursor
        chain.has_more = result.has_more
        if result.total_items is not None:
            chain.total_items = result.total_items

    @staticmethod
    def _total_pages(chain: _CursorChain) -> int:
        latest = max(chain.pages, default=0)
        if chain.total_items is not None:
            return max(1, -(-chain.total_items // PAGE_SIZE))
        return max(1, latest + (1 if chain.has_more else 0))

    @staticmethod
    def _resolve_path(list_ref: str) -> str:
        if list_ref == OFFICIAL_TRENDING_VALUE:
            return OFFICIAL_TRENDING_PATH
        ref = parse_mdblist_list_ref(list_ref.removeprefix(USER_LIST_VALUE_PREFIX))
        if ref is None:
            raise MDBListError("MDBList 片单地址无效,请检查片单地址")
        return f"/lists/{ref[0]}/{ref[1]}/items"

    def _map_item(self, item: dict[str, object], *, position: int) -> VodItem | None:
        mediatype = str(item.get("mediatype") or "").strip().lower()
        catalog_type = {"movie": "movie", "show": "tv"}.get(mediatype)
        if catalog_type is None:
            return None
        ids = item.get("ids") if isinstance(item.get("ids"), dict) else {}
        tmdb_id = _positive_int_text(ids.get("tmdb")) or _positive_int_text(item.get("id"))
        if not tmdb_id:
            return None
        title = str(item.get("title") or item.get("title_en") or "").strip()
        if not title:
            return None
        poster = self._poster_url(str(item.get("poster") or "").strip())
        description = str(item.get("description") or "").strip()
        return VodItem(
            vod_id=f"tmdb:{catalog_type}:{tmdb_id}",
            vod_name=title,
            vod_pic=poster,
            poster_candidates=[poster] if poster else [],
            vod_remarks=f"TOP {position}",
            vod_year=_year_text(item.get("release_year")),
            vod_content=description or "暂无简介",
            type_name="电影" if catalog_type == "movie" else "剧集",
            vod_tag=catalog_type,
        )

    def _poster_url(self, url: str) -> str:
        """MDBList 给的是 image.tmdb.org 整链(w200);换成 TMDB 镜像池的 w500 地址,
        其它图床原样保留。"""
        if not url:
            return ""
        parsed = urlparse(url)
        if (parsed.hostname or "") in _TMDB_IMAGE_HOSTS and "/t/p/" in parsed.path:
            tail = parsed.path.split("/t/p/", 1)[1]
            path = tail.split("/", 1)[1] if "/" in tail else tail
            return f"{self._image_base_url().rstrip('/')}/{path.lstrip('/')}"
        return url


def _positive_int_text(value: object) -> str:
    if isinstance(value, bool):
        return ""
    text = str(value or "").strip()
    return text if text.isdigit() and int(text) > 0 else ""


def _year_text(value: object) -> str:
    if isinstance(value, bool):
        return ""
    text = str(value or "").strip()
    return text if re.fullmatch(r"\d{4}", text) else ""
