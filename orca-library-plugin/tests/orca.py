"""Stand-in for OrcaSlicer's `orca` module, so the plugins can be imported in tests.

Only the parts the plugins use are here. Tests point storage at a temp folder
with set_storage(path).
"""

import types

_state = {"storage": None}


def set_storage(path):
    _state["storage"] = path


def _storage():
    if _state["storage"] is None:
        raise RuntimeError("test storage not set")
    return _state["storage"]


host = types.SimpleNamespace(plugin=types.SimpleNamespace(storage=_storage))


class _PagesPluginCapabilityBase:
    def __init__(self):
        self.messages = []

    def post_message(self, data):
        if not hasattr(self, "messages"):
            self.messages = []
        self.messages.append(data)


pages = types.SimpleNamespace(PagesPluginCapabilityBase=_PagesPluginCapabilityBase)


class base:  # noqa: N801  (matches orca.base)
    pass


def plugin(cls):
    return cls


permissions = []
capabilities = []


def request_permissions(**kw):
    permissions.append(kw)


def register_capability(cap):
    capabilities.append(cap)
