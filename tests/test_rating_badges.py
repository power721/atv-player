from __future__ import annotations

import pytest
from PySide6.QtWidgets import QApplication

from atv_player.following_models import FollowingRatingEntry
from atv_player.ui.rating_badges import (
    RatingBadgeStrip,
    rating_badge_qss,
    rating_brand_color,
)
from atv_player.ui.theme import DARK_TOKENS, LIGHT_TOKENS, ThemeManager, install_theme


def _entry(provider: str, label: str, value: str) -> FollowingRatingEntry:
    return FollowingRatingEntry(provider=provider, label=label, value=value)


def test_rating_badge_strip_builds_one_badge_per_rating_in_order(qtbot) -> None:
    strip = RatingBadgeStrip()
    qtbot.addWidget(strip)
    ratings = [
        _entry("tmdb", "TMDB", "8.7"),
        _entry("douban", "豆瓣", "9.7"),
        _entry("imdb", "IMDb", "9.3"),
        _entry("letterboxd", "Letterboxd", "4.6/5"),
    ]

    strip.set_ratings(ratings)

    assert not strip.isHidden()
    assert [(badge.name_label.text(), badge.value_label.text()) for badge in strip.badges] == [
        ("TMDB", "8.7"),
        ("豆瓣", "9.7"),
        ("IMDb", "9.3"),
        ("Letterboxd", "4.6/5"),  # 各来源保留自己的量表,不换算
    ]
    assert [badge.entry.provider for badge in strip.badges] == ["tmdb", "douban", "imdb", "letterboxd"]
    assert strip.text() == "TMDB 8.7  ·  豆瓣 9.7  ·  IMDb 9.3  ·  Letterboxd 4.6/5"  # 与旧版文本评分栏同一格式
    assert strip.ratings() == ratings


def test_rating_badge_strip_skips_empty_values_and_hides_without_ratings(qtbot) -> None:
    strip = RatingBadgeStrip()
    qtbot.addWidget(strip)
    assert strip.isHidden()  # 加载中的占位视图没有评分,整条不占地方

    strip.set_ratings([_entry("imdb", "IMDb", ""), _entry("tomatoes", "烂番茄影评人", "0%"), _entry("trakt", "Trakt", " 89% ")])

    assert not strip.isHidden()
    assert [(badge.name_label.text(), badge.value_label.text()) for badge in strip.badges] == [("烂番茄影评人", "0%"), ("Trakt", "89%")]

    strip.set_ratings([])
    assert strip.isHidden()
    assert strip.badges == []


def test_rating_badge_strip_does_not_rebuild_identical_badges(qtbot) -> None:
    strip = RatingBadgeStrip()
    qtbot.addWidget(strip)
    ratings = [_entry("imdb", "IMDb", "9.3")]

    strip.set_ratings(ratings)
    first = list(strip.badges)
    strip.set_ratings(list(ratings))  # 切元数据来源页签会重渲染同一份评分
    assert strip.badges == first
    assert all(badge.name_label.text() == "IMDb" for badge in strip.badges)

    strip.set_ratings([_entry("imdb", "IMDb", "9.4")])
    assert strip.badges != first
    assert strip.badges[0].value_label.text() == "9.4"


def test_rating_badge_dot_uses_provider_brand_color(qtbot) -> None:
    strip = RatingBadgeStrip()
    qtbot.addWidget(strip)
    install_theme(QApplication.instance(), ThemeManager(), "light")

    strip.set_ratings(
        [
            _entry("IMDb", "IMDb", "9.3"),
            _entry("popcorn", "烂番茄观众", "98%"),
            _entry("some-new-source", "新来源", "7"),
        ]
    )

    imdb, popcorn, unknown = strip.badges
    assert rating_badge_qss(LIGHT_TOKENS, "#F5C518") in imdb.styleSheet()
    assert rating_badge_qss(LIGHT_TOKENS, "#FA320A") in popcorn.styleSheet()
    assert rating_badge_qss(LIGHT_TOKENS, LIGHT_TOKENS.accent) in unknown.styleSheet()  # 没登记的来源用主题强调色


def test_rating_badges_follow_theme_on_retheme(qtbot) -> None:
    app = QApplication.instance()
    install_theme(app, ThemeManager(), "light")
    strip = RatingBadgeStrip()
    qtbot.addWidget(strip)
    strip.set_ratings([_entry("imdb", "IMDb", "9.3")])

    assert LIGHT_TOKENS.panel_alt_bg in strip.badges[0].styleSheet()
    install_theme(app, ThemeManager(), "dark")
    strip.retheme()

    assert DARK_TOKENS.panel_alt_bg in strip.badges[0].styleSheet()
    assert DARK_TOKENS.text_primary in strip.badges[0].styleSheet()


def test_rating_badge_strip_wraps_when_narrow(qtbot) -> None:
    strip = RatingBadgeStrip()
    qtbot.addWidget(strip)
    strip.set_ratings([_entry(f"p{index}", f"来源{index}", f"{index}%") for index in range(6)])
    strip.show()

    single_row_height = strip.heightForWidth(2000)
    wide = strip.heightForWidth(600)
    narrow = strip.heightForWidth(200)

    assert single_row_height == wide  # 一行放得下时高度不变
    assert narrow > wide  # 放不下就换行变高
    assert strip.hasHeightForWidth()


@pytest.mark.parametrize(
    ("provider", "expected"),
    [("imdb", "#F5C518"), ("TOMATOES", "#FA320A"), ("official_douban", "#00B51D"), ("", LIGHT_TOKENS.accent), (None, LIGHT_TOKENS.accent)],
)
def test_rating_brand_color(provider, expected) -> None:
    assert rating_brand_color(provider, tokens=LIGHT_TOKENS) == expected
