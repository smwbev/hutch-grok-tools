"""hutch-grok-tools — x_search helper resolution across Hermes layouts. No network.

Covers the three ways the plugin can find its helpers:

* ``plugins.web.xai.x_search`` — Hermes after 2026-11-30 (v0.23.6+);
* ``tools.x_search_tool`` — Hermes 0.21.3 … 0.23.5;
* the vendored ``_x_search_compat.py`` — any future layout where neither exists.

Whichever core module is importable in the running tree is also checked against the vendored
copy, so upstream drift fails CI instead of surfacing in a user's session.
"""

from __future__ import annotations

import importlib
import inspect
import json
import logging
import sys
import types

import pytest
import requests

from test_x_search_override import FIXTURE, _Ctx, _capture_post, _load_plugin, _response


@pytest.fixture
def plugin(monkeypatch):
    mod = _load_plugin("hutch_grok_tools_compat_under_test")
    monkeypatch.setenv("HUTCH_API_KEY", "hutch-test-key")
    monkeypatch.setenv("HUTCH_BASE_URL", "https://relay.test.example/v1")
    return mod


def _live_core():
    """The first core module the running Hermes tree provides, or None."""
    for name in ("plugins.web.xai.x_search", "tools.x_search_tool"):
        try:
            return importlib.import_module(name)
        except ImportError:
            continue
    return None


def _hide(monkeypatch, *names):
    """Make ``import <name>`` fail as if the module did not exist in this Hermes tree."""
    real_import = importlib.import_module

    def fake(name, *a, **k):
        if name in names:
            raise ImportError(f"No module named {name!r}")
        return real_import(name, *a, **k)

    monkeypatch.setattr(importlib, "import_module", fake)


def _fake_core(plugin, *, drop=()):
    """A stand-in core module built from the vendored copy, minus *drop* seams."""
    vendored = importlib.import_module(plugin.__name__ + "._x_search_compat")
    mod = types.ModuleType("fake_core")
    for seam in plugin._CORE_SEAMS:
        if seam not in drop:
            setattr(mod, seam, getattr(vendored, seam))
    return mod


# ---------------------------------------------------------------- resolution order


def test_prefers_the_live_core_module(plugin):
    live = _live_core()
    if live is None:
        pytest.skip("no Hermes core x_search module in this tree")
    assert plugin._core() is live
    assert plugin.core_source() == live.__name__


def test_new_layout_wins_over_old(plugin, monkeypatch):
    new, old = _fake_core(plugin), _fake_core(plugin)
    monkeypatch.setitem(sys.modules, "plugins.web.xai.x_search", new)
    monkeypatch.setitem(sys.modules, "tools.x_search_tool", old)
    assert plugin._core() is new
    assert plugin.core_source() == "plugins.web.xai.x_search"


def test_old_layout_used_when_new_is_absent(plugin, monkeypatch):
    """Hermes 0.21.3 … 0.23.5: only tools/x_search_tool.py exists."""
    old = _fake_core(plugin)
    monkeypatch.setitem(sys.modules, "tools.x_search_tool", old)
    _hide(monkeypatch, "plugins.web.xai.x_search")
    assert plugin._core() is old
    assert plugin.core_source() == "tools.x_search_tool"


def test_core_missing_a_seam_is_skipped(plugin, monkeypatch):
    """A core that renamed one private helper must not be half-used."""
    monkeypatch.setitem(sys.modules, "plugins.web.xai.x_search",
                        _fake_core(plugin, drop=("_post_with_retries",)))
    old = _fake_core(plugin)
    monkeypatch.setitem(sys.modules, "tools.x_search_tool", old)
    assert plugin._core() is old


def test_vendored_copy_when_no_core_layout_exists(plugin, monkeypatch, caplog):
    _hide(monkeypatch, "plugins.web.xai.x_search", "tools.x_search_tool")
    with caplog.at_level(logging.WARNING):
        mod = plugin._core()
        plugin._core()
    assert getattr(mod, "SOURCE", None) == "vendored"
    assert plugin.core_source() == "vendored"
    warnings = [r.getMessage() for r in caplog.records if "vendored copy" in r.getMessage()]
    assert len(warnings) == 1, "the fallback is announced once, not on every call"
    assert "not importable" in warnings[0]


# ---------------------------------------------------------------- end to end on the fallback


def test_register_and_call_work_on_the_vendored_copy(plugin, monkeypatch):
    """The whole point of 1.1.1: no core layout at all still yields a working x_search."""
    _hide(monkeypatch, "plugins.web.xai.x_search", "tools.x_search_tool")
    ctx = _Ctx()
    plugin.register(ctx)
    assert len(ctx.calls) == 1 and ctx.calls[0]["name"] == "x_search"
    assert "HUTCH_API_KEY" in ctx.calls[0]["schema"]["description"]

    fixture = json.loads(FIXTURE.read_text())
    seen = _capture_post(monkeypatch, _response(200, fixture))
    out = json.loads(ctx.calls[0]["handler"]({"query": "q", "allowed_x_handles": ["NousResearch"]}))
    assert out["success"] is True and out["provider"] == "hutch"
    assert out["inline_citations"]
    assert seen["url"] == "https://relay.test.example/v1/responses"
    assert seen["json"]["tools"][0] == {"type": "x_search", "allowed_x_handles": ["NousResearch"]}


def test_vendored_retry_loop_retries_5xx(plugin, monkeypatch):
    _hide(monkeypatch, "plugins.web.xai.x_search", "tools.x_search_tool")
    import time
    monkeypatch.setattr(time, "sleep", lambda *_: None)
    fixture = json.loads(FIXTURE.read_text())
    replies = [_response(502, {"error": "bad gateway"}), _response(200, fixture)]
    monkeypatch.setattr(requests, "post", lambda *a, **k: replies.pop(0))
    out = json.loads(plugin._handle_hutch_x_search({"query": "q"}))
    assert out["success"] is True and replies == []


# ---------------------------------------------------------------- drift guard


def test_vendored_copy_matches_the_live_core():
    """Same schema, constants and helper behaviour as whatever core this tree ships. When this
    fails, upstream changed x_search: re-sync ``_x_search_compat.py`` and bump the plugin."""
    live = _live_core()
    if live is None:
        pytest.skip("no Hermes core x_search module in this tree")
    assert live is not None
    plugin = _load_plugin("hutch_grok_tools_drift_probe")
    vendored = importlib.import_module("hutch_grok_tools_drift_probe._x_search_compat")

    # Parameters must match exactly (they are what the model sends); the description is cosmetic
    # and the live one is used whenever core exists, so only its availability marker is checked.
    assert vendored.X_SEARCH_SCHEMA["name"] == live.X_SEARCH_SCHEMA["name"]
    assert vendored.X_SEARCH_SCHEMA["parameters"] == live.X_SEARCH_SCHEMA["parameters"]
    for schema in (vendored.X_SEARCH_SCHEMA, live.X_SEARCH_SCHEMA):
        assert plugin._CORE_AVAILABILITY_MARKER in schema["description"]
    for const in ("DEFAULT_X_SEARCH_MODEL", "DEFAULT_X_SEARCH_TIMEOUT_SECONDS"):
        assert getattr(vendored, const) == getattr(live, const), const

    def _shape(fn):  # names, kinds, defaults — not annotation spelling (Dict vs dict across versions)
        return [(p.name, p.kind, p.default) for p in inspect.signature(fn).parameters.values()]

    for seam in plugin._CORE_SEAMS:
        fn = getattr(live, seam)
        if callable(fn):
            assert _shape(getattr(vendored, seam)) == _shape(fn), seam

    fixture = json.loads(FIXTURE.read_text())
    assert vendored._extract_response_text(fixture) == live._extract_response_text(fixture)
    assert vendored._extract_inline_citations(fixture) == live._extract_inline_citations(fixture)
    args = (["@a", "b"], None, "2026-01-01", "2026-02-01", True, False)
    assert vendored._build_x_search_tool_def(*args) == live._build_x_search_tool_def(*args)
    for bad in ((["a"], ["b"], "", "", False, False), (None, None, "nope", "", False, False)):
        with pytest.raises(ValueError) as v_err:
            vendored._build_x_search_tool_def(*bad)
        with pytest.raises(ValueError) as l_err:
            live._build_x_search_tool_def(*bad)
        assert str(v_err.value) == str(l_err.value)
