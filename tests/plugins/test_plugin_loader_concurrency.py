"""Two profiles' scheduled agents can load the same plugin for the first time at the same moment."""
import logging
import sys
import threading
from types import SimpleNamespace

from plugins import plugin_loader


def test_second_thread_never_gets_a_half_imported_plugin(tmp_path, monkeypatch):
    gate = SimpleNamespace(importing=threading.Event(), finish=threading.Event())
    monkeypatch.setitem(sys.modules, "slow_plugin_gate", gate)
    (tmp_path / "__init__.py").write_text(
        "import slow_plugin_gate as gate\n"
        "gate.importing.set()\n"
        "gate.finish.wait(30)\n"
        "def register(ctx): pass\n")
    usable = []

    def load():
        module = plugin_loader.load_plugin_module(
            "slow_plugins.under_test", tmp_path, parents=(), logger=logging.getLogger(__name__))
        usable.append(hasattr(module, "register"))

    first, second = threading.Thread(target=load), threading.Thread(target=load)
    first.start()
    try:
        assert gate.importing.wait(30)
        second.start()
        second.join(0.5)  # long enough to return early, if it is going to
    finally:
        gate.finish.set()
        first.join(30)
        second.join(30)
        sys.modules.pop("slow_plugins.under_test", None)
    assert usable == [True, True]
