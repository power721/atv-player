from __future__ import annotations

from bisect import bisect_right
from collections.abc import Callable, Mapping
from dataclasses import dataclass, field
from typing import TYPE_CHECKING

from atv_player.bilibili_sponsor import DEFAULT_SPONSOR_SERVER

if TYPE_CHECKING:
    from atv_player.danmaku.models import DanmakuSourceGroup


def _default_network_proxy_bypass_rules() -> list[str]:
    return [
        "localhost",
        "127.0.0.1",
        "::1",
        "10.0.0.0/8",
        "172.16.0.0/12",
        "192.168.0.0/16",
        ".local",
    ]


#: 参与元数据增强/刮削的来源种类。两道门(app 里的工厂、主窗口的请求预处理)必须
#: 用同一份名单——曾因为两边各写一份、加来源时只改了一边,刮削对话框对本地会话
#: 静默打不开。带 plugin 的一组给刮削/水合(插件可带自己的元数据),不带的给
#: 弹幕控制器与集名增强。
METADATA_PLUGIN_SOURCE_KINDS = frozenset(
    {"browse", "telegram", "telegram_channel", "plugin", "emby", "jellyfin", "feiniu", "msub", "local"}
)
METADATA_SOURCE_KINDS = frozenset(METADATA_PLUGIN_SOURCE_KINDS - {"plugin"})


def normalize_danmaku_line_count(value: object) -> int:
    try:
        normalized = int(value)
    except (TypeError, ValueError):
        return 1
    return max(1, min(normalized, 10))


@dataclass(slots=True)
class AppConfig:
    base_url: str = "http://127.0.0.1:4567"
    username: str = ""
    token: str = ""
    vod_token: str = ""
    theme_mode: str = "system"
    logging_enabled: bool = True
    metadata_enhancement_enabled: bool = True
    metadata_douban_cookie: str = ""
    metadata_tmdb_api_key: str = ""
    metadata_tmdb_proxy_base_url: str = ""
    metadata_bangumi_access_token: str = ""
    # MDBList 片单(「全球片单」的可选分类):个人 API key + 粘贴的片单地址,每行一条
    metadata_mdblist_api_key: str = ""
    metadata_mdblist_lists: list[str] = field(default_factory=list)
    network_proxy_mode: str = "direct"
    network_proxy_url: str = ""
    network_proxy_bypass_rules: list[str] = field(default_factory=_default_network_proxy_bypass_rules)
    network_proxy_rules: list[str] = field(default_factory=list)
    youtube_cookie_browser: str = ""
    youtube_max_height: int = 1080
    youtube_video_codec: str = "vp9"
    youtube_default_subtitle_lang: str = ""
    youtube_default_audio_lang: str = ""
    youtube_metadata_language: str = ""
    youtube_region: str = ""
    youtube_category_source_type: str = "builtin"
    youtube_category_source_value: str = ""
    youtube_category_cache_json: str = ""
    youtube_category_cache_refreshed_at: int = 0
    youtube_category_cache_error: str = ""
    mpv_render_profile: str = "auto"
    mpv_cache_size_mb: int = 512
    mpv_hwdec_mode: str = "auto-safe"
    mpv_network_timeout_seconds: int = 15
    mpv_default_readahead_secs: int = 20
    mpv_extra_options: str = ""
    mpv_shader_preset: str = ""
    playback_auto_switch_source_on_failure: bool = False
    loudness_normalization_enabled: bool = True
    # 源健康度:学习(记录播放线路/搜索源成败)默认开;纯本地统计。
    source_health_learning_enabled: bool = True
    # 源健康度:自动换源候选按健康分排序(展示顺序不受影响)。默认开。
    source_health_sort_enabled: bool = True
    bilibili_grouped_playlist_tree_enabled: bool = False
    bilibili_sponsor_skip_enabled: bool = True
    bilibili_sponsor_server: str = DEFAULT_SPONSOR_SERVER
    m3u_proxy_segment_prefetch_size: int = 2
    m3u8_ad_filter_mode: str = "smart"
    next_episode_preload_enabled: bool = True
    # 网盘媒体磁盘块缓存(/driver/ 代理按文件身份落盘,回 seek/二刷零上游流量)
    media_disk_cache_enabled: bool = True
    # 磁盘块缓存配额(MB);累计写入 16MiB 触发按条目 LRU 淘汰至配额 90%
    media_disk_cache_quota_mb: int = 2048
    # 按章节标题自动跳过片头/片尾(含"短正片广告+片头"复合结构)
    chapter_auto_skip_enabled: bool = True
    episode_title_enhancement_enabled: bool = True
    disabled_danmaku_provider_ids: list[str] = field(default_factory=list)
    danmaku_blocked_words: list[str] = field(default_factory=list)
    danmaku_duplicate_window_minutes: int = 0
    danmaku_convert_top_bottom_to_scroll: bool = False
    dandan_base_url: str = ""
    bangumi_data_danmaku_enabled: bool = False
    subtitle_subdl_api_key: str = ""
    subtitle_assrt_token: str = ""
    subtitle_opensubtitles_api_key: str = ""
    subtitle_subsource_api_key: str = ""
    disabled_subtitle_provider_ids: list[str] = field(default_factory=list)
    disabled_metadata_provider_ids: list[str] = field(default_factory=list)
    last_path: str = "/"
    last_active_window: str = "main"
    manga_reading_layout: str = "continuous"
    manga_scale_mode: str = "auto"
    manga_zoom: float = 1.0
    # 漫画阅读区外观与自动阅读设置(阅读区右键菜单里选):背景色 dark/black/white/gray,
    # 亮度档 100/80/60/40/20(百分比),自动阅读方式 screen/scroll,速度 slow/medium/fast/faster/turbo。
    manga_background: str = "dark"
    manga_brightness: int = 100
    manga_auto_read_mode: str = "screen"
    manga_auto_scroll_speed: str = "medium"
    # 漫画图片预取:fixed=True 时不按网速/内存自适应收缩,固定向前预取 count 张(跨章仍只到下一章)。
    manga_prefetch_fixed: bool = False
    manga_prefetch_count: int = 12
    last_playback_source: str = "browse"
    last_playback_source_key: str = ""
    last_playback_mode: str = ""
    last_playback_path: str = ""
    last_playback_vod_id: str = ""
    last_playback_clicked_vod_id: str = ""
    last_player_paused: bool = False
    player_volume: int = 100
    player_muted: bool = False
    player_wide_mode: bool = False
    player_log_visible: bool = True
    player_telemetry_visible: bool = False
    # 播放中隐藏底部控制栏(暂停/停止恢复显示;全屏语义不变,本就始终隐藏)
    player_hide_controls_during_playback: bool = False
    # 网络直播间实时弹幕(后端 /live/danmaku 轮询)本地总开关;渲染参数由后端热下发
    live_danmaku_enabled: bool = True
    # 相关推荐区块展开状态:None=按数量自动(少量展开、超过阈值收起)
    player_related_expanded: bool | None = None
    preferred_parse_key: str = ""
    preferred_danmaku_enabled: bool = True
    default_danmaku_line_count: int = 1
    preferred_danmaku_line_count: int = 1
    preferred_danmaku_render_mode: str = "static"
    preferred_danmaku_color_mode: str = "source"
    preferred_danmaku_uniform_color: str = "#FFFFFF"
    preferred_danmaku_position_preset: str = "top"
    preferred_danmaku_scroll_speed: float = 1.0
    preferred_danmaku_font_size: int = 32
    preferred_danmaku_opacity: int = 85
    preferred_danmaku_outline_strength: str = "strong"
    main_window_geometry: bytes | None = None
    player_window_geometry: bytes | None = None
    mini_player_geometry: bytes | None = None
    player_main_splitter_state: bytes | None = None
    browse_content_splitter_state: bytes | None = None
    last_selected_tab: str = "douban"
    last_selected_category_tab: str = ""
    last_selected_category_id: str = ""
    builtin_tab_overrides_json: str = ""
    global_search_history: list[str] = field(default_factory=list)
    global_search_hot_source: str = "360"
    ai_enabled: bool = False
    ai_base_url: str = ""
    ai_api_key: str = ""
    ai_chat_model: str = ""
    ai_request_timeout_seconds: int = 30
    ai_metadata_enrichment_enabled: bool = True
    ai_danmaku_enrichment_enabled: bool = True
    ai_episode_title_rewrite_enabled: bool = True
    ai_following_summary_enabled: bool = True
    following_episode_display_mode: str = "poster"
    following_episode_grid_columns: int = 1
    following_backend_enabled: bool = False
    following_backend_auto_subscribe: bool = False
    home_mode: str = "browse"
    # 电视模式上次看的频道(custom-channel:<直播源 id>:<频道 id>)及其名称: 重启后、返回电视时从它续播
    tv_mode_last_channel: str = ""
    tv_mode_last_channel_name: str = ""
    # 播放记录页的视图: table=表格, list=信息流列表, card=海报网格卡片(默认)
    history_view_mode: str = "card"
    # 本地媒体库:开启后内置源多出「本地媒体」tab(目录浏览);roots 是媒体目录列表。
    # 页面视图: poster=海报墙(一层目录/文件识别为作品,刮削元数据), browse=目录浏览
    local_library_enabled: bool = False
    local_library_roots: list[str] = field(default_factory=list)
    local_library_view: str = "poster"
    # 刮削结果写回媒体目录(nfo + 海报),与 Kodi/Jellyfin/Emby 互通;默认开。
    local_library_write_back: bool = True


@dataclass(slots=True, frozen=True)
class AppIdentity:
    installation_id: str
    created_at: int


@dataclass(slots=True)
class ExternalSubtitleOption:
    name: str
    lang: str
    url: str
    format: str = ""
    source: str = ""


@dataclass(slots=True)
class ExternalSubtitleSelection:
    source: str
    option_url: str
    option_name: str = ""
    option_lang: str = ""
    option_format: str = ""


@dataclass(slots=True)
class VodRelatedEntry:
    vod_id: str
    vod_name: str
    vod_remarks: str = ""
    vod_pic: str = ""
    vod_year: str = ""


@dataclass(slots=True)
class PlaybackDetailAction:
    id: str
    label: str
    active: bool = False
    enabled: bool = True
    visible: bool = True
    tooltip: str = ""
    icon: str = ""


@dataclass(slots=True)
class PlaybackDetailFieldAction:
    type: str
    value: str
    target: str = ""


@dataclass(slots=True)
class PlaybackDetailValuePart:
    label: str
    action: PlaybackDetailFieldAction | None = None


@dataclass(slots=True, init=False)
class PlaybackDetailField:
    label: str
    value_parts: list[PlaybackDetailValuePart]

    def __init__(
        self,
        label: str,
        value: str = "",
        value_parts: list[PlaybackDetailValuePart] | None = None,
    ) -> None:
        self.label = label
        if value_parts is not None:
            self.value_parts = list(value_parts)
            return
        normalized = str(value or "").strip()
        self.value_parts = [PlaybackDetailValuePart(label=normalized)] if normalized else []

    @property
    def value(self) -> str:
        return " / ".join(part.label for part in self.value_parts)


@dataclass(slots=True)
class PlayChapter:
    """外部章节(B站 view_points 等),start/end 单位秒。"""

    title: str
    start_seconds: float
    end_seconds: float = 0.0


@dataclass(slots=True)
class SpiderDanmakuDirectSource:
    """playerContent payload `danmaku` 字段声明的直供弹幕来源(URL 或内联 XML)。"""

    url: str = ""
    headers: dict[str, str] = field(default_factory=dict)
    xml: str = ""


@dataclass(slots=True)
class LiveChannelLine:
    """直播频道的一条线路: 同一频道名下的一个播放地址, 带它自己的请求头。"""

    url: str
    headers: dict[str, str] = field(default_factory=dict)


@dataclass(slots=True)
class PlayItem:
    title: str
    url: str
    original_title: str = ""
    episode_display_title: str = ""
    episode_title_source: str = ""
    original_url: str = ""
    video_cover_override: str = ""
    path: str = ""
    index: int = 0
    size: int = 0
    rating: float = 0.0
    time: str = ""
    duration_seconds: int = 0
    vod_id: str = ""
    play_id: str = ""
    detail_actions: list[PlaybackDetailAction] = field(default_factory=list)
    detail_fields: list[PlaybackDetailField] = field(default_factory=list)
    headers: dict[str, str] = field(default_factory=dict)
    audio_url: str = ""
    audio_tracks: list["YtdlpAudioTrackOption"] = field(default_factory=list)
    selected_audio_track_id: str = ""
    external_subtitles: list[ExternalSubtitleOption] = field(default_factory=list)
    chapters: list[PlayChapter] = field(default_factory=list)
    playback_qualities: list["VideoQualityOption"] = field(default_factory=list)
    selected_playback_quality_id: str = ""
    ytdl_format: str = ""
    dash_video_id: str = ""
    play_source: str = ""
    media_title: str = ""
    is_live: bool = False
    # 直播条目对应的频道名: 播放窗口用它查节目单(电视模式的频道表里一条就是一个频道)
    live_channel_name: str = ""
    # 频道在直播源里所属的分组名(空=源里没给它分组): 电视模式的频道树按它分组
    live_group_name: str = ""
    # 同一频道的全部线路(只有电视模式的频道表条目带): 本条目播的是第 live_line_index 条,
    # url/headers 与它保持一致; 播不了时依次换下一条, 清晰度下拉框里也能手动选
    live_lines: list[LiveChannelLine] = field(default_factory=list)
    live_line_index: int = 0
    parse_required: bool = False
    danmaku_title_only: bool = False
    danmaku_xml: str = ""
    danmaku_pending: bool = False
    danmaku_series_key: str = ""
    danmaku_offset_seconds: float = 0.0
    danmaku_search_title: str = ""
    danmaku_search_episode: str = ""
    danmaku_search_query: str = ""
    danmaku_search_provider: str = ""
    danmaku_status_text: str = ""
    danmaku_search_query_overridden: bool = False
    danmaku_candidates: list[DanmakuSourceGroup] = field(default_factory=list)
    selected_danmaku_url: str = ""
    selected_danmaku_provider: str = ""
    selected_danmaku_title: str = ""
    danmaku_error: str = ""
    danmaku_source: SpiderDanmakuDirectSource | None = None
    type_name: str = ""
    category_name: str = ""
    metadata_provider_url: str = ""
    # 分集标题对齐(或文件名季标记)解析出的季号;0=未知,未知≠第 1 季。
    season_number: int = 0
    # TMDB 季级弹幕偏好 key(`tmdb:tv:{id}:s{n}`),由播放窗口从刮削绑定盖章;
    # 空=身份不可信,不参与弹幕两层记忆的跨源复用。
    danmaku_tmdb_season_key: str = ""
    # 漫画章节:playerContent 的 url 返回 `pics://图1&&图2...` 时拆出的图片地址(按页序)。
    # 非空即漫画章节,由漫画阅读窗口消费,不进播放器。
    manga_pages: list[str] = field(default_factory=list)
    # B站互动视频:非空即本条目所属视频是互动视频,值为网页观看地址。
    # 播放器只播得起始片段,播放窗口据此出提示;节点数仅供文案。标记落在被播的条目上
    # 而非会话 vod:树里切到相关视频时不能沿用上一部的提示。
    interactive_video_url: str = ""
    interactive_node_count: int = 0
    # 进度条悬停画面预览:爬虫在 playerContent 里下发的平台雪碧图声明
    # (红果 big_thumbs 等),None=本条目没有,悬停回退纯文字提示。
    preview_thumbs: PreviewThumbs | None = None
    # B站播放源对应的分 P，独立于用户后来选择的弹幕源。
    bilibili_cid: str = ""


@dataclass(slots=True)
class PreviewThumbs:
    """平台下发的进度条悬停预览雪碧图(一张或多张图,每张 cols×rows 帧)。

    `interval > 0` 表示帧等间隔(红果/抖音 big_thumbs 形态);否则用 `times`
    里每帧各自的起始秒(B站 videoshot 形态),二者都没有则无法定位帧。
    """

    urls: list[str] = field(default_factory=list)
    cols: int = 0
    rows: int = 0
    frame_width: int = 0
    frame_height: int = 0
    interval: float = 0.0
    times: list[float] = field(default_factory=list)
    # 总帧数声明(0=按 urls*cols*rows 推):超出图容量的部分忽略。
    frame_count: int = 0

    @classmethod
    def from_payload(cls, payload: object) -> PreviewThumbs | None:
        """解析 preview_thumbs 声明(playerContent 与 B站 /play 响应共用)。

        数据不全(缺图/缺网格/缺 interval 也没 times)返回 None,悬停回退纯文字提示。
        """
        if not isinstance(payload, Mapping):
            return None
        raw_urls = payload.get("urls") or []
        urls = [
            url
            for url in (str(raw_url or "").strip() for raw_url in raw_urls)
            if url.startswith(("http://", "https://"))
        ]
        if not urls:
            return None

        def _positive_int(raw: object) -> int:
            try:
                value = int(raw)
            except (TypeError, ValueError):
                return 0
            return value if value > 0 else 0

        cols = _positive_int(payload.get("cols"))
        rows = _positive_int(payload.get("rows"))
        frame_width = _positive_int(payload.get("w") or payload.get("width"))
        frame_height = _positive_int(payload.get("h") or payload.get("height"))
        frame_count = _positive_int(payload.get("num") or payload.get("frame_count"))
        if cols <= 0 or rows <= 0 or frame_width <= 0 or frame_height <= 0:
            return None
        times: list[float] = []
        for raw_time in payload.get("times") or []:
            try:
                times.append(float(raw_time))
            except (TypeError, ValueError):
                times = []
                break
        try:
            interval = float(payload.get("interval") or 0)
        except (TypeError, ValueError):
            interval = 0.0
        if interval <= 0 and not times:
            return None
        if frame_count > len(urls) * cols * rows:
            frame_count = len(urls) * cols * rows
        return cls(
            urls=urls,
            cols=cols,
            rows=rows,
            frame_width=frame_width,
            frame_height=frame_height,
            interval=interval,
            times=times,
            frame_count=frame_count,
        )

    def frame_at(self, seconds: float) -> tuple[str, int, int, int, int] | None:
        """定位某一秒的画面:返回 (雪碧图URL, x, y, w, h);数据不全返回 None。"""
        if not self.urls or self.cols <= 0 or self.rows <= 0:
            return None
        if self.frame_width <= 0 or self.frame_height <= 0:
            return None
        frames_per_sheet = self.cols * self.rows
        frames_total = frames_per_sheet * len(self.urls)
        if self.frame_count > 0:
            total = min(self.frame_count, frames_total)
        else:
            total = frames_total
        if total <= 0:
            return None
        try:
            seconds = float(seconds)
        except (TypeError, ValueError):
            return None
        if self.times:
            # 二分找最后一帧起始时间 <= seconds 的帧;落在首帧前钉在首帧。
            index = bisect_right(self.times, seconds) - 1
            index = min(max(index, 0), total - 1)
        elif self.interval > 0:
            index = min(max(int(seconds / self.interval), 0), total - 1)
        else:
            return None
        sheet = index // frames_per_sheet
        if sheet >= len(self.urls):
            return None
        position = index % frames_per_sheet
        return (
            self.urls[sheet],
            (position % self.cols) * self.frame_width,
            (position // self.cols) * self.frame_height,
            self.frame_width,
            self.frame_height,
        )


@dataclass(slots=True)
class VideoQualityOption:
    id: str
    label: str
    url: str = ""
    ytdl_format: str = ""
    width: int = 0
    height: int = 0
    bandwidth: int = 0
    codecs: str = ""


@dataclass(slots=True)
class YtdlpAudioTrackOption:
    id: str
    label: str
    lang: str = ""
    format_id: str = ""
    is_original: bool = False
    is_default: bool = False
    ytdl_format: str = ""


@dataclass(slots=True)
class PlaybackLoadResult:
    replacement_playlist: list[PlayItem] = field(default_factory=list)
    replacement_start_index: int = 0
    # Per-directory drive result (mutually exclusive with a flat replacement_playlist):
    # when source_groups is set, the loader produced a grouped, lazily-loadable directory
    # tree (replacement_playlist holds the first group's populated playlist).
    source_groups: list[PlaybackSourceGroup] | None = None
    playlists: list[list[PlayItem]] | None = None
    drive_resource_id: str = ""
    drive_files_loader: Callable[..., list[PlayItem]] | None = None


@dataclass(slots=True)
class CategoryFilterOption:
    name: str
    value: str


@dataclass(slots=True)
class CategoryFilter:
    key: str
    name: str
    options: list[CategoryFilterOption] = field(default_factory=list)


@dataclass(slots=True)
class DoubanCategory:
    type_id: str
    type_name: str
    filters: list[CategoryFilter] = field(default_factory=list)


@dataclass(slots=True)
class SpiderPluginCategoryOverrides:
    order: list[str] = field(default_factory=list)
    hidden: list[str] = field(default_factory=list)
    renames: dict[str, str] = field(default_factory=dict)


@dataclass(slots=True)
class BuiltinTabOverrides:
    order: list[str] = field(default_factory=list)
    hidden: list[str] = field(default_factory=list)
    renames: dict[str, str] = field(default_factory=dict)


@dataclass(slots=True)
class SpiderPluginRawCategory:
    type_id: str
    type_name: str
    filters: list[CategoryFilter] = field(default_factory=list)


@dataclass(slots=True)
class VodItem:
    vod_id: str
    vod_name: str
    detail_style: str = ""
    path: str = ""
    share_type: str = ""
    vod_pic: str = ""
    poster_candidates: list[str] = field(default_factory=list)
    vod_tag: str = ""
    vod_time: str = ""
    vod_remarks: str = ""
    vod_play_from: str = ""
    vod_play_url: str = ""
    type_name: str = ""
    category_name: str = ""
    vod_content: str = ""
    vod_year: str = ""
    vod_area: str = ""
    vod_lang: str = ""
    vod_director: str = ""
    vod_actor: str = ""
    epg_current: str = ""
    epg_schedule: str = ""
    dbid: int = 0
    type: int = 0
    detail_fields: list[PlaybackDetailField] = field(default_factory=list)
    metadata_field_sources: dict[str, str] = field(default_factory=dict, repr=False, compare=False)
    vod_related: list[VodRelatedEntry] = field(default_factory=list)
    vod_related_label: str = ""
    items: list[PlayItem] = field(default_factory=list)
    # B站互动视频(同 PlayItem 同名字段):详情侧的来源,建播放列表时据此标记本视频条目。
    interactive_video_url: str = ""
    interactive_node_count: int = 0
    # 本地媒体库作品的查询锚:从原始目录/文件名解析出的片名与年份(空=非本地作品)。
    # 刮削会改写 vod_name/vod_year,而元数据缓存按原始名存,所以身份要钉在这两个字段上。
    local_query_title: str = ""
    local_query_year: str = ""


@dataclass(slots=True)
class PlaybackSource:
    label: str
    playlist: list[PlayItem] = field(default_factory=list)
    # Optional third-level groups (for example a drive resource's subdirectories).
    # The parent source remains selectable while the leaf group is selected below it.
    subgroups: list["PlaybackSourceGroup"] = field(default_factory=list)
    subgroup_index: int = 0
    drive_resource_id: str = ""
    drive_files_loader: Callable[..., list] | None = None


@dataclass(slots=True)
class PlaybackSourceGroup:
    label: str
    sources: list[PlaybackSource] = field(default_factory=list)
    # When non-empty, this group is a drive directory whose files are fetched lazily
    # (via PlayerSession.drive_files_loader) on first selection.
    drive_dir_id: str = ""


@dataclass(slots=True)
class FavoriteRecord:
    source_kind: str
    source_key: str
    source_name: str
    vod_id: str
    vod_name_snapshot: str
    latest_vod_name: str
    vod_pic: str
    vod_remarks: str
    title_changed: bool
    created_at: int
    updated_at: int


@dataclass(slots=True)
class FavoriteCardItem:
    record: FavoriteRecord
    display_title: str
    source_label: str
    updated_hint: bool
    secondary_text: str


@dataclass(slots=True)
class HistoryRecord:
    id: int
    key: str
    vod_name: str
    vod_pic: str
    vod_remarks: str
    episode: int
    episode_url: str
    position: int
    opening: int
    ending: int
    speed: float
    create_time: int
    duration: int = 0
    playlist_index: int = 0
    source_group_index: int = 0
    source_index: int = 0
    source_subgroup_index: int = 0
    source_subgroup_name: str = ""
    drive_dir_id: str = ""
    # 网盘播放内容的跨端规范标识(与后端 driveShareKey/drivePath 对齐):
    # share_key = 盘类型@分享ID@提取码;path = 资源内相对路径(含文件名),不随会话/列表顺序漂移
    drive_share_key: str = ""
    drive_path: str = ""
    source_kind: str = "remote"
    source_plugin_id: int = 0
    source_plugin_name: str = ""
    source_key: str = ""
    source_name: str = ""
    # 仅本地保存、不参与多端播放进度同步(漫画阅读进度:position 单位是页而非毫秒,
    # 推到服务端只会变成其他端的垃圾时间)。
    no_sync: bool = False


@dataclass(slots=True)
class LiveSourceConfig:
    id: int = 0
    source_type: str = ""
    source_value: str = ""
    display_name: str = ""
    enabled: bool = True
    sort_order: int = 0
    is_default: bool = False
    last_refreshed_at: int = 0
    last_error: str = ""
    cache_text: str = ""


@dataclass(slots=True)
class LiveSourceEntry:
    id: int = 0
    source_id: int = 0
    group_name: str = ""
    channel_name: str = ""
    stream_url: str = ""
    logo_url: str = ""
    sort_order: int = 0


@dataclass(slots=True)
class LiveEpgConfig:
    id: int = 1
    epg_url: str = ""
    cache_text: str = ""
    last_refreshed_at: int = 0
    last_error: str = ""


@dataclass(slots=True)
class LiveSourceChannelView:
    source_id: int
    channel_id: str
    group_key: str
    channel_name: str
    stream_url: str
    logo_url: str = ""
    headers: dict[str, str] = field(default_factory=dict)


@dataclass(slots=True)
class SpiderPluginConfig:
    id: int = 0
    source_type: str = ""
    source_value: str = ""
    display_name: str = ""
    enabled: bool = True
    sort_order: int = 0
    cached_file_path: str = ""
    last_loaded_at: int = 0
    last_error: str = ""
    config_text: str = ""
    plugin_version: int = 1
    category_overrides_json: str = ""
    manifest_id: str = ""
    # 逗号拼接的插件分类(来自爬虫源码 PLUGIN_CATEGORIES / 加密包 //@tags: 头),如 "影视,网盘"。
    categories: str = ""


@dataclass(slots=True)
class SpiderPluginImportProgress:
    stage: str
    current: int = 0
    total: int = 0
    message: str = ""


@dataclass(slots=True)
class SpiderPluginImportResult:
    imported_count: int = 0
    updated_count: int = 0
    skipped_count: int = 0


class SpiderPluginImportCancelled(Exception):
    def __init__(self, result: SpiderPluginImportResult) -> None:
        super().__init__("已取消导入")
        self.result = result


@dataclass(slots=True)
class SpiderPluginLogEntry:
    id: int = 0
    plugin_id: int = 0
    level: str = "info"
    message: str = ""
    created_at: int = 0


@dataclass(slots=True)
class SpiderPluginAction:
    id: str
    label: str
    enabled: bool = True
    visible: bool = True
    tooltip: str = ""


@dataclass(slots=True)
class SpiderPluginActionContext:
    parent: object | None
    plugin_id: int
    plugin_name: str
    config_text: str
    set_config_text: Callable[[str], None]
    refresh_plugin: Callable[[], None]
    log: Callable[[str, str], None]


@dataclass(slots=True)
class OpenPlayerRequest:
    vod: VodItem
    playlist: list[PlayItem]
    clicked_index: int
    playlists: list[list[PlayItem]] = field(default_factory=list)
    playlist_index: int = 0
    source_groups: list[PlaybackSourceGroup] = field(default_factory=list)
    source_group_index: int = 0
    source_index: int = 0
    source_kind: str = "browse"
    source_key: str = ""
    source_display_name: str = ""
    source_mode: str = ""
    source_path: str = ""
    source_vod_id: str = ""
    source_clicked_vod_id: str = ""
    # 这个会话最终会有几个线路组(0=不适用): 电视模式起播只带一个直播源, 其余的稍后并入,
    # 播放窗口靠它提前定下频道树的层级, 免得并入后树换一层
    expected_source_group_count: int = 0
    detail_resolver: Callable[[PlayItem], VodItem | None] | None = None
    resolved_vod_by_id: dict[str, VodItem] = field(default_factory=dict)
    use_local_history: bool = True
    restore_history: bool = False
    playback_loader: Callable[..., PlaybackLoadResult | None] | None = None
    async_playback_loader: bool = False
    detail_action_runner: Callable[[PlayItem, str], list[PlaybackDetailAction]] | None = None
    detail_field_runner: Callable[[PlayItem, PlaybackDetailFieldAction], None] | None = None
    # B站评论加载(loader 协议见 ui/bilibili_comments_dialog.CommentsLoader),由播放窗口评论对话框调用
    bilibili_comments_loader: Callable[[dict[str, object]], dict[str, object]] | None = None
    # 爬虫本集评论(SpiderPluginController.load_spider_comments 包装,协议同上;None=插件不支持)
    spider_comments_loader: Callable[..., dict | None] | None = None
    # 直播节目单查询(入参频道名, 返回 EpgSchedule 或 None): 不在建请求时查, 由播放窗口起播后在后台调用
    epg_loader: Callable[[str], object | None] | None = None
    metadata_hydrator: Callable[[object], VodItem | None] | None = None
    metadata_scrape_service: object | None = None
    metadata_binding_repository: object | None = None
    episode_title_override_repository: object | None = None
    episode_title_enhancer: Callable[[object], list[PlayItem] | None] | None = None
    danmaku_controller: object | None = None
    playback_progress_reporter: Callable[[PlayItem, int, bool], None] | None = None
    playback_stopper: Callable[[PlayItem], None] | None = None
    playback_history_loader: Callable[[], HistoryRecord | None] | None = None
    playback_history_saver: Callable[[dict[str, object]], None] | None = None
    # 本地媒体写回回调;手动应用结果时传 overwrite_poster=True。
    local_metadata_writer: Callable[..., None] | None = None
    initial_log_message: str = ""
    is_placeholder: bool = False
    # New per-directory drive API: opaque resource handle + lazy directory-file loader.
    drive_resource_id: str = ""
    drive_files_loader: Callable[..., list[PlayItem]] | None = None
