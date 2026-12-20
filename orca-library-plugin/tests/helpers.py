"""Shared test helpers: load the plugins with the stub `orca` module, make engines, pump messages."""

import importlib.util
import os
import shutil
import sys
import tempfile
import time
import unittest

HERE = os.path.dirname(os.path.abspath(__file__))
PLUGIN_ROOT = os.path.dirname(HERE)
LIBRARY_PY = os.path.join(PLUGIN_ROOT, "library", "library.py")
LIBRARY_TEST_PY = os.path.join(PLUGIN_ROOT, "library_test", "library_test.py")

if HERE not in sys.path:
    sys.path.insert(0, HERE)
import orca  # noqa: E402  (the stub in this folder)

sys.modules["orca"] = orca

_loaded = {}


def load(path, name):
    if name in _loaded:
        return _loaded[name]
    spec = importlib.util.spec_from_file_location(name, path)
    mod = importlib.util.module_from_spec(spec)
    sys.modules[name] = mod
    spec.loader.exec_module(mod)
    _loaded[name] = mod
    return mod


def library():
    return load(LIBRARY_PY, "orca_library_plugin")


def library_test():
    return load(LIBRARY_TEST_PY, "orca_library_test_plugin")


def pump(engine, timeout=10.0, until=None):
    """Call engine.drain() until nothing is busy (or `until(items)` is true). Returns all items."""
    items = []
    end = time.time() + timeout
    while True:
        d = engine.drain()
        items.extend(d["items"])
        if until is not None and until(items):
            return items
        if until is None and d["busy"] == 0 and not d["items"]:
            return items
        if time.time() > end:
            raise AssertionError("engine still busy after %.1fs; items so far: %r"
                                 % (timeout, [i.get("type") for i in items]))
        time.sleep(0.01)


def of_type(items, t):
    return [i for i in items if i.get("type") == t]


class EngineCase(unittest.TestCase):
    """A fresh Engine per test, with its storage in a temp folder."""

    def setUp(self):
        self.lib = library()
        self.tmp = tempfile.mkdtemp(prefix="orca-lib-test-")
        self.storage = os.path.join(self.tmp, "storage")
        os.makedirs(self.storage)
        orca.set_storage(self.storage)
        self.engines = []
        self.engine = self.new_engine()

    def new_engine(self, start=True):
        e = self.lib.Engine()
        e.storage = self.storage
        if start:
            e.start()
        self.engines.append(e)
        return e

    def tearDown(self):
        for e in self.engines:
            e.stop.set()
        orca.set_storage(None)
        shutil.rmtree(self.tmp, ignore_errors=True)

    def send(self, data, engine=None, timeout=10.0, until=None):
        e = engine or self.engine
        e.handle(data)
        return pump(e, timeout=timeout, until=until)

    def hello(self, engine=None):
        return self.send({"type": "hello"}, engine=engine)

    def write_settings(self, data):
        import json
        with open(os.path.join(self.storage, "library_settings.json"), "w", encoding="utf-8") as f:
            json.dump(data, f)
