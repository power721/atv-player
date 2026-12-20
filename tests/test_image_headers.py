from pathlib import Path

import atv_player.image_headers as image_headers_module
from atv_player.image_headers import PicHeaderRegistry, coerce_pic_headers


def test_lookup_matches_exact_host_and_subdomains() -> None:
    registry = PicHeaderRegistry()
    registry.register("7", {"img.example.com": {"Cookie": "sid=abc"}})

    assert registry.lookup("https://img.example.com/a.jpg") == {"Cookie": "sid=abc"}
    assert registry.lookup("https://cdn.img.example.com/a.jpg") == {"Cookie": "sid=abc"}


def test_lookup_does_not_leak_to_unrelated_hosts() -> None:
    registry = PicHeaderRegistry()
    registry.register("7", {"img.example.com": {"Cookie": "sid=abc"}})

    assert registry.lookup("https://other.example.com/a.jpg") == {}
    # 只是后缀像,并不是子域名
    assert registry.lookup("https://ximg.example.com/a.jpg") == {}
    assert registry.lookup("https://example.com/a.jpg") == {}
    assert registry.lookup("not a url") == {}


def test_lookup_merges_plugins_in_registration_order_case_insensitively() -> None:
    registry = PicHeaderRegistry()
    registry.register("1", {"example.com": {"Referer": "https://a/", "User-Agent": "UA-A"}})
    registry.register("2", {"img.example.com": {"referer": "https://b/"}})

    assert registry.lookup("https://img.example.com/a.jpg") == {
        "User-Agent": "UA-A",
        "referer": "https://b/",
    }
    assert registry.lookup("https://example.com/a.jpg") == {
        "Referer": "https://a/",
        "User-Agent": "UA-A",
    }


def test_register_replaces_declaration_and_empty_declaration_forgets() -> None:
    registry = PicHeaderRegistry()
    url = "https://img.example.com/a.jpg"

    registry.register("7", {"img.example.com": {"Cookie": "old"}})
    registry.register("7", {"img.example.com": {"Cookie": "new"}})
    assert registry.lookup(url) == {"Cookie": "new"}

    registry.register("7", {})
    assert registry.lookup(url) == {}


def test_persisted_declarations_are_read_back_by_a_fresh_registry(tmp_path: Path) -> None:
    store = tmp_path / "cache" / "pic-headers.json"
    registry = PicHeaderRegistry()
    registry.attach(store)
    registry.register("7", {"img.example.com": {"Cookie": "sid=abc"}})
    registry.register("8", {"other.example.net": {"Referer": "https://x/"}})
    registry.forget("8")

    reloaded = PicHeaderRegistry()
    reloaded.attach(store)

    assert reloaded.lookup("https://img.example.com/a.jpg") == {"Cookie": "sid=abc"}
    assert reloaded.lookup("https://other.example.net/a.jpg") == {}


def test_attach_keeps_in_memory_declarations_over_persisted_ones(tmp_path: Path) -> None:
    store = tmp_path / "pic-headers.json"
    stale = PicHeaderRegistry()
    stale.attach(store)
    stale.register("7", {"img.example.com": {"Cookie": "old"}})

    live = PicHeaderRegistry()
    live.register("7", {"img.example.com": {"Cookie": "fresh"}})
    live.attach(store)

    assert live.lookup("https://img.example.com/a.jpg") == {"Cookie": "fresh"}


def test_attach_ignores_missing_or_corrupt_store(tmp_path: Path) -> None:
    registry = PicHeaderRegistry()
    registry.attach(tmp_path / "missing" / "pic-headers.json")
    assert registry.lookup("https://img.example.com/a.jpg") == {}

    corrupt = tmp_path / "corrupt.json"
    corrupt.write_text("{not json", encoding="utf-8")
    registry.attach(corrupt)
    assert registry.lookup("https://img.example.com/a.jpg") == {}


def test_coerce_pic_headers_normalizes_hosts_and_values() -> None:
    assert coerce_pic_headers(
        {
            ".IMG.Example.com ": {"Cookie": " sid=abc ", "X-N": 1},
            "": {"Cookie": "x"},
            "wrong.example.com": "not-a-dict",
            "empty.example.com": {},
            "dropped.example.com": {"A": None, "B": ["x"], " ": "y"},
        }
    ) == {"img.example.com": {"Cookie": "sid=abc", "X-N": "1"}}
    assert coerce_pic_headers(None) == {}
    assert coerce_pic_headers(["img.example.com"]) == {}


def test_process_registry_round_trip(tmp_path: Path) -> None:
    image_headers_module.reset_pic_headers(tmp_path / "pic-headers.json")
    url = "https://img.example.com/a.jpg"

    image_headers_module.register_pic_headers("7", {"img.example.com": {"Cookie": "sid=abc"}})
    assert image_headers_module.lookup_pic_headers(url) == {"Cookie": "sid=abc"}

    image_headers_module.forget_pic_headers("7")
    assert image_headers_module.lookup_pic_headers(url) == {}
