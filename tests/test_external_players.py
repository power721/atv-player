from atv_player import external_players


def test_mpv_launch_forwards_title_and_request_headers(monkeypatch) -> None:
    launched = []
    monkeypatch.setattr(
        external_players.subprocess,
        "Popen",
        lambda args, **kwargs: launched.append((args, kwargs)),
    )
    player = external_players.ExternalPlayer("mpv", "mpv", "/usr/bin/mpv")

    external_players.launch_external_player(
        player,
        "https://media.example/video.m3u8",
        "A title",
        {"User-Agent": "Test Agent", "Referer": "https://site.example/"},
    )

    assert launched[0][0] == [
        "/usr/bin/mpv",
        "--force-media-title=A title",
        "--user-agent=Test Agent",
        "--referrer=https://site.example/",
        "--",
        "https://media.example/video.m3u8",
    ]


def test_macos_app_launch_uses_open(monkeypatch) -> None:
    launched = []
    monkeypatch.setattr(
        external_players.subprocess,
        "Popen",
        lambda args, **kwargs: launched.append(args),
    )
    player = external_players.ExternalPlayer("iina", "IINA", "/Applications/IINA.app")

    external_players.launch_external_player(player, "https://media.example/video.m3u8")

    assert launched == [
        ["open", "-a", "/Applications/IINA.app", "https://media.example/video.m3u8"]
    ]
