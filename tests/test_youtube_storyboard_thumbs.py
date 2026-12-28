"""YouTube 悬停预览:yt-dlp storyboard sb* formats 提取雪碧图声明。"""

from atv_player.models import PlayItem
from atv_player.yt_dlp_service import _storyboard_thumbs


def _sb_format(
    format_id: str,
    width: int,
    height: int,
    columns: int,
    rows: int,
    fps: float,
    fragment_urls: list[str],
) -> dict:
    return {
        "format_id": format_id,
        "format_note": "storyboard",
        "ext": "mhtml",
        "width": width,
        "height": height,
        "fps": fps,
        "rows": rows,
        "columns": columns,
        "fragments": [{"url": url, "duration": 49.3} for url in fragment_urls],
    }


# 2026-12-28 真实 dump 的形状(yt-dlp 2026.12.06, dQw4w9WgXcQ,213s):
# sb0 320×180 3×3 12 片段 / sb1 160×90 5×5 5 片段 / sb2 80×45 10×10 2 片段 /
# sb3 48×27 10×10 1 片段(default.jpg),全部 fps≈0.507(约 2 秒一帧)
_REAL_STORYBOARDS = [
    _sb_format(
        "sb0", 320, 180, 3, 3, 0.507,
        [f"https://i.ytimg.com/sb/dQw/storyboard3_L3/M{i}.jpg?sigh=sb0-{i}" for i in range(12)],
    ),
    _sb_format(
        "sb1", 160, 90, 5, 5, 0.507,
        [f"https://i.ytimg.com/sb/dQw/storyboard3_L2/M{i}.jpg?sigh=sb1-{i}" for i in range(5)],
    ),
    _sb_format(
        "sb2", 80, 45, 10, 10, 0.507,
        ["https://i.ytimg.com/sb/dQw/storyboard3_L1/M0.jpg?sigh=sb2-0",
         "https://i.ytimg.com/sb/dQw/storyboard3_L1/M1.jpg?sigh=sb2-1"],
    ),
    _sb_format(
        "sb3", 48, 27, 10, 10, 0.469,
        ["https://i.ytimg.com/sb/dQw/storyboard3_L0/default.jpg?sigh=sb3"],
    ),
]


def _info_with_storyboards(**overrides) -> dict:
    info = {
        "id": "dQw",
        "extractor": "youtube",
        "duration": 213,
        "formats": [*_REAL_STORYBOARDS, {"format_id": "18", "url": "https://s/v.mp4"}],
    }
    info.update(overrides)
    return info


def test_storyboard_thumbs_picks_largest_level_within_display_width() -> None:
    # 显示长边 256:取帧宽不超 256 的最大一级(sb1 160×90),不用 320×180 大级别
    thumbs = _storyboard_thumbs(_info_with_storyboards())
    assert thumbs is not None
    assert thumbs.frame_width == 160
    assert thumbs.frame_height == 90
    assert thumbs.cols == 5
    assert thumbs.rows == 5
    expected = [f"https://i.ytimg.com/sb/dQw/storyboard3_L2/M{i}.jpg?sigh=sb1-{i}" for i in range(5)]
    assert thumbs.urls == expected
    # fps≈0.507 → 约 1.97s 一帧;frame_count=fps×duration≈108
    assert 0 < thumbs.interval < 2.2
    assert thumbs.frame_count == 108
    assert thumbs.frame_at(0) == ("https://i.ytimg.com/sb/dQw/storyboard3_L2/M0.jpg?sigh=sb1-0", 0, 0, 160, 90)
    # 第 25 帧跨到第 2 张 sheet(M1)第 0 格
    second_sheet = "https://i.ytimg.com/sb/dQw/storyboard3_L2/M1.jpg?sigh=sb1-1"
    assert thumbs.frame_at(2 * 25) == (second_sheet, 0, 0, 160, 90)


def test_storyboard_thumbs_falls_back_to_smallest_when_all_wider_than_display() -> None:
    # 全部级别帧宽 > 显示上限:退最小的一级,不空手
    wide = [
        _sb_format("sb0", 320, 180, 3, 3, 0.5, ["https://i.ytimg.com/sb/x/storyboard3_L3/M0.jpg"]),
        _sb_format("sb1", 400, 225, 3, 3, 0.5, ["https://i.ytimg.com/sb/x/storyboard3_L3/M0.jpg"]),
    ]
    thumbs = _storyboard_thumbs({"duration": 213, "formats": wide})
    assert thumbs is not None
    assert thumbs.frame_width == 320


def test_storyboard_thumbs_skips_incomplete_or_non_storyboard_formats() -> None:
    # 非 sb 前缀 / 缺 fps / 缺 fragments 的条目全忽略;没有可用级别 → None
    info = {
        "duration": 213,
        "formats": [
            {"format_id": "18", "url": "https://s/v.mp4"},
            _sb_format("sb0", 320, 180, 3, 3, 0, ["https://i.ytimg.com/sb/x/M0.jpg"]),
            _sb_format("sb1", 160, 90, 5, 5, 0.5, []),
        ],
    }
    assert _storyboard_thumbs(info) is None
    assert _storyboard_thumbs({"duration": 213, "formats": []}) is None
    assert _storyboard_thumbs({}) is None


def test_storyboard_thumbs_survives_missing_duration() -> None:
    # duration 缺失:frame_count=0,frame_at 按 sheet 容量(5×5×5 片段)兜底定位
    thumbs = _storyboard_thumbs(_info_with_storyboards(duration=0))
    assert thumbs is not None
    assert thumbs.frame_count == 0
    assert thumbs.frame_at(0) == ("https://i.ytimg.com/sb/dQw/storyboard3_L2/M0.jpg?sigh=sb1-0", 0, 0, 160, 90)
    # 超出容量钉在最后一帧(第 5 张 sheet 的末格)
    last_sheet = "https://i.ytimg.com/sb/dQw/storyboard3_L2/M4.jpg?sigh=sb1-4"
    assert thumbs.frame_at(9999) == (last_sheet, 4 * 160, 4 * 90, 160, 90)


def test_play_item_default_has_no_preview_thumbs() -> None:
    item = PlayItem(title="视频", url="https://s/v.mp4")
    assert item.preview_thumbs is None
