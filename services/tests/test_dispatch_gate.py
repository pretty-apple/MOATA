from contextlib import nullcontext

import api
from matching import proposals


def test_dispatch_stays_off_unless_enabled(monkeypatch):
    monkeypatch.delenv("DISPATCH_ENABLED", raising=False)
    assert isinstance(api.dispatch_process(), nullcontext)
    assert proposals._dispatch is None
    monkeypatch.setenv("DISPATCH_ENABLED", "1")
    assert not isinstance(api.dispatch_process(), nullcontext)
