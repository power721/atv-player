"""MDBList 只读 API 客户端。

只请求 ``https://api.mdblist.com`` 的账户校验、片单条目和单片详情;密钥按官方要求走查询参数
``apikey``,消耗用户自己的配额。片单条目按 ``cursor`` 向后翻页,有两种响应形态:
分组响应是对象(``movies``/``shows``/``pagination``,游标在 ``pagination.next_cursor``),
混排响应(``unified=true``)是顶层数组,游标与总数只能在响应头
``X-Next-Cursor``/``X-Has-More``/``X-Total-Items`` 里取。

失败一律转成 ``MDBListError``:消息是给用户看的提示,不带 URL——查询串里有 apikey,
httpx 异常文本会把它带出来,所以这里不透传原始异常。
"""

from __future__ import annotations

import logging
from collections.abc import Callable
from dataclasses import dataclass, field
from typing import Any

import httpx

from atv_player.network_proxy import ProxyDecider, build_httpx_kwargs_for_url

logger = logging.getLogger(__name__)

OFFICIAL_API_BASE = "https://api.mdblist.com"
OFFICIAL_TRENDING_PATH = "/lists/official/trending/items"

_TRUTHY = {"1", "true", "yes"}


class MDBListError(RuntimeError):
    def __init__(self, message: str, status_code: int = 0) -> None:
        super().__init__(message)
        self.message = message
        self.status_code = status_code


@dataclass(slots=True)
class MDBListPage:
    items: list[dict[str, Any]] = field(default_factory=list)
    next_cursor: str = ""
    has_more: bool = False
    total_items: int | None = None


@dataclass(slots=True)
class MDBListAccount:
    username: str = ""
    plan: str = ""
    rate_limit_remaining: int | None = None


def _header(response: httpx.Response, name: str) -> str:
    return str(response.headers.get(name) or "").strip()


def _header_flag(response: httpx.Response, name: str) -> bool | None:
    value = _header(response, name).lower()
    if not value:
        return None
    return value in _TRUTHY


def _as_flag(value: object) -> bool | None:
    if isinstance(value, bool):
        return value
    if isinstance(value, int | float):
        return value > 0
    text = str(value or "").strip().lower()
    if not text:
        return None
    return text in _TRUTHY


def _as_int(value: object) -> int | None:
    if isinstance(value, bool):
        return None
    if isinstance(value, int):
        return value
    text = str(value or "").strip()
    return int(text) if text.isdigit() else None


def _error_message(response: httpx.Response) -> str:
    status = response.status_code
    if status == 401:
        return "MDBList 密钥无效或已过期,请在高级设置中检查"
    if status == 403:
        return "MDBList 拒绝访问:密钥无效、账户受限,或该内容需要更高权限"
    if status == 404:
        return "MDBList 片单不存在,请检查片单地址"
    if status == 429:
        retry_after = _header(response, "Retry-After")
        if retry_after.isdigit():
            return f"MDBList 请求过于频繁,请 {retry_after} 秒后重试"
        return "MDBList 请求过于频繁或今日配额已用完,请稍后重试"
    if status >= 500:
        return f"MDBList 服务暂时不可用({status})"
    return f"MDBList 请求失败({status})"


class MDBListClient:
    def __init__(
        self,
        api_key: str = "",
        *,
        base_url: str = OFFICIAL_API_BASE,
        transport: httpx.BaseTransport | None = None,
        proxy_decider: ProxyDecider | None = None,
        client_factory: Callable[..., httpx.Client] = httpx.Client,
    ) -> None:
        self._api_key = str(api_key or "").strip()
        self._base_url = str(base_url or OFFICIAL_API_BASE).rstrip("/")
        client_kwargs: dict[str, Any] = dict(
            base_url=self._base_url,
            transport=transport,
            timeout=20.0,
        )
        client_kwargs.update(build_httpx_kwargs_for_url(proxy_decider, self._base_url))
        self._client = client_factory(**client_kwargs)

    @property
    def api_key(self) -> str:
        return self._api_key

    def set_api_key(self, api_key: str) -> None:
        self._api_key = str(api_key or "").strip()

    def close(self) -> None:
        close = getattr(self._client, "close", None)
        if callable(close):
            close()

    def _get(
        self,
        path: str,
        params: dict[str, object],
        *,
        not_found_message: str = "MDBList 片单不存在,请检查片单地址",
    ) -> httpx.Response:
        query = {key: value for key, value in params.items() if value not in ("", None)}
        if self._api_key:
            query["apikey"] = self._api_key
        try:
            response = self._client.get(path, params=query, headers={"Accept": "application/json"})
        except httpx.TimeoutException:
            raise MDBListError("连接 MDBList 超时,请检查网络或代理设置") from None
        except httpx.HTTPError:
            raise MDBListError("无法连接 MDBList,请检查网络或代理设置") from None
        logger.debug("mdblist GET %s -> %s", path, response.status_code)
        if response.status_code == 404:
            raise MDBListError(not_found_message, 404)
        if response.status_code >= 400:
            raise MDBListError(_error_message(response), response.status_code)
        return response

    def _json(self, response: httpx.Response) -> object:
        try:
            return response.json()
        except ValueError:
            raise MDBListError("MDBList 返回了无法解析的数据") from None

    def get_user(self) -> MDBListAccount:
        """校验密钥并取账户概况;``rate_limit_remaining`` 来自响应头,没有就不报。"""
        response = self._get("/user", {})
        payload = self._json(response)
        data = payload if isinstance(payload, dict) else {}
        return MDBListAccount(
            username=str(data.get("username") or data.get("name") or "").strip(),
            plan=str(data.get("plan") or "").strip(),
            rate_limit_remaining=_as_int(_header(response, "X-RateLimit-Remaining")),
        )

    def list_items(
        self,
        path: str,
        *,
        cursor: str = "",
        limit: int = 40,
        mediatype: str = "",
        lang: str = "zh-CN",
        append_to_response: str = "poster,description",
    ) -> MDBListPage:
        """按游标取一页片单条目。``mediatype`` 为空时用 ``unified=true`` 混排电影与剧集,
        否则限定 ``movie``/``show``;``sort=rank`` 保持榜单原有顺序。"""
        mediatype = str(mediatype or "").strip().lower()
        params: dict[str, object] = {
            "limit": max(1, int(limit)),
            "lang": lang,
            "sort": "rank",
            "append_to_response": append_to_response,
        }
        if cursor:
            params["cursor"] = cursor
        if mediatype in {"movie", "show"}:
            params["mediatype"] = mediatype
        else:
            params["unified"] = "true"
        response = self._get(path, params)
        payload = self._json(response)
        if isinstance(payload, list):
            next_cursor = _header(response, "X-Next-Cursor")
            header_more = _header_flag(response, "X-Has-More")
            return MDBListPage(
                items=[item for item in payload if isinstance(item, dict)],
                next_cursor=next_cursor,
                has_more=bool(next_cursor) if header_more is None else header_more,
                total_items=_as_int(_header(response, "X-Total-Items")),
            )
        if isinstance(payload, dict):
            items: list[dict[str, Any]] = []
            for group, group_type in (("movies", "movie"), ("shows", "show")):
                group_items = payload.get(group)
                for item in group_items if isinstance(group_items, list) else []:
                    if isinstance(item, dict):
                        if not str(item.get("mediatype") or "").strip():
                            item = {**item, "mediatype": group_type}
                        items.append(item)
            pagination = payload.get("pagination") if isinstance(payload.get("pagination"), dict) else {}
            next_cursor = str(pagination.get("next_cursor") or "").strip()
            flag = _as_flag(pagination.get("has_more"))
            return MDBListPage(
                items=items,
                next_cursor=next_cursor,
                has_more=bool(next_cursor) if flag is None else flag,
                total_items=_as_int(pagination.get("total")),
            )
        raise MDBListError("MDBList 返回了无法识别的数据")

    def get_media_detail(self, media_type: str, tmdb_id: str, *, lang: str = "zh-CN") -> dict[str, Any]:
        """按 TMDB ID 取单片详情(``/tmdb/{movie|show}/{id}/``):多平台评分在 ``ratings``,
        MDBList 自己的分数在顶层 ``score``。MDBList 把剧集叫 ``show``,这里接受 ``tv``。"""
        mediatype = "movie" if str(media_type or "").strip().lower() in {"movie", "film"} else "show"
        tmdb_text = str(tmdb_id or "").strip()
        if not (tmdb_text.isdigit() and int(tmdb_text) > 0):
            raise MDBListError("MDBList 条目缺少 TMDB ID")
        response = self._get(
            f"/tmdb/{mediatype}/{tmdb_text}/",
            {"lang": lang},
            not_found_message="MDBList 没有这部作品的信息",
        )
        payload = self._json(response)
        if not isinstance(payload, dict):
            raise MDBListError("MDBList 返回了无法识别的数据")
        return payload
