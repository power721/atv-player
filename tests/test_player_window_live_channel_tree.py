"""电视模式的频道列表: 像 B站播放列表那样按 源 → 分组 → 频道 显示成分组树。

树模式下 session.playlist 是跨源摊平的, current_index 为扁平下标; 换台跨分组、跨源连续。
"""

import pytest

from atv_player.controllers.player_controller import PlayerSession
from atv_player.models import (
    AppConfig,
    PlaybackSource,
    PlaybackSourceGroup,
    PlayItem,
    VodItem,
)
from atv_player.ui.player_window import PlayerWindow
from tests.test_danmaku_session_switch_cancel import FakePlayerController
from tests.test_player_window_ui import (
    RecordingPlayerController,
    make_bilibili_grouped_session,
)


@pytest.fixture(autouse=True)
def prevent_real_mpv_load(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr("atv_player.player.mpv_widget.MpvWidget.load", lambda self, *args, **kwargs: None)


def _channel(source: str, group: str, name: str) -> PlayItem:
    return PlayItem(
        title=name,
        url=f"https://live.example/{source}/{name}.m3u8",
        vod_id=f"custom-channel:{source}:{name}",
        play_source=source,
        live_channel_name=name,
        live_group_name=group,
    )


def _tv_source(label: str, groups: dict[str, list[str]], ungrouped: tuple[str, ...] = ()) -> PlaybackSourceGroup:
    """一个直播源: groups 按给出的顺序排, 没分组的频道排在最后。"""
    playlist = [_channel(label, group, name) for group, names in groups.items() for name in names]
    playlist.extend(_channel(label, "", name) for name in ungrouped)
    return PlaybackSourceGroup(label=label, sources=[PlaybackSource(label=label, playlist=playlist)])


def _tv_session(sources: list[PlaybackSourceGroup], *, start_index: int = 0, expected_count: int | None = None) -> PlayerSession:
    playlists = [group.sources[0].playlist for group in sources]
    return PlayerSession(
        vod=VodItem(vod_id=playlists[0][start_index].vod_id, vod_name=playlists[0][start_index].title, detail_style="live"),
        playlist=playlists[0],
        playlists=playlists,
        playlist_index=0,
        source_groups=list(sources),
        start_index=start_index,
        start_position_seconds=0,
        speed=1.0,
        source_kind="live",
        source_mode="tv",
        expected_source_group_count=len(sources) if expected_count is None else expected_count,
    )


def _tree_texts(item) -> list[str]:
    return [item.child(index).text(0) for index in range(item.childCount())]


def test_tv_session_shows_source_group_channel_tree_by_default(qtbot) -> None:
    window = PlayerWindow(FakePlayerController())
    qtbot.addWidget(window)
    session = _tv_session(
        [
            _tv_source("iptv", {"央视频道": ["CCTV-1", "CCTV-2"], "卫视频道": ["湖南卫视"]}),
            _tv_source("APTV", {"央视IPV4": ["CCTV-4K"]}),
        ]
    )

    window.open_session(session)
    window.show()

    tree = window.bilibili_playlist_tree
    assert window.playlist.isHidden() is True
    assert tree.isHidden() is False
    assert window.toggle_playlist_button.toolTip() == "播放列表：分组树"
    # 源 → 分组 → 频道; 节点名带条目数(只有一条时不带)
    assert [tree.topLevelItem(index).text(0) for index in range(tree.topLevelItemCount())] == ["iptv(3)", "APTV"]
    iptv = tree.topLevelItem(0)
    assert _tree_texts(iptv) == ["央视频道(2)", "卫视频道"]
    assert _tree_texts(iptv.child(0)) == ["CCTV-1", "CCTV-2"]
    assert _tree_texts(iptv.child(1)) == ["湖南卫视"]
    assert _tree_texts(tree.topLevelItem(1)) == ["CCTV-4K"]
    assert iptv.isExpanded() is True
    assert iptv.child(0).isExpanded() is True
    # 树模式下播放列表是跨源摊平的, 当前频道高亮
    assert [item.title for item in session.playlist] == ["CCTV-1", "CCTV-2", "湖南卫视", "CCTV-4K"]
    assert window.current_index == 0
    assert tree.currentItem() is iptv.child(0).child(0)
    assert iptv.child(0).child(0).font(0).bold() is True
    assert iptv.child(0).child(1).font(0).bold() is False


def test_tv_tree_single_source_skips_source_level(qtbot) -> None:
    window = PlayerWindow(FakePlayerController())
    qtbot.addWidget(window)
    session = _tv_session([_tv_source("iptv", {"央视频道": ["CCTV-1"], "卫视频道": ["湖南卫视"]})])

    window.open_session(session)

    tree = window.bilibili_playlist_tree
    # 只有一个源时同 B站的分组树: 顶层就是分组
    assert [tree.topLevelItem(index).text(0) for index in range(tree.topLevelItemCount())] == ["央视频道", "卫视频道"]
    assert _tree_texts(tree.topLevelItem(0)) == ["CCTV-1"]


def test_tv_tree_ungrouped_channels_go_to_ungrouped_group(qtbot) -> None:
    window = PlayerWindow(FakePlayerController())
    qtbot.addWidget(window)
    window.open_session(_tv_session([_tv_source("iptv", {"央视频道": ["CCTV-1"]}, ungrouped=("测试台",))]))

    tree = window.bilibili_playlist_tree
    # 只有一个源: 没分组的频道和别的分组并排, 顶层就是分组
    assert [tree.topLevelItem(index).text(0) for index in range(tree.topLevelItemCount())] == ["央视频道", "未分组"]
    assert _tree_texts(tree.topLevelItem(1)) == ["测试台"]


def test_tv_source_with_single_group_hangs_channels_under_source(qtbot) -> None:
    window = PlayerWindow(FakePlayerController())
    qtbot.addWidget(window)
    window.open_session(
        _tv_session(
            [
                _tv_source("iptv", {"央视频道": ["CCTV-1", "CCTV-2"], "卫视频道": ["湖南卫视"]}),
                _tv_source("APTV", {"央视IPV4": ["CCTV-4K", "CCTV-8"]}),
            ]
        )
    )

    tree = window.bilibili_playlist_tree
    # 多源时源这一层留着(每个源都有同名分组时要分得开), 但只分得出一个分组的源不再多套一层分组
    assert _tree_texts(tree.topLevelItem(1)) == ["CCTV-4K", "CCTV-8"]


@pytest.mark.parametrize(
    "source",
    [
        _tv_source("iptv", {}, ungrouped=("CCTV-1", "CCTV-2")),
        _tv_source("iptv", {"央视频道": ["CCTV-1", "CCTV-2"]}),
    ],
)
def test_tv_session_without_usable_groups_keeps_plain_list(qtbot, source: PlaybackSourceGroup) -> None:
    window = PlayerWindow(FakePlayerController())
    qtbot.addWidget(window)
    window.open_session(_tv_session([source]))
    window.show()

    # 分不出两个以上的分组, 树跟平铺列表没区别: 还是普通列表, 播放列表按钮只有 显示/隐藏 两档
    assert window.bilibili_playlist_tree.isHidden() is True
    assert window.playlist.isHidden() is False
    assert window.toggle_playlist_button.toolTip() == "播放列表：普通列表"
    window._cycle_playlist_panel_mode()
    assert window.toggle_playlist_button.toolTip() == "播放列表：隐藏"
    window._cycle_playlist_panel_mode()
    assert window.toggle_playlist_button.toolTip() == "播放列表：普通列表"


def test_single_channel_live_session_never_gets_channel_tree(qtbot) -> None:
    window = PlayerWindow(FakePlayerController())
    qtbot.addWidget(window)
    # 同一个频道的多条线路(非电视模式的频道表): 条目带分组名也不分组
    session = PlayerSession(
        vod=VodItem(vod_id="c1", vod_name="CCTV-1", detail_style="live"),
        playlist=[_channel("iptv", "央视频道", "CCTV-1"), _channel("APTV", "央视IPV4", "CCTV-1")],
        start_index=0,
        start_position_seconds=0,
        speed=1.0,
        source_kind="live",
        source_mode="custom",
    )

    window.open_session(session)

    assert window.bilibili_playlist_tree.isHidden() is True
    assert window.playlist.isHidden() is False


def test_tv_tree_double_click_switches_to_channel_in_another_source(qtbot, monkeypatch) -> None:
    loads: list[str] = []
    controller = RecordingPlayerController()
    window = PlayerWindow(controller)
    qtbot.addWidget(window)
    monkeypatch.setattr(window, "_video_load", lambda url, **kwargs: loads.append(url))
    window.open_session(
        _tv_session(
            [
                _tv_source("iptv", {"央视频道": ["CCTV-1", "CCTV-2"], "卫视频道": ["湖南卫视"]}),
                _tv_source("APTV", {"央视IPV4": ["CCTV-4K"], "卫视IPV4": ["东方卫视"]}),
            ]
        )
    )
    tree = window.bilibili_playlist_tree
    cctv1_leaf = tree.topLevelItem(0).child(0).child(0)
    aptv_leaf = tree.topLevelItem(1).child(0).child(0)
    qtbot.waitUntil(lambda: bool(loads), timeout=3000)
    loads_before = len(loads)

    # 同 B站: 单击频道不换台
    window._handle_bilibili_tree_item_clicked(aptv_leaf, 0)
    assert window.session.playlist[window.current_index].title == "CCTV-1"
    assert len(loads) == loads_before

    window._handle_bilibili_tree_item_activated(aptv_leaf, 0)

    assert window.session.playlist[window.current_index].title == "CCTV-4K"
    # 扁平下标 = 前面源的频道数 + 源内下标
    assert window.current_index == 3
    assert window.session.source_group_index == 1
    qtbot.waitUntil(lambda: len(loads) > loads_before, timeout=3000)
    # 高亮跟着换台走, 源/分组的下标也对到新源
    assert tree.currentItem() is aptv_leaf
    assert aptv_leaf.font(0).bold() is True
    assert cctv1_leaf.font(0).bold() is False


def test_tv_tree_play_next_crosses_group_and_source_boundaries(qtbot) -> None:
    window = PlayerWindow(FakePlayerController())
    qtbot.addWidget(window)
    session = _tv_session(
        [
            _tv_source("iptv", {"央视频道": ["CCTV-1", "CCTV-2"], "卫视频道": ["湖南卫视"]}),
            _tv_source("APTV", {"央视IPV4": ["CCTV-4K"], "卫视IPV4": ["东方卫视"]}),
        ],
        start_index=1,
    )
    window.open_session(session)

    window.play_next()
    assert session.playlist[window.current_index].title == "湖南卫视"

    window.play_next()
    assert session.playlist[window.current_index].title == "CCTV-4K"
    tree = window.bilibili_playlist_tree
    assert tree.currentItem() is tree.topLevelItem(1).child(0).child(0)


def test_tv_tree_collapsed_branch_reopens_when_channel_changes(qtbot) -> None:
    window = PlayerWindow(FakePlayerController())
    qtbot.addWidget(window)
    session = _tv_session([_tv_source("iptv", {"央视频道": ["CCTV-1"], "卫视频道": ["湖南卫视"]})])
    window.open_session(session)
    tree = window.bilibili_playlist_tree
    tree.topLevelItem(1).setExpanded(False)

    window.play_next()

    assert tree.topLevelItem(1).isExpanded() is True
    assert tree.currentItem() is tree.topLevelItem(1).child(0)


def test_tv_tree_highlight_returns_to_channel_when_switch_fails(qtbot) -> None:
    window = PlayerWindow(FakePlayerController())
    qtbot.addWidget(window)
    session = _tv_session([_tv_source("iptv", {"央视频道": ["CCTV-1"], "卫视频道": ["湖南卫视"]})])
    window.open_session(session)
    tree = window.bilibili_playlist_tree
    cctv1_leaf = tree.topLevelItem(0).child(0)
    hunan_leaf = tree.topLevelItem(1).child(0)
    window.play_next()
    assert tree.currentItem() is hunan_leaf

    # 换台失败退回原频道: 高亮跟着回去
    window._restore_current_index(0)

    assert window.current_index == 0
    assert tree.currentItem() is cctv1_leaf
    assert cctv1_leaf.font(0).bold() is True
    assert hunan_leaf.font(0).bold() is False


def test_tv_tree_merges_additional_sources_without_dropping_current_channel(qtbot, monkeypatch) -> None:
    loads: list[str] = []
    controller = RecordingPlayerController()
    window = PlayerWindow(controller)
    qtbot.addWidget(window)
    monkeypatch.setattr(window, "_video_load", lambda url, **kwargs: loads.append(url))
    # 起播时只知道还有一个源要并入
    iptv = _tv_source("iptv", {"央视频道": ["CCTV-1", "CCTV-2"], "卫视频道": ["湖南卫视"]})
    session = _tv_session([iptv], start_index=1, expected_count=2)
    window.open_session(session)
    tree = window.bilibili_playlist_tree
    # 并入前层级已经定型: 顶层是源
    assert [tree.topLevelItem(index).text(0) for index in range(tree.topLevelItemCount())] == ["iptv(3)"]

    # 交进来的是按直播源管理里的顺序排好的完整列表(含起播源)
    window.merge_tv_source_groups([iptv, _tv_source("APTV", {"央视IPV4": ["CCTV-4K"], "卫视IPV4": ["东方卫视"]})])

    assert [tree.topLevelItem(index).text(0) for index in range(tree.topLevelItemCount())] == ["iptv(3)", "APTV(2)"]
    assert _tree_texts(tree.topLevelItem(1)) == ["央视IPV4", "卫视IPV4"]
    # 正在播的频道不动: 已加载的源排在前面, 它的扁平下标也不变
    assert window.current_index == 1
    assert session.playlist[window.current_index].title == "CCTV-2"
    assert [item.title for item in session.playlist] == ["CCTV-1", "CCTV-2", "湖南卫视", "CCTV-4K", "东方卫视"]
    assert session.playlists[1][0].title == "CCTV-4K"
    assert tree.currentItem() is tree.topLevelItem(0).child(0).child(1)

    # 新并入的频道能点播: 扁平下标跨过前面源的频道数
    qtbot.waitUntil(lambda: bool(loads), timeout=3000)
    loads_before = len(loads)
    window._handle_bilibili_tree_item_activated(tree.topLevelItem(1).child(0).child(0), 0)

    qtbot.waitUntil(lambda: len(loads) > loads_before, timeout=3000)
    assert window.session.playlist[window.current_index].title == "CCTV-4K"
    assert window.current_index == 3


def test_tv_tree_merge_reorders_sources_and_keeps_playing_channel(qtbot) -> None:
    window = PlayerWindow(FakePlayerController())
    qtbot.addWidget(window)
    # 起播源(上次看的频道所在的源)排在顺序的第二位
    aptv = _tv_source("APTV", {"央视IPV4": ["CCTV-4K", "CCTV-8"]})
    session = _tv_session([aptv], start_index=1, expected_count=3)
    window.open_session(session)
    tree = window.bilibili_playlist_tree
    assert window.current_index == 1

    window.merge_tv_source_groups([_tv_source("iptv", {"央视频道": ["CCTV-1"]}), aptv, _tv_source("live", {"全部": ["测试台"]})])

    # 频道树按给定顺序重排; 正在播的频道不动, 它的扁平下标跟着前面多出来的频道数挪
    assert [tree.topLevelItem(index).text(0) for index in range(tree.topLevelItemCount())] == ["iptv", "APTV(2)", "live"]
    assert window.current_index == 2
    assert session.playlist[window.current_index].title == "CCTV-8"
    assert [item.title for item in session.playlist] == ["CCTV-1", "CCTV-4K", "CCTV-8", "测试台"]
    assert session.source_group_index == 1
    assert session.playlist_index == 1
    # APTV 只有一个分组, 频道直接挂在源下面
    assert tree.currentItem() is tree.topLevelItem(1).child(1)

    # 重排之后上下换台、树上点频道仍按新顺序
    window.play_previous()
    assert session.playlist[window.current_index].title == "CCTV-4K"
    window._handle_bilibili_tree_item_activated(tree.topLevelItem(0).child(0), 0)
    assert session.playlist[window.current_index].title == "CCTV-1"
    assert window.current_index == 0


def test_tv_plain_list_merge_keeps_current_source_playlist_and_reorders_combos(qtbot) -> None:
    window = PlayerWindow(FakePlayerController())
    qtbot.addWidget(window)
    iptv = _tv_source("iptv", {"央视频道": ["CCTV-1"]})
    window.open_session(_tv_session([iptv], expected_count=2))
    # 先切到普通列表再并入
    window._cycle_playlist_panel_mode()
    window._cycle_playlist_panel_mode()
    session = window.session
    session_playlist = session.playlist
    assert window.bilibili_playlist_tree.isHidden() is True

    # 起播源的线路组就是会话里那一个(主窗口并入时交回来的是同一个对象), 它在新顺序里排第二
    window.merge_tv_source_groups([_tv_source("APTV", {"央视IPV4": ["CCTV-4K"]}), iptv])

    # 列表还是当前源的那一份(频道、下标都不变), 只是这个源在源列表里排到了第二位
    assert session.playlist is session_playlist
    assert window.current_index == 0
    assert window.playlist.count() == 1
    assert window.playlist.item(0).text() == "CCTV-1"
    assert session.source_group_index == 1
    assert session.playlist_index == 1
    assert [window.playlist_group_combo.itemText(index) for index in range(window.playlist_group_combo.count())] == [
        "APTV",
        "iptv",
    ]
    assert window.playlist_group_combo.currentIndex() == 1


def test_tv_playlist_button_cycles_tree_hidden_list_without_touching_bilibili_setting(qtbot) -> None:
    # B站那边的分组树开关是开着的: 电视频道表切模式不能把它关掉
    config = AppConfig(bilibili_grouped_playlist_tree_enabled=True)
    window = PlayerWindow(FakePlayerController(), config=config, save_config=lambda: None)
    qtbot.addWidget(window)
    session = _tv_session(
        [_tv_source("iptv", {"央视频道": ["CCTV-1", "CCTV-2"], "卫视频道": ["湖南卫视"]})],
        start_index=2,
    )
    window.open_session(session)
    window.show()

    assert window.toggle_playlist_button.toolTip() == "播放列表：分组树"

    window._cycle_playlist_panel_mode()
    assert window.bilibili_playlist_tree.isHidden() is True
    assert window.toggle_playlist_button.toolTip() == "播放列表：隐藏"

    # 切回普通列表: 只列当前源的频道, 下标换回线路内的
    window._cycle_playlist_panel_mode()
    assert window.bilibili_playlist_tree.isHidden() is True
    assert window.playlist.isHidden() is False
    assert window.toggle_playlist_button.toolTip() == "播放列表：普通列表"
    assert [item.title for item in session.playlist] == ["CCTV-1", "CCTV-2", "湖南卫视"]
    assert window.current_index == 2

    window._cycle_playlist_panel_mode()
    assert window.bilibili_playlist_tree.isHidden() is False
    assert window.toggle_playlist_button.toolTip() == "播放列表：分组树"
    assert window.current_index == 2

    # 看平铺还是看树是这次打开的临时选择, 不改 B站分组树的设置
    assert config.bilibili_grouped_playlist_tree_enabled is True


def test_tv_tree_switch_line_keeps_flat_playlist_and_tree_clickable(qtbot) -> None:
    window = PlayerWindow(FakePlayerController())
    qtbot.addWidget(window)
    session = _tv_session(
        [
            _tv_source("iptv", {"央视频道": ["CCTV-1", "CCTV-2"]}),
            _tv_source("APTV", {"央视IPV4": ["CCTV-4K"], "卫视IPV4": ["东方卫视"]}),
        ],
        start_index=1,
    )
    window.open_session(session)
    tree = window.bilibili_playlist_tree

    # 播放失败后的"切换线路": 跳到另一个源的同一位频道; 播放列表还是摊平的, 下标还是扁平的
    window._switch_line_after_failure()

    assert session.playlist[window.current_index].title == "东方卫视"
    assert window.current_index == 3
    assert len(session.playlist) == 4
    assert session.source_group_index == 1
    assert tree.currentItem() is tree.topLevelItem(1).child(1).child(0)

    # 换完线路, 在树上点频道仍然对得上(iptv 只有一个分组, 频道直接挂在源下面)
    window._handle_bilibili_tree_item_activated(tree.topLevelItem(0).child(0), 0)

    assert session.playlist[window.current_index].title == "CCTV-1"
    assert window.current_index == 0


def test_bilibili_tree_switch_line_keeps_flat_playlist(qtbot) -> None:
    window = PlayerWindow(FakePlayerController(), config=AppConfig(bilibili_grouped_playlist_tree_enabled=True))
    qtbot.addWidget(window)
    session = make_bilibili_grouped_session()
    window.open_session(session)
    tree = window.bilibili_playlist_tree

    window._switch_line_after_failure()

    # 从正片切到"相关视频"线路的第一条: 树模式下播放列表保持跨线路摊平, 不能变成单条线路
    assert session.playlist[window.current_index].title == "相关1"
    assert window.current_index == 1
    assert [item.title for item in session.playlist] == ["正片", "相关1", "相关2", "UP主1"]
    assert tree.currentItem() is tree.topLevelItem(1).child(0)
