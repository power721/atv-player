from pathlib import Path

from atv_player.local_playback_history import LocalPlaybackHistoryRepository


def _make_repo(tmp_path: Path) -> LocalPlaybackHistoryRepository:
    return LocalPlaybackHistoryRepository(tmp_path / "app.db")


def _payload(episode: int = 5, position_ms: int = 65000) -> dict:
    return {
        "vodName": "同系列第二季",
        "episode": episode,
        "episodeUrl": "http://127.0.0.1:2323/cenc/abc.mp4",
        "position": position_ms,
        "duration": 58000,
        "speed": 1.0,
    }


def test_get_history_matches_exact_vod_id(tmp_path: Path) -> None:
    repo = _make_repo(tmp_path)
    repo.save_history("spider_plugin", "7680883072278989849", _payload(), source_key="683", source_name="短剧百科")

    record = repo.get_history("spider_plugin", "7680883072278989849", source_key="683")

    assert record is not None
    assert record.episode == 5
    assert record.position == 65000


def test_get_history_does_not_match_a_different_id_by_name(tmp_path: Path) -> None:
    repo = _make_repo(tmp_path)
    repo.save_history("spider_plugin", "7680883072278989849", _payload(), source_key="683", source_name="短剧百科")

    record = repo.get_history(
        "spider_plugin",
        "mj:7680883072278989849",
        source_key="683",
        vod_name="同系列第二季",
    )

    assert record is None
    assert repo.get_history("spider_plugin", "7680883072278989849", source_key="683") is not None


def test_same_name_different_plugin_ids_keep_independent_history(tmp_path: Path) -> None:
    repo = _make_repo(tmp_path)
    repo.save_history("spider_plugin", "beauty-1", _payload(episode=2), source_key="683")
    repo.save_history("spider_plugin", "beauty-2", _payload(episode=9), source_key="683")

    first = repo.get_history("spider_plugin", "beauty-1", source_key="683", vod_name="同系列第二季")
    second = repo.get_history("spider_plugin", "beauty-2", source_key="683", vod_name="同系列第二季")

    assert first is not None and first.episode == 2
    assert second is not None and second.episode == 9
    assert len(repo.list_histories()) == 2
