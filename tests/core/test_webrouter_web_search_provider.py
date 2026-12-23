"""Tests for the opt-in WebRouter web_search provider."""

from __future__ import annotations

import sys
import threading
from types import SimpleNamespace

import pytest

from core.tools import web_search_providers as wsp
from core.tools.config import ToolsConfig

web_router = pytest.importorskip("web_router")

SELECTED = ToolsConfig(web_search={"provider": "webrouter"})


def _fake_router(monkeypatch, *, results=(), error=None):
    calls: dict = {}

    class FakeRouter:
        def __init__(self, *args, **kwargs):
            calls["init"] = (args, kwargs)

        def __enter__(self):
            return self

        def __exit__(self, *exc):
            calls["closed"] = True
            return False

        def search(self, query, **kwargs):
            calls["search"] = (query, kwargs)
            if error is not None:
                raise error
            return SimpleNamespace(results=list(results))

    monkeypatch.setattr(web_router, "WebRouter", FakeRouter)
    return calls


def _result(url, title="T", description="", content=""):
    return SimpleNamespace(
        url=url, title=title, description=description, content=content
    )


def test_only_runs_when_selected():
    provider = wsp.WebRouterSearchProvider()
    assert provider.is_available(ToolsConfig()) is False
    assert provider.is_available(ToolsConfig(web_search={"provider": "auto"})) is False
    assert provider.is_available(SELECTED) is True


def test_registered_but_not_in_automatic_chain():
    registry = wsp.create_default_web_search_registry()
    assert registry.provider("webrouter") is not None
    candidates, explicit = registry.candidates(ToolsConfig())
    assert "webrouter" not in [provider.id for provider in candidates]
    assert explicit is False


async def test_keyless_search_ignores_environment_keys(monkeypatch):
    for name in ("TAVILY_API_KEY", "EXA_API_KEY", "NIMBLE_API_KEY", "PARALLEL_API_KEY"):
        monkeypatch.setenv(name, "unused-test-value")
    calls = _fake_router(
        monkeypatch,
        results=[
            _result("https://a.example/x", "<b>A</b>", description="desc &amp; more"),
            _result("/relative/link", "Dropped"),
            _result("https://b.example/y", "B", content="page text"),
            _result("https://c.example/z", "C"),
        ],
    )
    response = await wsp.WebRouterSearchProvider().search(
        query="hexis", max_results=2, config=SELECTED
    )
    assert calls["init"] == ((), {"use_environment": False})
    query, options = calls["search"]
    assert query == "hexis"
    assert options == {"max_results": 2, "timeout": 20.0, "data_apis": False}
    assert calls["closed"] is True
    assert response.provider_id == "webrouter"
    assert [(r.title, r.url, r.snippet, r.site_name) for r in response.results] == [
        ("A", "https://a.example/x", "desc & more", "a.example"),
        ("B", "https://b.example/y", "page text", "b.example"),
    ]


@pytest.mark.parametrize(
    "error, expected",
    [
        (web_router.DeadlineExceededError("nimble", 20.0), wsp.ToolErrorType.TIMEOUT),
        (
            web_router.BudgetExceededError({"exa-mcp": "deadline"}),
            wsp.ToolErrorType.TIMEOUT,
        ),
        (
            web_router.AllProvidersFailedError(
                "auto",
                "backend said: secret detail",
                {
                    name: web_router.ProviderError(name, "429", kind="rate_limit")
                    for name in ("nimble", "tavily")
                },
            ),
            wsp.ToolErrorType.RATE_LIMITED,
        ),
        (
            web_router.WebRouterError("backend said: secret detail"),
            wsp.ToolErrorType.EXECUTION_FAILED,
        ),
    ],
)
async def test_failures_are_typed_and_do_not_echo_details(monkeypatch, error, expected):
    _fake_router(monkeypatch, error=error)
    with pytest.raises(wsp.WebSearchProviderError, match="choose another") as raised:
        await wsp.WebRouterSearchProvider().search(
            query="q", max_results=3, config=SELECTED
        )
    assert raised.value.error_type == expected
    assert "secret detail" not in str(raised.value)


async def test_missing_package_points_to_python_311(monkeypatch):
    monkeypatch.setitem(sys.modules, "web_router", None)
    with pytest.raises(wsp.WebSearchProviderError, match="Python 3.11") as raised:
        await wsp.WebRouterSearchProvider().search(
            query="q", max_results=3, config=SELECTED
        )
    assert raised.value.error_type == wsp.ToolErrorType.MISSING_CONFIG


def test_status_is_unavailable_without_the_package(monkeypatch):
    monkeypatch.setitem(sys.modules, "web_router", None)
    statuses = wsp.create_default_web_search_registry().statuses(SELECTED)
    status = next(s for s in statuses if s.id == "webrouter")
    assert status.configured is True
    assert status.available is False
    assert "Python 3.11+" in status.reason


async def test_wait_is_bounded_when_the_search_stalls(monkeypatch):
    release = threading.Event()
    _fake_router(monkeypatch)
    monkeypatch.setattr(
        web_router.WebRouter, "search", lambda self, query, **kwargs: release.wait(10)
    )
    monkeypatch.setattr(wsp.WebRouterSearchProvider, "_TIMEOUT_SECONDS", 0.05)
    try:
        with pytest.raises(wsp.WebSearchProviderError, match="timed out") as raised:
            await wsp.WebRouterSearchProvider().search(
                query="q", max_results=3, config=SELECTED
            )
    finally:
        release.set()
    assert raised.value.error_type == wsp.ToolErrorType.TIMEOUT


async def test_explicit_selection_does_not_fall_back(monkeypatch):
    _fake_router(monkeypatch, error=web_router.WebRouterError("down"))
    registry = wsp.create_default_web_search_registry()
    with pytest.raises(wsp.WebSearchProviderError):
        await registry.search(query="q", max_results=3, config=SELECTED)


def test_cli_accepts_webrouter():
    from apps.hexis_cli import build_parser

    args = build_parser().parse_args(
        ["tools", "web-search", "set-provider", "webrouter"]
    )
    assert args.provider == "webrouter"
