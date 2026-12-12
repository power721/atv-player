"""站点隔离 Runtime(依赖加载/子爬虫/世代隔离)测试。"""

from __future__ import annotations

import sys
import types
from pathlib import Path

import pytest

import atv_player.plugins.compat.base.spider as compat_spider_module
from atv_player.plugins.runtime.loader import Runtime, SourceNotFoundError


@pytest.fixture(autouse=True)
def compat_base_installed():
    """被加载模块内的 `from base.spider import Spider` 需要全局 base 兼容层。"""
    package = types.ModuleType("base")
    package.spider = compat_spider_module
    previous_base = sys.modules.get("base")
    previous_spider = sys.modules.get("base.spider")
    sys.modules["base"] = package
    sys.modules["base.spider"] = compat_spider_module
    yield
    if previous_base is None:
        sys.modules.pop("base", None)
    else:
        sys.modules["base"] = previous_base
    if previous_spider is None:
        sys.modules.pop("base.spider", None)
    else:
        sys.modules["base.spider"] = previous_spider


def _write(path: Path, text: str) -> Path:
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(text, encoding="utf-8")
    return path


def _local_read(target) -> bytes:
    path = Path(str(target))
    if path.is_file():
        return path.read_bytes()
    raise SourceNotFoundError(str(target))


def make_runtime(tmp_path: Path, source: str, read=_local_read) -> Runtime:
    return Runtime(tmp_path / "runtime-cache", source, "site-1", read)


def test_load_reference_loads_sibling_helper(tmp_path: Path) -> None:
    _write(tmp_path / "main.py", "value = 1\n")
    _write(tmp_path / "helper.py", "helper_value = 'h'\n")
    runtime = make_runtime(tmp_path, str(tmp_path / "main.py"))

    helper = runtime.load_reference("helper")
    assert helper.helper_value == "h"
    assert helper.__name__.startswith(runtime.namespace + ".")
    assert helper.__name__ in sys.modules

    runtime.close()
    assert helper.__name__ not in sys.modules


def test_import_hook_routes_sibling_import_and_falls_back(tmp_path: Path) -> None:
    _write(tmp_path / "helper.py", "helper_value = 'h2'\n")
    _write(
        tmp_path / "main.py",
        "import helper\nimport json\nVALUE = helper.helper_value\n",
    )
    runtime = make_runtime(tmp_path, str(tmp_path / "main.py"))

    module = runtime.load_module("main")
    assert module.VALUE == "h2"
    # helper 进了站点命名空间;json 仍走系统 import
    helper_name = runtime.namespace + ".helper"
    assert helper_name in sys.modules
    assert module.json.dumps is sys.modules["json"].dumps

    runtime.close()


def test_missing_dependency_raises_module_not_found(tmp_path: Path) -> None:
    _write(tmp_path / "main.py", "x = 1\n")
    runtime = make_runtime(tmp_path, str(tmp_path / "main.py"))
    with pytest.raises(ModuleNotFoundError):
        runtime.load_module("ghost")
    runtime.close()


def test_get_dependence_style_declared_import(tmp_path: Path) -> None:
    _write(tmp_path / "util.py", "FLAG = 'declared'\n")
    entry = _write(
        tmp_path / "main.py",
        "import util\nfrom base.spider import Spider\n\n\nclass Spider(Spider):\n"
        "    def getDependence(self):\n        return ['util']\n"
        "    def init(self, extend=''):\n        self.loaded_flag = util.FLAG\n",
    )
    runtime = make_runtime(tmp_path, str(entry))
    module = runtime.load_module("main")
    spider = runtime.bind(module.Spider())
    runtime.prepare(spider)  # 依赖声明先落盘
    spider.init("")
    assert spider.loaded_flag == "declared"
    runtime.close()


SPIDER_CLASS_SOURCE = (
    "from base.spider import Spider\n\n\n"
    "class Spider(Spider):\n    marker = {marker!r}\n"
)


def test_runtime_spider_binds_subclass_and_site_key(tmp_path: Path) -> None:
    _write(tmp_path / "main.py", SPIDER_CLASS_SOURCE.format(marker="entry"))
    _write(tmp_path / "child.py", SPIDER_CLASS_SOURCE.format(marker="child"))
    runtime = make_runtime(tmp_path, str(tmp_path / "main.py"))
    parent = runtime.spider()
    child = runtime.spider("child")
    assert parent.marker == "entry" and child.marker == "child"
    assert parent.siteKey == "site-1" and child.siteKey == "site-1"

    parent.net = object()
    parent.local = object()
    parent.js = object()
    parent.dialog = object()
    runtime.bind_helpers(parent)
    assert child.net is parent.net and child.local is parent.local
    assert child.js is parent.js and child.dialog is parent.dialog

    runtime.close()


def test_runtime_spider_rejects_non_spider_class(tmp_path: Path) -> None:
    _write(tmp_path / "notspider.py", "class Spider:\n    pass\n")
    runtime = make_runtime(tmp_path, str(tmp_path / "notspider.py"))
    with pytest.raises(TypeError):
        runtime.spider("notspider")
    runtime.close()


def test_runtime_generation_isolation_between_loads(tmp_path: Path) -> None:
    _write(
        tmp_path / "main.py",
        "from base.spider import Spider\n\n\nclass Spider(Spider):\n    pass\n",
    )
    first = make_runtime(tmp_path, str(tmp_path / "main.py"))
    second = make_runtime(tmp_path, str(tmp_path / "main.py"))
    assert first.namespace != second.namespace
    first_spider = first.spider()
    second_spider = second.spider()
    assert type(first_spider) is not type(second_spider)

    first.close()
    # 第一代关闭不影响第二代
    second_spider.init("")
    second.close()
    assert first.directory not in sys.modules


def test_runtime_close_purges_meta_path_and_removes_directory(tmp_path: Path) -> None:
    _write(tmp_path / "main.py", "x = 1\n")
    runtime = make_runtime(tmp_path, str(tmp_path / "main.py"))
    assert runtime in sys.meta_path
    directory = Path(runtime.directory)
    assert directory.is_dir()

    runtime.close()
    assert runtime not in sys.meta_path
    assert not directory.exists()
    # 关闭后的查找器对 import 系统软失效(不抛异常)
    assert runtime.find_spec(runtime.namespace + ".main") is None
    with pytest.raises(RuntimeError):
        runtime.load_module("main")


def test_runtime_close_is_idempotent(tmp_path: Path) -> None:
    _write(tmp_path / "main.py", "x = 1\n")
    runtime = make_runtime(tmp_path, str(tmp_path / "main.py"))
    runtime.close()
    runtime.close()


def test_remote_source_resolves_relative_references(tmp_path) -> None:
    sources = {
        "https://example.com/dir/main.py": b"import helper\nV = helper.helper_value\n",
        "https://example.com/dir/helper.py": b"helper_value = 'remote'\n",
    }

    def read(target) -> bytes:
        url = str(target)
        if url in sources:
            return sources[url]
        raise SourceNotFoundError(url)

    runtime = Runtime(
        tmp_path / "cache", "https://example.com/dir/main.py", "site-remote", read
    )
    module = runtime.load_module("main")
    assert module.V == "remote"
    runtime.close()
