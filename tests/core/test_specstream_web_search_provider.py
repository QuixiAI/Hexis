"""Tests for the opt-in SpecStream web_search provider."""

from __future__ import annotations

import json

import httpx
import pytest

from core import integration_reliability
from core.tools import web_search_providers as wsp
from core.tools.config import ToolsConfig


@pytest.fixture(autouse=True)
def _no_env_keys(monkeypatch):
    for name in (
        "SPECSTREAM_API_KEY",
        "TAVILY_API_KEY",
        "BRAVE_SEARCH_API_KEY",
        "KEENABLE_API_KEY",
        "SEARXNG_URL",
    ):
        monkeypatch.delenv(name, raising=False)


def _capture(monkeypatch, payload):
    captured: dict = {}

    async def _request_json(provider, method, url, **kwargs):
        captured.update(provider=provider, method=method, url=url, **kwargs)
        return payload

    monkeypatch.setattr(wsp, "request_json", _request_json)
    return captured


def _keyed() -> ToolsConfig:
    return ToolsConfig(api_keys={"specstream": "ss-test"})


def test_only_available_with_a_key(monkeypatch):
    provider = wsp.SpecStreamSearchProvider()
    assert provider.is_available(ToolsConfig()) is False
    assert (
        provider.is_available(ToolsConfig(web_search={"provider": "specstream"}))
        is False
    )
    assert provider.is_available(_keyed()) is True
    monkeypatch.setenv("SPECSTREAM_API_KEY", "ss-env")
    assert provider.is_available(ToolsConfig()) is True


def test_registered_after_existing_providers_and_not_in_default_chain():
    registry = wsp.create_default_web_search_registry()
    ids = [provider.id for provider in registry.providers]
    assert ids == [
        "tavily",
        "brave",
        "keenable",
        "specstream",
        "searxng",
        "duckduckgo_lite",
        "bing_rss",
    ]
    candidates, explicit = registry.candidates(ToolsConfig())
    assert explicit is False
    assert "specstream" not in [provider.id for provider in candidates]
    assert candidates[0].id == "duckduckgo_lite"


def test_cli_accepts_specstream_provider():
    from apps.hexis_cli import build_parser

    args = build_parser().parse_args(
        ["tools", "web-search", "set-provider", "specstream"]
    )
    assert args.provider == "specstream"


@pytest.mark.asyncio
async def test_request_shape_and_results_read_inside_data(monkeypatch):
    captured = _capture(
        monkeypatch,
        {
            "data": {
                "sources": [
                    {
                        "url": "https://a.example/x",
                        "title": "A",
                        "snippet": "snippet text",
                        "published": "2026-11-02",
                        "highlights": ["ignored"],
                    },
                    {"title": "No URL", "snippet": "dropped"},
                    {
                        "url": "https://b.example/y",
                        "title": "B",
                        "snippet": "",
                        "published": None,
                        "highlights": ["first part", "second part"],
                    },
                ]
            }
        },
    )
    response = await wsp.SpecStreamSearchProvider().search(
        query="hexis", max_results=5, config=_keyed()
    )
    assert captured["provider"] == "specstream"
    assert captured["method"] == "GET"
    assert captured["url"] == "https://api.specstream.ai/v1/web-search"
    assert captured["params"] == {"q": "hexis", "num": 5, "speed": "fast"}
    assert captured["headers"]["Authorization"] == "Bearer ss-test"
    assert [r.url for r in response.results] == [
        "https://a.example/x",
        "https://b.example/y",
    ]
    assert [r.snippet for r in response.results] == [
        "snippet text",
        "first part second part",
    ]
    assert [r.published for r in response.results] == ["2026-11-02", None]
    assert response.results[0].site_name == "a.example"
    assert response.provider_id == "specstream"


@pytest.mark.asyncio
async def test_num_is_capped_at_twenty(monkeypatch):
    captured = _capture(monkeypatch, {"data": {"sources": []}})
    await wsp.SpecStreamSearchProvider().search(
        query="q", max_results=50, config=_keyed()
    )
    assert captured["params"]["num"] == 20


@pytest.mark.asyncio
async def test_env_key_is_used(monkeypatch):
    monkeypatch.setenv("SPECSTREAM_API_KEY", "ss-env")
    captured = _capture(monkeypatch, {"data": {"sources": []}})
    await wsp.SpecStreamSearchProvider().search(
        query="q", max_results=3, config=ToolsConfig()
    )
    assert captured["headers"]["Authorization"] == "Bearer ss-env"


@pytest.mark.asyncio
async def test_missing_key_is_a_config_error(monkeypatch):
    _capture(monkeypatch, {"data": {"sources": []}})
    with pytest.raises(wsp.WebSearchProviderError) as error:
        await wsp.SpecStreamSearchProvider().search(
            query="q",
            max_results=3,
            config=ToolsConfig(web_search={"provider": "specstream"}),
        )
    assert error.value.error_type == wsp.ToolErrorType.MISSING_CONFIG
    assert "SPECSTREAM_API_KEY" in str(error.value)


@pytest.mark.parametrize(
    "payload",
    [
        None,
        [],
        {},
        # Sources at the top level instead of under "data" must not pass as an empty result.
        {"sources": [{"url": "https://a.example", "title": "A"}]},
        {"data": None},
        {"data": {"sources": None}},
    ],
)
@pytest.mark.asyncio
async def test_invalid_payload_has_actionable_http_error(monkeypatch, payload):
    _capture(monkeypatch, payload)
    with pytest.raises(
        wsp.WebSearchProviderError, match="Try again or choose another"
    ) as error:
        await wsp.SpecStreamSearchProvider().search(
            query="q", max_results=3, config=_keyed()
        )
    assert error.value.error_type == wsp.ToolErrorType.HTTP_ERROR


def _mock_http(monkeypatch, handler):
    """Route request_json through httpx.MockTransport so the real error path runs."""
    real_request_json = integration_reliability.request_json

    async def _request_json(provider, method, url, **kwargs):
        kwargs["transport"] = httpx.MockTransport(handler)
        kwargs["attempts"] = 1
        return await real_request_json(provider, method, url, **kwargs)

    monkeypatch.setattr(wsp, "request_json", _request_json)


@pytest.mark.parametrize(
    "status, code, message, expected",
    [
        (401, "invalid_api_key", "Invalid API key.", wsp.ToolErrorType.AUTH_FAILED),
        (
            402,
            "insufficient_credit",
            "Out of credit. Add credit to continue.",
            wsp.ToolErrorType.HTTP_ERROR,
        ),
        (429, "busy", "Too many requests.", wsp.ToolErrorType.RATE_LIMITED),
    ],
)
@pytest.mark.asyncio
async def test_error_message_is_surfaced(monkeypatch, status, code, message, expected):
    def handler(request: httpx.Request) -> httpx.Response:
        assert request.headers["Authorization"] == "Bearer ss-test"
        return httpx.Response(
            status,
            headers={"Retry-After": "7"} if status == 429 else {},
            content=json.dumps(
                {"error": {"code": code, "message": message, "details": {}}}
            ),
        )

    _mock_http(monkeypatch, handler)
    with pytest.raises(wsp.WebSearchProviderError) as error:
        await wsp.SpecStreamSearchProvider().search(
            query="q", max_results=3, config=_keyed()
        )
    text = str(error.value)
    assert text.startswith(f"SpecStream request failed: HTTP {status}")
    assert f": {message}" in text
    assert '"error"' not in text
    assert error.value.error_type == expected
    if status == 429:
        assert "retry after 7s" in text


@pytest.mark.asyncio
async def test_non_json_error_body_is_kept(monkeypatch):
    _mock_http(monkeypatch, lambda request: httpx.Response(502, content=b"bad gateway"))
    with pytest.raises(wsp.WebSearchProviderError, match="bad gateway"):
        await wsp.SpecStreamSearchProvider().search(
            query="q", max_results=3, config=_keyed()
        )


@pytest.mark.asyncio
async def test_registry_runs_specstream_when_selected(monkeypatch):
    captured = _capture(
        monkeypatch,
        {
            "data": {
                "sources": [
                    {"url": "https://a.example/x", "title": "A", "snippet": "s"}
                ]
            }
        },
    )
    registry = wsp.create_default_web_search_registry()
    response, errors = await registry.search(
        query="q",
        max_results=3,
        config=ToolsConfig(
            web_search={"provider": "specstream"}, api_keys={"specstream": "ss-test"}
        ),
    )
    assert errors == []
    assert response.provider_id == "specstream"
    assert captured["url"] == "https://api.specstream.ai/v1/web-search"
