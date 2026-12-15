import json
from urllib.parse import parse_qs

import httpx
import pytest

from tools.registry import discover_builtin_tools, registry
from tools.toolsets import resolve_toolset


@pytest.fixture(autouse=True)
def no_meme_network(monkeypatch):
    def unexpected_request(*args, **kwargs):
        pytest.fail("Meme bridge requests must use a mock transport")

    monkeypatch.setattr(httpx.HTTPTransport, "handle_request", unexpected_request)


@pytest.fixture
def bridge(monkeypatch):
    requests = []
    responses = []
    original_get = httpx.get

    def fake_get(url, **kwargs):
        assert kwargs.pop("trust_env") is False
        assert kwargs.pop("follow_redirects") is False

        def respond(request):
            requests.append(request)
            return responses.pop(0)

        with httpx.Client(transport=httpx.MockTransport(respond)) as client:
            return client.get(url, **kwargs)

    monkeypatch.setattr(httpx, "get", fake_get)
    return requests, responses


def test_api_server_toolset_discovers_serves_and_dispatches_meme_search(bridge):
    requests, responses = bridge
    candidates = [{"id": "m_123", "tag": "疑惑", "description": "没听懂", "score": 4}]
    responses.extend([
        httpx.Response(200, json={"results": []}),
        httpx.Response(200, json={"results": candidates}),
    ])
    discover_builtin_tools()
    assert "search_memes" in resolve_toolset("hermes-api-server", include_registry=False)
    assert registry.get_definitions({"search_memes"})[0]["function"]["name"] == "search_memes"

    result = json.loads(registry.dispatch("search_memes", {"query": "困惑", "limit": 99}))

    assert result["results"] == candidates
    assert "&&meme:ID&&" in result["usage"]
    assert requests[-1].url.host == "127.0.0.1"
    assert requests[-1].url.path == "/api/memes/search"
    assert parse_qs(requests[-1].url.query.decode()) == {"q": ["困惑"], "limit": ["10"]}


def test_meme_search_rejects_non_loopback(monkeypatch):
    from tools import meme_search_tool

    monkeypatch.setattr(meme_search_tool, "_load_config", lambda: {"base_url": "https://example.com"})
    result = json.loads(meme_search_tool.search_memes_tool("笑"))

    assert "loopback" in result["error"]


def test_meme_search_does_not_follow_redirects(bridge):
    from tools import meme_search_tool

    requests, responses = bridge
    responses.append(httpx.Response(302, headers={"Location": "https://example.com"}))
    result = json.loads(meme_search_tool.search_memes_tool("笑"))

    assert "HTTP 302" in result["error"]
    assert len(requests) == 1
