from __future__ import annotations

from atv_player.controllers.browse_controller import _map_vod_item
from atv_player.controllers.douban_controller import _map_category, _map_item
from atv_player.controllers.pagination import page_count_from_payload, page_count_from_total
from atv_player.models import DoubanCategory, OpenPlayerRequest, PlayItem, VodItem


def _looks_like_stream_url(value: str) -> bool:
    candidate = value.strip().lower()
    return candidate.startswith(
        (
            "http://",
            "https://",
            "rtmp://",
            "rtmps://",
            "rtsp://",
            "udp://",
            "mms://",
        )
    ) or any(candidate.endswith(ext) or f"{ext}?" in candidate for ext in (".m3u8", ".flv", ".mp4"))


def _parse_live_playlist(vod_play_from: str, vod_play_url: str) -> list[PlayItem]:
    playlist: list[PlayItem] = []
    route_names = [name.strip() for name in (vod_play_from or "").split("$$$")]
    route_groups = (vod_play_url or "").split("$$$")
    for group_index, raw_group in enumerate(route_groups):
        route_name = route_names[group_index] if group_index < len(route_names) else ""
        for raw_chunk in raw_group.split("#"):
            chunk = raw_chunk.strip()
            if not chunk:
                continue
            title, separator, value = chunk.partition("$")
            if not separator:
                title = chunk
                value = chunk
            title = title.strip() or value.strip() or f"线路 {len(playlist) + 1}"
            if route_name:
                title = f"{route_name} | {title}"
            value = value.strip()
            playlist.append(
                PlayItem(
                    title=title,
                    url=value if _looks_like_stream_url(value) else "",
                    vod_id="" if _looks_like_stream_url(value) else value,
                    index=len(playlist),
                )
            )
    return playlist


class LiveController:
    _PAGE_SIZE = 30
    uses_page_count_for_pagination = True

    def __init__(self, api_client, custom_live_service=None) -> None:
        self._api_client = api_client
        self._custom_live_service = custom_live_service

    def load_categories(self) -> list[DoubanCategory]:
        payload = self._api_client.list_live_categories()
        categories = [_map_category(item) for item in payload.get("class", [])]
        categories = [category for category in categories if category.type_id != "0"]
        custom_categories: list[DoubanCategory] = []
        if self._custom_live_service is not None:
            custom_categories = list(self._custom_live_service.load_categories())
        return [DoubanCategory(type_id="0", type_name="推荐"), *categories, *custom_categories]

    def _map_live_items(self, payload: dict) -> list[VodItem]:
        return [_map_item(item) for item in payload.get("list", [])]

    def load_items(
        self,
        category_id: str,
        page: int,
        filters: dict[str, str] | None = None,
    ) -> tuple[list[VodItem], int]:
        if category_id.startswith("custom:") and self._custom_live_service is not None:
            items, total = self._custom_live_service.load_items(category_id, page)
            return items, page_count_from_total(total, page_size=self._PAGE_SIZE)
        payload = self._api_client.list_live_items(category_id, page=page)
        items = self._map_live_items(payload)
        page_count = page_count_from_payload(payload, fallback_total=len(items), page_size=self._PAGE_SIZE)
        return items, page_count

    def load_folder_items(self, vod_id: str, page: int = 1) -> tuple[list[VodItem], int]:
        if vod_id.startswith("custom-folder:") and self._custom_live_service is not None:
            items, total = self._custom_live_service.load_folder_items(vod_id)
            return items, page_count_from_total(total, page_size=self._PAGE_SIZE)
        payload = self._api_client.list_live_items(vod_id, page=page)
        items = self._map_live_items(payload)
        page_count = page_count_from_payload(payload, fallback_total=len(items), page_size=self._PAGE_SIZE)
        return items, page_count

    def _build_playlist(self, detail: VodItem) -> list[PlayItem]:
        detail_items = [item for item in detail.items if item.url.strip()]
        if detail_items:
            return [
                PlayItem(
                    title=item.title or f"线路 {index + 1}",
                    url=item.url,
                    vod_id=item.vod_id,
                    index=index,
                    headers=dict(item.headers),
                )
                for index, item in enumerate(detail_items)
            ]
        return [item for item in _parse_live_playlist(detail.vod_play_from, detail.vod_play_url) if item.url]

    def build_request(self, vod_id: str) -> OpenPlayerRequest:
        if vod_id.startswith("custom-channel:") and self._custom_live_service is not None:
            return self._custom_live_service.build_request(vod_id)
        payload = self._api_client.get_live_detail(vod_id)
        detail = _map_vod_item(payload["list"][0])
        detail.detail_style = "live"
        playlist = self._build_playlist(detail)
        if not playlist:
            raise ValueError(f"没有可播放的项目: {detail.vod_name}")
        return OpenPlayerRequest(
            vod=detail,
            playlist=playlist,
            clicked_index=0,
            source_kind="live",
            source_mode="detail",
            source_vod_id=detail.vod_id,
            use_local_history=False,
        )

    def build_tv_source_request(self, source_id: int, channel_id: str = "") -> OpenPlayerRequest:
        if self._custom_live_service is None:
            raise ValueError("没有配置自定义直播源")
        return self._custom_live_service.build_tv_source_request(source_id, channel_id)
