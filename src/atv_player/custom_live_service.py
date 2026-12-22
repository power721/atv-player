from __future__ import annotations

import time
from dataclasses import dataclass, field
from pathlib import Path
from typing import Protocol

from atv_player.live_playlist_parser import parse_live_playlist
from atv_player.m3u_parser import ParsedChannel, ParsedGroup, ParsedPlaylist
from atv_player.models import (
    DoubanCategory,
    LiveChannelLine,
    OpenPlayerRequest,
    PlayItem,
    VodItem,
)


class _HttpTextClient(Protocol):
    def get_text(self, url: str) -> str:
        ...


@dataclass(slots=True)
class _MergedChannelLine:
    url: str
    headers: dict[str, str] = field(default_factory=dict)
    logo_url: str = ""


@dataclass(slots=True)
class _MergedChannelView:
    source_id: int
    channel_id: str
    group_key: str
    channel_name: str
    group_name: str = ""
    logo_url: str = ""
    lines: list[_MergedChannelLine] = field(default_factory=list)


def parse_custom_channel_vod_id(vod_id: str) -> tuple[int, str] | None:
    """Split custom-channel:<source id>:<channel id> into (source id, channel id); None for other ids."""
    prefix, _, remainder = str(vod_id or "").partition(":")
    if prefix != "custom-channel" or not remainder:
        return None
    source_id_text, _, channel_id = remainder.partition(":")
    if not source_id_text.isdigit() or not channel_id:
        return None
    return int(source_id_text), channel_id


def _distinct_lines(lines: list[_MergedChannelLine]) -> list[LiveChannelLine]:
    """频道的线路转成播放项上的线路表, 丢掉地址和请求头都与前面重复的。"""
    distinct: list[LiveChannelLine] = []
    seen: set[tuple[str, tuple[tuple[str, str], ...]]] = set()
    for line in lines:
        url = str(line.url or "").strip()
        if not url:
            continue
        headers = dict(line.headers)
        key = (url, tuple(sorted(headers.items())))
        if key in seen:
            continue
        seen.add(key)
        distinct.append(LiveChannelLine(url=url, headers=headers))
    return distinct


class CustomLiveService:
    _DEFAULT_POSTER_PATH = Path(__file__).resolve().parent / "icons" / "live.png"

    def __init__(self, repository, http_client: _HttpTextClient, epg_service=None) -> None:
        self._repository = repository
        self._http_client = http_client
        self._epg_service = epg_service

    def list_sources(self):
        return self._repository.list_sources()

    def add_remote_source(self, url: str, display_name: str):
        return self._repository.add_source("remote", url, display_name)

    def add_local_source(self, path: str, display_name: str):
        return self._repository.add_source("local", path, display_name)

    def add_manual_source(self, display_name: str):
        return self._repository.add_source("manual", "", display_name)

    def rename_source(self, source_id: int, display_name: str) -> None:
        source = self._repository.get_source(source_id)
        self._repository.update_source(
            source.id,
            display_name=display_name,
            enabled=source.enabled,
            source_value=source.source_value,
            cache_text=source.cache_text,
            last_error=source.last_error,
            last_refreshed_at=source.last_refreshed_at,
        )

    def delete_source(self, source_id: int) -> None:
        self._repository.delete_source(source_id)

    def load_epg_config(self):
        if self._epg_service is None:
            raise RuntimeError("缺少 EPG 服务")
        return self._epg_service.load_config()

    def save_epg_url(self, epg_url: str) -> None:
        if self._epg_service is None:
            raise RuntimeError("缺少 EPG 服务")
        self._epg_service.save_url(epg_url)

    def refresh_epg(self) -> None:
        if self._epg_service is None:
            raise RuntimeError("缺少 EPG 服务")
        self._epg_service.refresh()

    def set_source_enabled(self, source_id: int, enabled: bool) -> None:
        self._repository.set_source_enabled(source_id, enabled)

    def move_source(self, source_id: int, direction: int) -> None:
        self._repository.move_source(source_id, direction)

    def list_manual_entries(self, source_id: int):
        return self._repository.list_manual_entries(source_id)

    def add_manual_entry(
        self,
        source_id: int,
        *,
        group_name: str,
        channel_name: str,
        stream_url: str,
        logo_url: str = "",
    ):
        return self._repository.add_manual_entry(
            source_id,
            group_name=group_name,
            channel_name=channel_name,
            stream_url=stream_url,
            logo_url=logo_url,
        )

    def update_manual_entry(
        self,
        entry_id: int,
        *,
        group_name: str,
        channel_name: str,
        stream_url: str,
        logo_url: str = "",
    ) -> None:
        self._repository.update_manual_entry(
            entry_id,
            group_name=group_name,
            channel_name=channel_name,
            stream_url=stream_url,
            logo_url=logo_url,
        )

    def delete_manual_entry(self, entry_id: int) -> None:
        self._repository.delete_manual_entry(entry_id)

    def move_manual_entry(self, entry_id: int, direction: int) -> None:
        self._repository.move_manual_entry(entry_id, direction)

    def load_categories(self) -> list[DoubanCategory]:
        return [
            DoubanCategory(type_id=f"custom:{item.id}", type_name=item.display_name)
            for item in self._repository.list_sources()
            if item.enabled
        ]

    def load_items(self, category_id: str, page: int) -> tuple[list[VodItem], int]:
        del page
        source_id = int(category_id.split(":", 1)[1])
        source = self._repository.get_source(source_id)
        playlist = self._load_playlist(source)
        if playlist.groups:
            items = [
                VodItem(
                    vod_id=f"custom-folder:{source.id}:{group.key}",
                    vod_name=group.name,
                    vod_tag="folder",
                )
                for group in playlist.groups
            ]
            return items, len(items)
        merged_channels = self._merge_channels(source.id, "", playlist.ungrouped_channels)
        items = [
            VodItem(
                vod_id=f"custom-channel:{source.id}:{channel.channel_id}",
                vod_name=channel.channel_name,
                vod_tag="file",
                vod_pic=self._resolve_channel_poster(channel),
            )
            for channel in merged_channels
        ]
        return items, len(items)

    def load_folder_items(self, vod_id: str) -> tuple[list[VodItem], int]:
        _prefix, source_id_text, group_key = vod_id.split(":", 2)
        source = self._repository.get_source(int(source_id_text))
        playlist = self._load_playlist(source)
        group = next(item for item in playlist.groups if item.key == group_key)
        merged_channels = self._merge_channels(source.id, group.key, group.channels)
        items = [
            VodItem(
                vod_id=f"custom-channel:{source.id}:{channel.channel_id}",
                vod_name=channel.channel_name,
                vod_tag="file",
                vod_pic=self._resolve_channel_poster(channel),
            )
            for channel in merged_channels
        ]
        return items, len(items)

    def build_request(self, vod_id: str) -> OpenPlayerRequest:
        _prefix, source_id_text, channel_key = vod_id.split(":", 2)
        source = self._repository.get_source(int(source_id_text))
        playlist = self._load_playlist(source)
        for view in self._iter_merged_channel_views(source.id, playlist):
            if view.channel_id == channel_key:
                return self._build_request_from_channel(view)
        raise ValueError(f"没有可播放的项目: {vod_id}")

    def build_tv_source_request(self, source_id: int, channel_id: str = "") -> OpenPlayerRequest:
        """Build a TV channel list while parsing the source only once.

        channel_id 是源里存在的频道时从它起播(vod 与 clicked_index 都对准它), 否则起播第一个频道。
        """
        source = self._repository.get_source(source_id)
        playlist = self._load_playlist(source)
        views = [
            view
            for view in self._iter_merged_channel_views(source.id, playlist)
            if any(str(line.url or "").strip() for line in view.lines)
        ]
        if not views:
            raise ValueError(f"直播源没有可播放频道: {source.display_name or source.id}")

        start_view = views[0]
        if channel_id:
            start_view = next((view for view in views if view.channel_id == channel_id), start_view)
        request = self._build_request_from_channel(start_view)
        # 同名频道的每条线路都带上, 播放窗口换线路用; 地址和请求头都一样的重复线路只留一条
        channel_lines = [(view, _distinct_lines(view.lines)) for view in views]
        request.playlist = [
            PlayItem(
                title=view.channel_name,
                url=lines[0].url,
                vod_id=f"custom-channel:{source.id}:{view.channel_id}",
                headers=dict(lines[0].headers),
                play_source=source.display_name,
                live_channel_name=view.channel_name,
                live_group_name=view.group_name,
                live_lines=lines,
                index=index,
            )
            for index, (view, lines) in enumerate(channel_lines)
        ]
        request.playlists = [request.playlist]
        request.clicked_index = next(index for index, (view, _lines) in enumerate(channel_lines) if view is start_view)
        request.source_vod_id = f"custom-channel:{source.id}:{start_view.channel_id}"
        return request

    def refresh_source(self, source_id: int) -> None:
        source = self._repository.get_source(source_id)
        if source.source_type == "manual":
            return
        try:
            text = self._read_source_text(source)
        except Exception as exc:
            self._repository.update_source(
                source.id,
                display_name=source.display_name,
                enabled=source.enabled,
                source_value=source.source_value,
                cache_text=source.cache_text,
                last_error=str(exc),
                last_refreshed_at=source.last_refreshed_at,
            )
            raise
        refreshed_at = int(time.time())
        self._repository.update_source(
            source.id,
            display_name=source.display_name,
            enabled=source.enabled,
            source_value=source.source_value,
            cache_text=text,
            last_error="",
            last_refreshed_at=refreshed_at,
        )

    def _build_request_from_channel(self, view: _MergedChannelView) -> OpenPlayerRequest:
        multi_line = len(view.lines) > 1
        source_vod_id = f"custom-channel:{view.source_id}:{view.channel_id}"
        return OpenPlayerRequest(
            vod=VodItem(
                vod_id=view.channel_id,
                vod_name=view.channel_name,
                vod_pic=self._resolve_channel_poster(view),
                detail_style="live",
            ),
            playlist=[
                PlayItem(
                    title=f"{view.channel_name} {index + 1}" if multi_line else view.channel_name,
                    url=line.url,
                    vod_id=view.channel_id,
                    index=index,
                    headers=dict(line.headers),
                    live_channel_name=view.channel_name,
                )
                for index, line in enumerate(view.lines)
            ],
            clicked_index=0,
            source_kind="live",
            source_mode="custom",
            source_vod_id=source_vod_id,
            use_local_history=False,
            # 节目单不在这里查: 解析一次 XMLTV 要好几秒, 起播不能等它, 交给播放窗口起播后异步查
            epg_loader=self._epg_service.get_schedule if self._epg_service is not None else None,
        )

    def _resolve_channel_poster(self, view: _MergedChannelView) -> str:
        if view.logo_url:
            return view.logo_url
        return str(self._DEFAULT_POSTER_PATH)

    def _load_playlist(self, source) -> ParsedPlaylist:
        if source.source_type == "manual":
            return self._load_manual_playlist(source.id)
        if source.cache_text:
            return parse_live_playlist(source.cache_text)
        text = self._read_source_text(source)
        refreshed_at = int(time.time())
        self._repository.update_source(
            source.id,
            display_name=source.display_name,
            enabled=source.enabled,
            source_value=source.source_value,
            cache_text=text,
            last_error="",
            last_refreshed_at=refreshed_at,
        )
        return parse_live_playlist(text)

    def _read_source_text(self, source) -> str:
        if source.source_type == "remote":
            return self._http_client.get_text(source.source_value)
        if source.source_type == "local":
            return Path(source.source_value).read_text(encoding="utf-8")
        raise ValueError(f"不支持的直播源类型: {source.source_type}")

    def _load_manual_playlist(self, source_id: int) -> ParsedPlaylist:
        playlist = ParsedPlaylist()
        groups: dict[str, ParsedGroup] = {}
        for entry in self._repository.list_manual_entries(source_id):
            channel = ParsedChannel(
                key=f"manual-{entry.id}",
                name=entry.channel_name,
                url=entry.stream_url,
                logo_url=entry.logo_url,
            )
            if entry.group_name:
                group = groups.get(entry.group_name)
                if group is None:
                    group = ParsedGroup(key=f"group-{len(groups)}", name=entry.group_name)
                    groups[entry.group_name] = group
                    playlist.groups.append(group)
                group.channels.append(channel)
            else:
                playlist.ungrouped_channels.append(channel)
        return playlist

    def _iter_merged_channel_views(self, source_id: int, playlist: ParsedPlaylist):
        for group in playlist.groups:
            yield from self._merge_channels(source_id, group.key, group.channels, group_name=group.name)
        yield from self._merge_channels(source_id, "", playlist.ungrouped_channels)

    def _merge_channels(
        self,
        source_id: int,
        group_key: str,
        channels: list[ParsedChannel],
        *,
        group_name: str = "",
    ) -> list[_MergedChannelView]:
        merged_by_key: dict[tuple[str, str], _MergedChannelView] = {}
        merged_channels: list[_MergedChannelView] = []
        for channel in channels:
            url = channel.url.strip()
            if not url:
                continue
            merged_key = (group_key, channel.name)
            view = merged_by_key.get(merged_key)
            if view is None:
                view = _MergedChannelView(
                    source_id=source_id,
                    channel_id=channel.key,
                    group_key=group_key,
                    channel_name=channel.name,
                    group_name=group_name,
                    logo_url=channel.logo_url,
                )
                merged_by_key[merged_key] = view
                merged_channels.append(view)
            elif not view.logo_url and channel.logo_url:
                view.logo_url = channel.logo_url
            view.lines.append(
                _MergedChannelLine(
                    url=url,
                    headers=dict(channel.headers),
                    logo_url=channel.logo_url,
                )
            )
        return merged_channels
