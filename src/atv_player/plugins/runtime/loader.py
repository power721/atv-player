"""站点隔离的 Python 爬虫 Runtime(依赖与子爬虫加载、生命周期)。

移植自参考实现(FongMi/TV chaquo runtime/loader.py,纯 Python 无 Java 依赖),
按 atv_player.plugins.loader 的装配方式调整:
- 入口爬虫仍由 atv-player 的加载器 exec(含 secspider 解密路径);本 Runtime
  只负责 `getDependence` 声明的依赖预载、`loadModule`/`loadSpider` 的相对源
  解析、模块/子爬虫的世代隔离与释放。
- `_import` 钩子注入到入口模块的 builtins,使入口与依赖模块内的
  `import helper` 路由到本 Runtime(未知名称回落到系统 import)。
- `close()` 清 meta_path 查找器、purge 命名空间 sys.modules 条目、删除世代目录。
"""

from __future__ import annotations

import builtins
import hashlib
import importlib
import json
import logging
import os
import shutil
import sys
import threading
import types
import uuid
from importlib.machinery import ModuleSpec

logger = logging.getLogger(__name__)

try:  # pragma: no cover - CPython 内部实现,仅循环依赖解锁用
    from importlib._bootstrap import _lock_unlock_module, _ModuleLockManager
except ImportError:  # pragma: no cover
    _ModuleLockManager = None
    _lock_unlock_module = None


class SourceNotFoundError(FileNotFoundError):
    """声明的依赖源不存在(本地缺失或远端 404)。"""


def cleanup_failure(failure, error):
    """把两次清理的错误串成一条异常链,返回首个失败。"""
    if failure is None:
        return error
    contexts = set()
    current = failure
    while current is not None and id(current) not in contexts:
        if current is error:
            return failure
        contexts.add(id(current))
        current = current.__context__
    current = error
    while current.__context__ is not None and id(current.__context__) not in contexts:
        contexts.add(id(current.__context__))
        current = current.__context__
    current.__context__ = failure.__context__
    failure.__context__ = error
    return failure


def raise_failure(failure):
    context = failure.__context__
    try:
        raise failure
    except BaseException:
        failure.__context__ = context
        raise


class _Load:
    def __init__(self):
        self.owner = threading.get_ident()
        self.done = threading.Event()
        self.value = None
        self.error = None


class Runtime:
    """一个插件实例一份;模块与文件缓存按站点、来源、世代隔离。"""

    def __init__(
        self, cache, source, site_key, read, entry_module_name: str = ""
    ) -> None:
        from urllib.parse import urlsplit

        identity = hashlib.sha256(
            json.dumps([site_key, source], ensure_ascii=False).encode()
        ).hexdigest()
        generation = uuid.uuid4().hex
        self._cache = os.path.realpath(cache)
        self.directory = os.path.join(self._cache, identity, generation)
        self.namespace = "_tv_py_" + generation
        self.source = source
        self.site_key = site_key
        entry = os.path.basename(urlsplit(str(source)).path).removesuffix(".py")
        self.entry = entry if entry.isidentifier() else "spider"
        self.entry_module_name = entry_module_name
        self._read = read
        self._lock = threading.RLock()
        self._closed = False
        self._modules: dict[str, types.ModuleType] = {}
        self._spiders: dict[int, object] = {}
        self._files: dict[str, tuple[str, bytes]] = {}
        self._references: dict[str, str] = {}
        self._declared: set[str] = set()
        self._downloads: dict[str, _Load] = {}
        self._loading: dict[str, _Load] = {}
        self._waiting: dict[int, int] = {}
        self._executing = threading.local()
        os.makedirs(self.directory, exist_ok=True)
        self._package("")
        sys.meta_path.insert(0, self)

    # ── 开合状态 ─────────────────────────────────────────────────────────────

    def _check_open(self) -> None:
        if self._closed:
            raise RuntimeError("Python spider runtime is closed")

    def _name(self, name) -> str:
        reference = str(name).removeprefix("./").removesuffix(".py")
        if not reference:
            raise ValueError("invalid Python dependency name")
        name = reference.replace("/", ".")
        with self._lock:
            self._check_open()
            if any(not part.isidentifier() for part in reference.split("/")):
                name = "_file_" + hashlib.sha256(reference.encode()).hexdigest()
                self._references[name] = reference + ".py"
        return name

    # ── 模块注册表 ───────────────────────────────────────────────────────────

    def _package(self, name: str) -> types.ModuleType:
        full_name = self.namespace + ("." + name if name else "")
        if _ModuleLockManager is not None:
            with _ModuleLockManager(full_name), self._lock:
                self._check_open()
                if name in self._modules:
                    return self._modules[name]
                module = self._new_package(full_name, name)
                self._register(name, module)
                return module
        with self._lock:
            self._check_open()
            if name in self._modules:
                return self._modules[name]
            module = self._new_package(full_name, name)
            self._register(name, module)
            return module

    def _new_package(self, full_name: str, name: str) -> types.ModuleType:
        module = types.ModuleType(full_name)
        module.__package__ = full_name
        module.__path__ = [
            os.path.join(self.directory, *name.split(".")) if name else self.directory
        ]
        module.__spec__ = ModuleSpec(full_name, loader=self, is_package=True)
        return module

    def _register(self, name: str, module: types.ModuleType) -> None:
        self._modules[name] = module
        sys.modules[module.__name__] = module
        if name:
            parent, _, child = name.rpartition(".")
            setattr(self._modules[parent], child, module)

    def _remove(self, name: str, module: types.ModuleType) -> None:
        if self._modules.get(name) is not module:
            return
        self._modules.pop(name)
        if sys.modules.get(module.__name__) is module:
            sys.modules.pop(module.__name__)
        parent, _, child = name.rpartition(".")
        parent_module = self._modules.get(parent)
        if getattr(parent_module, child, None) is module:
            delattr(parent_module, child)

    # ── 源解析与下载 ─────────────────────────────────────────────────────────

    def _resolve(self, reference: str) -> str:
        from urllib.parse import urljoin, urlsplit

        if urlsplit(str(self.source)).scheme in ("http", "https", "file"):
            return urljoin(self.source, reference)
        return os.path.join(
            os.path.dirname(os.path.abspath(str(self.source))), reference
        )

    def _download(self, name: str, source=None):
        with self._lock:
            self._check_open()
            if name in self._files:
                return self._files[name]
            pending = self._downloads.get(name)
            if pending is None:
                pending = self._downloads[name] = _Load()
                owner = True
            else:
                owner = False
            reference = self._references.get(name, name.replace(".", "/") + ".py")
        if not owner:
            return self._wait(pending)
        try:
            payload = self._read(
                source if source is not None else self._resolve(reference)
            )
            return self._save_download(name, payload, pending)
        except BaseException as error:
            with self._lock:
                self._downloads.pop(name, None)
                pending.error = error
                pending.done.set()
            raise

    def _save_download(self, name: str, payload: bytes, pending: _Load):
        path = os.path.join(self.directory, *name.split(".")) + ".py"
        with self._lock:
            self._check_open()
            os.makedirs(os.path.dirname(path), exist_ok=True)
            with open(path, "wb") as stream:
                stream.write(payload)
            pending.value = self._files[name] = (path, payload)
            self._downloads.pop(name)
            pending.done.set()
        return pending.value

    def _wait(self, pending: _Load, name: str | None = None):
        thread = threading.get_ident()
        with self._lock:
            self._check_open()
            if pending.done.is_set():
                if pending.error is not None:
                    raise pending.error
                return pending.value
            self._waiting[thread] = pending.owner
            owner = pending.owner
            while owner in self._waiting and owner != thread:
                owner = self._waiting[owner]
            if owner == thread:
                self._waiting.pop(thread)
                if name in self._modules:
                    return self._modules[name]
                raise ImportError("Circular Python source loading")
        try:
            pending.done.wait()
            with self._lock:
                self._check_open()
                if pending.error is not None:
                    raise pending.error
                return pending.value
        finally:
            with self._lock:
                self._waiting.pop(thread, None)

    def load_reference(self, reference) -> types.ModuleType:
        return self.load_module(self._name(reference))

    def _parents(self, name: str) -> None:
        parts = name.split(".")
        for index in range(1, len(parts)):
            self._load_parent(".".join(parts[:index]))

    def _load_parent(self, parent: str) -> None:
        with self._lock:
            self._check_open()
            initializer = parent + ".__init__"
            initialize = (
                initializer in self._declared
                or initializer in self._files
                or parent in self._loading
            )
        if initialize:
            self.load_module(parent)
        else:
            self._package(parent)

    # ── meta_path 查找器 ─────────────────────────────────────────────────────

    def find_spec(self, fullname, path=None, target=None):
        # 关闭后软返回 None:meta_path 移除存在跨线程竞态,不能让 import 系统看到异常
        if self._closed or not fullname.startswith(self.namespace + "."):
            return None
        name = fullname[len(self.namespace) + 1 :]
        with self._lock:
            self._check_open()
            known = self._declared | self._files.keys()
            package = name + ".__init__" in known or any(
                item.startswith(name + ".") for item in known
            )
        return ModuleSpec(fullname, self, is_package=package)

    def create_module(self, spec):
        return None

    def exec_module(self, module):
        name = module.__name__[len(self.namespace) + 1 :]
        self._execute_module(name, module)

    def _configure_module(
        self, path: str, package: bool, module: types.ModuleType
    ) -> None:
        module.__file__ = path
        module.__package__ = (
            module.__name__ if package else module.__name__.rpartition(".")[0]
        )
        module.__spec__.origin = path
        if package:
            module.__path__ = [os.path.dirname(path)]
        module.__dict__["__builtins__"] = {**vars(builtins), "__import__": self._import}

    def _restore(
        self, name: str, module: types.ModuleType, snapshot: dict | None
    ) -> None:
        if snapshot is None or self._modules.get(name) is not module:
            self._remove(name, module)
            return
        module.__dict__.clear()
        module.__dict__.update(snapshot)
        for child_name, child in self._modules.items():
            parent, _, attribute = child_name.rpartition(".")
            if parent == name:
                setattr(module, attribute, child)

    def load_module(self, name: str) -> types.ModuleType:
        name = name.removesuffix(".__init__")
        self._parents(name)
        with self._lock:
            self._check_open()
            module = self._modules.get(name)
            pending = self._loading.get(name)
            upgrade = (
                pending is None
                and module is not None
                and module.__spec__.origin is None
                and name + ".__init__" in self._declared | self._files.keys()
            )
        if pending is not None:
            return self._await_module(name, pending)
        if upgrade:
            return self._initialize_package(name, module)
        module = importlib.import_module(self.namespace + "." + name)
        with self._lock:
            self._check_open()
        return module

    def _await_module(self, name: str, pending: _Load):
        if not getattr(self._executing, "depth", 0):
            return self._wait(pending, name)
        if _lock_unlock_module is not None:
            _lock_unlock_module(self.namespace + "." + name)
        with self._lock:
            self._check_open()
            if pending.error is not None:
                raise pending.error
            return self._modules[name]

    def _initialize_package(
        self, name: str, module: types.ModuleType
    ) -> types.ModuleType:
        if _ModuleLockManager is not None:
            with _ModuleLockManager(module.__name__):
                with self._lock:
                    self._check_open()
                    if module.__spec__.origin is not None:
                        return module
                    snapshot = module.__dict__.copy()
                    module.__spec__ = ModuleSpec(module.__name__, self, is_package=True)
                    module.__spec__._initializing = True
                try:
                    self._execute_module(name, module, snapshot)
                finally:
                    module.__spec__._initializing = False
            return module
        snapshot = module.__dict__.copy()
        self._execute_module(name, module, snapshot)
        return module

    def _execute_module(
        self, name: str, module: types.ModuleType, snapshot: dict | None = None
    ) -> None:
        with self._lock:
            self._check_open()
            known = self._declared | self._files.keys()
            package = name + ".__init__" in known
            pending = self._loading[name] = _Load()
            self._register(name, module)
        depth = getattr(self._executing, "depth", 0)
        self._executing.depth = depth + 1
        try:
            self._evaluate_module(name, module, known, package)
            self._complete_module(name, module, pending)
        except BaseException as error:
            self._fail_module(name, module, snapshot, pending, error)
            raise
        finally:
            self._executing.depth = depth

    def _evaluate_module(
        self, name: str, module: types.ModuleType, known: set, package: bool
    ) -> None:
        if package or not any(item.startswith(name + ".") for item in known):
            path, payload = self._module_source(name, package)
            self._configure_module(path, package, module)
            exec(compile(payload, path, "exec"), module.__dict__)
        else:
            module.__path__ = [os.path.join(self.directory, *name.split("."))]

    def _module_source(self, name: str, package: bool):
        try:
            return self._download(name + ".__init__" if package else name)
        except SourceNotFoundError as error:
            raise ModuleNotFoundError(
                "No module named '" + name + "'", name=name
            ) from error

    def _complete_module(
        self, name: str, module: types.ModuleType, pending: _Load
    ) -> None:
        with self._lock:
            self._check_open()
            pending.value = module
            self._loading.pop(name)
            pending.done.set()

    def _fail_module(
        self,
        name: str,
        module: types.ModuleType,
        snapshot: dict | None,
        pending: _Load,
        error,
    ) -> None:
        with self._lock:
            self._restore(name, module, snapshot)
            self._loading.pop(name, None)
            pending.error = error
            pending.done.set()

    # ── 自定义 import 钩子 ───────────────────────────────────────────────────

    def _import(self, name, globals=None, locals=None, fromlist=(), level=0):
        with self._lock:
            self._check_open()
            known = any(
                item == name or item.startswith(name + ".")
                for item in self._declared | self._files.keys()
            )
        if level:
            package = (globals or {}).get("__package__", "")
            prefix = package.split(".")
            if level > len(prefix) or prefix[0] != self.namespace:
                raise ImportError("relative import outside Python spider runtime")
            local_name = ".".join(prefix[1 : len(prefix) - level + 1])
            local_name = ".".join(filter(None, (local_name, name)))
            module = self.load_module(local_name) if local_name else self._package("")
        elif known:
            module = self.load_module(name)
        else:
            try:
                return builtins.__import__(name, globals, locals, fromlist, level)
            except ModuleNotFoundError as error:
                if error.name != name.split(".")[0]:
                    raise
                try:
                    self._download(name)
                except SourceNotFoundError:
                    raise error from None
                module = self.load_module(name)
        if fromlist:
            self._import_children(module, fromlist)
            return module
        with self._lock:
            self._check_open()
            return self._modules[name.split(".")[0]] if not level else module

    def _import_children(
        self, module: types.ModuleType, fromlist, recursive: bool = False
    ) -> None:
        for item in fromlist:
            if not isinstance(item, str):
                raise TypeError("Import names must be strings")
            if item == "*":
                if not recursive and hasattr(module, "__all__"):
                    self._import_children(module, module.__all__, True)
            else:
                self._import_child(module, item)

    def _import_child(self, module: types.ModuleType, item: str) -> None:
        if hasattr(module, "__path__"):
            child = ".".join(
                filter(
                    None,
                    (module.__name__.removeprefix(self.namespace).lstrip("."), item),
                )
            )
            with self._lock:
                self._check_open()
                loading = self._modules.get(child) if child in self._loading else None
            if (
                not hasattr(module, item)
                or loading is not None
                and getattr(module, item) is loading
            ):
                self.load_module(child)

    # ── 子爬虫 ──────────────────────────────────────────────────────────────

    def spider(self, name=None):
        from base.spider import Spider

        name = self.entry if name is None else self._name(name)
        module = self.load_module(name)
        cls = getattr(module, "Spider", None)
        if not isinstance(cls, type) or cls is Spider or not issubclass(cls, Spider):
            raise TypeError("Python source must export a Spider subclass")
        cls.runtime = self
        cls.siteKey = self.site_key
        return self.bind(cls())

    def bind(self, spider) -> object:
        """把入口/子爬虫登记到本 Runtime,注入 runtime 与 siteKey。"""
        with self._lock:
            self._check_open()
            spider.runtime = self
            spider.siteKey = self.site_key
            self._spiders[id(spider)] = spider
        return spider

    def bind_helpers(self, spider) -> None:
        """把入口爬虫的 net/local/js/dialog 共享给已登记的子爬虫。"""
        with self._lock:
            self._check_open()
            helpers = (
                getattr(spider, "net", None),
                getattr(spider, "local", None),
                getattr(spider, "js", None),
                getattr(spider, "dialog", None),
            )
            for child in self._spiders.values():
                if child is not spider:
                    child.net, child.local, child.js, child.dialog = helpers

    def prepare(self, spider) -> None:
        """init 前调用:getDependence 声明的依赖先落盘(声明后 init 里可 import)。"""
        names = [
            self._name(name)
            for name in getattr(spider, "getDependence", lambda: [])() or []
        ]
        with self._lock:
            self._check_open()
            self._declared.update(names)
        for name in names:
            self._download(name)

    # ── 释放 ────────────────────────────────────────────────────────────────

    def close(self) -> None:
        with self._lock:
            directory = os.path.realpath(self.directory)
            if (
                os.path.commonpath((directory, self._cache)) != self._cache
                or directory == self._cache
            ):
                raise ValueError("Python runtime directory is outside its cache")
            if not self._closed:
                self._close_modules()
            self._remove_directory(directory)

    def _close_modules(self) -> None:
        self._closed = True
        try:
            sys.meta_path.remove(self)
        except ValueError:
            pass
        for name in list(sys.modules):
            if name == self.namespace or name.startswith(self.namespace + "."):
                sys.modules.pop(name)
        if self.entry_module_name:
            sys.modules.pop(self.entry_module_name, None)
        self._modules.clear()
        self._spiders.clear()
        self._files.clear()
        self._references.clear()
        self._declared.clear()
        for pending in (*self._downloads.values(), *self._loading.values()):
            pending.done.set()
        self._downloads.clear()
        self._loading.clear()

    def _remove_directory(self, directory: str) -> None:
        try:
            shutil.rmtree(directory)
        except FileNotFoundError:
            pass
        except OSError:
            logger.debug(
                "Spider runtime directory removal failed dir=%s",
                directory,
                exc_info=True,
            )


__all__ = ["Runtime", "SourceNotFoundError", "cleanup_failure", "raise_failure"]
